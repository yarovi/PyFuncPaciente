
import os
import hmac
import re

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



SQL_HISTORIAL = """
WITH filtro AS (
    SELECT %s::bigint AS paciente_id
),
pagina_historial AS (
    SELECT h.*
    FROM gitec.historial h
    CROSS JOIN filtro f
    WHERE f.paciente_id IS NULL OR h.paciente_id = f.paciente_id
    ORDER BY h.fecha_atencion DESC, h.id DESC
    LIMIT %s OFFSET %s
),
evaluaciones AS (
    SELECT h.id, h.fecha_atencion,
        jsonb_build_object(
            'id', h.id,
            'paciente_id', h.paciente_id,
            'paciente_nombre', paciente.nombre,
            'categoria', jsonb_build_object(
                'id', categoria.id,
                'codigo', categoria.codigo,
                'nombre', categoria.nombre
            ),
            'tipo_evaluacion', jsonb_build_object(
                'id', prueba.id,
                'codigo', prueba.codigo,
                'nombre', prueba.nombre
            ),
            'equipo', CASE WHEN equipo.id IS NULL THEN NULL
                ELSE jsonb_build_object(
                    'id', equipo.id,
                    'codigo', equipo.codigo,
                    'nombre', equipo.nombre,
                    'marca', equipo.marca,
                    'modelo', equipo.modelo,
                    'numero_serie', equipo.numero_serie
                ) END,
            'fecha_atencion', h.fecha_atencion,
            'iniciado_en', h.iniciado_en,
            'finalizado_en', h.finalizado_en,
            'duracion_segundos',
                EXTRACT(EPOCH FROM
                    (h.finalizado_en - h.iniciado_en)),
            'motivo', h.motivo,
            'profesional_responsable', h.profesional_responsable,
            'descripcion', h.descripcion,
            'conclusion', h.conclusion,
            'recomendaciones', h.recomendaciones,
            'fecha_seguimiento', h.fecha_seguimiento,
            'estado', h.estado,
            'resultado_dictamen', h.resultado_dictamen,
            'datos_especificos', h.datos_especificos,
            'validacion_biometrica', h.validacion_biometrica,
            'biometria_validada_en', h.biometria_validada_en,
            'biometria_validada_por', h.biometria_validada_por,
            'anulado_en', h.anulado_en,
            'anulado_por', h.anulado_por,
            'motivo_anulacion', h.motivo_anulacion,
            'registrado_en', h.registrado_en,
            'modificado_en', h.modificado_en
        ) AS documento
    FROM pagina_historial h
    JOIN gitec.pacientes paciente ON paciente.id = h.paciente_id
    JOIN gitec.tipo_evaluacion prueba ON prueba.id = h.tipo_evaluacion_id
    LEFT JOIN gitec.tipo_evaluacion categoria ON categoria.id = prueba.parent_id
    LEFT JOIN gitec.equipos equipo ON equipo.id = h.equipo_id
)
SELECT
    (
        SELECT count(*)
        FROM gitec.historial h
        CROSS JOIN filtro f
        WHERE f.paciente_id IS NULL OR h.paciente_id = f.paciente_id
    ) AS total,
    COALESCE(
        jsonb_agg(documento ORDER BY fecha_atencion DESC, id DESC),
        '[]'::jsonb
    ) AS historial
FROM evaluaciones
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

    # 3. Validar filtro opcional y paginación.
    paciente_id = validar_id(args.get("paciente_id"))
    if "paciente_id" in args and paciente_id is None:
        return responder(400, {
            "error": "Bad Request",
            "message": "paciente_id debe ser un entero positivo"
        })

    pagina = validar_id(args.get("pagina", 1))
    limite = validar_id(args.get("limite", 25))
    if pagina is None or limite is None or limite > 100:
        return responder(400, {
            "error": "Bad Request",
            "message": "pagina debe ser positiva y limite debe estar entre 1 y 100"
        })

    desplazamiento = (pagina - 1) * limite
    if desplazamiento > 9223372036854775807:
        return responder(400, {
            "error": "Bad Request",
            "message": "La página solicitada excede el rango permitido"
        })

    # 4. Configuracion de base de datos
    database_url = os.environ.get("DATABASE_URL")

    if not database_url:
        print("DATABASE_URL: NO_CONFIGURADA")

        return responder(500, {
            "error": "Internal Server Error",
            "message": "Configuracion de base de datos no disponible"
        })

    # 5. Contar coincidencias y leer la página en la misma consulta.
    try:
        with psycopg.connect(database_url, connect_timeout=10) as conexion:
            with conexion.cursor() as cursor:
                cursor.execute(SQL_HISTORIAL, (paciente_id, limite, desplazamiento))
                total, historial = cursor.fetchone()

        return responder(200, {
            "resultado": "OK",
            "pagina": pagina,
            "limite": limite,
            "total": total,
            "historial": historial
        })

    except psycopg.Error as error:
        print("ERROR_POSTGRESQL:", type(error).__name__,
              "SQLSTATE:", error.sqlstate or "NO_DISPONIBLE")
        return responder(503, {
            "error": "Service Unavailable",
            "message": "No fue posible consultar el historial"
        })
