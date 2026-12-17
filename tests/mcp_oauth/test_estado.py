# Tests del estado persistente de pulse-oauth: renovaciones gastadas y «no válido antes de».
# Ejecutar desde la raíz del repo:  python -m pytest tests/mcp_oauth -q
import os
import stat
import sys
import threading

import pytest

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(RAIZ, "configs", "mcp-oauth"))

from pulse_oauth import __main__ as principal  # noqa: E402
from pulse_oauth.estado import TODOS, EstadoTokens  # noqa: E402


@pytest.fixture
def fichero(tmp_path):
    return str(tmp_path / "pulse-oauth" / "estado.db")


def test_renovacion_un_solo_uso(fichero):
    e = EstadoTokens(fichero)
    assert e.gastar("j1", 2000, ahora=1000) is True
    assert e.gastar("j1", 2000, ahora=1000) is False
    # Caducado se purga (el token ya no vale por su exp)
    assert e.gastar("j1", 2000, ahora=2001) is True


@pytest.mark.parametrize("jti", [None, "", 7])
def test_jti_no_valido(fichero, jti):
    assert EstadoTokens(fichero).gastar(jti, 2000, ahora=1000) is False


def test_gastados_sobreviven_al_reinicio(fichero):
    e = EstadoTokens(fichero)
    assert e.gastar("j1", 9e9) is True
    e.cerrar()
    assert EstadoTokens(fichero).gastar("j1", 9e9) is False


def test_gastar_en_paralelo_solo_uno_gana(fichero):
    e = EstadoTokens(fichero)
    resultados = []
    hilos = [threading.Thread(target=lambda: resultados.append(e.gastar("j1", 9e9))) for _ in range(20)]
    for h in hilos:
        h.start()
    for h in hilos:
        h.join()
    assert resultados.count(True) == 1


@pytest.mark.skipif(os.name == "nt", reason="permisos POSIX")
def test_permisos_600(fichero):
    EstadoTokens(fichero)
    assert stat.S_IMODE(os.stat(fichero).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(os.path.dirname(fichero)).st_mode) == 0o700


@pytest.mark.skipif(os.name == "nt", reason="permisos POSIX")
def test_permisos_600_aunque_existiera_abierto(fichero):
    os.makedirs(os.path.dirname(fichero))
    with open(fichero, "w"):
        pass
    os.chmod(fichero, 0o644)
    EstadoTokens(fichero)
    assert stat.S_IMODE(os.stat(fichero).st_mode) == 0o600


def test_no_valido_antes(fichero):
    e = EstadoTokens(fichero)
    assert e.no_valido_antes("uxiop") == 0
    assert e.invalidar("uxiop", 1000) is True
    # Sin distinguir mayúsculas, como Grafana
    assert e.no_valido_antes("UXIOP") == 1000
    # Nunca retrocede
    assert e.invalidar("uxiop", 500) is False
    assert e.no_valido_antes("uxiop") == 1000
    assert e.invalidar("uxiop", 2000) is True
    assert e.no_valido_antes("uxiop") == 2000
    # No afecta a otros
    assert e.no_valido_antes("otro") == 0


def test_no_valido_antes_de_todos(fichero):
    e = EstadoTokens(fichero)
    e.invalidar("uxiop", 1000)
    e.invalidar(TODOS, 3000)
    assert e.no_valido_antes("uxiop") == 3000
    assert e.no_valido_antes("otro") == 3000
    e.invalidar("uxiop", 4000)
    assert e.no_valido_antes("uxiop") == 4000


def test_no_valido_antes_sobrevive_al_reinicio(fichero):
    EstadoTokens(fichero).invalidar("uxiop", 1000)
    assert EstadoTokens(fichero).no_valido_antes("uxiop") == 1000


def test_revocar_por_linea_de_ordenes(fichero, capsys):
    EstadoTokens(fichero).cerrar()
    assert principal.revocar(["uxiop"], fichero) == 0
    assert "uxiop" in capsys.readouterr().out
    assert EstadoTokens(fichero).no_valido_antes("uxiop") > 0
    assert EstadoTokens(fichero).no_valido_antes("otro") == 0
    assert principal.revocar(["--todos"], fichero) == 0
    assert EstadoTokens(fichero).no_valido_antes("otro") > 0


@pytest.mark.parametrize("argumentos", [[], [""], ["a", "b"]])
def test_revocar_uso(fichero, argumentos, capsys):
    assert principal.revocar(argumentos, fichero) == 2
    assert "Uso" in capsys.readouterr().err


def test_revocar_sin_directorio(tmp_path, capsys):
    assert principal.revocar(["uxiop"], str(tmp_path / "no" / "estado.db")) == 1
    assert "no ha arrancado" in capsys.readouterr().err


def test_main_despacha_revocar(monkeypatch):
    llamadas = []
    monkeypatch.setattr(principal, "revocar", lambda a: llamadas.append(a) or 0)
    assert principal.main({}, ["revocar", "uxiop"]) == 0
    assert llamadas == [["uxiop"]]
    assert principal.main({}, ["otra"]) == 2
