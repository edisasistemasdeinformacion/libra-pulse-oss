# Tests de las sondas de disponibilidad: generar_sondas.py y su cableado en
# Alloy, el entrypoint, el Dockerfile, el dashboard y las alertas.
# Ejecutar desde la raíz del repo:  python -m pytest tests/sondas -q
import json
import os
import subprocess
import sys

import pytest
import yaml

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(RAIZ, "configs", "sondas"))

import generar_sondas as gs  # noqa: E402

PROV = os.path.join(RAIZ, "configs", "grafana", "provisioning")
SCRIPT = os.path.join(RAIZ, "configs", "sondas", "generar_sondas.py")


def _leer(*partes):
    with open(os.path.join(RAIZ, *partes), encoding="utf-8") as f:
        return f.read()


# ── Formato de una sonda ─────────────────────────────────────────────────────

def test_http_completa():
    s = gs.parsear_sonda("lisa | http | https://libra.example.com/galileo/lisa/ | 200,302 | 7s")
    assert s == {"nombre": "lisa", "tipo": "http", "destino": "https://libra.example.com/galileo/lisa/",
                 "codigos": [200, 302], "timeout": 7}


def test_http_con_valores_por_defecto():
    s = gs.parsear_sonda("forms|http|http://forms.example.local:9001/forms/frmservlet")
    assert s["codigos"] == [200] and s["timeout"] == 5


def test_tcp():
    s = gs.parsear_sonda("gal_proxy|tcp|10.0.0.5:8080||3")
    assert s == {"nombre": "gal_proxy", "tipo": "tcp", "destino": "10.0.0.5:8080", "timeout": 3}


def test_tipo_sin_distinguir_mayusculas():
    assert gs.parsear_sonda("bip|HTTP-Inseguro|https://bip.example.local/xmlpserver/")["tipo"] == "http-inseguro"


@pytest.mark.parametrize("texto, mensaje", [
    ("solo|http", "formato"),
    ("a|http|http://x|200|5|extra", "formato"),
    ("con espacio|http|http://x.example", "nombre"),
    ("x|https|https://x.example", "tipo"),
    ("x|http|", "destino"),
    ("x|http|ftp://x.example", "http://"),
    ("x|http|https://user:clave@x.example/", "usuario"),
    ("x|http|http://x.example:99999/", "puerto"),
    ("x|http|http:///ruta", "host"),
    ("x|http|http://x.example|abc", "código"),
    ("x|http|http://x.example|700", "código"),
    ("x|http|http://x.example|200|11", "timeout"),
    ("x|http|http://x.example|200|0", "timeout"),
    ("x|http|http://x.example|200|5m", "timeout"),
    ("x|tcp|x.example", "host:puerto"),
    ("x|tcp|x.example:0", "host:puerto"),
    ("x|tcp|x.example:80|200", "código"),
    ("x|tcp|mal_host!:80", "host"),
])
def test_sonda_mal_escrita(texto, mensaje):
    with pytest.raises(gs.ErrorSonda, match=mensaje):
        gs.parsear_sonda(texto)


# ── Variable + fichero ───────────────────────────────────────────────────────

def test_sin_destinos_no_hay_sondas_ni_avisos():
    avisos = []
    assert gs.cargar("", "", avisos.append) == []
    assert gs.cargar("  ; ;", "# solo comentarios\n\n", avisos.append) == []
    assert avisos == []


def test_variable_y_fichero_se_suman_y_se_descartan_las_malas():
    avisos = []
    fichero = "# comentario\nforms|http|https://f.example/forms/frmservlet\n\nmala|xxx|y\n"
    sondas = gs.cargar("lisa|http|https://l.example/ ; gal|tcp|g.example:8080", fichero, avisos.append)
    assert [s["nombre"] for s in sondas] == ["lisa", "gal", "forms"]
    assert len(avisos) == 1 and avisos[0].startswith("línea 4:")


def test_nombre_repetido_se_descarta_sin_distinguir_mayusculas():
    avisos = []
    sondas = gs.cargar("lisa|http|https://l.example/", "LISA|tcp|l.example:443", avisos.append)
    assert [s["nombre"] for s in sondas] == ["lisa"]
    assert "repetido" in avisos[0] and "línea 1" in avisos[0]


def test_aviso_de_la_variable_dice_que_sonda():
    avisos = []
    gs.cargar("ok|tcp|a.example:1;mal", "", avisos.append)
    assert avisos[0].startswith("PULSE_SONDAS (sonda 2):")


def test_punto_y_coma_y_almohadilla_escapados_son_del_destino():
    avisos = []
    sondas = gs.cargar(r"a|http|https://a.example/app\;jsessionid=1|200;b|tcp|b.example:1",
                       "c|http|https://c.example/\\#/inicio|200  # comentario\n", avisos.append)
    assert [s["destino"] for s in sondas] == [
        "https://a.example/app;jsessionid=1", "b.example:1", "https://c.example/#/inicio"]
    assert avisos == []


def test_punto_y_coma_sin_escapar_en_la_url_avisa_del_corte():
    avisos = []
    sondas = gs.cargar("a|http|https://a.example/app;jsessionid=1|200", "", avisos.append)
    # la sonda 1 se queda con la url cortada, pero el log lo dice
    assert [s["destino"] for s in sondas] == ["https://a.example/app"]
    assert any("sonda 2" in m and "sonda 1" in m and r"\;" in m for m in avisos)


@pytest.mark.parametrize("linea", [
    "c|http|https://c.example/#/inicio|200",  # deja fuera el código
    "c|http|https://c.example/#/inicio",      # # pegado a la url
])
def test_almohadilla_sin_escapar_en_la_url_avisa(linea):
    avisos = []
    gs.cargar("", linea, avisos.append)
    assert any(m.startswith("línea 1:") and r"\#" in m for m in avisos)


def test_comentarios_normales_no_avisan():
    avisos = []
    fichero = "# cabecera | con barras\nc|tcp|c.example:1   # comentario\n"
    assert len(gs.cargar("a|tcp|a.example:1 # nota", fichero, avisos.append)) == 2
    assert avisos == []


def test_tope_de_sondas():
    avisos = []
    fichero = "\n".join(f"s{i}|tcp|h.example:{i + 1}" for i in range(gs.MAX_SONDAS + 5))
    assert len(gs.cargar("", fichero, avisos.append)) == gs.MAX_SONDAS
    assert len(avisos) == 1


# ── Salidas para Alloy ───────────────────────────────────────────────────────

def test_modulos_blackbox():
    sondas = gs.cargar("a|http|https://a.example/|200|4;b|http|https://b.example/|302;"
                       "c|http-inseguro|https://c.example/;d|tcp|d.example:22||2", "")
    mods = gs.config_blackbox(sondas)["modules"]
    assert gs.MODULO_RESERVA in mods
    a, b, c, d = (mods[f"sonda_{n}"] for n in "abcd")
    assert a["prober"] == "http" and a["timeout"] == "4s"
    assert a["http"]["valid_status_codes"] == [200] and a["http"]["follow_redirects"] is True
    assert "tls_config" not in a["http"]
    assert b["http"]["follow_redirects"] is False
    assert c["http"]["tls_config"] == {"insecure_skip_verify": True}
    assert d == {"prober": "tcp", "timeout": "2s",
                 "tcp": {"preferred_ip_protocol": "ip4", "ip_protocol_fallback": True}}


def test_targets_con_etiquetas_propias():
    t = gs.targets(gs.cargar("lisa|http|https://l.example/", ""))
    assert t == [{"name": "lisa", "address": "https://l.example/", "module": "sonda_lisa",
                  "sonda": "lisa", "tipo_sonda": "http"}]
    # targets es list(map(string)) en Alloy: todo cadenas
    assert all(isinstance(v, str) for v in t[0].values())


def _ejecutar(tmp_path, variable=None, fichero=None):
    conf = tmp_path / "sondas.conf"
    if fichero is not None:
        conf.write_text(fichero, encoding="utf-8")
    entorno = {k: v for k, v in os.environ.items() if k != gs.VARIABLE}
    if variable is not None:
        entorno[gs.VARIABLE] = variable
    entorno["PYTHONIOENCODING"] = "utf-8"
    yml, js = tmp_path / "m.yml", tmp_path / "t.json"
    r = subprocess.run([sys.executable, SCRIPT, str(conf), str(yml), str(js)], env=entorno,
                       capture_output=True, text=True, encoding="utf-8")
    return r, yaml.safe_load(yml.read_text(encoding="utf-8")), json.loads(js.read_text(encoding="utf-8"))


def test_script_sin_destinos(tmp_path):
    r, mods, targets = _ejecutar(tmp_path)
    assert r.returncode == 0 and r.stderr == ""
    assert "Sin destinos" in r.stdout
    assert targets == [] and list(mods["modules"]) == [gs.MODULO_RESERVA]


def test_script_avisa_y_sigue(tmp_path):
    r, mods, targets = _ejecutar(tmp_path, "lisa|http|https://l.example/",
                                 "﻿gal|tcp|g.example:8080\nmal|http|nada\n")
    assert r.returncode == 0
    assert [t["name"] for t in targets] == ["lisa", "gal"]
    assert "[sondas] AVISO: línea 2:" in r.stderr
    assert "2 sonda(s)" in r.stdout


# ── Cableado ─────────────────────────────────────────────────────────────────

def test_alloy_lee_los_ficheros_que_genera_el_entrypoint():
    alloy = _leer("configs", "alloy", "config.alloy")
    entry = _leer("entrypoint.sh")
    for ruta in ("/etc/alloy/sondas-blackbox.yml", "/etc/alloy/sondas-targets.json"):
        assert f'"{ruta}"' in alloy
        assert ruta in entry
    assert 'prometheus.exporter.blackbox "sondas"' in alloy
    assert "encoding.from_json(local.file.sondas_destinos.content)" in alloy
    assert "targets         = prometheus.exporter.blackbox.sondas.targets" in alloy


def test_entrypoint_genera_como_telemetry_y_no_aborta():
    entry = _leer("entrypoint.sh")
    assert "como_telemetry python3 /opt/pulse-sondas/generar_sondas.py /data/sondas/sondas.conf" in entry
    bloque = entry.split("# ── Sondas de disponibilidad", 1)[1].split("# ── ", 1)[0]
    # Con set -e, el generador va en un if: un fallo deja sondas vacías y Pulse arranca
    assert "if ! como_telemetry python3" in bloque
    assert "echo '[]' | escribir_como_telemetry \"$SONDAS_DESTINOS\"" in bloque


def test_dockerfile_instala_generador_dashboard_y_vacios():
    df = _leer("Dockerfile")
    assert "configs/sondas/generar_sondas.py /opt/pulse-sondas/" in df
    assert "configs/grafana/provisioning/dashboards-sondas/." in df
    assert "/etc/alloy/sondas-targets.json" in df


def test_provider_de_la_carpeta_sondas():
    texto = _leer("configs", "grafana", "provisioning", "dashboards", "dashboards.yaml")
    bloque = texto.split("- name: sondas", 1)[1].split("- name:", 1)[0]
    assert "folder: Sondas" in bloque
    assert "path: /etc/grafana/provisioning/dashboards-sondas" in bloque


def test_dashboard_sondas():
    with open(os.path.join(PROV, "dashboards-sondas", "pulse-sondas.json"), encoding="utf-8") as f:
        d = json.load(f)
    assert d["uid"] == "pulse-sondas" and d["title"] == "Sondas"
    exprs = " ".join(t["expr"] for p in d["panels"] for t in p.get("targets", []))
    for metrica in ("probe_success", "probe_duration_seconds", "probe_ssl_earliest_cert_expiry"):
        assert metrica in exprs
    assert "/d/ayuda-sondas" in json.dumps(d)


def _reglas():
    with open(os.path.join(PROV, "alerting", "sondas-alertas.yaml"), encoding="utf-8") as f:
        doc = yaml.safe_load(f)
    (grupo,) = doc["groups"]
    assert grupo["folder"] == "Sondas"
    return {r["uid"]: r for r in grupo["rules"]}


def test_reglas_de_aviso():
    reglas = _reglas()
    assert set(reglas) == {"sonda-caida", "sonda-lenta", "sonda-certificado"}
    tipos = {uid: r["labels"]["tipo"] for uid, r in reglas.items()}
    assert tipos == {"sonda-caida": "disponibilidad", "sonda-lenta": "latencia",
                     "sonda-certificado": "certificado"}
    for r in reglas.values():
        assert r["labels"]["origen"] == "sonda"
        assert r["labels"]["severidad"] in ("critico", "aviso")
        # Sin sondas no hay datos: no debe saltar nada
        assert r["noDataState"] == "OK"
    umbral = reglas["sonda-certificado"]["data"][2]["model"]["conditions"][0]["evaluator"]
    assert umbral == {"type": "lt", "params": [15]}


def test_uids_de_alertas_unicos_entre_ficheros():
    vistos = {}
    for nombre in os.listdir(os.path.join(PROV, "alerting")):
        with open(os.path.join(PROV, "alerting", nombre), encoding="utf-8") as f:
            for g in yaml.safe_load(f)["groups"]:
                for r in g["rules"]:
                    assert r["uid"] not in vistos, f"{r['uid']} en {nombre} y {vistos[r['uid']]}"
                    vistos[r["uid"]] = nombre
