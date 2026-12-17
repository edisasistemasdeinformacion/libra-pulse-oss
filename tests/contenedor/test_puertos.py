# Puertos publicados del contenedor: el 3100 solo admite el push a Loki y el
# resto de APIs sin autenticación (Loki, Prometheus, Tempo, Alloy UI) solo
# escuchan por loopback.
#
# Las peticiones "de fuera" se hacen desde dentro del contenedor contra su IP
# de red (no 127.0.0.1): es lo mismo que recibe un puerto publicado con -p.
import json
import time
import urllib.parse
import uuid

import pytest

from conftest import api_admin, docker_exec, esperar

RUTA_PUSH = "/loki/api/v1/push"


def _ip():
    ip = docker_exec("hostname", "-i").stdout.split()[0]
    assert not ip.startswith("127."), ip
    return ip


def _codigo(metodo, url, cuerpo=None, cabeceras=()):
    # --path-as-is: curl no normaliza /../ ni //, llegan tal cual a nginx
    cmd = ["curl", "-s", "--path-as-is", "-o", "/dev/null", "--max-time", "5", "-w", "%{http_code}"]
    cmd += ["-I"] if metodo == "HEAD" else ["-X", metodo]
    for c in cabeceras:
        cmd += ["-H", c]
    if cuerpo is not None:
        cmd += ["--data-binary", cuerpo]
    r = docker_exec(*cmd, url, check=False)
    try:
        return int(r.stdout.strip() or 0)
    except ValueError:
        return 0


def _push_json(ip, job, marca):
    cuerpo = json.dumps({"streams": [{
        "stream": {"job": job, "host": "pulse-e2e-kit"},
        "values": [[str(time.time_ns()), f"{marca} nivel=INFO"]],
    }]})
    return _codigo("POST", f"http://{ip}:3100{RUTA_PUSH}", cuerpo, ("Content-Type: application/json",))


def _visto_por_grafana(selector, marca):
    """Busca el log con la API de consultas de Grafana (datasource Loki, uid loki)."""
    ahora = int(time.time() * 1000)
    r = api_admin("POST", "/api/ds/query", {
        "from": str(ahora - 10 * 60 * 1000), "to": str(ahora + 60 * 1000),
        "queries": [{"refId": "A", "datasource": {"uid": "loki"},
                     "expr": f'{selector} |= "{marca}"', "queryType": "range", "maxLines": 10}],
    })
    if r.status_code != 200:
        return False
    return marca in r.text


def test_push_permitido_y_grafana_lo_ve():
    ip = _ip()
    marca = f"pulse-e2e-push-{uuid.uuid4().hex}"
    assert _push_json(ip, "pulse-e2e-push", marca) == 204
    esperar(lambda: _visto_por_grafana('{job="pulse-e2e-push"}', marca), 90,
            f"Grafana no ve el log {marca} enviado por el puerto 3100")


@pytest.mark.parametrize("metodo,ruta", [
    ("GET", "/loki/api/v1/labels"),
    ("GET", "/loki/api/v1/label/service_name/values"),
    ("GET", "/loki/api/v1/label/job/values"),
    ("GET", "/loki/api/v1/query?query=%7Bjob%3D~%22.%2B%22%7D"),
    ("GET", "/loki/api/v1/query_range?query=%7Bjob%3D~%22.%2B%22%7D"),
    ("POST", "/loki/api/v1/query_range"),
    ("GET", "/loki/api/v1/series"),
    ("GET", "/loki/api/v1/tail?query=%7Bjob%3D~%22.%2B%22%7D"),
    ("GET", "/loki/api/v1/index/stats"),
    ("GET", "/loki/api/v1/patterns"),
    ("GET", "/loki/api/v1/delete"),
    ("GET", "/api/prom/label"),
    ("GET", "/ready"),
    ("GET", "/metrics"),
    ("GET", "/config"),
    ("GET", "/services"),
    ("GET", "/otlp/v1/logs"),
    ("POST", "/otlp/v1/logs"),
    ("GET", RUTA_PUSH),
    ("HEAD", RUTA_PUSH),
    ("PUT", RUTA_PUSH),
    ("DELETE", RUTA_PUSH),
    # Rutas que nginx normaliza a la del push: a Loki llega siempre la fija.
    ("GET", "/loki/api/v1/push/../labels"),
    ("GET", "/loki/api/v1/%6Cabels"),
    ("GET", "//loki/api/v1/labels"),
])
def test_lectura_rechazada_por_el_3100(metodo, ruta):
    codigo = _codigo(metodo, f"http://{_ip()}:3100{ruta}", "" if metodo == "POST" else None)
    assert codigo in (403, 404), f"{metodo} {ruta} -> {codigo}"


def test_push_con_ruta_disfrazada_no_llega_a_otra_api():
    # /loki/api/v1/query_range/../push casa con la location del push en nginx;
    # Loki debe recibir el push (204), nunca una consulta.
    ip = _ip()
    marca = f"pulse-e2e-ruta-{uuid.uuid4().hex}"
    cuerpo = json.dumps({"streams": [{"stream": {"job": "pulse-e2e-ruta"},
                                      "values": [[str(time.time_ns()), marca]]}]})
    ruta = "/loki/api/v1/query_range/../push?query=" + urllib.parse.quote('{job=~".+"}')
    codigo = _codigo("POST", f"http://{ip}:3100{ruta}", cuerpo, ("Content-Type: application/json",))
    assert codigo == 204


@pytest.mark.parametrize("puerto,servicio", [
    (3000, "Grafana"), (3101, "Loki"), (9096, "Loki gRPC"), (9090, "Prometheus"), (3200, "Tempo"),
    (9095, "Tempo gRPC"), (14317, "Tempo OTLP"), (14318, "Tempo OTLP"), (12345, "Alloy UI"),
])
def test_apis_internas_no_escuchan_hacia_fuera(puerto, servicio):
    assert _codigo("GET", f"http://{_ip()}:{puerto}/") == 0, f"{servicio} responde en {puerto} hacia fuera"


def test_solo_escuchan_hacia_fuera_los_puertos_publicables():
    # Sockets TCP en escucha (estado 0A) en direcciones que no son de loopback.
    salida = docker_exec("sh", "-c", "cat /proc/net/tcp /proc/net/tcp6").stdout
    fuera = set()
    for linea in salida.splitlines()[1:]:
        campos = linea.split()
        if len(campos) < 4 or campos[3] != "0A" or ":" not in campos[1]:
            continue
        direccion, puerto = campos[1].rsplit(":", 1)
        if direccion in ("0100007F", "0200007F") or direccion.endswith("0100007F") \
                or direccion == "00000000000000000000000001000000":
            continue
        fuera.add(int(puerto, 16))
    # 80 nginx (Grafana), 3100 nginx (push a Loki), 4317/4318 OTLP de Alloy.
    # Grafana (3000) solo por loopback: hacia fuera se entra por nginx.
    permitidos = {80, 3100, 4317, 4318}
    assert fuera <= permitidos, f"Escuchan hacia fuera puertos no previstos: {sorted(fuera - permitidos)}"


def test_kit_weblogic_simulado_con_alloy_entra_por_el_3100():
    # Un Alloy aparte, como el del kit WebLogic: loki.write a PULSE_LOKI_URL
    # (protobuf + snappy, el formato real del kit) por la IP del contenedor.
    ip = _ip()
    marca = f"pulse-e2e-kit-{uuid.uuid4().hex}"
    config = f"""
local.file_match "kit" {{
  path_targets = [{{"__path__" = "/tmp/kit-e2e/kit.log", "job" = "pulse-e2e-kit"}}]
}}
loki.source.file "kit" {{
  targets    = local.file_match.kit.targets
  forward_to = [loki.write.pulse.receiver]
  tail_from_end = false
}}
loki.write "pulse" {{
  endpoint {{ url = sys.env("PULSE_LOKI_URL") }}
}}
"""
    docker_exec("sh", "-c", 'rm -rf /tmp/kit-e2e && mkdir -p /tmp/kit-e2e/datos && '
                'printf "%s" "$0" > /tmp/kit-e2e/config.alloy && '
                'echo "$1 [WLS_FORMS] [NOTIFICATION]" > /tmp/kit-e2e/kit.log', config, marca)
    docker_exec("sh", "-c", f"PULSE_LOKI_URL=http://{ip}:3100{RUTA_PUSH} nohup /usr/local/bin/alloy run "
                "/tmp/kit-e2e/config.alloy --storage.path=/tmp/kit-e2e/datos "
                "--server.http.listen-addr=127.0.0.1:12399 > /tmp/kit-e2e/alloy.log 2>&1 &")
    try:
        esperar(lambda: _visto_por_grafana('{job="pulse-e2e-kit"}', marca), 120,
                "El log del kit simulado no llega a Loki por el puerto 3100")
    finally:
        docker_exec("sh", "-c", "pkill -f /tmp/kit-e2e/config.alloy; rm -rf /tmp/kit-e2e", check=False)


def test_api_de_patrones_por_dentro_si_y_por_el_3100_no():
    # pattern_ingester (Logs Drilldown y MCP query_loki_patterns): Grafana la
    # consulta por dentro; por el puerto publicado no se llega.
    ahora = int(time.time())
    args = "query=" + urllib.parse.quote('{job=~".+"}') + f"&start={ahora - 3600}&end={ahora}"
    assert _codigo("GET", f"http://127.0.0.1:3101/loki/api/v1/patterns?{args}") == 200
    r = api_admin("GET", f"/api/datasources/uid/loki/resources/patterns?{args}")
    assert r.status_code == 200, r.text
    assert _codigo("GET", f"http://{_ip()}:3100/loki/api/v1/patterns?{args}") in (403, 404)
