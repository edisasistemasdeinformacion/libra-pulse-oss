# Servicios de loopback que reciben identidad de nginx (continuación del issue #68):
# el wizard (127.0.0.1:9180), mcp-grafana (127.0.0.1:8686) y el informe Statspack
# (127.0.0.1:8688) solo la aceptan con el secreto que añade nginx (X-Pulse-Interno).
# Lo que Grafana pida por su cuenta (el «Probar» de un webhook de un Editor, directo
# o tras una redirección de un servidor externo) no lo lleva y recibe 403.
import time
import urllib.parse

import pytest

from conftest import ADMIN, BASE, docker_exec
from test_auth_proxy import probar_webhook, secreto_interno
from test_login_web import crear_usuario, sesion_de, sesion_libra

# Hace de servidor externo que redirige: en el contenedor, para no depender de la red
PUERTO_REDIRECTOR = 18999
REDIRECTOR = f"""
import http.server, urllib.parse
class H(http.server.BaseHTTPRequestHandler):
    def _r(self):
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        self.send_response(int(q["c"][0]))
        self.send_header("Location", q["u"][0])
        self.send_header("Content-Length", "0")
        self.end_headers()
    do_GET = do_POST = do_PUT = _r
    def log_message(self, *a):
        pass
http.server.HTTPServer(("127.0.0.1", {PUERTO_REDIRECTOR}), H).serve_forever()
"""

WIZARD = "http://127.0.0.1:9180/config/oracle/"
MCP = "http://127.0.0.1:8686/mcp"
STATSPACK = "http://127.0.0.1:8688/statspack/informe?var-database=e2e&t=1765790220000"
COMO_ADMIN = {"X-WEBAUTH-USER": ADMIN[0]}
MCP_ACCEPT = {"Accept": "application/json, text/event-stream"}
MCP_TOOLS_CALL = ('{"jsonrpc":"2.0","id":2,"method":"tools/call",'
                  '"params":{"name":"search_dashboards","arguments":{"query":"Inicio"}}}')


@pytest.fixture(scope="module")
def redirector():
    docker_exec("sh", "-c", f"nohup python3 -c '{REDIRECTOR}' >/dev/null 2>&1 &")
    for _ in range(20):
        if docker_exec("curl", "-s", "-o", "/dev/null", "-w", "%{http_code}",
                       f"http://127.0.0.1:{PUERTO_REDIRECTOR}/?c=302&u=/", check=False).stdout == "302":
            break
        time.sleep(0.5)
    yield lambda codigo, destino: (f"http://127.0.0.1:{PUERTO_REDIRECTOR}/?"
                                   + urllib.parse.urlencode({"c": codigo, "u": destino}))
    docker_exec("pkill", "-f", f"127.0.0.1\", {PUERTO_REDIRECTOR}", check=False)


@pytest.fixture(scope="module")
def editor():
    crear_usuario("e2eeditorlb", "e2e-Editor-1", "Editor")
    return sesion_de("e2eeditorlb", "e2e-Editor-1")


def _probar(sesion, url, cabeceras, cuerpo="{}"):
    """«Probar» de un webhook POST; devuelve (status, error) de Grafana."""
    res = probar_webhook(sesion, url, cabeceras, metodo="POST", cuerpo=cuerpo)
    return res.get("status"), res.get("error", "")


def _rechazado(resultado, codigo=403):
    status, error = resultado
    return status == "failure" and f"status {codigo}" in error


def _llamadas_mcp():
    """Líneas «Tool call» del log de mcp-grafana (usuario de Grafana e identity_status de cada una)."""
    log = docker_exec("cat", "/var/log/supervisor/grafana-mcp.err", check=False).stdout
    return [l for l in log.splitlines() if 'msg="Tool call"' in l]


def test_webhook_al_wizard_no_entra_como_admin(editor, redirector):
    pendiente = docker_exec("test", "-f", "/run/pulse-config/wizard-pendiente", check=False).returncode
    # Directo (Grafana prohíbe Origin y Referer en un webhook; aunque no lo hiciera, 403)
    assert _rechazado(_probar(editor, WIZARD + "api/omitir", COMO_ADMIN))
    assert _rechazado(_probar(editor, WIZARD + "api/guardar", COMO_ADMIN, '{"bases":[]}'))
    # Redirección de un servidor externo: 302 pasa a GET (lectura), 307 mantiene el POST
    assert _rechazado(_probar(editor, redirector(302, WIZARD + "api/bd"), COMO_ADMIN))
    assert _rechazado(_probar(editor, redirector(302, WIZARD), COMO_ADMIN))
    assert _rechazado(_probar(editor, redirector(307, WIZARD + "api/omitir"), COMO_ADMIN))
    # Nada ha cambiado
    assert docker_exec("test", "-f", "/run/pulse-config/wizard-pendiente", check=False).returncode == pendiente
    # Control: con el secreto de nginx la misma redirección sí entraría como admin. Prueba
    # que la cabecera llega tras la redirección y que lo único que la frena es el secreto.
    assert _probar(editor, redirector(302, WIZARD + "api/bd"),
                   {**COMO_ADMIN, "X-Pulse-Interno": secreto_interno()}) == ("success", "")


def test_webhook_al_mcp_no_entra_como_admin(editor, redirector):
    # mcp-grafana da por buena la cabecera como credencial, pero no tiene secreto propio:
    # al preguntar a Grafana quién es, la entrada interna de nginx responde 403 y la
    # herramienta no se ejecuta. El error va dentro de la respuesta JSON-RPC (HTTP 200,
    # «success» para el webhook): se comprueba en el log de mcp-grafana.
    antes = len(_llamadas_mcp())
    _probar(editor, MCP, {**COMO_ADMIN, **MCP_ACCEPT}, MCP_TOOLS_CALL)
    _probar(editor, redirector(307, MCP), {**COMO_ADMIN, **MCP_ACCEPT}, MCP_TOOLS_CALL)
    nuevas = _llamadas_mcp()[antes:]
    assert len(nuevas) == 2, nuevas
    for l in nuevas:
        assert 'grafana_user=""' in l and "result=error" in l and "identity_status=403" in l, l
    # Control: con el secreto, la misma llamada se ejecutaría como admin
    _probar(editor, MCP, {**COMO_ADMIN, **MCP_ACCEPT, "X-Pulse-Interno": secreto_interno()}, MCP_TOOLS_CALL)
    control = _llamadas_mcp()[antes + 2:]
    assert len(control) == 1 and f"grafana_user={ADMIN[0]} " in control[0] and "result=ok" in control[0], control


def test_webhook_al_informe_statspack_403(editor, redirector):
    # El servicio no mira identidad: confía en que nginx ya ha comprobado el permiso
    assert _rechazado(_probar(editor, redirector(302, STATSPACK), {}))
    assert _rechazado(_probar(editor, redirector(302, STATSPACK), COMO_ADMIN))


def test_mcp_grafana_no_tiene_el_secreto_en_su_configuracion():
    # Como telemetry, su usuario: el contenedor no da CAP_SYS_PTRACE a root para leer /proc de otro
    pid = docker_exec("pgrep", "-x", "mcp-grafana").stdout.split()[0]
    entorno = docker_exec("runuser", "-u", "telemetry", "--", "cat", f"/proc/{pid}/environ").stdout.split("\0")
    assert not any(v.startswith("GRAFANA_EXTRA_HEADERS=") for v in entorno)
    assert "GRAFANA_FORWARD_HEADERS=X-WEBAUTH-USER,X-Pulse-Interno" in entorno


def test_informe_statspack_por_nginx():
    # Regresión: desde Grafana (camino de LIBRA) el enlace llega al servicio, que responde
    # con su página (sin Oracle configurado, «enlace no válido» o la explicación), no 403
    r = sesion_libra().get(f"{BASE}/statspack/informe?var-database=e2e&t=1765790220000", timeout=60,
                           allow_redirects=False)
    assert r.status_code != 403 and "Statspack" in r.text, (r.status_code, r.text[:300])
    # Y con una sesión de /login con permiso sobre los dashboards de Oracle
    crear_usuario("e2eviewerlb", "e2e-Viewer-1", "Viewer")
    r = sesion_de("e2eviewerlb", "e2e-Viewer-1").get(
        f"{BASE}/statspack/informe?var-database=e2e&t=1765790220000", timeout=60, allow_redirects=False)
    assert r.status_code != 403 and "Statspack" in r.text, (r.status_code, r.text[:300])


def test_wizard_por_config_con_un_admin_de_login():
    # Regresión: el camino de usuario (/login) sigue llegando al wizard con su sesión
    crear_usuario("e2eadminlb", "e2e-Admin-2", "Admin")
    s = sesion_de("e2eadminlb", "e2e-Admin-2")
    r = s.get(f"{BASE}/config/oracle/api/bd", timeout=10)
    assert r.status_code == 200, r.text
    assert "bases" in r.json()
    # Un Editor por el mismo camino, 403 (lo decide el wizard preguntando a Grafana)
    r = sesion_de("e2eeditorlb", "e2e-Editor-1").get(f"{BASE}/config/oracle/api/bd", timeout=10)
    assert r.status_code == 403
