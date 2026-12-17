# Tests estáticos de las configuraciones de Pulse (sin Docker).
# Ejecutar desde la raíz del repo:  python -m pytest tests/estaticos -q
import glob
import json
import os
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from collections import defaultdict

import pytest
import yaml

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
CONFIGS = os.path.join(RAIZ, "configs")
PROVISIONING = os.path.join(CONFIGS, "grafana", "provisioning")
CATALOGO = os.path.join(RAIZ, "dockerfiles_version.xml")


def _ficheros(patron):
    return sorted(glob.glob(os.path.join(RAIZ, patron), recursive=True))


def _dashboards():
    return _ficheros("configs/grafana/provisioning/dashboards*/**/*.json")


def uid_y_title(d):
    """UID y título de un dashboard en formato clásico o en el esquema v2
    (dashboard.grafana.app/v2: metadata.name y spec.title)."""
    if str(d.get("apiVersion", "")).startswith("dashboard.grafana.app/"):
        return d.get("metadata", {}).get("name"), d.get("spec", {}).get("title")
    return d.get("uid"), d.get("title")


def _servicio():
    return ET.parse(CATALOGO).getroot()


def test_yaml_de_configs_parsean():
    ficheros = _ficheros("configs/**/*.yaml") + _ficheros("configs/**/*.yml")
    assert ficheros
    for f in ficheros:
        with open(f, encoding="utf-8") as fh:
            yaml.safe_load(fh)


def test_json_de_dashboards_parsean_con_uid_y_title():
    assert _dashboards()
    for f in _dashboards():
        with open(f, encoding="utf-8") as fh:
            d = json.load(fh)
        assert isinstance(d, dict), f
        uid, title = uid_y_title(d)
        assert uid, f"{f}: sin uid"
        assert title, f"{f}: sin title"


def test_uids_de_dashboards_unicos():
    por_uid = defaultdict(list)
    for f in _dashboards():
        with open(f, encoding="utf-8") as fh:
            por_uid[uid_y_title(json.load(fh))[0]].append(os.path.relpath(f, RAIZ))
    repetidos = {u: fs for u, fs in por_uid.items() if len(fs) > 1}
    assert not repetidos, f"UIDs repetidos: {repetidos}"


def test_ficheros_del_catalogo_existen():
    faltan = []
    for archivo in _servicio().iter("archivo"):
        carpeta = archivo.get("carpeta_interna").rstrip("/")
        nombre = archivo.get("nombre")
        if carpeta.startswith("/etc/grafana/provisioning/"):
            ruta = os.path.join(PROVISIONING, os.path.basename(carpeta), nombre)
        elif carpeta == "/etc/oracle-exporter":
            ruta = os.path.join(CONFIGS, "oracle", nombre)
        else:
            faltan.append(f"{nombre}: carpeta_interna desconocida {carpeta}")
            continue
        if not os.path.isfile(ruta):
            faltan.append(os.path.relpath(ruta, RAIZ))
    assert not faltan, f"Ficheros del catálogo que no están en configs/: {faltan}"


def test_catalogo_tiene_check_activado():
    # GALUPDATE (PK_DOCKERS.check_servicio) solo llama a /check con check="true"
    assert _servicio().get("check") == "true"


_COPIA = re.compile(r"/tmp/libra_pulse/((?:configs/[^\s\\]+)|supervisord\.conf|entrypoint\.sh)")


def _copias(dockerfile):
    with open(os.path.join(RAIZ, dockerfile), encoding="utf-8") as fh:
        texto = fh.read()
    rutas = set()
    for r in _COPIA.findall(texto):
        r = re.sub(r"/\.?$", "", r)
        if not r.startswith("configs/grafana/assets/"):
            rutas.add(r)
    return rutas


def test_dockerfile_y_e2e_copian_lo_mismo():
    # La batería del contenedor prueba la capa e2e: si las listas se separan,
    # podría pasar en verde con un Dockerfile que no instala lo mismo.
    publicado = _copias("Dockerfile")
    e2e = _copias(os.path.join("tests", "e2e", "Dockerfile.e2e"))
    assert publicado == e2e, (
        f"Solo en Dockerfile: {sorted(publicado - e2e)}; "
        f"solo en Dockerfile.e2e: {sorted(e2e - publicado)}"
    )


def test_la_pagina_de_inicio_de_grafana_es_pulse_inicio():
    # default_home_dashboard_path apunta al JSON de pulse-inicio y nada lo cambia
    # después (antes, con Oracle configurado, un sed lo pasaba a oracle-resumen).
    with open(os.path.join(RAIZ, "entrypoint.sh"), encoding="utf-8") as f:
        entrypoint = f.read()
    rutas = re.findall(r"default_home_dashboard_path\s*=\s*(\S+)", entrypoint)
    assert rutas == ["/etc/grafana/provisioning/dashboards-inicio/pulse-inicio.json"]
    assert not re.search(r"sed[^\n]*default_home_dashboard_path", entrypoint)
    with open(os.path.join(PROVISIONING, "dashboards-inicio", "pulse-inicio.json"),
              encoding="utf-8") as f:
        assert uid_y_title(json.load(f))[0] == "pulse-inicio"


def _constante_check_js(entrypoint, nombre):
    m = re.search(r"^var " + nombre + r" = (\d+);", entrypoint, re.M)
    assert m, f"no se encuentra {nombre} en check.js (entrypoint.sh)"
    return int(m.group(1))


def test_check_js_acota_la_espera_por_debajo_de_galupdate():
    # Aunque el reloj retroceda y el presupuesto no corte nunca, el tope de
    # rondas debe acabar antes de los 180 s de GALUPDATE: una consulta inicial
    # (3 s de js_fetch_timeout) y, por ronda, una pausa más otra consulta.
    with open(os.path.join(RAIZ, "entrypoint.sh"), encoding="utf-8") as f:
        entrypoint = f.read()
    assert re.search(r"js_fetch_timeout 3s;", entrypoint)
    rondas = _constante_check_js(entrypoint, "MAX_RONDAS")
    pausa = _constante_check_js(entrypoint, "PAUSA_MS")
    presupuesto = _constante_check_js(entrypoint, "PRESUPUESTO_MS")
    assert 3000 + rondas * (pausa + 3000) < 180000
    assert presupuesto < 180000


def _datasources():
    with open(os.path.join(PROVISIONING, "datasources", "datasources.yaml"),
              encoding="utf-8") as f:
        return {d["uid"]: d for d in yaml.safe_load(f)["datasources"]}


def test_campo_derivado_traceid_casa_texto_y_json():
    # Galileo manda el traceid dentro del JSON de la línea OTLP; otros
    # servicios lo escriben como traceid=... o trace_id: ...
    campos = _datasources()["loki"]["jsonData"]["derivedFields"]
    campo = next(c for c in campos if c["name"] == "TraceID")
    assert campo["datasourceUid"] == "tempo"
    regex = re.compile(campo["matcherRegex"])
    traza = "0123456789abcdef0123456789abcdef"
    lineas = [
        f"GET /x traceid={traza} 200",
        f"error trace_id: {traza}",
        f"[traceId={traza}]",
        '{"body":"ok","traceid":"%s","spanid":"0123456789abcdef"}' % traza,
        '{"body":"ok","trace_id":"%s"}' % traza,
    ]
    for linea in lineas:
        m = regex.search(linea)
        assert m and m.group(1) == traza, linea


def test_traza_a_logs_apunta_a_loki_por_servicio_y_traceid():
    ds = _datasources()
    t2l = ds["tempo"]["jsonData"]["tracesToLogsV2"]
    assert t2l["datasourceUid"] == "loki" and "loki" in ds
    assert t2l["filterByTraceID"] is True
    assert {"key": "service.name", "value": "service_name"} in t2l["tags"]
    assert t2l["spanStartTimeShift"].startswith("-") and t2l["spanEndTimeShift"]


def _entrypoint():
    with open(os.path.join(RAIZ, "entrypoint.sh"), encoding="utf-8") as f:
        return f.read()


def test_auth_proxy_solo_confia_en_nginx():
    # Issue #68: Grafana también hace peticiones desde 127.0.0.1 (webhooks), así
    # que el auth proxy solo confía en 127.0.0.2, la IP con la que sale nginx.
    entrypoint = _entrypoint()
    assert re.findall(r"^whitelist\s*=\s*(.+?)\s*$", entrypoint, re.M) == ["127.0.0.2"]
    publico = entrypoint.split("    listen 80;", 1)[1]
    assert re.match(r"\s*(#[^\n]*\n\s*)*proxy_bind 127\.0\.0\.2;", publico)


def test_entrada_interna_exige_el_secreto():
    entrypoint = _entrypoint()
    interno = entrypoint.split("listen 127.0.0.1:3001;", 1)[1].split("\nserver {", 1)[0]
    assert "proxy_bind 127.0.0.2;" in interno
    assert 'if (\\$http_x_pulse_interno != "${PULSE_SECRETO_INTERNO}")' in interno
    assert "return 403;" in interno
    assert 'proxy_set_header X-Pulse-Interno "";' in interno
    # El secreto se genera en cada arranque. mcp-grafana no lo tiene en su entorno: se lo
    # añade nginx a cada petición y lo reenvía a Grafana (GRAFANA_FORWARD_HEADERS)
    assert re.search(r"^PULSE_SECRETO_INTERNO=\"\$\(od -An -N32 -tx1 /dev/urandom", entrypoint, re.M)
    assert "GRAFANA_EXTRA_HEADERS" not in entrypoint


def test_clientes_locales_van_por_la_entrada_interna():
    # Nadie llama a Grafana con X-WEBAUTH-USER directamente a 127.0.0.1:3000
    with open(os.path.join(RAIZ, "supervisord.conf"), encoding="utf-8") as f:
        assert 'GRAFANA_URL="http://127.0.0.1:3001"' in f.read()
    for ruta in ("configs/oracle/aplicar_config.py", "configs/oracle/servicio_config.py",
                 "configs/mcp-oauth/pulse_oauth/__main__.py"):
        with open(os.path.join(RAIZ, ruta), encoding="utf-8") as f:
            assert "127.0.0.1:3000" not in f.read(), ruta


# ── Integridad de libra_pulse.zip (issue #3) ─────────────────────────────────

def _leer(ruta):
    with open(os.path.join(RAIZ, ruta), encoding="utf-8") as f:
        return f.read()


def _run_del_zip():
    # Instrucción RUN completa (con sus líneas de continuación) que descarga el ZIP
    runs = [r for r in re.findall(r"^RUN (?:[^\n]*\\\n)*[^\n]*$", _leer("Dockerfile"), re.M)
            if "wget" in r and "libra_pulse.zip" in r]
    assert len(runs) == 1, "debe haber un único RUN que descarga libra_pulse.zip"
    return runs[0]


def test_dockerfile_verifica_el_sha256_del_zip_antes_de_descomprimir():
    run = _run_del_zip()
    assert re.search(r'"https://libraupdate\.libracloud\.com/auto/[^"]*libra_pulse\.zip\.sha256"', run)
    comprobar = run.find("sha256sum --strict -c")
    assert comprobar != -1, "falta sha256sum --strict -c"
    assert comprobar < run.find("unzip"), "el hash se comprueba antes de descomprimir"
    # Todo encadenado con &&: si falla la descarga del hash o la comprobación, falla el build
    pasos = [p.strip() for p in run.replace("\\\n", " ").split("&&")]
    assert not any(";" in p for p in pasos)
    # El nombre del fichero comprobado lo fija el Dockerfile, no el .sha256 descargado
    assert "cut -c1-64 /tmp/libra_pulse.zip.sha256)  /tmp/libra_pulse.zip" in run


def _seds_del_zip():
    release = _leer(os.path.join(".github", "workflows", "release.yml"))
    seds = re.findall(r"^\s*(sed -i \"s\|auto/[^\n]*libra_pulse[^\n]*) Dockerfile\s*$", release, re.M)
    assert len(seds) == 2, "upload y publicación manual reescriben la URL del zip"
    return seds


def test_release_reescribe_las_dos_url_con_el_mismo_cb():
    seds = _seds_del_zip()
    assert seds[0] == seds[1], "upload y publicación manual deben reescribir igual"
    sed = shutil.which("sed")
    if not sed:
        pytest.skip("sed no disponible")
    expr = re.match(r'sed -i "(.*)"$', seds[0]).group(1)
    expr = expr.replace("${PREFIX}", "beta/").replace("${TIME}", "20261216120000")
    expr = expr.replace('\\"', '"')
    salida = subprocess.run([sed, expr], input=_run_del_zip(), capture_output=True,
                            text=True, check=True).stdout
    base = "https://libraupdate.libracloud.com/auto/beta/galileo/recursos_docker/libra_pulse/"
    urls = re.findall(r'"(https://[^"]*)"', salida)
    assert urls == [base + "libra_pulse.zip?cb=20261216120000",
                    base + "libra_pulse.zip.sha256?cb=20261216120000"], urls


def test_release_publica_el_sha256_antes_que_el_dockerfile():
    release = _leer(os.path.join(".github", "workflows", "release.yml"))
    genera = release.find("sha256sum libra_pulse.zip > libra_pulse.zip.sha256")
    sube_zip = release.find('aws s3 cp libra_pulse.zip "$DEST"')
    sube_hash = release.find('aws s3 cp libra_pulse.zip.sha256 "${DEST}.sha256"')
    sube_tar = release.find('aws s3 cp Dockerfile.tar "$DEST"')
    assert -1 not in (genera, sube_zip, sube_hash, sube_tar)
    assert genera < sube_zip < sube_hash < sube_tar


def test_entrypoint_no_usa_el_basic_del_admin():
    # Issue #64: con el admin bloqueado por contraseñas malas en /login, o con su
    # contraseña cambiada en Grafana, el Basic falla. La recarga del provisioning y
    # la revocación de sesiones van por el auth proxy de la entrada interna.
    entrypoint = _entrypoint()
    assert "-u \"${GRAFANA_ADMIN_USER}:${GRAFANA_ADMIN_PASSWORD}\"" not in entrypoint
    assert "127.0.0.1:3000/api/admin" not in entrypoint
    assert "localhost:3000" not in entrypoint
    bloque = entrypoint.split("# ── Recargar el provisioning y revocar las sesiones del admin", 1)[1]
    bloque = bloque.split("\n) &\n", 1)[0]
    assert '-H "X-Pulse-Interno: ${PULSE_SECRETO_INTERNO}"' in bloque
    assert '-H "X-WEBAUTH-USER: ${GRAFANA_ADMIN_USER}"' in bloque
    # La recarga, después de esperar a que Grafana y la entrada interna respondan
    espera = bloque.index("http://127.0.0.1:3000/api/health")
    assert espera < bloque.index("http://127.0.0.1:3001/api/admin/provisioning/dashboards/reload")
    assert espera < bloque.index("revoke-auth-token")
    # Ya no hay recarga a ciegas a los 15 s (llegaba antes de que Grafana escuchara)
    assert "sleep 15" not in entrypoint


def test_banco_e2e_espera_a_que_grafana_acabe_de_arrancar():
    # Issue #64: arrancar.sh y el rearranque de Grafana en mcp_oauth.sh esperan,
    # además de /api/health, a que una consulta autenticada conteste rápido.
    def leer(ruta):
        with open(os.path.join(RAIZ, "tests", "e2e", ruta), encoding="utf-8") as f:
            return f.read()
    arrancar, mcp = leer("arrancar.sh"), leer("mcp_oauth.sh")
    assert "esperar_grafana_estable" in leer("esperar_grafana.sh")
    for texto in (arrancar, mcp):
        assert "esperar_grafana.sh" in texto
        assert "esperar_grafana_estable " in texto
    # Las pruebas que cuentan líneas del log de mcp-grafana reintentan el recuento
    for prueba in ("prueba_flujo_oauth_y_llamada_mcp", "prueba_cabecera_falsa"):
        cuerpo = mcp.split(prueba + "() {", 1)[1].split("\n}\n", 1)[0]
        assert "lineas_log_mas_de 'grafana_user=uxiop '" in cuerpo, prueba
