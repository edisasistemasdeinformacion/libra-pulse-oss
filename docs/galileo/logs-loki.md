# Logs de Galileo en Loki

Cómo llegan los logs de los servicios Galileo a Loki, qué se enseña de ellos en
Grafana, qué avisos hay y cuánto cuesta la agrupación en patrones.

## Por dónde llegan

| Origen | Cómo entra | Etiquetas de índice | `service_name` |
|---|---|---|---|
| Servicio con agente Java OpenTelemetry | OTLP → Alloy (`otelcol.exporter.loki`) | `job=<servicio>`, `level`, `exporter`, `instance` | el `service.name` del agente |
| Fichero `/apps/logs/*/gal_*.log` (pipeline A) | Alloy `loki.source.file` | `job="galileo-app"`, `service`, `level`, `filename` | Loki lo copia de `service` |
| Fichero `/apps/logs/*/*_req.log` (pipeline B) | Alloy `loki.source.file` | `job="galileo-request"`, `service`, `method`, `status_code` | Loki lo copia de `service` |

Loki rellena `service_name` con la primera etiqueta que encuentra de su lista
`discover_service_name` (`service`, `app`, ..., `job`). Por eso los paneles y las
alertas filtran por `service_name=~"gal_.*"` y `level`, no por `job`: así cubren
el agente Java y los ficheros con la misma consulta. Las líneas de pipeline B no
llevan `level` y no entran en los paneles de errores.

Las líneas OTLP son un JSON con el mensaje en `body`, la traza en `traceid` y los
atributos de recurso (`resources`). Las de fichero son texto. Las consultas de
patrones y de últimos errores hacen `| json body, traceid` y, si la línea no es
JSON, usan la línea entera (`or .body __line__`).

## Pipelines de fichero A y B

En LATEST no han tenido ningún stream en 7 días y
`loki_source_file_files_active_total` está a 0 para los dos componentes: Pulse
corre en su propio servidor (EDISA-DESA-SRVPULSE-1) y su `/apps/logs` solo tiene
la carpeta de su instalación, vacía. Los servicios Galileo de LATEST están en otra
máquina y mandan los logs con el agente Java, que viene en la imagen de Galileo
(`-javaagent:/apps/otel/opentelemetry-javaagent.jar`).

Se mantienen porque son la única vía para:

- servicios Galileo sin agente Java, o con el envío de logs del agente apagado
  (`OTEL_LOGS_EXPORTER=none`), cuyos ficheros estén en el mismo servidor que
  Pulse y dentro del `/apps/logs` que monta el contenedor;
- las líneas de acceso HTTP (`*_req.log`): el agente manda las peticiones como
  trazas y métricas, no como líneas de log.

Además los usa el banco e2e (`tests/e2e/mcp_oauth.sh`) para comprobar el
enmascarado de credenciales en ficheros. Sin ficheros no gastan nada apreciable:
Alloy solo repasa el patrón de rutas cada 5 s.

Si un servicio manda logs por OTLP **y** escribe el fichero en un `/apps/logs`
visible para Pulse, sus líneas entran dos veces (una con `job=<servicio>` y otra
con `job="galileo-app"`) y los contadores de errores salen dobles. En ese caso
conviene quitar la carpeta del servicio del volumen de Pulse.

## Qué se enseña

Dashboard *Galileo · Servicios & Métricas*, fila *Errores & Alertas*:

- **Errores y avisos por servicio:** `count_over_time` por `service_name` y `level`.
- **Errores por servicio (rango):** total de ERROR/FATAL en el rango.
- **Top patrones de error y aviso:** agrupación propia en LogQL: números, UUID y
  hexadecimales de 8 o más caracteres pasan a `<_>` y el mensaje se corta a 150
  caracteres. No depende del pattern_ingester y cubre todo el rango elegido.
- **Últimos errores (con enlace a la traza):** tabla con hora, servicio, mensaje y
  `traceid`; la columna *Traza* abre la traza en Explore (Tempo).

Ningún panel saca DEBUG ni TRACE por defecto: gal_lisa vuelca en DEBUG peticiones
enteras con datos de negocio (en LATEST, unas 52.000 líneas DEBUG al día por 82
ERROR). El panel de logs del servicio tiene la variable *Nivel de log* (WARN y
ERROR por defecto); `tests/estaticos/test_galileo_logs.py` falla si una consulta
Loki del dashboard no filtra por `level` o incluye DEBUG, TRACE o INFO fijos.

## Avisos

`configs/grafana/provisioning/alerting/galileo-alertas.yaml`, carpeta *Galileo*:

| Regla | Condición | `for` | `severidad` |
|---|---|---|---|
| `galileo-errores-log-pico` | > 25 ERROR/FATAL en 5 min por `service_name` | 5m | aviso |
| `galileo-errores-log-avalancha` | > 100 ERROR/FATAL en 5 min por `service_name` | 2m | critico |

Etiquetas: `origen=galileo`, `severidad`, `tipo=errores_log`. Sin datos = OK.
Referencia para los umbrales: en LATEST, el máximo en 7 días fue 20 errores en 5
minutos (gal_lisa, «Content is not allowed in prolog.»).

## Patrones (pattern_ingester)

Activado en `configs/loki/loki-config.yaml` para la pestaña *Patterns* de Logs
Drilldown y la API `/loki/api/v1/patterns` (herramienta `query_loki_patterns`
del MCP). Antes, esa API daba 404.

- `pattern_ingester_tokenizable_json_fields_append: body`: en las líneas JSON
  Loki solo agrupa por los campos `log`, `message`, `msg`... Sin esto, los
  patrones de Galileo serían el JSON entero, con los atributos de recurso.
- Valores por defecto de Loki 3.7: `max_clusters: 300` por stream,
  `max_eviction_ratio: 0.25`, `retain_for: 3h` (solo memoria, no se escribe a
  disco) y `max_allowed_line_length: 3000`: las líneas más largas (en LATEST, 304
  DEBUG de 52.000 en 24 h, las peticiones más grandes) no se agrupan.
- Los patrones de DEBUG sí se calculan (Loki no filtra por nivel). Cambian lo
  variable por `<_>`, pero un mensaje que se repita literalmente puede verse
  entero en la pestaña *Patterns*, igual que en los logs crudos que ya enseña
  Drilldown a quien tiene acceso.

### Consumo medido

Loki 3.7.11 suelto en un contenedor desechable con `--memory 4g`, la
configuración de Pulse y almacenamiento en tmpfs. Carga sintética de 300 líneas
por segundo durante 10 minutos (180.000 líneas, unas 500 veces el ritmo de
LATEST), con el formato de las líneas OTLP de Galileo: 10 servicios, 90 % DEBUG,
4 % TRACE, 3,5 % INFO, 1,5 % WARN y 1 % ERROR.

Se midieron dos mezclas: DEBUG largas (peticiones de 2 a 5 KB, casi todas por
encima de los 3000 caracteres que el pattern_ingester agrupa) y DEBUG cortas como las de
LATEST (80 % mensajes de HikariCP y el resto peticiones de 1 a 2 KB, que sí se
agrupan).

| Mezcla | Variante | RSS máximo | Heap Go máximo | cgroup máximo | CPU (10 min) |
|---|---|---|---|---|---|
| DEBUG largas | sin patrones | 540 MiB | 412 MiB | 1188 MiB | — |
| DEBUG largas | con patrones | 746 MiB | 592 MiB | 1342 MiB | 54 s |
| DEBUG cortas | sin patrones | 284 MiB | 175 MiB | 400 MiB | 81 s |
| DEBUG cortas | con patrones | 346 MiB | 234 MiB | 472 MiB | 80 s |

Coste: entre 60 y 210 MiB más de RSS a ese ritmo, sin diferencia apreciable de
CPU. Ningún contenedor se acercó al límite de 4 GB ni perdió líneas. Con las
DEBUG cortas salen 14 patrones de DEBUG en gal_lisa: los de HikariCP y
`Petición recibida: <_> <_> ...`, con los campos de negocio cambiados por `<_>`.

`process_resident_memory_bytes` es la memoria del proceso de Loki; la del cgroup
(`docker stats`) suma además los chunks del tmpfs y la caché de páginas.

Arranque: `/ready` responde 200 a los 35 s con patrones y a los 19 s sin ellos
(el pattern_ingester espera `min_ready_duration`, 15 s). El `/check` de Pulse
reintenta hasta 120 s en los primeros 5 minutos, así que no afecta a GALUPDATE.

No se han cambiado parámetros: con el ritmo real de LATEST el coste es
despreciable y, a 500 veces ese ritmo, cabe de sobra en los 4 GB del contenedor
de Pulse.
