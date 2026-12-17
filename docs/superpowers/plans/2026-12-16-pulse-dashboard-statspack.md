# Dashboard Oracle · Statspack y texto completo de SQL — plan de implementación

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Dashboard nuevo «Oracle · Statspack» con las secciones del informe Statspack a partir de vistas `v$` (30 días en Prometheus) y el texto completo de cada SQL en Loki, con las credenciales tapadas, para que soporte y el MCP de Pulse investiguen un problema de hace días.

**Architecture:** El exporter de Oracle añade consultas nuevas al catálogo `oracle-metrics.toml`. Un programa nuevo de Supervisor, `sql-texto` (Python estándar + sqlplus), cada 5 minutos pregunta a Prometheus qué `sql_id` se han visto, lee su texto completo (memoria de Oracle y, de respaldo, Statspack), tapa las credenciales y lo escribe en un fichero JSON por línea que Alloy manda a Loki. Grafana muestra las cifras y el texto en Oracle · Statspack y en Oracle · SQL.

**Tech Stack:** Python 3.12 (stdlib), sqlplus del Instant Client 23.26, oracledb_exporter 2.5.3 (TOML), Grafana Alloy, Loki, Prometheus, Grafana 13 (JSON de dashboards), Supervisor, pytest.

**Spec:** `docs/superpowers/specs/2026-12-15-pulse-dashboard-statspack-design.md` (aprobado por el usuario el 16-12-2026).

## Antes de empezar

- Esta rama va **después** de `feat/wizard-oracle` (PR #44) y de `fix/statspack-revision` (los 7 arreglos del informe). Cuando las dos estén en beta: `git fetch origin && git rebase origin/beta`, y luego `python -m pytest tests -q --ignore=tests/e2e` en verde antes de la tarea 1.
- Si `feat/wizard-oracle` ya relee `conexiones.json` en caliente, el recolector sigue su formato. Las vistas nuevas son opcionales para el wizard: avisa si faltan, pero no impide guardar (spec, punto 11 del texto completo).

## Global Constraints

- Oracle 19c o superior; PDB, CDB y no-CDB. Vistas `v$` (no `gv$`). Nada que requiera Diagnostics Pack (ni ASH, ni AWR, ni `DBA_HIST_*`).
- Usuario PULSE_MON de solo lectura. Solo los permisos de «Restricciones» del spec (11 + `perfstat.stats$sql_summary` + `sys.v_$latch` al C##): no se piden más sin volver a preguntar.
- Ninguna consulta nueva puede ser cara: se mide cada una en el playground antes del commit de su tarea. El timeout de sqlplus no cancela la consulta en Oracle.
- Tras ORA-01017 en una BD, no se reintenta con ella hasta que se reinicie Pulse o cambien sus credenciales en `conexiones.json`.
- Nombres y labels de las métricas existentes no cambian.
- Retención: Prometheus 30 días; Loki 720 h. El texto se corta a 200.000 bytes UTF-8.
- Python solo de la biblioteca estándar; el código compartido con `informe_statspack.py` se importa, no se copia.
- SQL con las reglas de EDISA: joins implícitos con `(+)`, alias en todas las tablas, sin `SELECT *`, binds; las 59 reglas PL/SQL de EDISA (skill `reglas-plsql-edisa`) en cualquier bloque PL/SQL.
- Ficheros: `docs/oracle/scripts/*.sql` en Windows-1252 con CRLF y sin BOM, editados por bytes (skill `edit-sql-files`); el resto en UTF-8 con CRLF en la copia de trabajo. No cambiar la codificación de ningún fichero existente.
- Comentarios y textos en español. Commits y PR sin marcas de coautoría ni pies «Generated with…». PR contra `beta` sin la etiqueta `iadev`. La página de la wiki va en la misma rama.
- Tests: `python -m pytest tests -q --ignore=tests/e2e` en verde al final de cada tarea.

## Review Focus

- `sql_id` raro en las labels de Prometheus (`-`, vacío, mayúsculas, con comillas): se descarta antes de llegar a sqlplus (`^[0-9a-z]{13}$`). Test en la tarea 4.
- BD sin Statspack o sin permiso sobre `perfstat.stats$*`: el texto sale solo de memoria, sin error ni reintentos en bucle. Test en la tarea 4.
- Texto de más de 200.000 bytes con caracteres multibyte en el corte: se corta en un límite de carácter UTF-8 y `truncado` es `true`. Test en la tarea 4.
- Credenciales en mayúsculas o minúsculas, entre comillas con espacios, o en una SQL de varias líneas: se tapan todas; un literal normal no se toca. Test en la tarea 3.
- Prometheus caído o lento: la pasada termina sin excepción, no escribe nada y lo vuelve a intentar en la siguiente. Test en la tarea 4.

---

### Task 1: métricas nuevas en el catálogo del exporter

**Files:**
- Modify: `configs/oracle/oracle-metrics.toml` (cabecera y `top_sql` en las líneas 396-434; contextos nuevos al final)
- Modify: `docs/oracle/metricas-oracle-pulse.md`
- Test: `tests/oracle/test_metricas_statspack.py` (nuevo)

**Interfaces:**
- Produces: métricas `oracledb_eventos_{esperas,tiempo_us,timeouts}` (labels `evento`, `clase`); `oracledb_segmento_estadistica_valor` (`propietario`, `objeto`, `subobjeto`, `tipo`, `estadistica`); `oracledb_fichero_es_{lecturas,escrituras,bloques_leidos,bloques_escritos,tiempo_lectura_cs,tiempo_escritura_cs}` (`tablespace`, `fichero`, `tipo`); `oracledb_latch_{peticiones,fallos,sleeps,tiempo_espera_us}` (`latch`); `oracledb_undo_{bloques,transacciones,consulta_max_seg,errores_snapshot_too_old,errores_sin_espacio}`; `oracledb_libreria_{peticiones,aciertos,pins,pin_aciertos,recargas,invalidaciones}` (`espacio`); y en `oracledb_sysstat_valor`, nuevas `estadistica`: `consistent_gets`, `db_block_gets`, `lecturas_fisicas_cache`, `parse_cpu_cs`, `parse_total_cs`, `ordenaciones_memoria`, `ordenaciones_disco`. La tarea 6 las usa por estos nombres.

- [ ] **Step 1: Escribir los tests que fallan.** El TOML se lee con `tomllib`, y el bloque `# grupo:` que va antes de cada `[[metric]]`, con una regex sobre el texto.

```python
NUEVAS = {
    "eventos": (["evento", "clase"], "1m"),
    "segmento_estadistica": (["propietario", "objeto", "subobjeto", "tipo", "estadistica"], "5m"),
    "fichero_es": (["tablespace", "fichero", "tipo"], "5m"),
    "latch": (["latch"], "5m"),
    "undo": ([], "10m"),
    "libreria": (["espacio"], "5m"),
}

@pytest.mark.parametrize("context", NUEVAS)
def test_metrica_nueva_con_sus_labels_e_intervalo(context): ...
def test_latch_va_al_grupo_instancia(): ...        # «# grupo: instancia» justo antes
def test_las_demas_nuevas_se_leen_en_cada_pdb(): ... # sin «# grupo: instancia»
def test_sqls_nuevas_siguen_las_reglas_de_edisa(): ... # sin JOIN/ON, sin SELECT *, sin gv$, sin dba_hist
def test_sysstat_trae_las_estadisticas_de_eficiencia(): ... # los 7 nombres nuevos en el DECODE
def test_top_sql_une_cinco_clasificaciones_hasta_100(): ...  # ROWNUM <= 100 y orden por elapsed, cpu, buffer_gets, disk_reads, executions
def test_top_sql_conserva_su_filtro_de_15_minutos(): ...    # «SYSDATE - 15 / 1440»
def test_cabecera_ya_no_prohibe_el_texto_de_sql(): ...      # remite a Loki y a la privacidad del spec
```

- [ ] **Step 2: Ver que fallan.** Ejecutar `python -m pytest tests/oracle/test_metricas_statspack.py -q`. Tienen que fallar los 9 tests.

- [ ] **Step 3: Escribir las consultas en `oracle-metrics.toml`.** Una por contexto, con las vistas, la selección y los topes de la tabla del spec («Métricas nuevas»). Valores de partida, que se pueden ajustar tras medir:
  - tope de `fichero_es`: 200 ficheros;
  - `querytimeout = "10s"`;
  - `ignorezeroresult = true` en los contextos con top.

  En `top_sql`, el nuevo orden se elige con `ROW_NUMBER()` por cada clasificación: se queda la unión sin repetidos de los 20 primeros de cada una. El filtro de 15 minutos no cambia. En `metricas-oracle-pulse.md`, añadir las métricas nuevas y cambiar el criterio de «nada de texto de SQL».

- [ ] **Step 4: Medir en el playground.** Ejecutar cada consulta con sqlplus contra `LIBRA/LIBRA@localhost:1521/LIBRA`, con `SET TIMING ON`. Tiene que tardar menos de 1 s y devolver como mucho el tope de filas. Anotar los tiempos en la descripción del commit.

- [ ] **Step 5: Ver que pasan.** Ejecutar `python -m pytest tests/oracle -q`: todo en verde.

- [ ] **Step 6: Commit.** Mensaje: `feat(oracle): métricas de eventos, segmentos, ficheros, latches, undo y library cache`.

### Task 2: permisos en los scripts de creación del usuario

**Files:**
- Modify: `docs/oracle/scripts/crear_usuario_pulse.sql`, `docs/oracle/scripts/crear_usuario_pulse_cdb.sql` (Windows-1252, CRLF, por bytes con la skill `edit-sql-files`)
- Test: `tests/oracle/test_permisos_statspack.py` (nuevo)

**Interfaces:**
- Produces: nada que use código; la wiki (tarea 7) copia el bloque de GRANT del spec.

- [ ] **Step 1: Escribir los tests que fallan.**

```python
VISTAS = ["v_$system_event", "v_$segstat", "v_$filestat", "v_$tempstat", "v_$datafile",
          "v_$tempfile", "v_$tablespace", "v_$latch", "v_$undostat", "v_$librarycache"]

def test_crear_usuario_concede_las_vistas_nuevas(): ...  # «GRANT SELECT ON sys.<vista>» por cada una
def test_bloque_opcional_de_statspack_concede_sqltext_y_sql_summary(): ...
    # dentro del bloque PL/SQL: comprueba que existen en all_tables/dba_tables, usa dbms_assert.enquote_name
    # y concede perfstat.stats$sqltext y perfstat.stats$sql_summary
def test_crear_usuario_cdb_concede_v_latch_en_el_contenedor_actual(): ...
    # «GRANT SELECT ON sys.v_$latch TO &v_usuario CONTAINER=CURRENT;»
@pytest.mark.parametrize("fichero", ["crear_usuario_pulse.sql", "crear_usuario_pulse_cdb.sql"])
def test_script_en_windows_1252_con_crlf_y_sin_bom(fichero): ...
    # bytes: sin b"\xef\xbb\xbf", sin \n suelto, decode("cp1252") sin error y decode("utf-8") falla si lleva ñ/á
```

- [ ] **Step 2: Ver que fallan.** Ejecutar `python -m pytest tests/oracle/test_permisos_statspack.py -q`.

- [ ] **Step 3: Editar los dos scripts por bytes.** El bloque opcional de Statspack sigue el patrón del bloque de `PKG_SP_AWR_REPORT` del mismo script: `v_sentencia`, `EXECUTE IMMEDIATE v_sentencia` y nombres con `dbms_assert`.

- [ ] **Step 4: Probar en el playground.** Ejecutar `crear_usuario_pulse.sql` como SYS contra el contenedor `libraoracledb26ai`, con un usuario de prueba `PULSE_PRUEBA`. Los GRANT tienen que salir sin errores; al terminar, `DROP USER pulse_prueba CASCADE`.

- [ ] **Step 5: Ver que pasan y hacer commit.** Ejecutar `python -m pytest tests/oracle -q`. Mensaje: `feat(oracle): permisos para el dashboard Statspack en los scripts del usuario de Pulse`.

### Task 3: tapar credenciales y cabecera de sqlplus compartida

**Files:**
- Create: `configs/oracle/credenciales_sql.py`
- Modify: `configs/oracle/informe_statspack.py` (`_cabecera` pasa a ser `cabecera`; sin cambio de comportamiento)
- Test: `tests/oracle/test_credenciales_sql.py` (nuevo); `tests/oracle/test_informe_statspack.py` sigue en verde

**Interfaces:**
- Produces: `tapar(texto: str) -> tuple[str, bool]`, que devuelve el texto con los valores cambiados por `***` y si se ha tapado algo. Y `informe_statspack.cabecera(conexion: dict, entorno: Mapping) -> str`, con las líneas `SET …` y `CONNECT` (lanza `ErrorConfig` si las credenciales no valen).

- [ ] **Step 1: Escribir los tests que fallan.** Un caso por patrón del spec («Privacidad»):

```python
@pytest.mark.parametrize("sql,esperado", [
    ('CREATE USER x IDENTIFIED BY "Mi Clave 1"', 'CREATE USER x IDENTIFIED BY ***'),
    ("alter user x identified by secreto", "alter user x identified by ***"),
    ("CREATE DATABASE LINK l CONNECT TO u IDENTIFIED BY p USING 'tns'",
     "CREATE DATABASE LINK l CONNECT TO u IDENTIFIED BY *** USING 'tns'"),
    ("SET ROLE r IDENTIFIED BY clave", "SET ROLE r IDENTIFIED BY ***"),
    ("... 'Authorization: Bearer eyJhbGciOi.abc' ...", "... 'Authorization: Bearer ***' ..."),
    ("... 'Basic dXN1YXJpbzpjbGF2ZQ==' ...", "... 'Basic ***' ..."),
    ("... password => 'x1', pwd='y2', api_key: z3 ...", "... password => ***, pwd=***, api_key: *** ..."),
    ("... 'glsa_AbC123_dEf' ...", "... 'glsa_***' ..."),
])
def test_tapa_credenciales(sql, esperado): assert tapar(sql) == (esperado, True)

def test_no_toca_literales_normales(): ...       # NIF, nombres, importes y la palabra «password» sin valor
def test_sql_de_varias_lineas(): ...             # IDENTIFIED BY en la línea 3 de 5
def test_mismos_patrones_que_alloy(): ...        # Basic|Bearer y glsa_ como en configs/alloy/config.alloy (sin_credenciales)
```

- [ ] **Step 2: Ver que fallan.** Ejecutar `python -m pytest tests/oracle/test_credenciales_sql.py -q`.

- [ ] **Step 3: Implementar `tapar` y renombrar `cabecera`.** `tapar` es una lista de regex compiladas con `re.IGNORECASE`, aplicadas en orden. Los patrones Basic/Bearer y glsa_ se copian de `config.alloy`: el test 4 comprueba que no se separan. En `informe_statspack.py`, cambiar `_cabecera` por `cabecera` (también en sus usos).

- [ ] **Step 4: Ver que pasan y hacer commit.** Ejecutar `python -m pytest tests/oracle -q`. Mensaje: `feat(oracle): tapar credenciales en texto de SQL y cabecera de sqlplus compartida`.

### Task 4: recolector `sql-texto`

**Files:**
- Create: `configs/oracle/sql_texto.py`
- Modify: `supervisord.conf` (programa `sql-texto`, como `informe-statspack`: usuario `telemetry`, mismo `environment`, logs en `/var/log/supervisor/sql-texto.{log,err}`); `Dockerfile` (copia de `sql_texto.py` y `credenciales_sql.py` a `/opt/oracle-exporter/`); `entrypoint.sh` (`mkdir -p /data/oracle-exporter/sqltext` y su `chown`); `configs/oracle/rotate-oracle-alert.sh` (rota también `/data/oracle-exporter/sqltext/sqltext-*.log`, nunca `estado-*.json`)
- Test: `tests/oracle/test_sql_texto.py` (nuevo)

**Interfaces:**
- Consumes: `tapar` (tarea 3); `informe_statspack.cabecera`, `credenciales`, `ejecutar_sqlplus`, `clasificar_error`, `ErrorAcceso`, `ErrorConfig`.
- Produces (en `sql_texto.py`):
  - `RE_SQL_ID = re.compile(r"^[0-9a-z]{13}$")`
  - `sql_ids_recientes(consultar: Callable[[str], dict], bd: str) -> set[str]`: hace una consulta PromQL `group by (sql_id) ({__name__=~"oracledb_(top_sql|sesiones_detalle|sesion_bd|bloqueo)_.*", database="<bd>"}[10m])`, más otra igual con `bloqueador_sql_id`. Solo devuelve los que cumplen `RE_SQL_ID`.
  - `pendientes(ids: set[str], estado: dict, fallos: dict, hoy: str, ahora: float) -> list[str]`: quita los volcados hoy y los que fallaron hace menos de 3600 s, ordenados.
  - `script_texto(conexion: dict, entorno: Mapping, sql_ids: list[str]) -> str`: `set_module(module_name => 'PULSE_SQL_TEXTO', action_name => NULL)`; `sql_id` como binds; el texto de memoria sale de `v$sqlstats`. Si `perfstat.stats$sql_summary` es accesible (comprobado con `all_tables` y `ROWNUM = 1`), se leen `old_hash_value`/`text_subset` del snapshot más reciente y las piezas de `stats$sqltext` por su PK. Salida en líneas `TXT|<sql_id>|<origen>|<base64>` y `FIN|`.
  - `parsear_textos(salida: str) -> dict[str, tuple[str, str]]`: devuelve `sql_id → (origen, texto)`. Junta las piezas en orden y da `ErrorInforme` 502 si falta `FIN|` o el base64 viene dañado.
  - `linea(bd: str, sql_id: str, origen: str, texto: str, ahora: datetime) -> str`: una línea JSON `{"timestamp","database","sql_id","origen","longitud","truncado","credenciales_tapadas","texto"}`. Aplica `tapar` y corta a 200.000 bytes UTF-8.
  - `class Recolector(ruta_conexiones, dir_salida, consultar, ejecutar, entorno, reloj)` con `pasada() -> None`; `main()` repite una pasada cada 300 s.

- [ ] **Step 1: Escribir los tests que fallan.** Mismo patrón que `FalsoSqlplus` de `test_informe_statspack.py`, más un `FalsoPrometheus`:

```python
def test_sql_ids_recientes_descarta_los_no_validos(): ...      # "-", "", "ABC", "x'or'1" fuera
def test_pendientes_una_vez_al_dia(): ...                      # volcado hoy → fuera; ayer → dentro
def test_pendientes_reintento_como_mucho_cada_hora(): ...
def test_script_texto_marca_la_sesion_y_usa_binds(): ...       # 'PULSE_SQL_TEXTO', sin sql_id concatenado
def test_script_texto_sigue_las_reglas_plsql_de_edisa(): ...   # ROWNUM = 1, TO_CHAR explícitos, parámetros nominales
def test_parsear_textos_memoria_y_statspack(): ...
def test_parsear_textos_base64_danado_o_sin_fin(): ...         # ErrorInforme 502
def test_linea_tapa_credenciales(): ...                        # credenciales_tapadas true y sin la clave en la línea
def test_linea_corta_en_limite_utf8(): ...                     # 199.999 «a» + «ñ» → 199.999 bytes, truncado true, longitud real
def test_pasada_escribe_y_guarda_estado(tmp_path): ...         # sqltext-libra.log + estado-libra.json
def test_pasada_sin_statspack_usa_solo_memoria(tmp_path): ...
def test_pasada_no_repite_tras_ora_01017(tmp_path): ...        # segunda pasada sin llamar a sqlplus
def test_pasada_reintenta_si_cambian_las_credenciales(tmp_path): ...
def test_pasada_con_prometheus_caido_no_falla(tmp_path): ...   # consultar lanza URLError → sin ficheros ni excepción
def test_pasada_sin_texto_no_escribe_y_reintenta_en_una_hora(tmp_path): ...
def test_supervisor_dockerfile_y_rotacion(): ...               # [program:sql-texto], copias del Dockerfile, sqltext-*.log en la rotación
```

- [ ] **Step 2: Ver que fallan.** Ejecutar `python -m pytest tests/oracle/test_sql_texto.py -q`.

- [ ] **Step 3: Implementar `sql_texto.py` y los cambios de despliegue.** `conexiones.json` se relee en cada pasada. Las conexiones `tipo: cdb` se saltan, porque el texto se lee en cada PDB. `consultar` por defecto llama a `http://127.0.0.1:9090/api/v1/query` con `urllib.request` y un timeout de 10 s. Los ficheros de estado se escriben en uno temporal y se renombran (`os.replace`).

- [ ] **Step 4: Ver que pasan.** Ejecutar `python -m pytest tests/oracle -q`.

- [ ] **Step 5: Probar en el playground.** Ejecutar `script_texto` con sqlplus contra `LIBRA/LIBRA@localhost:1521/LIBRA` para un `sql_id` en memoria y para otro que solo esté en Statspack. Para el segundo, sacarlo antes de memoria con `dbms_shared_pool.purge`, o elegir uno que solo esté en `stats$sql_summary`. Los dos textos tienen que salir completos. Medir la consulta a `stats$sql_summary` por `sql_id`: si pasa de 1 s, acotarla por `snap_id` de los últimos 2 días (lo prevé el spec).

- [ ] **Step 6: Commit.** Mensaje: `feat(oracle): recolector del texto completo de las SQL para Loki`.

### Task 5: destinos de Alloy y sección 11

**Files:**
- Modify: `configs/oracle/generar_config_oracle.py` (`destinos_sqltext`; `main` admite un sexto argumento `<sqltext_targets.json>`); `entrypoint.sh` (`ORA_SQLTEXT_TARGETS=/etc/alloy/oracle-sqltext-targets.json`: `[]` por defecto, se pasa a `generar_config_oracle.py` y lleva `chown`); `configs/alloy/config.alloy` (sección 11 y línea en la cabecera); `tests/e2e/Dockerfile.e2e` si crea a mano los ficheros de destinos
- Test: `tests/oracle/test_generar_config_oracle.py`, `tests/oracle/test_alloy_sqltext.py` (nuevo)

**Interfaces:**
- Consumes: el fichero `/data/oracle-exporter/sqltext/sqltext-<bd>.log` de la tarea 4.
- Produces: `destinos_sqltext(bases: list[Base]) -> list[dict]`, en formato `discovery.file`. Una entrada por base que no sea `tipo: cdb`, con `__path__`, `job="oracle-sqltext"`, `cdb`, `libra_codigo_instalacion` y `database`. En Loki queda `{job="oracle-sqltext", database=…}`, con `sql_id`, `origen`, `longitud`, `truncado` y `credenciales_tapadas` como *structured metadata*, y el texto como línea.

- [ ] **Step 1: Escribir los tests que fallan.**

```python
def test_destinos_sqltext_uno_por_pdb_sin_cdb(): ...      # YAML_3: solo desa_latest
def test_main_escribe_destinos_sqltext(tmp_path): ...     # sexto argumento
def test_main_con_cinco_argumentos_falla(): ...           # uso actualizado (devuelve 1)
def test_alloy_sqltext_lee_los_destinos_y_manda_el_texto(): ...
    # config.alloy: discovery.file con "/etc/alloy/oracle-sqltext-targets.json",
    # stage.structured_metadata con sql_id, origen, longitud, truncado, credenciales_tapadas;
    # stage.output source = "texto"; sql_id NO en stage.labels
def test_entrypoint_prepara_los_destinos_sqltext(): ...
```

- [ ] **Step 2: Ver que fallan.** Ejecutar `python -m pytest tests/oracle -q`.

- [ ] **Step 3: Implementarlo.** La sección 11 de Alloy copia la estructura de la 10: `discovery.file`, `local.file_match`, `loki.source.file` y `loki.process`, con `stage.json`, `stage.timestamp` (RFC3339Nano), `stage.labels` (`database`), `stage.structured_metadata` y `stage.output`. Sin `stage.drop` por antigüedad: el estado evita repetir textos.

- [ ] **Step 4: Validar y hacer commit.** Validar la sintaxis con `docker run --rm -v "$PWD/configs/alloy:/c" grafana/alloy:<versión del Dockerfile> fmt /c/config.alloy`, que tiene que salir sin errores. Ejecutar `python -m pytest tests -q --ignore=tests/e2e`. Mensaje: `feat(oracle): texto completo de las SQL en Loki vía Alloy`.

### Task 6: dashboard Oracle · Statspack y panel «Texto completo»

**Files:**
- Create: `configs/grafana/provisioning/dashboards-oracle/oracle-statspack.json`
- Modify: `configs/grafana/provisioning/dashboards-oracle/oracle-sql.json` (panel «Texto completo»); `configs/grafana/provisioning/dashboards-inicio/*.json` (fila de Oracle · Statspack en la tabla de mapas)
- Test: `tests/oracle/test_dashboard_statspack.py` (nuevo). `tests/navegacion` sigue en verde.

**Interfaces:**
- Consumes: las métricas de la tarea 1 y la consulta de Loki `{job="oracle-sqltext", database=~"$database"} | sql_id="$sql_id"` de la tarea 5.

- [ ] **Step 1: Escribir los tests que fallan.**

```python
def test_uid_titulo_tag_y_variables(): ...          # oracle-statspack, «Oracle · Statspack», tag oracle, cdb/instalacion/database/sql_id como oracle-sql
def test_cabecera_navegacion_e_informe(): ...       # [Inicio, Pulse, Ayuda, Informe Statspack]; url .../statspack/informe?${database:queryparam}&from=${__from}&to=${__to}; targetBlank
def test_filas_en_el_orden_del_informe(): ...       # Carga por segundo, Eficiencia, Top eventos de espera, Top SQL, Segmentos, E/S por tablespace y fichero, Latches, Undo
def test_cada_panel_dice_su_seccion_y_vista(): ...  # description no vacía con «Statspack:» y la vista v$
def test_consultas_usan_metricas_que_existen(): ... # cada oracledb_<context>_<col> existe en oracle-metrics.toml
def test_texto_completo_en_los_dos_dashboards(): ...# panel logs, Loki, consulta de arriba, timeFrom "30d", sin sql_id → texto que lo dice
def test_top_sql_clic_elige_el_sql_id(): ...        # link a /d/oracle-statspack/?…&var-sql_id=${__value.raw}
```

- [ ] **Step 2: Ver que fallan.** Ejecutar `python -m pytest tests/oracle/test_dashboard_statspack.py tests/navegacion -q`.

- [ ] **Step 3: Montar el dashboard.** Se parte de `oracle-sql.json`: copiar sus variables y la navegación tal cual. Las cifras van con `increase()`/`rate()` sobre `$__range`, salvo `undo`. Los ratios de eficiencia se calculan en PromQL a partir de `oracledb_sysstat_valor` y `oracledb_libreria_*`. Maquetación, unidades y colores, a elección del constructor.

- [ ] **Step 4: Ver que pasan y hacer commit.** Ejecutar `python -m pytest tests -q --ignore=tests/e2e`. Mensaje: `feat(oracle): dashboard Oracle · Statspack y panel con el texto completo de la SQL`.

### Task 7: ayuda y documentación

**Files:**
- Create: `wiki/08-dashboard-statspack.md`
- Modify: `wiki/01-inicio.md`, `wiki/05-oracle.md`, `wiki/06-consultas-ia.md`, `README.md` (apartado de seguridad: texto de SQL en Loki con valores y credenciales tapadas); los JSON generados en `configs/grafana/provisioning/dashboards-ayuda/`
- Test: `tests/wiki` (`test_los_json_del_repo_estan_al_dia`) y `tests/oracle/test_dashboard_statspack.py::test_wiki_del_dashboard`

- [ ] **Step 1: Escribir el test que falla.** `test_wiki_del_dashboard` comprueba lo siguiente:
  - `08-dashboard-statspack.md` existe y nombra las 8 secciones;
  - trae el bloque de GRANT del spec, con `stats$sql_summary` y `v_$latch` al C##;
  - avisa de la privacidad (valores tal cual y credenciales tapadas);
  - `01-inicio.md` enlaza a `ayuda:dashboard-statspack`;
  - `06-consultas-ia.md` trae al menos una pregunta de ejemplo «¿qué pasó el día … a las …?».

- [ ] **Step 2: Escribir las páginas y regenerar.** Ejecutar `python tools/generar_wiki.py` y comprobar después con `python tools/generar_wiki.py --check` (tiene que decir «Wiki al día»). Restaurar los JSON que solo cambien en los finales de línea (`git diff --ignore-cr-at-eol --stat`).

- [ ] **Step 3: Ver que pasan y hacer commit.** Ejecutar `python -m pytest tests -q --ignore=tests/e2e`. Mensaje: `docs(wiki): dashboard Oracle · Statspack y texto completo de las SQL`.

### Task 8: verificación de punta a punta y PR

- [ ] **Step 1: Probar en una imagen Docker local.** Construir la imagen con el `oracle-databases.yaml` apuntando al playground. Tienen que pasar estas cosas:
  - en Prometheus (`/api/v1/series`), las métricas nuevas con datos;
  - en Loki, `{job="oracle-sqltext"}` trae líneas con el texto completo;
  - Oracle · Statspack y Oracle · SQL muestran datos y el panel «Texto completo».
- [ ] **Step 2: Quitar un permiso.** En el playground, `REVOKE SELECT ON sys.v_$latch` al usuario de Pulse: solo puede vaciarse el panel de latches, el resto sigue con datos. Después, devolver el permiso.
- [ ] **Step 3: Revisión final y push.** Ejecutar `python -m pytest tests -q --ignore=tests/e2e`, hacer una revisión final de toda la rama, push y abrir la PR a `beta` sin `iadev`, sin pies de firma.
- [ ] **Step 4: Comprobar en DESA_LATEST.** Cuando Sistemas dé los permisos, medir las consultas nuevas en DESA_LATEST (19c) antes de pasar beta a master. Tras la release, hacer una pregunta de prueba al MCP en LATEST.
