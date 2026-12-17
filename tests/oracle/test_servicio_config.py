# Tests del servicio HTTP del wizard de Oracle de Pulse.
# Ejecutar desde la raíz del repo:  python -m pytest tests/oracle -q
import http.client
import dataclasses
import json
import os
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
ORACLE = os.path.join(RAIZ, "configs", "oracle")
sys.path.insert(0, ORACLE)

from aplicar_config import Rutas  # noqa: E402
from config_bd import POR_DEFECTO  # noqa: E402
import servicio_config  # noqa: E402


class SistemaFalso:
    def reiniciar_exporter(self):
        pass

    def reiniciar_statspack(self):
        pass

    def dashboard_inicio(self):
        pass


# --- Grafana falso: identifica por cookie libra_pulse_session o X-WEBAUTH-USER ---
# usuario -> (isGrafanaAdmin, rol en su org actual)
USUARIOS = {
    "admin": (True, "Admin"),        # el de LIBRA (auth proxy)
    "orgadmin": (False, "Admin"),
    "superadmin": (True, "Viewer"),
    "editor": (False, "Editor"),
    "viewer": (False, "Viewer"),
    "sinoracle": (False, "Viewer"),  # sin permiso sobre los dashboards de Oracle
}


class GrafanaFalso:
    def __init__(self):
        self.peticiones = []   # (metodo, ruta, cabeceras)
        self.caida = False
        gf = self

        class Manejador(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _enviar(self, estado, valor, cookies=()):
                cuerpo = json.dumps(valor).encode("utf-8")
                self.send_response(estado)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(cuerpo)))
                for c in cookies:
                    self.send_header("Set-Cookie", c)
                self.end_headers()
                self.wfile.write(cuerpo)

            def _sesion(self):
                for parte in (self.headers.get("Cookie") or "").split(";"):
                    parte = parte.strip()
                    if parte.startswith("libra_pulse_session="):
                        return parte.split("=", 1)[1]
                return None

            def _usuario(self):
                proxy = self.headers.get("X-WEBAUTH-USER")
                if proxy:
                    return proxy if proxy in USUARIOS else None
                return self._sesion()

            def _atender(self):
                gf.peticiones.append((self.command, self.path, dict(self.headers)))
                if gf.caida:
                    self._enviar(500, {"message": "caída"})
                    return
                u = self._usuario()
                if self.command == "POST" and self.path == "/api/user/auth-tokens/rotate":
                    if self._sesion() == "rotar-viewer":
                        self._enviar(200, {}, ["libra_pulse_session=viewer; Path=/; HttpOnly; SameSite=Lax",
                                               "grafana_session_expiry=1797446447; Path=/; SameSite=Lax"])
                    elif self._sesion() == "rotar-admin":
                        self._enviar(200, {}, ["libra_pulse_session=orgadmin; Path=/; HttpOnly; SameSite=Lax"])
                    else:
                        self._enviar(401, {"message": "Unauthorized"})
                    return
                if u in ("rotar-viewer", "rotar-admin"):
                    # Grafana 13 no dice en el cuerpo que la sesión pide rotación
                    self._enviar(401, {"message": "Unauthorized", "traceID": ""})
                    return
                if u not in USUARIOS:
                    self._enviar(401, {"message": "Unauthorized"})
                    return
                admin, rol = USUARIOS[u]
                if self.path == "/api/user":
                    self._enviar(200, {"id": 7, "login": u, "isGrafanaAdmin": admin, "orgId": 1})
                elif self.path == "/api/dashboards/uid/oracle-resumen":
                    if u == "sinoracle":
                        self._enviar(403, {"message": "Access denied"})
                    else:
                        self._enviar(200, {"dashboard": {"uid": "oracle-resumen"}})
                elif self.path == "/api/user/orgs":
                    self._enviar(200, [{"orgId": 2, "name": "Otra", "role": "Admin"},
                                       {"orgId": 1, "name": "Main Org.", "role": rol}])
                else:
                    self._enviar(404, {"message": "Not found"})

            do_GET = _atender
            do_POST = _atender

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), Manejador)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def cerrar(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def grafana():
    gf = GrafanaFalso()
    yield gf
    gf.cerrar()


# Secreto de cada arranque que nginx añade en X-Pulse-Interno (PULSE_SECRETO_INTERNO)
SECRETO_NGINX = "s3cr3t0-de-nginx"


@pytest.fixture
def entorno(tmp_path, grafana, monkeypatch):
    monkeypatch.setenv("PULSE_SECRETO_INTERNO", SECRETO_NGINX)
    r = Rutas(
        dbs=str(tmp_path / "datos" / "oracle-databases.yaml"),
        omitido=str(tmp_path / "datos" / ".wizard-omitido"),
        bandera=str(tmp_path / "run" / "wizard-pendiente"),
        base=os.path.join(ORACLE, "oracle-exporter-base.yaml"),
        toml=os.path.join(ORACLE, "oracle-metrics.toml"),
        salida=str(tmp_path / "salida"),
        alert=str(tmp_path / "alert.json"),
        sqltext=str(tmp_path / "sqltext.json"),
        targets=str(tmp_path / "targets.json"),
    )
    # Ninguna ruta puede caer fuera de tmp_path (una nueva sin pasar iría a
    # /etc/... del sistema: en Linux falla el guardado y en Windows se escribe en C:\etc)
    for campo in dataclasses.fields(Rutas):
        if campo.name not in ("base", "toml"):
            assert getattr(r, campo.name).startswith(str(tmp_path)), campo.name
    os.makedirs(os.path.dirname(r.dbs))
    os.makedirs(os.path.dirname(r.bandera))
    llamadas = Registro()

    def probar_falso(url, usuario, password, **kw):
        llamadas.append((url, usuario, password))
        llamadas.tipos.append(kw.get("tipo"))
        return {"ok": True, "version": "19", "contenedor": "X", "faltan": [],
                "error": None, "avisos": []}

    srv = servicio_config.crear_servidor(0, r, SistemaFalso(), probar=probar_falso,
                                         url_grafana=grafana.url)
    hilo = threading.Thread(target=srv.serve_forever, daemon=True)
    hilo.start()
    yield srv.server_address[1], r, llamadas
    srv.shutdown()
    srv.server_close()


SESION_ADMIN = {"Cookie": "libra_pulse_session=orgadmin"}


class Registro(list):
    """Llamadas a probar(): (url, usuario, password), y en .tipos el tipo de cada una."""

    def __init__(self):
        super().__init__()
        self.tipos = []


def peticion(puerto, metodo, ruta, cuerpo=None, origin="auto", cabeceras=None, crudo=None,
             respuesta=False, secreto=SECRETO_NGINX):
    """Por defecto entra como Admin de la org (sesión de Grafana tras /login), a través
    de nginx (con su secreto; secreto=None, sin él)."""
    c = http.client.HTTPConnection("127.0.0.1", puerto, timeout=10)
    h = dict(SESION_ADMIN if cabeceras is None else cabeceras)
    if secreto is not None:
        h.setdefault("X-Pulse-Interno", secreto)
    if origin == "auto":
        origin = f"http://127.0.0.1:{puerto}"
    if origin:
        h["Origin"] = origin
    datos = crudo
    if cuerpo is not None:
        datos = json.dumps(cuerpo).encode("utf-8")
    if datos is not None:
        h["Content-Type"] = "application/json"
    c.request(metodo, ruta, body=datos, headers=h)
    resp = c.getresponse()
    texto = resp.read()
    c.close()
    if respuesta:
        return resp, texto
    return resp.status, resp.getheader("Content-Type"), texto


def bd(nombre="libra", **extra):
    return {"nombre": nombre, "url": "h:1521/S", "username": "PULSE_MON",
            "password": "secreto", **extra}


def version_actual(puerto):
    return json.loads(peticion(puerto, "GET", "/config/oracle/api/bd")[2])["version"]


def guardar(puerto, bases, version=None, **extra):
    """Como el navegador: con la versión que da api/bd (salvo que se pase otra)."""
    if version is None:
        version = version_actual(puerto)
    return peticion(puerto, "POST", "/config/oracle/api/guardar",
                    {"bases": bases, "version": version, **extra})


def test_get_pagina_html(entorno):
    puerto, _, _ = entorno
    st, tipo, cuerpo = peticion(puerto, "GET", "/config/oracle/")
    assert st == 200 and tipo == "text/html; charset=utf-8"
    assert b"Volver a Pulse" in cuerpo


def test_get_bd_no_devuelve_password(entorno):
    puerto, _, _ = entorno
    assert guardar(puerto, [bd()])[0] == 200
    st, tipo, cuerpo = peticion(puerto, "GET", "/config/oracle/api/bd")
    assert st == 200 and tipo.startswith("application/json")
    assert b"secreto" not in cuerpo
    datos = json.loads(cuerpo)
    assert datos["bases"][0]["nombre"] == "libra"
    assert datos["bases"][0]["tiene_password"] is True
    assert "password" not in datos["bases"][0]
    assert datos["pendiente"] is False
    assert "codigo_sugerido" in datos


def test_guardar_y_releer(entorno):
    puerto, r, _ = entorno
    st, _, cuerpo = guardar(puerto, [bd(), bd("otra", url="h2:1521/T")])
    assert st == 200 and json.loads(cuerpo)["ok"] is True
    assert os.path.isfile(r.dbs)
    datos = json.loads(peticion(puerto, "GET", "/config/oracle/api/bd")[2])
    assert [b["nombre"] for b in datos["bases"]] == ["libra", "otra"]
    assert datos["bases"][0]["queryTimeout"] == POR_DEFECTO["queryTimeout"]
    # editar dejando la contraseña vacía conserva la guardada
    st, _, cuerpo = guardar(puerto, [bd(password="", nombre_original="libra", cdb="CDB1"),
                                     bd("otra", url="h2:1521/T")])
    assert st == 200 and json.loads(cuerpo)["ok"] is True
    texto = open(r.dbs, encoding="utf-8").read()
    assert "secreto" in texto and "CDB1" in texto


@pytest.mark.parametrize("cambio", [{"url": "atacante:1521/x"}, {"username": "OTRO"}])
def test_guardar_no_lleva_la_password_guardada_a_otra_url_u_otro_usuario(entorno, cambio):
    puerto, r, _ = entorno
    guardar(puerto, [bd()])
    antes = open(r.dbs, encoding="utf-8").read()
    st, _, cuerpo = guardar(puerto, [bd(password="", nombre_original="libra", **cambio)])
    res = json.loads(cuerpo)
    assert st == 400 and res["ok"] is False
    assert res["errores"] == ["«libra»: Escribe la contraseña: has cambiado la URL o el usuario."]
    assert open(r.dbs, encoding="utf-8").read() == antes


def test_guardar_entrada_nueva_no_hereda_la_password_de_otra_bd(entorno):
    puerto, r, _ = entorno
    guardar(puerto, [bd()])
    antes = open(r.dbs, encoding="utf-8").read()
    # una copia que apunta a «libra» con otra url, o dos que vienen de la misma
    for bases in ([bd("nueva", password="", nombre_original="libra", url="atacante:1521/x")],
                  [bd(password=""), bd("copia", password="", nombre_original="libra")]):
        st, _, cuerpo = guardar(puerto, bases)
        assert st == 400 and json.loads(cuerpo)["ok"] is False
    assert open(r.dbs, encoding="utf-8").read() == antes


@pytest.mark.parametrize("campo", ["url", "username"])
def test_probar_con_url_o_usuario_null_no_da_500(entorno, campo):
    puerto, _, llamadas = entorno
    guardar(puerto, [bd()])
    # con la contraseña guardada y con una escrita
    for password in ("", "nueva"):
        st, _, cuerpo = peticion(puerto, "POST", "/config/oracle/api/probar",
                                 bd(password=password, nombre_original="libra", **{campo: None}))
        assert st == 200 and json.loads(cuerpo)["ok"] is True


def test_guardar_invalido_devuelve_errores(entorno):
    puerto, r, _ = entorno
    st, _, cuerpo = guardar(puerto, [bd(url="mal")])
    res = json.loads(cuerpo)
    assert st == 200 and res["ok"] is False and res["errores"]
    assert not os.path.exists(r.dbs)


# --- guardar con dos pestañas, carga fallida y vaciar ---

def test_get_bd_devuelve_la_version_del_fichero(entorno):
    puerto, r, _ = entorno
    assert version_actual(puerto) == ""   # sin fichero
    guardar(puerto, [bd()])
    v = version_actual(puerto)
    assert len(v) == 64
    with open(r.dbs, "ab") as f:
        f.write(b"# cambio a mano\n")
    assert version_actual(puerto) not in ("", v)


def test_dos_pestanas_la_segunda_no_borra_lo_de_la_primera(entorno):
    puerto, r, _ = entorno
    guardar(puerto, [bd()])
    # las dos pestañas cargan la misma versión
    v = version_actual(puerto)
    st, _, cuerpo = guardar(puerto, [bd(), bd("nueva", url="n:1521/N")], version=v)
    assert st == 200 and json.loads(cuerpo)["ok"] is True
    # la segunda guarda su lista (sin «nueva»): 409 y el fichero sigue con las dos
    st, _, cuerpo = guardar(puerto, [bd(username="OTRO")], version=v)
    res = json.loads(cuerpo)
    assert st == 409 and res["ok"] is False and "Recarga" in res["errores"][0]
    datos = json.loads(peticion(puerto, "GET", "/config/oracle/api/bd")[2])
    assert [b["nombre"] for b in datos["bases"]] == ["libra", "nueva"]
    assert "OTRO" not in open(r.dbs, encoding="utf-8").read()


def test_cambio_a_mano_entre_medias_da_409(entorno):
    puerto, r, _ = entorno
    guardar(puerto, [bd()])
    v = version_actual(puerto)
    with open(r.dbs, "a", encoding="utf-8") as f:
        f.write("  amano:\n    username: U\n    password: p\n    url: h:1/S\n")
    st, _, _ = guardar(puerto, [bd()], version=v)
    assert st == 409
    assert "amano:" in open(r.dbs, encoding="utf-8").read()


@pytest.mark.parametrize("version", ["", "x" * 64])
def test_version_vieja_o_inventada_da_409(entorno, version):
    puerto, r, _ = entorno
    guardar(puerto, [bd()])
    antes = open(r.dbs, "rb").read()
    st, _, _ = guardar(puerto, [bd("otra")], version=version)
    assert st == 409 and open(r.dbs, "rb").read() == antes


@pytest.mark.parametrize("cuerpo", [
    {"bases": [{"nombre": "libra", "url": "h:1/S", "username": "U", "password": "p"}]},
    {"bases": [], "vaciar": True},
    {"bases": [], "version": 5, "vaciar": True},
])
def test_sin_version_400_y_sin_cambios(entorno, cuerpo):
    puerto, r, _ = entorno
    guardar(puerto, [bd()])
    antes = open(r.dbs, "rb").read()
    st, _, resp = peticion(puerto, "POST", "/config/oracle/api/guardar", cuerpo)
    assert st == 400 and "versión" in json.loads(resp)["errores"][0]
    assert open(r.dbs, "rb").read() == antes


@pytest.mark.parametrize("vaciar", [None, False, "true", 1])
def test_lista_vacia_sin_confirmar_no_borra_el_fichero(entorno, vaciar):
    # cargar() falló (401/503) y la página manda bases=[]: no se borra nada
    puerto, r, _ = entorno
    guardar(puerto, [bd()])
    antes = open(r.dbs, "rb").read()
    extra = {} if vaciar is None else {"vaciar": vaciar}
    st, _, resp = guardar(puerto, [], **extra)
    assert st == 400 and "confirmar" in json.loads(resp)["errores"][0]
    assert open(r.dbs, "rb").read() == antes


def test_vaciar_confirmado_quita_la_configuracion(entorno):
    puerto, r, _ = entorno
    guardar(puerto, [bd()])
    st, _, resp = guardar(puerto, [], vaciar=True)
    assert st == 200 and json.loads(resp)["ok"] is True
    assert not os.path.exists(r.dbs) and os.path.exists(r.omitido)


def test_pagina_comprueba_la_carga_y_manda_version_y_vaciar():
    # La página no guarda si api/bd ha fallado (r.ok) y solo vacía con confirmación
    with open(servicio_config.PAGINA, encoding="utf-8") as f:
        html = f.read()
    assert "if (!r.ok)" in html
    assert "version: version" in html
    assert "window.confirm(" in html and "datos.vaciar = true" in html
    assert "if (version === null)" in html


@pytest.mark.parametrize("cuerpo", [
    {"bases": "x"},
    {"bases": ["x"]},
    {"bases": [{"url": "h:1/S"}]},
    {"bases": [{"nombre": "a", "url": 5}]},
    {"bases": [{"nombre": 3}]},
    [],
])
def test_guardar_forma_incorrecta_400(entorno, cuerpo):
    puerto, r, _ = entorno
    st, _, resp = peticion(puerto, "POST", "/config/oracle/api/guardar", cuerpo)
    assert st == 400 and json.loads(resp)["ok"] is False
    assert not os.path.exists(r.dbs)


def test_json_invalido_400_y_cuerpo_grande_413(entorno):
    puerto, _, _ = entorno
    assert peticion(puerto, "POST", "/config/oracle/api/guardar", crudo=b"{no")[0] == 400
    grande = b'{"bases": [], "x": "' + b"a" * 70000 + b'"}'
    assert peticion(puerto, "POST", "/config/oracle/api/guardar", crudo=grande)[0] == 413


def test_post_con_origin_ajeno_403_y_sin_cambios(entorno):
    puerto, r, _ = entorno
    for origin in ("http://evil.example", "http://127.0.0.1:1", None):
        st, _, _ = peticion(puerto, "POST", "/config/oracle/api/guardar",
                            {"bases": [bd()]}, origin=origin)
        assert st == 403
    assert not os.path.exists(r.dbs)
    st, _, _ = peticion(puerto, "POST", "/config/oracle/api/omitir", {}, origin="http://evil.example")
    assert st == 403 and not os.path.exists(r.omitido)


def test_referer_valido_si_falta_origin(entorno):
    puerto, r, _ = entorno
    st, _, _ = peticion(puerto, "POST", "/config/oracle/api/guardar",
                        {"bases": [bd()], "version": ""}, origin=None, cabeceras={**SESION_ADMIN,
                                                "Referer": f"http://127.0.0.1:{puerto}/config/oracle/"})
    assert st == 200 and os.path.isfile(r.dbs)


def test_probar_usa_password_guardada_si_viene_vacia(entorno, monkeypatch):
    puerto, _, llamadas = entorno
    guardar(puerto, [bd(), bd("env", password="${ORACLE_CLAVE_TEST}")])
    st, _, cuerpo = peticion(puerto, "POST", "/config/oracle/api/probar",
                             bd(password="", nombre_original="libra"))
    assert st == 200 and json.loads(cuerpo)["ok"] is True
    assert llamadas[-1] == ("h:1521/S", "PULSE_MON", "secreto")
    # con password escrita se usa esa
    peticion(puerto, "POST", "/config/oracle/api/probar", bd(password="nueva"))
    assert llamadas[-1][2] == "nueva"
    # ${VAR} inexistente: error claro
    monkeypatch.delenv("ORACLE_CLAVE_TEST", raising=False)
    n = len(llamadas)
    res = json.loads(peticion(puerto, "POST", "/config/oracle/api/probar",
                              bd("env", password="", nombre_original="env"))[2])
    assert res["ok"] is False and "ORACLE_CLAVE_TEST" in res["error"] and len(llamadas) == n
    # ${VAR} existente: se expande
    monkeypatch.setenv("ORACLE_CLAVE_TEST", "expandida")
    peticion(puerto, "POST", "/config/oracle/api/probar",
             bd("env", password="", nombre_original="env"))
    assert llamadas[-1][2] == "expandida"


def test_omitir_quita_pendiente(entorno):
    puerto, r, _ = entorno
    assert json.loads(peticion(puerto, "GET", "/config/oracle/api/bd")[2])["pendiente"] is True
    st, _, cuerpo = peticion(puerto, "POST", "/config/oracle/api/omitir", {})
    assert st == 200 and json.loads(cuerpo) == {"ok": True}
    assert json.loads(peticion(puerto, "GET", "/config/oracle/api/bd")[2])["pendiente"] is False


def test_estado_sin_prometheus_devuelve_vacio(entorno, monkeypatch):
    puerto, _, _ = entorno

    original = servicio_config.urllib.request.urlopen

    def roto(req, *a, **k):
        # solo falla Prometheus; Grafana (control de acceso) sigue respondiendo
        if not isinstance(req, str) or "9090" not in req:
            return original(req, *a, **k)
        raise OSError("sin prometheus")

    monkeypatch.setattr(servicio_config.urllib.request, "urlopen", roto)
    st, _, cuerpo = peticion(puerto, "GET", "/config/oracle/api/estado")
    assert st == 200 and json.loads(cuerpo) == {}


def test_ruta_desconocida_404(entorno):
    puerto, _, _ = entorno
    assert peticion(puerto, "GET", "/config/oracle/nada")[0] == 404


def test_probar_error_de_variable_no_filtra_resto_de_password(entorno, monkeypatch):
    # La variable va escrita en el fichero: desde el navegador, «Abc123${ORACLE_FALTA_X}»
    # es una contraseña literal (se guarda como Abc123$${ORACLE_FALTA_X})
    puerto, r, llamadas = entorno
    monkeypatch.delenv("ORACLE_FALTA_X", raising=False)
    _escribir_dbs(r, "Abc123${ORACLE_FALTA_X}")
    st, _, cuerpo = peticion(puerto, "POST", "/config/oracle/api/probar",
                             bd("libra", password="", nombre_original="libra"))
    res = json.loads(cuerpo)
    assert res["ok"] is False and "ORACLE_FALTA_X" in res["error"]
    assert "Abc123" not in cuerpo.decode("utf-8")
    # escrita en el navegador es literal: se prueba tal cual
    guardar(puerto, [bd("mix", password="Abc123${ORACLE_FALTA_X}")])
    peticion(puerto, "POST", "/config/oracle/api/probar",
             bd("mix", password="", nombre_original="mix"))
    assert llamadas[-1][2] == "Abc123${ORACLE_FALTA_X}"


def test_content_length_negativo_400(entorno):
    puerto, _, _ = entorno
    c = http.client.HTTPConnection("127.0.0.1", puerto, timeout=5)
    c.putrequest("POST", "/config/oracle/api/guardar")
    c.putheader("Origin", f"http://127.0.0.1:{puerto}")
    c.putheader("Content-Length", "-1")
    c.putheader("Cookie", SESION_ADMIN["Cookie"])
    c.putheader("X-Pulse-Interno", SECRETO_NGINX)
    c.endheaders()
    resp = c.getresponse()
    assert resp.status == 400
    c.close()


def test_ruta_sin_barra_redirige_301(entorno):
    puerto, _, _ = entorno
    c = http.client.HTTPConnection("127.0.0.1", puerto, timeout=5)
    c.request("GET", "/config/oracle", headers={**SESION_ADMIN, "X-Pulse-Interno": SECRETO_NGINX})
    resp = c.getresponse()
    assert resp.status == 301 and resp.getheader("Location") == "/config/oracle/"
    c.close()


def test_error_interno_no_expone_detalle(entorno, monkeypatch):
    puerto, _, _ = entorno

    def roto(*a, **k):
        raise RuntimeError("detalle-secreto-interno")

    monkeypatch.setattr(servicio_config, "wizard_pendiente", roto)
    st, _, cuerpo = peticion(puerto, "GET", "/config/oracle/api/bd")
    assert st == 500 and b"detalle-secreto-interno" not in cuerpo
    assert json.loads(cuerpo)["errores"] == ["Error interno del servicio."]


# --- control de acceso: solo rol Admin de Grafana ---

@pytest.mark.parametrize("cabeceras", [
    {"X-WEBAUTH-USER": "admin"},                         # camino de LIBRA (auth proxy)
    {"Cookie": "otra=1; libra_pulse_session=orgadmin"},  # Admin de la org por /login
    {"Cookie": "libra_pulse_session=superadmin"},        # admin del servidor, Viewer en la org
])
def test_admin_puede_usar_pagina_y_api(entorno, cabeceras):
    puerto, r, _ = entorno
    st, _, _ = peticion(puerto, "GET", "/config/oracle/", cabeceras=cabeceras)
    assert st == 200
    st, _, _ = peticion(puerto, "GET", "/config/oracle/api/bd", cabeceras=cabeceras)
    assert st == 200
    st, _, _ = peticion(puerto, "POST", "/config/oracle/api/omitir", {}, cabeceras=cabeceras)
    assert st == 200 and os.path.exists(r.omitido)


@pytest.mark.parametrize("usuario", ["viewer", "editor"])
def test_no_admin_403_en_pagina_y_api_sin_cambios(entorno, usuario):
    puerto, r, _ = entorno
    cab = {"Cookie": f"libra_pulse_session={usuario}"}
    st, tipo, cuerpo = peticion(puerto, "GET", "/config/oracle/", cabeceras=cab)
    assert st == 403 and tipo.startswith("text/html")
    assert "Solo los administradores".encode("utf-8") in cuerpo
    st, tipo, cuerpo = peticion(puerto, "GET", "/config/oracle/api/bd", cabeceras=cab)
    assert st == 403 and tipo.startswith("application/json")
    assert json.loads(cuerpo)["ok"] is False
    for accion in ("omitir", "guardar", "probar"):
        st, _, _ = peticion(puerto, "POST", "/config/oracle/api/" + accion,
                            {"bases": [bd()]} if accion == "guardar" else bd(), cabeceras=cab)
        assert st == 403
    assert not os.path.exists(r.omitido) and not os.path.exists(r.dbs)


def test_sin_identidad_o_sesion_invalida(entorno, grafana):
    puerto, _, _ = entorno
    for cab in ({}, {"Cookie": "libra_pulse_session=caducada"}, {"X-WEBAUTH-USER": "desconocido"}):
        resp, _ = peticion(puerto, "GET", "/config/oracle/", cabeceras=cab, respuesta=True)
        assert resp.status == 302 and resp.getheader("Location") == "/login"
        st, _, cuerpo = peticion(puerto, "GET", "/config/oracle/api/bd", cabeceras=cab)
        assert st == 401 and json.loads(cuerpo)["ok"] is False
    # sin ninguna cabecera de identidad no se llega a preguntar a Grafana
    cabeceras = [{k.lower(): v for k, v in p[2].items()} for p in grafana.peticiones]
    # sesión caducada: /api/user y un intento de rotar (x2); X-WEBAUTH-USER
    # desconocido: solo /api/user (x2); sin identidad: ninguna
    assert len(cabeceras) == 6
    assert [p[1] for p in grafana.peticiones].count("/api/user/auth-tokens/rotate") == 2
    assert all("cookie" in c or "x-webauth-user" in c for c in cabeceras)


def test_reenvia_a_grafana_solo_la_identidad(entorno, grafana):
    puerto, _, _ = entorno
    peticion(puerto, "GET", "/config/oracle/api/bd",
             cabeceras={"Cookie": "libra_pulse_session=orgadmin", "Authorization": "Basic eDp5",
                        "X-Otra": "1"})
    metodo, ruta, cab = grafana.peticiones[0]
    cab = {k.lower(): v for k, v in cab.items()}
    assert (metodo, ruta) == ("GET", "/api/user")
    assert cab.get("cookie") == "libra_pulse_session=orgadmin"
    assert "authorization" not in cab and "x-otra" not in cab


def test_grafana_caido_deniega_503(entorno, grafana):
    puerto, r, _ = entorno
    grafana.caida = True
    st, tipo, _ = peticion(puerto, "GET", "/config/oracle/")
    assert st == 503 and tipo.startswith("text/html")
    st, _, _ = peticion(puerto, "POST", "/config/oracle/api/omitir", {})
    assert st == 503 and not os.path.exists(r.omitido)


def test_sesion_por_rotar_se_rota_y_pasa_la_cookie(entorno, grafana):
    puerto, _, _ = entorno
    resp, _ = peticion(puerto, "GET", "/config/oracle/api/bd",
                       cabeceras={"Cookie": "libra_pulse_session=rotar-admin"}, respuesta=True)
    assert resp.status == 200
    assert resp.getheader("Set-Cookie").startswith("libra_pulse_session=orgadmin;")
    # rotada pero sin rol Admin: 403, y aun así el navegador recibe la cookie nueva
    resp, _ = peticion(puerto, "GET", "/config/oracle/",
                       cabeceras={"Cookie": "libra_pulse_session=rotar-viewer"}, respuesta=True)
    assert resp.status == 403
    assert resp.getheader("Set-Cookie").startswith("libra_pulse_session=viewer;")


def test_origin_ajeno_sigue_dando_403_para_admin(entorno):
    puerto, r, _ = entorno
    st, _, _ = peticion(puerto, "POST", "/config/oracle/api/omitir", {}, origin="http://otro:1")
    assert st == 403 and not os.path.exists(r.omitido)


def test_probar_pasa_el_tipo_de_conexion(entorno):
    puerto, _, llamadas = entorno
    peticion(puerto, "POST", "/config/oracle/api/probar", bd(password="x", tipo="cdb"))
    assert llamadas.tipos[-1] == "cdb"
    peticion(puerto, "POST", "/config/oracle/api/probar", bd(password="x"))
    assert llamadas.tipos[-1] in ("", None)


def _escribir_dbs(r, password):
    with open(r.dbs, "w", encoding="utf-8", newline="\n") as f:
        f.write('databases:\n  libra:\n    username: "PULSE_MON"\n'
                f'    password: "{password}"\n    url: "h:1521/S"\n')


def test_probar_con_password_guardada_la_expande_una_sola_vez(entorno, monkeypatch):
    # En el fichero «a$$$$b» es la contraseña a$$b: no debe probarse como a$b
    puerto, r, llamadas = entorno
    _escribir_dbs(r, "a$$$$b")
    peticion(puerto, "POST", "/config/oracle/api/probar", bd(password="", nombre_original="libra"))
    assert llamadas[-1][2] == "a$$b"
    # $VAR sin llaves también es una variable para el exporter
    monkeypatch.setenv("ORACLE_CLAVE_TEST", "expandida")
    _escribir_dbs(r, "$ORACLE_CLAVE_TEST")
    peticion(puerto, "POST", "/config/oracle/api/probar", bd(password="", nombre_original="libra"))
    assert llamadas[-1][2] == "expandida"
    monkeypatch.delenv("ORACLE_CLAVE_TEST")
    n = len(llamadas)
    res = json.loads(peticion(puerto, "POST", "/config/oracle/api/probar",
                              bd(password="", nombre_original="libra"))[2])
    # sin llaves no se nombra: podría ser parte de la contraseña
    assert res["ok"] is False and "$$" in res["error"] and len(llamadas) == n
    assert "ORACLE_CLAVE_TEST" not in res["error"]


def test_guardar_avisa_de_un_escape_que_el_asistente_no_entiende(entorno):
    puerto, r, _ = entorno
    _escribir_dbs(r, "\\u00f1x")
    st, _, cuerpo = guardar(puerto, [bd(password="", nombre_original="libra")])
    res = json.loads(cuerpo)
    assert st == 200 and res["ok"] is True
    assert any("password" in a and "libra" in a for a in res["avisos"])
    with open(r.dbs, encoding="utf-8") as f:
        assert '    password: "\\u00f1x"' in f.read().splitlines()


def test_probar_error_de_variable_no_muestra_trozos_de_la_contrasena(entorno, monkeypatch):
    # «Pa$sw0rd» en el fichero: para el exporter es «Pa» + $sw0rd, pero el
    # error no debe enseñar «sw0rd» (ni «1» de «abc$123»).
    puerto, r, _ = entorno
    monkeypatch.delenv("sw0rd", raising=False)
    for guardada, trozo in (("Pa$sw0rd", "sw0rd"), ("abc$123", "123")):
        _escribir_dbs(r, guardada)
        _, _, cuerpo = peticion(puerto, "POST", "/config/oracle/api/probar",
                                bd("libra", password="", nombre_original="libra"))
        res = json.loads(cuerpo)
        assert res["ok"] is False
        assert "servicio: " not in res["error"] and "$$" in res["error"], res["error"]
        assert trozo not in cuerpo.decode("utf-8")


def test_pregunta_a_grafana_por_la_entrada_interna(entorno, grafana):
    # Grafana solo acepta X-WEBAUTH-USER desde nginx: el wizard pregunta por la
    # entrada interna (127.0.0.1:3001) con el secreto de cada arranque (#68).
    assert servicio_config.URL_GRAFANA == "http://127.0.0.1:3001"
    puerto, _, _ = entorno
    st, _, _ = peticion(puerto, "GET", "/config/oracle/api/bd", cabeceras={"X-WEBAUTH-USER": "admin"})
    assert st == 200
    assert grafana.peticiones
    for _, _, cab in grafana.peticiones:
        cab = {k.lower(): v for k, v in cab.items()}
        assert cab.get("x-pulse-interno") == SECRETO_NGINX


@pytest.mark.parametrize("secreto", [None, "", "otro", SECRETO_NGINX + "x", "ñ"])
@pytest.mark.parametrize("metodo,ruta", [("GET", "/config/oracle/"), ("GET", "/config/oracle/api/bd"),
                                         ("POST", "/config/oracle/api/guardar"),
                                         ("POST", "/config/oracle/api/omitir")])
def test_sin_el_secreto_de_nginx_la_identidad_no_vale(entorno, grafana, secreto, metodo, ruta):
    # Una petición que Grafana hace por su cuenta a 127.0.0.1:9180 (webhook de un
    # Editor, o una redirección) con X-WEBAUTH-USER: admin no lleva el secreto que
    # añade nginx: 403 sin preguntar siquiera a Grafana.
    puerto, rutas, _ = entorno
    st, _, _ = peticion(puerto, metodo, ruta, {"bases": [bd()]} if metodo == "POST" else None,
                        cabeceras={"X-WEBAUTH-USER": "admin"}, secreto=secreto)
    assert st == 403
    assert grafana.peticiones == []
    assert not os.path.exists(rutas.dbs)


def test_sin_secreto_en_el_entorno_no_entra_nadie(entorno, grafana, monkeypatch):
    # Falla cerrado: sin PULSE_SECRETO_INTERNO, ni siquiera una cabecera vacía coincide
    monkeypatch.delenv("PULSE_SECRETO_INTERNO")
    puerto, _, _ = entorno
    for secreto in ("", SECRETO_NGINX):
        st, _, _ = peticion(puerto, "GET", "/config/oracle/api/bd",
                            cabeceras={"X-WEBAUTH-USER": "admin"}, secreto=secreto)
        assert st == 403
    assert grafana.peticiones == []


# --- #67: consulta interna de nginx para llevar al wizard a los Admin de /login ---

def _wizard_admin(puerto, cabeceras):
    resp, _ = peticion(puerto, "GET", "/_wizard_admin", cabeceras=cabeceras, origin=None,
                       respuesta=True)
    return resp.status


@pytest.mark.parametrize("cabeceras", [{"Cookie": "libra_pulse_session=orgadmin"},
                                       {"Cookie": "libra_pulse_session=superadmin"}])
def test_wizard_admin_admin_con_oracle_sin_configurar_403(entorno, cabeceras):
    puerto, _, _ = entorno
    assert _wizard_admin(puerto, cabeceras) == 403


@pytest.mark.parametrize("cabeceras", [{"Cookie": "libra_pulse_session=viewer"},
                                       {"Cookie": "libra_pulse_session=editor"},
                                       {"Cookie": "libra_pulse_session=caducada"}, {}])
def test_wizard_admin_no_admin_o_sin_sesion_204(entorno, cabeceras):
    puerto, _, _ = entorno
    assert _wizard_admin(puerto, cabeceras) == 204


def test_wizard_admin_con_oracle_configurado_u_omitido_204(entorno):
    puerto, r, _ = entorno
    assert peticion(puerto, "POST", "/config/oracle/api/omitir", {})[0] == 200
    assert _wizard_admin(puerto, SESION_ADMIN) == 204


def test_wizard_admin_grafana_caido_204(entorno, grafana):
    puerto, _, _ = entorno
    grafana.caida = True
    assert _wizard_admin(puerto, SESION_ADMIN) == 204


def test_wizard_admin_no_rota_la_sesion(entorno, grafana):
    # la respuesta no llega al navegador: una cookie rotada se perdería
    puerto, _, _ = entorno
    resp, _ = peticion(puerto, "GET", "/_wizard_admin", origin=None, respuesta=True,
                       cabeceras={"Cookie": "libra_pulse_session=rotar-admin"})
    assert resp.status == 204 and resp.getheader("Set-Cookie") is None
    assert "/api/user/auth-tokens/rotate" not in [p[1] for p in grafana.peticiones]


def test_wizard_admin_solo_en_su_ruta(entorno):
    # bajo /config/ (lo que nginx publica) no existe
    puerto, _, _ = entorno
    st, _, _ = peticion(puerto, "GET", "/config/oracle/_wizard_admin")
    assert st == 404


def test_nginx_lleva_al_wizard_a_los_admin_de_login():
    from test_informe_statspack import _bloque_nginx
    with open(os.path.join(RAIZ, "entrypoint.sh"), encoding="utf-8") as f:
        entrypoint = f.read()
    raiz = _bloque_nginx(entrypoint, "location = / {")
    consulta = _bloque_nginx(entrypoint, "location = /_wizard_admin {")
    assert "auth_request /_wizard_admin;" in raiz
    assert "error_page 403 = @wizard_oracle;" in raiz
    # el camino de LIBRA sigue yendo directo, antes de preguntar
    assert raiz.index('if (\\$wizard = "libra1")') < raiz.index("auth_request")
    assert "internal;" in consulta
    # sin bandera o sin camino usuario no se pregunta a nadie
    assert "if (-f /run/pulse-config/wizard-pendiente)" in consulta
    assert 'if (\\$wizard_admin != "usuario1")' in consulta
    assert consulta.index("return 204;") < consulta.index("proxy_pass")
    assert 'proxy_set_header X-WEBAUTH-USER "";' in consulta
    assert "proxy_set_header X-Pulse-Interno \\$pulse_secreto_interno;" in consulta
    assert "proxy_pass http://127.0.0.1:9180;" in consulta
    # si pulse-config falla, se sigue a Grafana
    assert "proxy_intercept_errors on;" in consulta
    assert "502 503 504 = @wizard_admin_sigue;" in consulta
    sigue = _bloque_nginx(entrypoint, "location @wizard_admin_sigue {")
    assert "return 204;" in sigue
    wizard = _bloque_nginx(entrypoint, "location @wizard_oracle {")
    assert "return 302 /config/oracle/;" in wizard


def test_wizard_admin_sin_el_secreto_de_nginx_204_sin_preguntar(entorno, grafana):
    puerto, _, _ = entorno
    for secreto in (None, "otro"):
        resp, _ = peticion(puerto, "GET", "/_wizard_admin", origin=None, respuesta=True,
                           cabeceras={"X-WEBAUTH-USER": "admin"}, secreto=secreto)
        assert resp.status == 204
    assert grafana.peticiones == []


# ── Detrás de un proxy con HTTPS o que cambia el Host ──────────────────────────

def _post_omitir(puerto, cabeceras):
    """POST /api/omitir sin el Origin automático: (status, respuesta JSON)."""
    h = dict(SESION_ADMIN)
    h.update(cabeceras)
    st, _, cuerpo = peticion(puerto, "POST", "/config/oracle/api/omitir", {}, origin=None, cabeceras=h)
    return st, json.loads(cuerpo)


def test_proxy_que_cambia_el_host_con_sec_fetch_site(entorno):
    # El navegador está en https://pulse.example.com; a nginx le llega Host: 10.0.0.5:60080
    puerto, _, _ = entorno
    proxy = {"Host": "10.0.0.5:60080", "Origin": "https://pulse.example.com"}
    assert _post_omitir(puerto, {**proxy, "Sec-Fetch-Site": "same-origin"})[0] == 200
    # Petición de otra web: el navegador manda cross-site (o same-site) y no se puede falsificar
    for sitio in ("cross-site", "same-site", "none"):
        st, res = _post_omitir(puerto, {**proxy, "Sec-Fetch-Site": sitio})
        assert st == 403 and res["errores"] == ["Origen no permitido."], sitio
    # Con Sec-Fetch-Site cross-site no vale ni un Origin que coincide con Host
    st, _ = _post_omitir(puerto, {"Host": "pulse.example.com", "Origin": "https://pulse.example.com",
                                  "Sec-Fetch-Site": "cross-site"})
    assert st == 403


def test_proxy_sin_sec_fetch_site_acepta_la_url_publica(entorno, monkeypatch):
    puerto, _, _ = entorno
    proxy = {"Host": "10.0.0.5:60080", "Origin": "https://pulse.example.com:8443"}
    monkeypatch.delenv("PULSE_URL_PUBLICA", raising=False)
    assert _post_omitir(puerto, proxy)[0] == 403
    monkeypatch.setenv("PULSE_URL_PUBLICA", "https://pulse.example.com:8443")
    assert _post_omitir(puerto, proxy)[0] == 200
    # Por Referer, si falta Origin
    assert _post_omitir(puerto, {"Host": "10.0.0.5:60080",
                                 "Referer": "https://pulse.example.com:8443/config/oracle/"})[0] == 200
    # Otro esquema, otro puerto u otro host: no
    for origen in ("http://pulse.example.com:8443", "https://pulse.example.com",
                   "https://pulse.example.com.atacante.net:8443", "https://atacante.net"):
        assert _post_omitir(puerto, {"Host": "10.0.0.5:60080", "Origin": origen})[0] == 403, origen


def test_nginx_redirecciones_relativas():
    # Con $scheme://$http_host, detrás de un proxy HTTPS (X-Forwarded-Proto: https) o con otro
    # puerto (8443), Location saldría con http:// o el puerto de dentro
    with open(os.path.join(RAIZ, "entrypoint.sh"), encoding="utf-8") as f:
        entrypoint = f.read()
    inicio = entrypoint.index("server {\n    listen 80;")
    servidor = entrypoint[inicio:entrypoint.index("\n}\n", inicio)]
    assert "absolute_redirect off;" in servidor
    destinos = re.findall(r"return 30[12] (\S+);", servidor)
    assert len(destinos) >= 7
    for destino in destinos:
        assert destino.startswith("/"), destino
    assert not re.search(r"return 30[12] \S*scheme", entrypoint)


# --- Permiso del informe Statspack (auth_request de nginx en /statspack/) ---------------


def _statspack_permiso(puerto, cabeceras, secreto=SECRETO_NGINX):
    resp, _ = peticion(puerto, "GET", "/_statspack_permiso", cabeceras=cabeceras, origin=None,
                       respuesta=True, secreto=secreto)
    return resp


@pytest.mark.parametrize("usuario", ["viewer", "editor", "orgadmin"])
def test_statspack_permiso_con_sesion_que_ve_oracle_204(entorno, usuario):
    puerto, _, _ = entorno
    resp = _statspack_permiso(puerto, {"Cookie": f"libra_pulse_session={usuario}"})
    assert resp.status == 204 and resp.getheader("X-Pulse-Set-Cookie-1") is None


def test_statspack_permiso_sin_permiso_403_y_sin_sesion_401(entorno):
    puerto, _, _ = entorno
    assert _statspack_permiso(puerto, {"Cookie": "libra_pulse_session=sinoracle"}).status == 403
    assert _statspack_permiso(puerto, {"Cookie": "libra_pulse_session=caducada"}).status == 401
    assert _statspack_permiso(puerto, {}).status == 401


def test_statspack_permiso_rota_la_sesion_y_devuelve_las_cookies(entorno, grafana):
    # Más de 10 minutos sin llamar a la API: Grafana responde 401 hasta que se rota.
    # Antes nginx mandaba a /login con la sesión aún válida.
    puerto, _, _ = entorno
    resp = _statspack_permiso(puerto, {"Cookie": "libra_pulse_session=rotar-viewer"})
    assert resp.status == 204
    assert resp.getheader("X-Pulse-Set-Cookie-1").startswith("libra_pulse_session=viewer;")
    assert resp.getheader("X-Pulse-Set-Cookie-2").startswith("grafana_session_expiry=")
    rutas = [p[1] for p in grafana.peticiones]
    assert rutas.count("/api/user/auth-tokens/rotate") == 1
    assert rutas[-1] == "/api/dashboards/uid/oracle-resumen"
    assert "libra_pulse_session=viewer" in grafana.peticiones[-1][2].get("Cookie", "")


def test_statspack_permiso_grafana_caido_503(entorno, grafana):
    puerto, _, _ = entorno
    grafana.caida = True
    assert _statspack_permiso(puerto, SESION_ADMIN).status == 503


def test_statspack_permiso_sin_el_secreto_de_nginx_401_sin_preguntar(entorno, grafana):
    puerto, _, _ = entorno
    for secreto in (None, "otro"):
        assert _statspack_permiso(puerto, {"X-WEBAUTH-USER": "admin"}, secreto=secreto).status == 401
    assert grafana.peticiones == []


def test_nginx_pasa_las_cookies_rotadas_del_permiso_statspack():
    from test_informe_statspack import _bloque_nginx
    with open(os.path.join(RAIZ, "entrypoint.sh"), encoding="utf-8") as f:
        entrypoint = f.read()
    statspack = _bloque_nginx(entrypoint, "location /statspack/ {")
    for n in (1, 2):
        assert (f"auth_request_set \\$statspack_cookie_{n} \\$upstream_http_x_pulse_set_cookie_{n};"
                in statspack)
        assert f"add_header Set-Cookie \\$statspack_cookie_{n} always;" in statspack
