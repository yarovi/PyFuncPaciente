import os
import hmac
import re
from datetime import datetime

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
    "paciente_id", "tipo_evaluacion_id", "equipo_id", "fecha_atencion",
    "motivo", "profesional_responsable", "descripcion",
}

SQL_CREAR = """
WITH paciente AS (
    SELECT id FROM gitec.pacientes WHERE id = %s AND estado = 'ACTIVO'
), prueba AS (
    SELECT t.id
    FROM gitec.tipo_evaluacion t
    JOIN gitec.tipo_evaluacion c ON c.id = t.parent_id
    WHERE t.id = %s AND t.activo AND c.activo AND c.parent_id IS NULL
), equipo AS (
    SELECT e.id FROM gitec.equipos e JOIN prueba p ON p.id = e.tipo_evaluacion_id
    WHERE e.id = %s AND e.activo
), creada AS (
    INSERT INTO gitec.historial (
        paciente_id, tipo_evaluacion_id, equipo_id, fecha_atencion,
        motivo, profesional_responsable, descripcion, estado
    )
    SELECT paciente.id, prueba.id, equipo.id, %s, %s, %s, %s, 'BORRADOR'
    FROM paciente CROSS JOIN prueba LEFT JOIN equipo ON TRUE
    WHERE %s::bigint IS NULL OR equipo.id IS NOT NULL
    RETURNING id, estado
)
SELECT EXISTS (SELECT 1 FROM paciente), EXISTS (SELECT 1 FROM prueba),
       (SELECT id FROM creada), (SELECT estado FROM creada)
"""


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

    if metodo != "post":
        return responder(405, {
            "error": "Method Not Allowed",
            "message": "Solo se permite POST"
        })

    datos = {k: v for k, v in args.items() if k != "http" and not k.startswith("__ow_")}
    if datos.keys() - CAMPOS:
        return invalido("El request contiene campos no permitidos")

    paciente = validar_id(datos.get("paciente_id"))
    prueba = validar_id(datos.get("tipo_evaluacion_id"))
    equipo = validar_id(datos.get("equipo_id"))
    if paciente is None or prueba is None:
        return invalido("paciente_id y tipo_evaluacion_id deben ser enteros positivos")
    if datos.get("equipo_id") is not None and equipo is None:
        return invalido("equipo_id debe ser un entero positivo")

    fecha = datos.get("fecha_atencion")
    if not isinstance(fecha, str) or "T" not in fecha:
        return invalido("fecha_atencion debe incluir fecha, hora y zona horaria")
    try:
        fecha = datetime.fromisoformat(fecha)
    except ValueError:
        return invalido("fecha_atencion no es válida")
    if fecha.utcoffset() is None:
        return invalido("fecha_atencion debe incluir zona horaria")

    textos = []
    for campo in ("motivo", "profesional_responsable", "descripcion"):
        valor = datos.get(campo)
        if valor is not None and (not isinstance(valor, str) or "\x00" in valor):
            return invalido(f"{campo} debe ser texto")
        textos.append(valor.strip() or None if valor is not None else None)
    if textos[1] and len(textos[1]) > 200:
        return invalido("profesional_responsable admite hasta 200 caracteres")

    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        return responder(500, {"error": "Internal Server Error", "message": "Configuración de base de datos no disponible"})

    try:
        with psycopg.connect(database_url, connect_timeout=10) as conexion:
            with conexion.cursor() as cursor:
                cursor.execute(SQL_CREAR, (paciente, prueba, equipo, fecha, *textos, equipo))
                paciente_valido, prueba_valida, historial_id, estado = cursor.fetchone()
    except psycopg.Error as error:
        print("ERROR_POSTGRESQL:", type(error).__name__, "SQLSTATE:", error.sqlstate or "NO_DISPONIBLE")
        return responder(503, {"error": "Service Unavailable", "message": "No fue posible guardar la ficha"})

    if not paciente_valido:
        return invalido("Selecciona un paciente activo")
    if not prueba_valida:
        return invalido("Selecciona una prueba activa")
    if historial_id is None:
        return invalido("Selecciona un equipo activo compatible con la prueba")
    return responder(201, {"resultado": "OK", "historial": {"id": historial_id, "estado": estado}})
