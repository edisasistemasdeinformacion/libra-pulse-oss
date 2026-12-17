# Tests estáticos del endurecimiento del contenedor (revisión de seguridad):
# API de borrado de Loki, Grafana por loopback y secretos solo para los
# programas que los usan. Los de contenedor están en tests/contenedor.
# Ejecutar desde la raíz del repo:  python -m pytest tests/estaticos -q
import configparser
import os
import re

import yaml

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SECRETOS = ("GRAFANA_ADMIN_PASSWORD", "GRAFANA_HMAC_SECRET", "PULSE_SECRETO_INTERNO",
            "PULSE_SECRETO_OAUTH")
# Programa -> secretos que recibe (por pulse-con-secretos); el resto, ninguno
CON_SECRETOS = {
    "pulse-oauth": ("telemetry", {"PULSE_SECRETO_INTERNO", "PULSE_SECRETO_OAUTH"}),
    "informe-statspack": ("telemetry", {"PULSE_SECRETO_INTERNO"}),
    "pulse-config": ("root", {"PULSE_SECRETO_INTERNO"}),
}


def _leer(*ruta):
    with open(os.path.join(RAIZ, *ruta), encoding="utf-8") as f:
        return f.read()


def _programas():
    cp = configparser.RawConfigParser(inline_comment_prefixes=None)
    cp.read_string(_leer("supervisord.conf"))
    return {s.split(":", 1)[1]: dict(cp.items(s)) for s in cp.sections() if s.startswith("program:")}


# ── 1. Loki sin API de borrado ───────────────────────────────────────────────

def test_loki_sin_api_de_borrado():
    cfg = yaml.safe_load(_leer("configs", "loki", "loki-config.yaml"))
    assert cfg["limits_config"]["deletion_mode"] == "disabled"


def test_nada_de_pulse_usa_la_api_de_borrado_de_loki():
    usos = []
    for base, _, ficheros in os.walk(os.path.join(RAIZ, "configs")):
        for f in ficheros:
            if f.endswith((".png", ".md")) or f == "loki-config.yaml":
                continue  # loki-config.yaml la nombra en el comentario de deletion_mode
            with open(os.path.join(base, f), encoding="utf-8", errors="replace") as fh:
                if "/loki/api/v1/delete" in fh.read():
                    usos.append(os.path.relpath(os.path.join(base, f), RAIZ))
    for f in ("entrypoint.sh", "supervisord.conf"):
        if "/loki/api/v1/delete" in _leer(f):
            usos.append(f)
    assert not usos, usos


# ── 2. Grafana y Loki gRPC por loopback ─────────────────────────────────────

def test_grafana_escucha_solo_por_loopback():
    ini = re.search(r"cat > /etc/grafana/grafana.ini <<EOF\n(.*?)\nEOF\n", _leer("entrypoint.sh"), re.S)
    cp = configparser.RawConfigParser()
    cp.read_string(ini.group(1))
    assert cp.get("server", "http_addr") == "127.0.0.1"


def test_loki_grpc_por_loopback():
    srv = yaml.safe_load(_leer("configs", "loki", "loki-config.yaml"))["server"]
    assert srv["grpc_listen_address"] == "127.0.0.1"


def test_clientes_internos_por_127_0_0_1():
    # Con localhost, según /etc/hosts, se podría ir a ::1 o fuera de loopback
    for ruta in (("entrypoint.sh",), ("configs", "alloy", "config.alloy"),
                 ("configs", "tempo", "tempo-config.yaml"), ("configs", "prometheus", "prometheus.yml"),
                 ("configs", "grafana", "provisioning", "datasources", "datasources.yaml"),
                 ("configs", "nginx", "loki-push.conf")):
        texto = _leer(*ruta)
        assert not re.search(r"localhost:\d", texto), os.path.join(*ruta)
    for destino in re.findall(r"proxy_pass\s+http://([^/;:\s]+)", _leer("entrypoint.sh")):
        assert destino == "127.0.0.1", destino


# ── 3. Secretos solo para quien los usa ──────────────────────────────────────

def test_entrypoint_quita_los_secretos_antes_de_supervisord():
    ep = _leer("entrypoint.sh")
    unset = re.search(r"^unset (.+)$", ep, re.M)
    assert unset and set(unset.group(1).split()) >= set(SECRETOS)
    exec_sup = ep.index("exec /usr/bin/supervisord")
    assert unset.start() < exec_sup
    # Ni export ni background después del unset: nada vuelve a meterlos
    tramo = ep[unset.start():exec_sup]
    assert "export" not in tramo and not re.search(r"\)\s*&\s*$", tramo, re.M)
    for s in SECRETOS:
        assert not re.search(rf"^\s*export\s+{s}\b", ep[unset.end():], re.M)
    # Los que necesitan los programas quedan en ficheros de root
    assert 'install -d -m 700 -o root -g root "$SECRETOS"' in ep
    assert 'install -m 600 -o root -g root /dev/null "$SECRETOS/$1"' in ep
    assert "guardar_secreto PULSE_SECRETO_INTERNO" in ep
    assert "guardar_secreto PULSE_SECRETO_OAUTH" in ep


def test_cada_programa_recibe_solo_sus_secretos():
    programas = _programas()
    assert set(CON_SECRETOS) <= set(programas)
    for nombre, p in programas.items():
        orden = p["command"].split()
        entorno = p.get("environment", "")
        for s in SECRETOS:
            assert s not in entorno, f"{nombre}: {s} en environment="
        if nombre in CON_SECRETOS:
            usuario, secretos = CON_SECRETOS[nombre]
            assert orden[0] == "/usr/local/bin/pulse-con-secretos", nombre
            assert orden[1] == usuario and set(orden[2].split(",")) == secretos, (nombre, orden[:3])
            # Supervisor lo lanza como root y el script baja a telemetry
            assert p.get("user") == "root", nombre
        else:
            assert "pulse-con-secretos" not in p["command"], nombre


def test_loki_tempo_prometheus_y_alloy_sin_secretos():
    programas = _programas()
    for nombre in ("loki", "tempo", "prometheus", "alloy", "grafana", "grafana-mcp"):
        p = programas[nombre]
        assert p["user"] == "telemetry", nombre
        assert "pulse-con-secretos" not in p["command"], nombre


def test_las_imagenes_instalan_pulse_con_secretos():
    for df in ("Dockerfile", os.path.join("tests", "e2e", "Dockerfile.e2e")):
        texto = _leer(df)
        assert "configs/supervisor/con-secretos.sh /usr/local/bin/pulse-con-secretos" in texto, df
        assert "chmod 755 /usr/local/bin/pulse-con-secretos" in texto, df


def test_pulse_con_secretos_baja_de_root_con_setpriv():
    sh = _leer("configs", "supervisor", "con-secretos.sh")
    assert "DIR=/run/pulse-secretos" in sh
    assert 'exec setpriv --reuid="$usuario" --regid="$usuario" --init-groups -- "$@"' in sh
    # Nombres de variable validados: nada de inyectar con el segundo argumento
    assert "*[!A-Za-z0-9_]*" in sh
