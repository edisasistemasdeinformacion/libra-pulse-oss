# Tests del contenedor de Pulse y /check de GALUPDATE — plan de implementación

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Batería de tests (estáticos + contenedor arrancado) y endpoint `/check` que GALUPDATE usa para saber si un Pulse está vivo.

**Architecture:** Tests en pytest. Los estáticos leen ficheros del repo y corren en el `pytest tests -q` que ya existe en `release.yml`. Los del contenedor arrancan la capa e2e con `tests/e2e/arrancar.sh` y hablan con ella por `docker exec` y por HTTP en `localhost:18080`; solo corren con `PULSE_CONTENEDOR=1`. `/check` es una función njs que genera `entrypoint.sh`, como ya hace con `auth_token.js`.

**Tech Stack:** pytest, requests, PyYAML, Docker, nginx + njs (`ngx.fetch`), GitHub Actions, hadolint.

**Spec:** `docs/superpowers/specs/2026-12-15-pulse-tests-contenedor-design.md`

## Global Constraints

- Comentarios, mensajes y nombres de tests en español.
- No cambiar la codificación ni los finales de línea de ficheros existentes; `entrypoint.sh` y `supervisord.conf` se normalizan con `sed 's/\r//'` en la imagen, pero se editan conservando lo que tengan.
- `/check`: `GET`/`HEAD` sin autenticación → **204** sin cuerpo si están listos grafana, loki, prometheus, tempo y alloy; si no, **503** con `Content-Type: application/xml` y `<error><mensaje>No responde: <nombres></mensaje></error>`, nombres en el orden grafana, loki, prometheus, tempo, alloy separados por `, `.
- Endpoints internos: grafana `http://127.0.0.1:3000/api/health`, loki `http://127.0.0.1:3100/ready`, prometheus `http://127.0.0.1:9090/-/ready`, tempo `http://127.0.0.1:3200/ready`, alloy `http://127.0.0.1:12345/-/ready`; listo = 200.
- GALUPDATE espera 10 s (`PK_ERP_GALILEO`): `/check` debe responder en menos de 5 s en cualquier caso.
- `/check` no comprueba ni el exporter de Oracle ni el MCP.
- `dockerfiles_version.xml`: `check="true"`, se publica en la misma release que `/check`.
- Tests del contenedor: solo con `PULSE_CONTENEDOR=1`; sin ella, skip. En CI la variable va puesta.
- Contenedor de pruebas: nombre `pulse-e2e`, puerto host `18080`, admin `admin` / `e2e-Admin-1`, `GRAFANA_HMAC_SECRET=e2e-hmac` (los de `arrancar.sh`).
- Sin `Co-Authored-By` ni firmas en commits.

## Review Focus

1. Un servicio interno que acepta la conexión pero no contesta (colgado) → `/check` responde 503 nombrándolo en menos de 5 s. Test: `test_check_servicio_colgado_responde_a_tiempo` (Task 4).
2. `/check` con cabecera `X-WEBAUTH-USER: admin` o cookies → misma respuesta (204) y nunca un 302 a `/login`. Test: `test_check_ignora_credenciales` (Task 4).
3. `HEAD /check` → 204 sin cuerpo. Test: `test_check_head` (Task 4).
4. `/check?parametros=x` (GALUPDATE añade query a otros servicios) → se ignora, 204. Test: `test_check_ignora_query` (Task 4).
5. `POST /check` → 405, para que nadie lo confunda con un endpoint de escritura. Test: `test_check_post_405` (Task 4).

---

### Task 1: Tests estáticos y `check="true"`

**Files:**
- Create: `tests/estaticos/test_configs.py`
- Modify: `dockerfiles_version.xml` (atributo `check` del `<servicio>`)

**Interfaces:**
- Produces: nada que usen otras tareas.

- [ ] **Step 1: Escribir los tests**

`RAIZ` como en `tests/wiki/test_wiki.py`. Tests:

```python
def test_yaml_de_configs_parsean():          # todos los .yaml/.yml bajo configs/ con yaml.safe_load sin excepción
def test_json_de_dashboards_parsean_con_uid_y_title():  # configs/grafana/provisioning/dashboards*/**/*.json: dict con "uid" y "title" no vacíos
def test_uids_de_dashboards_unicos():         # assert not duplicados, mensaje con el uid repetido y sus ficheros
def test_ficheros_del_catalogo_existen():     # cada <archivo> de dockerfiles_version.xml:
    # carpeta_interna /etc/grafana/provisioning/<X>/ -> configs/grafana/provisioning/<X>/<nombre>
    # carpeta_interna /etc/oracle-exporter/          -> configs/oracle/<nombre>
def test_catalogo_tiene_check_activado():     # ElementTree: servicio.get("check") == "true"
def test_dockerfile_y_e2e_copian_lo_mismo():
    # set de rutas que casan r"/tmp/libra_pulse/((?:configs/[^\s\\]+)|supervisord\.conf|entrypoint\.sh)"
    # en Dockerfile, excluyendo las que empiezan por configs/grafana/assets/,
    # == el mismo set en tests/e2e/Dockerfile.e2e (normalizando "/." y "/" final)
```

- [ ] **Step 2: Ejecutar y ver que falla solo `test_catalogo_tiene_check_activado`**

Run: `python -m pytest tests/estaticos -q`
Expected: 1 failed (`check` es `"false"`). Si falla otro, es un problema real del repo: arreglarlo o informar antes de seguir.

- [ ] **Step 3: Cambiar `check="false"` → `check="true"` en `dockerfiles_version.xml`**

Edición mínima de ese atributo, sin tocar codificación ni finales de línea. Comprobar que `release.yml` (paso "Actualizar dockerfiles_version.xml con metadatos del release") no reescribe `check`.

- [ ] **Step 4: Ejecutar**

Run: `python -m pytest tests -q`
Expected: todo PASS (incluidos `tests/oracle` y `tests/wiki`).

- [ ] **Step 5: Commit**

```bash
git add tests/estaticos dockerfiles_version.xml
git commit -m "test: tests estáticos de configs y check activado en el catálogo"
```

### Task 2: Base de los tests del contenedor, arranque y salud

**Files:**
- Create: `tests/contenedor/conftest.py`, `tests/contenedor/requirements.txt` (`pytest`, `requests`, `pyyaml`), `tests/contenedor/test_arranque.py`

**Interfaces:**
- Produces (en `conftest.py`):
  - `BASE = "http://localhost:18080"`, `CONTENEDOR = "pulse-e2e"`, `ADMIN = ("admin", "e2e-Admin-1")`, `HMAC_SECRET = "e2e-hmac"`, `IMAGEN = "libra-pulse:e2e"`.
  - Fixture de sesión `pulse` (autouse en el directorio): ejecuta `bash tests/e2e/arrancar.sh`, falla si sale ≠ 0; al terminar, `docker rm -f pulse-e2e`.
  - `docker_exec(*cmd: str, check: bool = True) -> subprocess.CompletedProcess` (texto).
  - `codigo_interno(url: str) -> int`: `curl -s -o /dev/null -w %{http_code}` dentro del contenedor; 0 si no conecta.
  - `esperar(condicion: Callable[[], bool], segundos: int, mensaje: str) -> None`: sondea cada 2 s; `pytest.fail(mensaje)` al agotar.
  - `esperar_salud() -> None`: `esperar` a que grafana `/api/health` dé 200 (180 s).
  - `api_admin(metodo: str, ruta: str, json: dict | None = None) -> requests.Response`: contra `http://127.0.0.1:3000` vía `docker exec curl -u admin:...`, devolviendo cuerpo y código (o un objeto equivalente con `.status_code` y `.json()`).
- `pytest_collection_modifyitems`: si `PULSE_CONTENEDOR != "1"`, marca todo `tests/contenedor` como skip con motivo "Tests del contenedor: exporta PULSE_CONTENEDOR=1".

- [ ] **Step 1: Escribir `test_arranque.py`**

```python
@pytest.mark.parametrize("quitar,poner", [
    ("GRAFANA_ADMIN_USER", {}),
    ("GRAFANA_HMAC_SECRET", {}),
    (None, {"GRAFANA_ADMIN_PASSWORD": "admin"}),
])
def test_entrypoint_rechaza_configuracion_invalida(quitar, poner):
    # docker run --rm libra-pulse:e2e con las tres variables de arrancar.sh, quitando/cambiando una
    # assert returncode != 0 y "[entrypoint] ERROR" in stderr+stdout

def test_programas_de_supervisor_running():
    # supervisorctl status: cada línea con estado RUNNING (oracle-exporter incluido: en espera es RUNNING)

PROGRAMAS_TELEMETRY = ["loki", "prometheus", "tempo", "grafana", "alloy", "grafana-mcp", "oracle-exporter"]
@pytest.mark.parametrize("programa", PROGRAMAS_TELEMETRY)
def test_programa_corre_como_telemetry(programa):
    # pid = supervisorctl pid <programa>; stat -c %U /proc/<pid> == "telemetry"   (sin ps: la imagen no trae procps)

@pytest.mark.parametrize("servicio,url", SERVICIOS_INTERNOS)   # la tabla de Global Constraints
def test_servicio_listo(servicio, url):
    # esperar(codigo_interno(url) == 200, 120 s)

def test_nginx_responde():
    # requests.get(BASE + "/login") -> 200
```

`SERVICIOS_INTERNOS` vive en `conftest.py` (lista de tuplas en el orden de Global Constraints); la reutiliza Task 4.

- [ ] **Step 2: Ejecutar sin la variable**

Run: `python -m pytest tests -q`
Expected: los de `tests/contenedor` salen como skipped; nada intenta arrancar Docker.

- [ ] **Step 3: Ejecutar con la variable**

Run: `PULSE_CONTENEDOR=1 python -m pytest tests/contenedor/test_arranque.py -v`
Expected: PASS (la primera vez construye la imagen base: varios minutos).

- [ ] **Step 4: Commit**

```bash
git add tests/contenedor
git commit -m "test: base de tests del contenedor (arranque, supervisor, usuarios y salud)"
```

### Task 3: Provisioning, ingesta OTLP, MCP y Oracle sin configurar

**Files:**
- Create: `tests/contenedor/test_servicios.py`

**Interfaces:**
- Consumes: `docker_exec`, `api_admin`, `esperar`, `esperar_salud`, `BASE` de Task 2.

- [ ] **Step 1: Escribir los tests**

```python
@pytest.mark.parametrize("uid", ["prometheus", "loki", "tempo"])
def test_datasource_en_verde(uid):
    # api_admin GET /api/datasources/uid/<uid>/health -> 200 y json()["status"] == "OK"

def test_dashboards_de_configs_cargados():
    # uids leídos de configs/grafana/provisioning/dashboards*/**/*.json
    # cada uno: api_admin GET /api/dashboards/uid/<uid> -> 200 (esperar 60 s: la recarga de provisioning es diferida)

def test_reglas_de_alerta_cargadas():
    # uids de configs/grafana/provisioning/alerting/*.yaml (yaml.safe_load; groups[].rules[].uid)
    # ⊆ uids de api_admin GET /api/v1/provisioning/alert-rules

def test_marca_de_pulse_en_login():
    # requests.get(BASE + "/login").text: el contenido de <title> contiene "Libra Pulse"

def test_traza_otlp_llega_a_tempo():
    # trace_id = uuid4().hex (32 hex), span_id = 16 hex, service.name "pulse-e2e"
    # docker exec curl POST http://127.0.0.1:4318/v1/traces (JSON OTLP)
    # esperar(codigo_interno("http://127.0.0.1:3200/api/traces/<trace_id>") == 200, 90 s)

def test_log_otlp_llega_a_loki():
    # marca = "pulse-e2e-" + uuid4().hex; POST http://127.0.0.1:4318/v1/logs con body marca, service.name "pulse-e2e"
    # esperar a que GET http://127.0.0.1:3100/loki/api/v1/query_range con
    # query {service_name="pulse-e2e"} |= "<marca>" devuelva algún resultado (90 s)
    # Si Alloy lo encamina por la rama Galileo (config.alloy, otelcol.exporter.loki), usar el selector que esa rama ponga.

def test_mcp_sin_token_401():
    # requests.post(BASE + "/mcp", json={"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}) -> 401

def test_oracle_sin_configurar_en_espera():
    # /var/log/supervisor/oracle-exporter.log contiene "Sin bases de datos configuradas"
    # /var/log/supervisor/oracle-exporter.err vacío o inexistente
```

- [ ] **Step 2: Ejecutar**

Run: `PULSE_CONTENEDOR=1 python -m pytest tests/contenedor/test_servicios.py -v`
Expected: PASS. Si alguno falla, es un fallo real de Pulse: informar antes de tocar código de producción.

- [ ] **Step 3: Commit**

```bash
git add tests/contenedor/test_servicios.py
git commit -m "test: provisioning, ingesta OTLP, MCP y Oracle en el contenedor"
```

### Task 4: Endpoint `/check`

**Files:**
- Create: `tests/contenedor/test_check.py`
- Modify: `entrypoint.sh` (generar `/etc/nginx/njs/check.js`; `js_import` y `location = /check` en `grafana.conf`; `chown` final)

**Interfaces:**
- Consumes: `SERVICIOS_INTERNOS`, `docker_exec`, `esperar`, `BASE` de Task 2.
- Produces: `GET|HEAD /check` según Global Constraints.

- [ ] **Step 1: Verificar el njs de la imagen**

Run: `docker run --rm --entrypoint sh libra-pulse:base-e2e -c "dpkg -s libnginx-mod-http-js | grep -i version"`
Expected: versión de njs ≥ 0.5.0 (trae `ngx.fetch`). Si es menor: parar y pasar a la alternativa B de la spec (script Python en supervisor, `127.0.0.1:8687`, nginx con `proxy_pass`), con el mismo contrato y los mismos tests.

- [ ] **Step 2: Escribir `test_check.py`**

```python
def esperar_check_204(): ...   # helper: esperar(requests.get(BASE+"/check").status_code == 204, 180 s)

def test_check_todo_listo_204():            # 204, cuerpo vacío, sin Set-Cookie, allow_redirects=False
def test_check_head():                      # requests.head -> 204, cuerpo vacío
def test_check_ignora_query():              # GET /check?parametros=x -> 204
def test_check_ignora_credenciales():       # con X-WEBAUTH-USER: admin y Cookie: libra_pulse_session=x -> 204, nunca 302
def test_check_post_405():                  # requests.post -> 405
def test_check_servicio_parado():
    # supervisorctl stop tempo; GET /check -> 503, Content-Type empieza por application/xml,
    # ET.fromstring(cuerpo).findtext("mensaje") == "No responde: tempo"
    # finally: supervisorctl start tempo; esperar_check_204()
def test_check_varios_parados_en_orden():
    # stop loki y alloy -> mensaje == "No responde: loki, alloy"; finally start ambos y esperar_check_204()
def test_check_servicio_colgado_responde_a_tiempo():
    # kill -STOP <pid de prometheus>; t0; GET /check (timeout=10) -> 503, mensaje contiene "prometheus",
    # time.monotonic()-t0 < 5; finally kill -CONT y esperar_check_204()
```

- [ ] **Step 3: Ejecutar y ver que fallan**

Run: `PULSE_CONTENEDOR=1 python -m pytest tests/contenedor/test_check.py -v`
Expected: FAIL (hoy `/check` da 302 a `/login`).

- [ ] **Step 4: Implementar en `entrypoint.sh`**

- Heredoc `cat > /etc/nginx/njs/check.js << 'EOF'` (comillas: sin expansión del shell) con `async function check(r)` exportada como `export default { check }`:
  - método distinto de `GET`/`HEAD` → `r.return(405)`.
  - `Promise.allSettled` de `ngx.fetch(url)` sobre la lista de Global Constraints (misma lista y orden, nombre + URL); no listo = rechazo o `status != 200`.
  - Todos listos → `r.return(204)`. Si no → `r.headersOut['Content-Type'] = 'application/xml'` y `r.return(503, '<error><mensaje>No responde: ' + nombres.join(', ') + '</mensaje></error>')`.
- En `grafana.conf`: `js_import check from /etc/nginx/njs/check.js;` junto al `js_import` existente, y antes de `location /`:

  ```nginx
  # Check de GALUPDATE (PK_DOCKERS.check_servicio): sin autenticación.
  location = /check {
      js_fetch_timeout 3s;
      js_content check.check;
  }
  ```

- Añadir `/etc/nginx/njs/check.js` al `chown -R telemetry:telemetry` final.

- [ ] **Step 5: Ejecutar**

Run: `PULSE_CONTENEDOR=1 python -m pytest tests/contenedor -v`
Expected: todo PASS (arrancar.sh reconstruye la capa e2e con el `entrypoint.sh` nuevo).

- [ ] **Step 6: Commit**

```bash
git add entrypoint.sh tests/contenedor/test_check.py
git commit -m "feat: endpoint /check para el check de servicio de GALUPDATE"
```

### Task 5: Login web en pytest

**Files:**
- Create: `tests/contenedor/test_login_web.py`
- Delete: `tests/e2e/login_web.sh`

**Interfaces:**
- Consumes: `api_admin`, `esperar_salud`, `docker_exec`, `BASE`, `ADMIN`, `HMAC_SECRET` de Task 2.
- Helpers locales: `crear_usuario(login, password, rol)`, `token_hmac() -> str` (HMAC-SHA256 hex de `str(int(time.time()) // 60)` con `HMAC_SECRET`), `sesion_uxiop() -> requests.Session`, `sesion_libra() -> requests.Session` (GET `/?token=...`).

- [ ] **Step 1: Pasar las 14 pruebas, una función por cada `prueba_*` de `login_web.sh`, con las mismas aserciones**

`test_login_navega_como_su_usuario`, `test_viewer_no_edita`, `test_galupdate_es_admin`, `test_galupdate_sin_cookie_propia_no_entra`, `test_dos_cookies_gana_libra`, `test_cabecera_falsa_ignorada`, `test_public_y_avatar`, `test_live_ws`, `test_api_sin_cookie`, `test_cabecera_falsa_en_login`, `test_cabecera_falsa_en_user`, `test_logout`, `test_sesiones_admin_revocadas_al_arrancar`, `test_usuario_borrado`.

Las dependencias de orden del script se eliminan: cada test crea su propia sesión (`sesion_libra()` donde el script reutilizaba `libra.jar`). `test_sesiones_admin_revocadas_al_arrancar` reinicia el contenedor y termina con `esperar_salud()`; `test_usuario_borrado` usa un usuario propio (`borrame`) en vez de `uxiop`. `test_live_ws` puede seguir usando `curl` del host con `--max-time 3` si `requests` no permite leer el 101.

- [ ] **Step 2: Ejecutar**

Run: `PULSE_CONTENEDOR=1 python -m pytest tests/contenedor/test_login_web.py -v`
Expected: 14 PASS.

- [ ] **Step 3: Borrar `tests/e2e/login_web.sh` y buscar referencias**

Run: `git grep -n login_web.sh`
Expected: sin resultados fuera de `docs/superpowers/` (actualizar las que haya).

- [ ] **Step 4: Commit**

```bash
git add -A tests/contenedor/test_login_web.py tests/e2e/login_web.sh
git commit -m "test: pruebas de login web pasadas a pytest"
```

### Task 6: CI

**Files:**
- Modify: `.github/workflows/release.yml`
- Create (solo si hace falta): `.hadolint.yaml`

- [ ] **Step 1: Job `upload`**

En el paso "Tests del generador de configuración Oracle": renombrarlo a "Tests (unitarios y estáticos)" e instalar `pytest pyyaml`. Añadir después un paso de hadolint (`hadolint/hadolint-action@v3.1.0`) para `Dockerfile` y otro para `tests/e2e/Dockerfile.e2e`, con `failure-threshold: error`. Si alguna regla hay que ignorarla, va en `.hadolint.yaml` con un comentario del motivo.

- [ ] **Step 2: Job nuevo `contenedor`**

- `name: Tests del contenedor (PR a master)`, `if: github.event_name == 'pull_request' && github.base_ref == 'master'`, `runs-on: ubuntu-latest`, `timeout-minutes: 60`, `permissions: contents: read`.
- Pasos: checkout; "Liberar espacio en disco" copiado del job `publish-image`; `pip install -r tests/contenedor/requirements.txt`; `PULSE_CONTENEDOR=1 python -m pytest tests/contenedor -q -rs`; si falla, `docker logs --tail 200 pulse-e2e` y `docker exec pulse-e2e tail -n 50 /var/log/supervisor/*.err` (`if: failure()`).
- Que el job falle si hay algún skip: `pytest ... -rs | tee salida.txt` con `set -o pipefail` y `! grep -qi "skipped" salida.txt`.

- [ ] **Step 3: Validar sintaxis**

Run: `python -c "import yaml,sys; yaml.safe_load(open('.github/workflows/release.yml', encoding='utf-8'))"` y, si está disponible, `actionlint`.
Expected: sin errores.

- [ ] **Step 4: Commit**

```bash
git add .github/workflows/release.yml .hadolint.yaml
git commit -m "ci: tests estáticos y hadolint en cada PR; tests del contenedor en PR a master"
```

### Task 7: Documentación

**Files:**
- Modify: `README.md`, `wiki/01-inicio.md` y los dashboards que genera (`configs/grafana/provisioning/dashboards-ayuda/`)

- [ ] **Step 1: README**

Sección "Tests": `python -m pytest tests -q` (rápidos) y `PULSE_CONTENEDOR=1 python -m pytest tests/contenedor -q` (contenedor; requiere Docker y bash; `E2E_REBUILD_BASE=1` reconstruye la base). Requisitos: `pip install -r tests/contenedor/requirements.txt`.

- [ ] **Step 2: Wiki**

En `wiki/01-inicio.md`, sección corta "Comprobación desde GALUPDATE": el botón de check llama a `/check`; `CHECKOK` = los cinco servicios responden; `CHECKERR` con "No responde: …" = esos servicios están caídos o arrancando (esperar un par de minutos tras arrancar; si sigue, reiniciar el contenedor y revisar sus logs). Regenerar con `python tools/generar_wiki.py`.

- [ ] **Step 3: Ejecutar**

Run: `python -m pytest tests -q`
Expected: PASS (`tests/wiki` comprueba que los dashboards de ayuda están al día).

- [ ] **Step 4: Commit**

```bash
git add README.md wiki/01-inicio.md configs/grafana/provisioning/dashboards-ayuda
git commit -m "docs: cómo ejecutar los tests y check de GALUPDATE en la wiki"
```
