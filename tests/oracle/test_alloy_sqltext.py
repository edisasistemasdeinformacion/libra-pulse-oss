# Texto completo de las SQL: Alloy lo lee y lo manda a Loki.
# Ejecutar desde la raíz del repo:  python -m pytest tests/oracle -q
import os
import re

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def _leer(*ruta):
    with open(os.path.join(RAIZ, *ruta), encoding="utf-8") as f:
        return f.read()


def _bloque(texto, cabecera):
    inicio = texto.index(cabecera)
    fin = texto.find("\n}\n", texto.index("{", inicio))
    return texto[inicio:fin]


def test_alloy_sqltext_lee_los_destinos_y_manda_el_texto():
    alloy = _leer("configs", "alloy", "config.alloy").replace("\r\n", "\n")
    assert 'files = ["/etc/alloy/oracle-sqltext-targets.json"]' in alloy
    proceso = alloy[alloy.index('loki.process "oracle_sqltext"'):]
    proceso = proceso[:proceso.index("\n}\n")]
    for clave in ("sql_id", "origen", "longitud", "truncado", "credenciales_tapadas"):
        assert re.search(r"stage\.structured_metadata \{[^}]*\b" + clave + r" ", proceso), clave
    assert 'source = "texto"' in proceso
    assert "RFC3339Nano" in proceso
    labels = re.search(r"stage\.labels \{\s*values = \{([^}]*)\}", proceso).group(1)
    assert "database" in labels and "sql_id" not in labels
    assert "forward_to = [loki.write.default.receiver]" in proceso


def test_entrypoint_prepara_los_destinos_sqltext():
    entrypoint = _leer("entrypoint.sh").replace("\r\n", "\n")
    assert "ORA_SQLTEXT_TARGETS=/etc/alloy/oracle-sqltext-targets.json" in entrypoint
    # /etc/alloy es de telemetry: lo escribe telemetry, no root
    assert "echo '[]' | escribir_como_telemetry \"$ORA_SQLTEXT_TARGETS\"" in entrypoint
    assert '"$ORA_ALERT_TARGETS" "$ORA_SQLTEXT_TARGETS"; then' in entrypoint
    assert entrypoint.count('"$ORA_SQLTEXT_TARGETS"') >= 4  # vacío, generar, fallo y chown
