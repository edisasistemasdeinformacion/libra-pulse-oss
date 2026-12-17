# Credenciales tapadas en el texto completo de las SQL que va a Loki.
# Ejecutar desde la raíz del repo:  python -m pytest tests/oracle -q
import os
import re
import sys

import pytest

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(RAIZ, "configs", "oracle"))

from credenciales_sql import OMITIDA, PATRONES_ALLOY, tapar  # noqa: E402


@pytest.mark.parametrize("sql,esperado", [
    ("SET ROLE r IDENTIFIED BY clave", "SET ROLE r IDENTIFIED BY ?"),
    ("x := 'Authorization: Bearer eyJhbGciOi.abc';", "x := '?';"),  # «authorization» es disparador
    ("x := 'Bearer eyJhbGciOi.abc';", "x := 'Bearer ***';"),
    ("x := 'Basic dXN1YXJpbzpjbGF2ZQ==';", "x := 'Basic ***';"),
    ("f(password => 'x1', pwd='y2', api_key: z3)", "f(password => ***, pwd=***, api_key: ***)"),
    ("x := 'glsa_AbC123_dEf';", "x := 'glsa_***';"),
    ("v := 'client_secret=abc&secret: \"d e\"'", "v := '?'"),
])
def test_tapa_credenciales(sql, esperado):
    assert tapar(sql) == (esperado, True)


def test_no_toca_literales_normales():
    for sql in ("SELECT c.nombre FROM clientes c WHERE c.nif = 'B12345678' AND c.importe > 100.50",
                "SELECT u.password_cambiada FROM usuarios u",
                "SELECT c.nombre FROM clientes c WHERE c.nombre = 'Basic'"):
        assert tapar(sql) == (sql, False), sql


def test_sql_de_varias_lineas():
    sql = "BEGIN\n  pk.login(\n    p_password => 'Secreto99');\n  NULL;\nEND;"
    texto, tapado = tapar(sql)
    assert tapado and "Secreto99" not in texto
    assert texto.count("\n") == 4


def test_mismos_patrones_que_alloy():
    with open(os.path.join(RAIZ, "configs", "alloy", "config.alloy"), encoding="utf-8") as f:
        alloy = f.read()
    en_alloy = {p.replace("\\\\", "\\")
                for p in re.findall(r'replace_pattern\(body, "([^"]+)"', alloy)}
    assert en_alloy == set(PATRONES_ALLOY)


@pytest.mark.parametrize("sql,esperado", [
    # Revisión final: parámetros nominales de EDISA (p_password => ...)
    ("pk.login(p_usuario => 'U', p_password => 'Secreto1')",
     "pk.login(p_usuario => '?', p_password => ***)"),
    # Asignación PL/SQL: se tapa el valor, no el '='
    ("password := 'Secreto1';", "password := ***;"),
    ("v_password := 'Secreto1';", "v_password := ***;"),
    # Cuerpos JSON de integraciones (OAuth client_credentials)
    ('{"password":"Secreto1","client_secret":"abc"}', '{"password":***,"client_secret":***}'),
])
def test_tapa_credenciales_de_la_revision(sql, esperado):
    assert tapar(sql) == (esperado, True)


# Review de la PR #53 (Operations Center, 16-12-2026): con un disparador en el
# texto se cambian TODOS los literales por '?', y las sentencias de seguridad
# no se envían.
FUGAS = [
    "BEGIN pk.cambiar(p_password_nueva => 'x9Secreto'); END;",
    "UPDATE usuarios u SET u.pwd_hash='x9Secreto' WHERE u.id = 1",
    "UPDATE usuarios u SET u.clave = 'x9Secreto' WHERE u.id = 1",
    "UPDATE usuarios u SET u.contrasena = 'x9Secreto' WHERE u.id = 1",
    "BEGIN pk.f(p_clave => 'x9Secreto'); END;",
    "BEGIN utl_http.set_authentication(r, 'u', 'x9Secreto'); END;",
    "BEGIN dbms_cloud.create_credential('C', 'u', 'x9Secreto'); END;",
    "INSERT INTO usuarios (usuario, password) VALUES ('u', 'x9Secreto')",
    "SELECT dbms_crypto.encrypt(src => v_src, typ => 4353, key => utl_raw.cast_to_raw('x9Secreto')) FROM dual",
    "BEGIN v_pwd := 'it''s x9Secreto'; END;",
    "BEGIN v_pwd := q'[x9Secreto]'; END;",
    "BEGIN v_pwd := Q'{x9 Secreto}'; END;",
    "BEGIN v_pwd := q'!it's x9Secreto!'; END;",
    "BEGIN v_token := 'x9Secreto",  # texto cortado sin cerrar la comilla
    'SET ROLE r IDENTIFIED BY "x9 Secreto"',
    "SET ROLE r IDENTIFIED BY nueva REPLACE \"x9Secreto\"",
    "SET ROLE r IDENTIFIED BY x9Secreto REPLACE vieja",
]


@pytest.mark.parametrize("sql", FUGAS)
def test_con_disparador_tapa_todos_los_literales(sql):
    texto, tapado = tapar(sql)
    assert tapado, sql
    assert "x9" not in texto and "Secreto" not in texto and "vieja" not in texto, texto


def test_literal_con_comillas_dobladas_se_tapa_entero():
    assert tapar("v_pwd := 'it''s secret';") == ("v_pwd := ***;", True)
    assert tapar("x := q'[a 'b' c]' || 'token'") == ("x := '?' || '?'", True)


@pytest.mark.parametrize("sql", [
    'CREATE USER x IDENTIFIED BY "Mi Clave 1"',
    "alter user x identified by secreto",
    'ALTER USER x IDENTIFIED BY nueva REPLACE "vieja"',
    "ALTER USER app IDENTIFIED BY VALUES 'S:8F2D0A;T:AB12'",
    "CREATE DATABASE LINK l CONNECT TO u IDENTIFIED BY p USING 'tns'",
    "create shared public database link l connect to u identified by p",
    "ADMINISTER KEY MANAGEMENT SET KEYSTORE OPEN IDENTIFIED BY w",
    "BEGIN\n  EXECUTE IMMEDIATE\n    'ALTER  USER app IDENTIFIED BY Secreto99';\nEND;",
])
def test_sentencias_de_seguridad_no_se_envian(sql):
    assert tapar(sql) == (OMITIDA, True)


def test_literal_sin_disparador_se_queda():
    sql = "SELECT c.nombre FROM clientes c WHERE c.ciudad = 'Vigo'"
    assert tapar(sql) == (sql, False)


# Review adversarial de la PR #53 (16-12-2026): léxico de una pasada.
@pytest.mark.parametrize("sql", [
    # 1. Apóstrofo impar en un comentario (regresión)
    "-- it's\nBEGIN v_pwd := 'Abc123'; END;",
    "/* O'Donnell */ BEGIN pk.login(p_usuario => 'u', p_password => 'Abc123'); END;",
    # Apóstrofo impar en un identificador entre comillas dobles
    "BEGIN \"it's\".v_pwd := 'Abc123'; END;",
    # 2. Comentario entre IDENTIFIED BY y el valor, fuera de GRANT
    "SET ROLE r IDENTIFIED BY /* nueva */ Abc123",
    "SET ROLE r IDENTIFIED BY -- nueva\nAbc123",
    # 3. Comilla simple dentro del valor entre comillas dobles
    "SET ROLE r IDENTIFIED BY \"Ab1'x\"",
    # 5. utl_smtp.auth y dbms_ldap.simple_bind_s
    "BEGIN utl_smtp.auth(c, 'u', 'Abc123', utl_smtp.all_schemes); END;",
    "BEGIN dbms_ldap.simple_bind_s(s, 'cn=u', 'Abc123'); END;",
])
def test_lexico_no_deja_pasar_la_clave(sql):
    texto, tapado = tapar(sql)
    assert tapado, sql
    assert "Abc123" not in texto and "Ab1" not in texto, texto


@pytest.mark.parametrize("sql", [
    # 2. Comentarios entre palabras clave
    "ALTER/**/USER x IDENTIFIED/* */BY Abc123",
    "GRANT CONNECT TO u IDENTIFIED BY /* nueva */ Abc123",
    "GRANT CONNECT TO u IDENTIFIED BY -- nueva\nAbc123",
    # 3. GRANT ... IDENTIFIED BY con listas y comillas
    "GRANT CONNECT, RESOURCE TO x, y IDENTIFIED BY Abc123, Def456",
    "GRANT CONNECT TO u IDENTIFIED BY \"Ab1'x\"",
    "create /* x */ database -- y\n link l connect to u identified by p",
])
def test_lexico_omite_sentencias_de_seguridad_con_comentarios(sql):
    assert tapar(sql) == (OMITIDA, True)


def test_lista_detras_de_identified_by():
    texto, _ = tapar("SET ROLE r IDENTIFIED BY Abc123, s IDENTIFIED BY Def456")
    assert "Abc123" not in texto and "Def456" not in texto


def test_create_or_replace_no_se_toca():
    texto, _ = tapar("CREATE OR REPLACE PACKAGE pk_clave AS c_x CONSTANT VARCHAR2(9) := 'Abc123'; END;")
    assert "CREATE OR REPLACE PACKAGE pk_clave" in texto and "Abc123" not in texto


# Entradas adversarias de unos n bytes. La 4 del review: "password " + "q'[" * 33336 (100 KB).
ADVERSARIOS = {
    "q": lambda n: "password " + "q'[" * (n // 3),
    "comillas": lambda n: "password " + "'" * n,
    "comentarios": lambda n: "password " + "/*" * (n // 2),
    "guiones": lambda n: "password " + "-- '\n" * (n // 5),
    "dobles": lambda n: "password " + "\"" * n,
    "nq": lambda n: "password " + "nq'" * (n // 3),
    "lista": lambda n: "IDENTIFIED BY " + "a," * (n // 2),
    "palabra": lambda n: "x" * n + " password := 'a'",
}


def _tiempo(texto, veces=3):
    """Mejor de varias ejecuciones: lo que sobra es ruido de la máquina."""
    import time
    mejor = float("inf")
    for _ in range(veces):
        inicio = time.perf_counter()
        tapar(texto)
        mejor = min(mejor, time.perf_counter() - inicio)
    return mejor


@pytest.mark.parametrize("nombre", sorted(ADVERSARIOS))
def test_lexico_lineal_con_entradas_adversarias(nombre):
    # Lineal: con 10 veces más texto, menos de 20 veces más tiempo (si fuera
    # cuadrático, unas 100). El límite absoluto es holgado para no dar falsos
    # rojos con la máquina cargada; el umbral fino lo da la proporción.
    generar = ADVERSARIOS[nombre]
    t_20k = _tiempo(generar(20000))
    t_200k = _tiempo(generar(200000))
    assert t_200k < 3.0
    assert t_200k < 20 * max(t_20k, 0.001), (t_20k, t_200k)


def test_cabecera_authorization_construida_con_base64():
    # Operations Center, 16-12-2026: disparadores «authorization» y «base64»
    sql = ("BEGIN utl_http.set_header(r, 'Authorization', 'Basic ' || utl_raw.cast_to_varchar2("
           "utl_encode.base64_encode(utl_raw.cast_to_raw('usr:Abc123')))); END;")
    texto, tapado = tapar(sql)
    assert tapado and "Abc123" not in texto and "usr" not in texto
    texto, tapado = tapar("SELECT utl_encode.base64_decode(utl_raw.cast_to_raw('QWJjMTIz')) FROM dual")
    assert tapado and "QWJjMTIz" not in texto


# Issue #55 (a): IDENTIFIED/**/BY dentro de un literal, cuando la sentencia no
# se omite entera. El disparador se busca en los tokens de cada nivel.
@pytest.mark.parametrize("sql", [
    "BEGIN EXECUTE IMMEDIATE 'CREATE ROLE r IDENTIFIED/**/BY Abc123'; END;",
    "BEGIN EXECUTE IMMEDIATE 'SET ROLE r IDENTIFIED/* x */BY Abc123'; END;",
    "BEGIN EXECUTE IMMEDIATE 'SET ROLE r IDENTIFIED -- x\nBY Abc123'; END;",
    # Dos niveles: el literal de dentro va con las comillas dobladas
    "BEGIN dbms_job.submit(j, 'BEGIN EXECUTE IMMEDIATE ''SET ROLE r IDENTIFIED/**/BY Abc123''; END;'); END;",
    # q'[...]' dentro de un literal
    "BEGIN EXECUTE IMMEDIATE 'BEGIN EXECUTE IMMEDIATE q''[SET ROLE r IDENTIFIED/**/BY Abc123]''; END;'; END;",
])
def test_identified_by_con_comentario_dentro_de_un_literal(sql):
    texto, tapado = tapar(sql)
    assert tapado, sql
    assert "Abc123" not in texto, texto


def test_create_pluggable_database_se_omite():
    for sql in ("CREATE PLUGGABLE DATABASE p ADMIN USER a IDENTIFIED BY Abc123",
                "BEGIN EXECUTE IMMEDIATE 'CREATE PLUGGABLE DATABASE p ADMIN USER a IDENTIFIED/**/BY Abc123'; END;"):
        assert tapar(sql) == (OMITIDA, True), sql


def _anidar(sql, niveles):
    """sql dentro de 'niveles' EXECUTE IMMEDIATE, con las comillas dobladas en cada uno."""
    for _ in range(niveles):
        sql = "BEGIN EXECUTE IMMEDIATE '" + sql.replace("'", "''") + "'; END;"
    return sql


@pytest.mark.parametrize("niveles", [1, 3, 4, 6, 7, 9])
def test_literales_anidados_a_cualquier_profundidad(niveles):
    # Antes, a partir del cuarto nivel no se miraba dentro (nivel < 3)
    texto, tapado = tapar(_anidar("SET ROLE r IDENTIFIED/**/BY Abc123", niveles))
    assert tapado and "Abc123" not in texto, texto
    # Sin disparador a la vista, pasado _NIVELES se tapan todos los literales
    texto, _ = tapar(_anidar("SELECT 'Abc123' FROM dual", niveles))
    assert ("Abc123" in texto) == (niveles < 6), texto


# Issue #55 (b): un literal de texto normal que nombra una sentencia de
# seguridad no hace omitir la SQL entera.
@pytest.mark.parametrize("sql", [
    "BEGIN pk_aviso.mostrar('Revise el DATABASE LINK de la empresa'); END;",
    "SELECT d.nombre FROM avisos d WHERE d.texto = 'Aviso: ALTER USER pendiente'",
    "BEGIN raise_application_error(-20001, 'Falta CREATE USER en el script'); END;",
])
def test_literal_que_nombra_una_sentencia_no_la_omite(sql):
    assert tapar(sql) == (sql, False)


def test_literal_con_disparador_que_nombra_una_sentencia_se_tapa_sin_omitir():
    # «key» es disparador: el literal pasa a '?', pero la SQL se envía
    sql = "BEGIN pk_aviso.mostrar('Error en ADMINISTER KEY MANAGEMENT'); END;"
    assert tapar(sql) == ("BEGIN pk_aviso.mostrar('?'); END;", True)


@pytest.mark.parametrize("sql", [
    # La sentencia empieza el literal, con espacios o comentarios delante
    "BEGIN EXECUTE IMMEDIATE '  /* x */ CREATE DATABASE LINK l CONNECT TO u IDENTIFIED BY p USING ''t'''; END;",
    "BEGIN dbms_sql.parse(c, 'drop public database link l', dbms_sql.native); END;",
    "BEGIN EXECUTE IMMEDIATE 'GRANT CONNECT TO u IDENTIFIED BY Abc123'; END;",
    "BEGIN EXECUTE IMMEDIATE 'ALTER USER u IDENTIFIED BY Abc123'; END;",
])
def test_sentencia_que_empieza_el_literal_se_omite(sql):
    assert tapar(sql) == (OMITIDA, True)


@pytest.mark.parametrize("sql,esperado", [
    # Review de la parte Oracle: «pass» no era disparador y el valor salía tal cual
    ("BEGIN pk.login(p_usuario => 'ana', p_pass => 'S3cr3to!'); END;",
     "BEGIN pk.login(p_usuario => '?', p_pass => ***); END;"),
    ("v_pass := 'S3cr3to!';", "v_pass := ***;"),
    ("x := 'user=ana&pass=S3cr3to!';", "x := '?';"),
    ("f(pass_word => 'a1', passphrase: 'b2', PASS = 'c3')",
     "f(pass_word => ***, passphrase: ***, PASS = ***)"),
])
def test_tapa_pass_y_sus_variantes(sql, esperado):
    assert tapar(sql) == (esperado, True)


def test_pass_sin_valor_suelto_tapa_el_valor():
    # Sin literales, solo el patrón clave=valor: «pass» también es una clave
    texto, tapado = tapar("SELECT 1 FROM t WHERE x = 'url?pass=abc'")
    assert tapado and "abc" not in texto


def test_pass_al_final_de_otra_palabra_no_es_clave():
    for sql in ("SELECT c.bypass, c.compass FROM t c WHERE c.bypass = 'S'",
                "UPDATE t SET bypass = 1 WHERE id = 'A'"):
        assert tapar(sql) == (sql, False), sql
