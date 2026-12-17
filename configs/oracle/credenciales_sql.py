# =============================================================================
# Libra Pulse — Credenciales tapadas en el texto completo de las SQL
# =============================================================================
# El recolector sql-texto guarda en Loki el texto de cada SQL con sus valores
# tal cual (decisión del 15-12-2026), salvo contraseñas y claves. Un léxico de
# una sola pasada (tiempo lineal) separa comentarios, literales e
# identificadores entre comillas dobles, y con sus tokens (review de la PR #53,
# 16-12-2026):
#   1. CREATE/ALTER USER, DATABASE LINK, ADMINISTER KEY MANAGEMENT, GRANT ...
#      IDENTIFIED BY y CREATE PLUGGABLE DATABASE ... IDENTIFIED BY no se
#      envían (se cambian por OMITIDA), aunque lleven comentarios en medio o
#      vayan dentro de un literal (EXECUTE IMMEDIATE). Dentro de un literal,
#      solo si la sentencia empieza el literal: un mensaje como 'Revise el
#      DATABASE LINK' no hace omitir la SQL (issue #55, b);
#   2. si el texto tiene un disparador (password, clave, token, key...), todos
#      sus literales pasan a '?', y el valor (o la lista) detrás de IDENTIFIED
#      BY y de REPLACE, a ?; los comentarios pasan a un espacio. El disparador
#      se busca en los tokens de cada nivel de literales, sin comentarios, así
#      que IDENTIFIED/**/BY dentro de un EXECUTE IMMEDIATE también cuenta; más
#      allá de _NIVELES literales anidados, se tapan todos (issue #55, a);
#   3. después, los patrones Basic/Bearer y glsa_ de "sin_credenciales" de
#      configs/alloy/config.alloy (un test comprueba que no se separan) y los
#      de clave=valor.
# Ver docs/superpowers/specs/2026-12-15-pulse-dashboard-statspack-design.md.
# =============================================================================
import re

# Copiados de config.alloy (replace_pattern sobre el cuerpo de los logs)
PATRONES_ALLOY = (
    r"(?i)\b(Basic|Bearer)\s+[A-Za-z0-9+/=._~-]{8,}",
    r"glsa_[A-Za-z0-9_]+",
)

# Texto que se envía en lugar de las sentencias de seguridad
OMITIDA = "[sentencia de seguridad omitida]"

# Con alguna de estas palabras, se cambian TODOS los literales por '?'
# «pass» suelto o como prefijo (p_pass, pass_word, passphrase), pero no al
# final de otra palabra (bypass, compass)
_DISPARADOR = re.compile(r"(?i)identified\s+by|password|passwd|(?<![a-z])pass|pwd|clave|contrase|secret|token"
                         r"|credential|dbms_crypto|set_authentication|wallet|key"
                         r"|\bauth\b|simple_bind|authorization|base64")

_PATRONES = (
    # Cabeceras Authorization (Basic/Bearer) y tokens de Grafana, como en Alloy
    (re.compile(PATRONES_ALLOY[0]), r"\1 ***"),
    (re.compile(PATRONES_ALLOY[1]), "glsa_***"),
    # password=..., p_password => '...', v_pwd := '...', "api_key": "..." (con
    # prefijo de palabra, comilla de cierre de JSON y valor literal, entre
    # comillas o suelto). ':=' va antes que ':' para tapar el valor, no el '='.
    # «pass» (p_pass, v_pass, pass_word, passphrase) solo si no sigue a una
    # letra o cifra: bypass = 1 no se toca.
    (re.compile(r"(?i)\b(\w*?(?:password|passwd|(?<![a-z0-9])pass(?:_?word|wd|phrase)?|pwd|client_secret|secret|token|api_key)[\"']?)"
                r"(\s*(?::=|=>|=|:)\s*)"
                r"('[^']*'|\"[^\"]*\"|[^\s,;)&'\"]+)"), r"\1\2***"),
)

# Niveles de literales anidados que se analizan por dentro. Más allá, se tapan
# todos los literales sin mirar (no se deja nada sin analizar).
_NIVELES = 6

# Verbos con los que empieza una sentencia de seguridad dentro de un literal
_VERBOS = ("CREATE", "ALTER", "DROP", "GRANT", "ADMINISTER")

# ── Léxico ───────────────────────────────────────────────────────────────────

COMENTARIO, LITERAL, COMILLAS, PALABRA, ESPACIO, OTRO = range(6)

_PALABRA = re.compile(r"[A-Za-z0-9_$#]+")
_ESPACIO = re.compile(r"\s+")
_CIERRE_Q = {"[": "]", "{": "}", "(": ")", "<": ">"}


def _q_literal(texto, i):
    """Posición tras el q'X...X' (o nq'...') que empieza en i, o None."""
    j = i + 1 if texto[i] in "nN" else i
    if texto[j:j + 1] not in ("q", "Q") or texto[j + 1:j + 2] != "'":
        return None
    if j + 2 >= len(texto):
        return len(texto)
    fin = texto.find(_CIERRE_Q.get(texto[j + 2], texto[j + 2]) + "'", j + 3)
    return len(texto) if fin < 0 else fin + 2


def tokens(texto):
    """[(tipo, texto)] en una sola pasada. Sin cierre, consume hasta el final."""
    resultado = []
    i, n = 0, len(texto)
    while i < n:
        c = texto[i]
        if texto.startswith("--", i):
            fin = texto.find("\n", i)
            fin, tipo = (n if fin < 0 else fin), COMENTARIO
        elif texto.startswith("/*", i):
            fin = texto.find("*/", i + 2)
            fin, tipo = (n if fin < 0 else fin + 2), COMENTARIO
        elif c in "nNqQ" and _q_literal(texto, i) is not None:
            fin, tipo = _q_literal(texto, i), LITERAL
        elif c == "'":
            fin = i + 1
            while True:
                k = texto.find("'", fin)
                if k < 0:
                    fin = n
                    break
                if texto.startswith("''", k):
                    fin = k + 2
                    continue
                fin = k + 1
                break
            tipo = LITERAL
        elif c == '"':
            fin = texto.find('"', i + 1)
            fin, tipo = (n if fin < 0 else fin + 1), COMILLAS
        elif _PALABRA.match(texto, i):
            fin, tipo = _PALABRA.match(texto, i).end(), PALABRA
        elif c.isspace():
            fin, tipo = _ESPACIO.match(texto, i).end(), ESPACIO
        else:
            fin, tipo = i + 1, OTRO
        resultado.append((tipo, texto[i:fin]))
        i = fin
    return resultado


def _interior(literal):
    """Contenido de un literal '...' o q'X...X', para mirar dentro."""
    if literal[:1] == "'":
        return literal[1:-1].replace("''", "'")
    inicio = literal.find("'") + 2
    return literal[inicio:-2]


def _significativos(toks):
    """Palabras en mayúsculas y signos, sin comentarios ni espacios."""
    return [t.upper() if tipo == PALABRA else t
            for tipo, t in toks if tipo not in (COMENTARIO, ESPACIO)]


def _es_seguridad(toks, nivel=0):
    s = _significativos(toks)
    # Dentro de un literal, la sentencia tiene que empezar el contenido: un
    # literal de texto normal ('Revise el DATABASE LINK') no es una sentencia
    if nivel and s[:1] and s[0] not in _VERBOS:
        s = []
    grant = False
    for k, t in enumerate(s):
        siguiente = s[k + 1] if k + 1 < len(s) else ""
        if t in ("CREATE", "ALTER") and siguiente == "USER":
            return True
        if t == "DATABASE" and siguiente == "LINK":
            return True
        if t == "ADMINISTER" and siguiente == "KEY" and s[k + 2:k + 3] == ["MANAGEMENT"]:
            return True
        # GRANT ... IDENTIFIED BY y CREATE PLUGGABLE DATABASE ... ADMIN USER
        # ... IDENTIFIED BY llevan la clave en la propia sentencia
        grant = grant or t == "GRANT" or (t == "PLUGGABLE" and siguiente == "DATABASE")
        if grant and t == "IDENTIFIED" and siguiente == "BY":
            return True
    # Sentencias dentro de un literal (EXECUTE IMMEDIATE '...'). Más allá de
    # _NIVELES, _hay_disparador tapa todos los literales.
    if nivel < _NIVELES:
        for tipo, t in toks:
            if tipo == LITERAL and _es_seguridad(tokens(_interior(t)), nivel + 1):
                return True
    return False


def _hay_disparador(toks, nivel=0):
    """Si el texto o alguno de sus literales, sin comentarios, tiene un disparador."""
    if _DISPARADOR.search(" ".join(_significativos(toks))):
        return True
    for tipo, t in toks:
        if tipo == LITERAL:
            # Demasiados literales anidados: se tapan todos sin mirar
            if nivel >= _NIVELES or _hay_disparador(tokens(_interior(t)), nivel + 1):
                return True
    return False


def _tapar_tokens(toks):
    """Literales a '?', comentarios a un espacio y valores tras IDENTIFIED BY o REPLACE a ?."""
    salida = []
    previo, antes = "", ""     # últimos dos tokens significativos (en mayúsculas)
    tapando = False            # dentro del valor o la lista de IDENTIFIED BY / REPLACE
    for tipo, t in toks:
        if tipo == COMENTARIO:
            salida.append(" ")
            continue
        if tipo == ESPACIO:
            salida.append(t)
            continue
        actual = t.upper() if tipo == PALABRA else t
        valor = tipo in (PALABRA, COMILLAS, LITERAL)
        empieza = ((antes == "IDENTIFIED" and previo == "BY")
                   or (previo == "REPLACE" and antes != "OR")
                   or (tapando and previo == ","))
        if valor and actual == "VALUES" and previo == "BY":
            salida.append(t)
        elif valor and empieza:
            salida.append("?")
            tapando = True
        elif tipo == LITERAL:
            salida.append("'?'")
        else:
            salida.append(t)
            tapando = tapando and actual == ","
        antes, previo = previo, actual
    return "".join(salida)


def tapar(texto):
    """(texto sin contraseñas ni claves, si se cambió algo)."""
    toks = tokens(texto)
    if _es_seguridad(toks):
        return OMITIDA, True
    salida = texto
    if _DISPARADOR.search(texto) or _hay_disparador(toks):
        salida = _tapar_tokens(toks)
    for patron, cambio in _PATRONES:
        salida = patron.sub(cambio, salida)
    return salida, salida != texto
