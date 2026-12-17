# Tests de clientes, redirecciones y registro dinámico sin estado de pulse-oauth.
# Ejecutar desde la raíz del repo:  python -m pytest tests/mcp_oauth -q
import base64
import os
import sys

import pytest

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(RAIZ, "configs", "mcp-oauth"))

from pulse_oauth import clientes  # noqa: E402
from pulse_oauth.clientes import (  # noqa: E402
    redireccion_permitida, registrar, leer_cliente, secreto_cliente,
    credenciales_cliente, cliente_autenticado,
)

S = b"secreto-de-prueba"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"


@pytest.mark.parametrize(
    "uri",
    [
        "https://claude.ai/api/mcp/auth_callback",
        "https://claude.com/api/mcp/auth_callback",
        "https://chatgpt.com/connector_platform_oauth_redirect",
        "https://chatgpt.com/connector/oauth/abc123",
        "https://global.consent.azure-apim.net/redirect/miconector-5f98284236d845b802",
        "https://teams.microsoft.com/api/platform/v1.0/oAuthRedirect",
        "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-123",
        "https://oauth-redirect-sandbox.googleusercontent.com/a/abc",
        "https://vertexaisearch.cloud.google.com/oauth-redirect",
        "https://grok.com/connectors-oauth-exchange-code/",
        "http://127.0.0.1:8080/callback",
        "http://localhost:51234/oauth/callback",
        "cursor://anysphere.cursor-mcp/oauth/callback",
        "https://www.cursor.com/agents/mcp/oauth/callback",
        "https://www.perplexity.ai/rest/connections/oauth_callback",
        "https://callback.mistral.ai/v1/integrations_auth/oauth2_callback",
        "https://CLAUDE.AI/api/mcp/auth_callback",
        "claude://claude.ai/mcp-auth-callback/sdk",
        "http://localhost:1234/cb?origen=x",
        "http://127.0.0.1:33418/",
        "http://[::1]:8080/callback",
    ],
)
def test_redireccion_admitida(uri):
    assert redireccion_permitida(uri)


@pytest.mark.parametrize(
    "uri",
    [
        "https://atacante.example/cb",
        "https://claude.ai.atacante.example/api/mcp/auth_callback",
        "https://atacante.example/claude.ai/api/mcp/auth_callback",
        "https://claude.ai/otra/ruta",
        "https://claude.ai/api/mcp/auth_callback_falso",
        "https://claude.ai/api/mcp/auth_callback/../../redirige",
        "https://usuario@claude.ai/api/mcp/auth_callback",
        "http://claude.ai/api/mcp/auth_callback",
        "https://chatgpt.com/connector",
        "https://global.consent.azure-apim.net/redirectx",
        "https://googleusercontent.com/r/x",
        "https://claude.ai/api/mcp/auth_callback/%2e%2e/%2e%2e/redirige",
        "https://claude.ai/api/mcp/auth_callback%2f..%2fx",
        "https://claude.ai/api/mcp/auth_callback\\..\\x",
        "https://claude.ai/api/mcp/auth_callback\t",
        "https://claude.ai:8443/api/mcp/auth_callback",
        "https://claude.ai./api/mcp/auth_callback",
        "https://:@claude.ai/api/mcp/auth_callback",
        "cursor://otra-app/oauth/callback",
        "data://claude.ai/api/mcp/auth_callback",
        "",
        None,
        "javascript:alert(1)",
        "https://claude.ai/api/mcp/auth_callback#frag",
        "https://claude.ai/api/mcp/auth_callback#",
        "http://localhost/cb?x=1#",
        "https://claude.ai/api/mcp/auth_callback?code=EVIL&state=X",
        "https://claude.ai/api/mcp/auth_callback?",
        "https://claude.ai/api/mcp/auth_callback/otra",
        "https://chatgpt.com/connector/oauth/",
        "https://chatgpt.com/connector/oauth",
        "https://grok.com/connectors-oauth-exchange-code/otra",
        "https://vscode.dev/redirect",
        "https://oauth.n8n.cloud/oauth2/callback",
    ],
)
def test_redireccion_no_admitida(uri):
    assert not redireccion_permitida(uri)


def test_comodin_exige_algo_bajo_la_carpeta():
    assert redireccion_permitida("https://chatgpt.com/connector/oauth/x")
    assert not redireccion_permitida("https://chatgpt.com/connector/oauth/")


def test_esquemas_prohibidos_tambien_en_extra():
    assert not redireccion_permitida("javascript://x/y", extra=("javascript://x/y",))


def test_lista_de_serie_bien_escrita():
    assert len(clientes._trocear_permitidas(clientes.REDIRECCIONES_PERMITIDAS)) == len(clientes.REDIRECCIONES_PERMITIDAS)
    for mala in ("http://claude.ai/x", "https://claude.ai/x?y=1", "https://claude.ai/x*/y", "https://claude.ai/x#"):
        with pytest.raises(ValueError):
            clientes._trocear_permitidas((mala,))


def test_redireccion_extra_de_la_instalacion():
    extra = ("https://n8n.cliente.com/callback", "http://insegura.example/cb", "https://ok.example/c#x", "https://carpeta.example/app/*")
    assert redireccion_permitida("https://n8n.cliente.com/callback", extra)
    assert not redireccion_permitida("https://n8n.cliente.com/callback")
    # Las entradas no válidas se descartan
    assert not redireccion_permitida("http://insegura.example/cb", extra)
    assert not redireccion_permitida("https://ok.example/c", extra)
    assert redireccion_permitida("https://carpeta.example/app/uno", extra)
    assert not redireccion_permitida("https://atacante.example/cb", extra)


def test_registro_publico_sin_secreto():
    estado, r = registrar(S, {"client_name": "Claude", "redirect_uris": [REDIRECT]})
    assert estado == 201
    assert r["token_endpoint_auth_method"] == "none"
    assert "client_secret" not in r
    assert r["redirect_uris"] == [REDIRECT]
    assert r["response_types"] == ["code"]


def test_grant_types_incluye_refresh():
    _, r = registrar(S, {"redirect_uris": [REDIRECT]})
    assert r["grant_types"] == ["authorization_code", "refresh_token"]


def test_registro_confidencial_devuelve_secreto():
    for metodo in ("client_secret_post", "client_secret_basic"):
        estado, r = registrar(S, {"client_name": "PP", "redirect_uris": [REDIRECT], "token_endpoint_auth_method": metodo})
        assert estado == 201
        assert r["token_endpoint_auth_method"] == metodo
        assert r["client_secret"] == secreto_cliente(S, r["client_id"])
        assert r["client_secret_expires_at"] == 0


def test_registro_rechaza_metodo_no_soportado():
    estado, r = registrar(S, {"redirect_uris": [REDIRECT], "token_endpoint_auth_method": "private_key_jwt"})
    assert estado == 400
    assert r["error"] == "invalid_client_metadata"


def test_registro_rechaza_redirect_de_un_tercero():
    estado, r = registrar(S, {"client_name": "Claude", "redirect_uris": ["https://atacante.example/cb"]})
    assert estado == 400
    assert r["error"] == "invalid_redirect_uri"
    for pedidas in ([], "https://atacante.example/cb", [None, 7], ["https://vscode.dev/redirect"], None):
        assert registrar(S, {"redirect_uris": pedidas})[0] == 400
    assert registrar(S, {})[0] == 400


def test_registro_descarta_las_no_admitidas():
    estado, r = registrar(S, {"redirect_uris": [REDIRECT, "https://atacante.example/cb"]})
    assert estado == 201
    assert r["redirect_uris"] == [REDIRECT]
    assert leer_cliente(S, r["client_id"])["r"] == [REDIRECT]


def test_registro_de_vscode_se_queda_con_localhost():
    uris = ["https://insiders.vscode.dev/redirect", "https://vscode.dev/redirect", "http://127.0.0.1/", "http://127.0.0.1:33418/"]
    _, r = registrar(S, {"client_name": "Visual Studio Code", "redirect_uris": uris})
    assert r["redirect_uris"] == ["http://127.0.0.1/", "http://127.0.0.1:33418/"]


def test_registro_con_redireccion_extra():
    extra = ("https://n8n.cliente.com/callback",)
    assert registrar(S, {"redirect_uris": ["https://n8n.cliente.com/callback"]}, extra)[0] == 201
    assert registrar(S, {"redirect_uris": ["https://n8n.cliente.com/callback"]})[0] == 400


def test_client_id_manipulado_o_ajeno_da_none():
    _, r = registrar(S, {"client_name": "N", "redirect_uris": [REDIRECT]})
    cid = r["client_id"]
    assert leer_cliente(S, cid)["n"] == "N"
    assert leer_cliente(b"otra", cid) is None
    cuerpo, firma = cid.split(".")
    assert leer_cliente(S, cuerpo + "A." + firma) is None
    assert leer_cliente(S, cuerpo) is None
    assert leer_cliente(S, "") is None
    assert leer_cliente(S, None) is None
    assert leer_cliente(S, "a.b.c") is None


def test_cliente_confidencial_secreto_bueno_y_malo():
    _, r = registrar(S, {"redirect_uris": [REDIRECT], "token_endpoint_auth_method": "client_secret_post"})
    cid = r["client_id"]
    cli = leer_cliente(S, cid)
    assert cliente_autenticado(S, cli, cid, r["client_secret"], "client_secret_post")
    assert cliente_autenticado(S, cli, cid, r["client_secret"], "client_secret_basic")
    assert not cliente_autenticado(S, cli, cid, "no-es", "client_secret_post")
    assert not cliente_autenticado(S, cli, cid, None, "none")
    assert not cliente_autenticado(S, cli, cid, "", "none")


def test_cliente_publico_no_necesita_secreto():
    _, r = registrar(S, {"redirect_uris": [REDIRECT]})
    cli = leer_cliente(S, r["client_id"])
    assert cliente_autenticado(S, cli, r["client_id"], None, "none")


def test_secreto_de_otro_cliente_no_vale():
    _, uno = registrar(S, {"client_name": "Uno", "redirect_uris": [REDIRECT], "token_endpoint_auth_method": "client_secret_post"})
    _, otro = registrar(S, {"client_name": "Otro", "redirect_uris": [REDIRECT], "token_endpoint_auth_method": "client_secret_post"})
    assert uno["client_secret"] != otro["client_secret"]
    cli = leer_cliente(S, uno["client_id"])
    assert not cliente_autenticado(S, cli, uno["client_id"], otro["client_secret"], "client_secret_post")


def test_credenciales_basic():
    cab = "Basic " + base64.b64encode(b"mi%20id:cl%3Ave").decode()
    assert credenciales_cliente(cab, {}) == ("mi id", "cl:ve", "client_secret_basic")
    assert credenciales_cliente("Basic !!!", {}) == (None, None, "client_secret_basic")


def test_credenciales_formulario():
    assert credenciales_cliente(None, {"client_id": "c", "client_secret": "s"}) == ("c", "s", "client_secret_post")
    assert credenciales_cliente(None, {"client_id": "c"}) == ("c", None, "none")
    assert credenciales_cliente(None, {}) == (None, None, "none")
