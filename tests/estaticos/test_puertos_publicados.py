# Tests estáticos de los puertos de Pulse (sin Docker): por el 3100 solo entra
# el push a Loki y las APIs de consulta sin autenticación escuchan por loopback.
# Ejecutar desde la raíz del repo:  python -m pytest tests/estaticos -q
import os
import re

import yaml

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
CONFIGS = os.path.join(RAIZ, "configs")


def _leer(*ruta):
    with open(os.path.join(RAIZ, *ruta), encoding="utf-8") as f:
        return f.read()


def _sin_comentarios(texto):
    return "\n".join(l.split("#", 1)[0] for l in texto.splitlines())


def test_loki_solo_escucha_por_loopback_en_3101():
    srv = yaml.safe_load(_leer("configs", "loki", "loki-config.yaml"))["server"]
    assert srv["http_listen_address"] == "127.0.0.1"
    assert srv["http_listen_port"] == 3101
    assert srv["grpc_listen_address"] == "127.0.0.1"


def test_nginx_en_3100_solo_deja_pasar_el_push():
    conf = _sin_comentarios(_leer("configs", "nginx", "loki-push.conf"))
    assert re.search(r"^\s*listen 3100 default_server;", conf, re.M)
    locations = re.findall(r"location\s+([^{]+?)\s*\{", conf)
    assert locations == ["= /loki/api/v1/push", "/"]
    push = re.search(r"location = /loki/api/v1/push \{(.*?)\n    \}", conf, re.S).group(1)
    assert re.search(r"limit_except POST \{\s*deny all;\s*\}", push)
    # URI fija hacia Loki: nunca la URI cruda del cliente
    assert re.findall(r"proxy_pass\s+(\S+);", conf) == ["http://127.0.0.1:3101/loki/api/v1/push"]
    resto = re.search(r"location / \{(.*?)\}", conf, re.S).group(1)
    assert resto.strip() == "return 404;"


def test_las_imagenes_instalan_el_nginx_del_push():
    for df in ("Dockerfile", os.path.join("tests", "e2e", "Dockerfile.e2e")):
        texto = _leer(df)
        assert re.search(r"configs/nginx/loki-push\.conf\s*\\?\s*/etc/nginx/conf\.d/loki-push\.conf", texto), df


def test_nada_del_contenedor_consulta_loki_por_el_3100():
    # Los clientes internos van directos a Loki (3101); el 3100 es el de fuera.
    sospechosos = []
    for base, _, ficheros in os.walk(CONFIGS):
        if os.sep + "weblogic" in base:
            continue  # el kit envía desde fuera, por el puerto publicado
        for f in ficheros:
            ruta = os.path.join(base, f)
            if f.endswith((".json", ".png", ".md")) or ruta.endswith("loki-push.conf"):
                continue
            with open(ruta, encoding="utf-8", errors="replace") as fh:
                if re.search(r"(localhost|127\.0\.0\.1):3100\b", fh.read()):
                    sospechosos.append(os.path.relpath(ruta, RAIZ))
    for f in ("entrypoint.sh", "supervisord.conf"):
        if re.search(r"(localhost|127\.0\.0\.1):3100\b", _leer(f)):
            sospechosos.append(f)
    assert not sospechosos, sospechosos


def test_prometheus_y_alloy_solo_por_loopback():
    sup = _leer("supervisord.conf")
    prom = re.search(r"\[program:prometheus\]\ncommand=(.*?)\n\S", sup, re.S).group(1)
    assert "--web.listen-address=127.0.0.1:9090" in prom
    alloy = re.search(r"\[program:alloy\]\ncommand=(.*?)\n\S", sup, re.S).group(1)
    assert "--server.http.listen-addr=127.0.0.1:12345" in alloy


def test_tempo_solo_por_loopback():
    cfg = yaml.safe_load(_leer("configs", "tempo", "tempo-config.yaml"))
    assert cfg["server"]["http_listen_address"] == "127.0.0.1"
    assert cfg["server"]["grpc_listen_address"] == "127.0.0.1"
    for proto in cfg["distributor"]["receivers"]["otlp"]["protocols"].values():
        assert proto["endpoint"].startswith("127.0.0.1:")
