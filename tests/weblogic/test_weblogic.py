# Tests estáticos del kit de Pulse para los servidores WebLogic de LIBRA
# (configs/alloy/weblogic) y de su dashboard «Forms y Reports».
# Ejecutar desde la raíz del repo:  python -m pytest tests/weblogic -q
import json
import os
import re
import shutil
import subprocess
import time

import pytest
import yaml

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
KIT = os.path.join(RAIZ, "configs", "alloy", "weblogic")
DASHBOARD = os.path.join(RAIZ, "configs", "grafana", "provisioning", "dashboards-weblogic",
                         "weblogic-forms-reports.json")
WIKI = os.path.join(RAIZ, "wiki", "09-conectar-forms-reports.md")
FICHEROS_KIT = ["config.alloy", "alloy.env", "alloy-weblogic.conf", "pulse-frmweb.sh",
                "pulse-frmweb.service", "pulse-frmweb.timer"]

# Etiquetas de Loki permitidas: solo las de pocos valores.
ETIQUETAS_LOKI = {"job", "host", "libra_codigo_instalacion", "componente", "servidor", "nivel"}


def _leer(ruta):
    with open(ruta, encoding="utf-8") as f:
        return f.read().replace("\r\n", "\n")


@pytest.fixture(scope="module")
def alloy():
    return _leer(os.path.join(KIT, "config.alloy"))


def _bloques(texto, cabecera):
    """Cuerpos de los bloques 'cabecera { … }' (con llaves anidadas)."""
    cuerpos = []
    for m in re.finditer(re.escape(cabecera) + r"\s*\{", texto):
        nivel, i = 1, m.end()
        while nivel:
            nivel += {"{": 1, "}": -1}.get(texto[i], 0)
            i += 1
        cuerpos.append(texto[m.end():i - 1])
    return cuerpos


def _claves_values(bloque):
    """Claves de 'values = { a = "", b = "" }'."""
    m = re.search(r"values\s*=\s*\{([^}]*)\}", bloque)
    return set(re.findall(r"(\w+)\s*=", m.group(1))) if m else set()


def test_ficheros_del_kit_existen():
    for f in FICHEROS_KIT:
        assert os.path.isfile(os.path.join(KIT, f)), f


def test_el_kit_no_va_en_la_imagen():
    # Es para los servidores WebLogic: el Dockerfile solo copia el config.alloy de Pulse
    for dockerfile in ("Dockerfile", os.path.join("tests", "e2e", "Dockerfile.e2e")):
        assert "alloy/weblogic" not in _leer(os.path.join(RAIZ, dockerfile))


# ── Procesos ────────────────────────────────────────────────────────────────

def test_procesos_sin_pid_en_las_etiquetas(alloy):
    assert "{{.PID}}" not in alloy
    assert "{{.StartTime}}" not in alloy


def test_procesos_agrupados_por_frmweb_reports_y_servidor_weblogic(alloy):
    (cuerpo,) = _bloques(alloy, 'prometheus.exporter.process "weblogic"')
    nombres = re.findall(r'name\s*=\s*"([^"]+)"', cuerpo)
    assert nombres == ["frmweb", "rwEng", "rwserver", "{{.Matches.servidor}}", "weblogic_otro",
                       "NodeManager"]
    assert 'comm = ["frmweb"]' in cuerpo
    assert "oracle\\\\.reports\\\\.engine\\\\.RWEngine" in cuerpo
    assert "-Dweblogic\\\\.Name=(?P<servidor>AdminServer|WLS_FORMS[0-9]?|WLS_REPORTS[0-9]?)" in cuerpo
    # Grupos vacíos fuera: un nombre que deja de verse no se queda enviando ceros
    assert re.search(r"remove_empty_groups\s*=\s*true", cuerpo)
    # Los frmweb son hijos del java de WLS_FORMS; los hilos de java no son grupos
    assert re.search(r"track_children\s*=\s*false", cuerpo)
    assert re.search(r"track_threads\s*=\s*false", cuerpo)


def _regex_servidor(alloy):
    (cuerpo,) = _bloques(alloy, 'prometheus.exporter.process "weblogic"')
    m = re.search(r'name\s*=\s*"\{\{\.Matches\.servidor\}\}"\s*cmdline\s*=\s*\["([^"]+)"\]', cuerpo)
    # Python y RE2 (Go) entienden igual esta regex; en Alloy va con \\ escapada
    return re.compile(m.group(1).replace("\\\\", "\\"))


@pytest.mark.parametrize("nombre,grupo", [
    ("WLS_FORMS", "WLS_FORMS"), ("WLS_REPORTS", "WLS_REPORTS"), ("AdminServer", "AdminServer"),
    ("WLS_FORMS2", "WLS_FORMS2"), ("WLS_REPORTS1", "WLS_REPORTS1"),
    # Cualquier otro nombre no crea grupo propio: cae en weblogic_otro
    ("WLS_FORMS12", None), ("WLS_FORMSx", None), ("aleatorio_8f3a", None), ("AdminServer.", None),
])
def test_regex_del_servidor_weblogic_lista_cerrada(alloy, nombre, grupo):
    linea = ("/usr/java/jdk-21/bin/java -server -Djava.security.egd=file:/dev/./urandom "
             f"-Dweblogic.Name={nombre} -Djava.security.policy=x weblogic.Server")
    m = _regex_servidor(alloy).search(linea)
    assert (m.group("servidor") if m else None) == grupo
    # Al final de la línea también vale
    m = _regex_servidor(alloy).search(f"java -Dweblogic.Name={nombre}")
    assert (m.group("servidor") if m else None) == grupo


def test_procesos_sin_descriptores_ni_ptrace(alloy):
    # open_filedesc necesitaría CAP_SYS_PTRACE para los procesos de oracle
    assert "open_filedesc" not in alloy


def test_metricas_enviadas_por_otlp_al_4318(alloy):
    assert 'endpoint = sys.env("PULSE_OTLP_URL")' in alloy
    assert 'url = sys.env("PULSE_LOKI_URL")' in alloy
    env = _leer(os.path.join(KIT, "alloy.env"))
    assert re.search(r"^PULSE_OTLP_URL=http://\S+:<puerto 4318 externo>$", env, re.M)
    assert re.search(r"^PULSE_LOKI_URL=http://\S+:<puerto 3100 externo>/loki/api/v1/push$", env, re.M)


def test_variables_de_entorno_documentadas(alloy):
    env = _leer(os.path.join(KIT, "alloy.env"))
    usadas = set(re.findall(r'sys\.env\("(\w+)"\)', alloy))
    definidas = set(re.findall(r"^(\w+)=", env, re.M))
    # PULSE_FRMWEB_DIR va en /etc/default/pulse-frmweb, que leen Alloy y el script
    assert usadas == definidas | {"PULSE_FRMWEB_DIR"}
    assert "PULSE_FRMWEB_DIR" not in definidas


def test_directorio_del_frmweb_en_un_solo_sitio(alloy):
    # Si Alloy y el script leyeran la ruta de sitios distintos, uno escribiría y
    # el otro leería en directorios diferentes
    comun = "EnvironmentFile=-/etc/default/pulse-frmweb"
    assert re.search(rf"^{comun}$", _leer(os.path.join(KIT, "alloy-weblogic.conf")), re.M)
    assert re.search(rf"^{comun}$", _leer(os.path.join(KIT, "pulse-frmweb.service")), re.M)
    assert 'DIR_LOG="${PULSE_FRMWEB_DIR:-/var/log/pulse-frmweb}"' in _codigo_script()
    assert 'coalesce(sys.env("PULSE_FRMWEB_DIR"), "/var/log/pulse-frmweb") + "/frmweb-*.log"' in alloy
    assert "PULSE_FRMWEB_LOG" not in alloy + _codigo_script()


# ── Loki: etiquetas acotadas ────────────────────────────────────────────────

def test_etiquetas_de_loki_acotadas(alloy):
    etiquetas = set()
    for bloque in _bloques(alloy, "stage.labels") + _bloques(alloy, "stage.static_labels"):
        etiquetas |= _claves_values(bloque)
    # Etiquetas fijas de los path_targets (las que no empiezan por __)
    for m in re.finditer(r"path_targets\s*=\s*\[", alloy):
        nivel, i = 1, m.end()
        while nivel:
            nivel += {"[": 1, "]": -1}.get(alloy[i], 0)
            i += 1
        cuerpo = alloy[m.end():i - 1]
        etiquetas |= {k for k in re.findall(r"^\s+(\w+)\s+=", cuerpo, re.M) if not k.startswith("__")}
    assert etiquetas, "no se encontraron etiquetas"
    assert etiquetas <= ETIQUETAS_LOKI, etiquetas - ETIQUETAS_LOKI


def test_pid_codigo_y_fichero_son_structured_metadata(alloy):
    metadatos = set()
    for bloque in _bloques(alloy, "stage.structured_metadata"):
        metadatos |= _claves_values(bloque)
    assert {"pid", "codigo", "fichero"} <= metadatos
    # filename lo pone loki.source.file como etiqueta: se quita
    assert alloy.count('values = ["filename"]') == 2


def test_no_se_leen_access_log_ni_trazas_binarias(alloy):
    assert "access.log" in re.search(r"__path_exclude__\s*=\s*([^\n]+)", alloy).group(1)
    assert ".trc" not in "".join(re.findall(r"__path__\s*=\s*([^\n]+)", alloy))


def test_rutas_de_logs_de_forms_y_reports(alloy):
    rutas = "".join(re.findall(r"__path__\s*=\s*([^\n]+)", alloy))
    for ruta in ("/servers/*/logs/*.{log,out}", "/servers/*/logs/formsapp-diagnostic.log",
                 "/system_components/FORMS/*/trace/frmweb_dump_*", "/servers/*/logs/{reports/*.log"):
        assert ruta in rutas, ruta


def test_regex_de_nivel(alloy):
    expr = re.search(r"expression = `(\^\(\?:####\)\?<[^`]+)`", alloy).group(1)
    casos = {
        "####<Nov 17, 2026, 12:26:32,127 PM CET> <Error> <WebLogicServer> <h> <WLS_FORMS>": ("Error", None),
        "<Apr 5, 2026 9:19:44 PM CEST> <INFO> <NodeManager> <Starting>": ("INFO", None),
        "[2026-04-05T21:20:15.560+02:00] [WLS_FORMS] [NOTIFICATION] [FRM-93100] [x]": (None, "NOTIFICATION"),
        "[2026-04-05T21:20:15.564+02:00] [WLS_FORMS] [TRACE:32] [FRM-94433] [x]": (None, "TRACE"),
        "[2026-12-16T15:43:10.071+01:00] [reports] [INCIDENT_ERROR] [] [oracle.reports]": (None, "INCIDENT_ERROR"),
    }
    for linea, (wl, odl) in casos.items():
        m = re.search(expr, linea)
        assert m and (m.group("nivel_wl"), m.group("nivel_odl")) == (wl, odl), linea


def test_regex_de_codigo(alloy):
    expr = re.search(r"expression = `(\\b\(\?P<cod_tipo>[^`]+)`", alloy).group(1)
    casos = {
        "FRM-93652: The runtime process has terminated": ("FRM", "93652"),
        "REP-1401: 'cf_total': Fatal PL/SQL error": ("REP", "1401"),
        "ORA-1653 unable to extend": ("ORA", "1653"),
        "<BEA-000383> <A critical service failed>": ("BEA", "000383"),
    }
    for linea, esperado in casos.items():
        m = re.search(expr, linea)
        assert m and (m.group("cod_tipo"), m.group("cod_raw")) == esperado, linea
    assert not re.search(expr, "XFRM-1234 PREFRM-93652")


# ── Credenciales ────────────────────────────────────────────────────────────

def _enmascarar(alloy, texto):
    """Aplica los stage.replace de loki.process "weblogic" como Alloy: sustituye
    los grupos capturados por el valor de replace."""
    (cuerpo,) = _bloques(alloy, 'loki.process "weblogic"')
    for bloque in _bloques(cuerpo, "stage.replace"):
        expr = re.search(r"expression = `([^`]+)`", bloque).group(1)
        reemplazo = re.search(r'replace\s*=\s*"([^"]*)"', bloque).group(1)

        def sustituir(m):
            s, base = m.group(0), m.start()
            for g in range(len(m.groups()), 0, -1):
                if m.group(g) is not None:
                    s = s[:m.start(g) - base] + reemplazo + s[m.end(g) - base:]
            return s
        texto = re.sub(expr, sustituir, texto)
    return texto


@pytest.mark.parametrize("entrada,esperado", [
    ("FRM-93652 userid=libra/SecretoForms@LIBRA", "FRM-93652 userid=libra/***@LIBRA"),
    ("rwservlet?report=x.rdf&userid=scott/tiger@orcl&destype=cache",
     "rwservlet?report=x.rdf&userid=scott/***@orcl&destype=cache"),
    ("connect=libra/clave", "connect=libra/***"),
    ("password=OtraClave y pwd: x1", "password=*** y pwd: ***"),
    ('"client_secret":"abc"', '"client_secret":***'),
    ("Authorization: Basic dXN1YXJpbzpjbGF2ZQ==", "Authorization: Basic ***"),
    ("Bearer abcdefghijklmnop", "Bearer ***"),
    ("token glsa_AbC123_dEf", "token glsa_***"),
    ("Initializing the Forms Servlet. config=libra", "Initializing the Forms Servlet. config=libra"),
])
def test_credenciales_tapadas(alloy, entrada, esperado):
    assert _enmascarar(alloy, entrada) == esperado


def test_mismos_patrones_que_el_alloy_de_pulse(alloy):
    # Basic/Bearer y glsa_: los de los pipelines de ficheros del Alloy de Pulse
    pulse = _leer(os.path.join(RAIZ, "configs", "alloy", "config.alloy"))
    for patron in (r'(?i)\\b(?:Basic|Bearer)\\s+([A-Za-z0-9+/=._~-]{8,})', r"glsa_([A-Za-z0-9_]+)"):
        assert patron in pulse
    assert "(?i)\\b(?:Basic|Bearer)\\s+([A-Za-z0-9+/=._~-]{8,})" in alloy
    assert "glsa_([A-Za-z0-9_]+)" in alloy


# ── Detalle por PID ─────────────────────────────────────────────────────────

def test_frmweb_pid_como_metadato_no_etiqueta(alloy):
    (cuerpo,) = _bloques(alloy, 'loki.process "frmweb"')
    assert _claves_values(_bloques(cuerpo, "stage.structured_metadata")[0]) == {"pid"}
    assert "stage.labels" not in cuerpo


def test_script_frmweb_no_lee_entorno_ni_usa_lsof():
    script = _leer(os.path.join(KIT, "pulse-frmweb.sh"))
    assert script.startswith("#!/bin/bash\n")
    codigo = "\n".join(l for l in script.split("\n") if not l.lstrip().startswith("#"))
    assert "environ" not in codigo
    assert "lsof" not in codigo


def _codigo_script():
    script = _leer(os.path.join(KIT, "pulse-frmweb.sh"))
    return "\n".join(l for l in script.split("\n") if not l.lstrip().startswith("#"))


def test_script_frmweb_un_find_por_proceso_sin_readlink():
    # Un readlink por descriptor eran 22.000 procesos con 25 frmweb (2 min 20 s)
    codigo = _codigo_script()
    assert "readlink" not in codigo
    assert "find \"$dir/fd\" -mindepth 1 -maxdepth 1 -type l -printf '%l\\n'" in codigo
    # Nada de awk ni cat por proceso: la aritmética y la lectura van en bash
    assert "awk" not in codigo
    assert "$(cat " not in codigo


def test_script_frmweb_lee_fmx_de_maps():
    # Forms 14 mapea los .fmx en memoria y no los deja abiertos como descriptor
    assert '< "$dir/maps"' in _codigo_script()


def test_script_frmweb_no_depende_del_grupo():
    codigo = _codigo_script()
    for grupo in ("oinstall", "chgrp", "chown", "sg "):
        assert grupo not in codigo, grupo


@pytest.mark.parametrize("webfile,config,ip", [
    ("HTTP-0,0,1,default,10.9.8.7", "default", "10.9.8.7"),
    ("HTTP-0,desaentorno_saa", "desaentorno_saa", ""),
    ("HTTP-0,0,1,libra,fe80::1", "libra", "fe80::1"),
    ("HTTP-0,0,1,libra,::ffff:10.1.2.3", "libra", "::ffff:10.1.2.3"),
    ("HTTP-0,0,1,libra,300.1.2.3", "300.1.2.3", ""),
    ("HTTP-0,10.9.8.7", "", "10.9.8.7"),
    ("HTTP-0", "", ""),
])
def test_script_frmweb_config_forms_e_ip(webfile, config, ip):
    # Ejecuta el trozo de webfile= del script con bash (si hay bash en la máquina)
    bash = shutil.which("bash")
    if not bash:
        pytest.skip("sin bash")
    script = _leer(os.path.join(KIT, "pulse-frmweb.sh"))
    es_ip = re.search(r"^es_ip\(\) \{.*?^\}$", script, re.M | re.S).group(0)
    bloque = re.search(r"^    config_forms=\"\"; ip_cliente=\"\"\n.*?^    done 2>/dev/null < \"\$dir/cmdline\"$",
                       script, re.M | re.S).group(0)
    prueba = (es_ip + "\ndir=/tmp/pulse-sin-uso\n"
              + bloque.replace('< "$dir/cmdline"', "< <(printf 'frmweb\\0server\\0webfile=%s\\0' \"$1\")")
              + '\nprintf "%s|%s" "$config_forms" "$ip_cliente"\n')
    r = subprocess.run([bash, "-c", prueba, "prueba", webfile], capture_output=True)
    assert r.stdout.decode() == f"{config}|{ip}", r.stderr.decode()


# ── pulse-frmweb.sh entero contra un /proc simulado (PULSE_PROC) ──────────
# El directorio de salida y .estado son del usuario de Forms. Lo que haya en
# .estado acaba en $(( )): sin validar, «AHORA[$(orden)]» ejecutaba la orden.

PID_SIM, INICIO_SIM = 5000, 123400


def _ruta(p):
    # Git Bash en Windows entiende C:/…; en Linux no cambia nada
    return str(p).replace("\\", "/")


def _proc_simulado(raiz):
    proc = raiz / "proc"
    d = proc / str(PID_SIM)
    (proc / "net").mkdir(parents=True)
    d.mkdir()
    (proc / "stat").write_bytes(b"cpu  1 2 3 4\nbtime 1765000000\n")
    (d / "comm").write_bytes(b"frmweb\n")
    campos = ["S"] + ["0"] * 49
    campos[11], campos[12], campos[19] = "15000", "5000", str(INICIO_SIM)
    (d / "stat").write_bytes(f"{PID_SIM} (frmweb) {' '.join(campos)}\n".encode())
    (d / "status").write_bytes(b"Name:\tfrmweb\nUid:\t1000\t1000\t1000\t1000\nVmRSS:\t  204800 kB\n")
    (d / "cmdline").write_bytes(b"frmweb\0server\0webfile=HTTP-0,desaentorno_saa\0")
    (d / "maps").write_bytes(b"")
    salida = raiz / "salida"
    salida.mkdir()
    return salida


def _hz():
    # Ticks por segundo como los calcula el script (1000 en Git Bash, 100 en Linux)
    r = subprocess.run([shutil.which("bash"), "-c", "getconf CLK_TCK 2>/dev/null || echo 100"],
                       capture_output=True, text=True)
    return int(r.stdout.strip() or 100)


def _ejecutar_frmweb(raiz, **extra):
    bash = shutil.which("bash")
    if not bash:
        pytest.skip("sin bash")
    salida = raiz / "salida"
    env = dict(os.environ, PULSE_PROC=_ruta(raiz / "proc"), PULSE_FRMWEB_DIR=_ruta(salida),
               PULSE_PUERTOS_BD="1521", **extra)
    r = subprocess.run([bash, _ruta(os.path.join(KIT, "pulse-frmweb.sh"))], env=env,
                       capture_output=True, timeout=60)
    if r.returncode and b"no debe correr como root" in r.stderr:
        pytest.skip("corriendo como root")
    assert r.returncode == 0, r.stderr.decode(errors="replace")
    return [json.loads(l) for f in sorted(salida.glob("frmweb-*.log"))
            for l in f.read_text(encoding="utf-8").splitlines()]


def test_script_frmweb_estado_envenenado_no_ejecuta_nada(tmp_path):
    salida = _proc_simulado(tmp_path)
    marca = tmp_path / "marca"
    # Mismo pid e inicio que el frmweb simulado: el script usaría la línea.
    # Sin validar, la segunda ejecutaba touch en $(( AHORA - ${PREV_T[$pid]} )).
    (salida / ".estado").write_bytes(
        f"{PID_SIM} {INICIO_SIM} AHORA[$(touch${{IFS}}{_ruta(marca)})] 1\n"
        f"{PID_SIM} {INICIO_SIM} 100 AHORA[$(touch {_ruta(marca)})]\n".encode())
    (linea,) = _ejecutar_frmweb(tmp_path)
    assert not marca.exists(), "el contenido de .estado se ha ejecutado"
    assert linea["pid"] == PID_SIM
    assert linea["cpu_seg"] == round(20000 / _hz(), 1)
    # .estado se reescribe solo con enteros
    estado = (salida / ".estado").read_text().split()
    assert len(estado) == 4 and all(re.fullmatch(r"[0-9]+", v) for v in estado), estado


def test_script_frmweb_estado_valido_da_la_cpu_del_intervalo(tmp_path):
    salida = _proc_simulado(tmp_path)
    # Hace 60 s llevaba 6 s de CPU menos: 6 s en 60 s = 10 % de un núcleo
    previos = 20000 - 6 * _hz()
    (salida / ".estado").write_bytes(f"{PID_SIM} {INICIO_SIM} {previos} {int(time.time()) - 60}\n".encode())
    (linea,) = _ejecutar_frmweb(tmp_path)
    assert 9.0 <= linea["cpu_pct"] <= 11.0, linea


@pytest.mark.parametrize("enlace", [".estado.tmp", ".estado"])
def test_script_frmweb_no_escribe_a_traves_de_enlaces(tmp_path, enlace):
    salida = _proc_simulado(tmp_path)
    victima = tmp_path / "victima"
    victima.write_bytes(b"intacto\n")
    try:
        os.symlink(victima, salida / enlace)
    except (OSError, NotImplementedError):
        pytest.skip("este sistema no deja crear enlaces simbólicos")
    _ejecutar_frmweb(tmp_path)
    assert victima.read_bytes() == b"intacto\n"
    assert not (salida / ".estado").is_symlink()


def test_script_frmweb_proceso_muerto_a_mitad_no_deja_linea_fantasma(tmp_path):
    # Muere entre leer stat y leer status: nada de una línea con 0 MB y usuario «?»
    _proc_simulado(tmp_path)
    (tmp_path / "proc" / str(PID_SIM) / "status").unlink()
    assert _ejecutar_frmweb(tmp_path) == []
    assert (tmp_path / "salida" / ".estado").read_text() == ""


def test_script_frmweb_zombi_no_sale(tmp_path):
    _proc_simulado(tmp_path)
    stat = tmp_path / "proc" / str(PID_SIM) / "stat"
    stat.write_bytes(stat.read_bytes().replace(b"(frmweb) S ", b"(frmweb) Z "))
    assert _ejecutar_frmweb(tmp_path) == []


def test_script_frmweb_rota_sin_renombrar_ni_perder(tmp_path):
    # Con tamaño máximo 0 cada pasada empieza otro fichero: los anteriores no se
    # renombran ni se truncan (Alloy los termina de leer) y se guardan 3.
    salida = _proc_simulado(tmp_path)
    for i in range(4):
        f = salida / f"frmweb-{1700000000 + i}.log"
        f.write_bytes(f'{{"viejo":{i}}}\n'.encode())
    lineas = _ejecutar_frmweb(tmp_path, PULSE_FRMWEB_MAX_MB="0")
    ficheros = sorted(salida.glob("frmweb-*.log"))
    assert len(ficheros) == 3
    # Los dos más recientes de antes, intactos, y uno nuevo con la pasada
    assert lineas[:2] == [{"viejo": 2}, {"viejo": 3}]
    assert lineas[2]["pid"] == PID_SIM and len(lineas) == 3
    assert not list(salida.glob("frmweb.log*"))


def test_script_frmweb_sigue_en_el_mismo_fichero_mientras_no_pasa_del_maximo(tmp_path):
    _proc_simulado(tmp_path)
    _ejecutar_frmweb(tmp_path)
    lineas = _ejecutar_frmweb(tmp_path)
    assert len(lineas) == 2
    assert len(list((tmp_path / "salida").glob("frmweb-*.log"))) == 1


def test_script_frmweb_quita_deleted_de_los_descriptores():
    # Un .fmx sustituido al redesplegar (Forms 12) sigue abierto como «… (deleted)»
    codigo = _codigo_script()
    bucle = codigo[codigo.index('for destino in "${destinos[@]}"; do'):]
    assert bucle.index('destino="${destino% (deleted)}"') < bucle.index("*.fmx|*.FMX)")


def test_script_frmweb_no_corre_como_root_y_usa_temporal_seguro():
    codigo = _codigo_script()
    assert 'if [ "${EUID:-}" = "0" ]; then' in codigo
    assert ".estado.tmp" not in codigo
    assert 'mktemp "$DIR_LOG/.estado.XXXXXX"' in codigo
    assert 'mv -fT "$TMP" "$ESTADO"' in codigo


def test_unidades_systemd():
    servicio = _leer(os.path.join(KIT, "pulse-frmweb.service"))
    assert re.search(r"^Type=oneshot$", servicio, re.M)
    assert re.search(r"^User=oracle$", servicio, re.M)
    # Sin Group: systemd usa el grupo principal de User (oinstall u oracle)
    assert not re.search(r"^Group=", servicio, re.M)
    assert re.search(r"^ExecStart=/usr/local/bin/pulse-frmweb\.sh$", servicio, re.M)
    temporizador = _leer(os.path.join(KIT, "pulse-frmweb.timer"))
    assert re.search(r"^OnUnitActiveSec=1min$", temporizador, re.M)
    assert re.search(r"^WantedBy=timers\.target$", temporizador, re.M)
    dropin = _leer(os.path.join(KIT, "alloy-weblogic.conf"))
    assert re.search(r"^SupplementaryGroups=oinstall$", dropin, re.M)
    # Sin CAP_SYS_PTRACE: casi equivale a root y no hace falta para la CPU ni la RAM
    assert not re.search(r"^(AmbientCapabilities|CapabilityBoundingSet)=", dropin, re.M)


def test_kit_sin_retornos_de_carro():
    # Van a servidores Linux: con CRLF bash falla (/bin/bash^M) y systemd lee mal
    for f in os.listdir(KIT):
        with open(os.path.join(KIT, f), "rb") as fh:
            assert b"\r" not in fh.read(), f


@pytest.mark.skipif(not shutil.which("git"), reason="sin git")
def test_gitattributes_lf_en_lo_que_va_a_linux():
    ficheros = [os.path.join("configs", "alloy", "weblogic", f) for f in FICHEROS_KIT] + [
        "Dockerfile", "entrypoint.sh", "supervisord.conf", os.path.join("configs", "alloy", "config.alloy"),
        os.path.join("configs", "oracle", "run-oracle-exporter.sh"),
        os.path.join("configs", "loki", "loki-config.yaml")]
    r = subprocess.run(["git", "check-attr", "eol", "--", *ficheros], cwd=RAIZ,
                       capture_output=True, text=True)
    if r.returncode:
        pytest.skip("no es un repositorio git")
    for linea in r.stdout.splitlines():
        assert linea.endswith(": eol: lf"), linea


def test_gitattributes_fuerza_lf_en_el_kit():
    assert "configs/alloy/weblogic/* text eol=lf" in _leer(os.path.join(RAIZ, ".gitattributes"))


# ── Wiki ────────────────────────────────────────────────────────────────────

def test_la_wiki_trae_los_ficheros_del_kit_al_dia():
    # Si falla: copiar el fichero del kit al bloque de código de la wiki
    wiki = _leer(WIKI)
    for f in FICHEROS_KIT:
        assert "```\n" + _leer(os.path.join(KIT, f)) + "```" in wiki, f


def test_la_wiki_explica_puertos_permisos_y_comprobacion():
    wiki = _leer(WIKI)
    for texto in ("4318", "3100", "CAP_SYS_PTRACE", "CAP_DAC_READ_SEARCH", "oinstall",
                  "systemctl enable --now pulse-frmweb.timer", "/loki/api/v1/push", "/v1/metrics",
                  "stat -c %G", "ps -o group= -C frmweb", "SupplementaryGroups",
                  "dnf update", "config_forms"):
        assert texto in wiki, texto
    assert "(ayuda:conectar-forms-reports)" in _leer(os.path.join(RAIZ, "wiki", "01-inicio.md"))


# ── Dashboard ───────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def dashboard():
    with open(DASHBOARD, encoding="utf-8") as f:
        return json.load(f)


def _consultas(d):
    return [(p["title"], t["datasource"]["type"], t["expr"])
            for p in d["panels"] for t in p.get("targets", [])]


def test_dashboard_uid_y_provider(dashboard):
    assert dashboard["uid"] == "weblogic-forms-reports"
    assert "pulse" in dashboard["tags"]
    with open(os.path.join(RAIZ, "configs", "grafana", "provisioning", "dashboards",
                           "dashboards.yaml"), encoding="utf-8") as f:
        providers = yaml.safe_load(f)["providers"]
    rutas = {p["options"]["path"]: p["folder"] for p in providers}
    assert rutas["/etc/grafana/provisioning/dashboards-weblogic"] == "Forms y Reports"
    for dockerfile in ("Dockerfile", os.path.join("tests", "e2e", "Dockerfile.e2e")):
        assert "provisioning/dashboards-weblogic/." in _leer(os.path.join(RAIZ, dockerfile))


def test_dashboard_usa_los_jobs_del_kit(dashboard):
    exprs = " ".join(e for _, _, e in _consultas(dashboard))
    for job in ("weblogic_procesos", "linux_host", "weblogic", "weblogic-frmweb"):
        assert f'job="{job}"' in exprs, job


def test_dashboard_pid_nunca_en_el_selector_de_loki(dashboard):
    for titulo, tipo, expr in _consultas(dashboard):
        if tipo == "loki":
            selector = re.match(r"^(?:\w+\([^{]*)?\{([^}]*)\}", re.sub(r"^.*?\{job", "{job", expr)).group(1)
            assert "pid" not in selector, titulo


def test_dashboard_muestra_config_forms(dashboard):
    paneles = {p["title"]: p for p in dashboard["panels"]}
    for titulo in ("Top frmweb por CPU %", "Top frmweb por RAM MB",
                   "Sesiones de Forms por configuración",
                   "Sesiones de Forms por configuración en el tiempo"):
        assert "config_forms" in paneles[titulo]["targets"][0]["expr"], titulo
    ids = [p["id"] for p in dashboard["panels"]]
    assert len(ids) == len(set(ids))


def test_dashboard_top_frmweb_y_errores(dashboard):
    titulos = {p["title"] for p in dashboard["panels"]}
    for t in ("Top frmweb por CPU %", "Top frmweb por RAM MB", "Errores FRM- y REP- en el tiempo",
              "Logs de WebLogic, Forms y Reports", "CPU por grupo de procesos", "RAM por grupo de procesos"):
        assert t in titulos, t


def test_dashboard_enlaza_con_oracle_sesiones_por_maquina_y_pid(dashboard):
    texto = json.dumps(dashboard)
    assert "/d/oracle-sesiones/" in texto
    assert "var-maquina=${__data.fields.host}" in texto
    assert "var-pid=${__data.fields.pid}" in texto


def test_dashboard_en_el_mapa_de_inicio():
    with open(os.path.join(RAIZ, "configs", "grafana", "provisioning", "dashboards-inicio",
                           "pulse-inicio.json"), encoding="utf-8") as f:
        assert "/d/weblogic-forms-reports" in f.read()
