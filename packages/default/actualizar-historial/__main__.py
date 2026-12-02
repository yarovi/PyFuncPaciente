import os
import hmac
import re
from datetime import datetime, date
import json
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

import psycopg


def responder(status, contenido):
    return {
        "statusCode": status,
        "headers": {
            "Content-Type": "application/json",
            "Cache-Control": "no-store"
        },
        "body": contenido
    }


def validar_id(valor):
    if isinstance(valor, bool):
        return None

    if isinstance(valor, int):
        return valor if 0 < valor <= 9223372036854775807 else None

    if isinstance(valor, str):
        valor = valor.strip()

        if len(valor) <= 19 and re.fullmatch(r"[0-9]+", valor):
            numero = int(valor)

            if 0 < numero <= 9223372036854775807:
                return numero

    return None



CAMPOS = {
    "descripcion", "equipo_id", "fecha_atencion", "motivo",
    "profesional_responsable", "conclusion", "recomendaciones",
    "fecha_seguimiento", "datos_especificos", "iniciado_en",
    "finalizado_en", "resultado_dictamen",
}
TEXTOS = {"descripcion", "motivo", "profesional_responsable", "conclusion", "recomendaciones"}
FECHAS = {"fecha_atencion", "iniciado_en", "finalizado_en"}
DICTAMENES = {"PENDIENTE", "APTO", "APTO_CON_RESTRICCION", "NO_APTO", "OBSERVADO"}


def invalido(mensaje):
    return responder(400, {"error": "Bad Request", "message": mensaje})


def normalizar(campo, valor):
    if valor is None:
        if campo in {"fecha_atencion", "datos_especificos", "resultado_dictamen"}:
            raise ValueError(f"{campo} no admite null")
        return None
    if campo in TEXTOS:
        if not isinstance(valor, str) or "\x00" in valor:
            raise ValueError(f"{campo} debe ser texto")
        valor = valor.strip() or None
        if campo == "profesional_responsable" and valor and len(valor) > 200:
            raise ValueError("profesional_responsable admite hasta 200 caracteres")
    elif campo in FECHAS:
        if not isinstance(valor, str) or "T" not in valor:
            raise ValueError(f"{campo} debe incluir fecha, hora y zona horaria")
        try:
            valor = datetime.fromisoformat(valor)
        except ValueError:
            raise ValueError(f"{campo} no es válida")
        if valor.utcoffset() is None:
            raise ValueError(f"{campo} debe incluir zona horaria")
    elif campo == "fecha_seguimiento":
        if not isinstance(valor, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", valor):
            raise ValueError("fecha_seguimiento debe tener formato YYYY-MM-DD")
        valor = date.fromisoformat(valor)
    elif campo == "equipo_id":
        valor = validar_id(valor)
        if valor is None:
            raise ValueError("equipo_id debe ser un entero positivo")
    elif campo == "resultado_dictamen":
        if not isinstance(valor, str) or valor not in DICTAMENES:
            raise ValueError("resultado_dictamen no permitido")
    elif campo == "datos_especificos":
        if not isinstance(valor, dict):
            raise ValueError("datos_especificos debe ser un objeto JSON")
        json.dumps(valor, allow_nan=False)
    return valor


def main(args):
    # 1. Autenticacion interna Zuplo -> DigitalOcean
    api_key_esperada = os.environ.get("BACKEND_API_KEY")
    http = args.get("http") or {}
    headers = http.get("headers") or args.get("__ow_headers") or {}

    api_key_recibida = next(
        (
            valor
            for clave, valor in headers.items()
            if clave.lower() == "x-backend-api-key"
        ),
        None
    )

    if (
        not api_key_esperada
        or not isinstance(api_key_recibida, str)
        or not hmac.compare_digest(
            api_key_recibida.encode(),
            api_key_esperada.encode()
        )
    ):
        return responder(401, {
            "error": "Unauthorized",
            "message": "Credencial de servicio invalida"
        })

    # 2. Validar metodo HTTP
    metodo = (http.get("method") or args.get("__ow_method") or "").lower()

    if metodo != "patch":
        return responder(405, {
            "error": "Method Not Allowed",
            "message": "Solo se permite PATCH"
        })

    historial_id = validar_id(args.get("historial_id"))
    if historial_id is None:
        return invalido("historial_id debe ser un entero positivo")
    datos = {k: v for k, v in args.items()
             if k not in {"http", "historial_id"} and not k.startswith("__ow_")}
    if not datos or datos.keys() - CAMPOS:
        return invalido("El request debe contener campos editables únicamente")
    try:
        datos = {k: normalizar(k, v) for k, v in datos.items()}
    except (ValueError, TypeError, OverflowError) as error:
        return invalido(str(error))
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        return responder(500, {"error": "Internal Server Error", "message": "Configuración de base de datos no disponible"})
    try:
        with psycopg.connect(database_url, connect_timeout=10, row_factory=dict_row) as conexion:
            with conexion.cursor() as cursor:
                cursor.execute("SELECT * FROM gitec.historial WHERE id = %s FOR UPDATE", (historial_id,))
                actual = cursor.fetchone()
                if actual is None:
                    return responder(404, {"error": "Not Found", "message": "Ficha no encontrada"})
                if actual["estado"] != "BORRADOR":
                    return responder(409, {"error": "Conflict", "message": "Solo se pueden editar fichas en BORRADOR"})
                nuevo = {**actual, **datos}
                inicio, fin = nuevo["iniciado_en"], nuevo["finalizado_en"]
                if fin is not None and (inicio is None or fin < inicio):
                    return invalido("finalizado_en requiere iniciado_en y no puede ser anterior")
                cambios = {k: v for k, v in datos.items() if (json.dumps(v, sort_keys=True) != json.dumps(actual[k], sort_keys=True) if k == "datos_especificos" else v != actual[k])}
                if cambios:
                    cursor.execute("SELECT 1 FROM gitec.tipo_evaluacion WHERE id = %s AND parent_id IS NOT NULL AND activo", (actual["tipo_evaluacion_id"],))
                    if cursor.fetchone() is None:
                        return responder(409, {"error": "Conflict", "message": "La prueba ya no está activa"})
                    if nuevo["equipo_id"] is not None:
                        cursor.execute("SELECT 1 FROM gitec.equipos WHERE id = %s AND tipo_evaluacion_id = %s AND activo", (nuevo["equipo_id"], actual["tipo_evaluacion_id"]))
                        if cursor.fetchone() is None:
                            return invalido("Selecciona un equipo activo compatible con la prueba")
                    asignaciones = ", ".join(f"{k} = %s" for k in cambios)
                    valores = [Jsonb(v) if k == "datos_especificos" else v for k, v in cambios.items()]
                    cursor.execute(f"UPDATE gitec.historial SET {asignaciones} WHERE id = %s RETURNING modificado_en", (*valores, historial_id))
                    actual["modificado_en"] = cursor.fetchone()["modificado_en"]
                resultado = {"id": historial_id, "estado": actual["estado"], "modificado_en": actual["modificado_en"].isoformat()}
        return responder(200, {"resultado": "OK", "modificado": bool(cambios), "historial": resultado})
    except psycopg.Error as error:
        print("ERROR_POSTGRESQL:", type(error).__name__, "SQLSTATE:", error.sqlstate or "NO_DISPONIBLE")
        if error.sqlstate in {"P0001", "23503", "23514"}:
            return responder(409, {"error": "Conflict", "message": "La ficha no cumple las reglas vigentes de evaluación"})
        if error.sqlstate and error.sqlstate.startswith("22"):
            return invalido("Los datos enviados no son válidos")
        return responder(503, {"error": "Service Unavailable", "message": "No fue posible actualizar la ficha"})
