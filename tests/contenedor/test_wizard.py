# Wizard de BD Oracle por el auth proxy (issue #68): guardar y aplicar desde el
# camino de LIBRA. Va el último (orden alfabético de los ficheros): deja Oracle
# configurado un momento y otros tests comprueban el exporter sin configurar.
import requests

from conftest import BASE, api_admin, docker_exec
from test_login_web import sesion_libra

BD = {"nombre": "e2e68", "url": "127.0.0.1:1/E2E", "username": "PULSE_MON", "password": "ficticia"}


def _guardar(sesion, bases, **extra):
    # como la página: con la versión del fichero que devuelve api/bd
    version = sesion.get(f"{BASE}/config/oracle/api/bd", timeout=10).json()["version"]
    return sesion.post(f"{BASE}/config/oracle/api/guardar",
                       json={"bases": bases, "version": version, **extra},
                       headers={"Origin": BASE}, timeout=120)


def test_wizard_guardar_y_aplicar():
    s = sesion_libra()
    # aplicar() deja Inicio como página de inicio si la puso Pulse: así se ve que su llamada
    # a Grafana (entrada interna con el auth proxy) funciona
    # Sin la marca de migración, como en una instalación anterior
    docker_exec("rm", "-f", "/data/grafana/.inicio-pulse-migrado")
    assert api_admin("PATCH", "/api/org/preferences", {"homeDashboardUID": "oracle-resumen"}).status_code == 200
    try:
        r = _guardar(s, [BD])
        assert r.status_code == 200, r.text
        assert r.json().get("ok") is True, r.json()
        assert api_admin("GET", "/api/org/preferences").json().get("homeDashboardUID") == "pulse-inicio"
        nombres = [b.get("nombre") for b in s.get(f"{BASE}/config/oracle/api/bd", timeout=10).json()["bases"]]
        assert nombres == ["e2e68"]
    finally:
        # una lista vacía sin confirmar no borra nada
        r = _guardar(s, [])
        assert r.status_code == 400, r.text
        r = _guardar(s, [], vaciar=True)
        assert r.status_code == 200 and r.json().get("ok") is True, r.text


def test_wizard_sin_identidad_no_guarda():
    r = requests.post(f"{BASE}/config/oracle/api/guardar", json={"bases": [BD]},
                      headers={"Origin": BASE, "X-WEBAUTH-USER": "admin"}, timeout=30, allow_redirects=False)
    assert r.status_code in (302, 401)
