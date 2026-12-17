# Colectores de Oracle sin los esquemas mantenidos por Oracle (SYS, SYSTEM...).
# Ejecutar desde la raíz del repo:  python -m pytest tests/oracle -q
import os
import re
import tomllib

import pytest

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
TOML = os.path.join(RAIZ, "configs", "oracle", "oracle-metrics.toml")

# context -> columnas por las que se quitan los esquemas de Oracle
FILTRADOS = {
    "sesiones_activas": ["s.username"],
    "sesiones_detalle": ["s.username"],
    "sesiones": ["s.username"],
    "bloqueos": ["s.username"],
    "bloqueo": ["s.username"],
    "sql_texto": ["s.username"],
    "sesion_bd": ["s.username"],
    "top_sql": ["g.esquema"],
    "invalidos_detalle": ["o.owner"],
    "jobs_fallidos_detalle": ["d.owner"],
    "sesion_cerrada": ["k.usuario"],
    "segmento": ["g.owner"],
    "segmento_lob": ["g.owner"],
    "lanzado_alerta": ["s.username"],
    "lanzado_web": ["s.username"],
}

# De la instancia o del PDB: no se filtran (SYSTEM y SYSAUX se siguen vigilando)
SIN_FILTRO = {
    "instancia", "sysstat", "esperas", "limites", "so_tiempo", "so", "memoria",
    "tablespace", "eventos", "fichero_es", "latch", "undo", "libreria",
}

# Filtro con otra forma, por coste (ver su comentario en el TOML)
ESPECIALES = {"segmento_estadistica"}

# Tablas de LIBRA (Galileo y LISA): no son datos por usuario de BD, no se filtran
DE_LIBRA = {"galileo_llamadas", "galileo_contador", "lisa_peticiones", "lisa_log"}

# Alertas de LIBRA: leen tablas ALRT_* del esquema de LIBRA y los jobs de su
# dueño (el del sinónimo ALRT_JOB), así que no ven esquemas de Oracle
ALERTAS_LIBRA = {"alrt_ejecucion", "alrt_cola", "alrt_errores", "alrt_ultima", "alrt_motor", "alrt_sin_job"}


def _filtro(columna):
    return re.compile(
        r"NOT EXISTS \(SELECT 1 FROM all_users u WHERE u\.username = "
        + re.escape(columna) + r" AND u\.oracle_maintained = 'Y'\)")


def _metricas():
    with open(TOML, "rb") as f:
        return tomllib.load(f)["metric"]


def _peticiones(context):
    encontradas = [m["request"] for m in _metricas() if m["context"] == context]
    assert encontradas, context
    return encontradas


def test_todos_los_colectores_estan_clasificados():
    # Un colector nuevo obliga a decidir si se filtra
    contexts = {m["context"] for m in _metricas()}
    clasificados = set(FILTRADOS) | SIN_FILTRO | ESPECIALES | DE_LIBRA | ALERTAS_LIBRA
    assert contexts == clasificados, (contexts - clasificados, clasificados - contexts)


@pytest.mark.parametrize("context", sorted(FILTRADOS))
def test_colector_filtrado_lleva_el_filtro(context):
    for peticion in _peticiones(context):
        for columna in FILTRADOS[context]:
            assert _filtro(columna).search(peticion), (context, columna)


@pytest.mark.parametrize("context", sorted(SIN_FILTRO | DE_LIBRA))
def test_colector_de_instancia_sin_filtro(context):
    for peticion in _peticiones(context):
        assert "oracle_maintained" not in peticion, context


@pytest.mark.parametrize("context", sorted(ALERTAS_LIBRA))
def test_alertas_de_libra_solo_del_esquema_de_libra(context):
    for peticion in _peticiones(context):
        assert "alrt_" in peticion.lower(), context
        if "dba_scheduler_jobs" in peticion:
            assert "s.owner = NVL((SELECT y.table_owner FROM user_synonyms y WHERE y.synonym_name = 'ALRT_JOB'), USER)" in peticion


def test_sin_not_in_sobre_columnas_que_pueden_ser_null():
    # NOT IN con username NULL descartaría la fila: solo NOT EXISTS
    for m in _metricas():
        if m["context"] in ESPECIALES:
            continue
        assert not re.search(r"NOT IN \(SELECT u\.username", m["request"]), m["context"]


def test_bloqueo_no_quita_bloqueadores():
    # Si SYS bloquea a LIBRA, el bloqueador tiene que verse
    for context in ("bloqueo", "bloqueos"):
        (peticion,) = _peticiones(context)
        assert "oracle_maintained" in peticion
        assert not _filtro("b.username").search(peticion), context
        assert peticion.count("oracle_maintained") == 1, context


def test_sql_texto_filtra_activas_y_no_bloqueadores():
    (peticion,) = _peticiones("sql_texto")
    activas, bloqueadores = peticion.split("UNION ALL")
    assert _filtro("s.username").search(activas)
    assert "oracle_maintained" not in bloqueadores


def test_top_sql_filtra_antes_de_los_top():
    (peticion,) = _peticiones("top_sql")
    # El filtro va dentro de la vista r, antes de los ROW_NUMBER que usa el top
    filtro = _filtro("g.esquema").search(peticion)
    assert filtro
    assert filtro.start() < peticion.index("WHERE (r.n_tiempo <= 20")
    assert peticion.index("ROW_NUMBER()") < filtro.start()
    # Esquema del primer hijo: con MAX se recorren todos (50 % más caro). En la
    # misma búsqueda salen command_type, program_id y program_line# (tipo,
    # paquete y línea)
    assert re.search(r"\(SELECT q2\.parsing_schema_name \|\| '\|' \|\| q2\.command_type \|\| '\|' \|\| q2\.program_id \|\| '\|' \|\| q2\.program_line# "
                     r"FROM v\$sql q2 WHERE q2\.sql_id = q\.sql_id AND ROWNUM = 1\) datos", peticion)
    assert "REGEXP_SUBSTR(e.datos, '^[^|]*') esquema" in peticion


def test_segmento_estadistica_filtra_antes_del_top():
    (peticion,) = _peticiones("segmento_estadistica")
    filtro = re.search(
        r"AND NVL\(\(SELECT o\.owner FROM dba_objects o WHERE o\.object_id = s\.obj# "
        r"AND ROWNUM = 1\), '-'\) NOT IN \(SELECT u\.username FROM all_users u "
        r"WHERE u\.oracle_maintained = 'Y'\)", peticion)
    assert filtro
    assert filtro.start() < peticion.index("GROUP BY s.obj#")


def test_segmento_filtra_antes_del_top():
    (peticion,) = _peticiones("segmento")
    assert _filtro("g.owner").search(peticion).start() < peticion.index("ROWNUM <= 20")


def test_sin_joins_ansi():
    for m in _metricas():
        assert not re.search(r"\bJOIN\b", m["request"], re.I), m["context"]

# ── Detección automática: lo que agrupa por usuario u owner lleva el filtro ──
# Un colector nuevo que lea username, owner o parsing_schema_name de Oracle, o
# que publique una etiqueta de usuario o esquema, tiene que llevar el filtro de
# la #71. Las excepciones, aquí y con su motivo; nada más.
EXCEPCIONES_FILTRO = {
    # Leen solo los jobs del dueño de ALRT_JOB (el esquema de LIBRA)
    "alrt_motor": "jobs del esquema de LIBRA",
    "alrt_sin_job": "jobs del esquema de LIBRA",
}
COLUMNAS_DE_USUARIO = re.compile(r"\b[a-z]\w*\.(username|owner|parsing_schema_name)\b", re.I)
ETIQUETAS_DE_USUARIO = {"usuario", "esquema", "propietario"}


def _agrupa_por_usuario(m):
    sql = re.sub(r"NOT EXISTS \(SELECT 1 FROM all_users u WHERE[^)]*\)", "", m["request"])
    sql = re.sub(r"\bu\.username\b", "", sql)
    return bool(COLUMNAS_DE_USUARIO.search(sql)) or bool(ETIQUETAS_DE_USUARIO & set(m.get("labels", [])))


def test_lo_que_agrupa_por_usuario_lleva_el_filtro():
    sin_filtro = sorted(m["context"] for m in _metricas()
                        if _agrupa_por_usuario(m) and "oracle_maintained" not in m["request"]
                        and m["context"] not in EXCEPCIONES_FILTRO)
    assert not sin_filtro, sin_filtro


def test_las_excepciones_siguen_existiendo_y_agrupan_por_usuario():
    # Una excepción que ya no hace falta se quita de la lista
    por_context = {m["context"]: m for m in _metricas()}
    for context in EXCEPCIONES_FILTRO:
        assert context in por_context and _agrupa_por_usuario(por_context[context]), context


def test_la_deteccion_ve_un_colector_nuevo_sin_filtro():
    nuevo = {"context": "x", "labels": [], "request": "SELECT o.owner, COUNT(*) n FROM dba_objects o GROUP BY o.owner"}
    assert _agrupa_por_usuario(nuevo)
    assert _agrupa_por_usuario({"context": "y", "labels": ["esquema"], "request": "SELECT 1 FROM dual"})
    assert not _agrupa_por_usuario({"context": "z", "labels": ["clase"], "request": "SELECT 'user commits' FROM v$sysstat s"})


# Paneles: lo que agrupa por usuario, esquema, propietario o programa en los
# dashboards de Oracle sale de colectores filtrados. Excepciones: bloqueo (si
# SYS bloquea, se ve) y galileo_llamadas (programas de LIBRA de sus tablas).
DASHBOARDS = os.path.join(RAIZ, "configs", "grafana", "provisioning", "dashboards-oracle")
PANELES_SIN_FILTRO = {"bloqueo", "galileo_llamadas"}


def test_paneles_por_usuario_leen_colectores_filtrados():
    import glob
    import json
    contexts = sorted({m["context"] for m in _metricas()}, key=len, reverse=True)
    vistos = set()
    for ruta in glob.glob(os.path.join(DASHBOARDS, "*.json")):
        texto = json.dumps(json.load(open(ruta, encoding="utf-8")))
        for grupo, metrica in re.findall(r"by \(([^)]*)\)[^{]*?(oracledb_\w+)", texto):
            if not re.search(r"usuario|esquema|propietario|programa", grupo):
                continue
            context = next(c for c in contexts if metrica.startswith("oracledb_" + c + "_"))
            vistos.add(context)
            assert context in FILTRADOS or context in ESPECIALES or context in PANELES_SIN_FILTRO, (ruta, metrica)
    assert {"sesiones_detalle", "top_sql"} <= vistos
