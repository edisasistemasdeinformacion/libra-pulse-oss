# Prueba de actualización de una instalación existente: de la 1.0.75 (master,
# la versión de los clientes) a la imagen de esta rama, sobre el mismo /data.
#
# Reproduce lo que hace GALUPDATE al actualizar: para el contenedor, lo borra y
# crea otro con la imagen nueva y los mismos volúmenes (/data y /apps/resources).
#   1. Arranca la 1.0.75 con /data y /apps/resources vacíos y mete datos: un
#      dashboard en /apps/resources, otro guardado desde la API, la página de
#      inicio que ponían las versiones anteriores, dos trazas (una ya en un
#      bloque de Tempo y otra solo en el WAL), una métrica y un log.
#   2. Crea el contenedor de la imagen nueva con el oracle-databases.yaml que
#      GALUPDATE desplegaba como <archivo> en /etc/oracle-exporter (betas
#      intermedias) y lo arranca.
#   3. Lo vuelve a crear sin ese archivo (GALUPDATE lo marca obsoleto) para ver
#      que las migraciones no se repiten.
#
# Solo con PULSE_ACTUALIZACION=1 (tarda unos 15 min y construye dos imágenes):
#   PULSE_ACTUALIZACION=1 python -m pytest tests/actualizacion -v
# Variables:
#   PULSE_IMAGEN_ANTIGUA  imagen de la 1.0.75 ya construida o descargada (si no,
#                         se construye del tag v1.0.75: libra-pulse:v1.0.75-actualizacion)
#   PULSE_IMAGEN_NUEVA    imagen de la versión nueva (si no, la capa e2e de
#                         tests/e2e/arrancar.sh: libra-pulse:e2e-actualizacion)
#   PULSE_CONSERVAR=1     no borra contenedor ni volúmenes al terminar
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import tarfile
import tempfile
import time
import uuid
import zipfile

import pytest

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
ACTIVADO = os.environ.get("PULSE_ACTUALIZACION") == "1"
pytestmark = pytest.mark.skipif(not ACTIVADO, reason="Prueba de actualización: exporta PULSE_ACTUALIZACION=1")

TAG_ANTIGUO = "v1.0.75"
IMAGEN_ANTIGUA = os.environ.get("PULSE_IMAGEN_ANTIGUA", "")
IMAGEN_NUEVA = os.environ.get("PULSE_IMAGEN_NUEVA", "")
SUFIJO = uuid.uuid4().hex[:8]
CONTENEDOR = f"pulse-actualizacion-{SUFIJO}"
VOL_DATOS = f"pulse-actualizacion-datos-{SUFIJO}"
VOL_RECURSOS = f"pulse-actualizacion-recursos-{SUFIJO}"
ADMIN = ("admin", "e2e-Admin-1")
ENTORNO = {
    # Lo que pasa GALUPDATE (parámetros de GAL_TELEMETRY y <env> del XML)
    "DOCKERIZADO": "true",
    "GRAFANA_ADMIN_USER": ADMIN[0],
    "GRAFANA_ADMIN_PASSWORD": ADMIN[1],
    "GRAFANA_HMAC_SECRET": "e2e-hmac",
}

UID_RECURSO = "e2e-actualizacion-recurso"
UID_API = "e2e-actualizacion-api"
BD_FICTICIA = "BDACTUALIZACION"
YAML_ORACLE = (
    "# oracle-databases.yaml como lo desplegaba GALUPDATE (<archivo>)\n"
    "databases:\n"
    f"  {BD_FICTICIA}:\n"
    "    url: 127.0.0.1:1/PULSEUPG\n"
    "    username: pulse_e2e\n"
    "    password: ficticia-e2e\n"
)
RUTA_YAML_ANTIGUA = "/etc/oracle-exporter/oracle-databases.yaml"
RUTA_YAML = "/data/oracle-exporter/oracle-databases.yaml"
MARCA_INICIO = "/data/grafana/.inicio-pulse-migrado"
# dashboards.yaml de la 1.0.75: una instalación que lo subió como <archivo> lo
# sigue recibiendo de GALUPDATE en cada arranque (PK_DOCKERS.carga_archivos_en_container)
RUTA_DASHBOARDS_YAML = "/etc/grafana/provisioning/dashboards/dashboards.yaml"
RUTA_DASHBOARDS_YAML_TAG = "configs/grafana/provisioning/dashboards/dashboards.yaml"

# Carpetas que solo crean los providers nuevos de dashboards.yaml
CARPETAS_NUEVAS = {"Galileo", "Portal Galileo", "LRS", "Oracle", "Forms y Reports", "Sondas", "Ayuda",
                   "Personalizadas"}


# ── Utilidades ────────────────────────────────────────────────────────────────

def _cmd(*args, check=True, entrada=None, timeout=1800):
    r = subprocess.run(list(args), capture_output=True, input=entrada, timeout=timeout,
                       text=True, encoding="utf-8", errors="replace")
    if check and r.returncode != 0:
        raise AssertionError(f"{' '.join(args)} -> {r.returncode}: {r.stdout}{r.stderr}")
    return r


def docker_exec(*cmd, check=True, entrada=None):
    pre = ["docker", "exec"] + (["-i"] if entrada is not None else []) + [CONTENEDOR]
    return _cmd(*pre, *cmd, check=check, entrada=entrada, timeout=120)


def codigo(url, metodo="GET"):
    r = docker_exec("curl", "-s", "-o", "/dev/null", "--max-time", "10", "-X", metodo, "-w", "%{http_code}", url,
                    check=False)
    try:
        return int(r.stdout.strip() or 0)
    except ValueError:
        return 0


def get_json(url, *params):
    args = ["curl", "-sf", "--max-time", "20", "-G", url]
    for p in params:
        args += ["--data-urlencode", p]
    return json.loads(docker_exec(*args).stdout)


def api(metodo, ruta, cuerpo=None):
    """API de Grafana como admin, desde dentro del contenedor. Devuelve (código, json o texto).
    En el primer minuto tras arrancar, Grafana aprovisiona decenas de dashboards y
    su SQLite responde a veces 500 sqlstore.max-retries-reached (SQLITE_BUSY), también
    en una instalación nueva: esos 500 se reintentan hasta 2 min."""
    cmd = ["curl", "-s", "-X", metodo, "-u", f"{ADMIN[0]}:{ADMIN[1]}", "-w", "\n%{http_code}", "--max-time", "20"]
    if cuerpo is not None:
        cmd += ["-H", "Content-Type: application/json", "-d", json.dumps(cuerpo)]
    limite = time.monotonic() + 120
    while True:
        r = docker_exec(*cmd, f"http://127.0.0.1:3000{ruta}", check=False)
        texto, _, cod = r.stdout.rpartition("\n")
        try:
            datos = json.loads(texto)
        except ValueError:
            datos = texto
        ocupada = cod == "500" and "max-retries-reached" in texto
        if not ocupada or time.monotonic() >= limite:
            return int(cod or 0), datos
        time.sleep(5)


def esperar(condicion, segundos, mensaje):
    limite = time.monotonic() + segundos
    while True:
        try:
            if condicion():
                return
        except Exception:  # noqa: BLE001 - un fallo transitorio cuenta como "todavía no"
            pass
        if time.monotonic() >= limite:
            raise AssertionError(f"{mensaje}\n{_diagnostico()}")
        time.sleep(3)


def _diagnostico():
    r = _cmd("docker", "logs", "--tail", "40", CONTENEDOR, check=False)
    s = _cmd("docker", "exec", CONTENEDOR, "sh", "-c",
             "supervisorctl status 2>/dev/null; tail -n 20 /var/log/supervisor/*.err 2>/dev/null", check=False)
    return f"--- docker logs ---\n{r.stdout}{r.stderr}\n--- supervisor ---\n{s.stdout}"


def _bash():
    git_bash = r"C:\Program Files\Git\bin\bash.exe"
    if os.name == "nt" and os.path.exists(git_bash):
        return git_bash
    return shutil.which("bash") or "bash"


# ── Imágenes ──────────────────────────────────────────────────────────────────

def _existe_imagen(imagen):
    return _cmd("docker", "image", "inspect", imagen, check=False).returncode == 0


def asegurar_tag():
    if _cmd("git", "-C", RAIZ, "rev-parse", "-q", "--verify", f"refs/tags/{TAG_ANTIGUO}", check=False).returncode:
        _cmd("git", "-C", RAIZ, "fetch", "--depth", "1", "origin", f"refs/tags/{TAG_ANTIGUO}:refs/tags/{TAG_ANTIGUO}")


def fichero_del_tag(ruta):
    asegurar_tag()
    return _cmd("git", "-C", RAIZ, "-c", "core.autocrlf=false", "show", f"{TAG_ANTIGUO}:{ruta}").stdout


def construir_imagen_antigua():
    """Imagen de la 1.0.75 construida con el Dockerfile del tag, como GALUPDATE.
    Ese Dockerfile descarga libra_pulse.zip de S3, que hoy es el de beta: se
    sustituye por el ZIP con los ficheros del propio tag."""
    imagen = f"libra-pulse:{TAG_ANTIGUO}-actualizacion"
    if _existe_imagen(imagen):
        return imagen
    asegurar_tag()
    # Sin conversión de finales de línea: el tar lleva los ficheros tal como están en git (LF)
    tar = subprocess.run(["git", "-C", RAIZ, "-c", "core.autocrlf=false", "archive", "--format=tar", TAG_ANTIGUO],
                         capture_output=True, check=True).stdout
    with tempfile.TemporaryDirectory(prefix="pulse-1075-") as ctx:
        with tarfile.open(fileobj=io.BytesIO(tar)) as t:
            t.extractall(ctx, filter="data")
        with zipfile.ZipFile(os.path.join(ctx, "libra_pulse.zip"), "w", zipfile.ZIP_DEFLATED) as z:
            for base in ("configs", "supervisord.conf", "entrypoint.sh"):
                ruta = os.path.join(ctx, base)
                if os.path.isfile(ruta):
                    z.write(ruta, base)
                    continue
                for d, _, ficheros in os.walk(ruta):
                    for f in ficheros:
                        completo = os.path.join(d, f)
                        z.write(completo, os.path.relpath(completo, ctx).replace(os.sep, "/"))
        dockerfile = os.path.join(ctx, "Dockerfile")
        with open(dockerfile, encoding="utf-8", newline="") as f:
            texto = f.read()
        texto, n = re.subn(r'RUN wget -q \\\n\s+"[^"]*libra_pulse\.zip[^"]*" \\\n\s+-O /tmp/libra_pulse\.zip && \\\n',
                           "COPY libra_pulse.zip /tmp/libra_pulse.zip\nRUN ", texto)
        assert n == 1, "No se encuentra la descarga de libra_pulse.zip en el Dockerfile de la 1.0.75"
        texto = texto.replace('"Libra Pulse v0.0.0"', f'"Libra Pulse {TAG_ANTIGUO}"')
        with open(dockerfile, "w", encoding="utf-8", newline="") as f:
            f.write(texto)
        print(f"\n[actualizacion] Construyendo {imagen} del tag {TAG_ANTIGUO} (tarda varios minutos)...", flush=True)
        _cmd("docker", "build", "-t", imagen, ctx, timeout=3600)
    return imagen


def construir_imagen_nueva():
    imagen = "libra-pulse:e2e-actualizacion"
    print(f"\n[actualizacion] Construyendo {imagen} con tests/e2e/arrancar.sh...", flush=True)
    entorno = dict(os.environ, E2E_SOLO_CONSTRUIR="1", E2E_IMAGEN=imagen)
    r = subprocess.run([_bash(), os.path.join(RAIZ, "tests", "e2e", "arrancar.sh")], cwd=RAIZ, env=entorno,
                       timeout=3600)
    assert r.returncode == 0, "arrancar.sh no pudo construir la imagen nueva"
    return imagen


# ── Contenedor ────────────────────────────────────────────────────────────────

def crear(imagen):
    """Como GALUPDATE: contenedor nuevo con los mismos volúmenes. Sin puertos
    publicados (todo se comprueba desde dentro) para no chocar con otros bancos."""
    _cmd("docker", "rm", "-f", CONTENEDOR, check=False)
    args = ["docker", "create", "--name", CONTENEDOR, "-v", f"{VOL_DATOS}:/data", "-v", f"{VOL_RECURSOS}:/apps/resources"]
    for k, v in ENTORNO.items():
        args += ["-e", f"{k}={v}"]
    _cmd(*args, imagen)


def copiar_archivo(contenido, destino):
    """Como GALUPDATE con un <archivo>: lo copia en el contenedor creado, antes de arrancarlo."""
    with tempfile.TemporaryDirectory() as tmp:
        ruta = os.path.join(tmp, os.path.basename(destino))
        with open(ruta, "w", encoding="utf-8", newline="\n") as f:
            f.write(contenido)
        _cmd("docker", "cp", ruta, f"{CONTENEDOR}:{destino}")


def arrancar_y_esperar():
    _cmd("docker", "start", CONTENEDOR)
    # El primer arranque de una Grafana nueva sobre grafana.db antigua migra la BD: varios minutos
    # (en una máquina cargada, más de 10 min la primera vez)
    esperar(lambda: codigo("http://127.0.0.1:3000/api/health") == 200, 900, "Grafana no arranca")


def parar_y_borrar():
    # docker stop con el plazo por defecto (10 s), como el stop de GALUPDATE
    _cmd("docker", "stop", CONTENEDOR)
    logs = _cmd("docker", "logs", CONTENEDOR, check=False)
    _cmd("docker", "rm", CONTENEDOR)
    return logs.stdout + logs.stderr


def otlp(ruta, cuerpo):
    r = docker_exec("curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", "10", "-X", "POST",
                    "-H", "Content-Type: application/json", "-d", json.dumps(cuerpo), f"http://127.0.0.1:4318{ruta}")
    assert r.stdout.strip() == "200", f"OTLP {ruta} -> {r.stdout}"


def recurso(servicio):
    return {"attributes": [{"key": "service.name", "value": {"stringValue": servicio}}]}


def enviar_traza(nombre):
    trace_id = secrets.token_hex(16)
    ahora = time.time_ns()
    otlp("/v1/traces", {"resourceSpans": [{"resource": recurso("pulse-actualizacion"), "scopeSpans": [{"spans": [{
        "traceId": trace_id, "spanId": secrets.token_hex(8), "name": nombre, "kind": 2,
        "startTimeUnixNano": str(ahora - 5_000_000), "endTimeUnixNano": str(ahora)}]}]}]})
    esperar(lambda: codigo(f"http://127.0.0.1:3200/api/traces/{trace_id}") == 200, 120,
            f"La traza {nombre} no llega a Tempo")
    return trace_id


def bloques_tempo():
    r = docker_exec("sh", "-c", "find /data/tempo/blocks -name meta.json 2>/dev/null | wc -l", check=False)
    return int(r.stdout.strip() or 0)


def consulta_prometheus(expr, instante):
    datos = get_json("http://127.0.0.1:9090/api/v1/query", f"query={expr}", f"time={instante}")
    return datos["data"]["result"]


def consulta_loki(puerto, marca, desde, hasta):
    datos = get_json(f"http://127.0.0.1:{puerto}/loki/api/v1/query_range",
                     f'query={{job="pulse-actualizacion"}} |= "{marca}"',
                     f"start={desde}", f"end={hasta}", "limit=10")
    return datos["data"]["result"]


def dashboard_recurso():
    return {"uid": UID_RECURSO, "title": "E2E actualización · recurso", "schemaVersion": 39, "panels": [],
            "time": {"from": "now-1h", "to": "now"}}


# ── Escenario ─────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def escenario():
    imagen_antigua = IMAGEN_ANTIGUA or construir_imagen_antigua()
    imagen_nueva = IMAGEN_NUEVA or construir_imagen_nueva()
    for v in (VOL_DATOS, VOL_RECURSOS):
        _cmd("docker", "volume", "create", v)
    datos = {"imagen_antigua": imagen_antigua, "imagen_nueva": imagen_nueva}
    try:
        # ── 1. Instalación existente: 1.0.75 ──
        print(f"\n[actualizacion] Arrancando {imagen_antigua}...", flush=True)
        crear(imagen_antigua)
        arrancar_y_esperar()

        docker_exec("sh", "-c", "cat > /apps/resources/e2e-actualizacion.json",
                    entrada=json.dumps(dashboard_recurso()))
        esperar(lambda: api("GET", f"/api/dashboards/uid/{UID_RECURSO}")[0] == 200, 120,
                "La 1.0.75 no carga el dashboard de /apps/resources")
        cod, resp = api("POST", "/api/dashboards/db", {"dashboard": {
            "uid": UID_API, "title": "E2E actualización · guardado", "schemaVersion": 39, "panels": []},
            "overwrite": True})
        assert cod == 200, resp
        # Página de inicio que ponían las versiones anteriores (wizard antiguo)
        cod, resp = api("PATCH", "/api/org/preferences", {"homeDashboardUID": "galileo-overview"})
        assert cod == 200, resp

        # Traza ya en un bloque de Tempo (las de hace más de max_block_duration,
        # 5 min): /flush corta los bloques del ingester y los pasa al backend.
        datos["traza_bloque"] = enviar_traza("e2e-actualizacion-bloque")
        bloques = bloques_tempo()
        assert codigo("http://127.0.0.1:3200/flush", "POST") in (200, 204)
        esperar(lambda: bloques_tempo() > bloques, 120, "Tempo 2.x no escribe el bloque tras /flush")
        # Traza reciente: solo en el WAL del ingester al parar el contenedor
        datos["traza_wal"] = enviar_traza("e2e-actualizacion-wal")

        valor = 1000 + secrets.randbelow(1000)
        otlp("/v1/metrics", {"resourceMetrics": [{"resource": recurso("pulse-actualizacion"), "scopeMetrics": [{
            "metrics": [{"name": "pulse_actualizacion_e2e", "gauge": {"dataPoints": [{
                "asDouble": valor, "timeUnixNano": str(time.time_ns())}]}}]}]}]})
        expr = '{__name__=~"pulse_actualizacion_e2e.*"}'
        esperar(lambda: consulta_prometheus(expr, time.time()), 120, "La métrica no llega a Prometheus")
        datos["metrica"] = (expr, time.time(), valor)

        marca = f"e2e-actualizacion-{uuid.uuid4().hex}"
        desde = time.time_ns() - 60_000_000_000
        otlp("/v1/logs", {"resourceLogs": [{"resource": recurso("pulse-actualizacion"), "scopeLogs": [{
            "logRecords": [{"timeUnixNano": str(time.time_ns()), "severityText": "INFO",
                            "body": {"stringValue": marca}}]}]}]})
        esperar(lambda: consulta_loki(3100, marca, desde, time.time_ns()), 120, "El log no llega a Loki")
        datos["log"] = (marca, desde)

        datos["logs_antigua"] = parar_y_borrar()

        # ── 2. Actualización a la imagen nueva, con los <archivo> de GALUPDATE ──
        print(f"\n[actualizacion] Actualizando a {imagen_nueva}...", flush=True)
        crear(imagen_nueva)
        copiar_archivo(YAML_ORACLE, RUTA_YAML_ANTIGUA)
        copiar_archivo(fichero_del_tag(RUTA_DASHBOARDS_YAML_TAG), RUTA_DASHBOARDS_YAML)
        arrancar_y_esperar()
        yield datos
    finally:
        if os.environ.get("PULSE_CONSERVAR") == "1":
            print(f"\n[actualizacion] Se conservan {CONTENEDOR}, {VOL_DATOS} y {VOL_RECURSOS}.")
        else:
            _cmd("docker", "rm", "-f", CONTENEDOR, check=False)
            _cmd("docker", "volume", "rm", "-f", VOL_DATOS, VOL_RECURSOS, check=False)


def logs_entrypoint():
    r = _cmd("docker", "logs", CONTENEDOR, check=False)
    return r.stdout + r.stderr


def estado_supervisor():
    """{programa: estado} de supervisorctl status."""
    r = docker_exec("supervisorctl", "status", check=False)
    return {linea.split()[0]: linea.split()[1] for linea in r.stdout.splitlines() if len(linea.split()) > 1}


def _comprobar_arranque_limpio():
    logs = logs_entrypoint()
    errores = [linea for linea in logs.splitlines() if "ERROR" in linea or "Traceback" in linea]
    assert not errores, "\n".join(errores)
    # STOPPED es un programa con autostart=false que nadie ha arrancado (pulse-oauth
    # sin PULSE_OAUTH_ACTIVO); FATAL, BACKOFF o EXITED son fallos.
    esperar(lambda: all(e in ("RUNNING", "STOPPED") for e in estado_supervisor().values()), 180,
            f"Hay programas caídos: {estado_supervisor()}")
    for prog in ("grafana", "loki", "prometheus", "tempo", "alloy", "nginx", "oracle-exporter"):
        assert estado_supervisor().get(prog) == "RUNNING", f"{prog}: {estado_supervisor()}"
    esperar(lambda: codigo("http://127.0.0.1/check") == 204, 180, "/check no da 204")


def _comprobar_tempo_sin_errores():
    err = docker_exec("sh", "-c", "cat /var/log/supervisor/tempo.err /var/log/supervisor/tempo.log 2>/dev/null",
                      check=False).stdout
    # "no jobs found": el backend-worker de Tempo 3 pregunta al planificador y no
    # hay compactaciones pendientes. Lo registra como error, pero es normal.
    graves = [linea for linea in err.splitlines()
              if re.search(r"level=(error|fatal)|panic|corrupt", linea, re.I) and "no jobs found" not in linea]
    assert not graves, "\n".join(graves[:20])


# ── Tras la actualización ─────────────────────────────────────────────────────

def test_la_1075_arranco_y_paro_sin_errores(escenario):
    errores = [linea for linea in escenario["logs_antigua"].splitlines() if "ERROR" in linea]
    assert not errores, "\n".join(errores)


def test_arranca_sin_errores_y_check_204(escenario):
    _comprobar_arranque_limpio()


def test_tempo_arranca_sin_errores(escenario):
    esperar(lambda: codigo("http://127.0.0.1:3200/ready") == 200, 180, "Tempo no está listo")
    _comprobar_tempo_sin_errores()


def test_tempo_conserva_las_trazas_en_bloques(escenario):
    traza = escenario["traza_bloque"]
    esperar(lambda: codigo(f"http://127.0.0.1:3200/api/traces/{traza}") == 200, 120,
            "Tempo 3 no encuentra la traza que la 1.0.75 dejó en un bloque")


def test_tempo_recibe_trazas_nuevas(escenario):
    enviar_traza("e2e-actualizacion-nueva")


def test_traza_del_wal_antiguo(escenario):
    """El WAL de los ingesters de Tempo 2.x (/data/tempo/wal) no lo lee Tempo 3,
    que usa el del live-store (/data/tempo/live-store). Lo que no llegó a un
    bloque al parar (los últimos minutos) se pierde. Se documenta: si deja de
    pasar, que alguien quite este xfail."""
    traza = escenario["traza_wal"]
    if codigo(f"http://127.0.0.1:3200/api/traces/{traza}") != 200:
        pytest.xfail("La traza que solo estaba en el WAL de Tempo 2.x se pierde al actualizar (esperado)")


def test_metricas_anteriores_siguen(escenario):
    expr, instante, valor = escenario["metrica"]
    res = consulta_prometheus(expr, instante)
    assert res, "Prometheus perdió la métrica de antes de la actualización"
    assert float(res[0]["value"][1]) == valor


def test_logs_anteriores_siguen(escenario):
    marca, desde = escenario["log"]
    # En la versión nueva Loki escucha por dentro en el 3101 (el 3100 es el push de nginx)
    esperar(lambda: consulta_loki(3101, marca, desde, time.time_ns()), 60,
            "Loki perdió el log de antes de la actualización")


def test_dashboards_del_cliente_siguen(escenario):
    cod, recurso_ = api("GET", f"/api/dashboards/uid/{UID_RECURSO}")
    assert cod == 200, recurso_
    assert recurso_["meta"].get("folderTitle") == "Personalizadas", recurso_["meta"]
    cod, guardado = api("GET", f"/api/dashboards/uid/{UID_API}")
    assert cod == 200, guardado


def test_providers_nuevos_aparecen(escenario):
    def carpetas():
        cod, lista = api("GET", "/api/folders?limit=1000")
        return {c["title"] for c in lista} if cod == 200 else set()
    esperar(lambda: CARPETAS_NUEVAS <= carpetas(), 120,
            f"Faltan carpetas de los providers nuevos: {sorted(CARPETAS_NUEVAS - carpetas())}")
    for uid in ("pulse-inicio", "oracle-resumen", "galileo-overview"):
        assert api("GET", f"/api/dashboards/uid/{uid}")[0] == 200, uid
    # El dashboard del cliente no se duplica (la 1.0.75 lo cargaba también por el
    # enlace dashboards/resources del provider galileo)
    cod, res = api("GET", "/api/search?query=E2E%20actualizaci%C3%B3n%20%C2%B7%20recurso")
    assert cod == 200 and len(res) == 1, res


def test_dashboards_yaml_antiguo_restaurado(escenario):
    assert "custom-resources" in fichero_del_tag(RUTA_DASHBOARDS_YAML_TAG)  # de verdad es el de la 1.0.75
    assert "se restaura el de la imagen" in logs_entrypoint()
    assert "name: personalizadas" in docker_exec("cat", RUTA_DASHBOARDS_YAML).stdout


def test_inicio_migrado_a_pulse_inicio(escenario):
    esperar(lambda: api("GET", "/api/org/preferences")[1].get("homeDashboardUID") == "pulse-inicio", 300,
            "La página de inicio no pasa a pulse-inicio")
    assert docker_exec("test", "-f", MARCA_INICIO, check=False).returncode == 0


def test_yaml_oracle_migrado_a_data(escenario):
    assert "Configuración Oracle migrada" in logs_entrypoint()
    contenido = docker_exec("cat", RUTA_YAML).stdout
    assert BD_FICTICIA in contenido
    assert docker_exec("stat", "-c", "%U %a", RUTA_YAML).stdout.strip() == "telemetry 600"
    assert "Exporter de Oracle activado" in logs_entrypoint()


# ── Segundo arranque: las migraciones no se repiten ───────────────────────────

@pytest.fixture(scope="module")
def reiniciado(escenario):
    # Alguien elige otra página de inicio: una de las que la migración cambiaría
    cod, resp = api("PATCH", "/api/org/preferences", {"homeDashboardUID": "galileo-overview"})
    assert cod == 200, resp
    parar_y_borrar()
    # GALUPDATE ya no despliega el <archivo> oracle-databases.yaml (obsoleto), pero
    # sí el dashboards.yaml antiguo que el cliente subió
    crear(escenario["imagen_nueva"])
    copiar_archivo(fichero_del_tag(RUTA_DASHBOARDS_YAML_TAG), RUTA_DASHBOARDS_YAML)
    arrancar_y_esperar()
    return escenario


def test_reinicio_arranca_sin_errores(reiniciado):
    _comprobar_arranque_limpio()
    esperar(lambda: codigo("http://127.0.0.1:3200/ready") == 200, 180, "Tempo no está listo")
    _comprobar_tempo_sin_errores()


def test_reinicio_no_repite_la_migracion_del_inicio(reiniciado):
    # Da tiempo al proceso del entrypoint que comprueba la página de inicio
    esperar(lambda: "Página de inicio comprobada" in logs_entrypoint(), 300,
            "El entrypoint no llega a comprobar la página de inicio")
    assert api("GET", "/api/org/preferences")[1].get("homeDashboardUID") == "galileo-overview"


def test_reinicio_conserva_el_yaml_sin_volver_a_migrar(reiniciado):
    assert "Configuración Oracle migrada" not in logs_entrypoint()
    assert BD_FICTICIA in docker_exec("cat", RUTA_YAML).stdout
    assert "Exporter de Oracle activado" in logs_entrypoint()


def test_reinicio_conserva_datos(reiniciado):
    assert codigo(f"http://127.0.0.1:3200/api/traces/{reiniciado['traza_bloque']}") == 200
    expr, instante, valor = reiniciado["metrica"]
    assert consulta_prometheus(expr, instante)
    for uid in (UID_RECURSO, UID_API, "pulse-inicio"):
        assert api("GET", f"/api/dashboards/uid/{uid}")[0] == 200, uid
