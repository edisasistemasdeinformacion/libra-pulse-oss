# Auth proxy de Grafana (issue #68): Grafana solo acepta X-WEBAUTH-USER desde
# nginx (127.0.0.2). Lo que Grafana pida por su cuenta a 127.0.0.1 (webhooks de
# alertas) no entra como admin; los procesos locales entran por la entrada
# interna de nginx (127.0.0.1:3001) con el secreto de cada arranque.
import json
import time

import requests

from conftest import ADMIN, BASE, api_admin, docker_exec, python_con_secreto_interno
from test_login_web import crear_usuario, sesion_de, sesion_libra

URL_TEST_RECEPTOR = "/apis/notifications.alerting.grafana.app/v1beta1/namespaces/default/receivers/-/test"


def secreto_interno():
    """PULSE_SECRETO_INTERNO de /run/pulse-secretos (600 root, lo deja entrypoint.sh)."""
    r = docker_exec("cat", "/run/pulse-secretos/PULSE_SECRETO_INTERNO")
    secreto = r.stdout.strip()
    assert len(secreto) == 64, "PULSE_SECRETO_INTERNO no está en /run/pulse-secretos"
    return secreto


def codigo_curl(*args):
    r = docker_exec("curl", "-s", "-o", "/dev/null", "--max-time", "10", "-w", "%{http_code}", *args, check=False)
    return int(r.stdout.strip() or 0)


def es_admin_del_servidor(uid):
    return api_admin("GET", f"/api/users/{uid}").json().get("isGrafanaAdmin") is True


def probar_webhook(sesion, url, cabeceras, metodo="PUT", cuerpo='{"isGrafanaAdmin":true}'):
    """Botón «Probar» de un punto de contacto webhook nuevo: metodo a url con las cabeceras y el cuerpo
    que pondría el atacante. Devuelve el JSON de Grafana (status y error del webhook)."""
    plantilla = cuerpo
    cuerpo = {
        "integration": {"type": "webhook", "version": "v1", "settings": {
            "url": url, "httpMethod": metodo, "headers": cabeceras,
            "payload": {"template": plantilla}}},
        "alert": {"labels": {"alertname": "e2e-auth-proxy"}, "annotations": {"summary": "e2e"}},
    }
    r = sesion.post(f"{BASE}{URL_TEST_RECEPTOR}", json=cuerpo, timeout=30)
    assert r.status_code == 200, r.text
    return r.json()


def test_webhook_de_un_editor_a_127_0_0_1_da_401():
    uid = crear_usuario("e2eeditor", "e2e-Editor-1", "Editor")
    api_admin("PUT", f"/api/admin/users/{uid}/permissions", {"isGrafanaAdmin": False})
    editor = sesion_de("e2eeditor", "e2e-Editor-1")
    destino = f"/api/admin/users/{uid}/permissions"
    try:
        # El ataque del issue: Grafana se llama a sí mismo con la cabecera del auth proxy
        for host in ("127.0.0.1:3000", "localhost:3000"):
            res = probar_webhook(editor, f"http://{host}{destino}", {"X-WEBAUTH-USER": ADMIN[0]})
            assert res.get("status") == "failure", res
            assert "401" in res.get("error", "") and "auth-proxy.invalid-ip" in res["error"], res
        # Ni por la entrada interna sin el secreto
        res = probar_webhook(editor, f"http://127.0.0.1:3001{destino}", {"X-WEBAUTH-USER": ADMIN[0]})
        assert res.get("status") == "failure" and "403" in res.get("error", ""), res
        assert not es_admin_del_servidor(uid)
        # Control: con el secreto el mismo webhook sí lo haría admin. Prueba que el webhook
        # lleva cabeceras y cuerpo, y que lo único que lo frena es el secreto.
        res = probar_webhook(editor, f"http://127.0.0.1:3001{destino}",
                             {"X-WEBAUTH-USER": ADMIN[0], "X-Pulse-Interno": secreto_interno()})
        assert res.get("status") == "success", res
        assert es_admin_del_servidor(uid)
    finally:
        api_admin("PUT", f"/api/admin/users/{uid}/permissions", {"isGrafanaAdmin": False})


def test_grafana_rechaza_la_cabecera_desde_127_0_0_1():
    assert codigo_curl("-H", f"X-WEBAUTH-USER: {ADMIN[0]}", "http://127.0.0.1:3000/api/user") == 401


def test_entrada_interna_sin_secreto_403():
    url = "http://127.0.0.1:3001/api/user"
    cab = f"X-WEBAUTH-USER: {ADMIN[0]}"
    assert codigo_curl("-H", cab, url) == 403
    assert codigo_curl("-H", cab, "-H", "X-Pulse-Interno: otro", url) == 403
    assert codigo_curl("-H", cab, "-H", "X-Pulse-Interno: ", url) == 403
    # Con el secreto, sí
    assert codigo_curl("-H", cab, "-H", f"X-Pulse-Interno: {secreto_interno()}", url) == 200


def test_grafana_solo_confia_en_nginx():
    # El secreto no está en la configuración de Grafana; la whitelist es la IP de salida de nginx
    ini = docker_exec("cat", "/etc/grafana/grafana.ini").stdout
    assert secreto_interno() not in ini
    assert "whitelist = 127.0.0.2" in ini


def test_camino_de_libra_sigue_siendo_admin():
    s = sesion_libra()
    r = s.get(f"{BASE}/api/user", timeout=10)
    assert r.status_code == 200 and r.json().get("login") == ADMIN[0]
    assert r.json().get("isGrafanaAdmin") is True


def test_pagina_de_inicio_por_la_entrada_interna():
    # Igual que el wizard y la migración del entrypoint: aplicar_config.Sistema.dashboard_inicio()
    # pasa a pulse-inicio una página de inicio puesta por versiones anteriores de Pulse
    # Sin la marca de migración, como en una instalación anterior
    docker_exec("rm", "-f", "/data/grafana/.inicio-pulse-migrado")
    assert api_admin("PATCH", "/api/org/preferences", {"homeDashboardUID": "oracle-resumen"}).status_code == 200
    r = python_con_secreto_interno("import sys; sys.path.insert(0, '/opt/oracle-exporter'); "
                                   "from aplicar_config import Sistema; Sistema().dashboard_inicio()", check=False)
    assert r.returncode == 0, r.stderr
    assert api_admin("GET", "/api/org/preferences").json().get("homeDashboardUID") == "pulse-inicio"


def test_wizard_identifica_al_admin_de_libra():
    # El wizard pregunta a Grafana quién es por la entrada interna (X-WEBAUTH-USER del camino de LIBRA)
    s = sesion_libra()
    r = s.get(f"{BASE}/config/oracle/api/bd", timeout=10)
    assert r.status_code == 200, r.text
    assert r.json().get("ok") is not False


def _mcp(cabeceras, metodo, params, id_=1, sesion=None):
    cab = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json", **cabeceras}
    if sesion:
        cab["Mcp-Session-Id"] = sesion
    cuerpo = {"jsonrpc": "2.0", "method": metodo, "params": params}
    if id_ is not None:
        cuerpo["id"] = id_
    r = requests.post(f"{BASE}/mcp", headers=cab, json=cuerpo, timeout=60)
    return r


def _json_mcp(r):
    texto = r.text.strip()
    if r.headers.get("Content-Type", "").startswith("text/event-stream"):
        texto = "\n".join(l[5:].strip() for l in texto.splitlines() if l.startswith("data:"))
    return json.loads(texto)


def test_mcp_con_cuenta_de_servicio():
    # mcp-grafana habla con Grafana por la entrada interna (GRAFANA_URL :3001 y el secreto, que
    # le añade nginx y reenvía con GRAFANA_FORWARD_HEADERS): con token de cuenta de servicio funciona
    sa = api_admin("POST", "/api/serviceaccounts", {"name": "e2e-mcp-68", "role": "Viewer"})
    if sa.status_code != 201:
        sa = api_admin("GET", "/api/serviceaccounts/search?query=e2e-mcp-68")
        sa_id = sa.json()["serviceAccounts"][0]["id"]
    else:
        sa_id = sa.json()["id"]
    token = api_admin("POST", f"/api/serviceaccounts/{sa_id}/tokens", {"name": f"t{time.time_ns()}"}).json()["key"]
    cab = {"X-Grafana-Service-Account-Token": token}
    ini = _mcp(cab, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                    "clientInfo": {"name": "e2e-68", "version": "1"}})
    assert ini.status_code == 200, ini.text
    sesion = ini.headers.get("Mcp-Session-Id")
    _mcp(cab, "notifications/initialized", {}, id_=None, sesion=sesion)
    r = _mcp(cab, "tools/call", {"name": "search_dashboards", "arguments": {"query": "Inicio"}}, id_=2, sesion=sesion)
    assert r.status_code == 200, r.text
    res = _json_mcp(r)
    assert "error" not in res and not res["result"].get("isError"), res
    assert "pulse-inicio" in json.dumps(res["result"])


FICHEROS_NGINX_CON_SECRETOS = ("/etc/nginx/conf.d/grafana.conf", "/etc/nginx/njs/auth_token.js")


def test_ficheros_de_nginx_con_secretos_solo_para_root():
    # grafana.conf lleva PULSE_SECRETO_INTERNO; auth_token.js, GRAFANA_HMAC_SECRET
    for fichero in FICHEROS_NGINX_CON_SECRETOS:
        assert docker_exec("stat", "-c", "%a %U %G", fichero).stdout.strip() == "600 root root", fichero
        r = docker_exec("runuser", "-u", "telemetry", "--", "cat", fichero, check=False)
        assert r.returncode != 0 and secreto_interno() not in r.stdout, fichero


def test_nginx_recarga_y_el_camino_de_libra_sigue_entrando():
    # El maestro de nginx (root) lee la configuración y los módulos njs al arrancar y al recargar
    docker_exec("nginx", "-t")
    docker_exec("nginx", "-s", "reload")
    time.sleep(2)
    s = sesion_libra()
    r = s.get(f"{BASE}/api/user", timeout=10)
    assert r.status_code == 200 and r.json().get("login") == ADMIN[0]
