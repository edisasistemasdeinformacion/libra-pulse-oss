# Tests de la aplicación de la configuración del wizard de Oracle de Pulse.
# Ejecutar desde la raíz del repo:  python -m pytest tests/oracle -q
import dataclasses
import json
import os
import subprocess
import sys

import pytest

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
ORACLE = os.path.join(RAIZ, "configs", "oracle")
sys.path.insert(0, ORACLE)

from aplicar_config import Rutas, Sistema, aplicar, omitir, wizard_pendiente  # noqa: E402
from config_bd import POR_DEFECTO  # noqa: E402


class SistemaFalso:
    def __init__(self):
        self.llamadas = []

    def reiniciar_exporter(self):
        self.llamadas.append("reiniciar")

    def reiniciar_statspack(self):
        self.llamadas.append("reiniciar_statspack")

    def dashboard_inicio(self):
        self.llamadas.append("inicio")


class SistemaRoto(SistemaFalso):
    def dashboard_inicio(self):
        raise OSError("grafana caído")


class StatspackRoto(SistemaFalso):
    def reiniciar_statspack(self):
        raise subprocess.CalledProcessError(7, ["supervisorctl"])


def rutas(tmp_path):
    r = Rutas(
        dbs=str(tmp_path / "datos" / "oracle-databases.yaml"),
        omitido=str(tmp_path / "datos" / ".wizard-omitido"),
        bandera=str(tmp_path / "run" / "wizard-pendiente"),
        base=os.path.join(ORACLE, "oracle-exporter-base.yaml"),
        toml=os.path.join(ORACLE, "oracle-metrics.toml"),
        salida=str(tmp_path / "salida"),
        alert=str(tmp_path / "alert.json"),
        sqltext=str(tmp_path / "sqltext.json"),
        targets=str(tmp_path / "targets.json"),
    )
    # Ninguna ruta puede caer fuera de tmp_path (una nueva sin pasar iría a
    # /etc/... del sistema: en Linux falla el guardado y en Windows se escribe en C:\etc)
    for campo in dataclasses.fields(Rutas):
        if campo.name not in ("base", "toml"):
            assert getattr(r, campo.name).startswith(str(tmp_path)), campo.name
    os.makedirs(os.path.dirname(r.dbs), exist_ok=True)
    os.makedirs(os.path.dirname(r.bandera), exist_ok=True)
    return r


def entrada(nombre="libra", **extra):
    props = {"username": "PULSE_MON", "password": "secreto", "url": "h:1521/S",
             **POR_DEFECTO, **extra}
    return {"nombre": nombre, "props": props}


def test_aplicar_genera_config_y_reinicia(tmp_path):
    r = rutas(tmp_path)
    open(r.bandera, "w").close()
    s = SistemaFalso()
    res = aplicar([entrada()], r, s)
    assert res["ok"] is True and res["errores"] == [] and res["avisos"] == []
    cfg = os.path.join(r.salida, "config.yaml")
    conexiones = os.path.join(r.salida, "conexiones.json")
    assert os.path.isfile(cfg)
    assert os.path.isfile(r.dbs)
    with open(conexiones, encoding="utf-8") as f:
        assert [c["nombre"] for c in json.load(f)] == ["libra"]
    if os.name != "nt":
        assert os.stat(cfg).st_mode & 0o777 == 0o600
        assert os.stat(r.dbs).st_mode & 0o777 == 0o600
        assert os.stat(conexiones).st_mode & 0o777 == 0o600
    with open(r.targets, encoding="utf-8") as f:
        assert json.load(f) == [{"targets": ["127.0.0.1:9161"]}]
    # Alloy lee el texto completo de las SQL de la BD nueva
    with open(r.sqltext, encoding="utf-8") as f:
        assert [d["labels"]["database"] for d in json.load(f)] == ["libra"]
    assert s.llamadas == ["reiniciar", "reiniciar_statspack", "inicio"]
    assert not os.path.exists(r.bandera)


def test_aplicar_invalida_deja_el_anterior(tmp_path):
    r = rutas(tmp_path)
    with open(r.dbs, "w", encoding="utf-8", newline="") as f:
        f.write("X")
    s = SistemaFalso()
    dos = [entrada("a", tipo="cdb", cdb="c1"), entrada("b", tipo="cdb", cdb="c1")]
    res = aplicar(dos, r, s)
    assert res["ok"] is False and res["errores"]
    with open(r.dbs, encoding="utf-8") as f:
        assert f.read() == "X"
    assert s.llamadas == []


def test_fallo_del_generador_restaura_el_anterior(tmp_path):
    # Error de E/S del generador (código 1): el fichero previo debe quedar
    # exactamente como estaba y sin llamar al sistema.
    r = rutas(tmp_path)
    with open(r.dbs, "w", encoding="utf-8", newline="") as f:
        f.write("X")
    r.base = str(tmp_path / "no-existe.yaml")  # main devuelve 1 (E/S)
    s = SistemaFalso()
    res = aplicar([entrada()], r, s)
    assert res["ok"] is False and res["errores"]
    with open(r.dbs, encoding="utf-8") as f:
        assert f.read() == "X"
    assert s.llamadas == []


def test_fallo_del_generador_sin_anterior_borra_el_nuevo(tmp_path):
    r = rutas(tmp_path)
    r.base = str(tmp_path / "no-existe.yaml")
    res = aplicar([entrada()], r, SistemaFalso())
    assert res["ok"] is False
    assert not os.path.exists(r.dbs)


def test_quitar_la_ultima(tmp_path):
    r = rutas(tmp_path)
    s = SistemaFalso()
    assert aplicar([entrada()], r, s)["ok"]
    s.llamadas.clear()
    res = aplicar([], r, s, vaciar=True)
    assert res["ok"] is True
    assert not os.path.exists(r.dbs)
    assert os.path.exists(r.omitido)
    assert not os.path.exists(r.bandera)
    assert not os.path.exists(os.path.join(r.salida, "config.yaml"))
    assert not os.path.exists(os.path.join(r.salida, "oracle-metrics.toml"))
    assert not os.path.exists(os.path.join(r.salida, "conexiones.json"))
    for ruta in (r.targets, r.alert, r.sqltext):
        with open(ruta, encoding="utf-8") as f:
            assert json.load(f) == []
    assert s.llamadas == ["reiniciar", "reiniciar_statspack", "inicio"]
    assert wizard_pendiente(r) is False


def test_omitir_y_pendiente(tmp_path):
    r = rutas(tmp_path)
    open(r.bandera, "w").close()
    assert wizard_pendiente(r) is True
    omitir(r)
    assert wizard_pendiente(r) is False
    assert os.path.exists(r.omitido) and not os.path.exists(r.bandera)


def test_pendiente_con_fichero_sin_entradas(tmp_path):
    r = rutas(tmp_path)
    with open(r.dbs, "w", encoding="utf-8") as f:
        f.write("databases:\n")
    assert wizard_pendiente(r) is True


def test_error_de_grafana_no_hace_fallar_aplicar(tmp_path):
    r = rutas(tmp_path)
    res = aplicar([entrada()], r, SistemaRoto())
    assert res["ok"] is True
    assert len(res["avisos"]) == 1


def test_lista_vacia_sin_confirmar_no_borra_nada(tmp_path):
    # Una carga fallida en el navegador manda bases=[]: sin vaciar=True no se
    # toca ni el fichero ni lo generado, ni se reinicia nada.
    r = rutas(tmp_path)
    assert aplicar([entrada()], r, SistemaFalso())["ok"]
    with open(r.dbs, "rb") as f:
        antes = f.read()
    s = SistemaFalso()
    res = aplicar([], r, s)
    assert res["ok"] is False and "confirmar" in res["errores"][0]
    with open(r.dbs, "rb") as f:
        assert f.read() == antes
    assert os.path.exists(os.path.join(r.salida, "config.yaml"))
    assert not os.path.exists(r.omitido)
    assert s.llamadas == []


def test_fallo_al_reiniciar_statspack_es_un_aviso(tmp_path):
    # Lo guardado vale: el informe Statspack solo se queda con las conexiones
    # anteriores hasta que se reinicie. Se sigue con el dashboard de inicio.
    for entradas in ([entrada()], []):
        r = rutas(tmp_path / str(len(entradas)))
        s = StatspackRoto()
        res = aplicar(entradas, r, s, vaciar=not entradas)
        assert res["ok"] is True and res["errores"] == []
        assert len(res["avisos"]) == 1 and "reiniciar_statspack" in res["avisos"][0]
        assert s.llamadas[0] == "reiniciar" and s.llamadas[-1] == "inicio"


class Respuesta:
    def __init__(self, datos):
        self._datos = datos

    def read(self):
        return json.dumps(self._datos).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def http_falso(actual, peticiones):
    def http(req, timeout=None):
        peticiones.append((req.get_method(), req.full_url, req.data, dict(req.headers)))
        return Respuesta(actual)
    return http


@pytest.fixture
def admin(monkeypatch):
    monkeypatch.setenv("GRAFANA_ADMIN_USER", "admin")
    monkeypatch.setenv("GRAFANA_ADMIN_PASSWORD", "pw")


def sistema_inicio(tmp_path, actual, peticiones, migrado=False):
    marca = tmp_path / "grafana" / ".inicio-pulse-migrado"
    if migrado:
        marca.parent.mkdir(parents=True, exist_ok=True)
        marca.write_bytes(b"")
    s = Sistema(ejecutar=lambda *a, **k: None, http=http_falso(actual, peticiones),
                marca_inicio=str(marca))
    return s, marca


@pytest.mark.parametrize("migrado", [False, True])
def test_dashboard_inicio_respeta_preferencia_ajena(tmp_path, admin, migrado):
    peticiones = []
    s, _ = sistema_inicio(tmp_path, {"homeDashboardUID": "otro"}, peticiones, migrado)
    s.dashboard_inicio()
    assert [p[0] for p in peticiones] == ["GET"]


@pytest.mark.parametrize("anterior", ["", "oracle-resumen", "galileo-overview"])
def test_dashboard_inicio_migra_la_primera_vez_y_deja_marca(tmp_path, admin, anterior):
    peticiones = []
    s, marca = sistema_inicio(tmp_path, {"homeDashboardUID": anterior, "theme": "dark"},
                              peticiones)
    s.dashboard_inicio()
    assert [p[0] for p in peticiones] == ["GET", "PUT"]
    cuerpo = json.loads(peticiones[1][2])
    assert cuerpo["homeDashboardUID"] == "pulse-inicio" and cuerpo["theme"] == "dark"
    assert marca.exists()


@pytest.mark.parametrize("elegida", ["oracle-resumen", "galileo-overview"])
def test_dashboard_inicio_migrado_respeta_las_antiguas_elegidas(tmp_path, admin, elegida):
    # Tras la migración, quien vuelva a elegir Oracle · Resumen u Operations
    # Center lo conserva: ni el arranque ni el wizard lo deshacen.
    peticiones = []
    s, _ = sistema_inicio(tmp_path, {"homeDashboardUID": elegida}, peticiones, migrado=True)
    s.dashboard_inicio()
    assert [p[0] for p in peticiones] == ["GET"]


def test_dashboard_inicio_migrado_rellena_la_vacia(tmp_path, admin):
    peticiones = []
    s, _ = sistema_inicio(tmp_path, {"homeDashboardUID": ""}, peticiones, migrado=True)
    s.dashboard_inicio()
    assert [p[0] for p in peticiones] == ["GET", "PUT"]
    assert json.loads(peticiones[1][2])["homeDashboardUID"] == "pulse-inicio"


def test_dashboard_inicio_sin_cambios_si_ya_es_pulse_inicio(tmp_path, admin):
    peticiones = []
    s, marca = sistema_inicio(tmp_path, {"homeDashboardUID": "pulse-inicio"}, peticiones)
    s.dashboard_inicio()
    assert [p[0] for p in peticiones] == ["GET"]
    assert marca.exists()


def test_dashboard_inicio_sin_marca_si_falla_grafana(tmp_path, admin):
    # Si el PUT falla, la migración se reintenta en el siguiente arranque o guardado
    marca = tmp_path / "grafana" / ".inicio-pulse-migrado"

    def http(req, timeout=None):
        if req.get_method() == "PUT":
            raise OSError("grafana caído")
        return Respuesta({"homeDashboardUID": "oracle-resumen"})

    s = Sistema(ejecutar=lambda *a, **k: None, http=http, marca_inicio=str(marca))
    with pytest.raises(OSError):
        s.dashboard_inicio()
    assert not marca.exists()


def test_dashboard_inicio_usa_el_auth_proxy_sin_la_contrasena(tmp_path, admin, monkeypatch):
    # Por la entrada interna de nginx (127.0.0.1:3001, con el secreto de cada
    # arranque) Grafana acepta X-WEBAUTH-USER (auth proxy): no hace falta la
    # contraseña del admin. Nunca directo a 127.0.0.1:3000 (issue #68).
    monkeypatch.setenv("PULSE_SECRETO_INTERNO", "s3cr3t0")
    peticiones = []
    s, _ = sistema_inicio(tmp_path, {"homeDashboardUID": ""}, peticiones)
    s.dashboard_inicio()
    for _, url, _, cabeceras in peticiones:
        assert url.startswith("http://127.0.0.1:3001/")
        assert cabeceras.get("X-webauth-user") == "admin"
        assert cabeceras.get("X-pulse-interno") == "s3cr3t0"
        assert "Authorization" not in cabeceras


@pytest.mark.parametrize("usuario", ["", " admin", "admin ", "admín", "ad\nmin", "a" * 257])
def test_dashboard_inicio_rechaza_usuario_no_valido(tmp_path, monkeypatch, usuario):
    # urllib manda X-WEBAUTH-USER en latin-1: con tildes no coincidiría con el
    # usuario de Grafana. Misma regla que _LOGIN_VALIDO de pulse-oauth.
    monkeypatch.setenv("GRAFANA_ADMIN_USER", usuario)
    peticiones = []
    s, marca = sistema_inicio(tmp_path, {"homeDashboardUID": ""}, peticiones)
    with pytest.raises(ValueError, match="GRAFANA_ADMIN_USER"):
        s.dashboard_inicio()
    assert peticiones == [] and not marca.exists()


def test_aplicar_y_quitar_dejan_pulse_inicio(tmp_path):
    # Con Oracle o sin él, la página de inicio es Inicio: aplicar ya no la
    # cambia a oracle-resumen.
    for entradas in ([entrada()], []):
        s = SistemaFalso()
        assert aplicar(entradas, rutas(tmp_path), s, vaciar=not entradas)["ok"] is True
        assert "inicio" in s.llamadas


def test_reiniciar_exporter_llama_a_supervisorctl():
    llamadas = []
    s = Sistema(ejecutar=lambda *a, **k: llamadas.append(a[0]) or None,
                http=None)
    s.reiniciar_exporter()
    assert llamadas == [["supervisorctl", "restart", "oracle-exporter"]]


def test_reiniciar_statspack_llama_a_supervisorctl():
    # Olvida las conexiones rechazadas (ORA-01017) y los informes en caché de
    # la configuración anterior. El programa es el de supervisord.conf
    llamadas = []
    s = Sistema(ejecutar=lambda *a, **k: llamadas.append((a[0], k)) or None,
                http=None)
    s.reiniciar_statspack()
    assert [a for a, _ in llamadas] == [["supervisorctl", "restart", "informe-statspack"]]
    assert llamadas[0][1].get("check") is True
    with open(os.path.join(RAIZ, "supervisord.conf"), encoding="utf-8") as f:
        assert "[program:informe-statspack]" in f.read()


def _conexiones(r):
    with open(os.path.join(r.salida, "conexiones.json"), "rb") as f:
        return f.read()


def _aplicar_bueno(r):
    assert aplicar([entrada("a")], r, SistemaFalso())["ok"]
    with open(os.path.join(r.salida, "config.yaml"), "rb") as f:
        cfg = f.read()
    with open(r.dbs, "rb") as f:
        dbs = f.read()
    return dbs, cfg


def test_fallo_a_mitad_de_generar_restaura_generados(tmp_path):
    # alert apunta a un directorio: main escribe toml y config.yaml y falla (1)
    r = rutas(tmp_path)
    dbs, cfg = _aplicar_bueno(r)
    alert_ok = r.alert
    os.remove(alert_ok)
    os.makedirs(alert_ok)
    conexiones = _conexiones(r)
    s = SistemaFalso()
    res = aplicar([entrada("b", password="otra")], r, s)
    assert res["ok"] is False
    assert _conexiones(r) == conexiones
    with open(r.dbs, "rb") as f:
        assert f.read() == dbs
    with open(os.path.join(r.salida, "config.yaml"), "rb") as f:
        assert f.read() == cfg
    assert s.llamadas == []
    assert not os.path.exists(r.dbs + ".tmp")


def test_fallo_a_mitad_sin_anterior_borra_generados(tmp_path):
    r = rutas(tmp_path)
    os.makedirs(r.alert)
    res = aplicar([entrada()], r, SistemaFalso())
    assert res["ok"] is False
    assert not os.path.exists(r.dbs)
    assert not os.path.exists(os.path.join(r.salida, "config.yaml"))
    assert not os.path.exists(os.path.join(r.salida, "oracle-metrics.toml"))
    assert not os.path.exists(os.path.join(r.salida, "conexiones.json"))


def test_fallo_al_escribir_targets_deshace(tmp_path):
    r = rutas(tmp_path)
    dbs, cfg = _aplicar_bueno(r)
    os.remove(r.targets)
    os.makedirs(r.targets)  # no se puede reemplazar un directorio por fichero
    s = SistemaFalso()
    res = aplicar([entrada("b", password="otra")], r, s)
    assert res["ok"] is False
    with open(r.dbs, "rb") as f:
        assert f.read() == dbs
    with open(os.path.join(r.salida, "config.yaml"), "rb") as f:
        assert f.read() == cfg
    assert s.llamadas == []


def test_generador_rechaza_con_codigo_2(tmp_path, monkeypatch):
    # El modelo del wizard la da por buena pero el generador la rechaza (2):
    # no escribe nada y el fichero previo y los generados quedan intactos.
    import aplicar_config
    r = rutas(tmp_path)
    dbs, cfg = _aplicar_bueno(r)
    monkeypatch.setattr(aplicar_config, "validar_entradas", lambda e: [])
    dos = [entrada("a", tipo="cdb", cdb="c1"), entrada("b", tipo="cdb", cdb="c1")]
    s = SistemaFalso()
    res = aplicar(dos, r, s)
    assert res["ok"] is False and res["errores"]
    with open(r.dbs, "rb") as f:
        assert f.read() == dbs
    with open(os.path.join(r.salida, "config.yaml"), "rb") as f:
        assert f.read() == cfg
    assert s.llamadas == []


def test_generados_pasan_a_telemetry(tmp_path, monkeypatch):
    # El servicio corre como root: config.yaml, oracle-metrics.toml y
    # conexiones.json deben quedar de telemetry para que el exporter y el informe
    # Statspack puedan leerlos (también en el rollback).
    import aplicar_config
    llamadas = []
    monkeypatch.setattr(aplicar_config, "_chown_telemetry", llamadas.append)
    r = rutas(tmp_path)
    res = aplicar([entrada()], r, SistemaFalso())
    assert res["ok"] is True
    cfg = os.path.join(r.salida, "config.yaml")
    toml = os.path.join(r.salida, "oracle-metrics.toml")
    conexiones = os.path.join(r.salida, "conexiones.json")
    assert cfg in llamadas and toml in llamadas and r.dbs in llamadas
    assert conexiones in llamadas

    # rollback: el generador regenera la configuración anterior
    llamadas.clear()
    anterior = open(r.dbs, "rb").read()
    codigos = iter([1, 0])
    original = aplicar_config.generar_config_oracle.main

    def generador(argv):
        codigo = next(codigos)
        return original(argv) if codigo == 0 else codigo

    monkeypatch.setattr(aplicar_config.generar_config_oracle, "main", generador)
    res = aplicar([entrada("otra")], r, SistemaFalso())
    assert res["ok"] is False
    assert open(r.dbs, "rb").read() == anterior
    assert cfg in llamadas and toml in llamadas and conexiones in llamadas
