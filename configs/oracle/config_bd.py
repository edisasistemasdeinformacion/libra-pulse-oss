# =============================================================================
# Libra Pulse — Modelo de la configuración de BD Oracle para el wizard web
# =============================================================================
# Lee, escribe, fusiona y valida oracle-databases.yaml (el mismo fichero que
# consume generar_config_oracle.py). Solo biblioteca estándar.
# Convenciones del YAML que se escribe: valores siempre entre comillas dobles
# escapando \ y "; '$' literal se escribe '$$' (el exporter expande ${VAR} y
# $$ en la configuración final); las contraseñas ${VAR} se dejan tal cual.
# Excepción: los enteros de las claves que no son del formulario
# (queryTimeout, maxOpenConns...) van sin comillas: el exporter los lee como
# int y rechaza la configuración si llegan como cadena.
# Las propiedades que no se editan se escriben tal como estaban en el fichero
# (texto crudo de la línea): así no cambia su significado para el exporter
# ($VAR, pre${X}, $${X}...) aunque se guarde otra BD.
# Al guardar sobre un fichero existente solo se tocan las líneas de las
# entradas activas: comentarios, BD comentadas, líneas en blanco y el resto
# del fichero se conservan donde estaban (escribir_yaml con 'anterior').
# =============================================================================
import os
import re

from generar_config_oracle import (_RE_DATABASES, _RE_ENTRADA, _escalar_exacto, _lineas,
                                   _recorrer, _sangria, _sangrias, _valor, leer_bases,
                                   mensaje_variables_no_permitidas, validar,
                                   variables_no_permitidas)

CLAVES_FORMULARIO = ("url", "username", "password", "cdb", "tipo", "codigo_instalacion_erp")
POR_DEFECTO = {"queryTimeout": "5", "maxOpenConns": "2", "maxIdleConns": "2",
               "connMaxLifetime": "24h"}

# Orden de las propiedades al escribir; el resto sigue su orden original.
_ORDEN = ("username", "password", "url", "cdb", "tipo", "codigo_instalacion_erp")
# Claves de Pulse opcionales: si están vacías no se escriben.
_OPCIONALES = ("cdb", "tipo", "codigo_instalacion_erp")

# Solo para las BD nuevas o renombradas: las que ya están en el fichero con
# otro nombre (PROD, mi-bd...) las acepta el exporter y se guardan como están.
_RE_NOMBRE = re.compile(r"^[a-z0-9_]+$")
# Easy Connect (Plus): [tcp:|tcps:][//]servidor[:puerto][,servidor[:puerto]...]/servicio
# (sin puerto, el 1521). El servidor puede ser una IPv6 entre corchetes y el
# servicio llevar :tipo, /instancia y ?parámetros.
_HOST = r"(\[[0-9A-Fa-f:.]+(%[\w.-]+)?\]|[^\s:/()\[\],]+)(:\d+)?"
_RE_URL = re.compile(r"^((tcps?:)?//)?" + _HOST + r"(," + _HOST + r")*/\S+$", re.IGNORECASE)
# Descriptor TNS completo: (DESCRIPTION=...) o (DESCRIPTION_LIST=(DESCRIPTION=...)...)
_RE_TNS = re.compile(r"^\(\s*DESCRIPTION(_LIST)?\s*=", re.IGNORECASE)
_RE_VARIABLE = re.compile(r"^\$\{[A-Za-z_][A-Za-z0-9_]*\}$")
_RE_REF_VARIABLE = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*\}")
_RE_DOCKER_NAME = re.compile(r"^(\d+)_(\d+)_")
_RE_ENTERO = re.compile(r"^\d+$")


def _valor_completo(crudo):
    """Valor de una propiedad ya desentrecomillado y desescapado ('$$' pasa a
    '$'). _valor entiende '' entre comillas simples y \\ y \" entre dobles."""
    return _valor(crudo).replace("$$", "$")


def valor_en_fichero(entrada, clave):
    """Valor de la propiedad tal como lo lee el exporter: sin comillas ni escapes
    YAML, pero con '$$' y las variables sin expandir."""
    crudo = entrada.get("crudos", {}).get(clave)
    return _valor(crudo) if crudo is not None else entrada["props"].get(clave, "")


def leer_entradas(texto):
    """Una dict por BD en orden: {"nombre": str, "props": {clave: valor},
    "crudos": {clave: texto del valor tal como está en el fichero}}."""
    entradas = []
    por_nombre = {}
    for _, tipo, nombre, clave, linea in _recorrer(texto):
        if tipo == "entrada":
            e = {"nombre": nombre, "props": {}, "crudos": {}}
            entradas.append(e)
            por_nombre[nombre] = e
        elif tipo == "prop":
            crudo = linea.split(":", 1)[1]
            por_nombre[nombre]["props"][clave] = _valor_completo(crudo)
            por_nombre[nombre]["crudos"][clave] = crudo.strip()
    return entradas


def _comillas(valor, password=False):
    if password and _RE_VARIABLE.match(valor):
        return '"' + valor + '"'
    v = valor.replace("\\", "\\\\").replace('"', '\\"').replace("$", "$$")
    return '"' + v + '"'


def _claves(props):
    """Claves de una entrada en el orden en que se escriben."""
    return [k for k in _ORDEN if k in props] + [k for k in props if k not in _ORDEN]


def _linea_prop(e, k, sangria):
    """Línea YAML de la propiedad k de la entrada e, o None si no se escribe."""
    props, crudos = e["props"], e.get("crudos", {})
    if props[k] == "" and k in _OPCIONALES:
        return None
    if k in crudos:
        return f"{sangria}{k}: {crudos[k]}"
    if k not in CLAVES_FORMULARIO and _RE_ENTERO.match(props[k]):
        return f"{sangria}{k}: {props[k]}"
    return f"{sangria}{k}: {_comillas(props[k], k == 'password')}"


def _bloque(e, ind_e, ind_p):
    lineas = [f"{' ' * ind_e}{e['nombre']}:"]
    for k in _claves(e["props"]):
        linea = _linea_prop(e, k, " " * ind_p)
        if linea is not None:
            lineas.append(linea)
    return lineas


def escribir_yaml(entradas, anterior=None):
    """YAML completo con las entradas.

    Sin 'anterior': 'databases:' y las entradas con sangría 2/4, en LF.
    Con 'anterior' (texto del fichero que se va a sustituir) se reescriben solo
    las entradas activas, en su sitio y con su sangría; todo lo demás se
    conserva: comentarios, BD comentadas, líneas en blanco, otras claves y el
    final de línea (CRLF si lo usaba). Las entradas se casan con las del
    fichero por 'nombre_original' (lo pone fusionar) o por 'nombre'. Las que no
    están en el fichero van al final de 'databases:'; de las quitadas se borran
    su cabecera y sus propiedades, pero no los comentarios."""
    if anterior is None or not any(_RE_DATABASES.match(l) for l in _lineas(anterior)):
        nuevas = ["databases:"]
        for e in entradas:
            nuevas += _bloque(e, 2, 4)
        if anterior is None or not anterior.strip():
            return "\n".join(nuevas) + "\n"
        # fichero sin 'databases:' (solo comentarios): se añade al final
        salto = "\r\n" if "\r\n" in anterior else "\n"
        previas = _lineas(anterior.rstrip("\r\n"))
        return salto.join(previas + nuevas) + salto

    salto = "\r\n" if "\r\n" in anterior else "\n"
    ind_e, ind_p = _sangrias(anterior)
    por_original = {}
    for e in entradas:
        por_original.setdefault(e.get("nombre_original") or e["nombre"], e)
    escritas = set()       # id() de las entradas ya escritas
    vistas = set()         # nombres del fichero ya vistos (repetidos = quitados)
    salida = []
    fin_databases = None   # posición en 'salida' tras la última línea de entrada
    estado = {"entrada": None, "ultima": None, "claves": set()}
    descartar = object()   # marca de la entrada que se ha quitado

    def cerrar():
        """Añade tras la última propiedad las que no estaban en el fichero."""
        nonlocal fin_databases
        e = estado["entrada"]
        if isinstance(e, dict):
            extra = [_linea_prop(e, k, " " * ind_p) for k in _claves(e["props"])
                     if k not in estado["claves"]]
            extra = [l for l in extra if l is not None]
            pos = estado["ultima"] + 1
            salida[pos:pos] = extra
            if fin_databases is not None and fin_databases >= pos:
                fin_databases += len(extra)
        estado.update(entrada=None, ultima=None, claves=set())

    for _, tipo, nombre, clave, linea in _recorrer(anterior.rstrip("\r\n")):
        e = estado["entrada"]
        if tipo == "entrada":
            cerrar()
            nueva = por_original.get(nombre) if nombre not in vistas else None
            vistas.add(nombre)
            if nueva is None or id(nueva) in escritas:
                estado["entrada"] = descartar
                continue
            escritas.add(id(nueva))
            if nueva["nombre"] != nombre:
                # solo cambia el nombre: el comentario de la línea se queda
                n = _sangria(linea)
                m = _RE_ENTRADA.match(linea[n:])
                linea = linea[:n] + nueva["nombre"] + linea[n + len(m.group(1)):]
            salida.append(linea)
            estado.update(entrada=nueva, ultima=len(salida) - 1)
            fin_databases = len(salida)
        elif tipo == "prop":
            if e is descartar or e is None:
                continue
            if clave in e["props"] and clave not in estado["claves"]:
                estado["claves"].add(clave)
                nueva = _linea_prop(e, clave, " " * _sangria(linea))
                if nueva is not None:
                    salida.append(nueva)
                    estado["ultima"] = len(salida) - 1
                    fin_databases = len(salida)
        else:
            if _RE_DATABASES.match(linea):
                cerrar()
                salida.append(linea)
                fin_databases = len(salida)
                continue
            if nombre is None:
                # fuera de 'databases:' (otra clave raíz o antes de ella)
                cerrar()
                salida.append(linea)
                continue
            anidada = linea.strip() and not linea.lstrip().startswith("#") \
                and _sangria(linea) > ind_e
            if anidada and e is descartar:
                continue  # línea interior de una entrada quitada
            salida.append(linea)
            if anidada and isinstance(e, dict):
                fin_databases = len(salida)
    cerrar()

    nuevas = []
    for e in entradas:
        if id(e) not in escritas:
            nuevas += _bloque(e, ind_e, ind_p)
    salida[fin_databases:fin_databases] = nuevas
    return salto.join(salida) + salto


def _parentesis_equilibrados(texto):
    nivel = 0
    for c in texto:
        nivel += {"(": 1, ")": -1}.get(c, 0)
        if nivel < 0:
            return False
    return nivel == 0


def url_valida(url):
    """Formatos de url que acepta el exporter: servidor[:puerto]/servicio
    (Easy Connect), un descriptor TNS (DESCRIPTION=...) o una variable ${VAR}.
    Las referencias ${VAR} dentro de la url valen por cualquier texto."""
    if _RE_VARIABLE.match(url):
        return True
    u = _RE_REF_VARIABLE.sub("1", url)
    if _RE_TNS.match(u):
        return _parentesis_equilibrados(u)
    return bool(_RE_URL.match(u))


def valores_en_fichero(e):
    """(clave, valor) de cada propiedad tal como quedará en el fichero, antes
    de que el exporter expanda las variables: lo que se conserva, del texto
    crudo; lo que se escribe de nuevo lleva los '$' escapados ('$$'), salvo una
    contraseña que sea exactamente ${VAR} (ver _comillas)."""
    crudos = e.get("crudos", {})
    for k, v in e["props"].items():
        if k in crudos:
            yield k, _valor(crudos[k])
        elif k == "password" and _RE_VARIABLE.match(v):
            yield k, v


def error_variables_entrada(e, entorno=None):
    """Mensaje si la entrada usa variables que no se pueden usar en las
    credenciales de una BD (ver generar_config_oracle.variable_permitida);
    None si no usa ninguna."""
    entorno = os.environ if entorno is None else entorno
    nombres, valores = [], []
    for _, v in valores_en_fichero(e):
        valores.append(v)
        nombres += [n for n in variables_no_permitidas(v, entorno) if n not in nombres]
    return mensaje_variables_no_permitidas(nombres, valores) if nombres else None


def validar_entradas(entradas, entorno=None):
    """Mensajes de error en español; lista vacía = configuración válida.

    La url solo se comprueba en las BD en las que se ha editado (o en las
    nuevas) y el nombre solo en las nuevas y en las renombradas: lo que no se
    toca se guarda como estaba y no bloquea. Las variables de entorno sí se
    comprueban en todas: el exporter las expandiría."""
    errores = []
    vistos = set()
    for e in entradas:
        n = e["nombre"]
        if n != e.get("nombre_original") and not _RE_NOMBRE.match(n):
            errores.append(f"'{n}': el nombre solo admite minúsculas, dígitos y guion bajo")
        if n in vistos:
            errores.append(f"'{n}': nombre repetido")
        vistos.add(n)
        url = e["props"].get("url", "")
        if "url" not in e.get("crudos", {}) and not url_valida(url):
            errores.append(f"{n}: la url '{url}' debe tener la forma servidor:puerto/servicio, "
                           "un descriptor (DESCRIPTION=...) o una variable ${VAR}")
        # Sin usuario o sin contraseña el exporter no puede conectar: no se guarda.
        # La contraseña ya viene fusionada (vacía en el navegador = la guardada).
        if not e["props"].get("username", "").strip():
            errores.append(f"{n}: falta el usuario")
        if e["props"].get("password", "") == "":
            errores.append(f"{n}: falta la contraseña")
        for k, v in e["props"].items():
            if "\n" in v or "\r" in v:
                errores.append(f"{n}: la propiedad {k} no puede contener saltos de línea")
        error = error_variables_entrada(e, entorno)
        if error:
            errores.append(f"{n}: {error}")
    # Copia sin saltos de línea para que el generador pueda leer el YAML
    limpias = [{"nombre": e["nombre"],
                "props": {k: v.replace("\r", " ").replace("\n", " ")
                          for k, v in e["props"].items()}} for e in entradas]
    errores.extend(validar(leer_bases(escribir_yaml(limpias))))
    return errores


MENSAJE_FALTA_PASSWORD = "Escribe la contraseña: has cambiado la URL o el usuario"


class FusionRechazada(ValueError):
    """Lo recibido no se puede aplicar; 'errores' son mensajes para el usuario."""

    def __init__(self, errores):
        super().__init__("; ".join(errores))
        self.errores = errores


def fusionar(existentes, recibidas):
    """Aplica lo recibido del navegador sobre las entradas existentes.

    Contraseña vacía conserva la anterior (también ${VAR}), pero solo con la
    misma url y el mismo usuario: si cambia alguno, hay que escribirla (si no,
    la contraseña guardada se mandaría a otro usuario o a un listener ajeno).
    Cada entrada hereda solo de la BD con su mismo nombre_original (o nombre),
    y dos entradas no pueden venir de la misma. Las propiedades no editables se
    conservan; las entradas nuevas llevan los valores por defecto. Las
    existentes que no vienen en 'recibidas' se descartan.

    Lanza FusionRechazada si algo de lo anterior no se cumple."""
    previas = {e["nombre"]: e for e in existentes}
    errores = []
    origenes = {}
    for r in recibidas:
        origen = r.get("nombre_original") or r["nombre"]
        if origen in previas:
            origenes.setdefault(origen, []).append(r["nombre"])
    for origen, nombres in origenes.items():
        if len(nombres) > 1:
            errores.append(f"{', '.join('«' + n + '»' for n in nombres)}: no pueden venir "
                           f"las dos de la misma base de datos guardada («{origen}»).")
    for r in recibidas:
        previa = previas.get(r.get("nombre_original") or r["nombre"])
        if (previa and (r.get("password") or "") == ""
                and previa["props"].get("password", "") != ""
                and any(r.get(k) is not None and r[k].strip() != previa["props"].get(k, "")
                        for k in ("url", "username"))):
            errores.append(f"«{r['nombre']}»: {MENSAJE_FALTA_PASSWORD}.")
    if errores:
        raise FusionRechazada(errores)
    resultado = []
    for r in recibidas:
        previa = previas.get(r.get("nombre_original") or r["nombre"])
        props = dict(previa["props"]) if previa else dict(POR_DEFECTO)
        # texto crudo de lo que no cambia; lo que se edita se escribe de nuevo
        crudos = dict(previa.get("crudos", {})) if previa else {}
        for k in CLAVES_FORMULARIO:
            if k not in r or r[k] is None:
                continue
            v = r[k]
            if k == "password":
                if v != "":
                    props[k] = v
                    crudos.pop(k, None)
                continue
            v = v.strip()
            if v == props.get(k):
                continue
            crudos.pop(k, None)
            if v == "" and k in _OPCIONALES:
                props.pop(k, None)
            else:
                props[k] = v
        e = {"nombre": r["nombre"], "props": props, "crudos": crudos}
        if previa:
            # para que escribir_yaml la reescriba en el sitio de la anterior
            e["nombre_original"] = previa["nombre"]
        resultado.append(e)
    return resultado


def avisos_de_formato(entradas):
    """Avisos de las propiedades guardadas que este lector no entiende igual que
    el YAML del exporter (p. ej. escapes distintos de \\\\ y \\"). No se
    reescriben: se dejan como están y se avisa."""
    avisos = []
    for e in entradas:
        for clave, crudo in e.get("crudos", {}).items():
            _, motivo = _escalar_exacto(crudo)
            if motivo:
                avisos.append(f"Revisa {clave} de «{e['nombre']}» en oracle-databases.yaml: "
                              f"{motivo}. Se ha dejado como estaba.")
    return avisos


def para_navegador(entradas):
    """Entradas para la página: nunca incluyen la contraseña."""
    salida = []
    for e in entradas:
        props = dict(e["props"])
        password = props.pop("password", "")
        x = {"nombre": e["nombre"], **props, "tiene_password": password != ""}
        # se mira el fichero: «$${X}» es el literal ${X}, no una variable
        if _RE_VARIABLE.match(valor_en_fichero(e, "password")):
            x["password_variable"] = password
        salida.append(x)
    return salida


def codigo_desde_docker_name(nombre):
    """'110001_90647_libra_pulse' -> '110001:90647'; si no casa, ''."""
    m = _RE_DOCKER_NAME.match(nombre or "")
    return f"{m.group(1)}:{m.group(2)}" if m else ""
