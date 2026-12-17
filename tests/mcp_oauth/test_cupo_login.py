# Límites del login OAuth (hallazgo 5 de la revisión de seguridad del contenedor):
# cupos globales de fallos por minuto (usuarios que existen, que no existen y admin),
# bloqueo por usuario temporal y admin que no se puede dejar bloqueado desde fuera.
# Ejecutar desde la raíz del repo:  python -m pytest tests/mcp_oauth -q
import html
import os
import sys

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(RAIZ, "configs", "mcp-oauth"))
sys.path.insert(0, os.path.dirname(__file__))

from pulse_oauth import __main__ as principal  # noqa: E402
from pulse_oauth import servidor as srv  # noqa: E402
from pulse_oauth.bloqueos import Bloqueos  # noqa: E402
from pulse_oauth.grafana import UsuarioGrafana  # noqa: E402
from test_servidor import (MENSAJE_GENERICO, Banco, GrafanaFalso, config,  # noqa: E402
                           formulario, login, pkce, registrar)


class GrafanaConAdmin(GrafanaFalso):
    def validar_password(self, usuario, password):
        if usuario.lower() in ("admin", "admin@empresa.com"):
            self.validaciones.append(usuario)
            return UsuarioGrafana("admin", 1) if password == "Admin-Buena-1" else None
        return super().validar_password(usuario, password)

    def cuenta(self, login_o_email):
        if login_o_email.lower() in ("admin", "admin@empresa.com"):
            return UsuarioGrafana("admin", 1)
        if login_o_email.lower().startswith("usuario") and login_o_email[7:].isdigit():
            return UsuarioGrafana(login_o_email.lower(), 100 + int(login_o_email[7:]))  # existen, sin clave buena
        return super().cuenta(login_o_email)


def _banco(**cambios):
    b = Banco(config(**cambios), GrafanaConAdmin())
    cliente = registrar(b)
    return b, formulario(b, cliente["client_id"], pkce()[1])


def _llenar(b, peticion, n, prefijo):
    for i in range(n):
        assert login(b, peticion, usuario=f"{prefijo}{i % 10}", password="mala")[0] == 200


def test_cupo_global_sin_proxy_confiable():
    # Sin PULSE_PROXY_CONFIABLE no hay bloqueo por IP: fallos repartidos entre muchos
    # usuarios que existen (ninguno llega a su bloqueo) llenan el cupo global y nadie más entra
    b, peticion = _banco(admin="admin")
    try:
        _llenar(b, peticion, srv.MAX_FALLOS_GLOBAL, "usuario")
        llamadas = len(b.grafana.validaciones)
        for usuario in ("uxiop", "no-existe"):  # incluso con la contraseña buena; y sin decir quién existe
            status, cab, cuerpo = login(b, peticion, usuario=usuario)
            assert status == 429 and cab["Retry-After"] == str(srv.SEGUNDOS_CUPO_GLOBAL)
            assert html.escape(srv.MENSAJE_CUPO_GLOBAL) in cuerpo.decode("utf-8")
        assert len(b.grafana.validaciones) == llamadas  # ni se pregunta a Grafana
        # El admin tiene su propio cupo: los fallos de otros usuarios no le dejan sin entrar
        assert login(b, peticion, usuario="admin", password="Admin-Buena-1")[0] == 302
    finally:
        b.parar()


def test_usuarios_inexistentes_no_bloquean_a_los_que_existen():
    # Sin conocer ningún login, cualquiera podía llenar el cupo global y dejar a todos sin entrar
    b, peticion = _banco(admin="admin")
    try:
        _llenar(b, peticion, srv.MAX_FALLOS_INEXISTENTES * 3, "nadie")
        assert login(b, peticion)[0] == 302
        assert login(b, peticion, usuario="admin", password="Admin-Buena-1")[0] == 302
        # Los inexistentes, con su cupo lleno, reciben lo mismo que con una contraseña mala (sin 429
        # que diga que no existen) y ya no se pregunta a Grafana
        llamadas = len(b.grafana.validaciones)
        status, cab, cuerpo = login(b, peticion, usuario="nadie-mas", password="mala")
        assert status == 200 and "Retry-After" not in cab
        assert html.escape(MENSAJE_GENERICO) in cuerpo.decode("utf-8")
        assert len(b.grafana.validaciones) == llamadas
        assert b._servidor.cupo_global.intentar(srv.CLAVE_GLOBAL)  # el de los que existen, intacto
    finally:
        b.parar()


def test_cupo_propio_del_admin():
    # Quien pruebe contra el admin solo llena el cupo del admin, durante un minuto
    b, peticion = _banco(admin="admin")
    try:
        for i in range(srv.MAX_FALLOS_ADMIN):
            usuario = "admin" if i % 2 else "admin@empresa.com"
            assert login(b, peticion, usuario=usuario, password="mala")[0] == 200
        status, cab, cuerpo = login(b, peticion, usuario="admin", password="Admin-Buena-1")
        assert status == 429 and cab["Retry-After"] == str(srv.SEGUNDOS_CUPO_GLOBAL)
        assert html.escape(srv.MENSAJE_CUPO_GLOBAL) in cuerpo.decode("utf-8")
        assert login(b, peticion)[0] == 302  # los demás usuarios siguen entrando
    finally:
        b.parar()


def test_cupo_lleno_de_intentos_en_curso_responde_503():
    # Intentos esperando a Grafana (hasta 5 s cada uno) llenan el cupo sin que haya fallos:
    # no se dice «demasiados intentos fallidos» sino que hay intentos en curso
    b, peticion = _banco()
    try:
        cupo = b._servidor.cupo_global
        for _ in range(srv.MAX_FALLOS_GLOBAL):
            assert cupo.intentar(srv.CLAVE_GLOBAL)
        status, cab, cuerpo = login(b, peticion)
        pagina = cuerpo.decode("utf-8")
        assert status == 503 and cab["Retry-After"] == srv.REINTENTAR_EN_CURSO["Retry-After"]
        assert html.escape(srv.MENSAJE_INTENTOS_EN_CURSO) in pagina
        assert html.escape(srv.MENSAJE_CUPO_GLOBAL) not in pagina
        assert b.grafana.validaciones == []
        for _ in range(srv.MAX_FALLOS_GLOBAL):
            cupo.liberar(srv.CLAVE_GLOBAL)
        assert login(b, peticion)[0] == 302
    finally:
        b.parar()


def test_aciertos_no_gastan_el_cupo_global():
    b, peticion = _banco()
    try:
        for _ in range(srv.MAX_FALLOS_GLOBAL + 5):
            assert login(b, peticion)[0] == 302
    finally:
        b.parar()


def test_el_cupo_global_dura_un_minuto():
    cupo = Bloqueos(max_fallos=srv.MAX_FALLOS_GLOBAL, ventana=srv.SEGUNDOS_CUPO_GLOBAL,
                    espera=srv.SEGUNDOS_CUPO_GLOBAL)
    for i in range(srv.MAX_FALLOS_GLOBAL):
        assert cupo.intentar(srv.CLAVE_GLOBAL, ahora=1000 + i)
        cupo.fallo(srv.CLAVE_GLOBAL, ahora=1000 + i)
    assert not cupo.intentar(srv.CLAVE_GLOBAL, ahora=1030)
    assert cupo.intentar(srv.CLAVE_GLOBAL, ahora=1019 + srv.SEGUNDOS_CUPO_GLOBAL + 1)


def test_bloqueo_por_usuario_temporal_y_sin_alargarse():
    # 5 fallos: 15 minutos bloqueado. Los intentos durante el bloqueo no lo alargan
    # y al acabar el usuario vuelve a entrar.
    b = Bloqueos()
    for i in range(5):
        assert b.intentar("login:uxiop", ahora=1000 + i)
        b.fallo("login:uxiop", ahora=1000 + i)
    for t in range(1010, 1000 + 4 + b.espera, 60):
        assert not b.intentar("login:uxiop", ahora=t)
        b.fallo("login:uxiop", ahora=t)
    assert b.intentar("login:uxiop", ahora=1004 + b.espera)


def test_admin_no_se_bloquea_por_usuario():
    # Cualquiera podía dejar al admin bloqueado para siempre: 5 contraseñas malas cada
    # 15 minutos. Ahora solo le frenan su cupo global propio y, con proxy, el de su IP.
    b, peticion = _banco(admin="admin")
    try:
        for _ in range(8):
            assert login(b, peticion, usuario="admin", password="mala")[0] == 200
        status, _, _ = login(b, peticion, usuario="ADMIN ", password="Admin-Buena-1")
        assert status == 302
        # Un usuario normal sí se bloquea
        for _ in range(5):
            login(b, peticion, password="mala")
        status, cab, cuerpo = login(b, peticion)
        assert status == 200 and "Location" not in cab
        assert html.escape(MENSAJE_GENERICO) in cuerpo.decode("utf-8")
    finally:
        b.parar()


def test_admin_con_proxy_confiable_sigue_limitado_por_ip():
    b, peticion = _banco(admin="admin", ip_confiable=True)
    try:
        ip = {"X-Real-IP": "203.0.113.7"}
        for _ in range(5):
            login(b, peticion, usuario="admin", password="mala", cabeceras=ip)
        llamadas = len(b.grafana.validaciones)
        assert login(b, peticion, usuario="admin", password="Admin-Buena-1", cabeceras=ip)[0] == 200
        assert len(b.grafana.validaciones) == llamadas
        # Desde otra IP el admin entra: el bloqueo es de la IP, no de la cuenta
        otra = {"X-Real-IP": "198.51.100.9"}
        assert login(b, peticion, usuario="admin", password="Admin-Buena-1", cabeceras=otra)[0] == 302
    finally:
        b.parar()


def test_leer_config_toma_el_admin(tmp_path):
    secreto = tmp_path / "secreto"
    secreto.write_text("x" * 32, encoding="utf-8")
    cfg = principal.leer_config({"PULSE_URL_PUBLICA": "https://pulse.example.com",
                                 "GRAFANA_ADMIN_USER": " admin "}, fichero_secreto=str(secreto))
    assert cfg.admin == "admin"


def test_login_y_email_comparten_contador():
    # Grafana acepta el login y el email: con contadores aparte, 5 + 5 intentos por cuenta
    b, peticion = _banco()
    try:
        for i in range(5):
            usuario = "uxiop" if i % 2 else "UXIO@edisa.com"
            assert login(b, peticion, usuario=usuario, password="mala")[0] == 200
        llamadas = len(b.grafana.validaciones)
        for usuario in ("uxiop", "uxio@edisa.com"):
            status, cab, _ = login(b, peticion, usuario=usuario)
            assert status == 200 and "Location" not in cab
        assert len(b.grafana.validaciones) == llamadas  # ni se pregunta a Grafana
    finally:
        b.parar()


def test_admin_por_email_tampoco_se_bloquea():
    b, peticion = _banco(admin="admin")
    try:
        for i in range(8):
            usuario = "admin" if i % 2 else "admin@empresa.com"
            assert login(b, peticion, usuario=usuario, password="mala")[0] == 200
        assert login(b, peticion, usuario="admin@empresa.com", password="Admin-Buena-1")[0] == 302
    finally:
        b.parar()


def test_grafana_caido_al_resolver_la_cuenta_no_gasta_cupo():
    b, peticion = _banco()
    try:
        b.grafana.caido_cuenta = True
        for _ in range(srv.MAX_FALLOS_GLOBAL + 2):
            assert login(b, peticion, password="mala")[0] == 503
        b.grafana.caido_cuenta = False
        assert login(b, peticion)[0] == 302
    finally:
        b.parar()
