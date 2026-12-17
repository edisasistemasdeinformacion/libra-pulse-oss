# Comportamiento de la página del wizard de Oracle (wizard-oracle.html) cuando
# falla la carga de api/bd: se ejecuta su script en Node con un DOM mínimo y
# un fetch falso. Sin Node, se salta.
# Ejecutar desde la raíz del repo:  python -m pytest tests/oracle -q
import json
import os
import re
import shutil
import subprocess

import pytest

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
PAGINA = os.path.join(RAIZ, "configs", "oracle", "wizard-oracle.html")
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="hace falta Node para ejecutar la página")

# DOM mínimo: lo que usa el script de la página y nada más. Con node -e, los
# argumentos empiezan en process.argv[1].
ARNES = r"""
const respuestas = JSON.parse(process.argv[1]);
const peticiones = [];
function elemento(id) {
  return { id, textContent: "", className: "", disabled: false, hidden: false, value: "",
           children: [], colSpan: 0, href: "", type: "",
           appendChild(h) { this.children.push(h); return h; },
           addEventListener() {}, focus() {} };
}
const elementos = {};
global.document = {
  getElementById(id) { return elementos[id] || (elementos[id] = elemento(id)); },
  createElement(t) { return elemento(t); },
  createTextNode(t) { return { textContent: t }; },
  getElementsByName() { return []; },
};
global.window = { confirm() { return true; }, location: {} };
global.fetch = function (ruta, opciones) {
  peticiones.push(ruta);
  const r = respuestas.shift() || { status: 500, body: "" };
  return Promise.resolve({
    status: r.status, ok: r.status >= 200 && r.status < 300,
    redirected: !!r.url, url: "http://pulse.example" + (r.url || "/config/oracle/" + ruta),
    json() { return new Promise((ok, ko) => { try { ok(JSON.parse(r.body)); } catch (e) { ko(e); } }); },
  });
};
function texto(e) {
  return (e.textContent || "") + (e.children || []).map(texto).join("");
}
function enlaces(e) {
  return (e.href ? [e.href] : []).concat(...(e.children || []).map(enlaces));
}
const SCRIPT = process.argv[2];
eval(SCRIPT);
setTimeout(function () {
  const m = document.getElementById("mensaje");
  const accion = process.argv[3];
  const fin = function () {
    console.log(JSON.stringify({
      mensaje: texto(m), clase: m.className, enlaces: enlaces(m),
      guardar: document.getElementById("guardar").disabled,
      lista: texto(document.getElementById("lista")), peticiones,
    }));
  };
  if (accion === "guardar") {
    guardar();
    setTimeout(fin, 50);
  } else if (accion.startsWith("editar:")) {
    // abre la primera BD, cambia los campos indicados y pulsa Guardar
    abrirEditor(0);
    const cambios = JSON.parse(accion.slice(7));
    for (const id in cambios) { document.getElementById(id).value = cambios[id]; }
    guardar();
    setTimeout(fin, 50);
  } else {
    fin();
  }
}, 50);
"""


def _script():
    with open(PAGINA, encoding="utf-8") as f:
        html = f.read()
    script = re.search(r"<script>(.*?)</script>", html, re.S).group(1)
    # se expone guardar() para pulsar el botón desde el arnés
    expuestas = "global.guardar = guardar; global.abrirEditor = abrirEditor;"
    return script.replace("cargar(true);\r\n})();", "cargar(true);\r\n  " + expuestas + "\r\n})();") \
                 .replace("cargar(true);\n})();", "cargar(true);\n  " + expuestas + "\n})();")


def ejecutar(respuestas, accion=""):
    r = subprocess.run([NODE, "-e", ARNES, json.dumps(respuestas), _script(), accion],
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout.strip().splitlines()[-1])


BD = {"bases": [{"nombre": "libra", "url": "h:1/S", "username": "U", "tiene_password": True}],
      "version": "v1", "codigo_sugerido": ""}


def test_carga_correcta_deja_guardar():
    res = ejecutar([{"status": 200, "body": json.dumps(BD)}, {"status": 200, "body": "{}"}])
    assert res["guardar"] is False and "libra" in res["lista"]
    assert res["clase"] != "ko"


@pytest.mark.parametrize("respuesta", [
    {"status": 401, "body": ""},
    {"status": 200, "body": "<html>login</html>", "url": "/login"},  # nginx redirige a /login
])
def test_sesion_caducada_pide_volver_a_entrar(respuesta):
    res = ejecutar([respuesta])
    assert res["mensaje"].startswith("Tu sesión ha caducado: vuelve a entrar")
    assert res["enlaces"] == ["/login"] and res["clase"] == "ko"
    assert res["guardar"] is True
    # no parece que se haya perdido la configuración
    assert "No hay bases de datos configuradas" not in res["lista"]


@pytest.mark.parametrize("respuesta,detalle", [
    ({"status": 503, "body": ""}, "503"),
    ({"status": 500, "body": "{}"}, "500"),
    ({"status": 200, "body": "no es json"}, "respuesta no válida"),
    ({"status": 200, "body": json.dumps({"bases": []})}, "respuesta no válida"),
])
def test_otro_error_mensaje_claro_y_sin_guardar(respuesta, detalle):
    res = ejecutar([respuesta])
    assert "No se ha podido cargar la configuración" in res["mensaje"] and detalle in res["mensaje"]
    assert "no se ha perdido" in res["mensaje"] and res["clase"] == "ko"
    assert res["guardar"] is True
    assert "No hay bases de datos configuradas" not in res["lista"]


@pytest.mark.parametrize("cambio", [{"f-url": "otra:1/S"}, {"f-username": "OTRO"}])
def test_otra_url_u_otro_usuario_sin_contrasena_no_se_guarda(cambio):
    res = ejecutar([{"status": 200, "body": json.dumps(BD)}, {"status": 200, "body": "{}"}],
                   accion="editar:" + json.dumps(cambio))
    assert res["mensaje"] == "Escribe la contraseña: has cambiado la URL o el usuario."
    assert res["clase"] == "ko"
    assert "api/guardar" not in res["peticiones"]


def test_otra_url_con_contrasena_o_sin_cambios_si_se_guarda():
    ok = {"status": 200, "body": json.dumps({"ok": True, "errores": [], "avisos": []})}
    for cambio in ({"f-url": "otra:1/S", "f-password": "nueva"}, {"f-cdb": "CDB1"}):
        res = ejecutar([{"status": 200, "body": json.dumps(BD)}, {"status": 200, "body": "{}"},
                        ok, {"status": 200, "body": json.dumps(BD)}],
                       accion="editar:" + json.dumps(cambio))
        assert "api/guardar" in res["peticiones"], cambio


def test_sin_carga_guardar_no_manda_nada():
    res = ejecutar([{"status": 503, "body": ""}], accion="guardar")
    assert res["peticiones"] == ["api/bd"]


def test_sesion_caducada_al_guardar_no_vacia_la_lista():
    res = ejecutar([{"status": 200, "body": json.dumps(BD)}, {"status": 200, "body": "{}"},
                    {"status": 401, "body": ""}], accion="guardar")
    assert res["mensaje"].startswith("Tu sesión ha caducado")
    assert "libra" in res["lista"] and res["guardar"] is True
