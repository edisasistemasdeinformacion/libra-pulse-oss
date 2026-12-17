# Wizard pendiente y entrada por /login (issue #67): con Oracle sin configurar,
# location = / lleva al wizard a un Admin de Grafana que entra por /login; un
# Viewer, o cualquiera si pulse-config no responde, sigue a Grafana.
import pytest

from conftest import ADMIN, BASE, docker_exec, esperar
from test_login_web import sesion_de, sesion_uxiop

BANDERA = "/run/pulse-config/wizard-pendiente"
OMITIDO = "/data/oracle-exporter/.wizard-omitido"
DBS = "/data/oracle-exporter/oracle-databases.yaml"


def _existe(ruta):
    return docker_exec("test", "-e", ruta, check=False).returncode == 0


@pytest.fixture
def wizard_pendiente():
    """Oracle sin configurar y con la bandera, como en una instalación nueva;
    al terminar deja la bandera y la marca de omitido como estaban."""
    if _existe(DBS):
        pytest.skip("el banco ya tiene Oracle configurado")
    habia_bandera, habia_omitido = _existe(BANDERA), _existe(OMITIDO)
    docker_exec("rm", "-f", OMITIDO)
    docker_exec("touch", BANDERA)
    yield
    if not habia_bandera:
        docker_exec("rm", "-f", BANDERA)
    if habia_omitido:
        docker_exec("touch", OMITIDO)


def _raiz(sesion):
    return sesion.get(f"{BASE}/", timeout=30, allow_redirects=False)


def _al_wizard(r):
    return r.status_code == 302 and r.headers.get("Location", "").endswith("/config/oracle/")


def test_admin_de_login_va_al_wizard(wizard_pendiente):
    r = _raiz(sesion_de(*ADMIN))
    assert _al_wizard(r), (r.status_code, r.headers.get("Location"))


def test_viewer_de_login_sigue_a_grafana(wizard_pendiente):
    r = _raiz(sesion_uxiop())
    assert r.status_code == 200, (r.status_code, r.headers.get("Location"))


def test_sin_bandera_el_admin_sigue_a_grafana(wizard_pendiente):
    docker_exec("rm", "-f", BANDERA)
    r = _raiz(sesion_de(*ADMIN))
    assert r.status_code == 200, (r.status_code, r.headers.get("Location"))


def test_pulse_config_caido_el_admin_sigue_a_grafana(wizard_pendiente):
    s = sesion_de(*ADMIN)
    docker_exec("supervisorctl", "stop", "pulse-config")
    try:
        r = _raiz(s)
        assert r.status_code == 200, (r.status_code, r.headers.get("Location"))
    finally:
        docker_exec("supervisorctl", "start", "pulse-config", check=False)
    esperar(lambda: _al_wizard(_raiz(s)), 60, "pulse-config no vuelve a responder")
