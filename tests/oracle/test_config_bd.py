# Tests del modelo de configuración de BD del wizard de Oracle de Pulse.
# Ejecutar desde la raíz del repo:  python -m pytest tests/oracle -q
import os
import sys

import pytest

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(RAIZ, "configs", "oracle"))

from config_bd import (  # noqa: E402
    CLAVES_FORMULARIO, POR_DEFECTO, avisos_de_formato, codigo_desde_docker_name, escribir_yaml,
    FusionRechazada, fusionar, leer_entradas, para_navegador, url_valida, validar_entradas,
)
from generar_config_oracle import config_exporter, leer_bases  # noqa: E402

RARA = 'a#b"c\\d$e:f'


def test_constantes():
    assert CLAVES_FORMULARIO == ("url", "username", "password", "cdb", "tipo",
                                 "codigo_instalacion_erp")
    assert POR_DEFECTO == {"queryTimeout": "5", "maxOpenConns": "2",
                           "maxIdleConns": "2", "connMaxLifetime": "24h"}


def test_ida_y_vuelta_password_rara():
    e = [{"nombre": "libra", "props": {"username": "PULSE_MON", "password": RARA,
          "url": "h:1521/S", **POR_DEFECTO}}]
    assert leer_entradas(escribir_yaml(e))[0]["props"]["password"] == RARA


def test_password_rara_la_leen_tambien_los_lectores_del_generador():
    e = [{"nombre": "libra", "props": {"username": "U", "password": RARA,
          "url": "h:1/S", "cdb": "c1", "tipo": "pdb",
          "codigo_instalacion_erp": "1:2"}}]
    texto = escribir_yaml(e)
    bases = leer_bases(texto)
    assert [(b.nombre, b.cdb, b.tipo, b.codigo) for b in bases] == [("libra", "c1", "pdb", "1:2")]
    salida = config_exporter(texto, bases, "base: 1\n")
    # la contraseña llega al exporter como cadena entre comillas dobles
    assert '    password: "a#b\\"c\\\\d$$e:f"' in salida
    assert "cdb: \"c1\"\n" in salida  # solo la etiqueta; la clave de Pulse se quita


def test_lee_comillas_simples_de_yaml_al_migrar():
    # El generador anterior recomendaba '' para una comilla dentro de comillas simples
    texto = ("databases:\n  libra:\n    username: 'PULSE_MON'\n"
             "    password: 'it''s $$x' # migrada\n    url: 'h:1521/S'\n")
    props = leer_entradas(texto)[0]["props"]
    assert props["password"] == "it's $x"
    assert props["username"] == "PULSE_MON"


def test_guardar_otra_bd_no_cambia_una_password_migrada():
    from generar_config_oracle import conexiones
    from informe_statspack import expandir
    texto = ("databases:\n  libra:\n    username: PULSE_MON\n"
             "    password: 'it''s'\n    url: h:1521/S\n"
             "  otra:\n    username: PULSE_MON\n    password: x\n    url: h:1521/T\n")
    reescrito = escribir_yaml(leer_entradas(texto))
    for yaml in (texto, reescrito):
        c = conexiones(yaml, leer_bases(yaml))[0]
        assert "error" not in c
        assert expandir(c["password"], {}) == "it's"
    assert leer_entradas(reescrito)[0]["props"]["password"] == "it's"


def test_dolar_se_escribe_doble():
    assert '"a$$b"' in escribir_yaml([{"nombre": "x", "props": {"password": "a$b"}}])


def test_variable_se_escribe_tal_cual():
    y = escribir_yaml([{"nombre": "x", "props": {"password": "${ORACLE_PWD}"}}])
    assert 'password: "${ORACLE_PWD}"' in y
    assert leer_entradas(y)[0]["props"]["password"] == "${ORACLE_PWD}"


def test_escribir_orden_omite_vacios_y_usa_lf():
    y = escribir_yaml([{"nombre": "x", "props": {
        "queryTimeout": "5", "url": "h:1/S", "cdb": "", "password": "p",
        "username": "U", "tipo": "pdb", "codigo_instalacion_erp": ""}}])
    assert "\r" not in y
    assert y == ('databases:\n  x:\n    username: "U"\n    password: "p"\n'
                 '    url: "h:1/S"\n    tipo: "pdb"\n    queryTimeout: 5\n')


def test_fusionar_password_vacia_conserva_la_anterior_y_las_variables():
    prev = leer_entradas('databases:\n  libra:\n    password: ${ORACLE_PWD}\n    queryTimeout: 9\n    url: h:1/S\n')
    nueva = fusionar(prev, [{"nombre": "libra", "url": "h:1/S", "password": ""}])
    assert nueva[0]["props"]["password"] == "${ORACLE_PWD}"
    assert nueva[0]["props"]["queryTimeout"] == "9"


def test_fusionar_renombra_y_descarta_las_quitadas():
    prev = leer_entradas('databases:\n  a:\n    password: x\n    url: h:1/S\n  b:\n    url: h:2/S\n')
    nueva = fusionar(prev, [{"nombre": "c", "nombre_original": "a", "url": "h:1/S",
                             "password": ""}])
    assert [e["nombre"] for e in nueva] == ["c"]
    assert nueva[0]["props"]["password"] == "x"
    assert nueva[0]["props"]["url"] == "h:1/S"


# --- la contraseña guardada no se hereda con otra url u otro usuario ---

PREV_LIBRA = 'databases:\n  libra:\n    username: PULSE\n    password: real\n    url: h:1521/S\n'


@pytest.mark.parametrize("cambio", [{"url": "atacante:1521/x"}, {"username": "OTRO"}])
def test_fusionar_rechaza_otra_url_u_otro_usuario_sin_password(cambio):
    r = {"nombre": "libra", "nombre_original": "libra", "url": "h:1521/S",
         "username": "PULSE", "password": "", **cambio}
    with pytest.raises(FusionRechazada) as e:
        fusionar(leer_entradas(PREV_LIBRA), [r])
    assert e.value.errores == ["«libra»: Escribe la contraseña: has cambiado la URL o el usuario."]
    # con la contraseña escrita, sí
    nueva = fusionar(leer_entradas(PREV_LIBRA), [{**r, "password": "otra"}])
    assert nueva[0]["props"]["password"] == "otra"


def test_fusionar_entrada_nueva_no_hereda_la_password_con_otra_url():
    with pytest.raises(FusionRechazada):
        fusionar(leer_entradas(PREV_LIBRA), [
            {"nombre": "nueva", "nombre_original": "libra", "url": "atacante:1521/x",
             "username": "PULSE", "password": ""}])


def test_fusionar_rechaza_dos_entradas_del_mismo_origen():
    # aunque las dos conserven url y usuario: solo una puede heredar la contraseña
    with pytest.raises(FusionRechazada) as e:
        fusionar(leer_entradas(PREV_LIBRA), [
            {"nombre": "libra", "url": "h:1521/S", "username": "PULSE", "password": ""},
            {"nombre": "copia", "nombre_original": "libra", "url": "h:1521/S",
             "username": "PULSE", "password": ""}])
    assert "misma base de datos guardada («libra»)" in e.value.errores[0]


def test_fusionar_sin_cambiar_url_ni_usuario_conserva_la_password():
    nueva = fusionar(leer_entradas(PREV_LIBRA), [
        {"nombre": "libra", "nombre_original": "libra", "url": " h:1521/S ",
         "username": "PULSE", "password": "", "cdb": "CDB1"}])
    assert nueva[0]["props"]["password"] == "real"
    assert nueva[0]["props"]["cdb"] == "CDB1"


def test_entrada_nueva_lleva_valores_por_defecto():
    n = fusionar([], [{"nombre": "nueva", "url": "h:1/S", "username": "U", "password": "p"}])
    assert {k: n[0]["props"][k] for k in POR_DEFECTO} == POR_DEFECTO


def test_validar_rechaza_nombre_url_salto_y_dos_raices():
    entradas = [
        {"nombre": "Mal-Nombre", "props": {"url": "h:1/S", "username": "U", "password": "p"}},
        {"nombre": "b", "props": {"url": "sinpuerto", "username": "U", "password": "p"}},
        {"nombre": "c", "props": {"url": "h:1/S", "username": "U", "password": "a\nb"}},
        {"nombre": "d", "props": {"url": "h:1/S", "username": "U", "password": "p",
                                  "tipo": "cdb", "cdb": "c1"}},
        {"nombre": "e", "props": {"url": "h:1/S", "username": "U", "password": "p",
                                  "tipo": "cdb", "cdb": "c1"}},
    ]
    errores = validar_entradas(entradas)
    assert len(errores) == 4
    assert any("Mal-Nombre" in e for e in errores)
    assert any("sinpuerto" in e or "url" in e for e in errores)
    assert any("salto" in e for e in errores)
    assert any("c1" in e for e in errores)


def test_validar_entradas_validas_y_vacias():
    ok = [{"nombre": "a", "props": {"url": "h:1/S", "username": "U", "password": "p"}}]
    assert validar_entradas(ok) == []
    assert validar_entradas([]) != []


def test_validar_exige_usuario_y_contrasena():
    sin_usuario = {"nombre": "a", "props": {"url": "h:1/S", "username": " ", "password": "p"}}
    sin_password = {"nombre": "b", "props": {"url": "h:1/S", "username": "U", "password": ""}}
    sin_nada = {"nombre": "c", "props": {"url": "h:1/S"}}
    errores = validar_entradas([sin_usuario, sin_password, sin_nada])
    assert any(m.startswith("a:") and "usuario" in m for m in errores)
    assert any(m.startswith("b:") and "contraseña" in m for m in errores)
    assert sum(m.startswith("c:") for m in errores) == 2
    # ${VAR} cuenta como contraseña (se expande en el exporter)
    con_variable = {"nombre": "d", "props": {"url": "h:1/S", "username": "U",
                                             "password": "${ORACLE_CLAVE}"}}
    assert validar_entradas([con_variable]) == []


def test_validar_nombre_repetido():
    e = {"nombre": "a", "props": {"url": "h:1/S", "username": "U", "password": "p"}}
    assert any("repetid" in m for m in validar_entradas([e, dict(e)]))


def test_para_navegador_no_devuelve_password():
    entradas = leer_entradas('databases:\n  a:\n    password: ${ORACLE_PWD}\n    url: h:1/S\n'
                             '  b:\n    password: "s3"\n    url: h:2/S\n'
                             '  c:\n    url: h:3/S\n')
    a, b, c = para_navegador(entradas)
    for x in (a, b, c):
        assert "password" not in x and "password" not in x.get("props", {})
    assert a["tiene_password"] is True and a["password_variable"] == "${ORACLE_PWD}"
    assert b["tiene_password"] is True and "password_variable" not in b
    assert c["tiene_password"] is False


def test_codigo_desde_docker_name():
    assert codigo_desde_docker_name("110001_90647_libra_pulse") == "110001:90647"
    assert codigo_desde_docker_name("libra_pulse") == ""
    assert codigo_desde_docker_name(None) == ""


def test_lee_el_ejemplo_actual_de_latest():
    texto = (
        "databases:\n"
        "  desa_latest:\n"
        "    username: PULSE_MON\n"
        "    password: abc123\n"
        "    url: srv:1521/DESA_LATEST\n"
        "    queryTimeout: 5\n"
        "    maxOpenConns: 2\n"
        "    maxIdleConns: 2\n"
        "    connMaxLifetime: 24h\n"
        '    codigo_instalacion_erp: "110001:90647"\n'
    )
    e = leer_entradas(texto)
    assert len(e) == 1 and e[0]["nombre"] == "desa_latest"
    assert e[0]["props"] == {
        "username": "PULSE_MON", "password": "abc123", "url": "srv:1521/DESA_LATEST",
        "queryTimeout": "5", "maxOpenConns": "2", "maxIdleConns": "2",
        "connMaxLifetime": "24h", "codigo_instalacion_erp": "110001:90647"}


def test_enteros_del_exporter_sin_comillas():
    # El exporter lee queryTimeout, maxOpenConns y maxIdleConns como int: con
    # comillas rechaza la configuración. Las claves del formulario siguen
    # entre comillas aunque sean solo dígitos (p. ej. una contraseña).
    props = {"username": "123", "password": "4567", "url": "h:1/S", **POR_DEFECTO}
    y = escribir_yaml([{"nombre": "x", "props": props}])
    assert "    queryTimeout: 5\n" in y
    assert "    maxOpenConns: 2\n" in y
    assert "    maxIdleConns: 2\n" in y
    assert '    connMaxLifetime: "24h"\n' in y
    assert '    username: "123"\n' in y and '    password: "4567"\n' in y
    assert leer_entradas(y)[0]["props"] == props


# Contraseñas que el modelo antiguo (decodificar $$ y volver a escapar todos los $)
# cambiaba al guardar cualquier otra BD: «pre${X}» y «$VAR» pasaban a literales y
# el literal «$${X}» pasaba a expandirse.
YAML_A_MANO = """databases:
  a:
    username: "PULSE_MON"
    password: "pre${X}"
    url: "h:1521/A"
  b:
    username: 'PULSE_MON'
    password: '$VAR'   # sin llaves: el exporter también la expande
    url: "h:1521/B"
  c:
    username: "PULSE_MON"
    password: "$${X}"
    url: "h:1521/C"
"""


def _sin_cambios(entradas):
    """Lo que manda el navegador al guardar sin tocar nada: contraseña vacía."""
    return [{"nombre": e["nombre"], "url": e["props"]["url"],
             "username": e["props"]["username"], "password": ""}
            for e in entradas]


def _lineas_prop(texto):
    return [l for l in texto.splitlines() if l.startswith("    ")]


def test_guardar_sin_cambios_conserva_las_propiedades_byte_a_byte():
    existentes = leer_entradas(YAML_A_MANO)
    salida = escribir_yaml(fusionar(existentes, _sin_cambios(existentes)))
    for linea in _lineas_prop(YAML_A_MANO):
        assert linea in salida.splitlines(), linea


def test_editar_otro_campo_no_toca_la_contrasena_guardada():
    existentes = leer_entradas(YAML_A_MANO)
    recibidas = _sin_cambios(existentes)
    recibidas[1]["cdb"] = "CDB1"
    salida = escribir_yaml(fusionar(existentes, recibidas)).splitlines()
    assert "    password: '$VAR'   # sin llaves: el exporter también la expande" in salida
    assert '    cdb: "CDB1"' in salida
    assert '    url: "h:1521/B"' in salida


def test_contrasena_nueva_se_escribe_como_literal():
    existentes = leer_entradas(YAML_A_MANO)
    recibidas = _sin_cambios(existentes)
    recibidas[0]["password"] = "nueva$1"
    salida = escribir_yaml(fusionar(existentes, recibidas))
    assert '    password: "nueva$$1"' in salida.splitlines()
    assert '    password: "pre${X}"' not in salida.splitlines()


def test_navegador_no_presenta_un_literal_como_variable():
    # «$${X}» en el fichero es el literal ${X}, no la variable X
    c = [e for e in leer_entradas(YAML_A_MANO) if e["nombre"] == "c"]
    assert "password_variable" not in para_navegador(c)[0]
    v = leer_entradas('databases:\n  v:\n    password: "${X}"\n    url: "h:1/S"\n')
    assert para_navegador(v)[0]["password_variable"] == "${X}"


def test_avisos_de_formato_de_valores_que_el_asistente_no_entiende():
    texto = ('databases:\n  libra:\n    username: "PULSE_MON"\n'
             '    password: "\\u00f1x"\n    url: "h:1521/S"\n')
    avisos = avisos_de_formato(leer_entradas(texto))
    assert len(avisos) == 1
    assert "password" in avisos[0] and "libra" in avisos[0] and "escape" in avisos[0]
    assert avisos_de_formato(leer_entradas(YAML_A_MANO)) == []


def test_un_escape_yaml_desconocido_no_se_reescribe():
    texto = ('databases:\n  libra:\n    username: "PULSE_MON"\n'
             '    password: "\\u00f1x"\n    url: "h:1521/S"\n')
    existentes = leer_entradas(texto)
    salida = escribir_yaml(fusionar(existentes, _sin_cambios(existentes)))
    assert '    password: "\\u00f1x"' in salida.splitlines()


# --- #60: guardar conserva comentarios y BD comentadas ---

CON_COMENTARIOS = (
    "# Bases de datos de Pulse (cabecera del cliente)\n"
    "databases:\n"
    "  # producción\n"
    "  libra:   # la buena\n"
    "    username: PULSE_MON  # usuario de monitorización\n"
    "    password: ${ORACLE_PWD}\n"
    "    url: h:1521/LIBRA\n"
    "    queryTimeout: 5\n"
    "\n"
    "  # desactivada de momento:\n"
    "  # vieja:\n"
    "  #   username: PULSE_MON\n"
    "  #   url: h:1521/VIEJA\n"
    "  otra:\n"
    "    username: U\n"
    "    password: x\n"
    "    url: h:1521/OTRA\n"
    "# fin\n"
)


def _recibidas(entradas):
    return [{"nombre": e["nombre"], **{k: e["props"].get(k, "") for k in CLAVES_FORMULARIO
                                        if k != "password"}, "password": ""}
            for e in entradas]


def test_guardar_sin_cambios_deja_el_fichero_igual():
    previas = leer_entradas(CON_COMENTARIOS)
    assert escribir_yaml(fusionar(previas, _recibidas(previas)), CON_COMENTARIOS) == CON_COMENTARIOS


def test_guardar_conserva_comentarios_y_bd_comentadas():
    previas = leer_entradas(CON_COMENTARIOS)
    recibidas = _recibidas(previas)
    # con otra url hay que escribir la contraseña
    recibidas[1]["url"] = "h:1521/NUEVA"
    recibidas[1]["password"] = "y"
    salida = escribir_yaml(fusionar(previas, recibidas), CON_COMENTARIOS)
    esperado = CON_COMENTARIOS.replace("    url: h:1521/OTRA\n", '    url: "h:1521/NUEVA"\n') \
                              .replace("    password: x\n", '    password: "y"\n')
    assert salida == esperado


def test_quitar_una_bd_conserva_los_comentarios_que_la_siguen():
    previas = leer_entradas(CON_COMENTARIOS)
    salida = escribir_yaml(fusionar(previas, _recibidas(previas)[1:]), CON_COMENTARIOS)
    assert "libra" not in salida.replace("# la buena", "")
    assert "PULSE_MON  #" not in salida
    for linea in ("  # producción", "  # vieja:", "  #   url: h:1521/VIEJA", "# fin",
                  "# Bases de datos de Pulse (cabecera del cliente)"):
        assert linea in salida.splitlines()
    assert [e["nombre"] for e in leer_entradas(salida)] == ["otra"]


def test_renombrar_y_anadir_bd_y_propiedad():
    previas = leer_entradas(CON_COMENTARIOS)
    recibidas = _recibidas(previas)
    recibidas[0].update(nombre="libra2", nombre_original="libra", tipo="pdb")
    recibidas.append({"nombre": "nueva", "url": "n:1521/N", "username": "U", "password": "p"})
    salida = escribir_yaml(fusionar(previas, recibidas), CON_COMENTARIOS)
    lineas = salida.splitlines()
    assert "  libra2:   # la buena" in lineas
    # la propiedad nueva va tras la última de su entrada
    assert lineas[lineas.index("    queryTimeout: 5") + 1] == '    tipo: "pdb"'
    # la BD nueva, al final de databases: y antes del comentario final
    assert lineas[-1] == "# fin"
    assert lineas.index("  nueva:") > lineas.index("    url: h:1521/OTRA")
    assert [e["nombre"] for e in leer_entradas(salida)] == ["libra2", "otra", "nueva"]
    assert leer_entradas(salida)[2]["props"]["url"] == "n:1521/N"


def test_guardar_conserva_crlf_sangria_y_otras_claves():
    texto = ("databases:\r\n    a:\r\n        username: U\r\n        password: p\r\n"
             "        url: h:1/S\r\notra_clave: 1\r\n")
    previas = leer_entradas(texto)
    recibidas = _recibidas(previas) + [{"nombre": "b", "url": "h:2/S", "username": "U",
                                        "password": "p"}]
    salida = escribir_yaml(fusionar(previas, recibidas), texto)
    assert salida.count("\r\n") == salida.count("\n")
    assert salida.endswith("otra_clave: 1\r\n")
    assert '    b:\r\n        username: "U"\r\n' in salida


def test_guardar_sobre_fichero_sin_databases():
    salida = escribir_yaml([{"nombre": "a", "props": {"url": "h:1/S"}}], "# vacío\n")
    assert salida == '# vacío\ndatabases:\n  a:\n    url: "h:1/S"\n'


def test_aplicar_conserva_comentarios(tmp_path):
    import test_aplicar_config as t
    from aplicar_config import aplicar
    r = t.rutas(tmp_path)
    os.makedirs(os.path.dirname(r.dbs), exist_ok=True)
    with open(r.dbs, "w", encoding="utf-8", newline="") as f:
        f.write(CON_COMENTARIOS)
    previas = leer_entradas(CON_COMENTARIOS)
    res = aplicar(fusionar(previas, _recibidas(previas)), r, t.SistemaFalso())
    assert res["ok"], res
    with open(r.dbs, encoding="utf-8", newline="") as f:
        assert f.read() == CON_COMENTARIOS


# --- #60: formatos de url ---

def test_url_valida_formatos_del_exporter():
    for url in ("h:1521/S", "h/S", "//h:1521/S", "10.0.0.1/SERV.dominio", "${ORA_URL}",
                "${HOST}:1521/S", "h:${PUERTO}/S",
                "(DESCRIPTION=(ADDRESS=(PROTOCOL=TCP)(HOST=h)(PORT=1521))"
                "(CONNECT_DATA=(SERVICE_NAME=S)))",
                "(description = (address=(protocol=tcp)(host=h)(port=1521))"
                "(connect_data=(service_name=S)))"):
        assert url_valida(url), url


def test_url_valida_formatos_easy_connect_plus_y_listas():
    for url in ("tcps://h:2484/S", "TCPS://h.dominio:2484/S", "tcp://h:1521/S",
                "[::1]:1521/S", "//[fe80::1%eth0]:1521/S", "[2001:db8::10]/S",
                "h1:1521,h2:1522/S", "h1,h2:1521/S", "tcps://[2001:db8::10]:2484/S",
                "h:1521/S:dedicated/inst", "h:1521/S?connect_timeout=5&retry_count=3",
                "(DESCRIPTION_LIST=(LOAD_BALANCE=off)(FAILOVER=on)"
                "(DESCRIPTION=(ADDRESS=(PROTOCOL=TCP)(HOST=h1)(PORT=1521))"
                "(CONNECT_DATA=(SERVICE_NAME=S)))"
                "(DESCRIPTION=(ADDRESS=(PROTOCOL=TCP)(HOST=h2)(PORT=1521))"
                "(CONNECT_DATA=(SERVICE_NAME=S))))",
                "(description=(address=(protocol=tcps)(host=h)(port=2484))"
                "(connect_data=(service_name=S)))"):
        assert url_valida(url), url
    for url in ("tcps://h:2484", "ftp://h:1/S", "[::1]:abc/S", "[zz]:1/S", "h1,,h2/S",
                "h1:1521,/S", "[::1/S", "(DESCRIPTION_LIST=(DESCRIPTION=(ADDRESS=(HOST=h))"):
        assert not url_valida(url), url


def test_nombre_solo_se_valida_en_altas_y_renombres():
    # PROD ya está en el fichero y el exporter lo acepta: no bloquea otros cambios
    texto = ("databases:\n  PROD:\n    username: U\n    password: p\n    url: h:1/S\n"
             "  b:\n    username: U\n    password: p\n    url: h:2/S\n")
    previas = leer_entradas(texto)
    recibidas = _recibidas(previas)
    recibidas[1]["cdb"] = "CDB1"
    assert validar_entradas(fusionar(previas, recibidas)) == []
    # también al editar la propia PROD sin cambiarle el nombre
    recibidas[0]["cdb"] = "CDB1"
    assert validar_entradas(fusionar(previas, recibidas)) == []
    # renombrarla a otro nombre no válido, o dar de alta uno, sí se rechaza
    renombrada = [dict(recibidas[0], nombre="Mi-BD", nombre_original="PROD"), recibidas[1]]
    errores = validar_entradas(fusionar(previas, renombrada))
    assert len(errores) == 1 and "Mi-BD" in errores[0]
    alta = recibidas + [{"nombre": "NUEVA", "url": "h:3/S", "username": "U", "password": "p"}]
    errores = validar_entradas(fusionar(previas, alta))
    assert len(errores) == 1 and "NUEVA" in errores[0]
    # renombrarla a un nombre válido, sí
    bien = [dict(recibidas[0], nombre="prod", nombre_original="PROD"), recibidas[1]]
    assert validar_entradas(fusionar(previas, bien)) == []


def test_url_valida_rechaza_las_mal_formadas():
    for url in ("", "sinpuerto", "h:abc/S", "h:1521", "h:1521/", "h 1/S", "${}",
                "(DESCRIPTION=(ADDRESS=(HOST=h)", "(ADDRESS=(HOST=h))", "$ORA_URL"):
        assert not url_valida(url), url


def test_no_se_valida_la_url_de_las_bd_que_no_se_editan():
    texto = ("databases:\n  rara:\n    username: U\n    password: p\n    url: ALIAS_TNS\n"
             "  b:\n    username: U\n    password: p\n    url: h:1/S\n")
    previas = leer_entradas(texto)
    recibidas = _recibidas(previas)
    recibidas[1]["cdb"] = "CDB1"
    assert validar_entradas(fusionar(previas, recibidas)) == []
    # si se edita la url mal formada, sí se rechaza
    recibidas[0]["url"] = "OTRO_ALIAS"
    recibidas[0]["password"] = "p"
    errores = validar_entradas(fusionar(previas, recibidas))
    assert len(errores) == 1 and "OTRO_ALIAS" in errores[0]
