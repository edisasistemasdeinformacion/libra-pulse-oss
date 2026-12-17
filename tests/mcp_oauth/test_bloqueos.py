# Tests del bloqueo por intentos fallidos de pulse-oauth.
# Ejecutar desde la raíz del repo:  python -m pytest tests/mcp_oauth -q
import os
import sys

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(RAIZ, "configs", "mcp-oauth"))

from pulse_oauth.bloqueos import Bloqueos  # noqa: E402


def test_bloqueo():
    b = Bloqueos(max_fallos=5, ventana=900, espera=900)
    for i in range(4):
        b.fallo("u", ahora=1000 + i)
        assert not b.bloqueado("u", ahora=1000 + i)
    b.fallo("u", ahora=1004)
    assert b.bloqueado("u", ahora=1005)
    assert b.bloqueado("u", ahora=1004 + 899)
    assert not b.bloqueado("u", ahora=1004 + 900)


def test_acierto_limpia():
    b = Bloqueos(max_fallos=2)
    b.fallo("u", ahora=1)
    b.fallo("u", ahora=2)
    assert b.bloqueado("u", ahora=3)
    b.acierto("u")
    assert not b.bloqueado("u", ahora=3)


def test_fallos_fuera_de_ventana_no_cuentan():
    b = Bloqueos(max_fallos=3, ventana=100, espera=100)
    b.fallo("u", ahora=0)
    b.fallo("u", ahora=10)
    b.fallo("u", ahora=150)
    assert not b.bloqueado("u", ahora=151)


def test_intentar_reserva_en_paralelo():
    b = Bloqueos(max_fallos=5, ventana=900, espera=900)
    # 5 reservas sin cerrar agotan el cupo: la sexta no pasa aunque aún no haya ningún fallo
    assert all(b.intentar("u", ahora=1000) for _ in range(5))
    assert not b.intentar("u", ahora=1000)
    assert not b.bloqueado("u", ahora=1000)
    for _ in range(5):
        b.fallo("u", ahora=1001)
    assert b.bloqueado("u", ahora=1002)
    assert not b.intentar("u", ahora=1002)
    assert b.intentar("u", ahora=1001 + 900)


def test_intentar_todo_o_nada():
    b = Bloqueos(max_fallos=1)
    b.fallo("ip", ahora=1)
    assert not b.intentar("login", "ip", ahora=2)
    # La clave libre no se ha quedado con una reserva
    assert b.intentar("login", ahora=2)


def test_liberar_y_acierto_cierran_la_reserva():
    b = Bloqueos(max_fallos=1)
    assert b.intentar("a", "b", ahora=1)
    b.acierto("a")
    b.liberar("b")
    assert b.intentar("a", "b", ahora=2)
    b.liberar("a")
    b.liberar("b")
    b.liberar("b")  # liberar de más no deja la cuenta en negativo
    assert b.intentar("b", ahora=3) and not b.intentar("b", ahora=3)


def test_purga_respeta_reservas():
    b = Bloqueos(max_fallos=1, ventana=10, espera=10)
    assert b.intentar("u", ahora=0)
    b.fallo("otra", ahora=1000)  # purga
    assert not b.intentar("u", ahora=1000)


def test_claves_independientes():
    b = Bloqueos(max_fallos=1)
    b.fallo("a", ahora=1)
    assert b.bloqueado("a", ahora=2)
    assert not b.bloqueado("b", ahora=2)


def test_purga_claves_viejas():
    b = Bloqueos(max_fallos=5, ventana=100, espera=100)
    for i in range(50):
        b.fallo(f"k{i}", ahora=0)
    b.fallo("nueva", ahora=1000)
    assert len(b._estado) == 1
