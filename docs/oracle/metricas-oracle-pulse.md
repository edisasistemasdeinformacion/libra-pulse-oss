# Métricas de Oracle en Libra Pulse

Documento vivo del análisis y la implantación de la monitorización de la base de
datos Oracle de LIBRA en Libra Pulse. Se actualiza hasta cerrar la beta.

- **Inicio:** 14-12-2026
- **Estado:** implementado en la rama `feat/oracle-metrics` y probado en local; PR abierta contra `beta`. Siguiente paso: probarlo en un playground de desarrollo.

---

## 1. Objetivo y alcance

**Objetivo:** poder ver en Pulse el estado de la base de datos Oracle en cualquier
momento (ahora y en el pasado reciente), con alertas, sin penalizar su rendimiento.

**Dentro de la beta (decidido 14-12-2026):**

- Salud de la BD por *polling*: Pulse consulta Oracle periódicamente.
- Texto completo del `alert.log` en Loki (se amplían los recursos de Pulse si hace falta).
- Pantallas de visualización en Grafana.
- **Sin usuario común `C##`:** un usuario local del PDB con `GRANT SELECT ON SYS.V_$DIAG_ALERT_EXT` lee el `alert.log` de su propio PDB, y los límites salen de `V$PROCESS`, `V$SESSION` y `V$PARAMETER` (apartado 5.4).

**Fuera de la beta (fase 2, ver issue en el apartado 9):**

- Instrumentación del PL/SQL de LIBRA (eventos, duraciones de procesos de negocio, trazas).

---

## 2. Proceso seguido

1. **Estado de Pulse.** Un contenedor con Grafana, Loki, Prometheus, Tempo y Alloy
   bajo Supervisor, límite de 2 GB. Entrada única de telemetría: OTLP en Alloy
   (4317/4318). Hoy, desde el lado Oracle solo llegan logs de libra7, que envía el
   propio libra7 (la BD solo le da las URLs vía `PK_GAL_TELEMETRY` /
   `PK_ERP_GALILEO`); la BD no emite nada propio.
2. **¿Envía Oracle o recoge Pulse?** Se analizó por tipo de dato (apartado 3).
3. **Consulta de fuentes externas** sobre el coste del polling, alternativas sin
   Diagnostics Pack y licencias (apartado 10).
4. **Medición real en DESAENTORNO** de 18 consultas candidatas (apartado 5.1).
5. **Revisión de Statspack y U_BDINFO** en DESAENTORNO y en la base de conocimiento de Edisa.
6. **Prueba (spike) en local** de Alloy v1.16.2 (misma versión que Pulse) contra la
   BD local 26ai del contenedor `libraoracledb26ai` (apartado 5.2).
7. **Prueba del exporter oficial** fuera de Pulse (apartado 5.3) y decisión del lector único.
8. **Implementación** en la imagen de Pulse (apartado 4) y **pruebas integradas** contra
   la BD local: sin configuración, con configuración, carga con bloqueos, reinicio, BD
   caída y coste (apartado 5.4).

---

## 3. Decisiones y por qué

### 3.1 Recoger (pull) para el estado; enviar (push) solo para eventos

| Criterio | Pulse recoge | Oracle envía |
|---|---|---|
| Código en LIBRA | Ninguno, solo SQL | Instrumentar PL/SQL en cada cliente |
| BD saturada | Lo detecta: que no pueda leer ya es la alerta | Se queda callada; no se sabe si es BD, red o Pulse |
| Pulse caído | No afecta a la BD | Hay que gestionar reintentos y timeouts dentro de Oracle |
| Cambiar qué/cuándo se mide | En Pulse | Parche de BD |
| Eventos efímeros de una sesión | No los ve | Es el único que los tiene |

Regla: **lo que existe como estado consultable en Oracle se recoge; lo que ocurre y
desaparece con la sesión lo registra Oracle y se envía de forma asíncrona** (fase 2).

Antipatrones descartados:

- Llamadas HTTP síncronas dentro de la transacción de negocio (`UTL_HTTP` espera 60 s por defecto).
- Que un job PL/SQL calcule y envíe métricas de salud: reimplementa un exporter y se queda ciego cuando la BD está mal.

### 3.2 Exporter

- El componente de Alloy `prometheus.exporter.oracledb` y el exporter oficial de
  Oracle (`oracle-db-appdev-monitoring`) son el mismo código empaquetado de dos
  formas. El exporter comunitario `iamseth/oracledb_exporter` está archivado.
- **Revisión por la decisión del alert.log:** el componente integrado en Alloy solo
  produce métricas; el texto del `alert.log` solo lo exporta el exporter oficial
  (a un fichero JSON que Alloy leería con `loki.source.file`). Si de todas formas hay
  que añadir el exporter oficial como proceso, **lo razonable es usarlo para todo**
  (métricas + alert.log) y que Alloy lo lea, en lugar de mantener dos lectores con dos
  pools de conexiones contra la misma BD.
- **Decisión (14-12-2026, verificada en local, apartado 5.3):** el exporter oficial
  v2.5.3 es el lector único (métricas + `alert.log`), como proceso propio en Pulse
  bajo Supervisor. Alloy lee sus métricas por HTTP (`prometheus.scrape`) y su
  fichero de `alert.log` (`loki.source.file`). El componente integrado de Alloy no se usa.

### 3.3 Configuración obligatoria del exporter

- **Conexiones persistentes y pocas:** `max_open_conns = max_idle_conns = 2` (o su
  equivalente en el exporter oficial). Con los valores por defecto cierra las
  conexiones tras cada lectura y abre hasta 10 en paralelo: **18 veces más CPU** en la BD.
- **Métricas propias, no las de serie.** Las de serie incluyen texto de SQL (puede
  contener datos de clientes) y consultas ASM que no aplican.
- **Intervalo por métrica** (`scrapeinterval` en el TOML; verificado que se respeta).
- **Timeout por consulta** de 5–10 s.
- **Texto de SQL solo enmascarado.** Al principio solo `sql_id`; tras ver los paneles
  se decidió (14-12-2026) guardar el texto con los literales cambiados por `?` y
  cortado a 150 caracteres: sin él no se identifica la SQL que carga la BD (apartado 14).
  Desde el 16-12-2026 el texto **completo** va además a Loki (recolector `sql-texto`),
  con los valores tal cual salvo en las SQL con palabras de credenciales, que llevan los
  literales cambiados por `'?'`; las sentencias de seguridad (`CREATE/ALTER USER`,
  `DATABASE LINK`, `ADMINISTER KEY MANAGEMENT`) no se guardan, ni en Loki ni en el
  label `texto` (apartado 18).
- **Solo vistas fuera del Diagnostics Pack** (apartado 6).
- Sesión identificada con `client_info` (`oracledb_exporter` por defecto).

### 3.4 Statspack y U_BDINFO

- **Statspack** está activo en DESAENTORNO: snapshot horario, nivel 7, 1.482
  snapshots desde el 13-10-2026, 2,1 GB. Cada snapshot: 8,6 s de media (13 s máx.)
  y 7,8 s de CPU.
- Statspack sirve para el análisis forense de una hora concreta; Pulse, para la vigilancia continua cada 15 s con alertas. **No se sustituyen.**
- Subir Statspack a cada 15 min no aporta tiempo real y multiplica por 4 la CPU y el espacio.
- **U_BDINFO** (Forms, entorno 6.3.9): consulta el `alert.log`, la ocupación de tablespaces y tiene el plug-in *Generar Informe Rendimiento StatsPack* (HTML estilo AWR, normal o comparativo).
- Hecho: desde las gráficas de Pulse se abre el informe Statspack de U_BDINFO de esa hora o del rango (apartado 16).

---

## 4. Diseño implementado

```
Oracle (PDB)  <-- SQL cada 15 s / 1 min / 5 min / 1 h --  oracledb_exporter 2.5.3 (Supervisor, 127.0.0.1:9161)
              <-- v$diag_alert_ext cada 15 s ----------/        |            |
                                                         /metrics |            | /data/oracle-exporter/alert/alert-<bd>.log (JSON)
                                                                  v            v
                                                  Alloy prometheus.scrape   Alloy loki.source.file
                                                                  |            |
                                                             Prometheus       Loki
                                                                  \            /
                                                                    Grafana (5 dashboards + 7 alertas)
```

### Ficheros

| Fichero | Función |
|---|---|
| `Dockerfile` | Instant Client basic-lite 23.26.2 y exporter 2.5.3, los dos con sha256 verificado; `libaio1t64` |
| `/data/oracle-exporter/oracle-databases.yaml` | Configuración de las BD (volumen persistente, 600): solo la sección `databases`. La escribe el asistente de `/config/oracle/` (ya no se distribuye con GALUPDATE) |
| `configs/oracle/oracle-exporter-base.yaml` | Parte fija: intervalo 15 s, `client_info`, destino del `alert.log`, escucha local |
| `configs/oracle/oracle-metrics.toml` | Catálogo de métricas propio (sustituye a las de serie) |
| `configs/oracle/run-oracle-exporter.sh` | Arranca el exporter solo si hay configuración; si no, queda en espera (`sleep infinity`). Si el exporter cae al arrancar, Supervisor reintenta 3 veces y lo deja en FATAL |
| `configs/oracle/rotate-oracle-alert.sh` | Vacía los `alert-*.log` de más de 50 MB (cada 10 min); los `sqltext-*.log` los rota `sql_texto.py` |
| `entrypoint.sh` | Une plantilla del cliente y parte fija en `/run/oracle-exporter/config.yaml` (creado con 600) y escribe los destinos de Alloy; no hace nada si quedan `CAMBIAR`, y cualquier fallo (p. ej. el fichero montado como directorio) desactiva Oracle sin parar Pulse |
| `supervisord.conf` | Programas `oracle-exporter` y `oracle-alert-rotate` |
| `configs/alloy/config.alloy` | Secciones 9 (scrape) y 10 (`alert.log` → Loki con severidad y código ORA) |
| `configs/grafana/provisioning/dashboards-oracle/oracle-*.json` | 5 dashboards en la carpeta *Oracle* (provider `oracle` de `dashboards.yaml`, la misma carpeta que las alertas) |
| `configs/grafana/provisioning/alerting/oracle-alertas.yaml` | 8 reglas de alerta, sin contact points |
| `dockerfiles_version.xml` | Dashboards como ficheros del despliegue (la plantilla `oracle-databases.yaml` ya no forma parte) |
| `.github/workflows/release.yml` | Sube los dashboards de Oracle a `assets/grafana/`; los excluye del export OSS como el resto de dashboards |
| `docs/oracle/scripts/*.sql` | Crear el usuario y medir el coste en un cliente |

### Métricas por intervalo

| Intervalo | Métricas (`oracledb_<contexto>_<columna>`) |
|---|---|
| 15 s | `instancia`, `sysstat`, `esperas` (`v$system_wait_class`), `sesiones_activas` por clase, `sesiones_detalle` (usuario BD, usuario y programa LIBRA, package PL/SQL de entrada y actual, clase, evento, `sql_id`, módulo; top 50), `sesiones`, `bloqueos`, `bloqueo` (al estilo de U_BDBLQ: bloqueada y bloqueador final con usuario/programa LIBRA, máquina, objeto y `sql_id`), `limites` (procesos y sesiones), `so_tiempo` y `so` (`v$osstat`), `memoria` (SGA por componente de `v$sgainfo` y PGA de `v$pgastat`) |
| 1 min | `tablespace` (`dba_tablespace_usage_metrics`, TEMP incluido), `sql_texto` (texto enmascarado de las SQL activas y de los bloqueadores, `v$sql`), `sesion_bd` (sesiones con usuario, con tiempo, PGA, serial, estado, SPID, PID y puerto del cliente; top 500) |
| 5 min | `top_sql` (`v$sqlstats` sumado por `sql_id` —una fila por plan en la vista—, top 20 por tiempo, con texto enmascarado y esperas de disco, bloqueos y concurrencia), `invalidos_detalle`, `jobs_fallidos_detalle` (el total, con `sum()` en PromQL), `sesion_cerrada` (`KILL_SESSION_LOG`, 24 h) |
| 1 h | `segmento` (top 20 `dba_segments`), `segmento_lob` (tabla y columna de los LOB de ese top, `dba_lobs`) |
| 15 s | `alert.log` del PDB → Loki (`job="oracle-alert"`, labels `database`, `severidad`, `ora`) |

Severidad del `alert.log`, calculada en Alloy por el texto: `critico` (ORA-00257, 00600, 00603, 01578, 01652–01654, 01688, 04030, 04031, 07445, 16038, 19809), `error` (cualquier otro ORA-/TNS-, salvo `ORA-00000`, que significa éxito) e `info`. Oracle escribe a veces el código sin ceros (`ORA-1653`): se aceptan las dos formas y el label `ora` se normaliza a 5 dígitos. Se descartan las entradas de más de 24 h (primer volcado).

### Pantallas

1. **Resumen:** estado, uptime, sesiones activas por clase de espera, DB time, CPU, commits/s, límites y semáforo de tablespaces.
2. **Sesiones y bloqueos** (al estilo de U_BDBLQ): quién bloquea a quién ahora, SQL implicadas, bloqueos ocurridos en el rango, sesiones por clase y por programa LIBRA, sesiones en BD, histórico de sesiones cerradas y límites.
3. **SQL:** qué SQL carga la BD en el rango (segundos de BD por SQL y programa, % del total y texto), en qué espera cada una, detalle acumulado de `v$sqlstats`, parseos y llamadas.
4. **Almacenamiento:** tablespaces, segmentos más grandes y crecimiento.
5. **Incidencias:** `alert.log` por severidad y código ORA con búsqueda de texto, objetos inválidos y jobs fallidos.

### Alertas (grupo `oracle`, carpeta *Oracle*)

| Regla | Condición | BD |
|---|---|---|
| `oracle-bd-caida` | `oracledb_up` < 1 durante 1 min | todas |
| `oracle-exporter-caido` | `up{job="oracle"}` < 1 durante 2 min (el exporter no responde: p. ej. YAML del cliente inválido) | todas |
| `oracle-tablespace-lleno` | > 90 % (ni TEMP ni UNDO) durante 10 min | producción |
| `oracle-bloqueo-largo` | una sesión bloqueada > 5 min | producción |
| `oracle-sesiones-limite` | > 90 % del límite durante 5 min | producción |
| `oracle-procesos-limite` | > 90 % del límite durante 5 min (de la instancia) | todas |
| `oracle-alertlog-critico` | algún error crítico en el `alert.log` en 5 min, durante 2 min | todas |
| `oracle-exporter-lento` | la lectura tarda > 10 s durante 10 min | todas |

Etiquetas: `origen=oracle`, `severidad` y, de la serie, `cdb`, `libra_codigo_instalacion`
y `database` (procesos, solo `cdb`). Producción: criterio de `pkentorno.es_bbdd_pruebas`
sobre `libra_codigo_instalacion` (`!~"t.*|.*:9.*|"`). Si la evaluación falla
(`execErrState`), todas las reglas de Pulse mantienen su estado (`KeepLast`): al
arrancar Grafana, mientras no registra los plugins de Prometheus y Loki, no pasan a
Error ni lanzan `DatasourceError`.

---

## 5. Mediciones

### 5.1 DESAENTORNO

Entorno: 19c EE, 8 CPU, 152 sesiones, 140.189 objetos, 16.351 segmentos, PDB.
Método: cada consulta con 1 ejecución de calentamiento + 5 medidas; métricas de `v$mystat`.

| Consulta | ms/ej | gets/ej | lecturas físicas/ej | Uso |
|---|---|---|---|---|
| `v$sysstat` (14 estadísticas) | 17,4 | 0 | 0 | 15 s |
| `v$system_event` por clase | 1,3 | 0 | 0 | 15 s |
| `v$osstat` | 0,6 | 0 | 0 | 15 s |
| Sesiones por estado | 1,1 | 0 | 0 | 15 s |
| Foto de sesiones activas | 1,7 | 0 | 0 | 15 s |
| Bloqueos vía `v$session` | 1,5 | 0 | 0 | 15 s |
| Bloqueos vía `v$lock` | 10,1 | 8 | 0 | **No**: `v$session` da lo mismo 7 veces más barato |
| Top SQL `v$sqlstats` | 549,5 | 0 | 0 | 5 min (0,5 s de CPU por lectura) |
| Top SQL `v$sqlarea` | 703,9 | 0 | 0 | **No**: un 28 % más caro |
| Tablespaces `dba_tablespace_usage_metrics` | 13 | 132 | 0 | 1–5 min |
| Objetos inválidos | 30,2 | 2.357 | 0 | 5 min |
| Jobs fallidos (1 h) | 14,7 | 2.769 | 0 | 5 min |
| Top 20 `dba_segments` | 405,3 | 114.454 | 229 | 1 h |
| **Tablespaces `dba_free_space` + `dba_data_files`** | **5.790** | **41.385** | **15.704** | **Nunca en polling** |

Cosas que no funcionan desde el PDB (devuelven 0 filas): `v$diag_alert_ext` y `v$resource_limit`.

**Estimación:**

- El conjunto previsto (rápido cada 15 s, top SQL cada 5 min, segmentos cada hora) cuesta unos 21 s de CPU por hora, alrededor del 0,07 % de 8 CPU.
- `dba_free_space` cada 15 s costaría unos 630 s de CPU por hora (2,2 %) y unos 3,8 millones de lecturas físicas por hora.

### 5.2 Prueba local (Alloy v1.16.2 contra 26ai, PDB `LIBRA`)

| Prueba | Resultado |
|---|---|
| Arranque sin cliente Oracle | Falla: `DPI-1047 Cannot locate a 64-bit Oracle Client library` |
| Con Instant Client basic-lite 23 sobre Ubuntu 24.04 | Funciona. +171 MB (necesita `libaio1t64` y el enlace `libaio.so.1`) |
| Métricas propias (TOML) | Funcionan |
| `scrapeinterval` por métrica | Se respeta: la métrica a 60 s quedó cacheada entre lecturas de 20 s |
| Pool por defecto | Sin sesiones persistentes; unos 1.100 ms de CPU por lectura |
| Pool 2/2 persistente | 61 ms de CPU por lectura (×18 menos); duración de la lectura 50 ms |
| `v$diag_alert_ext` con `C##PULSE_MON` en CDB$ROOT | Requiere `GRANT SELECT ON SYS.V_$DIAG_ALERT_EXT` explícito (no va en `SELECT_CATALOG_ROLE`); 5.660 entradas en 80 ms |
| `v$resource_limit` con `C##` | 27 filas, 10 ms |
| `gv$` frente a `v$` | Mismo coste en instancia única |

### 5.3 Prueba local del exporter oficial v2.5.3

Binario `oracledb_exporter-2.5.3.linux-amd64` (21 MB, compilado con `godror`, que
requiere Instant Client) sobre Ubuntu 24.04 con Instant Client basic-lite. Dos
conexiones: `libra_pdb` (`PULSE_MON`, servicio `libra`) y `libra_cdb`
(`C##PULSE_MON`, servicio `CDB`). `metrics.scrapeInterval: 15s`, pool 2/2 y 1/1.

| Prueba | Resultado |
|---|---|
| Conexión a PDB y CDB | `oracledb_up = 1` en ambas |
| Métricas propias (TOML) | Cargadas |
| Lectura por intervalo (`scrapeInterval`) | Duración: 52 ms el PDB, 115 ms el CDB |
| Conexiones persistentes | Sí: las sesiones mantienen su hora de *logon* |
| Memoria del proceso | **21,6 MB** (Alloy en la misma prueba: 54,7 MB) |
| `alert.log` con `C##` | Fichero `alert-libra_cdb.log`, JSON por línea: `timestamp`, `database`, `moduleId`, `ecid`, `message`, `level` |
| Entrada de prueba escrita en el PDB (`dbms_system.ksdwrt`) | Aparece en el fichero del CDB en menos de 15 s |
| Primera ejecución | Vuelca **todo el histórico** del `alert.log` (5.663 líneas, 1,2 MB) |
| Reinicio del exporter | **No duplica**: continúa desde la última entrada del fichero |
| `alert.log` desde la conexión del PDB | `ORA-00942` sobre `V_$DIAG_ALERT_EXT`, reintenta cada 60 s (ruido en el log del exporter) y deja un fichero vacío |

Conclusiones para el diseño:

- **Exporter oficial como lector único**: confirmado.
- Con `C##`: el `alert.log` sale de la conexión al CDB, que incluye los mensajes de todos los PDB. El campo `con_id` no se exporta, así que no se distingue de qué PDB viene cada entrada.
- Sin `C##`: dar a `PULSE_MON` `SELECT` sobre `V_$DIAG_ALERT_EXT` para que no haya errores (desde el PDB devuelve 0 filas), o comprobar si `log.disable` puede aplicarse por base de datos.
- **Primer arranque:** filtrar en Alloy las entradas anteriores a una antigüedad máxima, o aceptar la carga inicial del histórico en Loki (que puede rechazar entradas demasiado antiguas según su configuración).
- **Rotación:** el fichero crece sin límite; Pulse tiene que rotarlo (logrotate o equivalente).
- **Nivel:** el campo `level` no es fiable (un *resize* de datafile salió como `ERROR`). Para las alertas hay que clasificar por el texto (`ORA-`, `TNS-`…), no por ese campo.
- **Memoria:** con 21,6 MB, el proceso nuevo por sí solo no obligaba a ampliar el límite de 2 GB. Aun así, el contenedor pasa a requerir 4 GB de RAM como mínimo (límite de 4096 MB en `dockerfiles_version.xml`).

---

### 5.4 Pruebas de la imagen integrada (`libra_pulse:oracle-test`)

Usuario `PULSE_LIBRA` creado con `docs/oracle/scripts/crear_usuario_pulse.sql`, solo en el PDB.

| Prueba | Resultado |
|---|---|
| Compilación | Imagen de 3,19 GB; la capa de Oracle añade 201 MB |
| Sin configuración (plantilla con `CAMBIAR`) | `oracle-exporter` termina con 0 y no se reintenta; el resto de servicios, en marcha; Alloy sin errores |
| Con configuración (contraseña por `${ORACLE_LIBRA_PWD}`) | `oracledb_up = 1`; todas las métricas `oracledb_*` en Prometheus; `config.yaml` con permisos 600 |
| `alert.log` desde el PDB con el `GRANT` | 543 entradas leídas; el filtro de 24 h deja pasar 6; labels `database`, `severidad`, `ora` en Loki |
| Carga con bloqueo y sesiones en CPU | Bloqueo detectado con sus segundos y el SID bloqueador; sesiones por clase y detalle correctos |
| `ORA-00600` de prueba | Clasificado `critico`; dispara `oracle-alertlog-critico` |
| Consultas de los dashboards | Las 49 responden sin error |
| Reinicio del contenedor | El exporter reanuda y el `alert.log` no se duplica en Loki |
| BD caída (usuario bloqueado y sesiones matadas) | `oracledb_up = 0` y salta `oracle-bd-caida`; al desbloquear vuelve a 1 en menos de 5 min (`connectionBackoff`) |
| Falso positivo `ORA-00000` ("Result = ORA-00000" en los KILL SESSION) | Corregido: no cuenta como error; `ORA-01555` de prueba sí sale como `error` |
| Coste en la BD (10 min con `v$sql`) | **3,1 s de CPU en 10 min ≈ 18 s/h**, 505 ejecuciones, 2 sesiones persistentes. Cuadra con la estimación de 5.1 |
| Correcciones de la revisión (apartado 13) | `ORA-1653` → `critico` con label `ORA-01653`; `ORA-1109` → `error` `ORA-01109`; `TNS-12535` → `error`; Top SQL con 20 series y ningún `sql_id` repetido; YAML inválido → exporter en FATAL tras 3 intentos, resto de Pulse en marcha y `oracle-exporter-caido` disparada; fichero montado como directorio → Oracle desactivado y Pulse arranca; instalación limpia y reinicio → una sola carpeta *Oracle* con 5 dashboards y 8 reglas; script de usuario → perfil `PULSE_MON_PERFIL` sin caducidad y parada con error si el usuario ya existe |
| Coste por consulta | La más cara es la del `alert.log` (≈ 40 ms de CPU por lectura, ≈ 10 s/h); le sigue `v$sysstat` (≈ 18 ms, ≈ 4 s/h) |

---

## 6. Licencias

- Según el *Database Licensing Information User Manual 19c*, el Diagnostics Pack
  cubre `V$ACTIVE_SESSION_HISTORY` (y `X$ASH`), `DBA_HIST_*` (con excepciones),
  `DBA_ADDM_*`, los paquetes `DBMS_WORKLOAD_REPOSITORY`, `DBMS_ADDM`, `DBMS_PERF` y
  los informes AWR/ASH/ADDM.
- Las 19 vistas que usa Pulse (lista en `crear_usuario_pulse.sql`: `v$instance`,
  `v$sysstat`, `v$system_wait_class`, `v$event_name`, `v$session`, `v$process`,
  `v$parameter`, `v$osstat`, `v$sgainfo`, `v$pgastat`, `v$sqlstats`, `v$sql`,
  `v$diag_alert_ext` y seis `dba_*`),
  más `KILL_SESSION_LOG` de la aplicación, **no** están en esa lista.
- DESAENTORNO tiene `control_management_pack_access = NONE`.
- **Regla:** ninguna consulta de Pulse usa AWR ni ASH. Si algún día se añade, irá tras un interruptor por cliente, apagado por defecto.
- Nota: la lista se obtuvo de un resumen del manual. Conviene revisar el apartado *Oracle Diagnostics Pack* directamente antes de la release.

---

## 7. Riesgos y límites

- **Mediciones en entornos de desarrollo con poca carga.** `v$session` crece con
  las sesiones y `v$sqlstats` con los cursores en memoria. **Top SQL es la consulta a
  vigilar** en clientes grandes. Hay que repetir la medición en la BD de un cliente
  grande (scripts en el apartado 12).
- **Juego de caracteres:** basic-lite cubre UTF8, AL32UTF8, WE8MSWIN1252 y WE8ISO8859P1. Si algún cliente usa otro (p. ej. WE8ISO8859P15), hará falta el Instant Client *basic* completo. DESAENTORNO es UTF8 y la BD local, AL32UTF8.
- **Tamaño de la imagen:** +201 MB (Instant Client 171 MB más el exporter).
- **Memoria:** un proceso más (medido en 21,6 MB). El contenedor requiere 4 GB de RAM como mínimo (límite de 4096 MB).
- **Histórico del `alert.log` y Loki:** la primera ejecución vuelca todo el histórico al fichero local; Alloy solo envía a Loki las últimas 24 h.
- **Muestreo:** lo que ocurre entre dos lecturas (picos de pocos segundos) se pierde; los contadores acumulados sí cuadran.
- **Recuperación tras caída:** el exporter espera 5 min (`connectionBackoff`) antes de reintentar la conexión. Es a propósito: con una contraseña errónea, reintentar cada 15 s bloquearía la cuenta por `FAILED_LOGIN_ATTEMPTS` en pocos minutos. La alerta de BD caída puede seguir activa hasta 5 min después de que la BD vuelva.
- **BD colgada:** Pulse sabe que no puede conectar, no el porqué. Ver el servidor de BD cuando Oracle no responde exige un agente en ese servidor (fuera de la beta).

---

## 8. Pendiente de verificar / decidir

- [x] Confirmar en local que el exporter oficial exporta el `alert.log` con `C##` desde CDB$ROOT a un fichero (apartado 5.3).
- [x] Decidir el exporter definitivo: el oficial para todo (apartado 3.2).
- [x] Probar la cadena completa dentro de la imagen de Pulse (apartado 5.4).
- [ ] Ver si compilar el exporter con go-ora (`make go-build TAGS=goora CGO_ENABLED=0`) ahorra los 171 MB del Instant Client. La release oficial solo publica binarios `godror`, así que habría que compilarlo en el CI de Pulse.
- [x] Modo sin `C##`: `GRANT` sobre `V_$DIAG_ALERT_EXT` al usuario del PDB. `C##` no hace falta.
- [ ] Ver cómo hace U_BDINFO para leer el `alert.log` y los tablespaces. Requiere descargar `u_bdinfo.fmb` del Control de Fuentes con confirmación explícita.
- [x] Viabilidad del enlace de Grafana al informe Statspack de U_BDINFO: hecho (apartado 16).
- [x] Cómo recibe Pulse las BD y credenciales: asistente web en `/config/oracle/`, que guarda `/data/oracle-exporter/oracle-databases.yaml` (antes se desplegaba por `dockerfiles_version.xml`); la contraseña puede ir en una variable de entorno (`${VAR}`). Apartado 17.
- [ ] Buscar un entorno de desarrollo (playground) para probarlo después de local.
- [ ] Repetir la medición en la BD de un cliente grande (`mide_coste_consultas.sql`).
- [ ] Configurar los contact points de las alertas (correo, Teams…) por instalación.
- [ ] Revisar el apartado *Oracle Diagnostics Pack* del manual de licencias antes de pasar a producción.
- [ ] Probar con una BD 19c no CDB. Varias BD en el mismo Pulse: probado en local con dos PDB y conexión `C##` (apartado 15).
- [ ] Revisión 5: medir `segmento` y `top_sql` en una BD grande y ajustar sus `querytimeout`; una consulta que supera el timeout se reintenta cada 15 s en vez de en su intervalo.
- [ ] Revisión 6: los errores de instancia (archiver, FRA, procesos background) se escriben en el `alert.log` del CDB y no se ven desde el PDB. Documentar o añadir una conexión `C##` solo para el `alert.log`.
- [ ] Revisión 8: vigilar la cardinalidad (`prometheus_tsdb_head_series`) por los labels `sql_id` y `sid`; si crece, pasar `sesiones_detalle` a 1 min.
- [ ] Revisión 9: el build de la imagen descarga de `download.oracle.com` y `github.com` en cada instalación. Alojar los binarios en libraupdate (los SHA-256 ya están fijados) o documentar el requisito de salida.
- [x] Revisión 10: `crear_usuario_pulse.sql` y `crear_usuario_pulse_cdb.sql` quedan solo en el repo, como referencia: no se publican en S3 (los usuarios los crea Sistemas con su herramienta).
- [ ] Instalaciones que tengan un `dashboards.yaml` propio: sin el provider `oracle` no cargan los dashboards de Oracle.

---

## 9. Issue fase 2: instrumentación del PL/SQL

> **Título:** Telemetría de LIBRA desde PL/SQL (eventos, duraciones y trazas) hacia Pulse
>
> **Contexto:** la beta cubre la salud de la BD por polling. Falta ver qué hace
> LIBRA por dentro: duración de procesos de negocio (p. ej. facturación), errores
> de packages y trazas de extremo a extremo (Forms/LISA → Java → PL/SQL).
>
> **Propuesta:**
> - Package de telemetría que escribe en un buffer local que sobrevive al
>   *rollback* (transacción autónoma o AQ con visibilidad inmediata), sin llamadas
>   HTTP dentro de la transacción de negocio.
> - Job que envía por lotes a Alloy en OTLP/HTTP (logs, métricas y *spans*).
> - Propagación del `traceparent` desde Java/LISA a la sesión PL/SQL.
>
> **Riesgos:** corre dentro de las transacciones de los clientes (no puede fallar
> ni frenar), necesita parche de BD distribuido, ACL de red y decidir qué procesos instrumentar.
>
> **Depende de:** beta de métricas Oracle en Pulse.

Estado: creado el 14-12-2026 como [#17](https://github.com/edisasistemasdeinformacion/Libra-Pulse/issues/17).

---

## 10. Fuentes

- [Productionizing Oracle Database Metrics Exporter (redstack.dev)](https://redstack.dev/2026/05/26/productionizing-oracle-database-metrics-exporter-least-privilege-private-scraping-and-operational-ownership/)
- [Oracle exporter: configuración](https://oracle.github.io/oracle-db-appdev-monitoring/docs/configuration/config-file/)
- [Oracle exporter: introducción](https://github.com/oracle/oracle-db-appdev-monitoring/blob/main/site/docs/intro.md)
- [Oracle exporter: publicación OTLP](https://github.com/oracle/oracle-db-appdev-monitoring/blob/main/site/docs/configuration/otlp.md)
- [Oracle exporter v2.5.2 (lectura por intervalo)](https://github.com/oracle/oracle-db-appdev-monitoring/releases/tag/v2.5.2)
- [iamseth/oracledb_exporter (archivado)](https://github.com/iamseth/oracledb_exporter)
- [Oracle DB Exporter: reemplazado por el oficial](https://faun.dev/toolbox/oracle-db-exporter/)
- [Alloy: prometheus.exporter.oracledb](https://grafana.com/docs/alloy/latest/reference/components/prometheus/prometheus.exporter.oracledb/)
- [Alloy: database_observability](https://grafana.com/docs/alloy/latest/reference/components/database_observability/)
- [Grafana: Oracle aún no soportado en Database Observability](https://grafana.com/docs/learning-hub/intro-to-db-olly/03-database-integrations/18a-oracle-integration/)
- [Grafana Cloud: integración OracleDB](https://grafana.com/docs/grafana-cloud/observe-and-act/monitor-infrastructure/integrations/integration-reference/integration-oracledb/)
- [Alloy v1.16.0: release notes](https://newreleases.io/project/github/grafana/alloy/release/v1.16.0)
- [Oracle 19c Licensing Information](https://docs.oracle.com/en/database/oracle/oracle-database/19/dblic/Licensing-Information.html)
- [MOS 860915.1: latch library cache al consultar V$SESSION/V$ACCESS](https://support.oracle.com/knowledge/Oracle%20Database%20Products/860915_1.html)
- [Tanel Poder: Session Snapper](https://tech.e2sn.com/oracle-scripts-and-tools/session-snapper)
- [OraSASH](https://www.dbmasters.at/db/masters/artikel/orasas--die-alternative-zum-diagnostic-pack)
- [MP-ASH-Viewer](https://github.com/mpontes-stack/MP-ASH-Viewer)
- [AWR/ASH sin Diagnostics Pack (Panorama)](https://rammpeter.blogspot.com/2017/11/oracle-db-awr-and-ash-without.html)
- [Bloqueos en 19c sin Diagnostics Pack](https://dev.to/masterdatatraining/oracle-19c-blocking-chains-without-diagnostics-pack-a-read-only-vsession-lock-tree-for-standard-3h81)
- [Quest: contención en la shared pool](https://blog.quest.com/product-post/identifying_shared_pool_contention/)
- Base de conocimiento de Edisa: ficha de U_BDINFO y novedades del entorno 6.3.9.

---

## 11. Tareas manuales

### 11.1 Por cliente (DBA del cliente)

- [ ] **Crear el usuario de monitorización en el PDB** con
  `docs/oracle/scripts/crear_usuario_pulse.sql` (como DBA, conectado al PDB de LIBRA).
  Pide usuario (por defecto `PULSE_MON`) y contraseña; da `CREATE SESSION` y
  `SELECT` sobre 17 vistas y termina comprobando que estén las 17. Pide también el
  esquema de la aplicación (vacío = no): si se indica, da `SELECT` sobre su
  `KILL_SESSION_LOG` y crea el sinónimo (18 en la comprobación). No hace falta
  usuario común `C##`.
- [ ] Abrir la red: el host de Pulse tiene que llegar al listener de la BD (1521 o el que use).
- [ ] Comprobar el juego de caracteres:
  ```sql
  SELECT value FROM nls_database_parameters WHERE parameter = 'NLS_CHARACTERSET';
  ```
  Si no es UTF8, AL32UTF8, WE8MSWIN1252 ni WE8ISO8859P1, avisar: hace falta la imagen con Instant Client completo.
- [ ] Confirmar si el cliente tiene licencia del Diagnostics Pack. Hoy no se usa, pero hay que anotarlo.
- [ ] Comprobar que Statspack está activo para el análisis de detalle con U_BDINFO.
- [ ] Para abrir ese informe desde Pulse: U_BDINFO funcionando y
  `GRANT EXECUTE ON <esquema de LIBRA>.PKG_SP_AWR_REPORT TO PULSE_MON` (apartado 16).
- [ ] Revisar el perfil del usuario (caducidad de contraseña, bloqueos) para que la monitorización no se caiga sola.

### 11.2 Al desplegar Pulse

- [ ] Abrir Pulse y rellenar el asistente de Oracle (`/config/oracle/`): usuario, contraseña (o `${VARIABLE}` definida en el contenedor, editando el fichero) y `host:puerto/servicio`. Pulsar *Probar conexión* y después *Guardar y aplicar*; no hace falta reiniciar el contenedor.
- [ ] Crear en Grafana el contact point y la política de notificación para las alertas con label `origen=oracle`.
- [ ] Igual para `origen=galileo` y `origen=lisa` (apartado 21), si se quieren esos avisos.
- [ ] Asegurar 4 GB de RAM como mínimo para el contenedor (límite de 4096 MB en `dockerfiles_version.xml`; el exporter usa unos 22 MB).
- [ ] Comprobar en la pantalla Resumen que `oracledb_up = 1` y que la duración de cada lectura queda muy por debajo del intervalo.
- [ ] Pasados 30 min, ejecutar `mide_coste_consultas.sql` y anotar el coste.

### 11.3 Limpieza del entorno local de la prueba

- [ ] Contenedor y volumen de la prueba integrada: `docker rm -f pulse-ora && docker volume rm pulse-ora-data`.
- [ ] Entradas `PRUEBA2 PULSE ...` del `alert.log` local (pruebas de clasificación de códigos). Inocuas.
- [ ] Perfil `PULSE_MON_PERFIL` en el PDB `LIBRA` local (creado por la prueba del script).
- [ ] Imagen de prueba: `docker rmi libra_pulse:oracle-test`.
- [ ] Imágenes del spike, si quedan: `docker rmi oracle-exporter-spike alloy-oracle-spike`.
- [ ] BD local `libraoracledb26ai` (playground, opcional): usuarios `PULSE_MON` y `PULSE_LIBRA` (PDB `LIBRA`; este con `SELECT` sobre `v_$sql` y `LIBRA.KILL_SESSION_LOG` y sinónimo `PULSE_LIBRA.KILL_SESSION_LOG`), `C##PULSE_MON` (CDB) y tabla `LIBRA.PULSE_PRUEBA_BLOQUEO`.
- [ ] BD local, prueba del informe Statspack (PDB `LIBRA`): Statspack instalado (esquema `PERFSTAT`, snapshots de prueba), `LIBRA.PKG_SP_AWR_REPORT` con sus 25 permisos y el usuario `PULSE_STATSPACK`. Para quitar Statspack: `spdrop.sql`.
- [ ] Filas de prueba de `LIBRA.KILL_SESSION_LOG` en la BD local: `DELETE FROM libra.kill_session_log WHERE id IN (-1, -2)`.
- [ ] Carpeta de prueba de dashboards personalizados del scratchpad (montada en `/apps/resources` de `pulse-ora`).
- [ ] Las entradas de prueba `ORA-20999: PRUEBA PULSE...` y `ORA-00600 ... [PRUEBA PULSE]` quedan en el `alert.log` de la BD local. Son inocuas.

---

## 12. Scripts

En `docs/oracle/scripts/` (Windows-1252, CRLF):

- `crear_usuario_pulse.sql`: crea el usuario de monitorización con los permisos mínimos.
  Las BD con el usuario creado antes del 15-12-2026 necesitan además, para la
  métrica `memoria` (SGA y PGA), estos dos permisos, que da Sistemas como SYS:
  `GRANT SELECT ON sys.v_$sgainfo TO <usuario>;` y `GRANT SELECT ON sys.v_$pgastat TO <usuario>;`
  (con `CONTAINER=CURRENT` para el usuario común `C##` de `crear_usuario_pulse_cdb.sql`).
  Sin ellos esa métrica no se publica y el resto sigue igual.
- `mide_coste_consultas.sql`: coste real del exporter en la BD (dos fotos de `v$sql` separadas por N minutos, proyectadas a una hora) y sus sentencias más caras.

La medición previa de las 18 consultas candidatas (`mide.sql`, `p2.sql`) se hizo desde el scratchpad de la sesión y no se incorpora: era para elegir las consultas, no para repetirla en clientes.

---

## 13. Revisión de código (14-12-2026)

Revisión completa de la rama (modelo Fable, solo lectura). Corregido en la misma PR:

1. Códigos del `alert.log` sin ceros (`ORA-1653`) no se clasificaban: la alerta de error crítico no saltaba con tablespaces llenos.
2. `top_sql` emitía filas duplicadas por `sql_id` (una por plan): cifras incompletas y picos falsos en `increase()`.
3. Si el exporter moría, ninguna alerta avisaba (sin datos = OK) y Supervisor lo relanzaba sin fin: nueva regla `oracle-exporter-caido` y `startsecs=10`/`startretries=3`.
4. Montar `oracle-databases.yaml` desde un fichero inexistente (Docker crea un directorio) abortaba el `entrypoint.sh` y tumbaba todo Pulse.
5. (Revisión 7) UNDO fuera de la alerta de tablespace lleno.
6. (Revisión 11) Perfil propio sin caducidad de contraseña y `WHENEVER SQLERROR EXIT` en el script de usuario.
7. Además: el fichero con contraseñas se crea ya con permisos 600 (`umask 077`).

A petición del usuario, los dashboards pasan a la carpeta *Oracle* de Grafana, junto a las alertas (antes la carpeta aparecía vacía en la lista de dashboards).

Pendientes de la revisión: apartado 8.

---

## 14. Mejoras tras ver los paneles (14-12-2026)

Peticiones: en el Top SQL no se veía qué SQL está cargando la BD; Sesiones y
bloqueos debía parecerse a U_BDBLQ; dashboards agrupados por carpetas.

### 14.1 SQL que carga la BD

- **Ranking por segundos de BD, como un ASH ligero y sin licencia:** cada 15 s
  `sesiones_detalle` cuenta las sesiones activas por `sql_id` y programa;
  `sum_over_time(...[rango]) * 15` da los segundos de BD de cada SQL en el rango
  elegido. Es lo que hace ASH con muestreo de 1 s, sin tocar `V$ACTIVE_SESSION_HISTORY`.
- **Texto:** `sql_texto` (1 min) busca en `v$sql` el texto de las SQL de las sesiones
  activas y de los bloqueadores (`NVL(sql_id, prev_sql_id)`), con los literales
  cambiados por `?` (cadenas y números) y cortado a 150 caracteres. `top_sql` lleva
  el mismo texto enmascarado sacado de `v$sqlstats`.
- **Coste de `v$sql`:** con `IN` o join contra las sesiones Oracle recorre la vista
  entera (2,3 s en local). Con una subconsulta escalar por `sql_id` + `child_number`
  usa el índice interno de la vista fija: 0,01–0,04 s. Se excluyen las SQL del
  propio exporter (`client_info = 'oracledb_exporter'`).
- **En qué espera cada SQL:** se cruza `sesiones_detalle` por `sql_id` y clase de
  espera; `top_sql` añade `user_io_wait_time`, `application_wait_time` (bloqueos)
  y `concurrency_wait_time`.

### 14.2 Sesiones y bloqueos al estilo de U_BDBLQ

Referencia: las pestañas de `u_bdblq.fmb` (Bloqueos de Base de Datos, Sesiones en
Base de Datos, Histórico de Sesiones Cerradas), sobre `gv$session`, `gv$lock` y `gv$sql`.

- Usuario y programa LIBRA se sacan de `CLIENT_INFO` (`USUARIO|PROGRAMA|ID_PORT`;
  desde el 16-12-2026, todos los formatos de `pkpantallas`: ver §20).
- `bloqueo`: sesión bloqueada (usuario BD, usuario/programa LIBRA, máquina, usuario
  SO, módulo, evento, objeto por `row_wait_obj#`, `sql_id`) y bloqueador final
  (`NVL(final_blocking_session, blocking_session)`) con su usuario/programa LIBRA,
  máquina, estado y `sql_id`. Valor: segundos bloqueada. 0,19 s en local. En RAC,
  el bloqueador solo se cruza por SID si es de la instancia de Pulse
  (`blocking_instance`); si no, `bloqueador_estado` = «otra instancia n».
- `sesion_bd`: sesiones de usuario con tiempo en el estado y PGA (`v$process`).
  Sin las sesiones sin usuario ni las etiquetas que cambian a cada llamada
  (evento y `sql_id`, que están en `sesiones_detalle`). El módulo sí va:
  identifica las sesiones de IA y de otras herramientas.
- `sesion_cerrada`: `KILL_SESSION_LOG` de las últimas 24 h (lo escribe LIBRA al
  matar sesiones: origen B, I o P). Necesita el grant y el sinónimo del script; sin
  ellos la métrica da error en el log del exporter y el panel queda vacío.
- Probado en la BD local con un escenario de bloqueo (EDISA/ALBARAN bloquea a
  PRUEBA/PEDIDOS sobre `LIBRA.PULSE_PRUEBA_BLOQUEO`) y una sesión en bucle de CPU
  (PRUEBA/FACTURAS): los paneles muestran la cadena, las dos SQL con su texto y el
  ranking por segundos de BD.

### 14.3 Carpetas de Grafana

Un provider por carpeta en `dashboards.yaml`, con directorios hermanos (un provider
recorre las subcarpetas de su ruta): **Galileo** (`dashboards/`, Operations Center
sigue siendo la home), **Portal Galileo** (`dashboards-portal/`), **LRS**
(`dashboards-lrs/`), **Oracle** (`dashboards-oracle/`) y **Personalizadas**
(`/apps/resources`). Se quita el enlace `dashboards/resources -> /apps/resources`
del Dockerfile, que duplicaba los personalizados dentro del provider de Galileo.
Los UID no cambian, así que los enlaces guardados siguen funcionando.

En una instalación existente, cambiar `folder` en un provider no mueve los dashboards
que ya cargó si el fichero no cambia: la carpeta Galileo salía vacía y sus dashboards
seguían en General. Por eso el provider pasa de `galileo` a `galileo-carpeta`: al
arrancar, Grafana borra los del provider que ya no existe y los vuelve a crear en la
carpeta. Portal y LRS no lo necesitan porque cambian de provider. Probado sobre el
volumen de datos de la prueba anterior.

Lo mismo le pasaba a `custom-resources` (los de `/apps/resources`), que ya existía
en la 1.0.75 sin carpeta: al actualizar, los dashboards del cliente se quedaban en
General y no en Personalizadas. Lo detectó la prueba de actualización
(`tests/actualizacion`) y el provider pasa a llamarse `personalizadas`.

---

## 15. Entornos compartidos (14-12-2026)

Diseño completo: `docs/superpowers/specs/2026-12-14-pulse-entornos-compartidos-design.md`.

- Claves opcionales en `oracle-databases.yaml`: `cdb`, `tipo` (`pdb`|`cdb`) y
  `codigo_instalacion_erp`. Las lee `configs/oracle/generar_config_oracle.py`
  (Python sin librerías) y no llegan al exporter: se traducen a `labels:` (`cdb`,
  `libra_codigo_instalacion`) y a `databases = [...]` en cada `[[metric]]`.
- Métricas de instancia (`# grupo: instancia` en el TOML): `instancia`, `so`,
  `so_tiempo` y los procesos de `limites`. Se leen desde la conexión `tipo: cdb`
  o, si no hay, desde el primer PDB de cada `cdb`. `limites` se parte en dos
  `[[metric]]` con el mismo `context` (mismos nombres de serie).
- Medido en la BD local: desde un PDB, `V$PROCESS` devuelve todos los procesos de
  la instancia (151 frente a 154 desde root); `V$SESSION` solo las del PDB y las
  de fondo, y `sessions` es modificable por PDB.
- Usuario `C##`: `CONTAINER=ALL` (con `CONTAINER=CURRENT`, ORA-65094) y
  `CONTAINER_DATA=ALL`. Sin `CONTAINER_DATA`, desde root `V$DIAG_ALERT_EXT` solo
  trae `CON_ID` 1 (4012 filas); con él, también los PDB (CON_ID 2, 3, 4, 6) y la
  instancia.
- Con `tipo: cdb`, Alloy solo lee el `alert-<conexión C##>.log`
  (`/etc/alloy/oracle-alert-targets.json`, generado en el arranque).
- Pendiente: medir la carga con decenas de PDB en un entorno real.

---

## 16. Informe Statspack desde los dashboards (15-12-2026)

Diseño completo: `docs/superpowers/specs/2026-12-15-pulse-statspack-design.md`.

- Enlaces en las gráficas de carga de *Resumen* (sesiones activas, tiempo de BD)
  y en el top 10 de *SQL*: «Informe Statspack de esta hora» (al pinchar en un
  punto, `t=${__value.time}`) y «Informe Statspack del rango» (`from`/`to` del
  dashboard). La nota de *Incidencias* y el botón «Informe Statspack» de la
  cabecera de *Resumen* enlazan el del rango. El top 10 de *SQL* separa cada SQL
  por BD (`sum by (database, sql_id)`) y el enlace de la hora abre el informe de
  la BD de la línea pinchada (`var-database=${__field.labels.database}`).
- Con varias BD seleccionadas, la página para elegir solo ofrece esas.
- Si sqlplus se corta por tiempo, la consulta sigue en Oracle. Por eso el script
  que genera el informe marca su sesión (`dbms_application_info.set_module`,
  módulo `PULSE_STATSPACK`) y el que lista snapshots mira antes en `v$session` si
  sigue activa: si es así y el informe no está en caché, responde 503 «La base de
  datos sigue generando un informe anterior» sin lanzar otro.
- Los atiende `configs/oracle/informe_statspack.py` (Python sin librerías, en
  `127.0.0.1:8688`), publicado por nginx en `/statspack/` con la misma protección
  que Grafana. Lee `/run/oracle-exporter/conexiones.json` (usuario, contraseña y
  URL de cada BD, generado en el arranque y al guardar en el asistente, con
  permisos 600) y lanza sqlplus del Instant Client: `listar_snapshots` y
  `generar_informe` de `PKG_SP_AWR_REPORT`, el mismo paquete que usa U_BDINFO.
  Un informe a la vez; guarda los 20 últimos.
- Elección de snapshots: para un instante, el primero igual o posterior y el
  anterior a ese; para un rango, el último anterior o igual al inicio y el
  primero igual o posterior al fin. Si entre los dos se reinició la BD, no hay
  informe (Statspack no puede restar contadores de dos arranques).
- Hora: `STATS$SNAPSHOT.SNAP_TIME` es hora local de la BD; se pasa a UTC con el
  desfase actual de la BD (`SYSTIMESTAMP`). Un instante del otro lado de un cambio
  de hora puede caer en el intervalo de al lado.
- El HTML se sirve con `Content-Security-Policy: sandbox`: aunque el informe trae
  texto de SQL, no puede ejecutar nada.
- Requisitos en la BD: U_BDINFO funcionando y `GRANT EXECUTE` sobre el paquete al
  usuario de Pulse. `PKG_SP_AWR_REPORT` se compila con `$$disponible_statspack`,
  que `pk_libra_compila` solo activa si el esquema de LIBRA tiene permisos
  directos (no por rol) sobre lo que lee; si no, el paquete responde
  `SP-SPNODISP`. Como DBA:

  ```sql
  GRANT SELECT ON perfstat.stats$buffer_pool_statistics TO <esquema de LIBRA>;
  GRANT SELECT ON perfstat.stats$database_instance TO <esquema de LIBRA>;
  GRANT SELECT ON perfstat.stats$enqueue_statistics TO <esquema de LIBRA>;
  GRANT SELECT ON perfstat.stats$idle_event TO <esquema de LIBRA>;
  GRANT SELECT ON perfstat.stats$instance_recovery TO <esquema de LIBRA>;
  GRANT SELECT ON perfstat.stats$latch TO <esquema de LIBRA>;
  GRANT SELECT ON perfstat.stats$librarycache TO <esquema de LIBRA>;
  GRANT SELECT ON perfstat.stats$parameter TO <esquema de LIBRA>;
  GRANT SELECT ON perfstat.stats$pgastat TO <esquema de LIBRA>;
  GRANT SELECT ON perfstat.stats$rowcache_summary TO <esquema de LIBRA>;
  GRANT SELECT ON perfstat.stats$seg_stat TO <esquema de LIBRA>;
  GRANT SELECT ON perfstat.stats$seg_stat_obj TO <esquema de LIBRA>;
  GRANT SELECT ON perfstat.stats$sgastat TO <esquema de LIBRA>;
  GRANT SELECT ON perfstat.stats$snapshot TO <esquema de LIBRA>;
  GRANT SELECT ON perfstat.stats$sqltext TO <esquema de LIBRA>;
  GRANT SELECT ON perfstat.stats$sql_plan TO <esquema de LIBRA>;
  GRANT SELECT ON perfstat.stats$sql_plan_usage TO <esquema de LIBRA>;
  GRANT SELECT ON perfstat.stats$sql_summary TO <esquema de LIBRA>;
  GRANT SELECT ON perfstat.stats$sysstat TO <esquema de LIBRA>;
  GRANT SELECT ON perfstat.stats$system_event TO <esquema de LIBRA>;
  GRANT SELECT ON perfstat.stats$sys_time_model TO <esquema de LIBRA>;
  GRANT SELECT ON perfstat.stats$time_model_statname TO <esquema de LIBRA>;
  GRANT SELECT ON perfstat.stats$waitstat TO <esquema de LIBRA>;
  GRANT SELECT ON sys.v_$instance TO <esquema de LIBRA>;
  GRANT SELECT ON sys.v_$database TO <esquema de LIBRA>;
  GRANT EXECUTE ON <esquema de LIBRA>.pkg_sp_awr_report TO pulse_mon;
  ```

  Y después, conectado como el esquema de LIBRA, recompilar lo que depende de
  Statspack: `EXEC pk_libra_compila.recompila_objetos_flag('disponible_statspack');`

- Prueba local (imagen con el código de la rama contra la BD local 26ai, con
  snapshots tomados con carga): el rango del dashboard da el informe 1-4; un punto
  de *Tiempo de BD* a las 15:59:30, el 4-5; uno del top 10 de *SQL* a las
  16:01:30, el 5-6. La nota de *Incidencias* sale con el enlace interpolado y en
  pestaña nueva. Sin sesión, nginx manda a `/login`; un instante posterior al
  último snapshot y la falta del `GRANT EXECUTE` dan su página explicativa (404 y
  503). Informe de unos 400 KB en menos de 1 s.

---

## 17. Asistente de configuración (15-12-2026)

Diseño completo: `docs/superpowers/specs/2026-12-15-wizard-oracle-design.md`.

Las BD ya no se configuran subiendo `oracle-databases.yaml` por GALUPDATE. Se hace en Pulse, en `/config/oracle/`. Solo para administradores de Grafana (rol Admin de la organización o administrador del servidor): el enlace de LIBRA entra como administrador; por `/login`, solo los usuarios con rol Admin (el resto recibe un 403).

- **Primera vez.** Mientras no haya ninguna BD configurada y no se haya pulsado *Ahora no*, al entrar en Pulse (`/`) desde LIBRA aparece el asistente (por `/login` no se redirige: un Admin lo abre en `/config/oracle/`). *Ahora no* lo deja de mostrar; quitar todas las BD cuenta como *Ahora no*. Después se abre en `/config/oracle/` o desde el enlace *Configurar BD Oracle* de *Oracle · Resumen*.
- **Formulario.** Nombre, servicio (`host:puerto/servicio`), usuario, contraseña (en blanco al editar: conserva la guardada), CDB, tipo (PDB o `C##`) y código de instalación (viene relleno con `DOCKER_NAME`). *Probar conexión* conecta como el exporter y lista los permisos que falten. *Guardar y aplicar* no reinicia el contenedor: regenera también `conexiones.json` y reinicia solo el exporter de Oracle y el servicio del informe Statspack (apartado 16), para que olvide las conexiones rechazadas y los informes de la configuración anterior.
- **Dónde se guarda.** `/data/oracle-exporter/oracle-databases.yaml`, 600, propietario `telemetry`. Mismo formato `databases:` de siempre: se conservan las contraseñas `${VAR}` y las claves de ajuste. Si el YAML resultante no lo acepta `generar_config_oracle.py`, el fichero anterior queda intacto.
- **Migración.** En el arranque, si existe `/etc/oracle-exporter/oracle-databases.yaml`, es válido (sin `CAMBIAR`) y no existen ni `/data/oracle-exporter/oracle-databases.yaml` ni la marca `.wizard-omitido`, se copia a `/data`.
- **Inicio de Grafana.** Con BD, *Oracle · Resumen*; sin BD, *Galileo*. Solo se cambia si la preferencia de la organización está vacía o es uno de esos dos.
- **Usuario en la BD.** Sin cambios: lo crea Sistemas con `docs/oracle/scripts/crear_usuario_pulse.sql`.

## 18. Dashboard Oracle · Statspack (16-12-2026)

Diseño: `docs/superpowers/specs/2026-12-15-pulse-dashboard-statspack-design.md`.
Plan: `docs/superpowers/plans/2026-12-16-pulse-dashboard-statspack.md`.

Métricas nuevas (acumuladas desde el arranque salvo `undo`; en Grafana,
`increase()`/`rate()`):

| Context | Vista | Labels | Intervalo | Selección |
|---|---|---|---|---|
| `eventos` | `v$system_event` | `evento`, `clase` | 1 min | sin la clase Idle, con esperas |
| `segmento_estadistica` | `v$segstat` + `dba_objects` | `propietario`, `objeto`, `subobjeto`, `tipo`, `estadistica` | 5 min | 20 por estadística: lecturas lógicas y físicas, escrituras físicas, row lock, ITL y buffer busy waits |
| `fichero_es` | `v$filestat`/`v$tempstat` + `v$datafile`/`v$tempfile` + `v$tablespace` | `tablespace`, `fichero`, `tipo` | 5 min | hasta 200 ficheros, por lecturas |
| `latch` | `v$latch` (grupo instancia) | `latch` | 5 min | 20 con más sleeps (o fallos) |
| `undo` | `v$undostat` | — | 5 min | último intervalo cerrado (el más reciente está a medias) |
| `libreria` | `v$librarycache` | `espacio` | 5 min | todos |

- `sysstat` añade `consistent_gets`, `db_block_gets`, `lecturas_fisicas_cache`,
  `parse_cpu_cs`, `parse_total_cs`, `ordenaciones_memoria` y `ordenaciones_disco`
  para los ratios de eficiencia.
- `top_sql` pasa de los 20 primeros por tiempo a la unión de los 20 primeros por
  tiempo, CPU, lecturas lógicas, lecturas físicas y ejecuciones (hasta 100). Los
  paneles de Oracle · SQL siguen con su `topk(20)` por tiempo.
- Medido en el playground (23ai, PDB `LIBRA`): todas por debajo de 0,25 s salvo
  `top_sql` (0,6–0,8 s, frente a 0,4 s antes). Los nombres de los segmentos se
  buscan con subconsultas escalares por `object_id`: el join con `dba_objects`
  la recorría entera (1,3 s y 110.000 lecturas lógicas, frente a 0,2 s y 1.600).

## 19. Sin los esquemas de Oracle (16-12-2026)

Los colectores de lo que es de un usuario excluyen los esquemas mantenidos por
Oracle (`ALL_USERS.ORACLE_MAINTAINED = 'Y'`, desde 12c: SYS, SYSTEM, DBSNMP,
AUDSYS, XDB...). `ALL_USERS` lista todos los usuarios sin permisos extra; dentro
de un PDB trae también los comunes (SYS, SYSTEM), marcados igual. Los `C##` que
cree un DBA no están marcados y siguen apareciendo.

| Context | Filtro | Columna |
|---|---|---|
| `sesiones_activas`, `sesiones_detalle`, `sesiones`, `sesion_bd` | sí | `v$session.username` (las de fondo, sin usuario, siguen en `sesiones`) |
| `bloqueos`, `bloqueo` | solo la sesión bloqueada | `v$session.username` de la bloqueada; el bloqueador, de quien sea salvo un proceso de fondo de la misma instancia |
| `sql_texto` | rama de sesiones activas | `v$session.username`; la rama de bloqueadores, sin filtro |
| `top_sql` | sí, antes de sacar los top | `v$sql.parsing_schema_name` del primer hijo (`ROWNUM = 1`) |
| `invalidos_detalle`, `segmento`, `segmento_lob` | sí | `owner` |
| `jobs_fallidos_detalle` | sí | `dba_scheduler_job_run_details.owner` |
| `sesion_cerrada` | sí | `kill_session_log.usuario` (usuario de BD) |
| `segmento_estadistica` | sí, antes del top | propietario en `dba_objects` por `obj#` |
| `instancia`, `sysstat`, `esperas`, `limites`, `so_tiempo`, `so`, `memoria`, `tablespace`, `eventos`, `fichero_es`, `latch`, `undo`, `libreria` | no | son de la instancia o del PDB; SYSTEM y SYSAUX se siguen vigilando por capacidad |

- Forma: `NOT EXISTS (SELECT 1 FROM all_users u WHERE u.username = <col> AND
  u.oracle_maintained = 'Y')`. `NOT IN` descartaría las sesiones con
  `username` NULL.
- Bloqueos: un bloqueador de SYS (un job de mantenimiento, un DBA conectado como
  SYSDBA) que para a LIBRA es justo lo que hay que ver; por eso solo se quitan
  las sesiones bloqueadas de Oracle. La alerta de bloqueos deja de saltar por
  esperas entre sesiones internas de Oracle.
- `top_sql`: `V$SQLSTATS` no tiene el esquema; se busca en `V$SQL` por `sql_id`
  para cada SQL activa en 15 min, antes de los `ROW_NUMBER`, para que el SQL
  recursivo de SYS no deje fuera al de la aplicación. Con `MAX()` sobre todos los
  hijos la consulta costaba un 50 % más en DESAENTORNO (2,4 s frente a 1,6 s,
  ~1.000 `sql_id`); con `ROWNUM = 1`, lo mismo que antes.
- `segmento_estadistica`: un `NOT EXISTS` con `DBA_OBJECTS` y `ALL_USERS` se
  convierte en un anti-join con `DBA_OBJECTS` entera (2.900 → 88.000 lecturas
  lógicas, +50 % de tiempo). Con el propietario por subconsulta escalar
  (`object_id`, `ROWNUM = 1`) y `NOT IN` sobre `ALL_USERS`: 9.300 lecturas
  lógicas y +10 % de tiempo (0,4 s en DESAENTORNO).
- Resto: mismas lecturas lógicas que antes (±2 %) en DESAENTORNO (19.26) y en el
  playground (23ai).
- Dashboards: ningún panel filtra ni agrupa por usuario de un modo que haya que
  cambiar; solo muestran los labels. El informe Statspack (U_BDINFO) lo genera
  el `spreport` de Oracle y no se toca: sigue listando el SQL de todos los
  esquemas. El recolector `sql-texto` pide el texto de los `sql_id` que ya
  publican las métricas, así que hereda el filtro.

## 20. ¿Qué está penalizando? Carga por parte de LIBRA (16-12-2026)

Petición: ver de un vistazo qué proceso de LIBRA (programa, usuario, package o SQL)
está cargando la BD, y desde cuándo. Sin colector nuevo: se amplían
`sesiones_detalle`, `top_sql` y `sesion_bd`.

**Muestreo sin Diagnostics Pack.** Nada de `V$ACTIVE_SESSION_HISTORY` ni `DBA_HIST_*`.
`sesiones_detalle` ya era un ASH ligero (foto de `V$SESSION` cada 15 s, top 50); ahora
lleva también `usuario_libra`, `paquete` y `paquete_actual`, y lee bien `CLIENT_INFO`.
`sum_over_time(...[rango]) * 15` son los segundos de BD.

**Package, solo el nombre del paquete.** `paquete` es el objeto PL/SQL de entrada
(`PLSQL_ENTRY_OBJECT_ID`, el que llamó el cliente) y `paquete_actual` el que se
ejecuta en ese momento (`PLSQL_OBJECT_ID`), por `DBA_OBJECTS` y `object_id`, después
de agrupar: 28 lecturas lógicas y 0,03 s con dos sesiones dentro de un package en el
playground. El nivel procedimiento queda pendiente: el nombre solo está en
`DBA_PROCEDURES`, y con un valor correlado Oracle la recorre entera (32.700
lecturas lógicas y 0,5 s por package distinto en cada lectura; 8.000-25.000 en
DESAENTORNO). Probado con join y `PUSH_PRED`, `LATERAL`, `DBA_ARGUMENTS` (1-2 s e
incompleta) y propietario + nombre (50.000), y ninguna baja de ahí.

**Cardinalidad.** En LATEST, `sesiones_detalle` daba 309 series en 24 h (con un máximo
de 4 a la vez) frente a 8.235 en el head. Las etiquetas nuevas dependen del programa
y del `sql_id`, y el top 50 limita cada lectura.

**`top_sql`: package que lanza cada SQL y llamadas PL/SQL.** La subconsulta escalar
que ya leía el esquema del primer hijo de `V$SQL` trae también `COMMAND_TYPE`,
`PROGRAM_ID` y `PROGRAM_LINE#` (`V$SQLSTATS` no los tiene), así que no añade
búsquedas en `V$SQL`.
- `tipo`: `PL/SQL` si `command_type = 47` (bloques `BEGIN ... END`, es decir,
  llamadas a PL/SQL) o `SQL`. Un criterio más en la unión de los top: los 20 PL/SQL
  con más tiempo (hasta 120 filas).
- `paquete`: el objeto PL/SQL que lanzó la SQL (`PROGRAM_ID` en `DBA_OBJECTS`), que
  solo se busca para las filas finales.
- `linea`: la línea de ese objeto desde la que se lanzó (`PROGRAM_LINE#`); `-` si no
  la lanzó PL/SQL.
- `llamada`: en los `PL/SQL`, el `PAQUETE.PROCEDIMIENTO` (o `ESQUEMA.PAQUETE.PROC`)
  al que llama el bloque, sacado del texto: el primer nombre tras `BEGIN` (con o sin
  `:r :=`) o, si no, el primer `PK….x` del texto, en mayúsculas y sin comillas. Es la
  forma de ver el procedimiento sin `DBA_PROCEDURES`. En DESAENTORNO:
  `PK_ERP_BACKEND.CALLER`, `PK_ERP_BACKEND.INT_GET_IN`, `DBMS_AQIN.AQ$_DEQUEUE_IN`…
  Varios `sql_id` pueden ser la misma llamada: el dashboard las suma por `llamada`.
- Coste en DESAENTORNO: de 2,2-3,4 s a 2,3-3,1 s (es ruido de `V$SQLSTATS`), con unas
  100 lecturas lógicas más; `linea` y `llamada` no añaden lecturas.
- Sin grants nuevos: `V$SQL`, `V$SQLSTATS` y `DBA_OBJECTS` ya estaban en
  `crear_usuario_pulse.sql`.
- El subprograma que se ejecuta ahora en cada sesión (`PLSQL_SUBPROGRAM_ID`) sigue
  pendiente por lo mismo que arriba: su nombre solo está en `DBA_PROCEDURES`.

**`CLIENT_INFO`, como `pkpantallas_aux.get_propiedad_sesion`.** Se normaliza a
`USUARIO|PROGRAMA` y luego se parte por el primer `|`. Los campos vacíos cuentan:
antes `REGEXP_SUBSTR('[^|]+')` se los saltaba.

| CLIENT_INFO | Usuario LIBRA | Programa |
|---|---|---|
| `USUARIO\|PROGRAMA\|ID_PORT` | USUARIO | PROGRAMA |
| `USUARIO\|PROGRAMA` / `USUARIO\|` | USUARIO | PROGRAMA / `-` |
| `LIBRA <versión>[ (S)]\|USUARIO\|ID_PORT` (menú MDI) | USUARIO | `MENU LIBRA` |
| `R:USUARIO\|PROGRAMA` (reports) | USUARIO | PROGRAMA |
| `<alerta>-<id_cola>` con MODULE `JOB_ALERTAS…` o `JOB ALERTAS: n` | `-` | `ALERTA <alerta>` |

Antes, en el menú MDI salía como usuario «LIBRA v6.2…» y como programa, el usuario.
Se aplica en `sesiones_detalle`, `sesion_bd` y `bloqueo`; 12 casos probados en Oracle
(`test_client_info_en_oracle`, con `PULSE_TEST_ORACLE_DSN`).

**`sesion_bd`** añade `serial`, `spid` (`v$process.spid`), `proceso_cliente`
(`v$session.process`: el PID del frmweb) y `puerto_cliente` (`v$session.port`): se
cruza frmweb → SID → proceso de BD sin lsof.

**Cardinalidad de `sesion_bd`** (review de la parte Oracle, 16-12-2026): cada
sesión es una serie, así que solo lleva etiquetas que no cambian mientras vive la
sesión, más `programa` y `estado`, que usan el filtro y el orden de los paneles,
y `modulo`, que identifica las sesiones de IA (módulo `claude-...`) y de otras
herramientas. Medido en LATEST en 6 h (unas 27 sesiones a la vez): 555 series,
de ellas 480 por sesiones distintas (rotación) y unas 190 de sesiones sin
usuario (conexiones a medio abrir del pool JDBC). Sin las sesiones sin usuario y
sin evento ni `sql_id`, 24 h de LATEST dan 609 series en lugar de 946 (−36 %;
599 sin el módulo). Evento y `sql_id` de las sesiones activas siguen en
`sesiones_detalle`.

**Coste** (DESAENTORNO 19.26, ~100 sesiones; la latencia de red es 0,1 s):
`sesiones_detalle` 0,14 s, `sesion_bd` 0,13 s, `bloqueo` 0,19 s. Sin grants nuevos.

**Dashboard `oracle-carga`** («Oracle · ¿Qué está penalizando?»), enlazado desde
Inicio, Oracle · Resumen y Oracle · SQL:
- Arriba, las cifras de un vistazo.
- Top de programas, packages de entrada y usuarios LIBRA, con sesiones ahora,
  segundos y % del rango.
- Las llamadas PL/SQL y los packages que lanzan las SQL con más tiempo
  (`top_sql`).
- El panel «¿Qué SQL penaliza?» de Oracle · SQL, con sus mismas consultas.
- Quién bloquea a quién.
- Al pulsar: las sesiones del programa o del usuario, quién ejecuta el package, y
  el texto y las estadísticas del SQL_ID.

## 21. Galileo y LISA: llamadas, errores y tiempos (16-12-2026)

Petición: contar y clasificar los errores y tiempos de las llamadas HTTP salientes
de LIBRA (Galileo) y de las peticiones al servicio LISA. Decisión del usuario: de
momento **solo contar y clasificar**; no se publica el contenido de los mensajes
(URL, cabeceras, peticiones, respuestas, trazas ni textos), ni el usuario.

**Tablas, comprobadas en el diccionario de DESAENTORNO** (difieren en algo del
estudio previo):

| Tabla | Lo que se usa | Índices |
|---|---|---|
| `GALILEO_LOG` | `ID`, `FECHA` (`SYSDATE` al grabar, al acabar la llamada), `DISPOSITIVO_SOCKET`, `PROGRAMA`, `GAL_PROXY`, `STATUS_CODE_RESPUESTA`, `FECHA_INICIO_PETICION` / `FECHA_FIN_PETICION` (TIMESTAMP) | `ID` (PK), `ID_TRANSACTION`, `UUID_TRANSACTION`; nada por `FECHA` |
| `LISA_TRANSACTIONS` | `RECEPTION_DATE`, `ID_FUNCTION`, `STATUS_ERROR`, `TIPO`, `RECEPTION_TIME` / `RESPONSE_TIME`, `BD_INIT_TIME` / `BD_END_TIME` | `RECEPTION_DATE`; `FUNCTION_ALIAS` + `RECEPTION_DATE`; `ID_TRANSACTION` (PK) |
| `LISA_FUNCTION_MAPPING` | `ID`, `FUNCTION_ALIAS` (el patrón de la función) | `ID` (PK) |
| `LISA_LOG` | `ID`, `LOG_DATE` (TIMESTAMP), `PRIORITY`, `SOAP_OP` | `ID` + `TICKET` + `USERID` (PK) |

- El usuario de `GALILEO_LOG` es `USUARIO_LIBRA` y los tiempos son las dos fechas
  de petición; no hay columnas de tiempo aparte.
- `GAL_PROXY_TRANSACTIONS` no hace falta para contar: el error útil está en
  `GALILEO_LOG` (`STATUS_CODE_RESPUESTA`). No se pide permiso sobre ella.
- `PK_GALILEO.int_graba_galileo_log` toma `seq_galileo_log.nextval` **antes** de
  decidir si graba (`registrar_log <> 'N'` o estado >= 400): cada llamada consume
  un ID aunque no se grabe. Las correctas solo están si el dispositivo tiene log.
- El `FUNCTION_ALIAS` de `LISA_TRANSACTIONS` lleva los valores de la ruta REST
  (`junit/proc_simple_blob/id/3`, fechas, ids): sin acotar y con datos de la
  petición. Se publica el patrón de `LISA_FUNCTION_MAPPING` por `ID_FUNCTION`
  (`JUNIT/PROC_SIMPLE_BLOB/ID/{P_ID_TEST}`). Dos mapeos pueden tener el mismo
  alias (método HTTP distinto): se suman, para no repetir etiquetas.
- LISA graba la transacción al recibirla y la actualiza al responder: la ventana
  de `lisa_peticiones` va de 6 a 1 min atrás para que las peticiones terminen.

**Colectores** (bloque propio en `oracle-metrics.toml`, entre `jobs_fallidos_detalle`
y la sección «Cada 1 h»; ventana fija de 5 min):

| Colector | Cada | Etiquetas | Columnas | Coste en DESAENTORNO |
|---|---|---|---|---|
| `galileo_llamadas` | 1 min | `dispositivo`, `programa` (top 30 combinaciones; resto `(otros)`), `gal_proxy`, `resultado` (2xx, 3xx, 4xx, 5xx, sin_respuesta, otro) | `llamadas`, `segundos` | 136 lecturas lógicas |
| `galileo_contador` | 5 min | `dispositivo` (top 40; resto `(otros)`; `(sin dispositivo)`), `gal_proxy`, `resultado` (las 6 clases siempre, a 0 si no hay) | `llamadas_total`: contador de llamadas desde las 00:00 de la BD, para `increase()`; vuelve a 0 a medianoche | 878 lecturas lógicas y 20 ms de CPU (lee dos días) |
| `lisa_peticiones` | 5 min | `funcion` (top 20 por peticiones, errores y segundos; `(otras)`, `(sin mapeo)`), `error` (S/N), `tipo` | `peticiones`, `sin_respuesta`, `segundos`, `segundos_bd`, `segundos_fuera_bd` | 2 lecturas lógicas (+2 por función, PK de `LISA_FUNCTION_MAPPING`) |
| `lisa_log` | 5 min | `operacion` (top 20; `(otras)`), `prioridad` | `errores` | 75 lecturas lógicas |

- **Ventana por ID con sondas.** `GALILEO_LOG` y `LISA_LOG` no tienen índice por
  fecha. Una ventana fija `id > MAX(id) - N` lee hasta N filas anchas aunque no
  haya llamadas: con N = 20.000, 3.858 lecturas lógicas en DESAENTORNO (la tabla
  entera). En su lugar, 8 sondas por la PK (`MAX(id) - 250, 500 … 32.000`;
  `MIN(id) >= ...` y la fecha de esa fila) dan la primera más vieja que la
  ventana, y se lee desde ahí: como mucho el doble de las filas de la ventana.
  Comprobado que cuenta lo mismo que la consulta directa por fecha (88, 174 y 470
  llamadas con ventanas de 1, 3 y 14 días). Tope: 32.000 llamadas (6.400 en
  `LISA_LOG`) en 5 min.
- `segundos_bd` nunca supera `segundos` (`LEAST`); 0 si LISA no llegó a la BD.
  `segundos_fuera_bd` = servicio LISA, red y serialización.
- Validados con `PULSE_TEST_ORACLE_DSN` en DESAENTORNO (19c) y en el playground
  (23ai), y con un usuario creado con `crear_usuario_pulse.sql` en el playground
  (36 vistas concedidas = 29 + 1 + 4 + 2 de Statspack), que luego se borró.
- **Totales de un rango.** Con `scrapeinterval` el exporter devuelve el último
  valor en caché y Alloy lee cada 15 s: cada evento aparece en 20 muestras. Total
  del rango = `sum_over_time(serie[rango]) / 20`; por minuto = `serie / 5`.

**Permisos.** Bloque opcional de `crear_usuario_pulse.sql` con el esquema de
LIBRA: `SELECT` sobre `GALILEO_LOG`, `LISA_TRANSACTIONS`, `LISA_FUNCTION_MAPPING`
y `LISA_LOG` (las que existan) y sinónimo privado de cada una, como
`KILL_SESSION_LOG`. Sin ellos solo fallan estos tres colectores (ORA-00942).
`probar_conexion.py` las comprueba (`TABLAS_GALILEO_LISA`) y, si faltan, solo
avisa. No aplica el filtro de esquemas de Oracle: no son datos por usuario de BD.

**Dashboard `galileo-llamadas-lisa`** («Galileo · Llamadas y LISA», carpeta
*Galileo*, enlazado desde Inicio y con página de ayuda):
- Cifras del rango: llamadas y errores de Galileo, peticiones y errores de LISA,
  tiempo medio de LISA y errores internos.
- Llamadas y errores (4xx, 5xx, sin respuesta) por dispositivo y programa, tiempo
  medio y cuántas por gal_proxy; series por resultado, por dispositivo y directas
  frente a gal_proxy.
- Funciones LISA más lentas y con más errores, con tiempo medio en BD y fuera;
  serie de tiempo en BD frente a fuera.
- Errores internos de LISA por operación y prioridad.
- Enlaces a Explore: logs de `gal_lisa` y `gal_proxy` en Loki (todos y solo
  errores) y sus trazas en Tempo. Desde ahí funcionan los saltos log ↔ traza de
  la PR #70.

**Alertas** (`alerting/galileo-lisa-alertas.yaml`, grupo `galileo-lisa`, carpeta
*Galileo*; etiquetas `origen` = galileo | lisa, `severidad` = aviso, `tipo` =
errores | lentitud):

| Regla | Condición |
|---|---|
| `galileo-errores-dispositivo` | > 9 llamadas 5xx o sin respuesta en 5 min en un dispositivo, durante 10 min |
| `lisa-funcion-errores` | > 9 peticiones con error en 5 min en una función, durante 10 min |
| `lisa-funcion-lenta` | > 30 s de media por petición respondida (con más de 2) durante 15 min |
| `lisa-errores-internos` | > 9 registros de `LISA_LOG` en 5 min, durante 10 min |

- La de Galileo cuenta errores y no un porcentaje: las llamadas correctas solo se
  graban en dispositivos con log, así que el porcentaje saldría inflado. Los 4xx
  no avisan (suelen ser de la petición: permisos, datos).

**Avisar dos veces.** LISA ya avisa por su cuenta:
`pk_gal_lisa_base.notificacion_error` marca `STATUS_ERROR = 'S'` y, si
`NOTIFICA_ERROR` de `LISA_USERS` y de `LISA_FUNCTION_MAPPING` no es 'N' (o se
fuerza), llama a `pk_notificaciones_erp.notificar_error` con el texto del error,
**una notificación por petición**, a los destinatarios de LIBRA. Pulse no lee el
texto y avisa por agregados: ráfagas sostenidas (10 o más cada 5 min durante 10
min), lentitud (que LISA no notifica) y errores del propio servicio (`LISA_LOG`),
a los contact points de Grafana. Con esos umbrales, un error suelto solo llega
por LIBRA; una ráfaga llega por los dos sitios, una vez por Pulse. Si se quiere
evitar del todo, se silencia en Grafana `origen=lisa, tipo=errores` y se deja la
lentitud.

**Pendiente:** publicar mensajes o un top de errores por texto, si se decide;
contact points de `origen=galileo` y `origen=lisa` en cada instalación.
---

## 22. Alertas de LIBRA: PKALRT / PKALRTJOB (16-12-2026)

Fase 1, tras la 0 (las alertas salen como «ALERTA n» en las sesiones). Comprobado
en el diccionario y el código de DESAENTORNO (PKALRT, PKALRTJOB, PKALRT_CTRL,
PKENTORNO):

- **Jobs:** `JOB_ALERTAS` o `JOB_ALERTAS_GR_<id del grupo>` (uno por grupo de
  recursos, `pkalrt.run_alertas` cada 15 s), `JOB_ALERTA_<n>` por cada alerta T o
  Z, `JOB_COLA_<n>_<id_cola>` de un solo uso y `JOB_CTRL_ALERTAS` (vigilante; solo
  si `MENU_PARAM.HORAS_CONTROL_MOTOR_ALERTAS` está informado).
- **Cola `ALRT_ALERTAS_COLA`:** `STATUS` 'EN COLA' → 'EN PROCESO'
  (`FECHA_INICIO_EJECUCION`) y la fila se borra al terminar.
  `EJECUTAR_TIEMPO_REAL`: N motor, R job de la alerta, S job de cola.
- **Errores:** `ALRT_ERRORES_LOG` (alerta 0 = `run_alertas`); el job no falla.
- **Última ejecución:** `ALRT_ALERTAS_AUX` (`FECHA_ULT_EJECUCION`,
  `SEGUNDOS_ULTIMA_EJECUCION`, `ESTADO_TAREA` FINALIZADA/ENCOLA).
- **Motor:** `ALRT_JOB` (`ARRANCADO_JOB_ALERTAS`, `INDICADOR_PARADA`).
- **Sesión:** `CLIENT_INFO` = `<alerta>-<id_cola>`; MODULE `JOB_ALERTAS…` o
  `JOB ALERTAS: <n>`.
- **`ACTIVA`:** S, N o P (P = solo en producción: `pkentorno.es_bbdd_pruebas` = 'N').
- **`REARRANCAR_TIEMPO_REAL`:** 'B' no se para ni se arranca con el motor; 'S' la
  ha parado el motor (`p_parar_alertas`) y la rearranca `p_arranca_alertas`.
- **Producción:** `pkentorno.es_bbdd_pruebas` = 'S' si
  `MENU_PARAM.CODIGO_INSTALACION_ERP` empieza por `t` o contiene `:9`. Pulse ya
  tiene ese código en el label `libra_codigo_instalacion` (sección 15): las reglas
  usan `libra_codigo_instalacion!~"t.*|.*:9.*|"`, que además deja fuera las BD sin
  código. No se pide SELECT sobre `MENU_PARAM`.
- **Horas:** PKALRT graba con `F_CURRENT_DATE` (= `CURRENT_DATE`, con la zona de
  `MENU_PARAM.ZONA_HORARIA_ALERTAS` en el motor o `DBTIMEZONE` sin ella). Los
  colectores comparan con `SYSDATE`: correcto si esa zona es la del servidor
  (DESAENTORNO: Europe/Madrid, `DBTIMEZONE` +00:00).

**Colectores** (bloque propio en `oracle-metrics.toml`, entre el de 5 min y el de
1 h; labels solo `alerta`, `tipo` = `TAREA_PROGRAMADA`, `modo` y `grupo` =
`RSRC_GROUP`):

| Colector | Cada | Qué publica |
|---|---|---|
| `alrt_ejecucion` | 30 s | Por alerta, tipo, modo y grupo: ejecuciones EN PROCESO, segundos de la más larga, huérfanas (sin sesión con su `CLIENT_INFO`, una lectura de `V$SESSION`) y umbral `SEGUNDOS_ALERTA_X_TIEMP_EXC` |
| `alrt_cola` | 1 min | Por modo y grupo: pendientes ya ejecutables y antigüedad de la más vieja |
| `alrt_errores` | 5 min | Por alerta (0 = motor, tipo `-`): ejecuciones con error y errores de la última hora |
| `alrt_ultima` | 5 min | Por alerta activa (S o P) que ha corrido: duración, fin (epoch UTC) y umbral |
| `alrt_motor` | 1 min | Dos consultas que fallan por separado: arrancado y parada pedida (`ALRT_JOB`); jobs `JOB_ALERTAS%` habilitados y `JOB_CTRL_ALERTAS` (`DBA_SCHEDULER_JOBS`) |
| `alrt_sin_job` | 1 min | Alertas T/Z activas sin su `JOB_ALERTA_<n>` habilitado: `activa` (ACTIVA S) y `activa_produccion` (ACTIVA P), fuera las de `REARRANCAR_TIEMPO_REAL` B o S |

Los jobs se buscan en `DBA_SCHEDULER_JOBS` del dueño del sinónimo `ALRT_JOB`
(`USER_SYNONYMS`): en DESAENTORNO hay dos esquemas con tablas ALRT_* (PESCA y CNT).

**Privacidad:** no se leen la descripción, los textos, los destinatarios, los
parámetros, los usuarios ni los mensajes de error (`tests/oracle/test_alertas_libra.py`).

**Coste** (DESAENTORNO 19.26, CPU por ejecución; 161 alertas, 247 filas en cola):
`alrt_ejecucion` 6 ms, `alrt_cola` 3 ms, `alrt_errores` 3 ms, `alrt_ultima` 4 ms,
`alrt_motor` 64 ms y `alrt_sin_job` 36 ms. `DBA_SCHEDULER_JOBS` es la vista cara
(49 ms una sola lectura filtrada por dueño y nombre, frente a 13 ms de DBA_OBJECTS):
por eso cada colector la lee una sola vez y cada minuto. En total, unos 7 s de CPU
por hora (motor 3,8 s y sin job 2,2 s).

**Grants nuevos** (`crear_usuario_pulse.sql`, opcionales: sin ellos solo fallan los
colectores `alrt_*` y Probar conexión avisa):

```sql
GRANT SELECT ON sys.dba_scheduler_jobs TO PULSE_MON;
-- por cada tabla que exista en el esquema de LIBRA (<ESQUEMA>):
GRANT SELECT ON <ESQUEMA>.ALRT_ALERTAS      TO PULSE_MON;
GRANT SELECT ON <ESQUEMA>.ALRT_ALERTAS_COLA TO PULSE_MON;
GRANT SELECT ON <ESQUEMA>.ALRT_ALERTAS_AUX  TO PULSE_MON;
GRANT SELECT ON <ESQUEMA>.ALRT_ERRORES_LOG  TO PULSE_MON;
GRANT SELECT ON <ESQUEMA>.ALRT_JOB          TO PULSE_MON;
CREATE OR REPLACE SYNONYM PULSE_MON.ALRT_ALERTAS      FOR <ESQUEMA>.ALRT_ALERTAS;
CREATE OR REPLACE SYNONYM PULSE_MON.ALRT_ALERTAS_COLA FOR <ESQUEMA>.ALRT_ALERTAS_COLA;
CREATE OR REPLACE SYNONYM PULSE_MON.ALRT_ALERTAS_AUX  FOR <ESQUEMA>.ALRT_ALERTAS_AUX;
CREATE OR REPLACE SYNONYM PULSE_MON.ALRT_ERRORES_LOG  FOR <ESQUEMA>.ALRT_ERRORES_LOG;
CREATE OR REPLACE SYNONYM PULSE_MON.ALRT_JOB          FOR <ESQUEMA>.ALRT_JOB;
```

**Dashboard `oracle-alertas-libra`** («Oracle · Alertas LIBRA»), enlazado desde
Inicio y Oracle · Resumen: indicadores del motor, la cola, las alertas en
ejecución, las huérfanas y los errores; tabla de alertas en ejecución; antigüedad
y pendientes de la cola en el tiempo; errores por alerta y tipo; última ejecución
y alertas de tiempo real sin job.

**Reglas** (`configs/grafana/provisioning/alerting/libra-alertas.yaml`, grupo
`libra-alertas`, carpeta Oracle; etiquetas `origen=libra-alertas`, `severidad`, `cdb`,
`libra_codigo_instalacion`, `database` y `tipo_alerta`, que es el tipo de la alerta o
`-` en las del motor y la cola; no se llama `tipo` porque en galileo, lisa y sondas
`tipo` es la categoría de enrutado):

| Regla | Condición | Para | Severidad |
|---|---|---|---|
| `libra-alerta-umbral` | En ejecución o en la última ejecución (24 h) por encima de su umbral, si lo tiene | 1 min | aviso |
| `libra-alerta-huerfana` | EN PROCESO sin sesión | 5 min | aviso |
| `libra-alertas-cola` | La más vieja de la cola del motor (modo motor) > 10 min | 1 min | aviso |
| `libra-alertas-motor-parado` | Ningún `JOB_ALERTAS%` habilitado, solo en producción | 5 min | critico |
| `libra-alerta-sin-job` | T/Z activa sin job (ACTIVA P solo en producción), con el motor en marcha | 5 min | aviso |
| `libra-alerta-errores` | Ejecuciones con error en la última hora | 0 | aviso |

Cada regla se puede desactivar con `"isPaused": true`.

**Probado** con el exporter 2.5.3 y un Prometheus desechables contra el playground
(23ai, usuario creado con el script): las 6 series y las 6 reglas, con filas de
prueba (una ejecución huérfana con umbral superado, otra con sesión viva y errores
del motor y de una alerta).

**Límites:** en RAC, `V$SESSION` solo ve la instancia a la que conecta Pulse (una
alerta en otra instancia saldría huérfana). Una ejecución de menos de 30 s puede no
verse en curso.


## 23. TEMP, segmentos LOB y bloqueadores de fondo (16-12-2026)

Auditoría de datos contra LATEST, puntos 3 y 4, más un caso de bloqueo.

**TEMP con el uso real.** `tablespace` deja de leer `DBA_TEMP_FREE_SPACE`: en
DESAENTORNO daba TEMP al 96,7 % (1,03 TB de tamaño, 34 GB libres) cuando
`V$SORT_SEGMENT` usaba 7.040 bloques (55 MB). Ahora TEMP sale de
`DBA_TABLESPACE_USAGE_METRICS` como los demás: 0,17 % de 32 GiB, que son los
bloques en uso ahora. El grant de `DBA_TEMP_FREE_SPACE` se mantiene en el script.

**Nombre de los segmentos LOB.** `segmento` mostraba `SYS_LOB0000098384C00031$$`.
El colector nuevo `segmento_lob` (cada hora, `querytimeout` 30 s) devuelve
`oracledb_segmento_lob_info{propietario, segmento, lob} = 1` para los LOB del mismo
top 20, con `lob` = `TABLA.COLUMNA (LOB)` o `TABLA.COLUMNA (índice LOB)`. En Grafana:
`... * on (database, propietario, segmento) group_left (lob) oracledb_segmento_lob_info`.
`DBA_LOBS` se busca por igualdad, por `segment_name` y, si no, por `index_name`: con
un `OR` tardaba 4,6 s, así 0,8 s (0,6 s el top solo). **Grant nuevo:**
`GRANT SELECT ON sys.dba_lobs`, opcional en `probar_conexion.py`; sin él solo falla
este colector y los segmentos siguen saliendo como `SYS_LOB...$$`.

**Bloqueador de fondo.** En LATEST seguía saliendo un bloqueo de una sesión JDBC
esperando `log file sync` cuyo bloqueador era el LGWR. `bloqueos` y `bloqueo`
descartan ahora las esperas cuyo bloqueador es un proceso de fondo
(`v$session.type = 'BACKGROUND'`) de la misma instancia. No se filtra por clase de
espera: esas esperas siguen en la carga como clase Commit. En RAC, el tipo de un
bloqueador de otra instancia no se conoce sin `GV$SESSION`, que sería un grant nuevo
y haría fallar los dos colectores enteros donde faltara; esa fila sigue saliendo con
«otra instancia n».

**Coste** en DESAENTORNO: `bloqueos` 0,16 s, `bloqueo` 0,32 s, `tablespace` 0,16 s,
`segmento_lob` 0,82 s.

## 24. Texto de las SQL y validación de la configuración (16-12-2026)

Hallazgos del /code-review sobre `sql_texto.py`, la rotación y `validar()`.

- **Tope de línea de sqlplus.** Los 200 sql_id iban en una sola línea
  `VARIABLE v_lista ... = '...'` de unos 2.840 caracteres. Con el sqlplus de la
  imagen (23.26.2) funciona: el tope de línea es de 4.999 caracteres (SP2-0027) y el
  del literal de 4.000. Pero los sqlplus hasta la 12.1 cortan a 2.499, y
  `PULSE_SQLPLUS` puede apuntar a uno de ellos. Ahora van en lotes de 50
  (`TAM_LOTE`), con un sqlplus por lote y una línea de unos 735 caracteres. En
  régimen normal hay menos de 50 SQL nuevas por pasada, así que sigue siendo una
  sola conexión.
- **Errores persistentes.** Un error que no es timeout (SP2, salida dañada, sqlplus
  que no arranca) relanzaba el mismo lote cada 5 min. Ahora el lote espera 10 min,
  y el doble cada vez que vuelve a fallar, hasta un día (`esperas` en
  `estado-<bd>.json`). Mientras tanto se sigue con los otros lotes y con las SQL
  nuevas. Tras un timeout se espera 1 h, también creciente, y no se lanzan más
  lotes en esa pasada: el PL/SQL sigue en la BD y el siguiente lote solo
  encontraría `OCUPADA`.
- **Rotación de `sqltext-<bd>.log`.** `rotate-oracle-alert.sh` dejaba la última
  línea y truncaba. Así se perdía lo escrito entre el `tail` y el truncado, y Alloy
  volvía a mandar la línea conservada. Ahora lo rota el propio `sql_texto.py`,
  que es el único que escribe en ese fichero: al pasar de 50 MB lo renombra a
  `sqltext-<bd>.log.1` antes de escribir. La escritura anterior fue en la pasada
  previa, así que Alloy ya la ha leído y empieza el fichero nuevo desde el
  principio. El script sigue rotando los `alert-*.log`.
- **Nombres repetidos.** `validar()` rechaza dos BD con el mismo nombre (`a: nombre
  repetido; cada base de datos necesita un nombre distinto`). Antes solo lo hacía
  el wizard, y un `oracle-databases.yaml` editado a mano pasaba.
