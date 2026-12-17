# Pulse en entornos compartidos — Plan de implementación

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Un Pulse vigila N PDB en uno o varios CDB, leyendo las métricas de instancia y el `alert.log` del CDB una sola vez por CDB, con filtros por CDB e instalación.

**Architecture:** Un script Python sin dependencias (`generar_config_oracle.py`), llamado desde `entrypoint.sh`, lee `oracle-databases.yaml` del cliente y genera tres ficheros: la config del exporter (sin claves propias de Pulse y con `labels:`), el catálogo TOML con `databases = [...]` por métrica y la lista de ficheros `alert-*.log` que Alloy debe leer. Grafana añade las variables `cdb` e `instalacion`.

**Tech Stack:** Python 3.12 (stdlib, ya en la imagen), `oracledb_exporter` 2.5.3, Alloy, Grafana provisioning (JSON/YAML), Oracle 19c/26ai.

**Spec:** `docs/superpowers/specs/2026-12-14-pulse-entornos-compartidos-design.md`

## Global Constraints

- Claves nuevas por entrada de `oracle-databases.yaml`: `cdb`, `tipo` (`pdb` | `cdb`, por defecto `pdb`), `codigo_instalacion_erp`. Ninguna llega al exporter.
- Labels publicados: `cdb` (si la entrada no tiene `cdb`, vale el nombre de la entrada) y `libra_codigo_instalacion` (vacío si no hay código; vacío siempre en `tipo: cdb`).
- Métricas de instancia: `instancia`, `so`, `so_tiempo` y la parte de procesos de `limites`. El resto, de PDB (incluida la parte de sesiones de `limites`).
- Lector de instancia por CDB: la entrada `tipo: cdb` si existe; si no, la primera entrada de ese `cdb` en el orden del fichero.
- Un fichero actual sin claves nuevas debe producir el mismo comportamiento que hoy (mismas series y mismo `alert.log`; solo se añaden los labels `cdb` y `libra_codigo_instalacion`).
- Error de validación → aviso `[entrypoint] AVISO: …` y Oracle desactivado; el resto de Pulse arranca.
- Usuario `C##`: `CONTAINER=ALL` + `SET CONTAINER_DATA=ALL CONTAINER=CURRENT`; grants solo en root.
- Ficheros `.sql` nuevos: Windows-1252, CRLF, sin BOM. SQL Oracle tradicional, comentarios en español.
- Ficheros existentes: preservar codificación y finales de línea (editar con Python leyendo/escribiendo bytes si tienen CRLF).
- Commits sin `Co-Authored-By` ni marcas de generación; PR a `beta` sin pie "Generated with".

## Review Focus

1. Contraseña con `#`, `:` o comillas en el YAML del cliente → el generador no debe tocar esa línea (se copia tal cual). Test en Task 1.
2. YAML con CRLF, tabuladores o comentarios entre entradas → mismo resultado que con LF. Test en Task 1.
3. Entrada `tipo: cdb` sin ningún PDB de su `cdb` → válido: solo lee instancia y su `alert.log`. Test en Task 2.
4. Dos entradas con el mismo `cdb` y sin `tipo: cdb`, y otra entrada suelta sin `cdb` → dos lectores de instancia (el primero del grupo y la suelta). Test en Task 2.
5. Nombre de entrada con guion o mayúsculas (`DESA-LATEST`) → el fichero de alert es `alert-DESA-LATEST.log` tal cual. Test en Task 3.

---

### Task 1: Generador — lectura, validación y config del exporter

**Files:**
- Create: `configs/oracle/generar_config_oracle.py`
- Test: `tests/oracle/test_generar_config_oracle.py`

**Interfaces:**
- Produces:
  - `@dataclass Base: nombre: str; cdb: str; tipo: str; codigo: str` (`cdb` ya resuelto: nombre de la entrada si no venía).
  - `leer_bases(texto: str) -> list[Base]` — entradas bajo `databases:` en orden.
  - `validar(bases: list[Base]) -> list[str]` — mensajes de error; lista vacía = válido.
  - `config_exporter(texto: str, bases: list[Base], base_yaml: str) -> str` — YAML del cliente sin las líneas `cdb:`, `tipo:`, `codigo_instalacion_erp:`, con un bloque `    labels:` por entrada (`cdb`, `libra_codigo_instalacion`) y `base_yaml` concatenado al final.

Parser por líneas (sin PyYAML): normaliza CRLF; entrada = línea con 2 espacios de sangría y `nombre:` sin valor; propiedad = 4 espacios. Valores entre comillas simples o dobles se desentrecomillan solo para las tres claves propias.

- [ ] **Step 1: Write the failing tests**

```python
YAML_3 = """databases:
  desa_latest:
    username: PULSE_MON
    password: "a#b:c"
    url: srv:1521/DESA_LATEST
    cdb: cdb1
    codigo_instalacion_erp: "110001:90527"
  # comentario
  cdb1:
    username: C##PULSE_MON
    password: x
    url: srv:1521/CDB
    tipo: cdb
    cdb: cdb1
"""
def test_leer_bases_resuelve_cdb_y_codigo():
    b = leer_bases(YAML_3)
    assert [(x.nombre, x.cdb, x.tipo, x.codigo) for x in b] == [
        ("desa_latest", "cdb1", "pdb", "110001:90527"), ("cdb1", "cdb1", "cdb", "")]
def test_sin_claves_nuevas_cdb_es_el_nombre():
    assert leer_bases("databases:\n  libra:\n    url: h:1/S\n")[0].cdb == "libra"
def test_crlf_igual_que_lf():
    assert leer_bases(YAML_3.replace("\n", "\r\n")) == leer_bases(YAML_3)
def test_validar_errores():
    assert validar([Base("a", "c", "otro", "")])            # tipo inválido
    assert validar([Base("a", "c", "cdb", ""), Base("b", "c", "cdb", "")])  # dos cdb
    assert validar([]) == ["no hay bases de datos"]
def test_config_exporter_quita_claves_y_pone_labels():
    out = config_exporter(YAML_3, leer_bases(YAML_3), "metrics: {}\n")
    assert "codigo_instalacion_erp" not in out and "tipo:" not in out
    assert '    password: "a#b:c"' in out
    assert "    labels:\n      cdb: \"cdb1\"\n      libra_codigo_instalacion: \"110001:90527\"" in out
    assert out.rstrip().endswith("metrics: {}")
    assert out.count("    labels:") == 2
```

- [ ] **Step 2: Run to verify it fails**

Run: `python -m pytest tests/oracle -q` (pytest en el Python local; los tests importan el módulo añadiendo `configs/oracle` a `sys.path`)
Expected: FAIL — `ModuleNotFoundError: generar_config_oracle`.

- [ ] **Step 3: Implement `Base`, `leer_bases`, `validar`, `config_exporter` in `configs/oracle/generar_config_oracle.py`**

Errores de `validar` (texto exacto, uno por problema): `"no hay bases de datos"`, `"<nombre>: tipo '<x>' no válido (pdb|cdb)"`, `"cdb '<c>': más de una entrada tipo: cdb"`, `"<nombre>: la clave labels la pone Pulse"` (si el cliente escribe `labels:`).

- [ ] **Step 4: Run tests — PASS**

- [ ] **Step 5: Commit** `feat(oracle): generador de config del exporter para varios PDB`

---

### Task 2: Generador — catálogo por grupos y partición de `limites`

**Files:**
- Modify: `configs/oracle/oracle-metrics.toml` (marca `# grupo: instancia` en la línea inmediatamente anterior a `[[metric]]` de `instancia`, `so`, `so_tiempo`; `limites` partido en dos `[[metric]]` con `context = "limites"`: procesos+procesos_limite marcado instancia, sesiones+sesiones_limite sin marca). Fichero con CRLF/LF tal como esté: preservar.
- Modify: `configs/oracle/generar_config_oracle.py`
- Test: `tests/oracle/test_generar_config_oracle.py`

**Interfaces:**
- Consumes: `Base`, `leer_bases` (Task 1).
- Produces:
  - `lectores(bases) -> tuple[list[str], list[str]]` — `(instancia, pdb)` nombres en orden del fichero.
  - `catalogo(toml: str, bases) -> str` — añade tras cada `[[metric]]` la línea `databases = [...]` del grupo; omite la línea cuando la lista contiene todas las entradas; `databases = []` si está vacía.

- [ ] **Step 1: Failing tests**

```python
def test_lectores_con_cdb():
    assert lectores(leer_bases(YAML_3)) == (["cdb1"], ["desa_latest"])
def test_lectores_sin_c_mayus():  # Review Focus 4
    y = "databases:\n  a:\n    cdb: k\n  b:\n    cdb: k\n  suelta:\n    url: x\n"
    assert lectores(leer_bases(y)) == (["a", "suelta"], ["a", "b", "suelta"])
def test_solo_cdb_sin_pdb():  # Review Focus 3
    y = "databases:\n  r:\n    tipo: cdb\n    cdb: r\n"
    assert lectores(leer_bases(y)) == (["r"], [])
def test_catalogo_una_bd_igual_que_hoy():
    toml = open(RUTA_TOML, encoding="utf-8").read()
    assert "databases =" not in catalogo(toml, leer_bases("databases:\n  libra:\n    url: x\n"))
def test_catalogo_reparte():
    out = catalogo(open(RUTA_TOML, encoding="utf-8").read(), leer_bases(YAML_3))
    assert bloque(out, "so_tiempo").count('databases = ["cdb1"]') == 1
    assert 'databases = ["desa_latest"]' in bloque(out, "top_sql")
    assert [l for l in bloques(out, "limites")] == [  # dos bloques limites
        ('procesos', '["cdb1"]'), ('sesiones', '["desa_latest"]')]
def test_catalogo_pdb_vacio():
    out = catalogo(open(RUTA_TOML, encoding="utf-8").read(),
                   leer_bases("databases:\n  r:\n    tipo: cdb\n    cdb: r\n"))
    assert "databases = []" in bloque(out, "top_sql")
```

(`bloque`/`bloques` son helpers del test que extraen el texto de cada `[[metric]]` por `context`.)

- [ ] **Step 2: Run — FAIL**
- [ ] **Step 3: Marcar el TOML (por `context`, no por comentarios vecinos) e implementar `lectores` y `catalogo`**
- [ ] **Step 4: Run — PASS**
- [ ] **Step 5: Commit** `feat(oracle): métricas de instancia una vez por CDB`

---

### Task 3: Generador — ficheros de `alert.log` y `main`

**Files:**
- Modify: `configs/oracle/generar_config_oracle.py`
- Test: `tests/oracle/test_generar_config_oracle.py`

**Interfaces:**
- Consumes: Tasks 1–2.
- Produces:
  - `destinos_alert(bases) -> list[dict]` — formato `discovery.file`: `{"targets": ["localhost"], "labels": {"__path__": "/data/oracle-exporter/alert/alert-<nombre>.log", "job": "oracle-alert", "cdb": ..., "libra_codigo_instalacion": ...}}`. Si el `cdb` tiene entrada `tipo: cdb`, solo esa; si no, una por entrada.
  - `main(argv: list[str]) -> int` — `generar_config_oracle.py <databases.yaml> <base.yaml> <metrics.toml> <dir_salida> <alert_targets.json>`; escribe `<dir_salida>/config.yaml` (umask 077) y `<dir_salida>/oracle-metrics.toml`, y el JSON. Devuelve 0; 2 con errores de validación (cada error a stderr con prefijo `[oracle] `), sin escribir nada.
  - `config.yaml` apunta `metrics.default` a `<dir_salida>/oracle-metrics.toml` (sustituye la ruta de `base.yaml`).

- [ ] **Step 1: Failing tests**

```python
def test_alert_con_cdb_solo_root():
    d = destinos_alert(leer_bases(YAML_3))
    assert [x["labels"]["__path__"] for x in d] == ["/data/oracle-exporter/alert/alert-cdb1.log"]
def test_alert_sin_cdb_uno_por_entrada():  # Review Focus 5
    d = destinos_alert(leer_bases("databases:\n  DESA-LATEST:\n    url: x\n"))
    assert d[0]["labels"]["__path__"].endswith("alert-DESA-LATEST.log")
    assert d[0]["labels"]["cdb"] == "DESA-LATEST"
def _args(tmp_path, yaml_txt):
    (tmp_path / "db.yaml").write_text(yaml_txt)
    (tmp_path / "base.yaml").write_text("metrics:\n  default: /opt/x.toml\n")
    return [str(tmp_path / "db.yaml"), str(tmp_path / "base.yaml"), RUTA_TOML,
            str(tmp_path / "out"), str(tmp_path / "t.json")]
def test_main_invalido_no_escribe(tmp_path):
    assert main(_args(tmp_path, "databases:\n  a:\n    tipo: otro\n")) == 2
    assert not (tmp_path / "out" / "config.yaml").exists()
    assert not (tmp_path / "t.json").exists()
def test_main_ok(tmp_path):
    assert main(_args(tmp_path, YAML_3)) == 0
    cfg = (tmp_path / "out" / "config.yaml").read_text()
    assert "default: " + str(tmp_path / "out" / "oracle-metrics.toml") in cfg
    assert json.loads((tmp_path / "t.json").read_text())[0]["labels"]["cdb"] == "cdb1"
```

- [ ] **Step 2: Run — FAIL**
- [ ] **Step 3: Implement**
- [ ] **Step 4: Run — PASS (toda la batería de Tasks 1–3)**
- [ ] **Step 5: Commit** `feat(oracle): lista de alert.log por CDB`

---

### Task 4: Integración en la imagen (entrypoint, Alloy, Dockerfile)

**Files:**
- Modify: `entrypoint.sh` (bloque Oracle, ~líneas 254-282): sustituir la concatenación `sed … && cat oracle-exporter-base.yaml > $ORA_CFG` por `python3 /opt/oracle-exporter/generar_config_oracle.py "$ORA_DBS" /opt/oracle-exporter/oracle-exporter-base.yaml /opt/oracle-exporter/oracle-metrics.toml /run/oracle-exporter /etc/alloy/oracle-alert-targets.json`; si devuelve ≠ 0 → `AVISO … Oracle desactivado`, `[]` en ambos JSON de destinos. Inicializar `/etc/alloy/oracle-alert-targets.json` a `[]` junto a `oracle-targets.json` y añadirlo al `chown`.
- Modify: `configs/alloy/config.alloy` sección 10: `discovery.file "oracle_alert" { files = ["/etc/alloy/oracle-alert-targets.json"] }` y `local.file_match "oracle_alert" { path_targets = discovery.file.oracle_alert.targets … }`. Los labels `cdb` y `libra_codigo_instalacion` llegan del target; actualizar el comentario de la sección.
- Modify: `Dockerfile` líneas 107-112: copiar `generar_config_oracle.py` a `/opt/oracle-exporter/` (incluido en el `sed -i 's/\r//'`).
- Modify: `configs/oracle/oracle-exporter-base.yaml`: comentario de cabecera (lo genera el script, no un `cat`).

- [ ] **Step 1: Build local** con el patrón `Dockerfile.prueba` (COPY del repo en lugar del zip) → imagen `libra_pulse:compartido`.
- [ ] **Step 2: Arrancar con el `oracle-databases.yaml` actual de pruebas (una entrada, sin claves nuevas)** contra la BD local. Expected: `oracledb_up{database="libra",cdb="libra",libra_codigo_instalacion=""} 1`, mismo número de series `oracledb_` que con `beta-91` (±5 %), `alert-libra.log` llega a Loki.
- [ ] **Step 3: Arrancar con `tipo: otro`** → log `[entrypoint] AVISO`, `supervisorctl status` con el resto RUNNING.
- [ ] **Step 4: Commit** `feat(oracle): el entrypoint genera la config con generar_config_oracle.py`

---

### Task 5: Usuario `C##PULSE_MON` y publicación de scripts

**Files:**
- Create: `docs/oracle/scripts/crear_usuario_pulse_cdb.sql` (Windows-1252, CRLF, sin BOM): `CREATE USER C##PULSE_MON IDENTIFIED BY "&clave" CONTAINER=ALL`; `GRANT CREATE SESSION` y `SELECT` sobre `V_$INSTANCE`, `V_$PROCESS`, `V_$PARAMETER`, `V_$OSSTAT`, `V_$DIAG_ALERT_EXT` con `CONTAINER=CURRENT`; `ALTER USER C##PULSE_MON SET CONTAINER_DATA=ALL CONTAINER=CURRENT`; comprobación final `SELECT con_id, COUNT(*) FROM v$diag_alert_ext GROUP BY con_id` (comentada como verificación). Cabecera: ejecutar como SYS en `CDB$ROOT`; qué ve y qué no.
- Modify: `.github/workflows/release.yml` paso "S3 | Plantilla Oracle": subir también `docs/oracle/scripts/crear_usuario_pulse.sql` y `crear_usuario_pulse_cdb.sql` a `assets/oracle/`.
- Modify: `configs/oracle/oracle-databases.yaml`: documentar `cdb`, `tipo`, `codigo_instalacion_erp` con el ejemplo del spec 5.1 comentado (la entrada activa sigue igual, con `CAMBIAR`).

- [ ] **Step 1:** Ejecutar el script en la BD local (playground) como SYS en root. Expected: la consulta de verificación devuelve filas de `CON_ID` 1 y de los PDB (`LIBRA`, `REPOSITORIO`).
- [ ] **Step 2:** `file -i` del `.sql` → `charset=…` no UTF-8 con BOM; `grep -c $'\r'` = nº de líneas.
- [ ] **Step 3:** YAML de `release.yml` válido (`yaml.safe_load`).
- [ ] **Step 4: Commit** `feat(oracle): usuario C##PULSE_MON y scripts publicados en assets`

---

### Task 6: Grafana — variables `cdb` e `instalacion`, paneles y alertas

**Files:**
- Modify: `configs/grafana/provisioning/dashboards-oracle/*.json` (5 dashboards). Editar con Python (`json.load`/`json.dump` con `ensure_ascii=False, indent=2`), preservando finales de línea.
- Modify: `configs/grafana/provisioning/alerting/oracle-alertas.yaml`

Cambios:
- Variables nuevas antes de `database`: `cdb` = `label_values(oracledb_up, cdb)`; `instalacion` = `label_values(oracledb_up{cdb=~"$cdb"}, libra_codigo_instalacion)` (incluye "All"). `database` = `label_values(oracledb_sysstat_valor{cdb=~"$cdb", libra_codigo_instalacion=~"$instalacion"}, database)` (excluye la conexión `C##`).
- Paneles con `oracledb_instancia_*`, `oracledb_so_*`, `oracledb_limites_procesos*`: selector `{cdb=~"$cdb"}` en lugar de `{database=~"$database"}`.
- Paneles de `alert.log` (`oracle-incidencias`): añadir `cdb=~"$cdb"` al selector Loki.
- Alerta `oracle-procesos-limite` (o la que use `oracledb_limites_procesos`): `max by (cdb) (…)`. La de sesiones: sin cambios.

- [ ] **Step 1:** Script de comprobación en el scratchpad que recorra los JSON y falle si algún `expr` con métricas de instancia sigue filtrando por `database`, o si algún dashboard no tiene las variables `cdb` e `instalacion`. Run → FAIL.
- [ ] **Step 2:** Aplicar cambios. Run → PASS.
- [ ] **Step 3:** Commit `feat(grafana): filtros por CDB e instalación en los dashboards de Oracle`

---

### Task 7: Prueba de extremo a extremo con dos PDB y `C##`, y documentación

**Files:**
- Modify: `docs/oracle/metricas-oracle-pulse.md`: apartado 15 nuevo "Entornos compartidos" (resumen del spec, medición del `C##`, cómo medir la carga con N PDB); marcar en el apartado 8 "Probar … varias BD en el mismo Pulse" y "Revisión 10".
- Modify: `README.md`: sección Oracle — claves nuevas y script `C##`.

- [ ] **Step 1:** En la BD local crear `PULSE_MON` en `REPOSITORIO` (ya existe en `LIBRA`) y `C##PULSE_MON` (Task 5). `oracle-databases.yaml` con `libra` y `repositorio` (`cdb: local`, códigos distintos) y `raiz` (`tipo: cdb`, `cdb: local`).
- [ ] **Step 2:** Comprobar en Prometheus: `count(oracledb_so_tiempo_cs) by (database)` → solo `raiz`; `count(oracledb_top_sql_ejecuciones) by (database)` (o la métrica de `top_sql` que exista) → `libra` y `repositorio`; `oracledb_limites_sesiones` → dos series; `oracledb_limites_procesos` → una.
- [ ] **Step 3:** Loki: `count_over_time({job="oracle-alert"}[1h]) by (database)` → solo `raiz`.
- [ ] **Step 4:** Quitar `raiz` y reiniciar: instancia desde `libra` (primero del grupo), alert de `libra` y `repositorio`.
- [ ] **Step 5:** Grafana: los 5 dashboards cargan, `database` no lista `raiz`, filtro de instalación funciona.
- [ ] **Step 6:** Commit docs y PR a `beta` (sin pie de generación).
