# Arranque del contenedor: entrypoint, supervisor, usuarios y salud de cada servicio.
import subprocess
import uuid

import pytest
import requests

from conftest import (BASE, IMAGEN, SERVICIOS_INTERNOS, codigo_interno, docker_exec, esperar,
                      python_con_secreto_interno)

ENV_VALIDO = {
    "GRAFANA_ADMIN_USER": "admin",
    "GRAFANA_ADMIN_PASSWORD": "e2e-Admin-1",
    "GRAFANA_HMAC_SECRET": "e2e-hmac",
}


@pytest.mark.parametrize("quitar,poner", [
    ("GRAFANA_ADMIN_USER", {}),
    ("GRAFANA_HMAC_SECRET", {}),
    (None, {"GRAFANA_ADMIN_PASSWORD": "admin"}),
], ids=["sin_admin_user", "sin_hmac_secret", "password_admin"])
def test_entrypoint_rechaza_configuracion_invalida(quitar, poner):
    env = {**ENV_VALIDO, **poner}
    env.pop(quitar, None)
    # Con nombre: si el entrypoint dejara de rechazarla, el timeout mata al
    # cliente de docker pero no al contenedor, y hay que borrarlo
    nombre = f"pulse-e2e-invalida-{uuid.uuid4().hex[:8]}"
    args = ["docker", "run", "--rm", "--name", nombre]
    for k, v in env.items():
        args += ["-e", f"{k}={v}"]
    try:
        r = subprocess.run(args + [IMAGEN], capture_output=True, text=True, timeout=120)
    finally:
        subprocess.run(["docker", "rm", "-f", nombre], capture_output=True)
    assert r.returncode != 0
    assert "[entrypoint] ERROR" in r.stdout + r.stderr


# Sin PULSE_URL_PUBLICA el login OAuth del MCP está desactivado y pulse-oauth no
# arranca (autostart=PULSE_OAUTH_ACTIVO).
SIN_ARRANCAR_SIN_OAUTH = {"pulse-oauth"}


def _estado_supervisor():
    lineas = docker_exec("supervisorctl", "status", check=False).stdout.strip().splitlines()
    return {l.split()[0]: l for l in lineas if l.strip()}


def test_programas_de_supervisor_running():
    def listos():
        estado = _estado_supervisor()
        return all(" RUNNING " in l for p, l in estado.items() if p not in SIN_ARRANCAR_SIN_OAUTH)
    esperar(listos, 60, "No todos los programas de supervisor están en RUNNING")
    estado = _estado_supervisor()
    assert len(estado) >= 9, estado
    for programa in SIN_ARRANCAR_SIN_OAUTH:
        assert "STOPPED" in estado[programa] and "Not started" in estado[programa], estado[programa]


PROGRAMAS_TELEMETRY = ["loki", "prometheus", "tempo", "grafana", "alloy", "grafana-mcp", "oracle-exporter"]


@pytest.mark.parametrize("programa", PROGRAMAS_TELEMETRY)
def test_programa_corre_como_telemetry(programa):
    # Sin ps: la imagen no trae procps.
    pid = docker_exec("supervisorctl", "pid", programa).stdout.strip()
    assert pid.isdigit() and pid != "0", f"{programa}: pid {pid!r}"
    assert docker_exec("stat", "-c", "%U", f"/proc/{pid}").stdout.strip() == "telemetry"


@pytest.mark.parametrize("servicio,url", SERVICIOS_INTERNOS, ids=[s for s, _ in SERVICIOS_INTERNOS])
def test_servicio_listo(servicio, url):
    esperar(lambda: codigo_interno(url) == 200, 120, f"{servicio} no está listo ({url})")


def test_nginx_responde():
    assert requests.get(f"{BASE}/login", timeout=10).status_code == 200


def test_pagina_de_inicio_es_pulse_inicio():
    # El entrypoint corrige la preferencia de la organización con Grafana ya
    # levantado (en segundo plano): se espera a que la deje en pulse-inicio.
    from conftest import api_admin

    def es_inicio():
        pref = api_admin("GET", "/api/org/preferences").json()
        home = api_admin("GET", "/api/dashboards/home").json()
        uid_home = home.get("dashboard", {}).get("uid") or home.get("redirectUri", "")
        return pref.get("homeDashboardUID") == "pulse-inicio" and "pulse-inicio" in uid_home

    esperar(es_inicio, 120, "/api/dashboards/home no lleva a pulse-inicio")


def test_pagina_de_inicio_migrada_respeta_la_elegida():
    # La migración a pulse-inicio se hace una sola vez (marca en /data): después,
    # una elección deliberada de oracle-resumen no la deshacen ni el arranque ni
    # el wizard (los dos llaman a Sistema.dashboard_inicio).
    from conftest import api_admin

    esperar(lambda: docker_exec("test", "-f", "/data/grafana/.inicio-pulse-migrado",
                                check=False).returncode == 0,
            120, "no se creó la marca de la migración de la página de inicio")
    assert api_admin("PUT", "/api/org/preferences",
                     {"homeDashboardUID": "oracle-resumen"}).status_code == 200
    try:
        python_con_secreto_interno("import sys; sys.path.insert(0, '/opt/oracle-exporter'); "
                                   "from aplicar_config import Sistema; Sistema().dashboard_inicio()")
        pref = api_admin("GET", "/api/org/preferences").json()
        assert pref.get("homeDashboardUID") == "oracle-resumen"
    finally:
        api_admin("PUT", "/api/org/preferences", {"homeDashboardUID": "pulse-inicio"})
