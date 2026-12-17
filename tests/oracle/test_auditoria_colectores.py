# Colectores corregidos por la auditoría de datos contra LATEST (16-12-2026):
# bloqueos sin sesiones internas, nombre_job, «(sin dispositivo)» y el
# contador de llamadas de Galileo.
# Ejecutar desde la raíz del repo:  python -m pytest tests/oracle -q
import json
import os
import re
import tomllib

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
TOML = os.path.join(RAIZ, "configs", "oracle", "oracle-metrics.toml")
INCIDENCIAS = os.path.join(RAIZ, "configs", "grafana", "provisioning", "dashboards-oracle",
                           "oracle-incidencias.json")


def _metrica(context):
    with open(TOML, "rb") as f:
        encontradas = [m for m in tomllib.load(f)["metric"] if m["context"] == context]
    assert len(encontradas) == 1, context
    return encontradas[0]


# ── 1. Bloqueos sin sesiones internas de Oracle ─────────────────────────────

def test_bloqueos_sin_sesiones_internas():
    # log file sync esperando a LGWR: salían «-», objeto «.» y 0 s
    for context in ("bloqueos", "bloqueo"):
        sql = _metrica(context)["request"]
        assert "AND s.username IS NOT NULL" in sql, context


# ── 2. jobs_fallidos_detalle: nombre_job, no job ────────────────────────────

def test_jobs_fallidos_sin_la_etiqueta_job():
    m = _metrica("jobs_fallidos_detalle")
    # job choca con la del scrape: Prometheus la guardaría como exported_job
    assert "job" not in m["labels"] and "nombre_job" in m["labels"]
    assert "d.job_name nombre_job" in m["request"]


def test_incidencias_ya_entiende_nombre_job():
    with open(INCIDENCIAS, encoding="utf-8") as f:
        texto = f.read()
    assert '"nombre_job"' in texto


# ── 5. Galileo: «(sin dispositivo)» y contador para increase() ─────────────

def test_dispositivo_nulo_sin_guion():
    for context in ("galileo_llamadas", "galileo_contador"):
        sql = _metrica(context)["request"]
        assert "NVL(SUBSTR(l.dispositivo_socket, 1, 60), '(sin dispositivo)') dispositivo" in sql, context
        assert "NVL(SUBSTR(l.dispositivo_socket, 1, 60), '-')" not in sql, context


def test_contador_de_llamadas_es_un_contador_diario():
    m = _metrica("galileo_contador")
    assert m["labels"] == ["dispositivo", "gal_proxy", "resultado"]
    assert m["metricstype"] == {"llamadas_total": "counter"}
    assert list(m["metricsdesc"]) == ["llamadas_total"]
    assert m["scrapeinterval"] == "5m"
    # Siempre con valor (también 0): sin ignorezeroresult
    assert not m.get("ignorezeroresult")
    sql = m["request"]
    # Desde las 00:00 de hoy, con las series de ayer a 0 para que increase()
    # no pierda la primera llamada
    assert "CASE WHEN l.fecha >= TRUNC(SYSDATE) THEN 1 ELSE 0 END hoy" in sql
    assert "AND l.fecha >= TRUNC(SYSDATE) - 1" in sql
    assert "CONNECT BY LEVEL <= 6" in sql
    for clase in ("'2xx'", "'3xx'", "'4xx'", "'5xx'", "'sin_respuesta'", "'otro'"):
        assert clase in sql, clase
    # Mismas sondas por ID que galileo_llamadas (GALILEO_LOG no tiene índice por FECHA)
    assert "WHERE l.id > v.mx - v.salto" in sql
    assert "CONNECT BY LEVEL <= 17" in sql
    assert "DECODE(SIGN(d.n - 40), 1, '(otros)', d.dispositivo)" in sql


def test_contador_corte_del_top_fijo_durante_el_dia():
    # Si el top 40 se ordenara por lo de ayer más lo de hoy, un dispositivo que
    # entra o sale del top haría bajar «(otros)» (increase() lo toma por un
    # reinicio) o subir de golpe. Se ordena por las llamadas de ayer, que ya no
    # cambian, y los nuevos de hoy van detrás por su primera llamada (MIN(id)):
    # uno nuevo nunca desplaza a otro.
    sql = " ".join(_metrica("galileo_contador")["request"].split())
    assert ("ROW_NUMBER() OVER (ORDER BY SUM(1 - c.hoy) DESC,"
            " CASE WHEN SUM(1 - c.hoy) > 0 THEN 0 ELSE MIN(c.id) END,"
            " c.dispositivo) n") in sql
    assert "ORDER BY COUNT(*) DESC" not in sql
    # La CTE llamadas trae el ID para el orden de los nuevos
    assert "CASE WHEN l.fecha >= TRUNC(SYSDATE) THEN 1 ELSE 0 END hoy, l.id FROM galileo_log l" in sql


def test_contador_sin_contenido_de_las_llamadas():
    sql = _metrica("galileo_contador")["request"].lower()
    for columna in ("url", "headers_", "_clob", "_blob", "usuario_libra", "usuario_so", "ordenador_so"):
        assert columna not in sql, columna
    assert not re.search(r"\bJOIN\b|SELECT\s+\*", sql, re.IGNORECASE)


def test_se_conserva_la_metrica_de_ventana():
    # Los paneles la siguen usando hasta que cambien al contador
    m = _metrica("galileo_llamadas")
    assert set(m["metricsdesc"]) == {"llamadas", "segundos"}


# ── 3. Bloqueos cuyo bloqueador es un proceso de fondo ──────────────────────

def test_bloqueos_sin_bloqueador_de_fondo():
    # log file sync de una sesión de usuario esperando a LGWR: no es un bloqueo
    for context in ("bloqueos", "bloqueo"):
        sql = " ".join(_metrica(context)["request"].split())
        assert ("AND NOT EXISTS (SELECT 1 FROM v$session x WHERE x.sid = s.blocking_session"
                " AND x.type = 'BACKGROUND'") in sql, context
        # En RAC solo se descarta si el bloqueador es de esta instancia
        assert "s.blocking_instance = TO_NUMBER(SYS_CONTEXT('USERENV', 'INSTANCE'))" in sql, context
        # Las esperas de commit siguen en la carga como clase Commit: sin filtro por clase
        assert "wait_class" not in sql.lower(), context
        assert "gv$session" not in sql.lower(), context


# ── 4. TEMP con el uso real ─────────────────────────────────────────────────

def test_tablespace_sin_dba_temp_free_space():
    # DBA_TEMP_FREE_SPACE da 96 % libre de 1 TB cuando se usan 55 MB
    sql = _metrica("tablespace")["request"].lower()
    assert "dba_temp_free_space" not in sql
    assert "dba_tablespace_usage_metrics" in sql
    assert "temporary" not in sql  # TEMP sale de usage_metrics como los demás


# ── 5. Nombre de los segmentos LOB ──────────────────────────────────────────

def test_segmento_lob_en_bloque_propio():
    with open(TOML, encoding="utf-8") as f:
        texto = f.read()
    inicio = texto.index('context = "segmento_lob"')
    assert texto.index('context = "segmento"\n') < inicio < texto.index("Fin del bloque de segmento_lob")
    m = _metrica("segmento_lob")
    assert set(m["labels"]) == {"propietario", "segmento", "lob"}
    assert set(m["metricsdesc"]) == {"info"}
    sql = " ".join(m["request"].split()).lower()
    assert "dba_lobs" in sql
    # Dos búsquedas por igualdad: con OR tardaba 4,6 s frente a 0,8 s
    assert " or " not in sql
    assert "l.segment_name = " in sql and "l.index_name = " in sql


def test_grant_de_dba_lobs():
    script = os.path.join(RAIZ, "docs", "oracle", "scripts", "crear_usuario_pulse.sql")
    with open(script, encoding="cp1252") as f:
        assert re.search(r"GRANT SELECT ON sys\.dba_lobs\s+TO &v_usuario;", f.read())
