# Wizard de configuración de las BD Oracle en Pulse

Fecha: 2026-12-15 · Rama: `feat/wizard-oracle` (desde `beta`)

## 1. Intención

Hoy las BD Oracle que vigila Pulse se configuran con el fichero
`oracle-databases.yaml`, desplegado como `<archivo>` de GALUPDATE: hay que
descargar la plantilla, editar YAML a mano (con la contraseña en claro) y
volver a cargarlo. Es incómodo, propenso a errores de sintaxis y no sirve
para comprobar si la conexión funciona.

Se sustituye por una pantalla dentro del propio Pulse:

- La primera vez que se entra en Pulse sin Oracle configurado, se abre sola.
- Pide las BD en un formulario (no YAML), permite probar cada conexión y, al
  guardar, aplica el cambio sin reiniciar el contenedor.
- Después se puede volver a abrir para añadir, cambiar o quitar BD.

El archivo `oracle-databases.yaml` desaparece de GALUPDATE.

## 2. Objetivos, no objetivos y anti-objetivos

Objetivos:

- Configurar N BD (PDB o no multitenant) con las mismas claves que hoy:
  nombre, `url`, `username`, `password`, `cdb`, `tipo`,
  `codigo_instalacion_erp`.
- Probar la conexión de cada BD antes de guardar.
- Aplicar sin reiniciar el contenedor ni Grafana.
- La configuración sobrevive a las actualizaciones (volumen `/data`).

No objetivos:

- Cambiar el catálogo de métricas, los dashboards o `generar_config_oracle.py`
  más allá de lo necesario para leer el nuevo origen.
- Arreglar la autenticación de `/login` (ver 6.1): va en otra PR.
- Configurar desde LIBRA/GALUPDATE (descartado: requiere entrega de LIBRA).

Anti-objetivos (aunque funcione, sería un fallo):

- Que un fallo del wizard o de una BD impida arrancar el resto de Pulse.
- Que la contraseña vuelva al navegador una vez guardada.
- Que una actualización de Pulse borre la configuración guardada.

## 3. Cómo funciona hoy (lo que toca el cambio)

- `entrypoint.sh` lee `/etc/oracle-exporter/oracle-databases.yaml`. Si existe y
  no tiene `CAMBIAR`, llama a `generar_config_oracle.py`, que genera
  `/run/oracle-exporter/config.yaml` (600, con contraseñas),
  `/run/oracle-exporter/oracle-metrics.toml` y
  `/etc/alloy/oracle-alert-targets.json`; escribe
  `/etc/alloy/oracle-targets.json` y cambia por `sed` el dashboard de inicio de
  `grafana.ini` a `oracle-resumen.json`.
- supervisord arranca `oracle-exporter` con `run-oracle-exporter.sh` (queda en
  espera si no hay config). Alloy lee los dos JSON con `discovery.file`, que se
  refresca solo.
- `dockerfiles_version.xml` declara el `<archivo>` `oracle-databases.yaml` y
  `release.yml` sube la plantilla a S3.
- PK_DOCKERS marca `obsoleto = 'S'` un archivo que desaparece del XML y deja de
  desplegarlo. El contenedor se recrea en cada actualización, así que el
  fichero desaparece de `/etc/oracle-exporter/` en esa misma actualización.
- La imagen tiene Python 3 (sin PyYAML ni driver Oracle) e Instant Client
  basic-lite.

## 4. Enfoques considerados

| Enfoque | A favor | En contra |
|---|---|---|
| **A. Página propia servida por un servicio Python dentro de Pulse** (elegido) | Mínimo; reutiliza `generar_config_oracle.py`, nginx y la autenticación; sin compilación | Un proceso más en supervisord y una dependencia Python (`oracledb`) |
| B. Plugin de aplicación de Grafana | Integrado en el menú y el estilo de Grafana | React + backend Go, compilar y firmar (o permitir sin firmar); mucho mantenimiento para una pantalla poco usada |
| C. Formulario en un dashboard con plugin de terceros | Dentro de Grafana | Necesita igualmente el backend de A y añade un plugin externo |

Descartados antes: variables de entorno por BD desde GALUPDATE (nombres fijos,
no escala a N BD), macros `${MENU_PARAM...}` en el archivo (GALUPDATE no las
sustituye), configuración generada por LIBRA (requiere entrega de LIBRA).

Elegido por el usuario: **A**.

## 5. Diseño

### 5.1 Componentes

- **`pulse-config`**: servicio HTTP en Python (biblioteca estándar,
  `http.server`) que escucha solo en `127.0.0.1:9180`. Programa nuevo en
  `supervisord.conf`, usuario `root` o un usuario con permiso para
  `supervisorctl restart oracle-exporter` (decisión del implementador; ver 8).
- **Página** `/config/oracle/`: un HTML + JS sin frameworks, servido por el
  mismo servicio. Textos en español.
- **nginx**: `location /config/` → `127.0.0.1:9180`, con el mismo control que
  `location /` (`$allow`; si no, 302 a `/login`).
- **Dependencia nueva**: `python-oracledb` instalada en la imagen, solo para
  "Probar conexión", en **modo thick** con el Instant Client basic-lite que ya
  trae la imagen (`LD_LIBRARY_PATH` y `NLS_LANG` como el exporter). Así la
  prueba conecta exactamente igual que el exporter (NNE obligatorio, BD
  antiguas, verificadores 10G); con thin daría falsos errores. *Decisión del
  diseño.*

### 5.2 Dónde se guarda

- Fichero nuevo `/data/oracle-exporter/oracle-databases.yaml`, mismo formato
  que hoy (sección `databases:`), permisos 600, propietario `telemetry`.
  Mismo formato = `generar_config_oracle.py` no cambia su parser.
- La contraseña se guarda en claro en ese fichero (como hoy en
  `/etc/oracle-exporter/` y en `/run`). Cifrarla con una clave que está en el
  mismo contenedor no añade protección real; no se hace.
- `/etc/oracle-exporter/oracle-databases.yaml` deja de ser la fuente.
  Migración: si al arrancar existe ese fichero sin `CAMBIAR` y **no** existe el
  de `/data`, se copia una vez a `/data` y se avisa en el log. Cubre
  instalaciones que conserven el archivo de GALUPDATE de una versión anterior.

### 5.3 Primera vez

- "Oracle sin configurar" = no existe `/data/oracle-exporter/oracle-databases.yaml`
  (o no tiene ninguna entrada).
- Mientras sea así, la petición a `/` (raíz, no recursos ni API) de un usuario
  ya autenticado se redirige a `/config/oracle/`. El resto de Grafana sigue
  accesible. LIBRA entra por la raíz: `PK_GAL_TELEMETRY.GET_URL_PANEL` devuelve
  la URL base del servicio con `?token=...` (comprobado en DESAENTORNO), así
  que la redirección en `/` cubre el acceso habitual; la cookie se pone en esa
  misma respuesta.
- En la página, botón **"Ahora no"**: deja una marca
  (`/data/oracle-exporter/.wizard-omitido`) y deja de redirigir. Pulse sin
  Oracle es un caso válido (instalaciones que solo usan logs y trazas).
- Implementación sugerida de la redirección: el servicio expone
  `GET /config/oracle/estado` y nginx usa `auth_request`, o más simple, el
  entrypoint/servicio crea/borra un fichero bandera que nginx consulta con
  `if (-f ...)`. Decisión del implementador.

### 5.4 Pantalla

```
Configuración de BD Oracle
──────────────────────────────────────────────────────────────
 Nombre       Servicio (host:puerto/servicio)   Usuario   Estado
 desa_latest  10.10.22.22:1521/DESA_LATEST      PULSE_MON  ● OK    [Editar] [Quitar]
──────────────────────────────────────────────────────────────
[+ Añadir BD]                        [Ahora no]  [Guardar y aplicar]

 Editar BD
  Nombre ............ [desa_latest]        (label "database" en Grafana)
  Servicio .......... [10.10.22.22:1521/DESA_LATEST]
  Usuario ........... [PULSE_MON]
  Contraseña ........ [••••••••]  (vacío = mantener la actual)
  CDB ............... [srvoracle19c-1]     (opcional, PDB del mismo CDB)
  Tipo .............. (•) PDB / BD   ( ) Conexión C## a CDB$ROOT
  Código instalación  [110001:90647]       (opcional)
  [Probar conexión]  → "Conectado. Oracle 19.x, PDB DESA_LATEST. Faltan grants: V_$PGASTAT"
```

- Validaciones en el servidor (no solo en el navegador): nombre único con
  `[a-z0-9_]+`; `url` con forma `host:puerto/servicio`; como mucho un `tipo: cdb`
  por `cdb`; ningún valor con saltos de línea. Los valores se escriben siempre
  entre comillas dobles (escapando `"` y `\`), así que `#` y `$` en la
  contraseña son válidos; un `$` literal se escribe `$$` porque el exporter
  expande `${VAR}`. *Decisión del diseño.* Las mismas reglas que ya aplica `generar_config_oracle.py`, que
  se ejecuta además en modo validación antes de guardar.
- Código de instalación: en la primera BD se propone el que sale de
  `DOCKER_NAME` (`110001_90647_libra_pulse` → `110001:90647`), editable.
- **Probar conexión**: conecta con `oracledb` (timeout 5 s), lee versión y
  nombre del contenedor y comprueba los `SELECT` sobre las vistas que pide
  `crear_usuario_pulse.sql`; muestra las que faltan. Errores ORA se muestran
  tal cual (sin la contraseña).
- La contraseña nunca se devuelve al navegador: el `GET` de la lista la omite.

### 5.5 Guardar y aplicar

1. Validar y escribir a un temporal en `/data/oracle-exporter/`, `rename`
   atómico al fichero final (600).
2. Ejecutar `generar_config_oracle.py` con el mismo orden de argumentos que el
   entrypoint. Si falla, restaurar el fichero anterior y devolver el error.
   Los ficheros generados (también `conexiones.json`, del informe Statspack)
   pasan a `telemetry`, el usuario del exporter y del informe.
3. Escribir `/etc/alloy/oracle-targets.json` (vacío si no hay BD).
4. `supervisorctl restart oracle-exporter` y `supervisorctl restart
   informe-statspack` (el informe recuerda hasta reiniciarse las conexiones
   rechazadas y guarda informes en caché). Un fallo al reiniciar es un aviso:
   lo guardado vale.
5. Dashboard de inicio: por la API de Grafana (`/api/org/preferences`), con
   las credenciales de admin del entorno, **solo si la preferencia actual está
   vacía o es uno de los dos de Pulse** (resumen de Oracle o Galileo overview):
   con BD → resumen de Oracle; sin BD → Galileo overview, explícito (vaciarla
   no basta, el `grafana.ini` cargado seguiría apuntando a Oracle). Si alguien
   eligió otro dashboard de inicio, se respeta. El `sed` del entrypoint se
   mantiene para el arranque. *Decisión del diseño.*
6. Responder con el estado y mostrar en la página `oracledb_up` de cada BD
   pasados unos segundos (consulta a Prometheus local).

### 5.6 Claves que el formulario no muestra

- Contraseña `${VARIABLE}` (formato actual): se conserva tal cual y la página
  la muestra como "variable de entorno ${VARIABLE}". Para "Probar conexión" se
  expande con el entorno del servicio; si la variable no existe, se avisa.
- `queryTimeout`, `maxOpenConns`, `maxIdleConns`, `connMaxLifetime` y cualquier
  otra clave desconocida de una entrada: se conservan sin cambios al reescribir.
  Las entradas nuevas llevan los valores de la plantilla actual (5, 2, 2, 24h).
- *Decisión del diseño*: el wizard no pierde nada de un fichero migrado.

### 5.7 Entrypoint

- La fuente pasa a ser `/data/oracle-exporter/oracle-databases.yaml`.
- Se añade la migración de 5.2 antes de generar.
- Se mantiene "ningún fallo de Oracle impide arrancar Pulse".

### 5.8 Retirada del archivo de GALUPDATE

- Quitar el `<archivo nombre="oracle-databases.yaml">` de
  `dockerfiles_version.xml`.
- Quitar el paso "S3 | Plantilla Oracle" de `release.yml`.
- `configs/oracle/oracle-databases.yaml` deja de ser plantilla del cliente:
  borrarlo o dejarlo como ejemplo para pruebas (decisión del implementador).
- README y `docs/oracle/metricas-oracle-pulse.md`: sustituir "editar
  oracle-databases.yaml" por el wizard.
- En LATEST, al actualizar, el archivo queda obsoleto y el wizard aparecerá:
  hay que volver a introducir `desa_latest` una vez. Aceptado (entorno de
  pruebas; Oracle solo está en beta).

## 6. Restricciones

### 6.1 Acceso

Acordado: el wizard usa el mismo control que el resto de Pulse (cookie
`libra_pulse_auth` válida o token HMAC). Hoy cualquiera que entra en Pulse,
por LIBRA o por `/login`, navega en Grafana como el usuario admin
(`X-WEBAUTH-USER` fijo en nginx), así que el wizard no añade riesgo. Cuando se
corrija `/login` (otra PR), el wizard deberá exigir rol Admin.

Actualización (tras el login por usuario de beta): el wizard exige rol Admin.
`pulse-config` pregunta a Grafana (`/api/user` y `/api/user/orgs`) con la
identidad que fija nginx (`X-WEBAUTH-USER` en el camino de LIBRA, cookie
`libra_pulse_session` en el de `/login`). Admin = administrador del servidor o
rol Admin en la organización actual. Si no: 403 (HTML o JSON); sin sesión
válida: 302 a `/login` (página) o 401 (API); Grafana sin responder: 503. La
raíz solo redirige al wizard en el camino de LIBRA.

### 6.2 Otras

- Ficheros existentes: conservar codificación y CRLF.
- El servicio no se expone fuera del contenedor (solo `127.0.0.1`).
- Protección CSRF en `POST`: comprobar `Origin`/`Referer` igual al host o un
  token en la página.
- Un fallo del servicio no afecta a Grafana ni al exporter.

## 7. Pruebas

- Unitarias (pytest, junto a `tests/oracle/`): validación, generación del YAML
  y lectura de vuelta con `generar_config_oracle.py`, migración.
- En contenedor local contra `libraoracledb26ai`: primera vez (redirección),
  "Ahora no", alta, probar con y sin grants, guardar y ver `oracledb_up = 1`
  sin reiniciar el contenedor, editar sin cambiar contraseña, quitar la última
  BD (exporter en espera, inicio vuelve a Galileo), reinicio del contenedor
  conserva la config, actualización con el archivo antiguo presente (migración).

## 8. Lo que queda al implementador

- Puerto interno del servicio y usuario con el que corre (y cómo se le permite
  reiniciar `oracle-exporter`: socket de supervisord con permisos o correr como
  root solo este servicio).
- Mecanismo de redirección de primera vez en nginx (5.3).
- Versión de `python-oracledb` y cómo se instala (pip en la imagen; modo
  thick fijado en 5.1).
- Si `configs/oracle/oracle-databases.yaml` se borra o queda como ejemplo.
- Estilo visual de la página (sobrio, coherente con Grafana claro).
