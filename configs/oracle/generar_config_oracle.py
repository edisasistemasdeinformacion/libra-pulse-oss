#!/usr/bin/env python3
# =============================================================================
# Libra Pulse — Generador de la configuración del exporter de Oracle
# =============================================================================
# Lee oracle-databases.yaml (del cliente) y genera:
#   - config.yaml del exporter: sin las claves propias de Pulse (cdb, tipo,
#     codigo_instalacion_erp) y con labels cdb / libra_codigo_instalacion.
#   - oracle-metrics.toml: el catálogo fijo con "databases = [...]" por métrica,
#     para que las métricas de instancia se lean una sola vez por CDB.
#   - la lista de ficheros alert-<bd>.log que debe leer Alloy.
#   - conexiones.json: usuario, contraseña (sin expandir) y url de cada entrada,
#     para el intermediario del informe Statspack (permisos 600).
# Solo biblioteca estándar (la imagen no tiene PyYAML): el YAML del cliente es
# plano y se lee línea a línea. Ver docs/superpowers/specs/
# 2026-12-14-pulse-entornos-compartidos-design.md.
# =============================================================================
import contextlib
import errno
import json
import os
import re
import secrets
import stat
import sys
import tempfile
from dataclasses import dataclass

CLAVES_PULSE = ("cdb", "tipo", "codigo_instalacion_erp")
TIPOS = ("pdb", "cdb")

_RE_DATABASES = re.compile(r"^databases:\s*(#.*)?$")
_RE_ENTRADA = re.compile(r"^([^\s#][^:]*?):\s*(#.*)?$")
_RE_PROPIEDAD = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*):(.*)$")
_RE_RAIZ = re.compile(r"^[^\s#]")


@dataclass
class Base:
    nombre: str
    cdb: str
    tipo: str
    codigo: str
    labels_cliente: bool = False
    cdb_explicito: bool = True


def _lineas(texto):
    return texto.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def _valor(crudo):
    """Valor escalar de una propiedad: quita comillas o el comentario final.

    Entre comillas simples, '' es una comilla (YAML); entre comillas dobles,
    \\ y \" son los escapes que escribe el asistente (config_bd._comillas)."""
    v = crudo.strip()
    if v[:1] not in ("'", '"'):
        return re.split(r"\s+#", v, maxsplit=1)[0].strip()
    comilla, letras, i = v[0], [], 1
    while i < len(v):
        if v[i] == comilla:
            if comilla == '"' or v[i + 1:i + 2] != "'":
                break
            i += 1  # '' es una comilla
        elif comilla == '"' and v[i] == "\\" and v[i + 1:i + 2] in ("\\", '"'):
            i += 1
        letras.append(v[i])
        i += 1
    return "".join(letras)


def _sangria(linea):
    return len(linea) - len(linea.lstrip(" "))


def _sangrias(texto):
    """(sangría de las entradas, sangría de sus propiedades) bajo 'databases:'.

    Se toman de la primera entrada y de su primera propiedad: el cliente puede
    usar 2/4, 4/8, 2/6… Por defecto 2 y 4."""
    dentro = False
    entrada = propiedad = None
    for linea in _lineas(texto):
        if _RE_DATABASES.match(linea):
            dentro = True
            continue
        if not dentro or not linea.strip() or linea.lstrip().startswith("#"):
            continue
        if _RE_RAIZ.match(linea):
            break
        n = _sangria(linea)
        if entrada is None:
            entrada = n
        elif n > entrada:
            propiedad = n
            break
    entrada = 2 if entrada is None else entrada
    return entrada, (entrada + 2 if propiedad is None else propiedad)


def _recorrer(texto):
    """Devuelve (índice, tipo, nombre, clave, línea) de cada línea.

    tipo: 'entrada' (cabecera de una BD), 'prop' (propiedad de la BD actual),
    'otra' (cualquier otra línea)."""
    ind_e, ind_p = _sangrias(texto)
    dentro = False
    actual = None
    for i, linea in enumerate(_lineas(texto)):
        if _RE_DATABASES.match(linea):
            dentro = True
            yield i, "otra", None, None, linea
            continue
        if _RE_RAIZ.match(linea):
            dentro = False
            actual = None
        if dentro and linea.strip() and not linea.lstrip().startswith("#"):
            n = _sangria(linea)
            m = _RE_ENTRADA.match(linea[n:])
            if n == ind_e and m:
                actual = m.group(1).strip()
                yield i, "entrada", actual, None, linea
                continue
            m = _RE_PROPIEDAD.match(linea[n:])
            if n == ind_p and m and actual:
                yield i, "prop", actual, m.group(1), linea
                continue
        yield i, "otra", actual if dentro else None, None, linea


def leer_bases(texto):
    """Entradas bajo 'databases:' en el orden del fichero."""
    bases = []
    datos = {}
    for _, tipo, nombre, clave, linea in _recorrer(texto):
        if tipo == "entrada":
            datos[nombre] = {"labels": False}
            bases.append(nombre)
        elif tipo == "prop":
            if clave in CLAVES_PULSE:
                datos[nombre][clave] = _valor(linea.split(":", 1)[1])
            elif clave == "labels":
                datos[nombre]["labels"] = True
    return [
        Base(n,
             datos[n].get("cdb") or n,
             datos[n].get("tipo") or "pdb",
             datos[n].get("codigo_instalacion_erp", ""),
             datos[n]["labels"],
             bool(datos[n].get("cdb")))
        for n in bases
    ]


def validar(bases):
    """Mensajes de error; lista vacía = configuración válida."""
    if not bases:
        return ["no hay bases de datos"]
    errores = []
    raices = {}
    vistos = set()
    for b in bases:
        # Con dos entradas iguales el YAML se queda con una sola (o el exporter
        # no arranca) y las métricas de las dos saldrían con el mismo database
        if b.nombre in vistos:
            errores.append(f"{b.nombre}: nombre repetido; cada base de datos necesita "
                           "un nombre distinto")
            continue
        vistos.add(b.nombre)
        if b.tipo not in TIPOS:
            errores.append(f"{b.nombre}: tipo '{b.tipo}' no válido (pdb|cdb)")
        if b.labels_cliente:
            errores.append(f"{b.nombre}: la clave labels la pone Pulse")
        if b.tipo == "cdb" and not b.cdb_explicito:
            errores.append(f"{b.nombre}: tipo: cdb necesita la clave cdb")
        if b.tipo == "cdb":
            raices[b.cdb] = raices.get(b.cdb, 0) + 1
    for cdb, n in raices.items():
        if n > 1:
            errores.append(f"cdb '{cdb}': más de una entrada tipo: cdb")
    return errores


# ── Variables de entorno admitidas en las credenciales ──────────────────────
# El exporter, el informe Statspack, el texto de las SQL y «Probar conexión»
# expanden ${VAR} y $VAR con el entorno de su proceso. Sin límite, un Admin de
# Grafana podría guardar ${GRAFANA_ADMIN_PASSWORD} como contraseña y mandarla a
# un listener suyo. Solo se admite una lista cerrada:
# - nombres que empiezan por ORACLE_ o PULSE_ (ORACLE_LIBRA_PWD, el del README,
#   y los del spec de entornos compartidos, p. ej. PULSE_DESA_LATEST);
# - los que quien despliega añade en PULSE_VARIABLES_BD (separados por comas o
#   espacios), que el wizard no puede tocar.
# Nunca, aunque estén en PULSE_VARIABLES_BD: GRAFANA_*, PULSE_SECRETO* y los
# nombres que contienen HMAC, SECRETO, TOKEN o ADMIN_PASSWORD.
VARIABLE_LISTA_BD = "PULSE_VARIABLES_BD"
PREFIJOS_VARIABLES_BD = ("ORACLE_", "PULSE_")
_PREFIJOS_PROHIBIDOS = ("GRAFANA_", "PULSE_SECRETO")
_TROZOS_PROHIBIDOS = ("HMAC", "SECRETO", "TOKEN", "ADMIN_PASSWORD")
# Un solo carácter tras $: variables especiales de la shell ($1, $*...). Go las
# busca en el entorno, donde no existen: no son de nadie.
_ESPECIALES = "*#$@!?-0123456789"
_RE_NOMBRE_VARIABLE = re.compile(r"[A-Za-z0-9_]*")


def variables_extra(entorno):
    """Nombres de PULSE_VARIABLES_BD."""
    return {n for n in re.split(r"[\s,]+", entorno.get(VARIABLE_LISTA_BD, "") or "") if n}


def variable_permitida(nombre, entorno):
    """True si la variable puede ir en las credenciales de una BD."""
    mayus = nombre.upper()
    if mayus.startswith(_PREFIJOS_PROHIBIDOS) or any(t in mayus for t in _TROZOS_PROHIBIDOS):
        return False
    if nombre == VARIABLE_LISTA_BD:
        return False
    return nombre.startswith(PREFIJOS_VARIABLES_BD) or nombre in variables_extra(entorno)


def referencias(valor):
    """Variables que expandiría os.Expand de Go en valor ($$ y las especiales
    no cuentan), en orden y sin repetir."""
    nombres, i = [], 0
    while i < len(valor) - 1:
        if valor[i] != "$":
            i += 1
            continue
        resto = valor[i + 1:]
        if resto[0] == "{":
            fin = resto.find("}", 1)
            if fin <= 1:  # «${» sin cerrar o «${}»: Go se come los caracteres
                i += 2
                continue
            nombre, ancho = resto[1:fin], fin + 1
        elif resto[0] in _ESPECIALES:
            nombre, ancho = "", 1
        else:
            nombre = _RE_NOMBRE_VARIABLE.match(resto).group(0)
            ancho = len(nombre)
        if nombre and not (len(nombre) == 1 and nombre in _ESPECIALES) and nombre not in nombres:
            nombres.append(nombre)
        i += 1 + max(ancho, 1)
    return nombres


def variables_no_permitidas(valor, entorno):
    return [n for n in referencias(valor) if not variable_permitida(n, entorno)]


# ${NOMBRE} con un nombre válido; $$ va primero para no confundir $${X} (un '$'
# literal seguido de {X}) con una variable.
_RE_CON_LLAVES = re.compile(r"\$\$|\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def mensaje_variables_no_permitidas(nombres, valores):
    """Error en español con cómo permitir las variables. Las nombra solo si
    todas están escritas como ${NOMBRE} en valores: con $VAR, lo que sigue al
    '$' puede ser parte de la contraseña («Pa$sw0rd» daría «sw0rd»)."""
    con_llaves = {m.group(1) for v in valores for m in _RE_CON_LLAVES.finditer(v) if m.group(1)}
    if all(n in con_llaves for n in nombres):
        cuales = ", ".join("${" + n + "}" for n in nombres)
        inicio = f"La configuración de Oracle usa {cuales}, que no está permitida"
    else:
        inicio = "La configuración de Oracle usa una variable de entorno que no está permitida"
    return (f"{inicio} en las credenciales de una BD. Se admiten las variables que empiezan por "
            f"ORACLE_ o PULSE_ y las que se añadan a {VARIABLE_LISTA_BD} (variable del contenedor, "
            "nombres separados por comas); nunca GRAFANA_*, PULSE_SECRETO* ni nombres con HMAC, "
            "SECRETO, TOKEN o ADMIN_PASSWORD. Renombra la variable en el contenedor o escribe la "
            "contraseña en el wizard. Un '$' que forme parte de la contraseña se escribe '$$' "
            "en el fichero.")


def errores_variables(texto, entorno):
    """Un error por BD de oracle-databases.yaml que use variables no permitidas
    en sus propiedades (el exporter las expandiría todas)."""
    por_bd = {}
    for _, tipo, nombre, _, linea in _recorrer(texto):
        if not nombre or tipo == "entrada" or linea.lstrip().startswith("#"):
            continue
        valor = _valor(linea.split(":", 1)[1]) if tipo == "prop" else re.split(r"\s+#", linea)[0]
        nombres, valores = por_bd.setdefault(nombre, ([], []))
        valores.append(valor)
        for n in variables_no_permitidas(valor, entorno):
            if n not in nombres:
                nombres.append(n)
    return [f"{bd}: {mensaje_variables_no_permitidas(ns, vs)}"
            for bd, (ns, vs) in por_bd.items() if ns]


def _etiquetas(b, ind_e, ind_p):
    codigo = "" if b.tipo == "cdb" else b.codigo
    p = " " * ind_p
    h = " " * (ind_p + (ind_p - ind_e))
    return [
        f"{p}labels:",
        f"{h}cdb: {json.dumps(b.cdb, ensure_ascii=False)}",
        f"{h}libra_codigo_instalacion: {json.dumps(codigo, ensure_ascii=False)}",
    ]


def config_exporter(texto, bases, base_yaml):
    """YAML para el exporter: el del cliente sin claves de Pulse, con labels,
    seguido de la parte fija (base_yaml)."""
    por_nombre = {b.nombre: b for b in bases}
    ind_e, ind_p = _sangrias(texto)
    salida = []
    for _, tipo, nombre, clave, linea in _recorrer(texto):
        if tipo == "prop" and clave in CLAVES_PULSE:
            continue
        salida.append(linea)
        if tipo == "entrada":
            salida.extend(_etiquetas(por_nombre[nombre], ind_e, ind_p))
    return "\n".join(salida).rstrip("\n") + "\n\n" + base_yaml.replace("\r\n", "\n")


CLAVES_CONEXION = ("username", "password", "url")

# Tras la comilla de cierre solo valen espacios y un comentario « #...»
_RE_TRAS_COMILLA = re.compile(r"^(?:[ \t]*|[ \t]+#.*)$")

# Al principio de un valor sin comillas, YAML los lee como ancla, alias,
# etiqueta, bloque o colección: el valor ya no sería el texto escrito
_INDICADORES_YAML = "&*!|>%@`{["


def _escalar_exacto(crudo):
    """(valor, motivo) de un escalar de una línea. Si este lector sencillo no lo
    leería igual que el YAML del exporter, valor vacío y el motivo."""
    v = crudo.strip()
    if v[:1] == "'":
        letras, i = [], 1
        while i < len(v):
            if v[i] == "'":
                if v[i + 1:i + 2] != "'":
                    if not _RE_TRAS_COMILLA.match(v[i + 1:]):
                        return "", "tiene texto después de la comilla de cierre"
                    return "".join(letras), None
                i += 1  # '' es una comilla
            letras.append(v[i])
            i += 1
        return "", "tiene una comilla simple sin cerrar"
    if v[:1] == '"':
        # Solo los escapes que escribe el asistente (\\ y \"); YAML lee otros
        # (\n, \t, \x41...) como caracteres distintos: mejor no conectar
        letras, i = [], 1
        while i < len(v) and v[i] != '"':
            if v[i] == "\\":
                if v[i + 1:i + 2] not in ("\\", '"'):
                    return "", "va entre comillas dobles con un escape distinto de \\\\ o \\\""
                i += 1
            letras.append(v[i])
            i += 1
        if i >= len(v):
            return "", "tiene una comilla doble sin cerrar"
        if not _RE_TRAS_COMILLA.match(v[i + 1:]):
            return "", "tiene texto después de la comilla de cierre"
        return "".join(letras), None
    if v[:1] and v[0] in _INDICADORES_YAML:
        return "", f"empieza por «{v[0]}», que en YAML no es texto"
    return _valor(crudo), None


def conexiones(texto, bases):
    """Conexión de cada entrada para el intermediario del informe Statspack.

    Los valores van tal cual (sin expandir ${VAR}): los expande el intermediario
    con su entorno, igual que el exporter. Una clave ausente queda vacía. Si un
    valor no se leería igual que en el exporter, queda vacío y la entrada lleva
    «error»: mejor no conectar que entrar con otra contraseña y bloquear la cuenta."""
    datos = {b.nombre: dict.fromkeys(CLAVES_CONEXION, "") for b in bases}
    for _, tipo, nombre, clave, linea in _recorrer(texto):
        if tipo == "prop" and clave in CLAVES_CONEXION and nombre in datos:
            valor, motivo = _escalar_exacto(linea.split(":", 1)[1])
            datos[nombre][clave] = valor
            if motivo and "error" not in datos[nombre]:
                datos[nombre]["error"] = (
                    f"Revisa {clave} de «{nombre}» en oracle-databases.yaml: {motivo}. "
                    "Escríbelo entre comillas simples (una comilla dentro se escribe '') "
                    "o en una variable de entorno, ${VARIABLE}.")
    return [{"nombre": b.nombre, "tipo": b.tipo, **datos[b.nombre]} for b in bases]


def lectores(bases):
    """(instancia, pdb): conexiones que leen cada grupo de métricas.

    Instancia: por cada cdb, la entrada tipo: cdb si existe; si no, la primera
    entrada de ese cdb en el orden del fichero. PDB: todas salvo tipo: cdb."""
    con_raiz = {b.cdb for b in bases if b.tipo == "cdb"}
    vistos = set()
    instancia = []
    for b in bases:
        if b.cdb in vistos:
            continue
        if b.cdb in con_raiz and b.tipo != "cdb":
            continue
        vistos.add(b.cdb)
        instancia.append(b.nombre)
    pdb = [b.nombre for b in bases if b.tipo != "cdb"]
    return instancia, pdb


MARCA_INSTANCIA = "# grupo: instancia"


def catalogo(toml, bases):
    """Catálogo con 'databases = [...]' tras cada [[metric]] según su grupo.

    Se omite cuando el grupo incluye todas las conexiones (como hoy)."""
    instancia, pdb = lectores(bases)
    todas = [b.nombre for b in bases]
    salida = []
    anterior = ""
    for linea in _lineas(toml):
        salida.append(linea)
        if linea.strip() == "[[metric]]":
            lista = instancia if anterior.strip() == MARCA_INSTANCIA else pdb
            if sorted(lista) != sorted(todas):
                salida.append("databases = " + json.dumps(lista, ensure_ascii=False))
        anterior = linea
    return "\n".join(salida)


DIR_ALERT = "/data/oracle-exporter/alert"


def destinos_alert(bases):
    """Ficheros alert-<bd>.log que lee Alloy (formato discovery.file).

    Si un cdb tiene entrada tipo: cdb, su fichero ya trae los mensajes de todos
    sus PDB: se lee solo ese. Si no, uno por entrada."""
    con_raiz = {b.cdb for b in bases if b.tipo == "cdb"}
    destinos = []
    for b in bases:
        if b.cdb in con_raiz and b.tipo != "cdb":
            continue
        destinos.append({
            "targets": ["localhost"],
            "labels": {
                "__path__": f"{DIR_ALERT}/alert-{b.nombre}.log",
                "job": "oracle-alert",
                "cdb": b.cdb,
                "libra_codigo_instalacion": "" if b.tipo == "cdb" else b.codigo,
            },
        })
    return destinos


DIR_SQLTEXT = "/data/oracle-exporter/sqltext"


def destinos_sqltext(bases):
    """Ficheros sqltext-<bd>.log del recolector sql_texto.py que lee Alloy.
    Uno por entrada que no sea tipo: cdb (el texto se lee en cada PDB)."""
    return [{
        "targets": ["localhost"],
        "labels": {
            "__path__": f"{DIR_SQLTEXT}/sqltext-{b.nombre}.log",
            "job": "oracle-sqltext",
            "cdb": b.cdb,
            "libra_codigo_instalacion": b.codigo,
            "database": b.nombre,
        },
    } for b in bases if b.tipo != "cdb"]


def escribir_sin_enlaces(ruta, datos, modo=0o644):
    """Escribe datos en ruta sin seguir enlaces simbólicos.

    Quien escribe (root en pulse-config y en el entrypoint) lo hace en
    directorios de telemetry: un enlace plantado allí no debe redirigir la
    escritura a otro fichero. Se escribe en un temporal de nombre aleatorio
    creado en exclusiva (mkstemp) y se mueve con os.replace, que sustituye el
    enlace en lugar de escribir en su destino."""
    directorio = os.path.dirname(os.path.abspath(ruta))
    if os.name == "nt":
        # sin dir_fd en Windows (solo desarrollo): comprobación simple
        if os.path.islink(directorio):
            raise OSError(f"{directorio} es un enlace simbólico: no se escribe en él")
        fd, tmp = tempfile.mkstemp(dir=directorio, prefix="." + os.path.basename(ruta) + ".")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(datos)
            os.replace(tmp, ruta)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.remove(tmp)
            raise
        return
    # Todo relativo al descriptor del directorio: si telemetry cambia después el
    # directorio por un enlace, la escritura sigue en el directorio que se abrió.
    dfd = _abrir_directorio(directorio)
    base = os.path.basename(ruta)
    try:
        while True:
            tmp = f".{base}.{secrets.token_hex(8)}"
            try:
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=dfd)
                break
            except FileExistsError:
                continue
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(datos)
                # sobre el descriptor: el nombre del temporal se puede cambiar por otro
                os.fchmod(f.fileno(), modo)
            os.replace(tmp, base, src_dir_fd=dfd, dst_dir_fd=dfd)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.remove(tmp, dir_fd=dfd)
            raise
    finally:
        os.close(dfd)


def _abrir_directorio(directorio):
    """Descriptor del directorio sin seguir un enlace en su último componente,
    que es el que telemetry puede cambiar (/data/oracle-exporter dentro de
    /data; /data cuelga de /, que es de root)."""
    try:
        return os.open(directorio, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as e:
        if e.errno in (errno.ELOOP, errno.ENOTDIR) and os.path.islink(directorio):
            raise OSError(errno.ELOOP, f"{directorio} es un enlace simbólico: no se usa") from None
        raise


def _no_es_normal(ruta):
    """Un FIFO, socket o dispositivo se trata como si no hubiera fichero (leer un
    FIFO dejaría colgado el arranque y pulse-config)."""
    print(f"[oracle] AVISO: {ruta} no es un fichero normal; se ignora.", file=sys.stderr)
    return FileNotFoundError(errno.ENOENT, f"{ruta} no es un fichero normal")


def leer_sin_enlaces(ruta):
    """Contenido de ruta sin seguir enlaces ni en el fichero ni en su directorio.
    Un enlace da OSError con errno ELOOP; si no existe o no es un fichero
    normal, FileNotFoundError."""
    directorio = os.path.dirname(os.path.abspath(ruta))
    if os.name == "nt":
        if os.path.islink(directorio) or os.path.islink(ruta):
            raise OSError(errno.ELOOP, f"{ruta} es un enlace simbólico: no se lee")
        if os.path.exists(ruta) and not os.path.isfile(ruta):
            raise _no_es_normal(ruta)
        with open(ruta, "rb") as f:
            return f.read()
    dfd = _abrir_directorio(directorio)
    try:
        # O_NONBLOCK: abrir un FIFO sin escritor no se queda esperando
        fd = os.open(os.path.basename(ruta), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                     dir_fd=dfd)
    except OSError as e:
        if e.errno == errno.ELOOP:
            raise OSError(errno.ELOOP, f"{ruta} es un enlace simbólico: no se lee") from None
        raise
    finally:
        os.close(dfd)
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise _no_es_normal(ruta)
        return f.read()


def _escribir(ruta, texto, privado=False):
    escribir_sin_enlaces(ruta, texto.encode("utf-8"), 0o600 if privado else 0o644)


def main(argv):
    """generar_config_oracle.py <databases.yaml> <base.yaml> <metrics.toml>
    <dir_salida> <alert_targets.json> [<sqltext_targets.json>]. 0 = generado;
    2 = configuración no válida (no se escribe nada); 1 = error de lectura o
    escritura."""
    if len(argv) not in (5, 6):
        print("[oracle] uso: generar_config_oracle.py <databases.yaml> <base.yaml>"
              " <metrics.toml> <dir_salida> <alert_targets.json> [<sqltext_targets.json>]",
              file=sys.stderr)
        return 1
    ruta_dbs, ruta_base, ruta_toml, dir_salida, ruta_alert = argv[:5]
    ruta_sqltext = argv[5] if len(argv) == 6 else None
    try:
        # utf-8-sig: admite el BOM que añaden algunos editores de Windows
        # sin seguir enlaces: corre como root desde pulse-config
        texto = leer_sin_enlaces(ruta_dbs).decode("utf-8-sig")
        with open(ruta_base, encoding="utf-8") as f:
            base_yaml = f.read()
        with open(ruta_toml, encoding="utf-8") as f:
            toml = f.read()
    except (OSError, UnicodeDecodeError) as e:
        print(f"[oracle] {e}", file=sys.stderr)
        return 1
    bases = leer_bases(texto)
    # Variables no permitidas: ninguna BD se configura (como cualquier otro
    # error de validación) y el motivo queda en el log del arranque o del wizard
    errores = validar(bases) + errores_variables(texto, os.environ)
    if errores:
        for e in errores:
            print(f"[oracle] {e}", file=sys.stderr)
        return 2
    salida_toml = dir_salida.replace("\\", "/").rstrip("/") + "/oracle-metrics.toml"
    base_yaml = re.sub(r"(?m)^(\s*default:).*$", r"\g<1> " + salida_toml,
                       base_yaml.replace("\r\n", "\n"), count=1)
    try:
        os.makedirs(dir_salida, exist_ok=True)
        _escribir(os.path.join(dir_salida, "oracle-metrics.toml"), catalogo(toml, bases))
        _escribir(os.path.join(dir_salida, "config.yaml"),
                  config_exporter(texto, bases, base_yaml), privado=True)
        _escribir(os.path.join(dir_salida, "conexiones.json"),
                  json.dumps(conexiones(texto, bases), ensure_ascii=False, indent=2),
                  privado=True)
        _escribir(ruta_alert, json.dumps(destinos_alert(bases), ensure_ascii=False, indent=2))
        if ruta_sqltext:
            _escribir(ruta_sqltext,
                      json.dumps(destinos_sqltext(bases), ensure_ascii=False, indent=2))
    except OSError as e:
        print(f"[oracle] {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
