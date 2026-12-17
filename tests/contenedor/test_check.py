# Endpoint /check del check de servicio de GALUPDATE (PK_DOCKERS.check_servicio):
# 204 si todo está listo; 503 + <error><mensaje>No responde: ...</mensaje></error> si no.
# En los primeros 5 min de vida del contenedor reintenta los que fallan hasta 120 s
# antes de dar 503 (GALUPDATE lanza el check nada más arrancar el contenedor).
# Pasada esa ventana, un servicio caído da 503 al momento.
import concurrent.futures
import time
import xml.etree.ElementTree as ET

import subprocess

import pytest
import requests

from conftest import BASE, CONTENEDOR, docker_exec, esperar

URL = f"{BASE}/check"
CHECK_JS = "/etc/nginx/njs/check.js"
# Espera máxima de /check recién arrancado (PRESUPUESTO_MS de check.js) más margen.
# GALUPDATE corta a los 180 s (timeout HTTP de pk_galileo sin DOCKER_TIMEOUT_DIALOGO).
PRESUPUESTO_S = 120
LIMITE_S = PRESUPUESTO_S + 5
# Dentro de la ventana, un servicio caído reintenta hasta el tope de rondas
# (MAX_RONDAS = 20 con pausas de 5 s: unos 100 s si rechaza la conexión al
# momento) o hasta agotar el presupuesto, lo que llegue antes.
MINIMO_REINTENTANDO_S = 90
# Fuera de la ventana, el 503 es inmediato.
LIMITE_FUERA_S = 5


def _get(**kw):
    return requests.get(URL, timeout=LIMITE_S + 10, allow_redirects=False, **kw)


def _get_cronometrado():
    t0 = time.monotonic()
    r = _get()
    return r, time.monotonic() - t0


def esperar_check_204():
    esperar(lambda: _get().status_code == 204, 180, "/check no vuelve a 204")


def _mensaje(r):
    assert r.status_code == 503, f"{r.status_code}: {r.text}"
    assert r.headers.get("Content-Type", "").startswith("application/xml")
    return ET.fromstring(r.text).findtext("mensaje")


def _workers_nginx():
    """PID de los workers de nginx que están en el contenedor."""
    r = docker_exec("pgrep", "-f", "nginx: worker process", check=False)
    return set(r.stdout.split())


def _fijar_arranque(expresion):
    """Cambia ARRANQUE_MS de check.js (primera línea) y recarga nginx.
    expresion se evalúa en el sh del contenedor: '0' o '$(date +%s)000'.
    Vuelve cuando ya no queda ningún worker de antes de la recarga: solo los
    nuevos cargan el script cambiado (sin pausa fija, que en una máquina
    cargada puede no bastar)."""
    antes = _workers_nginx()
    docker_exec("sh", "-c",
                f'sed -i "1s/.*/var ARRANQUE_MS = {expresion};/" {CHECK_JS} && nginx -s reload')

    def solo_workers_nuevos():
        ahora = _workers_nginx()
        return bool(ahora) and not ahora & antes

    esperar(solo_workers_nuevos, 60, "nginx no cambió sus workers tras la recarga")


@pytest.fixture
def fuera_de_ventana():
    """check.js como si el contenedor llevara arrancado más de 5 min."""
    original = docker_exec("head", "-n", "1", CHECK_JS).stdout.strip()
    _fijar_arranque("0")
    yield
    _fijar_arranque(original.split("=", 1)[1].strip().rstrip(";"))


@pytest.fixture
def dentro_de_ventana():
    """check.js como si el contenedor acabara de arrancar."""
    original = docker_exec("head", "-n", "1", CHECK_JS).stdout.strip()
    _fijar_arranque("$(date +%s)000")
    yield
    _fijar_arranque(original.split("=", 1)[1].strip().rstrip(";"))


def test_check_recien_arrancado_espera_y_da_204():
    # Como GALUPDATE tras actualizar: PK_DOCKERS reintenta solo los fallos de
    # conexión (ORA-29273: puerto cerrado o el proxy de Docker que corta mientras
    # nginx no está arriba). La primera respuesta HTTP, con Grafana y Loki aún
    # arrancando, debe ser 204: sin reintentos del cliente por un 503.
    subprocess.run(["docker", "restart", CONTENEDOR], check=True, capture_output=True)
    limite = time.monotonic() + 120
    while True:
        try:
            r, transcurrido = _get_cronometrado()
            break
        except requests.ConnectionError:
            assert time.monotonic() < limite, "nginx no responde tras reiniciar"
            time.sleep(1)
    assert r.status_code == 204, f"{r.status_code} a los {transcurrido:.1f} s: {r.text}"
    assert transcurrido < LIMITE_S, f"/check tardó {transcurrido:.1f} s"


def test_check_todo_listo_204():
    esperar_check_204()
    r = _get()
    assert r.status_code == 204
    assert r.content == b""
    assert "Set-Cookie" not in r.headers


def test_check_head():
    esperar_check_204()
    r = requests.head(URL, timeout=10, allow_redirects=False)
    assert r.status_code == 204
    assert r.content == b""


def test_check_ignora_query():
    esperar_check_204()
    r = requests.get(f"{URL}?parametros=x", timeout=10, allow_redirects=False)
    assert r.status_code == 204


def test_check_ignora_credenciales():
    esperar_check_204()
    r = _get(headers={"X-WEBAUTH-USER": "admin", "Cookie": "libra_pulse_session=x; libra_pulse_auth=y"})
    assert r.status_code == 204


def test_check_post_405():
    r = requests.post(URL, timeout=10, allow_redirects=False)
    assert r.status_code == 405
    assert r.headers.get("Allow") == "GET, HEAD"


def test_check_servicio_parado_reintenta_dentro_de_la_ventana(dentro_de_ventana):
    esperar_check_204()
    docker_exec("supervisorctl", "stop", "tempo")
    try:
        r, transcurrido = _get_cronometrado()
        assert _mensaje(r) == "No responde: tempo"
        # Si tarda menos, no ha reintentado hasta agotar el presupuesto
        assert transcurrido >= MINIMO_REINTENTANDO_S, f"/check tardó solo {transcurrido:.1f} s"
        assert transcurrido < LIMITE_S, f"/check tardó {transcurrido:.1f} s"
    finally:
        docker_exec("supervisorctl", "start", "tempo", check=False)
        esperar_check_204()


def test_check_servicio_parado_fuera_de_la_ventana_al_momento(fuera_de_ventana):
    esperar_check_204()
    docker_exec("supervisorctl", "stop", "tempo")
    try:
        r, transcurrido = _get_cronometrado()
        assert _mensaje(r) == "No responde: tempo"
        assert transcurrido < LIMITE_FUERA_S, f"/check tardó {transcurrido:.1f} s"
    finally:
        docker_exec("supervisorctl", "start", "tempo", check=False)
        esperar_check_204()


def test_check_varios_parados_en_orden(fuera_de_ventana):
    esperar_check_204()
    docker_exec("supervisorctl", "stop", "alloy", "loki")
    try:
        assert _mensaje(_get()) == "No responde: loki, alloy"
    finally:
        docker_exec("supervisorctl", "start", "loki", "alloy", check=False)
        esperar_check_204()


def test_check_servicio_colgado_responde_a_tiempo(dentro_de_ventana):
    # Un servicio que acepta la conexión pero no contesta no puede bloquear el
    # check: cada consulta interna corta a los 3 s y el total, en el presupuesto.
    esperar_check_204()
    pid = docker_exec("supervisorctl", "pid", "prometheus").stdout.strip()
    docker_exec("kill", "-STOP", pid)
    try:
        r, transcurrido = _get_cronometrado()
        assert "prometheus" in _mensaje(r)
        assert transcurrido < LIMITE_S, f"/check tardó {transcurrido:.1f} s"
    finally:
        docker_exec("kill", "-CONT", pid, check=False)
        esperar_check_204()


def test_check_limita_las_peticiones_simultaneas(dentro_de_ventana):
    # /check no lleva autenticación y, recién arrancado, retiene cada petición
    # hasta el presupuesto: más de 10 a la vez reciben 429 al momento.
    esperar_check_204()
    docker_exec("supervisorctl", "stop", "tempo")
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=15) as pool:
            futuros = [pool.submit(_get_cronometrado) for _ in range(15)]
            resultados = [f.result() for f in futuros]
        codigos = [r.status_code for r, _ in resultados]
        rechazadas = [t for r, t in resultados if r.status_code == 429]
        retenidas = [r for r, _ in resultados if r.status_code == 503]
        # Como mucho 10 retenidas a la vez; el resto, 429. No se exige el reparto
        # exacto 10/5: otra conexión a /check que siga abierta (un sondeo del banco,
        # una petición lenta en cerrarse) ocupa un hueco y deja una retenida menos.
        assert set(codigos) <= {429, 503}, codigos
        assert 5 <= len(retenidas) <= 10, codigos
        assert len(rechazadas) >= 1, codigos
        assert max(rechazadas) < LIMITE_FUERA_S
    finally:
        docker_exec("supervisorctl", "start", "tempo", check=False)
        esperar_check_204()
