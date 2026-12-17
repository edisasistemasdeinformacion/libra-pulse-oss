# Tests de que el guardado del wizard de Oracle no sigue enlaces simbólicos.
# pulse-config corre como root y escribe en directorios de telemetry: un enlace
# plantado por telemetry no debe hacer que root escriba o cambie el propietario
# de otro fichero. Solo en Linux (en Windows crear enlaces pide privilegios).
# Ejecutar desde la raíz del repo:  python -m pytest tests/oracle -q
import os
import sys

import pytest

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
ORACLE = os.path.join(RAIZ, "configs", "oracle")
sys.path.insert(0, ORACLE)
sys.path.insert(0, os.path.dirname(__file__))

import aplicar_config  # noqa: E402
import generar_config_oracle  # noqa: E402
from aplicar_config import aplicar  # noqa: E402
from test_aplicar_config import SistemaFalso, entrada, rutas  # noqa: E402

pytestmark = pytest.mark.skipif(os.name == "nt", reason="enlaces simbólicos solo en Linux")

VICTIMA = b"#!/usr/bin/env python3\n# fichero de root que no debe cambiar\n"


def victima(tmp_path):
    ruta = tmp_path / "victima.py"
    ruta.write_bytes(VICTIMA)
    return ruta


def test_escribir_no_sigue_un_enlace_en_el_destino(tmp_path):
    v = victima(tmp_path)
    destino = tmp_path / "config.yaml"
    os.symlink(v, destino)
    generar_config_oracle.escribir_sin_enlaces(str(destino), b"nuevo")
    assert v.read_bytes() == VICTIMA
    assert not os.path.islink(destino)
    assert destino.read_bytes() == b"nuevo"


def test_escribir_no_usa_un_temporal_de_nombre_fijo(tmp_path):
    v = victima(tmp_path)
    destino = tmp_path / "config.yaml"
    for sufijo in (".tmp", ".nuevo", "~"):
        os.symlink(v, str(destino) + sufijo)
    generar_config_oracle.escribir_sin_enlaces(str(destino), b"nuevo")
    assert v.read_bytes() == VICTIMA
    assert destino.read_bytes() == b"nuevo"


def test_escribir_rechaza_un_directorio_que_es_enlace(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    enlace = tmp_path / "enlace"
    os.symlink(real, enlace)
    with pytest.raises(OSError):
        generar_config_oracle.escribir_sin_enlaces(str(enlace / "config.yaml"), b"nuevo")
    assert not (real / "config.yaml").exists()


def test_escribir_respeta_el_modo(tmp_path):
    destino = tmp_path / "secreto.yaml"
    generar_config_oracle.escribir_sin_enlaces(str(destino), b"x", modo=0o600)
    assert os.stat(destino).st_mode & 0o777 == 0o600
    assert [p.name for p in tmp_path.iterdir()] == ["secreto.yaml"]


def test_generador_no_sigue_enlaces_en_la_salida(tmp_path):
    r = rutas(tmp_path)
    os.makedirs(r.salida)
    v = victima(tmp_path)
    for nombre in ("config.yaml", "oracle-metrics.toml", "conexiones.json"):
        os.symlink(v, os.path.join(r.salida, nombre))
    os.symlink(v, r.alert)
    assert aplicar([entrada()], r, SistemaFalso())["ok"] is True
    assert v.read_bytes() == VICTIMA


def test_aplicar_no_sigue_enlaces_en_datos_ni_targets(tmp_path):
    r = rutas(tmp_path)
    v = victima(tmp_path)
    os.symlink(v, r.dbs)
    os.symlink(v, r.dbs + ".tmp")
    os.symlink(v, r.targets)
    assert aplicar([entrada()], r, SistemaFalso())["ok"] is True
    assert v.read_bytes() == VICTIMA
    assert not os.path.islink(r.dbs)


def test_quitar_no_sigue_enlaces(tmp_path):
    r = rutas(tmp_path)
    v = victima(tmp_path)
    os.symlink(v, r.omitido)
    os.symlink(v, r.alert)
    assert aplicar([], r, SistemaFalso(), vaciar=True)["ok"] is True
    assert v.read_bytes() == VICTIMA


def test_rollback_no_copia_el_destino_de_un_enlace(tmp_path, monkeypatch):
    # Un enlace en el fichero de datos hacia un fichero de root no debe acabar
    # copiado (y legible por telemetry) al restaurar "la configuración anterior".
    r = rutas(tmp_path)
    secreto = tmp_path / "shadow"
    secreto.write_bytes(b"root:$6$hash")
    os.symlink(secreto, r.dbs)
    monkeypatch.setattr(aplicar_config.generar_config_oracle, "main", lambda argv: 1)
    assert aplicar([entrada()], r, SistemaFalso())["ok"] is False
    assert not os.path.lexists(r.dbs) or b"root:" not in open(r.dbs, "rb").read()
    assert secreto.read_bytes() == b"root:$6$hash"


def _directorio_enlace(tmp_path):
    """telemetry cambia el directorio de datos por un enlace a uno de root."""
    real = tmp_path / "de_root"
    real.mkdir()
    (real / "oracle-databases.yaml").write_bytes(b"databases:\n  secreto_de_root:\n")
    enlace = tmp_path / "oracle-exporter"
    os.symlink(real, enlace)
    return real, enlace


def test_leer_no_sigue_un_enlace_en_el_fichero_ni_en_el_directorio(tmp_path):
    real, enlace = _directorio_enlace(tmp_path)
    with pytest.raises(OSError):
        generar_config_oracle.leer_sin_enlaces(str(enlace / "oracle-databases.yaml"))
    os.symlink(real / "oracle-databases.yaml", tmp_path / "f.yaml")
    with pytest.raises(OSError):
        generar_config_oracle.leer_sin_enlaces(str(tmp_path / "f.yaml"))
    (tmp_path / "normal.yaml").write_bytes(b"ok")
    assert generar_config_oracle.leer_sin_enlaces(str(tmp_path / "normal.yaml")) == b"ok"
    with pytest.raises(FileNotFoundError):
        generar_config_oracle.leer_sin_enlaces(str(tmp_path / "no-existe.yaml"))


def test_generador_no_lee_a_traves_de_un_directorio_enlace(tmp_path, capsys):
    _, enlace = _directorio_enlace(tmp_path)
    r = rutas(tmp_path)
    codigo = generar_config_oracle.main([str(enlace / "oracle-databases.yaml"), r.base,
                                         r.toml, str(tmp_path / "salida"), r.alert])
    assert codigo == 1
    assert "secreto_de_root" not in capsys.readouterr().err


def test_servicio_no_lee_a_traves_de_un_directorio_enlace(tmp_path):
    import servicio_config
    _, enlace = _directorio_enlace(tmp_path)

    class R:
        dbs = str(enlace / "oracle-databases.yaml")

    assert servicio_config._leer_existentes(R) == []


def test_aplicar_no_lee_el_anterior_a_traves_de_un_directorio_enlace(tmp_path):
    _, enlace = _directorio_enlace(tmp_path)
    assert aplicar_config._leer_bytes(str(enlace / "oracle-databases.yaml")) is None


def test_leer_un_fifo_no_se_queda_colgado(tmp_path, capsys):
    fifo = tmp_path / "oracle-databases.yaml"
    os.mkfifo(fifo)
    with pytest.raises(FileNotFoundError):
        generar_config_oracle.leer_sin_enlaces(str(fifo))
    assert "no es un fichero normal" in capsys.readouterr().err
    assert aplicar_config._leer_bytes(str(fifo)) is None


def test_wizard_pendiente_con_un_fifo(tmp_path):
    r = rutas(tmp_path)
    os.mkfifo(r.dbs)
    assert aplicar_config.wizard_pendiente(r) is True


def test_borrar_y_chown_no_siguen_un_directorio_cambiado_por_un_enlace(tmp_path, monkeypatch):
    real, enlace = _directorio_enlace(tmp_path)
    aplicar_config._borrar(str(enlace / "oracle-databases.yaml"))
    assert (real / "oracle-databases.yaml").exists()
    llamadas = []
    monkeypatch.setattr(os, "chown", lambda *a, **k: llamadas.append((a, k)))
    pwd = pytest.importorskip("pwd")

    class Usuario:
        pw_uid, pw_gid = 4242, 4242

    monkeypatch.setattr(pwd, "getpwnam", lambda nombre: Usuario)
    aplicar_config._chown_telemetry(str(enlace / "oracle-databases.yaml"))
    assert llamadas == []
    # en un directorio normal, por descriptor y sin seguir enlaces
    (tmp_path / "f").write_bytes(b"x")
    aplicar_config._chown_telemetry(str(tmp_path / "f"))
    (args, kwargs), = llamadas
    assert args[0] == "f" and args[1:] == (4242, 4242)
    assert kwargs["follow_symlinks"] is False and isinstance(kwargs["dir_fd"], int)
