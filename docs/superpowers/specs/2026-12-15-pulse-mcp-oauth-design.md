# MCP de Pulse para clientes, con login OAuth de usuarios de Grafana

Fecha: 15-12-2026. Estado: pendiente de aprobar.

## 1. Intención

Que el personal de un cliente conecte **su asistente de IA** (Claude, ChatGPT,
Microsoft Copilot u otro cliente MCP) al **Pulse de su instalación** y le pregunte
por sus métricas, logs, trazas, dashboards y alertas.

Hoy el MCP de Pulse (`/mcp`, mcp-grafana) solo admite un token de cuenta de servicio
en la cabecera `X-Grafana-Service-Account-Token`. Eso vale para Claude Code dentro de
EDISA, pero los conectores de claude.ai, ChatGPT y Copilot no saben poner una
cabecera fija: negocian **OAuth 2.1** (descubren el servidor de autorización,
se registran solos y mandan al usuario a un login). Este diseño añade ese login.

La identidad son **usuarios de Grafana creados en ese Pulse**, sin ninguna relación
con los usuarios de LIBRA. Quien entra ve **todo lo de su Pulse**, logs y trazas
incluidos: no se filtra nada por datos.

## 2. Objetivos, no objetivos y anti-objetivos

**Objetivos**
- Conectar desde claude.ai (web, Desktop y móvil), ChatGPT, Copilot Studio,
  Microsoft 365 Copilot y clientes de escritorio (Claude Code, VS Code, Cursor) con el
  flujo OAuth estándar de MCP, sin pasos manuales en el cliente más allá de pegar la
  URL del conector.
- Cada llamada del MCP se ejecuta en Grafana **como el usuario real** que hizo login,
  con su rol, y queda en el log de llamadas con su nombre.
- Las altas y bajas se hacen en Grafana: borrar o desactivar un usuario corta su
  acceso al MCP en como mucho un minuto.
- Seguir admitiendo el token de cuenta de servicio por cabecera, como hoy.
- Que los logs que llegan a Loki no lleven credenciales en claro (cabeceras
  `Authorization`), porque ahora los va a leer el cliente.

**No objetivos**
- Usuarios de LIBRA o inicio de sesión único con LIBRA (para eso está GAL_MCP).
- Recortar qué datos ve cada usuario: Grafana OSS no tiene permisos por datasource
  y el cliente debe verlo todo.
- Cambiar el login web de Pulse. **Requisito previo**: el arreglo de
  `2026-12-15-pulse-login-web-por-usuario-design.md`, para que un usuario creado para
  un cliente no entre en la web como administrador. El enlace desde LIBRA
  (GALUPDATE, solo `USUARIO_SOPORTE`) sigue entrando como `GRAFANA_ADMIN_USER`.
- Pulse compartido entre clientes: este diseño da por hecho **un Pulse por
  instalación**. Abrir a clientes un Pulse de entorno compartido
  (`2026-12-14-pulse-entornos-compartidos-design.md`) sería otro diseño.
- Terminar HTTPS dentro del contenedor.
- Escritura desde el MCP: sigue `--disable-write`.

**Anti-objetivos (sería un fracaso aunque funcione)**
- Que alguien pueda llamar a Grafana como otro usuario poniendo a mano
  `X-WEBAUTH-USER` (en particular como `admin`).
- Que un login inventado cree usuarios en Grafana (`auto_sign_up = true`).
- Que un usuario borrado en Grafana siga entrando, ni siquiera si el auth proxy lo
  vuelve a crear con el mismo login (es otro usuario, con otro id, y los tokens del
  borrado no le valen).
- Que el formulario de login permita probar contraseñas sin límite.
- Romper a quien hoy usa el MCP con token de cuenta de servicio.
- Meter un componente pesado (JVM, base de datos) en cada Pulse.

## 3. Restricciones

- Contenedor único Ubuntu 24.04 con Supervisor; nginx (con njs) delante de todo en el
  puerto 80. Python 3 ya está en la imagen (lo trae Supervisor).
- Grafana 13 con `[auth.proxy]` activo: `header_name = X-WEBAUTH-USER`,
  `auto_sign_up = true`, `whitelist = 127.0.0.1`. `[auth.basic]` está activo por
  defecto (necesario para validar contraseñas).
- mcp-grafana 2.7.0 en `127.0.0.1:8686`, streamable-http, con
  `--require-user-credentials`, `--disable-write` y `--log-tool-calls`. Según su
  documentación:
  - `GRAFANA_FORWARD_HEADERS` copia cabeceras de la petición entrante a Grafana;
    `--user-identity-headers` dice cuáles identifican al usuario (cada una debe estar
    también en `GRAFANA_FORWARD_HEADERS`) y cuentan como credencial propia.
  - Su 401 por falta de credencial **no lleva** `WWW-Authenticate`, así que un
    cliente OAuth no arrancaría el login: ese 401 lo tiene que dar nginx.
  - No publica metadatos OAuth ni hace de servidor de autorización.
- El HTTPS y la exposición a Internet los pone un proxy inverso externo (Sistemas).
  Pulse no sabe su URL pública si no se le dice.
- Sin estado persistente nuevo: un reinicio del contenedor no debe obligar a nadie a
  volver a hacer login.

## 4. Opciones consideradas

**A. Servicio OAuth propio dentro del contenedor (elegida).**
Un proceso pequeño en Python, gestionado por Supervisor, que hace de servidor de
autorización OAuth 2.1 y valida usuario y contraseña contra Grafana. nginx comprueba
cada petición a `/mcp` con `auth_request` y pasa a mcp-grafana la identidad en
`X-WEBAUTH-USER`. Los usuarios siguen en Grafana y no se añade nada pesado. A cambio
hay que mantener un servidor OAuth propio; se reduce partiendo del de GAL_MCP.

**B. Keycloak o Authentik en el contenedor y `[auth.jwt]` en Grafana.**
OAuth estándar sin escribir código, pero los usuarios vivirían en el IdP y no en
Grafana (lo contrario de lo pedido) y añade una JVM de 500 MB o más a cada Pulse.

**Descartadas:** `oauth2-proxy` (es cliente OAuth, no servidor de autorización, y no
hace registro dinámico); todo en njs dentro de nginx (inmanejable para un servidor
OAuth completo); GAL_MCP como puente (su identidad es LIBRA, y aquí no se quiere).

Se eligió **A** en la conversación del 15-12-2026.

## 5. Diseño

### 5.1 Piezas

```
cliente IA ──HTTPS──> proxy externo ──HTTP──> nginx :80 (Pulse)
                                               ├─ /.well-known/oauth-*  ─┐
                                               ├─ /authorize /token      ├─> pulse-oauth 127.0.0.1:8687
                                               ├─ /register /oauth/*    ─┘
                                               └─ /mcp ─ auth_request ──> pulse-oauth /oauth/verificar
                                                     └─(X-WEBAUTH-USER)─> mcp-grafana 127.0.0.1:8686
                                                                              └─> Grafana 127.0.0.1:3000
```

- **pulse-oauth** (nuevo): servidor de autorización y verificador de tokens.
  Escucha solo en `127.0.0.1:8687`. Programa nuevo en Supervisor, usuario sin
  privilegios (como `telemetry`).
- **nginx**: publica las rutas OAuth, protege `/mcp` y es el **único** que escribe
  `X-WEBAUTH-USER` hacia mcp-grafana.
- **mcp-grafana**: añade `GRAFANA_FORWARD_HEADERS=X-WEBAUTH-USER` y
  `--user-identity-headers X-WEBAUTH-USER`. El resto de opciones, igual.
- **Grafana**: sin cambios de configuración. Recibe `X-WEBAUTH-USER` desde
  127.0.0.1 y ejecuta la llamada como ese usuario.

### 5.2 Endpoints de pulse-oauth

Mismas rutas que GAL_MCP, en la raíz: es donde las busca un cliente MCP que no lee
los metadatos.

| Ruta | Qué hace |
|---|---|
| `GET /.well-known/oauth-protected-resource/mcp` (y sin `/mcp`) | Metadatos del recurso (RFC 9728): recurso `<URL pública>/mcp`, servidor de autorización `<URL pública>` |
| `GET /.well-known/oauth-authorization-server` | Metadatos del servidor (RFC 8414): endpoints, `code_challenge_methods_supported: ["S256"]`, `grant_types_supported: ["authorization_code", "refresh_token"]`, métodos de autenticación del cliente |
| `POST /register` | Registro dinámico (RFC 7591), sin estado: el `client_id` lleva firmadas sus `redirect_uris`, como en GAL_MCP. Clientes públicos (`none`) y confidenciales (`client_secret_post`/`client_secret_basic`, secreto derivado del `client_id`) |
| `GET /authorize` | Valida cliente, `redirect_uri`, PKCE S256 y `state`; muestra el formulario de login |
| `POST /authorize` | Recibe usuario y contraseña, los valida contra Grafana (5.4) y redirige al cliente con `code` y `state` |
| `POST /token` | `authorization_code` (comprueba PKCE) y `refresh_token`; devuelve token de acceso y de renovación |
| `GET /oauth/verificar` | Interno, solo para `auth_request` de nginx: valida el Bearer y devuelve el login en una cabecera de respuesta |

El formulario es una página HTML sencilla, en español, con la marca de Pulse, sin
JavaScript obligatorio y con protección anti-CSRF (un valor firmado en el propio
formulario ligado a la petición `/authorize`).

### 5.3 Tokens

- **Formato**: opacos para el cliente; por dentro, contenido mínimo (`login`, tipo
  de token, `client_id`, caducidad, identificador aleatorio) firmado con HMAC-SHA256
  con un secreto de la instalación. **Sin estado**: un reinicio no invalida nada.
- **Vigencias** (decisión propia): código de autorización 5 min, de un solo uso y en
  memoria; token de acceso 1 h; token de renovación 30 días, que se renueva en cada
  uso.
- **Secreto**: variable nueva `PULSE_SECRETO_OAUTH`. Si no se define, el entrypoint
  genera uno y lo guarda en el volumen de datos, para que sobreviva a reinicios.
  Cambiarlo invalida todos los tokens de golpe (es la forma de echar a todo el mundo).
- **Revocación**: en cada verificación se comprueba que el usuario sigue existiendo y
  activo en Grafana (5.4), con caché de 60 s. Un cambio de contraseña **no** corta
  los tokens ya emitidos (la API de Grafana no lo expone): para eso, desactivar el
  usuario o cambiar el secreto. Se documenta.
- **Rotación del token de renovación** (decisión propia): cada renovación emite uno
  nuevo y apunta en memoria el identificador del gastado hasta su caducidad; si se
  vuelve a presentar, se rechaza. Tras un reinicio esa lista se pierde y un token ya
  gastado podría usarse una vez más: se acepta y se documenta, a cambio de no guardar
  estado en disco.

### 5.4 Relación con Grafana

- **Validar la contraseña**: `GET http://127.0.0.1:3000/api/user` con autenticación
  básica del usuario. 200 = correcto. Se guarda el `login` que devuelve Grafana, no
  lo que tecleó el usuario (puede haber escrito el email), y su `id` de Grafana: los
  tokens llevan ese id (claim `uid`) y se conserva al renovar. Un token sin `uid` se
  rechaza.
- **Comprobar que sigue activo**: `GET /api/users/lookup?loginOrEmail=<login>` como
  el administrador (`GRAFANA_ADMIN_USER`) por el auth proxy: cabecera `X-WEBAUTH-USER`
  desde 127.0.0.1, que está en la whitelist, y sin contraseña. Así no le afecta el
  bloqueo del admin por contraseñas malas en `/login`, que cualquiera puede provocar,
  ni un cambio de su contraseña. La validación de contraseñas del login sigue yendo por
  Basic con las credenciales del propio usuario. Se rechaza si no existe, si `isDisabled` o si su
  `id` no es el `uid` del token. Caché de 60 s por (login, id). Dentro de esa ventana,
  una llamada justo después de borrar el usuario aún pasa y el auth proxy, con
  `auto_sign_up = true`, puede **volver a crearlo**; pero el recreado tiene otro `id`,
  así que los tokens del borrado (también la cadena de renovación) dejan de valer en
  cuanto caduca la caché. No se cambia `auto_sign_up`.
- **Grafana caído** (no responde: red, timeout, 5xx o respuesta truncada; pide
  esperar: 408 o 429; o rechaza la consulta como admin: 401 o 403, p. ej. con el auth
  proxy desactivado o un `GRAFANA_ADMIN_USER` que no existe o no es administrador del
  servidor): no se confunde con un usuario que ya no existe (eso es un 404) y nunca se
  cachea. Si ese rechazo se cacheara como usuario inactivo, dejaría sin sesión a todos.
  La verificación responde
  503 (no 200 por caché vencida, no 500, y no 401 para que el cliente no tire sus
  credenciales): `/mcp` da 503 con `Retry-After: 30` (5.5). La renovación responde 503
  `temporarily_unavailable` con `Retry-After: 30` **sin gastar** el token de
  renovación, que vuelve a valer en cuanto Grafana responde. En el login no cuenta como
  intento fallido: se vuelve a mostrar el formulario (503) con el aviso de que no se
  puede comprobar el usuario ahora mismo. El mismo aviso recibe quien llega cuando el
  cupo de intentos lo llenan otros que siguen esperando a Grafana (colgado, hasta 5 s
  cada uno) sin que haya un bloqueo de verdad.
- **Cuenta de administrador**: el usuario `GRAFANA_ADMIN_USER` puede hacer login por
  OAuth como cualquiera (decisión propia: es un usuario de Grafana más y el MCP es
  de solo lectura). Quien lo quiera evitar, que no reparta esa contraseña.

### 5.5 nginx

- Rutas OAuth (`/.well-known/oauth-protected-resource*`,
  `/.well-known/oauth-authorization-server*`, `/authorize`, `/token`, `/register`) →
  `127.0.0.1:8687`, con `X-Forwarded-For` y `limit_req` por IP.
- `/oauth/verificar` no se publica: `internal`.
- `location = /mcp`:
  1. Si la petición trae `X-Grafana-Service-Account-Token`, o un
     `Authorization: Bearer glsa_…` (token de cuenta de servicio): camino de cuenta
     de servicio, sin `auth_request`, con `X-WEBAUTH-USER` vacío (decisión propia,
     para no romper a nadie). La credencial llega a mcp-grafana siempre en
     `X-Grafana-Service-Account-Token` (si vienen las dos, gana esa cabecera): un
     `Bearer glsa_…` lo copia nginx a esa cabecera y borra `Authorization`, porque
     mcp-grafana 2.7.0 solo admite `Authorization` si está en
     `GRAFANA_FORWARD_HEADERS`, y añadirla ahí abriría también la autenticación
     Basic contra Grafana. Solo con OAuth activo: sin `PULSE_URL_PUBLICA`, `/mcp`
     queda como antes y `Bearer glsa_…` no funciona, igual que hasta ahora.
  2. En otro caso, `auth_request /oauth/verificar`. 401 → nginx responde 401 con
     `WWW-Authenticate: Bearer resource_metadata="<URL pública>/.well-known/oauth-protected-resource/mcp"`
     (y `error="invalid_token"` si el token venía pero no vale). 200 → nginx toma el
     login de la cabecera de respuesta y lo pone en `X-WEBAUTH-USER`. 503 (Grafana
     caído, 5.4) o pulse-oauth sin responder → 503 con `Retry-After: 30`.
  3. Siempre: se **sobrescriben** `X-WEBAUTH-USER` y `X-WEBAUTH-ROLE` (nunca pasa el
     valor del cliente), se borran `Cookie` y `Authorization` hacia mcp-grafana.
- El 401 de mcp-grafana no cambia; con esto ya no llega a verse en el flujo OAuth.

### 5.6 Login y fuerza bruta

- **IP real del cliente** (decisión propia): variable nueva `PULSE_PROXY_CONFIABLE`
  con la IP o red del proxy externo; con ella nginx usa `real_ip_from` y
  `real_ip_header X-Forwarded-For`. Sin ella, todo llega con la IP del proxy, así que
  los límites por IP se desactivan (bloquearían a todos a la vez) y queda solo el
  límite por login.
- Límite por IP en nginx (`limit_req`) para `/authorize`, `/token` y `/register`.
- En pulse-oauth, contador en memoria de intentos fallidos por login y por IP: tras 5
  fallos en 15 min, ese login o esa IP espera 15 min (decisión propia). Mensaje de error
  genérico (no dice si el usuario existe).
- Grafana tiene además su propia protección de login; no se cuenta con ella como
  única barrera.

### 5.7 URL pública y proxy externo

- Variable nueva `PULSE_URL_PUBLICA` (p. ej. `https://pulse-cliente.libracloud.com`),
  sin ruta: las rutas OAuth y los metadatos van en la raíz del host. Con ruta se trata
  como no definida (aviso en el arranque).
  Sin ella, el servicio OAuth **no arranca** y `/mcp` sigue como hoy (solo token por
  cabecera): instalar la versión nueva sin configurar nada no cambia nada.
- El proxy externo publica solo `/mcp`, las rutas OAuth de 5.5 y, si se quiere, la
  web de Grafana. Nunca Loki (3100) ni OTLP (4317/4318). Se documenta en el README
  para Sistemas.

### 5.8 Secretos en los logs

Alloy enmascara antes de enviar a Loki los valores de las cabeceras `Authorization`
(`Basic …`, `Bearer …`) y de `X-Grafana-Service-Account-Token`, tanto en el texto
como en los atributos. Hoy gal_lisa en DEBUG vuelca a Loki la cabecera
`Authorization: Basic` completa.

Decisión propia sobre el alcance:
- Se enmascaran también los atributos de las trazas que van a Tempo (cabeceras HTTP),
  porque el MCP también las expone.
- Lo ya guardado no se reescribe. Antes de dar acceso a un cliente hay que esperar a
  que caduque la retención o borrar los datos anteriores; va como paso en la lista de
  puesta en marcha del README.

### 5.9 Registro

- pulse-oauth deja una línea por login correcto, login fallido, emisión y renovación
  de token y rechazo de verificación: login (si se sabe), `client_name`, IP de origen
  y motivo. Nunca contraseñas, códigos ni tokens.
- mcp-grafana ya registra cada llamada con el usuario de Grafana
  (`--log-tool-calls`).

### 5.10 Qué se reutiliza de GAL_MCP

De `GALILEO-servicios_python/galileo/galileo_mcp/oauth.py`: registro dinámico sin
estado con `client_id` firmado, secreto derivado para clientes confidenciales
(Power Platform), lista `REDIRECCIONES_PERMITIDAS` con comodines y
`HOSTS_LOCALES`, esquemas prohibidos, metadatos y almacén temporal con caducidad.
Cambia el backend: Grafana en lugar de `ENTORNO_MCP`/MWL, el login propio en lugar
de la redirección a MWL, y se añade `refresh_token`, que GAL_MCP no tiene. Las
redirecciones extra por instalación se admiten como en GAL_MCP, con una variable
(`PULSE_OAUTH_REDIRECCIONES`).

## 6. Pruebas

- Unitarias de pulse-oauth (pytest, junto a `tests/oracle`): registro, validación de
  `redirect_uri`, PKCE, código de un solo uso, caducidades, renovación, firma
  manipulada, usuario borrado o desactivado, bloqueo por intentos, sin
  `PULSE_URL_PUBLICA`.
- De extremo a extremo en el contenedor: flujo completo con un cliente OAuth de
  prueba; `/mcp` sin credencial → 401 con `WWW-Authenticate`; Bearer válido → la
  llamada aparece en el log de mcp-grafana con el usuario correcto; `X-WEBAUTH-USER:
  admin` enviado por el cliente → ignorado; token de cuenta de servicio → funciona
  como hoy; usuario borrado en Grafana → 401 en menos de un minuto, aunque el auth
  proxy lo recree (otro id); Grafana parado → `/mcp` 503 y renovación `temporarily_unavailable`, y al
  volver Grafana el mismo token de renovación sigue valiendo.
- Manual: conectar desde claude.ai, ChatGPT y Copilot Studio contra un Pulse
  publicado.

## 7. Lo que queda a quien lo construya

- Servidor HTTP: biblioteca estándar de Python o un framework instalado en la imagen
  con versiones fijadas y hash. Lo que menos dependencias añada.
- Nombre exacto de la cabecera de respuesta de `/oauth/verificar` y cómo se resuelve
  en nginx el caso 1 de 5.5 (`map` sobre las dos cabeceras).
- Comprobar que `/authorize`, `/token` y `/register` no chocan con rutas de Grafana;
  si chocan, moverlas bajo `/oauth/` y publicarlas en los metadatos.
- Aspecto del formulario de login.
- Actualizar `README.md` (alta de usuarios para clientes, variables nuevas, rutas que
  publicar en el proxy) y `docs/` si procede.
