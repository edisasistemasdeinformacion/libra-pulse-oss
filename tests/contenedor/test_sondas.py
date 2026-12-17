# Sondas de disponibilidad en el contenedor arrancado: sin PULSE_SONDAS no se
# sondea nada; con destinos, Alloy recoge la config nueva y Prometheus recibe
# probe_success de uno que responde (1) y otro caído (0).
import json
import subprocess

import pytest

from conftest import CONTENEDOR, esperar

GENERADOR = ["setpriv", "--reuid=telemetry", "--regid=telemetry", "--init-groups", "--",
             "python3", "/opt/pulse-sondas/generar_sondas.py", "/data/sondas/sondas.conf",
             "/etc/alloy/sondas-blackbox.yml", "/etc/alloy/sondas-targets.json"]
SONDAS_PRUEBA = ("e2e_responde|http|http://127.0.0.1:3000/api/health|200|3;"
                 "e2e_caida|tcp|127.0.0.1:1||2;"
                 "e2e_mal|https|x")


def _exec(*cmd, entorno=None):
    previo = ["docker", "exec"]
    for k, v in (entorno or {}).items():
        previo += ["-e", f"{k}={v}"]
    return subprocess.run(previo + [CONTENEDOR, *cmd], capture_output=True, text=True,
                          encoding="utf-8", errors="replace")


def _probe_success():
    r = _exec("curl", "-s", "--get", "--data-urlencode", 'query=probe_success{sonda=~"e2e_.*"}',
              "http://127.0.0.1:9090/api/v1/query")
    return {x["metric"]["sonda"]: x["value"][1] for x in json.loads(r.stdout)["data"]["result"]}


def _generar(sondas):
    return _exec(*GENERADOR, entorno={"PULSE_SONDAS": sondas})


def test_sin_destinos_el_arranque_no_sondea():
    logs = subprocess.run(["docker", "logs", CONTENEDOR], capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    assert "[sondas] Sin destinos: no se sondea nada." in logs.stdout + logs.stderr
    r = _exec("cat", "/etc/alloy/sondas-targets.json")
    assert json.loads(r.stdout) == []


@pytest.fixture
def sondas_de_prueba():
    yield
    # Deja el contenedor como estaba: sin destinos
    _generar("")


def test_una_responde_y_otra_caida(sondas_de_prueba):
    r = _generar(SONDAS_PRUEBA)
    assert r.returncode == 0, r.stderr
    assert "2 sonda(s)" in r.stdout
    assert "AVISO: PULSE_SONDAS (sonda 3)" in r.stderr
    # Alloy relee los ficheros sin reiniciar; la sonda va cada 30 s
    esperar(lambda: _probe_success() == {"e2e_responde": "1", "e2e_caida": "0"}, 150,
            f"probe_success no llegó como se esperaba: {_probe_success()}")
