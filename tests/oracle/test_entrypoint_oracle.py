# Tests del bloque de Oracle del entrypoint frente a enlaces simbólicos.
# El entrypoint corre como root antes de arrancar los servicios; los ficheros
# que toca están en directorios de telemetry, que pudo dejar enlaces plantados
# en una ejecución anterior. Ejecutar:  python -m pytest tests/oracle -q
import os
import re

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def bloque_oracle():
    with open(os.path.join(RAIZ, "entrypoint.sh"), encoding="utf-8") as f:
        texto = f.read().replace("\r\n", "\n")
    inicio = texto.index("ORA_DBS=/data/oracle-exporter/oracle-databases.yaml")
    fin = texto.index("chown -R telemetry:telemetry /run/oracle-exporter", inicio)
    return texto[inicio:fin]


def test_un_enlace_en_el_fichero_de_datos_se_quita_antes_de_usarlo():
    b = bloque_oracle()
    quitar = re.search(r'if \[ -L "\$ORA_DBS" \]; then\n(.*\n)*?\s*rm -f "\$ORA_DBS"', b)
    assert quitar, "falta quitar $ORA_DBS cuando es un enlace"
    assert quitar.start() < b.index("install "), "debe quitarse antes de la migración"
    assert quitar.start() < b.index('chown -h telemetry:telemetry "$ORA_DBS"'), \
        "debe quitarse antes del chown"


def test_chown_del_fichero_de_datos_no_sigue_enlaces():
    b = bloque_oracle()
    for linea in b.splitlines():
        if re.search(r'\bchown\b[^#\n]*"\$ORA_DBS"', linea):
            assert "chown -h" in linea, linea.strip()


def test_targets_los_escribe_telemetry():
    # /etc/alloy es de telemetry: root no escribe en él con una redirección.
    b = bloque_oracle()
    assert not re.search(r'>\s*"\$ORA_(ALERT_)?TARGETS"', b), "root escribe un target"
    assert b.count('escribir_como_telemetry "$ORA_TARGETS"') >= 2
