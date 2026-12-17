# Login web por usuario — Plan de implementación

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Que quien entra por `/login` navegue en Grafana como su propio usuario, manteniendo el enlace de GALUPDATE como administrador.

**Architecture:** nginx elige el camino por petición: con token HMAC o cookie `libra_pulse_auth` (LIBRA) sigue poniendo `X-WEBAUTH-USER: <GRAFANA_ADMIN_USER>`; con la cookie de sesión de Grafana (`libra_pulse_session`) vacía las cabeceras de identidad y deja que Grafana identifique al usuario por su sesión. `/login` deja de conceder `libra_pulse_auth`.

**Tech Stack:** nginx (config generada en `entrypoint.sh`), Grafana 13 auth proxy, bash + curl para la prueba de extremo a extremo, Docker.

**Spec:** `docs/superpowers/specs/2026-12-15-pulse-login-web-por-usuario-design.md`

## Global Constraints

- El enlace de GALUPDATE (token HMAC de `PK_GAL_TELEMETRY.GET_URL_PANEL`) sigue entrando como `GRAFANA_ADMIN_USER`, sin cambios en LIBRA.
- No se configura `headers = Role:X-WEBAUTH-ROLE` en `[auth.proxy]`.
- `X-WEBAUTH-USER` y `X-WEBAUTH-ROLE` enviados por el navegador nunca llegan a Grafana.
- `/mcp` no se toca en este plan.
- Ficheros existentes: UTF-8 y CRLF (`entrypoint.sh`, `README.md`); no cambiar codificación ni finales de línea. Ficheros nuevos de este repo: UTF-8, CRLF, sin BOM (el Dockerfile ya quita `\r` al instalar).
- Comentarios en español.

## Review Focus

- Usuario con las dos cookies a la vez (soporte que entró por GALUPDATE y luego por `/login` con otro usuario): gana el camino LIBRA, navega como administrador. → test en Task 2.
- Sesión de Grafana caducada o de un usuario borrado: Grafana devuelve 401/redirige a `/login`; no debe quedarse en bucle `/` ↔ `/login`. → test en Task 2.
- `/public/` y `/avatar/` hoy ponen la identidad fija **sin** comprobar `$allow`: deben usar la identidad del camino elegido (vacía si no es LIBRA). → test en Task 2.
- Websocket de Grafana Live (`/api/live/ws`) con sesión de usuario: debe conectar como ese usuario, no dar 401. → test en Task 2.
- Petición sin ninguna cookie a `/api/`: 401 como hoy, no 302. → test en Task 2.

---

### Task 1: Banco de pruebas local y reproducción del error

**Files:**
- Create: `tests/e2e/Dockerfile.e2e`
- Create: `tests/e2e/arrancar.sh`
- Create: `tests/e2e/login_web.sh`

**Interfaces:**
- Produces: `tests/e2e/arrancar.sh` — construye la imagen `libra-pulse:e2e` (capa sobre `ghcr.io/edisasistemasdeinformacion/libra-pulse:beta` que copia `entrypoint.sh`, `supervisord.conf` y `configs/` locales a sus rutas de instalación, quitando `\r` como el Dockerfile) y arranca el contenedor `pulse-e2e` en `http://localhost:18080` con `GRAFANA_ADMIN_USER=admin`, `GRAFANA_ADMIN_PASSWORD=e2e-Admin-1`, `GRAFANA_HMAC_SECRET=e2e-hmac`; espera a que `GET /api/health` responda 200. Acepta variables extra con `-e` como argumentos.
- Produces: funciones bash en `tests/e2e/login_web.sh`: `crear_usuario <login> <password> <rol>` (API admin de Grafana por `docker exec ... curl 127.0.0.1:3000`), `token_hmac` (mismo cálculo que `auth_token.js`: HMAC-SHA256 hex de `floor(epoch/60)` con `GRAFANA_HMAC_SECRET`), y cada comprobación como función `prueba_<nombre>` que imprime `OK`/`FALLO <motivo>`; el script sale con 1 si alguna falla.

- [ ] **Step 1: Escribir `Dockerfile.e2e`, `arrancar.sh` y la prueba `prueba_login_navega_como_su_usuario`**

  Crea `uxiop`/`e2e-Uxiop-1` con rol Viewer; `POST /login` con JSON `{"user":"uxiop","password":"e2e-Uxiop-1"}` guardando cookies; `GET /api/user` con esas cookies. Espera `"login":"uxiop"`.

- [ ] **Step 2: Ejecutar y confirmar que falla (reproduce el error)**

  Run: `bash tests/e2e/arrancar.sh && bash tests/e2e/login_web.sh`
  Expected: `FALLO` en `prueba_login_navega_como_su_usuario`, con `"login":"admin"` en la respuesta. Anotar también el `orgRole` que devuelve `GET /api/user/orgs` para ese caso (confirma o descarta que hoy se navega como administrador con todos los permisos) y dejarlo en el mensaje de commit.

- [ ] **Step 3: Commit**

```bash
git add tests/e2e/
git commit -m "test: banco e2e local de Pulse y reproducción del login web como admin"
```

### Task 2: nginx elige la identidad por camino

**Files:**
- Modify: `entrypoint.sh` (bloque `cat > /etc/nginx/conf.d/grafana.conf`: maps y `location /login`, `/`, `/public/`, `/api/live/ws`, `/api/`, `/apis/`, `/avatar/`)
- Modify: `README.md` (apartado de seguridad y alta de usuarios)
- Test: `tests/e2e/login_web.sh`

**Interfaces:**
- Consumes: `tests/e2e/arrancar.sh`, funciones de `login_web.sh` (Task 1).
- Produces: variables nginx `$pulse_camino` (`libra` | `usuario` | `ninguno`) y `$pulse_webauth_user` (`<GRAFANA_ADMIN_USER>` si `libra`, vacío en otro caso). El plan del MCP no las usa.

- [ ] **Step 1: Añadir las pruebas**

  En `login_web.sh`:
  - `prueba_login_navega_como_su_usuario` (Task 1).
  - `prueba_viewer_no_edita`: con la sesión de `uxiop`, `POST /api/dashboards/db` con un dashboard mínimo → `403`.
  - `prueba_galupdate_es_admin`: `GET /?token=$(token_hmac)` guardando cookies y luego `GET /api/user` → `"login":"admin"`.
  - `prueba_dos_cookies_gana_libra`: cookies de `uxiop` + `libra_pulse_auth` del paso anterior → `GET /api/user` da `"login":"admin"`.
  - `prueba_cabecera_falsa_ignorada`: sesión de `uxiop` + cabecera `X-WEBAUTH-USER: admin` → `"login":"uxiop"`.
  - `prueba_usuario_borrado`: borrar `uxiop` por la API admin; su sesión → `GET /api/user` da `401` y `GET /` da `302` a `/login` sin bucle (un solo salto, y `GET /login` responde `200`).
  - `prueba_public_y_avatar`: con sesión de `uxiop`, `GET /public/build/` (cualquier fichero estático existente) responde `200`.
  - `prueba_live_ws`: con sesión de `uxiop`, `GET /api/live/ws` con cabeceras de upgrade → `101`.
  - `prueba_api_sin_cookie`: `GET /api/user` sin cookies → `401`.
  - `prueba_logout`: `GET /logout` → redirige a `/login` y borra `libra_pulse_auth`.

- [ ] **Step 2: Ejecutar y confirmar que fallan las nuevas**

  Run: `bash tests/e2e/arrancar.sh && bash tests/e2e/login_web.sh`
  Expected: `FALLO` al menos en `prueba_login_navega_como_su_usuario`, `prueba_viewer_no_edita`, `prueba_cabecera_falsa_ignorada`.

- [ ] **Step 3: Implementar en `entrypoint.sh`**

  - `map` que calcule `$pulse_camino` a partir de `$allow` y `$cookie_libra_pulse_session`, y `map $pulse_camino $pulse_webauth_user`.
  - Las comprobaciones `if ($allow = "0")` pasan a `if ($pulse_camino = "ninguno")` (302 en `/`, 401 en `/api/`, `/apis/`, `/api/live/ws`).
  - Todas las `proxy_set_header X-WEBAUTH-USER "${GRAFANA_ADMIN_USER}"` pasan a `$pulse_webauth_user`; `X-WEBAUTH-ROLE` a `"Viewer"` solo en camino `libra` y vacío en otro caso (otra `map`).
  - `location /login`: quitar `add_header Set-Cookie $set_login_cookie` y la `map $upstream_cookie_libra_pulse_session $set_login_cookie`.
  - Actualizar el comentario del bloque explicando los dos caminos.
  - `README.md`: sustituir la frase de seguridad sobre el acceso a Grafana por los dos caminos (LIBRA → administrador; `/login` → cada usuario con su rol) y una línea en el alta de usuarios.

- [ ] **Step 4: Ejecutar y confirmar que pasan todas**

  Run: `bash tests/e2e/arrancar.sh && bash tests/e2e/login_web.sh`
  Expected: todas `OK`, salida 0. Además `docker exec pulse-e2e nginx -t` → `syntax is ok`.

- [ ] **Step 5: Commit**

```bash
git add entrypoint.sh README.md tests/e2e/login_web.sh
git commit -m "fix: el login web de Pulse navega como cada usuario de Grafana"
```

### Task 3: Comprobación en el Pulse de LATEST

**Files:** ninguno.

- [ ] **Step 1: Antes de desplegar, pedir confirmación al usuario** para crear en el Grafana de LATEST (10.10.22.36:60080) un usuario de prueba Viewer y borrarlo al terminar. Sin confirmación, saltar este task y decirlo.
- [ ] **Step 2: Con la versión desplegada en LATEST**, repetir a mano `prueba_login_navega_como_su_usuario`, `prueba_viewer_no_edita` y `prueba_galupdate_es_admin` (la última abriendo la pestaña de Pulse desde GALUPDATE con `USUARIO_SOPORTE`).
  Expected: `uxiop`-equivalente navega como sí mismo y no edita; GALUPDATE entra como administrador.
- [ ] **Step 3: Borrar el usuario de prueba** y anotar el resultado en la PR.
