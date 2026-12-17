# Tests del contenedor de Pulse arrancado (capa e2e de tests/e2e/arrancar.sh).
# Solo se ejecutan con PULSE_CONTENEDOR=1; necesitan Docker y bash.
#   PULSE_CONTENEDOR=1 python -m pytest tests/contenedor -q
import json
import os
import shutil
import subprocess
import time

import pytest

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
# Mismas variables que tests/e2e/arrancar.sh, para no pisar el banco de otra sesión
PUERTO = os.environ.get("E2E_PUERTO", "18080")
BASE = f"http://localhost:{PUERTO}"
CONTENEDOR = os.environ.get("E2E_CONTENEDOR", "pulse-e2e")
IMAGEN = os.environ.get("E2E_IMAGEN", "libra-pulse:e2e")
ADMIN = ("admin", "e2e-Admin-1")
HMAC_SECRET = "e2e-hmac"

# Servicios que comprueba /check, en el orden en que los nombra.
SERVICIOS_INTERNOS = [
    ("grafana", "http://127.0.0.1:3000/api/health"),
    ("loki", "http://127.0.0.1:3101/ready"),
    ("prometheus", "http://127.0.0.1:9090/-/ready"),
    ("tempo", "http://127.0.0.1:3200/ready"),
    ("alloy", "http://127.0.0.1:12345/-/ready"),
]

ACTIVADO = os.environ.get("PULSE_CONTENEDOR") == "1"


def pytest_collection_modifyitems(config, items):
    if ACTIVADO:
        return
    saltar = pytest.mark.skip(reason="Tests del contenedor: exporta PULSE_CONTENEDOR=1")
    raiz = os.path.dirname(__file__)
    for item in items:
        if str(item.fspath).startswith(raiz + os.sep):
            item.add_marker(saltar)


def _bash():
    # En Windows, "bash" del PATH puede ser el de WSL: se prefiere el de Git.
    git_bash = r"C:\Program Files\Git\bin\bash.exe"
    if os.name == "nt" and os.path.exists(git_bash):
        return git_bash
    return shutil.which("bash") or "bash"


@pytest.fixture(scope="session", autouse=True)
def pulse(request):
    if not ACTIVADO:
        yield None
        return
    r = subprocess.run([_bash(), os.path.join(RAIZ, "tests", "e2e", "arrancar.sh")], cwd=RAIZ)
    if r.returncode != 0:
        pytest.fail(f"arrancar.sh no pudo arrancar el contenedor {CONTENEDOR}")
    yield CONTENEDOR
    # Con fallos se conserva para poder ver sus logs (docker logs <contenedor>).
    if request.session.testsfailed:
        print(f"\n[contenedor] Hay fallos: se conserva {CONTENEDOR} para revisar sus logs.")
        return
    subprocess.run(["docker", "rm", "-f", CONTENEDOR], capture_output=True)


def docker_exec(*cmd, check=True, contenedor=None):
    """Ejecuta un comando dentro del contenedor (por defecto, el de la sesión) y devuelve el
    CompletedProcess (texto)."""
    r = subprocess.run(["docker", "exec", contenedor or CONTENEDOR, *cmd], capture_output=True,
                       text=True, encoding="utf-8", errors="replace")
    if check and r.returncode != 0:
        raise AssertionError(f"docker exec {' '.join(cmd)} -> {r.returncode}: {r.stdout}{r.stderr}")
    return r


def python_con_secreto_interno(codigo, check=True):
    """python3 -c codigo dentro del contenedor con PULSE_SECRETO_INTERNO, el secreto de la entrada
    interna a Grafana (127.0.0.1:3001). Se lee de /run/pulse-secretos (600 root): ya no está en el
    entorno de supervisord y docker exec, de todas formas, no lo heredaría."""
    return docker_exec("sh", "-c", 'PULSE_SECRETO_INTERNO="$(cat /run/pulse-secretos/PULSE_SECRETO_INTERNO)"; '
                       'export PULSE_SECRETO_INTERNO; exec python3 -c "$0"', codigo, check=check)


def codigo_interno(url):
    """Código HTTP de url pedido desde dentro del contenedor; 0 si no conecta."""
    r = docker_exec("curl", "-s", "-o", "/dev/null", "--max-time", "5", "-w", "%{http_code}", url, check=False)
    try:
        return int(r.stdout.strip() or 0)
    except ValueError:
        return 0


def esperar(condicion, segundos, mensaje):
    """Sondea condicion() cada 2 s hasta que sea cierta o se agote el tiempo."""
    limite = time.monotonic() + segundos
    while True:
        try:
            if condicion():
                return
        except Exception:  # noqa: BLE001 - un fallo transitorio cuenta como "todavía no"
            pass
        if time.monotonic() >= limite:
            pytest.fail(mensaje)
        time.sleep(2)


def esperar_salud():
    esperar(lambda: codigo_interno("http://127.0.0.1:3000/api/health") == 200, 180,
            "Grafana no responde en /api/health")


class Respuesta:
    def __init__(self, status_code, text):
        self.status_code = status_code
        self.text = text

    def json(self):
        return json.loads(self.text)


def api_admin(metodo, ruta, json_cuerpo=None):
    """Llamada a la API de Grafana como admin, desde dentro del contenedor."""
    cmd = ["curl", "-s", "-X", metodo, "-u", f"{ADMIN[0]}:{ADMIN[1]}", "-w", "\n%{http_code}"]
    if json_cuerpo is not None:
        cmd += ["-H", "Content-Type: application/json", "-d", json.dumps(json_cuerpo)]
    r = docker_exec(*cmd, f"http://127.0.0.1:3000{ruta}", check=False)
    cuerpo, _, codigo = r.stdout.rpartition("\n")
    return Respuesta(int(codigo or 0), cuerpo)
