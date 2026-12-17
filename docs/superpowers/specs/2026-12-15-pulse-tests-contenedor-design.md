# Tests del contenedor de Pulse y check de GALUPDATE — diseño

Fecha: 2026-12-15 · Estado: borrador pendiente de aprobación

## Para qué

Hoy Pulse solo tiene tests unitarios (`tests/oracle`, `tests/wiki`), el
escaneo Trivy al publicar y unas pruebas de login en bash (`tests/e2e/`) que
se lanzan a mano. Nadie comprueba, antes de publicar, que la imagen arranca y
que sus servicios funcionan juntos. Y una vez instalada, GALUPDATE tampoco
puede decir si el Pulse de un cliente está vivo, porque el servicio declara
`check="false"`.

Dos preguntas distintas, dos piezas:

1. **¿Está bien la versión que voy a publicar?** → batería de tests del
   contenedor (estáticos + arranque real).
2. **¿Está vivo el Pulse de este cliente?** → endpoint `/check` que usa el
   botón de comprobación de GALUPDATE.

La batería prueba también el `/check`, de modo que el check de GALUPDATE
queda validado antes de cada release.

## Cómo lo hacen los demás contenedores de GALUPDATE (referencia)

| Repo | Qué prueba | Dónde |
|---|---|---|
| GALILEO-servicios_python | `pytest` antes de empaquetar | CI en cada push de versión |
| LIBRA-REPORTING-SERVER | `pytest` (unit + e2e del motor), Trivy semanal | En local antes de `/lrs_release`; CI solo a mano |
| libra-nerai | `pytest`, `vitest`, linters, `hadolint` | CI en cada PR |

Ninguno arranca su contenedor en CI. Pulse será el primero, solo en las PR
hacia master.

## Cómo funciona el check de GALUPDATE (hoy)

Fuente: `PK_DOCKERS.check_servicio` (DESAENTORNO), invocado desde
`PK_ERP_GALILEO`.

- Solo se aplica a servicios con `check="true"` en `dockerfiles_version.xml`.
- Petición: `pk_galileo.prepara_peticion_servicio_gal` con
  `p_path_alternativo => 'check'` y `p_agregar_path_servicio => FALSE`,
  contra el contenedor del servidor (ignorando la URL pública). Para Pulse
  (`path_base="/"`, puerto 60080) se espera `GET http://<servidor>:60080/check`.
- Reintenta cada 3 s, hasta 120 s por defecto, mientras no haya respuesta HTTP.
- Interpretación de la respuesta:
  - **204** → `CHECKOK`.
  - **404** → `CHECKNDF` (el servicio no tiene check).
  - **Otro código** → `CHECKERR`. Si el cuerpo empieza por `<`, se toma
    `/error/mensaje/text()` como detalle; si no, `HTTP <código> <razón>`.
- No envía credenciales. A algunos servicios les pasa `parametros` en la query
  (`GAL_BIP`, `GAL_MAIL`…); a `GAL_TELEMETRY` no.
- `PK_ERP_GALILEO.int_seccion_check` lo llama con `p_espera_maxima => 10`
  (10 s, no 120). El `/check` debe responder holgadamente por debajo.
- El flag `check` sale del catálogo global (`dockerfiles_version.xml`
  parseado en `PK_DOCKERS`), no de la versión instalada en cada cliente.

## Objetivos

- `/check` en Pulse que cumpla el contrato anterior y diga qué servicio falla.
- `check="true"` en `dockerfiles_version.xml`.
- Tests estáticos rápidos, sin Docker, en cada PR.
- Tests del contenedor arrancado, en CI solo en las PR hacia master y en
  local con un solo comando.
- Todo en pytest, incluidas las pruebas de login que hoy están en bash.

## Fuera de alcance

- El exporter de Oracle y el MCP en el `/check`: son opcionales (el exporter
  está en espera si no hay BD configurada) y su caída no impide ver los
  dashboards. La alerta `oracle-exporter-caido` ya cubre el exporter.
- `HEALTHCHECK` de Docker: GALUPDATE no lo consulta.
- Tests contra una BD Oracle real.
- Arrancar el contenedor en las PR hacia beta o en los push.

## Anti-objetivos

- Un `/check` que dé 204 con Grafana caído, o que exija autenticación
  (GALUPDATE no la envía y daría `CHECKERR` siempre).
- Un `/check` que revele algo más que los nombres de los servicios que fallan.
- Que `pytest tests` en el job actual de `release.yml` intente arrancar Docker.
- Tests del contenedor que pasen en verde sin haberse ejecutado (skip
  silencioso en el job que debe correrlos).

## Alternativas consideradas

**`/check`**

- **A. Función njs en el nginx (elegida).** nginx ya carga njs
  (`auth_token.js`). Una función `js_content` consulta en paralelo los
  endpoints internos con `ngx.fetch` y compone la respuesta. Sin procesos
  nuevos.
- B. Script Python como programa de supervisor en `127.0.0.1:8687` con nginx
  reenviando `/check`. Más legible y probable aparte, pero es un proceso más
  que, si cae, da un falso `CHECKERR`. **Queda como plan B** si el njs de
  Ubuntu 24.04 no trae `ngx.fetch`.
- Descartada: `HEALTHCHECK` de Docker (GALUPDATE no lo mira).

**Tests**

- **A. pytest lanzando `docker` por subprocess (elegida).** Reutiliza
  `arrancar.sh`/`Dockerfile.e2e` y la misma herramienta que ya corre
  `release.yml`. Las comprobaciones con JSON (datasources, dashboards,
  trazas) son naturales en Python.
- B. Seguir en bash como `login_web.sh`. Descartada: el parseo de JSON con
  grep/sed es frágil.

## Diseño

### 1. Endpoint `/check`

- `location = /check` en el `server` de nginx que genera `entrypoint.sh`,
  **antes** de `location /` y sin pasar por `$pulse_camino` (sin
  autenticación). Solo `GET`/`HEAD`.
- Implementación en un fichero njs propio (`/etc/nginx/njs/check.js`),
  separado de `auth_token.js`, importado con `js_import`. **Lo genera
  `entrypoint.sh`, igual que `auth_token.js`** (decisión de diseño): así el
  `Dockerfile` no cambia y la capa e2e, que copia el `entrypoint.sh` local,
  prueba exactamente lo que se publica.
- Consulta en paralelo, con timeout corto (orientativo 3 s cada una):

  | Servicio | URL interna | Listo si |
  |---|---|---|
  | grafana | `http://127.0.0.1:3000/api/health` | 200 |
  | loki | `http://127.0.0.1:3100/ready` | 200 |
  | prometheus | `http://127.0.0.1:9090/-/ready` | 200 |
  | tempo | `http://127.0.0.1:3200/ready` | 200 |
  | alloy | `http://127.0.0.1:12345/-/ready` | 200 |

- Respuesta:
  - Todos listos → **204** sin cuerpo.
  - Alguno no → **503**, `Content-Type: application/xml`, cuerpo
    `<error><mensaje>No responde: loki, tempo</mensaje></error>` (nombres en
    el orden de la tabla).
- Sin cabeceras de identidad hacia los servicios internos.
- **Primer paso del builder:** comprobar en la imagen que el módulo njs de
  `libnginx-mod-http-js` (Ubuntu 24.04) soporta `ngx.fetch` y `js_content`
  asíncrono. Si no, implementar la alternativa B con la misma respuesta.
- Nota: Loki y Tempo pueden tardar en dar 200 tras arrancar; GALUPDATE ya
  reintenta 120 s solo si no hay respuesta HTTP, pero un 503 lo corta. Se
  acepta: un 503 durante el arranque es información correcta.

### 2. `dockerfiles_version.xml`

- `check="false"` → `check="true"` en el `<servicio>` de `libra_pulse`. Lo
  demás no cambia. Si `release.yml` reescribe atributos de ese fichero, que
  conserve `check`.
- **Se activa en la misma release que trae `/check`** (decidido 2026-12-15):
  el flag se lee del catálogo global, así que un Pulse sin `/check` daría
  `CHECKERR` falso, pero hoy no hay ningún cliente con Pulse; solo está
  DESA_LATEST, que se actualiza a la vez.

### 3. Tests estáticos — `tests/estaticos/`

Sin Docker, rápidos, se ejecutan con el `pytest tests -q` que ya hay en el job
`upload` de `release.yml` (corre en PR a beta y a master).

- Todos los `.yaml`/`.yml` de `configs/` parsean.
- Todos los `.json` de dashboards parsean; UIDs únicos entre todas las
  carpetas de provisioning; cada dashboard tiene `uid` y `title`.
- Los dashboards que lista `dockerfiles_version.xml` existen en `configs/`.
- `dockerfiles_version.xml` parsea y tiene `check="true"`.
- `Dockerfile` y `tests/e2e/Dockerfile.e2e` copian los mismos ficheros de
  `configs/` a los mismos destinos (decisión de diseño: la batería del
  contenedor prueba la capa e2e, no la imagen publicada, porque el
  `Dockerfile` baja el zip de S3; este test evita que las dos listas se
  separen sin que nadie se entere).
- `hadolint` sobre `Dockerfile` y `tests/e2e/Dockerfile.e2e`: paso aparte en
  CI (no dentro de pytest). Reglas a ignorar, si hacen falta, en
  `.hadolint.yaml` con su motivo.

### 4. Tests del contenedor — `tests/contenedor/`

- Fixture de sesión que construye y arranca el contenedor reutilizando
  `tests/e2e/arrancar.sh` (imagen base cacheada, capa e2e con las configs
  locales) y lo borra al final.
- **Solo se ejecutan con `PULSE_CONTENEDOR=1`**; sin ella se saltan, para que
  el `pytest tests` del job `upload` no los lance. En el job de CI que los
  corre, la variable está puesta y un skip cuenta como fallo.
- Casos:
  1. **Entrypoint:** el contenedor sale con error si falta
     `GRAFANA_ADMIN_USER`, `GRAFANA_HMAC_SECRET` o si la contraseña es `admin`.
  2. **Supervisor:** todos los programas en `RUNNING` (salvo
     `oracle-exporter`, que puede estar en espera: `RUNNING` sin BD
     configurada).
  3. **Usuarios:** loki, prometheus, tempo, grafana, alloy, mcp y exporter
     corren como `telemetry`.
  4. **Salud:** los cinco endpoints de la tabla del `/check` dan 200, y nginx
     responde en el 80.
  5. **Provisioning:** datasources de Grafana presentes y en verde; los
     dashboards de cada carpeta de `configs/` cargados (por UID); reglas de
     alerta cargadas; marca de Pulse aplicada (el `<title>` del HTML de
     `/login` dice "Libra Pulse": el `Dockerfile` sustituye `[[.AppTitle]]`
     en `index.html`).
  6. **Ingesta OTLP de ida y vuelta:** traza enviada por OTLP HTTP a Alloy
     (4318) → encontrable por ID en Tempo; log enviado por OTLP → encontrable
     en Loki. Con espera acotada.
  7. **`/mcp` sin token** → 401.
  8. **Oracle sin configurar:** el exporter no intenta conectar (log en
     espera) y no hay errores en su `.err`.
  9. **`/check`:** 204 sin cuerpo con todo arriba; tras
     `supervisorctl stop tempo`, 503 con XML cuyo `/error/mensaje` contiene
     `tempo`; tras `start`, vuelve a 204. Sin cookies ni cabeceras de
     autenticación.
  10. **Login web:** las pruebas de `tests/e2e/login_web.sh` pasadas a pytest
      una a una, con el mismo comportamiento. Después se borra
      `login_web.sh`.

### 5. CI y ejecución en local

- **Cada PR (beta y master):** job `upload` como hoy (`pytest tests -q`, que
  ya incluye los estáticos) + paso de hadolint.
- **PR hacia master:** job nuevo en `release.yml`,
  `if: github.event_name == 'pull_request' && github.base_ref == 'master'`,
  que libera disco (como `publish-image`), construye la imagen y ejecuta
  `PULSE_CONTENEDOR=1 pytest tests/contenedor -q`. Timeout orientativo 45 min.
  Si falla, la PR no se puede mergear (check requerido: lo configura quien
  administre el repo).
- **Local:** un único comando documentado en el README, p. ej.
  `PULSE_CONTENEDOR=1 python -m pytest tests/contenedor -q` (Git Bash/WSL con
  Docker). `E2E_REBUILD_BASE=1` sigue forzando reconstruir la base.
- Página de la wiki de ayuda (decisión de diseño, por la convención del repo
  de que cada rama lleve su página `wiki/` antes de mergear a beta): una
  sección corta para quien administra Pulse sobre el check de GALUPDATE: qué
  comprueba, qué significa `CHECKERR` con "No responde: …" y qué hacer.

## Lo que queda al builder

- Nombres de ficheros y fixtures, estructura interna de los tests.
- Timeouts concretos y esperas.
- Formato exacto del OTLP de prueba y consultas a Tempo/Loki.
- Reglas de hadolint a ignorar, justificadas.
- Comprobar en DESA_LATEST (10.10.22.36:60080), tras desplegar, que el botón
  de GALUPDATE da `CHECKOK` con la URL esperada.
