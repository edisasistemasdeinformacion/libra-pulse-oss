#!/usr/bin/env python3
"""Sondas de disponibilidad de Pulse: lee los destinos de la instalación y
genera la configuración del blackbox exporter de Alloy.

Los destinos llegan por la variable de entorno PULSE_SONDAS (parámetro de
GAL_TELEMETRY en GALUPDATE, como GRAFANA_ADMIN_USER) y por el fichero
/data/sondas/sondas.conf. Se suman los dos. Una sonda por línea (en el fichero)
o separadas por punto y coma (en la variable, que es de una sola línea):

    nombre | tipo | destino | código esperado | timeout

- nombre:  letras, números, punto, guion o guion bajo (máx. 64). Único.
- tipo:    http, http-inseguro (HTTPS sin validar el certificado: autofirmados)
           o tcp.
- destino: URL http(s):// para http; host:puerto para tcp.
- código:  solo http. Uno o varios separados por comas (200,302). Vacío = 200.
           Con un 3xx esperado no se siguen las redirecciones.
- timeout: segundos, con o sin «s» (5 o 5s). Vacío = 5. De 1 a 10 (límite del
           blackbox exporter de Alloy).

Las líneas vacías y lo que sigue a # se ignoran. Un ; o un # que formen parte
del destino (https://h/app;jsessionid=x, https://h/#/inicio) se escriben con
barra delante: \\; y \\#. Si un corte sin escapar deja campos fuera, se avisa.
Una sonda mal escrita se descarta con un aviso en el log y el resto sigue.
Sin destinos se generan una lista vacía y un módulo de reserva: Alloy no
sondea nada y no da errores.

Uso: generar_sondas.py <fichero_conf> <salida_blackbox.yml> <salida_targets.json>
Siempre termina con 0 salvo que no pueda escribir las salidas.
"""
import ipaddress
import json
import os
import re
import sys
from urllib.parse import urlsplit

VARIABLE = "PULSE_SONDAS"
MAX_SONDAS = 100
TIMEOUT_DEFECTO = 5
TIMEOUT_MAX = 10
TIPOS = ("http", "http-inseguro", "tcp")
RE_NOMBRE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
RE_HOST = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9-]{0,62}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,62}[A-Za-z0-9])?)*$")
RE_TIMEOUT = re.compile(r"^(\d+)s?$")
# Módulo que siempre existe: el blackbox exporter no admite una config sin módulos.
MODULO_RESERVA = "pulse_reserva"


class ErrorSonda(ValueError):
    pass


def _aviso(texto):
    print(f"[sondas] AVISO: {texto}", file=sys.stderr)


def _host_valido(host):
    if not host:
        return False
    try:
        ipaddress.ip_address(host.strip("[]"))
        return True
    except ValueError:
        return bool(RE_HOST.match(host))


def _codigos(texto):
    if not texto:
        return [200]
    codigos = []
    for parte in texto.split(","):
        parte = parte.strip()
        if not parte.isdigit() or not 100 <= int(parte) <= 599:
            raise ErrorSonda(f"código HTTP no válido «{parte}» (de 100 a 599)")
        if int(parte) not in codigos:
            codigos.append(int(parte))
    return codigos


def _timeout(texto):
    if not texto:
        return TIMEOUT_DEFECTO
    m = RE_TIMEOUT.match(texto)
    if not m or not 1 <= int(m.group(1)) <= TIMEOUT_MAX:
        raise ErrorSonda(f"timeout no válido «{texto}» (segundos, de 1 a {TIMEOUT_MAX})")
    return int(m.group(1))


def _destino_http(destino):
    partes = urlsplit(destino)
    if partes.scheme not in ("http", "https"):
        raise ErrorSonda(f"la URL debe empezar por http:// o https:// («{destino}»)")
    if partes.username or partes.password:
        # Quedaría en las etiquetas de las métricas, visibles para todos
        raise ErrorSonda("la URL no puede llevar usuario ni contraseña")
    try:
        puerto = partes.port
    except ValueError:
        raise ErrorSonda(f"puerto no válido en «{destino}»") from None
    if not _host_valido(partes.hostname or "") or puerto == 0:
        raise ErrorSonda(f"host no válido en «{destino}»")
    return destino


def _destino_tcp(destino):
    host, sep, puerto = destino.rpartition(":")
    if not sep or not puerto.isdigit() or not 1 <= int(puerto) <= 65535:
        raise ErrorSonda(f"el destino TCP debe ser host:puerto («{destino}»)")
    if not _host_valido(host):
        raise ErrorSonda(f"host no válido en «{destino}»")
    return destino


def parsear_sonda(texto):
    """Convierte «nombre|tipo|destino|código|timeout» en un dict. ErrorSonda si no vale."""
    campos = [c.strip() for c in texto.split("|")]
    if len(campos) < 3 or len(campos) > 5:
        raise ErrorSonda("formato: nombre|tipo|destino|código|timeout (los dos últimos opcionales)")
    campos += [""] * (5 - len(campos))
    nombre, tipo, destino, codigo, timeout = campos
    if not RE_NOMBRE.match(nombre):
        raise ErrorSonda(f"nombre no válido «{nombre}» (letras, números, . - _; máx. 64)")
    tipo = tipo.lower()
    if tipo not in TIPOS:
        raise ErrorSonda(f"tipo no válido «{tipo}» (http, http-inseguro o tcp)")
    if not destino:
        raise ErrorSonda("falta el destino")
    sonda = {"nombre": nombre, "tipo": tipo, "timeout": _timeout(timeout)}
    if tipo == "tcp":
        if codigo:
            raise ErrorSonda("una sonda tcp no lleva código esperado")
        sonda["destino"] = _destino_tcp(destino)
    else:
        sonda["destino"] = _destino_http(destino)
        sonda["codigos"] = _codigos(codigo)
    return sonda


def _partir(texto, separador):
    """Trozos de texto separados por 'separador' cuando no lleva barra delante.
    Los escapes \\; y \\# se dejan tal cual (los quita _desescapar)."""
    trozos, actual, i = [], [], 0
    while i < len(texto):
        if texto[i] == "\\" and texto[i + 1:i + 2] in (";", "#"):
            actual.append(texto[i:i + 2])
            i += 2
            continue
        if texto[i] == separador:
            trozos.append("".join(actual))
            actual = []
        else:
            actual.append(texto[i])
        i += 1
    trozos.append("".join(actual))
    return trozos


def _desescapar(texto):
    return texto.replace("\\;", ";").replace("\\#", "#")


def _sin_comentario(texto, origen, aviso):
    """Lo que hay antes del primer # sin escapar. Avisa si el comentario parece
    parte de la sonda: lleva campos (|) o el # va pegado al texto (un # sin
    escapar dentro de la url la corta)."""
    trozos = _partir(texto, "#")
    contenido = trozos[0]
    if len(trozos) > 1 and contenido.strip():
        comentario = "#".join(trozos[1:])
        if "|" in comentario or not contenido[-1].isspace():
            aviso(f"{origen}: lo que sigue a # se toma como comentario y deja fuera parte "
                  "de la sonda. Si el # es del destino, escríbelo \\#.")
    return contenido


def entradas(texto_variable, texto_fichero, aviso=_aviso):
    """(origen, texto) de cada sonda escrita, en orden: primero la variable."""
    anterior = None
    for i, trozo in enumerate(_partir(texto_variable or "", ";"), 1):
        origen = f"{VARIABLE} (sonda {i})"
        trozo = _sin_comentario(trozo, origen, aviso).strip()
        if trozo and anterior is not None and trozo.count("|") < 2:
            # sin nombre|tipo|destino: lo normal es un ; del destino de la anterior
            aviso(f"{origen}: no tiene la forma nombre|tipo|destino. Si el ; anterior es "
                  f"parte del destino de la sonda {anterior}, escríbelo \\; (se ha cortado ahí).")
        if trozo:
            anterior = i
            yield origen, _desescapar(trozo)
    for n, linea in enumerate((texto_fichero or "").splitlines(), 1):
        origen = f"línea {n}"
        linea = _sin_comentario(linea, origen, aviso).strip()
        if linea:
            yield origen, _desescapar(linea)


def cargar(texto_variable, texto_fichero, aviso=_aviso):
    """Sondas válidas; las que no valen se avisan y se descartan."""
    sondas, vistos = [], set()
    for origen, texto in entradas(texto_variable, texto_fichero, aviso):
        try:
            sonda = parsear_sonda(texto)
        except ErrorSonda as e:
            aviso(f"{origen}: {e}. Se descarta.")
            continue
        if sonda["nombre"].lower() in vistos:
            aviso(f"{origen}: el nombre «{sonda['nombre']}» está repetido. Se descarta.")
            continue
        if len(sondas) >= MAX_SONDAS:
            aviso(f"{origen}: más de {MAX_SONDAS} sondas. Se descartan las siguientes.")
            break
        vistos.add(sonda["nombre"].lower())
        sondas.append(sonda)
    return sondas


def _modulo(sonda):
    timeout = f"{sonda['timeout']}s"
    if sonda["tipo"] == "tcp":
        return {"prober": "tcp", "timeout": timeout,
                "tcp": {"preferred_ip_protocol": "ip4", "ip_protocol_fallback": True}}
    http = {
        "method": "GET",
        "valid_status_codes": sonda["codigos"],
        "preferred_ip_protocol": "ip4",
        "ip_protocol_fallback": True,
        # Con un 3xx esperado hay que ver la redirección, no seguirla
        "follow_redirects": not any(300 <= c < 400 for c in sonda["codigos"]),
    }
    if sonda["tipo"] == "http-inseguro":
        http["tls_config"] = {"insecure_skip_verify": True}
    return {"prober": "http", "timeout": timeout, "http": http}


def config_blackbox(sondas):
    """Config del blackbox exporter: un módulo por sonda (cada una con su timeout y códigos)."""
    modulos = {MODULO_RESERVA: {"prober": "tcp", "timeout": f"{TIMEOUT_DEFECTO}s"}}
    for s in sondas:
        modulos[f"sonda_{s['nombre']}"] = _modulo(s)
    return {"modules": modulos}


def targets(sondas):
    """Lista para el argumento targets de prometheus.exporter.blackbox."""
    return [{"name": s["nombre"], "address": s["destino"], "module": f"sonda_{s['nombre']}",
             "sonda": s["nombre"], "tipo_sonda": s["tipo"]} for s in sondas]


def _escribir(ruta, texto):
    tmp = f"{ruta}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(texto)
    os.replace(tmp, ruta)


def _leer_fichero(ruta):
    if not os.path.exists(ruta):
        return ""
    if not os.path.isfile(ruta):
        _aviso(f"{ruta} no es un fichero. Se ignora.")
        return ""
    try:
        with open(ruta, encoding="utf-8-sig") as f:
            return f.read()
    except (OSError, UnicodeDecodeError) as e:
        _aviso(f"no se pudo leer {ruta} ({e}). Se ignora.")
        return ""


def main(argv):
    if len(argv) != 4:
        print(__doc__, file=sys.stderr)
        return 2
    fichero, salida_yml, salida_json = argv[1:]
    sondas = cargar(os.environ.get(VARIABLE, ""), _leer_fichero(fichero))
    # JSON es YAML válido: no hace falta PyYAML en la imagen
    _escribir(salida_yml, json.dumps(config_blackbox(sondas), indent=2) + "\n")
    _escribir(salida_json, json.dumps(targets(sondas), indent=2) + "\n")
    if sondas:
        print(f"[sondas] {len(sondas)} sonda(s): " + ", ".join(f"{s['nombre']} ({s['tipo']})" for s in sondas))
    else:
        print("[sondas] Sin destinos: no se sondea nada.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
