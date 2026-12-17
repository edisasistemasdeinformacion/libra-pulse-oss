# Endurecimiento del contenedor (revisión de seguridad), con Pulse arrancado:
# API de borrado de Loki cerrada y secretos solo en los programas que los usan.
# Los puertos (Grafana y Loki gRPC por loopback) están en test_puertos.py.
import subprocess
import uuid

import pytest

from conftest import IMAGEN, docker_exec, esperar

SECRETOS = ("GRAFANA_ADMIN_PASSWORD", "GRAFANA_HMAC_SECRET", "PULSE_SECRETO_INTERNO",
            "PULSE_SECRETO_OAUTH")


def _pid(*patron, contenedor=None):
    r = docker_exec("pgrep", *patron, check=False, contenedor=contenedor)
    pids = r.stdout.split()
    return pids[0] if pids else None


def _usuario(pid, contenedor=None):
    return docker_exec("stat", "-c", "%U", f"/proc/{pid}", contenedor=contenedor).stdout.strip()


def _entorno(pid, contenedor=None):
    # Como el dueño del proceso: el contenedor no da CAP_SYS_PTRACE a root para leer /proc de otro
    usuario = _usuario(pid, contenedor)
    cmd = ["cat", f"/proc/{pid}/environ"]
    if usuario != "root":
        cmd = ["runuser", "-u", usuario, "--"] + cmd
    entorno = docker_exec(*cmd, contenedor=contenedor).stdout.split("\0")
    return {v.split("=", 1)[0] for v in entorno if "=" in v}


def test_loki_rechaza_la_api_de_borrado_por_dentro():
    # Lo que haría un webhook de un Editor de Grafana a 127.0.0.1:3101
    url = "http://127.0.0.1:3101/loki/api/v1/delete?query=%7Bjob%3D~%22.%2B%22%7D&start=0"
    for metodo in ("POST", "PUT"):
        r = docker_exec("curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "-X", metodo,
                        "--max-time", "5", url, check=False)
        assert r.stdout.strip() in ("403", "404", "405"), (metodo, r.stdout)
    # La consulta de Loki sigue funcionando
    r = docker_exec("curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", "5",
                    "http://127.0.0.1:3101/ready", check=False)
    assert r.stdout.strip() == "200"


@pytest.mark.parametrize("patron", [
    ("-x", "supervisord"), ("-x", "loki"), ("-x", "prometheus"), ("-x", "tempo"), ("-x", "alloy"),
    ("-x", "grafana"), ("-x", "mcp-grafana"), ("-f", "sql_texto.py"),
])
def test_programas_sin_secretos(patron):
    pid = "1" if patron == ("-x", "supervisord") else _pid(*patron)
    assert pid, f"no está corriendo {patron}"
    assert not set(SECRETOS) & _entorno(pid), patron


@pytest.mark.parametrize("script,usuario,suyos", [
    ("servicio_config.py", "root", {"PULSE_SECRETO_INTERNO"}),
    ("informe_statspack.py", "telemetry", {"PULSE_SECRETO_INTERNO"}),
])
def test_programas_con_solo_sus_secretos(script, usuario, suyos):
    # pulse-oauth no arranca en este contenedor (sin PULSE_URL_PUBLICA, ver test_arranque.py):
    # se comprueba en el contenedor con OAuth de test_pulse_oauth_con_solo_sus_secretos
    pid = _pid("-f", script)
    assert pid, script
    assert _usuario(pid) == usuario
    entorno = _entorno(pid)
    assert suyos <= entorno, script
    assert not (set(SECRETOS) - suyos) & entorno, script


@pytest.fixture(scope="module")
def contenedor_oauth():
    """Segundo contenedor, de vida corta, con el login OAuth activo: PULSE_URL_PUBLICA y un
    PULSE_SECRETO_OAUTH dado (si no, se genera en /data/pulse-oauth y no va por el entorno).
    Sin puertos publicados ni espera a Grafana: solo hace falta que pulse-oauth esté RUNNING."""
    nombre = f"pulse-e2e-oauth-{uuid.uuid4().hex[:8]}"
    subprocess.run(["docker", "run", "-d", "--rm", "--name", nombre,
                    "-e", "GRAFANA_ADMIN_USER=admin", "-e", "GRAFANA_ADMIN_PASSWORD=e2e-Admin-1",
                    "-e", "GRAFANA_HMAC_SECRET=e2e-hmac",
                    "-e", "PULSE_URL_PUBLICA=https://pulse.example.com",
                    "-e", "PULSE_SECRETO_OAUTH=e2e-secreto-oauth-de-32-bytes-xx",
                    IMAGEN], check=True, capture_output=True)
    try:
        def en_marcha():
            r = docker_exec("supervisorctl", "status", "pulse-oauth", check=False, contenedor=nombre)
            return " RUNNING " in r.stdout
        esperar(en_marcha, 180, f"pulse-oauth no llega a RUNNING en {nombre}")
        yield nombre
    finally:
        subprocess.run(["docker", "rm", "-f", nombre], capture_output=True)


def test_pulse_oauth_con_solo_sus_secretos(contenedor_oauth):
    pid = _pid("-f", "python3 -m pulse_oauth", contenedor=contenedor_oauth)
    assert pid, "pulse-oauth no está corriendo"
    assert _usuario(pid, contenedor_oauth) == "telemetry"
    entorno = _entorno(pid, contenedor_oauth)
    suyos = {"PULSE_SECRETO_INTERNO", "PULSE_SECRETO_OAUTH"}
    assert suyos <= entorno
    assert not (set(SECRETOS) - suyos) & entorno
    # Con PULSE_SECRETO_OAUTH definido, supervisord (y lo que hereda su entorno) sigue sin secretos
    assert not set(SECRETOS) & _entorno("1", contenedor_oauth)


def test_secretos_en_ficheros_de_root():
    salida = docker_exec("stat", "-c", "%U:%G %a %n", "/run/pulse-secretos",
                         "/run/pulse-secretos/PULSE_SECRETO_INTERNO").stdout.splitlines()
    assert salida[0].startswith("root:root 700 ")
    assert salida[1].startswith("root:root 600 ")
    r = docker_exec("runuser", "-u", "telemetry", "--", "cat",
                    "/run/pulse-secretos/PULSE_SECRETO_INTERNO", check=False)
    assert r.returncode != 0


@pytest.mark.parametrize("ruta,destino", [("/config", "/config/"), ("/config/oracle/", "/login"),
                                          ("/", "/login"), ("/statspack/x", "/login")])
def test_redirecciones_relativas_detras_de_un_proxy(ruta, destino):
    # Como llegaría desde un proxy con HTTPS en el 8443: Location no puede llevar http:// ni otro puerto
    r = docker_exec("curl", "-s", "-o", "/dev/null", "-w", "%{http_code} %header{location}", "--max-time", "5",
                    "-H", "Host: pulse.example.com:8443", "-H", "X-Forwarded-Proto: https",
                    f"http://127.0.0.1{ruta}", check=False)
    codigo, _, location = r.stdout.strip().partition(" ")
    assert codigo in ("301", "302") and location == destino, (ruta, r.stdout)
