# Informe Statspack desde Pulse — diseño

Fecha: 15-12-2026. Estado: aprobado en conversación (opción B, doble confirmación).

## Para qué

Cuando Pulse muestra un pico de carga en Oracle, quien lo investiga necesita el
informe Statspack de esa hora: SQL con su texto, planes, segmentos y esperas. Hoy
lo genera a mano en LIBRA (programa U_BDINFO, plug-in «Generar Informe Rendimiento
StatsPack»), buscando los snapshots que rodean el pico. Las personas que usan
Pulse son las mismas que usan U_BDINFO (soporte). El objetivo es que, desde la
gráfica, un clic abra ese mismo informe.

## Objetivos

- Enlace «Informe Statspack de esta hora» al pulsar un punto de las gráficas de
  carga (Oracle · Resumen: «Sesiones activas por clase de espera» y «Tiempo de BD
  por segundo»; Oracle · SQL: «SQL que más ocupan la BD (top 10)»).
- Enlace de panel «Informe Statspack del rango» en esas mismas gráficas, para el
  rango de tiempo elegido en el dashboard.
- La nota «Análisis de detalle» de Oracle · Incidencias apunta a esos enlaces.
- El informe es exactamente el de U_BDINFO: lo genera el mismo paquete de LIBRA
  (`PKG_SP_AWR_REPORT`), con los mismos números (separadores españoles).

## No objetivos

- El informe comparativo (dos periodos) de U_BDINFO.
- Tomar snapshots, instalar Statspack o dar grants: es cosa de Sistemas.
- Abrir U_BDINFO en LIBRA desde Pulse: LIBRA no se puede abrir en un programa con
  parámetros desde una URL externa.

## Anti-objetivos

- Que el enlace exponga datos de la BD sin el login de Pulse.
- Que una petición de informe cargue la BD de producción en paralelo con otras.
- Descargas nuevas de orígenes distintos de los que ya usa la imagen.

## Restricciones

- Imagen todo en uno (Ubuntu 24.04, Supervisor); las imágenes las construyen los
  servidores de los clientes desde el Dockerfile. Sin pip ni orígenes nuevos.
- El paquete `PKG_SP_AWR_REPORT` vive en el esquema de LIBRA, sin `AUTHID`
  (derechos del definidor): quien lo llama solo necesita `EXECUTE`. Se compila con
  el flag `disponible_statspack:1` si el esquema tiene grants directos sobre las
  23 tablas `PERFSTAT.STATS$*` y `SYS.V_$INSTANCE`/`SYS.V_$DATABASE`; si no, son
  stubs que fallan con el mensaje `SP-SPNODISP`.
- Los errores del paquete llegan como `ORA-20100` con el formato de LIBRA:
  `<texto>#<LIBERR>#SP-<CÓDIGO>#...` (códigos FALPARAM, BSMENES, NOSNAP, NOCOMP,
  NOSNANT, SPNODISP).
- El usuario de Pulse (`PULSE_MON`) tiene `SELECT` sobre `V_$INSTANCE` pero no
  sobre `V_$DATABASE`.

## Enfoques considerados

- **A. Solo números en Pulse:** mostrar en Pulse los snapshots que rodean el pico
  para teclearlos en U_BDINFO. Sin cambios en la imagen, pero no ahorra el paso
  manual. Descartado por el usuario.
- **B. Un clic abre el informe (elegido):** Pulse llama al paquete de LIBRA y
  sirve el HTML. Mismo informe que U_BDINFO, sin pasos manuales.
- **C. Reimplementar el informe en Pulse** (consultas propias sobre `STATS$*`):
  duplica 2.000 líneas de PL/SQL de LIBRA y daría números distintos. Descartado.

Dentro de B, el intermediario usa **sqlplus** (Instant Client, misma descarga de
Oracle que ya usa la imagen) en lugar de un driver Python (pip) o un binario Go
nuevo: no añade orígenes de descarga.

## Diseño

### Flujo

1. Grafana: enlace a `/statspack/informe?var-database=<bd>&t=<ms>` (punto) o
   `...&from=<ms>&to=<ms>` (rango). `${database:queryparam}` da `var-database`.
2. nginx: `location /statspack/` con la misma protección que el resto de Pulse
   (`$allow`: cookie de sesión de Pulse o token HMAC; si no, a `/login`). Pasa a
   `127.0.0.1:8688`. *Ajuste respecto al resumen aprobado*: el resumen decía «login
   de Grafana»; en Pulse ese login es precisamente `$allow` (Grafana va detrás de
   un proxy de autenticación), así que se usa el mismo mecanismo.
   *Ajuste al integrar el login por usuario de beta*: quien entra por `/login`
   navega con su propia sesión de Grafana (`libra_pulse_session`), que nginx no
   puede validar. Para ese camino, `auth_request` pregunta a Grafana por el
   dashboard `oracle-resumen` con la sesión del usuario: 200 entra, 401 va a
   `/login` y 403 (sin permiso sobre los dashboards de Oracle) se rechaza. El
   camino de LIBRA (`$allow`) entra como antes.
3. Intermediario `informe_statspack.py` (Python, solo biblioteca estándar,
   `ThreadingHTTPServer` en 127.0.0.1:8688 (8687 es de pulse-oauth, el servidor
   OAuth del MCP), programa de Supervisor como
   `telemetry`):
   - Lee las conexiones de `/run/oracle-exporter/conexiones.json`, que genera
     `generar_config_oracle.py` en el arranque (600, `telemetry`) con nombre,
     tipo, usuario, contraseña sin expandir y url de cada entrada. *Ajuste respecto
     al resumen*: no lee el yaml del cliente, que puede estar montado sin permiso
     de lectura para `telemetry`; el generador ya lo parsea como root.
   - Expande `${VAR}` con el entorno y `$$` como `$`, igual que el exporter.
   - Elige la BD: la de la petición; si es «All» o varias, la única entrada que no
     es `tipo: cdb` o, si hay varias, una página para elegir.
   - Paso 1 (sqlplus): localiza el esquema con el paquete (`ALL_OBJECTS`, que lo
     muestra tras el `GRANT EXECUTE`), el desfase horario de la BD respecto a UTC
     y lista los snapshots alrededor del instante pedido con
     `listar_snapshots` (sin grants extra).
   - Elige los snapshots en Python. Punto: final = primer snapshot con hora ≥ t;
     inicial = el anterior (mismo criterio que U_BDINFO cuando solo se da el
     final). Rango: inicial = último ≤ desde (o el primero del rango), final =
     primero ≥ hasta (o el último disponible). Mismo dbid (el del snapshot más
     reciente de la instancia) e instancia (`V$INSTANCE`). Si hubo reinicio entre
     ambos, o falta alguno, página explicativa sin llamar al paquete.
   - Paso 2 (sqlplus): `ALTER SESSION SET NLS_NUMERIC_CHARACTERS = ',.'` y
     `generar_informe(p_dbid, p_instance_nr, p_begin_snap, p_end_snap)`; el CLOB
     sale en UTF-8 en trozos base64 por `DBMS_OUTPUT` con una marca final de
     longitud.
   - Contraseña por stdin (nunca en la línea de órdenes ni en logs).
   - Caché en memoria de los 20 últimos informes (un intervalo cerrado no cambia)
     y una sola consulta a la BD a la vez.
   - Errores en páginas en español: textos del paquete (U_BDINFO) y casos propios
     (sin grant, credenciales, conexión, tiempo agotado).
   - El HTML se sirve con CSP estricta (`sandbox`, sin scripts: el informe no
     usa JavaScript) y nombre `statspack_<bd>_<final>_<inicial>.html`.

### Configuración en cada BD

- Grants del esquema de LIBRA y recompilación con `pk_libra_compila` (los mismos
  que necesita U_BDINFO).
- `GRANT EXECUTE ON <esquema_libra>.PKG_SP_AWR_REPORT TO PULSE_MON`: lo añade
  `crear_usuario_pulse.sql` cuando se indica el esquema de LIBRA y el paquete
  existe; para usuarios ya creados, la línea suelta en el README.

### Limitación conocida

El instante de Grafana (UTC) se pasa a hora de la BD con el desfase actual del
servidor. Si entre el pico y ahora hubo cambio de hora (verano/invierno), el
informe puede salir desplazado una hora; la página del informe no lo oculta
porque el propio informe muestra sus horas de inicio y fin.

## Lo que queda al constructor

Nombres internos, textos exactos de las páginas, tiempos máximos (60 s para
listar, 300 s para generar) y el formato del registro de peticiones.
