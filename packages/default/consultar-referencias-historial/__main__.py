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



SQL_TIPOS = """
SELECT c.id, c.codigo, c.nombre,
       jsonb_agg(jsonb_build_object(
           'id', t.id, 'codigo', t.codigo, 'nombre', t.nombre,
           'requiere_equipo', t.requiere_equipo
       ) ORDER BY t.orden, t.nombre, t.id) AS pruebas
FROM gitec.tipo_evaluacion c
JOIN gitec.tipo_evaluacion t ON t.parent_id = c.id AND t.activo
WHERE c.parent_id IS NULL AND c.activo
GROUP BY c.id
ORDER BY c.orden, c.nombre, c.id
"""

SQL_EQUIPOS = """
SELECT e.id, e.codigo, e.nombre, e.numero_serie, e.tipo_evaluacion_id
FROM gitec.equipos e
JOIN gitec.tipo_evaluacion t ON t.id = e.tipo_evaluacion_id AND t.activo
JOIN gitec.tipo_evaluacion c ON c.id = t.parent_id AND c.activo
WHERE e.activo AND c.parent_id IS NULL
ORDER BY e.nombre, e.id
"""

SQL_PACIENTES_ID = """
SELECT id, nombre FROM gitec.pacientes
WHERE estado = 'ACTIVO' AND id = %s
"""

SQL_PACIENTES_NOMBRE = """
SELECT id, nombre FROM gitec.pacientes
WHERE estado = 'ACTIVO' AND strpos(lower(nombre), lower(%s)) > 0
ORDER BY nombre, id
LIMIT %s
"""


def main(args):
    # 1. Autenticacion interna Zuplo -> DigitalOcean
    api_key_esperada = os.environ.get("BACKEND_API_KEY")
    headers = args.get("__ow_headers") or {}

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
    metodo = args.get("__ow_method", "").lower()

    if metodo != "get":
        return responder(405, {
            "error": "Method Not Allowed",
            "message": "Solo se permite GET"
        })

    buscar_paciente = "paciente" in args
    if buscar_paciente:
        busqueda = args["paciente"]
        limite = validar_id(args.get("limite", 10))
        if not isinstance(busqueda, str) or not 1 <= len(busqueda.strip()) <= 120:
            return responder(400, {"error": "Bad Request", "message": "paciente debe tener entre 1 y 120 caracteres"})
        if limite is None or limite > 25:
            return responder(400, {"error": "Bad Request", "message": "limite debe estar entre 1 y 25"})
        busqueda = busqueda.strip()
        es_id = re.fullmatch(r"[0-9]+", busqueda) is not None
        if es_id and validar_id(busqueda) is None:
            return responder(400, {"error": "Bad Request", "message": "Identificador de paciente inválido"})
    elif "limite" in args:
        return responder(400, {"error": "Bad Request", "message": "limite requiere el parámetro paciente"})

    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        return responder(500, {"error": "Internal Server Error", "message": "Configuración de base de datos no disponible"})

    try:
        with psycopg.connect(database_url, connect_timeout=10, row_factory=dict_row) as conexion:
            with conexion.cursor() as cursor:
                if buscar_paciente:
                    if es_id:
                        cursor.execute(SQL_PACIENTES_ID, (validar_id(busqueda),))
                    else:
                        cursor.execute(SQL_PACIENTES_NOMBRE, (busqueda, limite))
                    return responder(200, {"resultado": "OK", "pacientes": cursor.fetchall()})

                cursor.execute(SQL_TIPOS)
                categorias = cursor.fetchall()
                cursor.execute(SQL_EQUIPOS)
                equipos = cursor.fetchall()

        return responder(200, {"resultado": "OK", "categorias": categorias, "equipos": equipos})
    except psycopg.Error as error:
        print("ERROR_POSTGRESQL:", type(error).__name__, "SQLSTATE:", error.sqlstate or "NO_DISPONIBLE")
        return responder(503, {"error": "Service Unavailable", "message": "No fue posible consultar las referencias"})
