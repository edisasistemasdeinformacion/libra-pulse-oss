# MCP de Pulse con OAuth — Plan de implementación

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Que claude.ai, ChatGPT, Copilot y clientes de escritorio se conecten al MCP de Pulse con login OAuth de usuarios de Grafana, y cada llamada vaya como ese usuario.

**Architecture:** Servicio nuevo `pulse-oauth` (Python 3, solo biblioteca estándar, `ThreadingHTTPServer` en `127.0.0.1:8687`) que hace de servidor de autorización OAuth 2.1 sin estado (tokens HMAC) y valida contraseñas contra Grafana. nginx publica sus rutas, protege `/mcp` con `auth_request` y escribe `X-WEBAUTH-USER`, que mcp-grafana reenvía a Grafana. Alloy enmascara credenciales en logs y trazas.

**Tech Stack:** Python 3.12 stdlib (`http.server`, `hmac`, `hashlib`, `urllib.request`, `json`, `secrets`), pytest, nginx + njs, Supervisor, mcp-grafana 2.7.0, Grafana Alloy (OTTL).

**Spec:** `docs/superpowers/specs/2026-12-15-pulse-mcp-oauth-design.md`

**Requisito previo:** plan `2026-12-15-pulse-login-web-por-usuario.md` terminado (reutiliza su banco `tests/e2e/`).

## Global Constraints

- Sin dependencias nuevas en la imagen: solo biblioteca estándar de Python.
- Vigencias: código de autorización 300 s (un solo uso), token de acceso 3600 s, token de renovación 2 592 000 s (30 días), renovado en cada uso.
- Firma HMAC-SHA256 con `PULSE_SECRETO_OAUTH`; si no se define, el entrypoint genera 32 bytes aleatorios en `/data/pulse-oauth/secreto` (permisos 600, dueño `telemetry`) y lo reutiliza.
- Comprobación de usuario activo en Grafana en cada verificación, con caché de 60 s.
- Bloqueo: 5 fallos en 900 s por login o por IP → 900 s de espera. Mensaje de error genérico.
- Sin `PULSE_URL_PUBLICA`, `pulse-oauth` no arranca y `/mcp` funciona exactamente como hoy.
- Sin `PULSE_PROXY_CONFIABLE`, no hay límites por IP (ni nginx `limit_req` ni bloqueo por IP); solo por login.
- `X-Grafana-Service-Account-Token` o `Authorization: Bearer glsa_…` en `/mcp` → camino actual, sin OAuth.
- nginx siempre sobrescribe `X-WEBAUTH-USER` y `X-WEBAUTH-ROLE` hacia mcp-grafana y borra `Cookie`; en el camino OAuth borra también `Authorization`.
- Rutas en la raíz: `/authorize`, `/token`, `/register`, `/.well-known/oauth-protected-resource[/mcp]`, `/.well-known/oauth-authorization-server[/mcp]`; interna `/oauth/verificar`.
- Redirecciones permitidas: la lista `REDIRECCIONES_PERMITIDAS`, `HOSTS_LOCALES` y `ESQUEMAS_PROHIBIDOS` de `GALILEO-servicios_python/galileo/galileo_mcp/oauth.py`, copiadas tal cual; extra por instalación en `PULSE_OAUTH_REDIRECCIONES` (separadas por comas).
- Nunca registrar contraseñas, códigos ni tokens.
- Ficheros existentes UTF-8 + CRLF; nuevos UTF-8, CRLF, sin BOM. Comentarios y textos de usuario en español.

## Review Focus

- Cliente que ignora los metadatos y llama directamente a `/authorize`, `/token`, `/register` en la raíz → deben funcionar igual. → test en Task 4.
- Login escrito como email en vez de login → el token lleva el `login` que devuelve Grafana, y la llamada MCP va como ese login. → test en Task 3.
- Reinicio de `pulse-oauth` con tokens emitidos → los tokens de acceso y renovación siguen valiendo (solo se pierden códigos en curso). → test en Task 4.
- Petición a `/mcp` con Bearer de otro servidor o basura → 401 con `error="invalid_token"`, nunca 500 ni paso a mcp-grafana. → test en Task 5.
- Grafana caído mientras se verifica → 503 (no 200 por caché vencida, no 500, y no 401 para que el cliente no tire sus credenciales). → test en Task 3.

---

### Task 1: Tokens, PKCE y renovaciones gastadas

**Files:**
- Create: `configs/mcp-oauth/pulse_oauth/__init__.py` (vacío)
- Create: `configs/mcp-oauth/pulse_oauth/tokens.py`
- Test: `tests/mcp_oauth/test_tokens.py` (añade `configs/mcp-oauth` a `sys.path`, como `tests/oracle`)

**Interfaces:**
- Produces:
  - `SEGUNDOS_CODIGO = 300`, `SEGUNDOS_ACCESO = 3600`, `SEGUNDOS_RENOVACION = 30 * 86400`
  - `emitir(secreto: bytes, login: str, tipo: str, client_id: str, segundos: int, ahora: float | None = None) -> str` — `tipo` ∈ `{"acceso", "renovacion"}`; formato `b64url(json).b64url(hmac)` con claves `sub`, `typ`, `cid`, `exp`, `jti` (16 bytes aleatorios en hex).
  - `verificar(secreto: bytes, token: str, tipo: str, ahora: float | None = None) -> dict | None` — `None` si firma mala, tipo distinto, caducado o malformado; nunca lanza.
  - `pkce_valido(verifier: str, challenge: str) -> bool` — solo S256.
  - `class RenovacionesGastadas` con `gastar(jti: str, caduca: float, ahora: float | None = None) -> bool` (`False` si ya estaba gastado; purga los caducados).

- [ ] **Step 1: Tests**
  - `test_ida_y_vuelta`: `verificar(s, emitir(s, "uxiop", "acceso", "c1", 3600, ahora=1000), "acceso", ahora=1001)["sub"] == "uxiop"`
  - `test_caducado`: mismo token con `ahora=4601` → `None`
  - `test_tipo_cruzado`: token `"renovacion"` verificado como `"acceso"` → `None`
  - `test_firma_manipulada`: cambiar un carácter del payload → `None`; otro secreto → `None`
  - `test_basura`: `verificar(s, "x", "acceso")`, `""`, `"a.b.c"` → `None`
  - `test_pkce`: verifier RFC 7636 apéndice B `dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk` con challenge `E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM` → `True`; otro verifier → `False`
  - `test_renovacion_un_solo_uso`: `gastar("j1", 2000, ahora=1000)` → `True`, de nuevo → `False`; `gastar("j1", 2000, ahora=2001)` tras purga → `True`
- [ ] **Step 2:** `python -m pytest tests/mcp_oauth/test_tokens.py -q` → falla (módulo no existe).
- [ ] **Step 3:** Implementar `tokens.py` con las firmas anteriores. Comparaciones con `hmac.compare_digest`.
- [ ] **Step 4:** `python -m pytest tests/mcp_oauth/test_tokens.py -q` → todo pasa.
- [ ] **Step 5:** `git add configs/mcp-oauth tests/mcp_oauth && git commit -m "feat(mcp-oauth): tokens firmados, PKCE y renovaciones de un solo uso"`

### Task 2: Clientes y redirecciones (registro dinámico sin estado)

**Files:**
- Create: `configs/mcp-oauth/pulse_oauth/clientes.py`
- Test: `tests/mcp_oauth/test_clientes.py`

**Interfaces:**
- Consumes: nada de Task 1 salvo el estilo `b64url`.
- Produces (portado de `galileo_mcp/oauth.py`; mismos nombres y comportamiento salvo lo indicado):
  - `REDIRECCIONES_PERMITIDAS`, `HOSTS_LOCALES`, `ESQUEMAS_PROHIBIDOS` (copiados tal cual)
  - `redireccion_permitida(uri: str, extra: tuple[str, ...] = ()) -> bool`
  - `registrar(secreto: bytes, datos: dict, extra: tuple[str, ...] = ()) -> tuple[int, dict]` — `(201, respuesta RFC 7591)` o `(400, {"error": "invalid_redirect_uri" | "invalid_client_metadata", ...})`. `grant_types` de la respuesta: `["authorization_code", "refresh_token"]`. Si `token_endpoint_auth_method` es `client_secret_post`/`client_secret_basic`, incluye `client_secret`.
  - `leer_cliente(secreto: bytes, client_id: str | None) -> dict | None`
  - `secreto_cliente(secreto: bytes, client_id: str) -> str`
  - `credenciales_cliente(authorization: str | None, formulario: dict) -> tuple[str | None, str | None, str]` — `(client_id, client_secret, metodo)`
  - `cliente_autenticado(secreto: bytes, cliente: dict, client_id: str, client_secret: str | None, metodo: str) -> bool`
- [ ] **Step 1: Tests** — portar los casos de `galileo_mcp/tests/test_oauth.py` que cubren estas funciones (redirecciones exactas, comodín `/*`, localhost con cualquier puerto, esquemas prohibidos, `client_id` manipulado → `None`, cliente confidencial con secreto bueno/malo), más `test_grant_types_incluye_refresh`.
- [ ] **Step 2:** `python -m pytest tests/mcp_oauth/test_clientes.py -q` → falla.
- [ ] **Step 3:** Portar el código de GAL_MCP sin FastAPI.
- [ ] **Step 4:** pytest → pasa.
- [ ] **Step 5:** `git commit -m "feat(mcp-oauth): registro dinámico y redirecciones permitidas (portado de GAL_MCP)"`

### Task 3: Grafana y bloqueos

**Files:**
- Create: `configs/mcp-oauth/pulse_oauth/grafana.py`
- Create: `configs/mcp-oauth/pulse_oauth/bloqueos.py`
- Test: `tests/mcp_oauth/test_grafana.py`, `tests/mcp_oauth/test_bloqueos.py`

**Interfaces:**
- Produces:
  - `class Grafana(url: str, admin_usuario: str, admin_password: str, abrir: Callable = urllib.request.urlopen, reloj: Callable[[], float] = time.time)`
    - `validar_password(usuario: str, password: str) -> str | None` — `GET {url}/api/user` con Basic del usuario; devuelve el campo `login` si 200, `None` si 401/otro/error de red.
    - `usuario_activo(login: str) -> bool` — `GET {url}/api/users/lookup?loginOrEmail=<login>` con Basic de admin; `True` solo si 200 y `isDisabled` falso. Caché de 60 s por login, también para el resultado negativo; error de red → `False` sin cachear.
  - `class Bloqueos(max_fallos: int = 5, ventana: int = 900, espera: int = 900)`: `bloqueado(clave: str, ahora: float | None = None) -> bool`, `fallo(clave: str, ahora: float | None = None) -> None`, `acierto(clave: str) -> None`.
- [ ] **Step 1: Tests** (con un `abrir` falso que devuelve respuestas preparadas)
  - `test_password_ok_devuelve_login_de_grafana`: usuario `uxio@edisa.com` → Grafana responde `{"login":"uxiop"}` → `"uxiop"`
  - `test_password_mala` (401) y `test_grafana_caido` (excepción `URLError`) → `None`
  - `test_activo`, `test_desactivado` (`isDisabled: true`) → `False`, `test_no_existe` (404) → `False`
  - `test_cache_60s`: dos llamadas en 59 s → una petición; a los 61 s → dos
  - `test_grafana_caido_en_verificacion`: `URLError` → `False` y la siguiente llamada vuelve a preguntar
  - `test_bloqueo`: 5 `fallo` en 900 s → `bloqueado`; a los 900 s de espera → libre; `acierto` limpia
- [ ] **Step 2:** pytest → falla.
- [ ] **Step 3:** Implementar.
- [ ] **Step 4:** pytest → pasa.
- [ ] **Step 5:** `git commit -m "feat(mcp-oauth): validación contra Grafana y bloqueo por intentos"`

### Task 4: Servidor HTTP

**Files:**
- Create: `configs/mcp-oauth/pulse_oauth/servidor.py`
- Create: `configs/mcp-oauth/pulse_oauth/formulario.html` (login en español, marca de Pulse, sin JavaScript)
- Create: `configs/mcp-oauth/pulse_oauth/__main__.py`
- Test: `tests/mcp_oauth/test_servidor.py`

**Interfaces:**
- Consumes: Tasks 1–3.
- Produces:
  - `@dataclass(frozen=True) class Config: url_publica: str; secreto: bytes; redirecciones_extra: tuple[str, ...]; ip_confiable: bool`
  - `crear_servidor(config: Config, grafana: Grafana, direccion: tuple[str, int] = ("127.0.0.1", 8687)) -> ThreadingHTTPServer`
  - `/oauth/verificar`: lee `Authorization: Bearer`; 200 con cabecera `X-Pulse-Usuario: <login>` si `verificar(..., "acceso")` y `grafana.usuario_activo(login)`; 401 vacío en otro caso.
  - IP de origen: `X-Real-IP` si `ip_confiable`, si no no se usa para bloqueos.
  - `__main__.py`: lee `PULSE_URL_PUBLICA` (obligatoria; sin ella sale con código 0 y un aviso), `PULSE_SECRETO_OAUTH` o el fichero `/data/pulse-oauth/secreto`, `PULSE_OAUTH_REDIRECCIONES`, `PULSE_PROXY_CONFIABLE` (no vacía → `ip_confiable=True`), `GRAFANA_ADMIN_USER`, `GRAFANA_ADMIN_PASSWORD`; Grafana en `http://127.0.0.1:3000`.
- [ ] **Step 1: Tests** (servidor real en un puerto libre de `127.0.0.1`, Grafana falso)
  - `test_metadatos`: `/.well-known/oauth-authorization-server` → `issuer == url_publica`, `code_challenge_methods_supported == ["S256"]`, `grant_types_supported == ["authorization_code", "refresh_token"]`; `/.well-known/oauth-protected-resource/mcp` → `resource == url_publica + "/mcp"`
  - `test_flujo_completo`: `/register` → `GET /authorize` (200, formulario) → `POST /authorize` con usuario/clave buenos → 302 a `redirect_uri` con `code` y el `state` del cliente → `POST /token` con `code_verifier` → `access_token`, `refresh_token`, `token_type == "Bearer"`, `expires_in == 3600` → `/oauth/verificar` → 200 y `X-Pulse-Usuario: uxiop`
  - `test_codigo_un_solo_uso`, `test_pkce_malo` → `invalid_grant`
  - `test_renovacion_rota`: `refresh_token` → tokens nuevos; el viejo otra vez → `invalid_grant`
  - `test_reinicio_conserva_tokens`: emitir, parar el servidor, crear otro con la misma `Config` → `/oauth/verificar` 200 y renovación válida
  - `test_redirect_no_permitida` (`https://evil.example/cb`) → 400 sin redirigir
  - `test_csrf`: `POST /authorize` sin el campo firmado o con él manipulado → 400
  - `test_password_mala_generica` y `test_bloqueo_por_login`: 5 fallos → la sexta con clave buena también falla con el mismo mensaje genérico
  - `test_usuario_borrado`: `usuario_activo` falso → `/oauth/verificar` 401
  - `test_email_como_usuario`: login con `uxio@edisa.com` → `X-Pulse-Usuario: uxiop`
  - `test_rutas_raiz_sin_metadatos`: `/register`, `/authorize`, `/token` responden sin haber pedido antes los `.well-known`
  - `test_log_sin_secretos`: capturar el log del flujo completo; no contiene la contraseña, el `code`, ni ningún token
- [ ] **Step 2:** pytest → falla.
- [ ] **Step 3:** Implementar. El formulario lleva un campo oculto firmado (HMAC) con los parámetros de `/authorize` y caducidad de 1800 s; es la protección anti-CSRF y la forma de no guardar estado entre GET y POST.
- [ ] **Step 4:** `python -m pytest tests/mcp_oauth -q` → todo pasa.
- [ ] **Step 5:** `git commit -m "feat(mcp-oauth): servidor de autorización OAuth 2.1 sobre usuarios de Grafana"`

### Task 5: Integración en el contenedor

**Files:**
- Modify: `Dockerfile` (copiar `configs/mcp-oauth/pulse_oauth` a `/opt/pulse-oauth/pulse_oauth`, quitar `\r`)
- Modify: `supervisord.conf` (programa `pulse-oauth`: `python3 -m pulse_oauth`, `directory=/opt/pulse-oauth`, `user=telemetry`, `autostart=%(ENV_PULSE_OAUTH_ACTIVO)s`; en `grafana-mcp` añadir `--user-identity-headers X-WEBAUTH-USER` y `GRAFANA_FORWARD_HEADERS="X-WEBAUTH-USER"` en `environment`)
- Modify: `entrypoint.sh` (secreto en `/data/pulse-oauth/secreto`; `PULSE_OAUTH_ACTIVO=true|false` según `PULSE_URL_PUBLICA`; bloque nginx de rutas OAuth y `/mcp`; `real_ip_from`/`limit_req` solo con `PULSE_PROXY_CONFIABLE`)
- Modify: `tests/e2e/Dockerfile.e2e` (copiar también `configs/mcp-oauth`)
- Create: `tests/e2e/mcp_oauth.sh`

**Interfaces:**
- Consumes: `pulse_oauth` (Task 4), banco e2e del plan de login web.
- Produces: nginx `location = /mcp` con dos caminos: `X-Grafana-Service-Account-Token` o `Bearer glsa_` → camino actual (location interna `/_mcp_sa`); en otro caso `auth_request /oauth/verificar`, `auth_request_set $pulse_usuario $upstream_http_x_pulse_usuario`, `X-WEBAUTH-USER $pulse_usuario`. El 401 se responde desde nginx con `WWW-Authenticate: Bearer resource_metadata="<PULSE_URL_PUBLICA>/.well-known/oauth-protected-resource/mcp"` y `, error="invalid_token"` cuando llegó `Authorization`.
- [ ] **Step 1: Tests** en `mcp_oauth.sh` (contenedor arrancado con `-e PULSE_URL_PUBLICA=http://localhost:18080`, cliente OAuth hecho con curl):
  - `prueba_sin_credencial_401_con_challenge`
  - `prueba_bearer_basura_invalid_token`
  - `prueba_flujo_oauth_y_llamada_mcp`: flujo completo; `initialize` + `tools/call` de `search_dashboards` con el Bearer → respuesta correcta; `docker exec pulse-e2e grep 'grafana_user.*uxiop' /var/log/supervisor/grafana-mcp.err` encuentra la llamada
  - `prueba_cabecera_falsa`: Bearer válido de `uxiop` + `X-WEBAUTH-USER: admin` → el log de mcp-grafana muestra `uxiop`
  - `prueba_token_cuenta_servicio`: cuenta de servicio Viewer creada por la API; `X-Grafana-Service-Account-Token` → funciona; `Authorization: Bearer glsa_…` → funciona
  - `prueba_usuario_borrado`: borrar `uxiop` → a los 61 s, `/mcp` con su Bearer → 401, y `GET /api/users/lookup?loginOrEmail=uxiop` sigue dando 404 (no se ha recreado)
  - `prueba_sin_url_publica`: contenedor sin `PULSE_URL_PUBLICA` → `/authorize` 404 y token de cuenta de servicio funciona
- [ ] **Step 2:** `bash tests/e2e/arrancar.sh -e PULSE_URL_PUBLICA=http://localhost:18080 && bash tests/e2e/mcp_oauth.sh` → fallan.
- [ ] **Step 3:** Implementar los cambios de Dockerfile, supervisord y entrypoint.
- [ ] **Step 4:** Repetir → todas `OK`; `bash tests/e2e/login_web.sh` sigue todo `OK`; `docker exec pulse-e2e nginx -t` → ok.
- [ ] **Step 5:** `git commit -m "feat(mcp-oauth): pulse-oauth en el contenedor y /mcp protegido con OAuth"`

### Task 6: Credenciales fuera de logs y trazas, y documentación

**Files:**
- Modify: `configs/alloy/config.alloy` (`otelcol.processor.transform "sin_credenciales"` entre el receptor OTLP y sus salidas de logs y trazas; `stage.replace` en `loki.process "extract_app_service"` y `"extract_req_service"`)
- Modify: `README.md` (apartado MCP: OAuth para clientes, alta de usuarios en Grafana, variables `PULSE_URL_PUBLICA`, `PULSE_SECRETO_OAUTH`, `PULSE_OAUTH_REDIRECCIONES`, `PULSE_PROXY_CONFIABLE`, rutas que debe publicar el proxy externo y las que nunca, revocación, y paso de puesta en marcha: esperar la retención o purgar Loki antes de dar acceso a un cliente)
- Modify: `tests/e2e/mcp_oauth.sh`

**Interfaces:**
- Patrones de enmascarado (los mismos en OTTL y en `stage.replace`):
  - `(?i)\b(Basic|Bearer)\s+[A-Za-z0-9+/=._~-]{8,}` → `$1 ***`
  - `glsa_[A-Za-z0-9_]+` → `glsa_***`
  - En OTTL: cuerpo del log, atributos de log y atributos de span (`replace_all_patterns` sobre valores).
- [ ] **Step 1: Test** `prueba_enmascarado`: enviar por OTLP HTTP (`POST :4318/v1/logs` y `/v1/traces`) un log con cuerpo `<valor>Basic U1REX1RFU1Q6eHh4eHh4</valor>` y un span con atributo `http.request.header.authorization = "Bearer abcdefghijkl"`; consultar Loki y Tempo dentro del contenedor → aparecen `Basic ***` y `Bearer ***`, nunca los valores originales.
- [ ] **Step 2:** Ejecutar → falla.
- [ ] **Step 3:** Implementar en `config.alloy` y redactar el README.
- [ ] **Step 4:** `docker exec pulse-e2e alloy fmt /etc/alloy/config.alloy` sin errores; `mcp_oauth.sh` y `login_web.sh` todo `OK`; `python -m pytest tests -q` pasa.
- [ ] **Step 5:** `git commit -m "feat(mcp-oauth): credenciales enmascaradas en logs y trazas, y documentación"`

### Task 7: Prueba manual con clientes reales

**Files:** ninguno.

- [ ] **Step 1:** Pedir al usuario un Pulse publicado por HTTPS (Sistemas) con `PULSE_URL_PUBLICA` y `PULSE_PROXY_CONFIABLE` configurados, y un usuario de Grafana de prueba.
- [ ] **Step 2:** Conectar desde claude.ai, ChatGPT y Copilot Studio; en cada uno, preguntar «¿qué servicios tienen errores en la última hora?».
  Expected: login con el formulario de Pulse, respuesta con datos, y la llamada en el log de mcp-grafana con el usuario de prueba.
- [ ] **Step 3:** Anotar el resultado en la PR.
