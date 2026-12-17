# Provisioning de Grafana, ingesta OTLP de ida y vuelta, MCP y Oracle sin configurar.
import glob
import json
import os
import re
import secrets
import time
import uuid

import pytest
import requests
import yaml

from conftest import BASE, RAIZ, api_admin, codigo_interno, docker_exec, esperar

PROVISIONING = os.path.join(RAIZ, "configs", "grafana", "provisioning")


def _uid(d):
    # Formato clásico o esquema v2 (dashboard.grafana.app/v2)
    if str(d.get("apiVersion", "")).startswith("dashboard.grafana.app/"):
        return d["metadata"]["name"]
    return d["uid"]


def _uids_dashboards():
    uids = []
    for f in sorted(glob.glob(os.path.join(PROVISIONING, "dashboards*", "**", "*.json"), recursive=True)):
        with open(f, encoding="utf-8") as fh:
            uids.append(_uid(json.load(fh)))
    return uids


def _uids_alertas():
    uids = set()
    for f in glob.glob(os.path.join(PROVISIONING, "alerting", "*.yaml")):
        with open(f, encoding="utf-8") as fh:
            for grupo in yaml.safe_load(fh).get("groups", []):
                uids.update(r["uid"] for r in grupo.get("rules", []))
    return uids


@pytest.mark.parametrize("uid", ["prometheus", "loki", "tempo"])
def test_datasource_en_verde(uid):
    def en_verde():
        r = api_admin("GET", f"/api/datasources/uid/{uid}/health")
        return r.status_code == 200 and r.json().get("status") == "OK"
    esperar(en_verde, 90, f"El datasource {uid} no está en verde")


@pytest.mark.parametrize("uid", _uids_dashboards())
def test_dashboard_de_configs_cargado(uid):
    # La recarga de provisioning del entrypoint es diferida (sleep 15)
    esperar(lambda: api_admin("GET", f"/api/dashboards/uid/{uid}").status_code == 200, 90,
            f"Dashboard {uid} no cargado en Grafana")


def test_reglas_de_alerta_cargadas():
    esperadas = _uids_alertas()
    assert esperadas
    cargadas = {r["uid"] for r in api_admin("GET", "/api/v1/provisioning/alert-rules").json()}
    assert esperadas <= cargadas, f"Faltan reglas: {sorted(esperadas - cargadas)}"


def test_marca_de_pulse_en_login():
    html = requests.get(f"{BASE}/login", timeout=10).text
    titulo = re.search(r"<title>(.*?)</title>", html, re.S)
    assert titulo and "Libra Pulse" in titulo.group(1), titulo and titulo.group(1)


def _post_otlp(ruta, cuerpo):
    r = docker_exec("curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "-X", "POST",
                    "-H", "Content-Type: application/json", "-d", json.dumps(cuerpo),
                    f"http://127.0.0.1:4318{ruta}")
    assert r.stdout.strip() == "200", f"OTLP {ruta} -> {r.stdout}"


def _recurso(servicio):
    return {"attributes": [{"key": "service.name", "value": {"stringValue": servicio}}]}


def test_traza_otlp_llega_a_tempo():
    trace_id = uuid.uuid4().hex
    ahora = time.time_ns()
    _post_otlp("/v1/traces", {"resourceSpans": [{
        "resource": _recurso("pulse-e2e"),
        "scopeSpans": [{"spans": [{
            "traceId": trace_id, "spanId": secrets.token_hex(8), "name": "prueba-e2e", "kind": 1,
            "startTimeUnixNano": str(ahora - 1_000_000), "endTimeUnixNano": str(ahora),
        }]}],
    }]})
    esperar(lambda: codigo_interno(f"http://127.0.0.1:3200/api/traces/{trace_id}") == 200, 90,
            f"La traza {trace_id} no llega a Tempo")


# Alloy reparte los logs OTLP: libra7_* por el OTLP nativo de Loki (label
# service_name) y el resto por la ruta de Galileo (otelcol.exporter.loki, label job).
@pytest.mark.parametrize("servicio,selector", [
    ("pulse-e2e", '{job="pulse-e2e"}'),
    ("libra7_pulse_e2e", '{service_name="libra7_pulse_e2e"}'),
], ids=["ruta_galileo", "ruta_libra7"])
def test_log_otlp_llega_a_loki(servicio, selector):
    marca = f"pulse-e2e-{uuid.uuid4().hex}"
    _post_otlp("/v1/logs", {"resourceLogs": [{
        "resource": _recurso(servicio),
        "scopeLogs": [{"logRecords": [{
            "timeUnixNano": str(time.time_ns()), "severityText": "INFO", "body": {"stringValue": marca},
        }]}],
    }]})

    def encontrado():
        r = docker_exec("curl", "-s", "-G", "http://127.0.0.1:3101/loki/api/v1/query_range",
                        "--data-urlencode", f'query={selector} |= "{marca}"',
                        "--data-urlencode", "since=10m", check=False)
        return bool(json.loads(r.stdout)["data"]["result"])
    esperar(encontrado, 90, f"El log {marca} no llega a Loki con {selector}")


def test_mcp_sin_token_401():
    r = requests.post(f"{BASE}/mcp", timeout=10,
                      json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert r.status_code == 401


def test_oracle_sin_configurar_en_espera():
    log = docker_exec("cat", "/var/log/supervisor/oracle-exporter.log").stdout
    assert "Sin bases de datos configuradas" in log
    err = docker_exec("sh", "-c", "cat /var/log/supervisor/oracle-exporter.err 2>/dev/null || true").stdout
    assert err.strip() == "", err
