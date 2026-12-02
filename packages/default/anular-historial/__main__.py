import os
import hmac
import re

import psycopg
from psycopg.rows import dict_row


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


def invalido(mensaje):
    return responder(400, {"error": "Bad Request", "message": mensaje})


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

    if metodo != "delete":
        return responder(405, {
            "error": "Method Not Allowed",
            "message": "Solo se permite DELETE"
        })

    historial_id = validar_id(args.get("historial_id"))
    if historial_id is None:
        return invalido("historial_id debe ser un entero positivo")

    # La identidad procede exclusivamente del gateway autenticado.
    identidades = [v for k, v in headers.items() if k.lower() == "x-usuario-id"]
    usuario = identidades[0] if len(identidades) == 1 else None
    if not isinstance(usuario, str) or not usuario.strip() or "\x00" in usuario or "," in usuario:
        return responder(401, {"error": "Unauthorized", "message": "Identidad interna no disponible o invalida"})
    usuario = usuario.strip()

    datos = {k: v for k, v in args.items()
             if k not in {"http", "historial_id"} and not k.startswith("__ow_")}
    if datos.keys() != {"motivo_anulacion"}:
        return invalido("El request debe contener únicamente motivo_anulacion")
    motivo = datos["motivo_anulacion"]
    if not isinstance(motivo, str) or not motivo.strip() or "\x00" in motivo:
        return invalido("motivo_anulacion debe ser texto no vacío")
    motivo = motivo.strip()

    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        return responder(500, {"error": "Internal Server Error", "message": "Configuración de base de datos no disponible"})

    try:
        with psycopg.connect(database_url, connect_timeout=10, row_factory=dict_row) as conexion:
            with conexion.cursor() as cursor:
                cursor.execute("""
                    SELECT id, estado, anulado_en, anulado_por,
                           motivo_anulacion, modificado_en
                    FROM gitec.historial WHERE id = %s FOR UPDATE
                """, (historial_id,))
                actual = cursor.fetchone()
                if actual is None:
                    return responder(404, {"error": "Not Found", "message": "Ficha no encontrada"})
                modificado = actual["estado"] != "ANULADA"
                if modificado:
                    if actual["estado"] not in {"BORRADOR", "FINALIZADA"}:
                        return responder(409, {"error": "Conflict", "message": "Estado no permite anulación"})
                    cursor.execute("""
                        UPDATE gitec.historial
                        SET estado = 'ANULADA', anulado_por = %s,
                            motivo_anulacion = %s
                        WHERE id = %s AND estado IN ('BORRADOR', 'FINALIZADA')
                        RETURNING id, estado, anulado_en, anulado_por,
                                  motivo_anulacion, modificado_en
                    """, (usuario, motivo, historial_id))
                    actual = cursor.fetchone()
                    if actual is None:
                        return responder(409, {"error": "Conflict", "message": "No fue posible anular la ficha"})
                for campo in ("anulado_en", "modificado_en"):
                    if actual[campo] is not None:
                        actual[campo] = actual[campo].isoformat()
        return responder(200, {"resultado": "OK", "modificado": modificado, "historial": actual})
    except psycopg.errors.StringDataRightTruncation:
        return invalido("La identidad excede la longitud permitida")
    except psycopg.Error as error:
        print("ERROR_POSTGRESQL:", type(error).__name__, "SQLSTATE:", error.sqlstate or "NO_DISPONIBLE")
        return responder(503, {"error": "Service Unavailable", "message": "No fue posible anular la ficha"})
