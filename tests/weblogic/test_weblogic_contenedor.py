# Tests del kit WebLogic que necesitan Docker (contenedores desechables, --rm):
#  - alloy validate y alloy fmt del config.alloy con la misma versión de Alloy
#    que la imagen de Pulse;
#  - pulse-frmweb.sh contra un frmweb simulado (python copiado como «frmweb»)
#    con un .fmx abierto y una conexión TCP a un «listener» en el 1521.
# Se saltan si no hay Docker; en la CI (PULSE_EXIGIR_DOCKER=1) fallan.
# pulse-frmweb.sh no corre como root: el script y los frmweb simulados van con
# el usuario nobody (setpriv), como en el servidor van con oracle.
# Ejecutar desde la raíz del repo:  python -m pytest tests/weblogic -q
import json
import os
import re
import shutil
import subprocess

import pytest

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
KIT = os.path.join(RAIZ, "configs", "alloy", "weblogic")
IMAGEN_PYTHON = "python:3.12-slim"


def _version_alloy():
    with open(os.path.join(RAIZ, "Dockerfile"), encoding="utf-8") as f:
        return re.search(r"^FROM grafana/alloy:(v[0-9.]+)\s", f.read(), re.M).group(1)


IMAGEN_ALLOY = f"grafana/alloy:{_version_alloy()}"


def _docker_disponible():
    if not shutil.which("docker"):
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


if os.environ.get("PULSE_EXIGIR_DOCKER") == "1" and not _docker_disponible():
    raise RuntimeError("PULSE_EXIGIR_DOCKER=1 pero no hay Docker")

pytestmark = pytest.mark.skipif(not _docker_disponible(), reason="sin Docker")


def _docker_run(imagen, *args, entrada=None, timeout=300):
    # MSYS_NO_PATHCONV: en Git Bash de Windows, que no convierta las rutas /k/…
    env = dict(os.environ, MSYS_NO_PATHCONV="1")
    # La entrada va en bytes: en modo texto, Windows convertiría \n en \r\n
    r = subprocess.run(["docker", "run", "--rm", "-i", "-v", f"{KIT}:/k:ro", imagen, *args],
                       input=entrada.encode() if entrada else None, capture_output=True,
                       timeout=timeout, env=env)
    r.stdout, r.stderr = r.stdout.decode(errors="replace"), r.stderr.decode(errors="replace")
    return r


def test_alloy_validate():
    r = _docker_run(IMAGEN_ALLOY, "validate", "/k/config.alloy")
    assert r.returncode == 0, r.stdout + r.stderr


def test_alloy_fmt():
    r = _docker_run(IMAGEN_ALLOY, "fmt", "/k/config.alloy")
    assert r.returncode == 0, r.stderr


SIMULACION = r"""
set -e
mkdir -p /fmx /sim /var/log/pulse-frmweb
for f in menu albaran pedidos clientes redesplegado; do head -c 8192 /dev/urandom > /fmx/$f.fmx; done
cp "$(command -v python3)" /sim/frmweb
cat > /sim/escucha.py <<'EOF'
import socket, time
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("127.0.0.1", 1521)); s.listen(5)
conexiones = []
while True:
    c, _ = s.accept(); conexiones.append(c)
EOF
# Forms 12: los .fmx quedan abiertos como descriptor. redesplegado.fmx se
# borra después (como al redesplegar): queda «… (deleted)». Cuando aparece
# /sim/girar, gasta CPU sin parar: la segunda pasada mide ese intervalo.
cat > /sim/forms12 <<'EOF'
import os, socket, time
f1 = open("/fmx/menu.fmx"); f2 = open("/fmx/albaran.fmx"); f3 = open("/fmx/menu.fmx")
f4 = open("/fmx/redesplegado.fmx")
s = socket.create_connection(("127.0.0.1", 1521))
while not os.path.exists("/sim/girar"):
    time.sleep(0.05)
while True:
    pass
EOF
# Forms 14: los .fmx solo están mapeados en memoria (sin descriptor)
cat > /sim/forms14 <<'EOF'
import mmap, socket, time
mapas = []
for n in ("pedidos", "clientes", "pedidos"):
    with open(f"/fmx/{n}.fmx", "rb") as f:
        mapas.append(mmap.mmap(f.fileno(), 0, prot=mmap.PROT_READ))
s = socket.create_connection(("127.0.0.1", 1521))
time.sleep(600)
EOF
python3 /sim/escucha.py &
sleep 1
cd /sim
COMO_FORMS="setpriv --reuid=nobody --regid=nogroup --clear-groups"
chown nobody:nogroup /var/log/pulse-frmweb
$COMO_FORMS ./frmweb forms12 webfile=HTTP-0,0,1,default,10.9.8.7 &
echo "PID12=$!"
$COMO_FORMS ./frmweb forms14 webfile=HTTP-0,desaentorno_saa &
echo "PID14=$!"
sleep 5
rm /fmx/redesplegado.fmx
install -m 755 /k/pulse-frmweb.sh /usr/local/bin/pulse-frmweb.sh
if /usr/local/bin/pulse-frmweb.sh 2>/dev/null; then echo "ROOT=arranca"; else echo "ROOT=no"; fi
# Primera pasada con los dos parados (llevan 5 s vivos); luego forms12 gira 3 s.
# Su media desde el inicio (~3/8 = 37 %) queda lejos del 100 % del intervalo.
$COMO_FORMS /usr/local/bin/pulse-frmweb.sh
touch /sim/girar
sleep 3
$COMO_FORMS /usr/local/bin/pulse-frmweb.sh
cat /var/log/pulse-frmweb/frmweb-*.log
"""


@pytest.fixture(scope="module")
def salida_frmweb():
    r = _docker_run(IMAGEN_PYTHON, "bash", "-s", entrada=SIMULACION)
    assert r.returncode == 0, r.stdout + r.stderr
    pids = {v: int(re.search(rf"^PID{v}=(\d+)$", r.stdout, re.M).group(1)) for v in ("12", "14")}
    assert "ROOT=no" in r.stdout, "pulse-frmweb.sh no debe arrancar como root"
    lineas = [json.loads(l) for l in r.stdout.splitlines() if l.startswith("{")]
    return pids, lineas


def _ultima(lineas, pid):
    return [l for l in lineas if l["pid"] == pid][-1]


def test_frmweb_una_linea_json_por_proceso_y_pasada(salida_frmweb):
    pids, lineas = salida_frmweb
    assert len(lineas) == 4
    assert sorted(l["pid"] for l in lineas) == sorted(list(pids.values()) * 2)


def test_frmweb_campos(salida_frmweb):
    pids, lineas = salida_frmweb
    l = _ultima(lineas, pids["12"])
    assert set(l) == {"ts", "host", "pid", "usuario_so", "cpu_pct", "cpu_seg", "rss_mb",
                      "segundos_vivo", "config_forms", "ip_cliente", "fmx", "bd"}
    assert re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$", l["ts"])
    assert l["usuario_so"] == "nobody"
    assert l["rss_mb"] > 0
    assert 0 <= l["cpu_pct"]


def test_frmweb_forms12_fmx_por_descriptor_e_ip(salida_frmweb):
    pids, lineas = salida_frmweb
    l = _ultima(lineas, pids["12"])
    assert l["ip_cliente"] == "10.9.8.7"
    assert l["config_forms"] == "default"
    # sin repetidos, y el borrado al redesplegar sin « (deleted)»
    assert sorted(l["fmx"]) == ["albaran.fmx", "menu.fmx", "redesplegado.fmx"]


def test_frmweb_cpu_del_ultimo_intervalo(salida_frmweb):
    # Las dos pasadas van separadas 3 s: la segunda mide ese intervalo, no la
    # media desde el inicio. forms12 ha girado todo el intervalo (~100 %, un
    # núcleo) y forms14 ha estado parado.
    pids, lineas = salida_frmweb
    primera12, segunda12 = [l for l in lineas if l["pid"] == pids["12"]]
    assert primera12["cpu_pct"] < 20, primera12
    assert 60 <= segunda12["cpu_pct"] <= 140, segunda12
    assert _ultima(lineas, pids["14"])["cpu_pct"] < 20


def test_frmweb_forms14_fmx_mapeados_y_config_sin_ip(salida_frmweb):
    pids, lineas = salida_frmweb
    l = _ultima(lineas, pids["14"])
    assert l["config_forms"] == "desaentorno_saa"
    assert l["ip_cliente"] == ""
    assert sorted(l["fmx"]) == ["clientes.fmx", "pedidos.fmx"]  # de maps, sin repetidos


def test_frmweb_conexion_a_la_bd_con_puerto_local(salida_frmweb):
    pids, lineas = salida_frmweb
    for pid in pids.values():
        (conexion,) = _ultima(lineas, pid)["bd"]
        assert conexion["remoto"] == "127.0.0.1:1521"
        assert 1024 <= conexion["puerto_local"] <= 65535


# ── Rendimiento: /proc simulado con 25 frmweb de 900 descriptores ──────────
# En un servidor real (Forms 14, 25 frmweb de unos 900 descriptores) la versión
# con un readlink por descriptor tardaba 2 min 20 s (22.000 procesos). Ahora
# es un find por frmweb. El contador de PID de /proc/loadavg (el contenedor
# tiene su propio espacio de PID) da los procesos lanzados por el script.

N_FRMWEB, N_FD = 25, 900

PROC_SIMULADO = r"""
set -e
python3 - <<'EOF'
import os
R = "/procsim"
os.makedirs(R + "/net")
with open(R + "/stat", "w") as f:
    f.write("cpu  1 2 3 4\nbtime 1765000000\nprocesses 100\n")
tcp = ["  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode"]
# Procesos que no son frmweb (java, bash…): se descartan por comm
for pid in range(10, 310):
    os.makedirs(f"{R}/{pid}")
    with open(f"{R}/{pid}/comm", "w") as f:
        f.write("java\n")
for i in range(N_FRMWEB):
    pid, d = 5000 + i, f"{R}/{5000 + i}"
    os.makedirs(d + "/fd")
    with open(d + "/comm", "w") as f:
        f.write("frmweb\n")
    campos = ["S"] + ["0"] * 49
    campos[11], campos[12], campos[19] = "1500", "500", "123400"
    with open(d + "/stat", "w") as f:
        f.write(f"{pid} (frmweb) " + " ".join(campos) + "\n")
    with open(d + "/status", "w") as f:
        f.write("Name:\tfrmweb\nUid:\t0\t0\t0\t0\nGid:\t0\t0\t0\t0\nVmRSS:\t  204800 kB\n")
    with open(d + "/cmdline", "wb") as f:
        f.write(b"frmweb\0server\0webfile=HTTP-0,desaentorno_saa\0")
    with open(d + "/maps", "w") as f:
        for j in range(1200):
            f.write(f"7f{j:010x}-7f{j + 1:010x} r-xp 00000000 fd:00 {j} /u01/app/lib/lib{j % 80}.so\n")
        for n in ("menu", "pedidos", "menu", "clientes", "albaran"):
            f.write(f"7e0000000000-7e0000010000 r--s 00000000 fd:00 99 /u01/libra/fmx/{n}.fmx\n")
    for fd in range(N_FD):
        destino = f"/u01/app/lib/lib{fd}.so" if fd % 50 else f"socket:[{900000 + i * 1000 + fd}]"
        os.symlink(destino, f"{d}/fd/{fd}")
    inodo = 900000 + i * 1000  # el fd 0: conexión a la BD (puerto 1521 = 05F1)
    tcp.append(f"   {i}: 0100007F:{40000 + i:04X} 0500000A:05F1 01 00000000:00000000 00:00000000 00000000  54321        0 {inodo} 1")
with open(R + "/net/tcp", "w") as f:
    f.write("\n".join(tcp) + "\n")
EOF
install -m 755 /k/pulse-frmweb.sh /usr/local/bin/pulse-frmweb.sh
install -d -o nobody -g nogroup /tmp/sim
read -r _ _ _ _ antes < /proc/loadavg
inicio=$(date +%s%N)
setpriv --reuid=nobody --regid=nogroup --clear-groups env PULSE_PROC=/procsim PULSE_FRMWEB_DIR=/tmp/sim /usr/local/bin/pulse-frmweb.sh
fin=$(date +%s%N)
read -r _ _ _ _ despues < /proc/loadavg
echo "MS=$(( (fin - inicio) / 1000000 ))"
echo "PROCESOS=$(( despues - antes - 2 ))"
cat /tmp/sim/frmweb-*.log
""".replace("N_FRMWEB", str(N_FRMWEB)).replace("N_FD", str(N_FD))


@pytest.fixture(scope="module")
def salida_proc_simulado():
    r = _docker_run(IMAGEN_PYTHON, "bash", "-s", entrada=PROC_SIMULADO)
    assert r.returncode == 0, r.stdout + r.stderr
    ms = int(re.search(r"^MS=(\d+)$", r.stdout, re.M).group(1))
    procesos = int(re.search(r"^PROCESOS=(-?\d+)$", r.stdout, re.M).group(1))
    lineas = [json.loads(l) for l in r.stdout.splitlines() if l.startswith("{")]
    print(f"\npulse-frmweb.sh con {N_FRMWEB} frmweb de {N_FD} descriptores: {ms} ms, {procesos} procesos")
    return ms, procesos, lineas


# El tiempo depende de la máquina (Docker Desktop en Windows, un runner cargado de la
# CI): no sirve como guardia fina. La guardia determinista es el número de procesos
# (test siguiente): un proceso por descriptor o por línea de maps serían miles. Este
# solo caza una regresión grave, con margen holgado: el temporizador lo lanza cada
# minuto y la pasada tiene que acabar muy por debajo.
LIMITE_MS = 15000


def test_rendimiento_muy_por_debajo_del_minuto(salida_proc_simulado):
    ms, _, _ = salida_proc_simulado
    assert ms < LIMITE_MS, f"{ms} ms"


def test_rendimiento_un_proceso_por_frmweb(salida_proc_simulado):
    # Guardia determinista del rendimiento, independiente de la velocidad de la máquina:
    # find por frmweb + unos pocos fijos (setpriv, env, date, hostname, getconf,
    # getent, mktemp, mv…)
    _, procesos, _ = salida_proc_simulado
    assert 0 < procesos <= N_FRMWEB + 15, procesos


def test_proc_simulado_salida(salida_proc_simulado):
    _, _, lineas = salida_proc_simulado
    assert len(lineas) == N_FRMWEB
    for l in lineas:
        assert sorted(l["fmx"]) == ["albaran.fmx", "clientes.fmx", "menu.fmx", "pedidos.fmx"]
        assert l["config_forms"] == "desaentorno_saa" and l["ip_cliente"] == ""
        assert len(l["bd"]) == 1 and l["bd"][0]["remoto"] == "10.0.0.5:1521"
        assert l["rss_mb"] == 200.0 and l["cpu_seg"] == 20.0
