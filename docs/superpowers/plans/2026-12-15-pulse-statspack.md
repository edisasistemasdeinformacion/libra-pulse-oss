# Informe Statspack desde Pulse — plan de implementación

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Un clic en las gráficas de Oracle abre el informe Statspack de U_BDINFO de esa hora o del rango.

**Architecture:** Grafana enlaza a `/statspack/informe`; nginx lo protege con `$allow` y lo pasa a un intermediario Python (stdlib) en 127.0.0.1:8688 que, con sqlplus, lista los snapshots, elige los que rodean el instante y llama a `PKG_SP_AWR_REPORT.generar_informe` del esquema de LIBRA.

**Tech Stack:** Python 3.12 (stdlib), Instant Client 23.26 sqlplus, nginx, Supervisor, Grafana 13 (JSON de dashboards), pytest.

**Spec:** `docs/superpowers/specs/2026-12-15-pulse-statspack-design.md`

## Global Constraints

- Solo biblioteca estándar de Python; nada de pip. sqlplus del mismo directorio de descarga que basiclite (`.../instantclient/2326200/`), verificado por SHA-256.
- Servicio como `telemetry`, escuchando solo en 127.0.0.1:8688.
- Contraseñas: por stdin a sqlplus, nunca en argumentos, logs ni páginas.
- Comentarios y textos en español. SQL con joins implícitos, fechas con máscara.
- `.sql` existentes: Windows-1252, CRLF, sin BOM (skill `edit-sql-files`).
- Ficheros empaquetados en el zip de S3: `configs/`, `supervisord.conf`, `entrypoint.sh`.

## Review Focus

- `var-database=$__all` o varias BD con varias entradas configuradas: página para elegir, no error.
- Pico en la hora en curso (aún no hay snapshot posterior): mensaje claro, sin llamar al paquete.
- Reinicio de la BD entre los dos snapshots: mensaje claro, sin llamar al paquete.
- Contraseña con `"`, `${VAR}` sin definir, `$$`: error de configuración legible / expansión correcta.
- Salida de sqlplus truncada o con errores ORA/SP2: nunca se sirve un informe incompleto.

---

### Task 1: el generador escribe `conexiones.json`

**Files:** Modify `configs/oracle/generar_config_oracle.py`; Test `tests/oracle/test_generar_config_oracle.py`

**Interfaces:**
- Produces: `conexiones(texto: str, bases: list[Base]) -> list[dict]` con claves `nombre, tipo, username, password, url` (valores sin expandir); `main` escribe `<dir_salida>/conexiones.json` (privado, 600).

- [ ] Tests: `test_conexiones_lee_usuario_password_url` (YAML_3: `desa_latest` → `PULSE_MON`, `a#b:c`, `srv:1521/DESA_LATEST`, tipo `pdb`; `cdb1` tipo `cdb`); `test_main_escribe_conexiones_json` (fichero JSON con las entradas).
- [ ] Ver fallar, implementar con `_recorrer`/`_valor`, ver pasar: `python -m pytest tests/oracle -q`.

### Task 2: lógica del intermediario

**Files:** Create `configs/oracle/informe_statspack.py`; Test `tests/oracle/test_informe_statspack.py`

**Interfaces (Produces):**
- `expandir(valor: str, entorno: dict) -> str` — `${X}`→entorno, `$$`→`$`; sin definir → `ErrorConfig`.
- `leer_peticion(query: dict[str, list[str]]) -> Peticion(database|None, t|None, desde|None, hasta|None)`; inválida → `ErrorPeticion`.
- `elegir_base(peticion, conexiones) -> dict`; desconocida → `ErrorPeticion`; ambigua → `HayQueElegir(nombres)`.
- `script_listar(conexion, inicio_utc_ms, fin_utc_ms) -> str` y `script_generar(conexion, esquema, dbid, instancia, ini, fin) -> str`.
- `parsear_listado(salida) -> Listado(paquetes, esquema, desfase_s, instancia, snapshots[Snapshot(dbid, snap_id, hora_utc_ms, arranque)])`.
- `elegir_snapshots(listado, peticion) -> (Snapshot, Snapshot)`; problemas → `ErrorInforme(titulo, detalle)`.
- `decodificar_informe(salida) -> bytes` (trozos `B64|`, marca `FIN|<bytes>`).
- `clasificar_error(salida) -> ErrorInforme`.

- [ ] Tests por función (nombres `test_<funcion>_<caso>`), cubriendo los casos de Review Focus.
- [ ] Ver fallar, implementar, ver pasar.

### Task 3: servicio HTTP

**Files:** Modify `configs/oracle/informe_statspack.py`; Test `tests/oracle/test_informe_statspack.py`

**Interfaces:** `Servicio(ruta_conexiones, ejecutar, entorno)` con `informe(query) -> Respuesta(estado, cabeceras, cuerpo)`; `ejecutar(script, timeout) -> (codigo, salida)` inyectable; `main()` arranca `ThreadingHTTPServer`.

- [ ] Tests con un `ejecutar` falso: informe 200 con CSP `sandbox` y nombre `statspack_<bd>_<fin>_<ini>.html`; segunda petición igual sale de caché (sin segunda generación); página de elegir BD; errores 4xx/5xx en HTML escapado; ruta desconocida 404.
- [ ] Ver fallar, implementar, ver pasar.

### Task 4: imagen

**Files:** Modify `Dockerfile`, `supervisord.conf`, `entrypoint.sh`

- [ ] Dockerfile: zip sqlplus 23.26.2.0.0 + SHA-256 junto a basiclite; copiar `informe_statspack.py` a `/opt/oracle-exporter/`.
- [ ] supervisord: `[program:informe-statspack]` (`python3 -u`, telemetry, entorno Oracle como el exporter).
- [ ] nginx: `location /statspack/` con `$allow`, sin cookies hacia el servicio, `proxy_read_timeout 330s`.

### Task 5: dashboards

**Files:** Modify `configs/grafana/provisioning/dashboards-oracle/oracle-resumen.json` (paneles 7 y 8), `oracle-sql.json` (panel 3), `oracle-incidencias.json` (panel 6)

- [ ] Enlace de datos «Informe Statspack de esta hora» (`/statspack/informe?${database:queryparam}&t=${__value.time}`, `targetBlank`) y de panel «Informe Statspack del rango» (`...&from=${__from}&to=${__to}`); nota de Incidencias con enlace al rango.
- [ ] Test `test_dashboards_enlazan_statspack` (JSON válido y enlaces presentes).

### Task 6: documentación y script de usuario

**Files:** Modify `docs/oracle/scripts/crear_usuario_pulse.sql`, `README.md`, `docs/oracle/metricas-oracle-pulse.md`

- [ ] Script: con esquema de LIBRA y paquete existente, `GRANT EXECUTE` sobre `PKG_SP_AWR_REPORT`.
- [ ] README: requisitos en la BD (grants del esquema, recompilación, `GRANT EXECUTE`) y uso.

### Task 7: prueba de punta a punta en local

- [ ] BD de pruebas: Statspack (`spcreate.sql` en el PDB LIBRA), grants, paquete de DESAENTORNO compilado con `disponible_statspack:1`, usuario Pulse con el script del repo, snapshots con carga.
- [ ] Imagen de prueba con los cambios (zip local), contenedor contra la BD de pruebas, enlaces probados en el navegador (punto, rango, elegir BD, errores).

### Task 8: entrega

- [ ] Commit sin marcas, push, PR a `beta` sin `iadev`, esperar release de la rama, merge.
