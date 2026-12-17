# Dashboard Oracle · Statspack y texto completo de SQL — diseño

Fecha: 15-12-2026, revisado el 16-12-2026. Estado: enfoque y contenido aprobados
en conversación (enfoque 1, texto completo con valores: opción A, con
credenciales tapadas); documento pendiente de aprobación.

## Para qué

Cuando hubo un problema en la BD hace días (hasta 30), quien lo investiga
(soporte y, cada vez más, la IA a través del MCP de Pulse) necesita el detalle de
un informe Statspack: qué SQL, con su texto entero; qué eventos de espera; qué
tablas e índices; qué ficheros.

Hoy Pulse guarda 30 días de métricas de Oracle (carga, esperas por clase,
sesiones activas, top de SQL), pero le falta parte de ese detalle y el texto de
las SQL se corta en 150 caracteres con los valores cambiados por `?`. El informe
Statspack HTML (`/statspack/`, PR #41) sí lo tiene, pero el MCP no puede leerlo:
`mcp-grafana` solo consulta Prometheus, Loki y Tempo. Además, el informe solo
existe donde haya Statspack y mientras la BD conserve los snapshots.

Caso real que lo motiva (15-12-2026, DESA_LATEST): la SQL `42wmrmcgs6wht` estuvo
2 h 27 min en CPU y fue el 77 % de la actividad de la BD en 3 h. Con 150
caracteres de texto no se pudo saber qué era hasta cruzarlo con los transcripts:
una consulta a `dba_source` de un cliente cuyo timeout cortó sqlplus pero no la
consulta en Oracle.

## Objetivos

- Dashboard nuevo **Oracle · Statspack** con las secciones del informe Statspack:
  carga por segundo, eficiencia, top eventos de espera, top SQL (cinco
  clasificaciones), segmentos, E/S por tablespace y fichero, latches y undo.
- Todas las cifras en Prometheus y el texto de las SQL en Loki, 30 días, para que
  el MCP de Pulse responda «¿qué pasó el día X a las HH:MM?» con ese detalle, sin
  cambios en el MCP.
- **Texto completo de cada SQL**, con los valores tal cual, en Loki: se toma de la
  memoria de Oracle y, si ya no está y la BD tiene Statspack, de las tablas de
  Statspack.
- Panel **«Texto completo»** del `sql_id` elegido en Oracle · SQL y en
  Oracle · Statspack.
- Botón **«Informe Statspack»** en la cabecera de Oracle · Statspack (informe del
  rango del dashboard).
- Funciona en cualquier BD, tenga o no Statspack. Si falta alguno de los permisos
  nuevos, solo se quedan vacíos los paneles que dependen de él.
- Ayuda: página nueva en la wiki de Pulse y ejemplos de preguntas al MCP.

## No objetivos

- Copiar a Pulse las cifras calculadas de los snapshots de Statspack (se descartó:
  ver «Enfoques considerados»). Las cifras exactas de Statspack siguen en el
  informe HTML.
- Cargar datos anteriores a la instalación (backfill).
- ASH, AWR o `DBA_HIST_*` (requieren Diagnostics Pack).
- Planes de ejecución (Statspack nivel 6+, `STATS$SQL_PLAN`). Posible fase
  posterior.
- Reglas de alerta nuevas.
- Cambios en paquetes de LIBRA o en el servidor MCP.

## Anti-objetivos

- Penalizar la BD: ninguna consulta nueva puede ser cara (medidas en el
  playground y en DESA_LATEST antes de mergear).
- Dejar consultas vivas en Oracle: el timeout de un cliente (sqlplus) no cancela
  la consulta en el servidor (incidente `42wmrmcgs6wht`). Por eso cada consulta
  del recolector tiene que ser barata por construcción, no protegida solo por un
  timeout.
- Bloquear la cuenta PULSE_MON reintentando con una contraseña errónea
  (ORA-01017): tras el primer fallo, no se reintenta hasta reiniciar Pulse, igual
  que hace el informe Statspack.
- Explosión de cardinalidad en Prometheus o en las etiquetas de Loki.
- Dos versiones de la misma cifra que confundan al MCP o a quien mira.
- Romper las métricas o dashboards actuales (los nombres y labels de las métricas
  existentes no cambian).

## Restricciones

- Oracle 19c o superior; PDB, CDB y no-CDB. Vistas `v$` (no `gv$`). Nada que
  requiera Diagnostics Pack.
- Usuario PULSE_MON de solo lectura. Permisos nuevos, entregados al usuario el
  15-12-2026 para pasarlos a Sistemas y ampliados con dos más el 16-12-2026 con su
  aprobación (no se amplían sin volver a preguntar):

  ```sql
  GRANT SELECT ON sys.v_$system_event TO pulse_mon;
  GRANT SELECT ON sys.v_$segstat      TO pulse_mon;
  GRANT SELECT ON sys.v_$filestat     TO pulse_mon;
  GRANT SELECT ON sys.v_$tempstat     TO pulse_mon;
  GRANT SELECT ON sys.v_$datafile     TO pulse_mon;
  GRANT SELECT ON sys.v_$tempfile     TO pulse_mon;
  GRANT SELECT ON sys.v_$tablespace   TO pulse_mon;
  GRANT SELECT ON sys.v_$latch        TO pulse_mon;
  GRANT SELECT ON sys.v_$undostat     TO pulse_mon;
  GRANT SELECT ON sys.v_$librarycache TO pulse_mon;
  -- Solo en BD con Statspack
  GRANT SELECT ON perfstat.stats$sqltext     TO pulse_mon;
  GRANT SELECT ON perfstat.stats$sql_summary TO pulse_mon;
  -- En el CDB, donde lo haya: usuario común que lee el grupo «instancia»
  GRANT SELECT ON sys.v_$latch TO c##pulse_mon CONTAINER=CURRENT;
  ```

  `stats$sql_summary` hace falta para llegar al texto por índice:
  `STATS$SQLTEXT` no tiene índice por `sql_id` (su PK es
  `(old_hash_value, text_subset, piece)`), así que primero se sacan
  `old_hash_value` y `text_subset` del `sql_id` en `STATS$SQL_SUMMARY`. El
  `v_$latch` del usuario C## es porque `latch` va al grupo `instancia`, que en un
  CDB lee la conexión `tipo: cdb`.

  El texto en memoria sale de `v$sqlstats.sql_fulltext` (ya concedida).
  `dba_objects` (ya concedida) da los nombres de los segmentos.
- Retención: Prometheus 30 días (`supervisord.conf`), Loki 720 h
  (`configs/loki/loki-config.yaml`). Límite de línea de Loki por defecto: 256 KB.
- Recolector en Python de la biblioteca estándar más sqlplus del Instant Client,
  como `configs/oracle/informe_statspack.py`, arrancado por Supervisor.
- Reglas SQL de EDISA (joins implícitos con `(+)`, alias en todas las tablas, sin
  `SELECT *`, binds) y las 59 reglas PL/SQL de EDISA en cualquier bloque PL/SQL.
- Ficheros: `docs/oracle/scripts/*.sql` en Windows-1252 con CRLF, editados solo
  por bytes (PowerShell); `entrypoint.sh`, README, wiki y specs con CRLF; nunca
  cambiar la codificación de un fichero existente.
- Comentarios en español. Commits y PR sin marcas de coautoría ni pies
  «Generated with…». PR contra `beta` sin la etiqueta `iadev`. La página de la
  wiki va en la misma rama, antes de mergear.

## Enfoques considerados

1. **Cifras en directo desde las vistas `v$` (elegido por el usuario).** El
   exporter de Oracle de Pulse añade consultas nuevas; un dato cada 1–5 minutos.
   Funciona sin Statspack, ve picos cortos, pocos permisos nuevos. Las cifras no
   coinciden exactamente con las del informe de U_BDINFO.
2. **Cifras calculadas de los snapshots de Statspack.** Idénticas al informe, pero
   un dato por hora (un pico de 10 minutos se diluye), solo donde haya Statspack,
   permisos sobre unas 25 tablas de PERFSTAT y cálculo frágil si la BD se reinicia
   entre dos snapshots.
3. **Las dos a la vez para las cifras (descartado).** Dos versiones de casi lo
   mismo con valores distintos confunden al MCP; doble trabajo y más permisos; lo
   que aporta (cifras exactas de una hora) ya lo da el informe HTML.

Para el **texto** de las SQL sí se usan las dos fuentes: memoria de Oracle y, como
respaldo, Statspack. Se descartó recomponer `STATS$SQLTEXT` en SQL con `XMLAGG`
(falla con ORA-31011 si el texto lleva caracteres de control y `EXTRACT` está
obsoleto): las piezas se concatenan en Python.

## Diseño

### Métricas nuevas (`configs/oracle/oracle-metrics.toml`)

Cada columna que no es label se publica como `oracledb_<context>_<columna>`. Los
valores de las vistas son acumulados desde el arranque de la instancia salvo en
`undo`; los paneles usan `increase()`/`rate()` sobre el rango.

| Context | Vista(s) | Labels | Métricas | Intervalo | Selección |
|---|---|---|---|---|---|
| `sysstat` (ampliado) | `v$sysstat` | `estadistica` | `valor` | el actual | Se añaden las estadísticas que necesitan los ratios de eficiencia: `consistent gets`, `db block gets`, `physical reads cache`, `parse time cpu`, `parse time elapsed`, `sorts (memory)`, `sorts (disk)` |
| `eventos` | `v$system_event` | `evento`, `clase` | `esperas`, `tiempo_us`, `timeouts` | 1 min | `wait_class <> 'Idle'` y `total_waits > 0` |
| `segmento_estadistica` | `v$segstat` + `dba_objects` | `propietario`, `objeto`, `subobjeto`, `tipo`, `estadistica` | `valor` | 5 min | Para `logical reads`, `physical reads`, `physical writes`, `row lock waits`, `ITL waits` y `buffer busy waits`: los 20 segmentos con más valor de cada una |
| `fichero_es` | `v$filestat` + `v$datafile` + `v$tablespace`; `v$tempstat` + `v$tempfile` + `v$tablespace` | `tablespace`, `fichero` (nombre sin ruta), `tipo` (`datos`/`temporal`) | `lecturas`, `escrituras`, `bloques_leidos`, `bloques_escritos`, `tiempo_lectura_cs`, `tiempo_escritura_cs` | 5 min | Todos los ficheros, con un tope razonable para BD con cientos de ficheros |
| `latch` | `v$latch` | `latch` | `peticiones`, `fallos`, `sleeps`, `tiempo_espera_us` | 5 min | Los 20 con más `sleeps` (o más `misses` si ninguno duerme) |
| `undo` | `v$undostat` (último intervalo de 10 min) | — | `bloques`, `transacciones`, `consulta_max_seg`, `errores_snapshot_too_old`, `errores_sin_espacio` | 10 min | Fila con `end_time` máximo |
| `libreria` | `v$librarycache` | `espacio` | `peticiones`, `aciertos`, `pins`, `pin_aciertos`, `recargas`, `invalidaciones` | 5 min | Todos los namespaces |
| `top_sql` (ampliado) | `v$sqlstats` | sin cambios | sin cambios | sin cambios | Hoy: los 20 con más tiempo entre las activas en los últimos 15 min. Pasa a la unión sin duplicados de los 20 primeros por tiempo, CPU, lecturas lógicas, lecturas físicas y ejecuciones (máximo 100 por BD) |

Si una vista no está concedida, esa métrica falla sola: el resto del exporter y de
los dashboards tiene que seguir funcionando (comprobarlo quitando un permiso en el
playground).

Grupos (`# grupo: instancia` de `generar_config_oracle.py`): `latch` es de toda la
instancia y va al grupo `instancia`; el resto (`eventos`, `segmento_estadistica`,
`fichero_es`, `undo` con undo local, `libreria`) se lee en cada PDB.

`top_sql` mantiene el filtro «activas en los últimos 15 min» y el orden por
acumulado; solo cambia la selección (unión de las cinco clasificaciones). Los
paneles actuales de Oracle · SQL siguen mostrando lo mismo: aplican su propio
`topk(20)` por tiempo en PromQL.

### Texto completo de las SQL (Loki)

Mismo patrón que el `alert.log` (`configs/alloy/config.alloy`, sección 10):
fichero JSON por línea que Alloy lee y manda a Loki.

1. **Programa nuevo de Supervisor `sql-texto`** (Python estándar + sqlplus), una
   pasada cada 5 minutos.
2. **Qué SQL:** pregunta al Prometheus local por los `sql_id` vistos en los
   últimos 10 minutos por BD en `oracledb_top_sql_*`,
   `oracledb_sesiones_detalle_sesiones`, `oracledb_sesion_bd_*` y
   `oracledb_bloqueo_*` (`sql_id` y `bloqueador_sql_id`), descartando `-`. Así
   todo `sql_id` que aparece en Pulse tiene su texto.
3. **Una vez al día por SQL:** estado en
   `/data/oracle-exporter/sqltext/estado-<bd>.json` (`sql_id` → fecha UTC del
   último volcado). Solo se piden los que no se han volcado hoy. Así cualquier
   día con actividad de esa SQL tiene su texto dentro de los 30 días.
4. **Lectura en Oracle:** una llamada a sqlplus por BD y pasada, con
   `dbms_application_info.set_module(module_name => 'PULSE_SQL_TEXTO', ...)`.
   `sql_id` validados con `^[0-9a-z]{13}$` antes de usarlos y pasados como binds.
   Primero `v$sqlstats.sql_fulltext`; para los que no estén, si
   `perfstat.stats$sqltext` es accesible: `old_hash_value` y `text_subset` del
   `sql_id` en `perfstat.stats$sql_summary` (snapshot más reciente) y, con ellos,
   las piezas (`piece`) de `STATS$SQLTEXT` por su PK, concatenadas en Python. El
   constructor mide en el playground que la búsqueda en `STATS$SQL_SUMMARY` por
   `sql_id` es barata; si no lo es, se acota por `snap_id` recientes. Salida en trozos base64, como
   el informe Statspack, para no romper con saltos de línea ni caracteres raros.
5. **Credenciales tapadas** antes de escribir la línea: ver «Privacidad». El
   resto del texto va tal cual.
6. **Línea escrita** en `/data/oracle-exporter/sqltext/sqltext-<bd>.log`:
   `{"timestamp", "database", "sql_id", "origen": "memoria"|"statspack",
   "longitud", "truncado", "texto"}`. El texto se corta a 200.000 bytes UTF-8
   (por debajo del límite de línea de Loki) y `truncado` lo indica.
7. **Si no está en ningún sitio:** no se escribe nada; se reintenta en la pasada
   siguiente, como mucho una vez por hora por `sql_id`.
8. **Rotación:** como `rotate-oracle-alert.sh` (mismo inode, tope de tamaño). El
   estado va aparte, así que vaciar el fichero no hace repetir textos.
9. **Destinos de Alloy:** `generar_config_oracle.py` escribe
   `/etc/alloy/oracle-sqltext-targets.json`, un fichero por conexión, con
   `job="oracle-sqltext"`, `cdb`, `libra_codigo_instalacion` y `database`.
10. **Alloy, sección 11:** `loki.source.file` + `loki.process`. La línea que llega
   a Loki es el **texto de la SQL**, para que el MCP lo lea tal cual; `sql_id`,
   `origen`, `longitud` y `truncado` van como *structured metadata*, no como
   labels (cardinalidad).
11. **Seguridad de la BD:** tras ORA-01017 en una BD, el recolector deja de
    intentarlo con esa BD hasta que se reinicie Pulse o cambien sus credenciales
    en `conexiones.json`. sqlplus con timeout, pero las consultas son por
    `sql_id` y baratas por construcción.
    `conexiones.json` y los destinos se releen en cada pasada, para no depender
    de que la configuración solo cambie al arrancar (el asistente de Oracle de
    `feat/wizard-oracle`, sin mergear, la guarda en caliente). Para ese
    asistente, las vistas nuevas son opcionales: si faltan, avisa pero no impide
    guardar. Quien mergee segundo adapta lo suyo.
12. **Código compartido:** la carga de `/run/oracle-exporter/conexiones.json`, las
    credenciales, la llamada a sqlplus y la decodificación base64 ya existen en
    `informe_statspack.py`. Se reutilizan (módulo común o import), no se copian.

Consulta en Loki (panel y MCP):
`{job="oracle-sqltext", database=~"$database"} | sql_id="$sql_id"`.

### Dashboard Oracle · Statspack

- `configs/grafana/provisioning/dashboards-oracle/oracle-statspack.json`, uid
  `oracle-statspack`, título «Oracle · Statspack», tag `oracle`, variables `cdb`,
  `instalacion`, `database` y `sql_id` como en Oracle · SQL.
- Enlaces de cabecera: los mismos que el resto de dashboards de beta (Inicio,
  Pulse y Ayuda, que comprueba `tests/navegacion`) más «Informe Statspack»
  (`/statspack/informe?${database:queryparam}&from=${__from}&to=${__to}`, en otra
  pestaña). Si el mapa de dashboards de Inicio (`pulse-inicio`) los enumera, se
  añade allí.
- Filas, en el orden del informe Statspack (cada panel dice en su descripción a
  qué sección del informe corresponde y de qué vista sale):
  1. **Carga por segundo** (Load Profile): DB time, CPU, ejecuciones, lecturas
     lógicas y físicas, escrituras, redo, user calls, commits, parses; por segundo
     y por transacción.
  2. **Eficiencia** (Instance Efficiency): % aciertos en buffer cache, % library
     hit, % soft parse, % execute to parse, % ordenaciones en memoria, % latch
     hit, % CPU no de parseo.
  3. **Top eventos de espera** (Top Timed Events): evolución de los 10 eventos con
     más tiempo y tabla con esperas, tiempo, media en ms y % del DB time del
     rango.
  4. **Top SQL** (SQL ordered by …): cinco tablas (tiempo, CPU, lecturas lógicas,
     lecturas físicas, ejecuciones) con `sql_id`, texto corto, esquema, módulo y
     valor del rango. Clic en el `sql_id` → elige ese `sql_id` en el propio
     dashboard. Panel «Texto completo» del `sql_id` elegido.
  5. **Segmentos** (Segments by …): lecturas lógicas, lecturas físicas, row lock
     waits (más ITL y buffer busy waits).
  6. **E/S por tablespace y fichero** (Tablespace/File IO Stats): lecturas,
     tiempo medio de lectura, escrituras.
  7. **Latches** (Latch Activity / Sleep Breakdown).
  8. **Undo** (Undo Segment Summary): bloques, transacciones, consulta más larga,
     errores ORA-01555 y de falta de espacio.
- Oracle · SQL recibe también el panel «Texto completo».
- El panel «Texto completo» no depende del rango del dashboard: busca el
  `sql_id` en los últimos 30 días (tiempo relativo del panel) y muestra la
  entrada más reciente. Si no hay `sql_id` elegido, lo dice.

### Permisos en cada BD

- `docs/oracle/scripts/crear_usuario_pulse.sql`: las 10 vistas `v$` como
  `GRANT` fijos y un bloque opcional que concede `perfstat.stats$sqltext` y
  `perfstat.stats$sql_summary` solo si existen (nombres con `dbms_assert`, reglas PL/SQL de EDISA, como el bloque de
  `PKG_SP_AWR_REPORT`).
- `docs/oracle/scripts/crear_usuario_pulse_cdb.sql`: `GRANT SELECT ON
  sys.v_$latch` al usuario común con `CONTAINER=CURRENT`.
- Para instalaciones existentes, el bloque de `GRANT` de «Restricciones» en la
  documentación de Oracle y en la página de la wiki.

### Privacidad (decisión del usuario, 15-12-2026)

El texto completo se guarda con los valores tal cual: Loki y el MCP pueden
contener datos de clientes (NIF, nombres, importes). Se cambia el criterio
«Nada de texto de SQL» de la cabecera de `oracle-metrics.toml` y de
`docs/oracle/metricas-oracle-pulse.md`, y se avisa en la página de la wiki y en el
apartado de seguridad del README. El texto corto (label `texto` de 150
caracteres) se queda como está.

Excepción (decisión del usuario, 16-12-2026): **contraseñas y claves se tapan**
en el texto completo antes de escribirlo, para cumplir la regla de beta de no
guardar credenciales en claro en Loki. Se cambia el valor por `***` y se deja
la palabra clave para que se entienda la SQL:

- `IDENTIFIED BY <clave>` (con o sin comillas; `CREATE/ALTER USER`,
  `CREATE DATABASE LINK ... CONNECT TO ... IDENTIFIED BY`, `SET ROLE`);
- `Bearer <token>`, `Basic <base64>` y cabeceras `Authorization`;
- `password`, `passwd`, `pwd`, `secret`, `token`, `api_key`, `client_secret`
  seguidos de `=`, `:` o `=>` y un valor (literal o entre comillas);
- los mismos patrones de `sin_credenciales` de `configs/alloy/config.alloy`,
  reutilizados para no tener dos listas.

Ampliación (Operations Center, review de la PR #53, 16-12-2026), porque los
patrones dejaban pasar claves habituales (`p_password_nueva =>`, `clave =`,
`set_authentication(r,'u','p')`, `q'[...]'`, `REPLACE "vieja"`...):

- si el texto tiene un disparador (`IDENTIFIED BY`, `password`, `passwd`, `pwd`,
  `clave`, `contrase`, `secret`, `token`, `credential`, `dbms_crypto`,
  `set_authentication`, `wallet`, `key`; sin distinguir mayúsculas), todos los
  literales pasan a `'?'` (con `''` dentro, `q'…'`, y el valor detrás de
  `IDENTIFIED BY` y de su `REPLACE`);
- `CREATE USER`, `ALTER USER`, `CREATE DATABASE LINK` y `ADMINISTER KEY
  MANAGEMENT` no se envían: se escribe `[sentencia de seguridad omitida]`. El
  label `texto` de Prometheus (`sql_texto`, `top_sql`) las omite igual.

Segunda ampliación (review adversarial de la PR #53, 16-12-2026): un
apóstrofo impar en un comentario desemparejaba las regex. Se sustituyen por
un léxico de una pasada, lineal, que reconoce comentarios `/* */` y `--`,
literales `'…'` (con `''`), `q'X…X'` y `nq'…'`, e identificadores `"…"`;
sin cierre, consume hasta el final. Con los tokens (sin comentarios) se
decide si es sentencia de seguridad, que ahora incluye `GRANT … IDENTIFIED
BY`; con disparador, cada literal pasa a `'?'` y cada valor o lista detrás
de `IDENTIFIED BY` o `REPLACE` (no `OR REPLACE`) a `?`. Disparadores nuevos:
`auth` (palabra suelta, `utl_smtp.auth`) y `simple_bind`. El label `texto`
quita los comentarios con `REGEXP_REPLACE` antes del `REGEXP_LIKE`. Test de
rendimiento: 200 KB adversarios en menos de 0,5 s.

El resto de valores (NIF, nombres, importes) sigue tal cual (opción A). Si se
tapa algo, la línea lleva `credenciales_tapadas: true` en el *structured
metadata*. Tests con un caso por patrón y uno que comprueba que no se toca un
literal normal.

### Ayuda

- Wiki: página nueva `wiki/08-dashboard-statspack.md` (qué muestra cada sección,
  permisos, privacidad, limitaciones); fila en `01-inicio.md`; mención en
  `05-oracle.md`; preguntas de ejemplo al MCP en `06-consultas-ia.md`. JSON
  regenerado con `python tools/generar_wiki.py`.
- `docs/oracle/metricas-oracle-pulse.md`: métricas nuevas y criterio de texto.

### Pruebas

- `pytest tests/oracle tests/wiki`: métricas nuevas del TOML (labels,
  intervalos, reglas SQL), recolector (lectura de Prometheus, validación de
  `sql_id`, una vez al día, reintento por hora, truncado, orden memoria →
  Statspack, formato de línea, corte tras ORA-01017), destinos de Alloy,
  dashboards (uid, variables, enlaces, que las consultas usan métricas que
  existen, paneles «Texto completo»), permisos de `crear_usuario_pulse.sql` y sus
  bytes (Windows-1252, CRLF, sin BOM), wiki al día.
- Playground (BD local con Statspack, 23ai): cada consulta nueva ejecutada y
  medida; recolector contra la BD con una SQL sacada de memoria para probar el
  respaldo de Statspack; quitar un permiso y comprobar que solo cae su métrica.
  La PR no espera a los permisos de DESA_LATEST: sin ellos las consultas fallan
  al instante. Cuando Sistemas los dé, se miden allí (19c) antes de pasar beta a
  master.
- Imagen Docker local: métricas en Prometheus, líneas en Loki, paneles con datos.
- LATEST tras la release: una pregunta de prueba al MCP.

### Limitaciones conocidas

- Segmentos, latches y ficheros: las vistas acumulan desde el arranque de la
  instancia y el top se elige por ese acumulado (como los umbrales de Statspack).
  Un segmento que solo se ha calentado hace poco puede no aparecer.
- Una SQL que entra y sale de memoria entre dos pasadas, en una BD sin Statspack,
  se queda sin texto.
- Solo hay datos desde que se instala la versión.
- Las cifras se parecen a las del informe de U_BDINFO, pero no son idénticas.

## Decisiones

Del usuario (15-12-2026): cifras en directo desde `v$` (enfoque 1); texto de las
dos fuentes; texto con los valores tal cual (opción A); secciones del dashboard
según el boceto; 30 días; rama y PR propias, aparte de los 7 arreglos del
informe; lista de permisos entregada.

Del usuario (16-12-2026): tapar contraseñas y claves en el texto completo (resto
de valores tal cual); pedir a Sistemas dos permisos más,
`perfstat.stats$sql_summary` a PULSE_MON y `sys.v_$latch` al usuario C##.

Propuestas mías, corregibles: nombre y uid del dashboard; `sql_id` sacados de
Prometheus; un volcado por SQL y día; corte a 200.000 bytes; topes de 20/100;
intervalos; *structured metadata* para `sql_id`; la línea de Loki es el texto;
número de página de la wiki (08); `latch` en el grupo de instancia; `top_sql`
conserva su filtro y los paneles actuales su `topk(20)`; relectura de la
configuración en cada pasada; medir en DESA_LATEST antes de beta → master, no
antes de mergear a beta; los 7 arreglos del informe, si se confirman, van antes y
esta rama se pone al día encima (el módulo común se saca aquí).

## Lo que queda al constructor

- El SQL exacto de cada consulta nueva, con las reglas de EDISA, medido en el
  playground y en DESA_LATEST.
- Topes concretos dentro de los límites dichos y el de ficheros.
- Módulo común o import para el código compartido con el informe.
- Maquetación, unidades y colores de los paneles.
- Rotación de los ficheros de texto.
- Redacción de la página de la wiki.
