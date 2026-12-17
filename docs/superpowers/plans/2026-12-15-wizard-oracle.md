# Wizard de configuración de BD Oracle — Plan de implementación

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Sustituir el archivo `oracle-databases.yaml` de GALUPDATE por una pantalla en Pulse (`/config/oracle/`) que da de alta, prueba y aplica las BD Oracle sin reiniciar el contenedor.

**Architecture:** Un servicio Python (biblioteca estándar `http.server`) en `127.0.0.1:9180`, arrancado por supervisord como root, sirve la página y una API JSON detrás de nginx. Guarda en `/data/oracle-exporter/oracle-databases.yaml` (mismo formato de hoy), reutiliza `generar_config_oracle.py` para generar la config del exporter y reinicia solo `oracle-exporter`. Un fichero bandera hace que nginx redirija `/` al wizard mientras no haya configuración.

**Tech Stack:** Python 3 (Ubuntu 24.04), `python-oracledb` en modo thick con el Instant Client de la imagen, nginx + njs, supervisord, API HTTP de Grafana, pytest.

**Spec:** `docs/superpowers/specs/2026-12-15-wizard-oracle-design.md`

## Global Constraints

- Ficheros existentes: conservar codificación y finales de línea (CRLF en `entrypoint.sh`, `Dockerfile`, `supervisord.conf`, `README.md`, `.py` de `configs/oracle`). Comprobar con `file` antes y después.
- Ficheros nuevos de texto: UTF-8 sin BOM, CRLF (el Dockerfile ya quita `\r` de `/opt/oracle-exporter/*.py|*.sh|*.yaml|*.toml`; añadir lo que haga falta para los ficheros nuevos que no encajen en esos patrones, p. ej. `*.html`).
- Comentarios y textos de la página en español.
- Fuente de configuración: `/data/oracle-exporter/oracle-databases.yaml`, permisos 600, propietario `telemetry`.
- Servicio solo en `127.0.0.1:9180`. Ruta pública: `/config/oracle/`.
- La contraseña nunca vuelve al navegador.
- Valores del YAML siempre entre comillas dobles, escapando `\` y `"`; `$` literal → `$$`; prohibidos los saltos de línea.
- Nombre de BD: `^[a-z0-9_]+$`, único. `url`: `^[^\s:/]+:\d+/\S+$`.
- Entrada nueva: `queryTimeout: 5`, `maxOpenConns: 2`, `maxIdleConns: 2`, `connMaxLifetime: 24h`.
- Claves desconocidas y contraseñas `${VAR}` de un fichero existente se conservan.
- Dashboard de inicio: solo se toca si la preferencia de la org está vacía o es `oracle-resumen` / `galileo-overview`. Con BD → `oracle-resumen`; sin BD → `galileo-overview`.
- Ningún fallo del wizard impide arrancar el resto de Pulse.
- Commits sin `Co-Authored-By` ni marcas de generación. No hacer push sin que el usuario lo pida.
- Tests: `python -m pytest tests/oracle -q` desde la raíz del repo.

## Review Focus

- Guardar con un YAML que `generar_config_oracle.py` rechaza (p. ej. dos `tipo: cdb` en el mismo `cdb`): el fichero anterior queda intacto y el exporter sigue con la config anterior. Test en Task 2.
- Editar una BD dejando la contraseña vacía conserva la guardada, también si era `${VAR}`. Test en Task 1.
- Contraseña con `#`, `"`, `\`, `$` y `:` hace ida y vuelta exacta por escribir → leer. Test en Task 1.
- Petición `POST` con `Origin` de otro host: 403 sin cambios. Test en Task 4.
- Quitar la última BD: exporter en espera, targets vacíos, inicio a `galileo-overview`, bandera de wizard NO se vuelve a crear (fue decisión explícita). Test en Task 2.

---

### Task 1: Modelo de la configuración (`config_bd.py`)

**Files:**
- Create: `configs/oracle/config_bd.py`
- Test: `tests/oracle/test_config_bd.py`

**Interfaces:**
- Consumes: `_recorrer(texto)` y `_valor(crudo)` de `generar_config_oracle.py` (import directo; están en el mismo directorio en la imagen).
- Produces:
  - `leer_entradas(texto: str) -> list[dict]` — una dict por BD en orden: `{"nombre": str, "props": dict[str, str]}` con todas las propiedades tal como están (valor ya desentrecomillado).
  - `escribir_yaml(entradas: list[dict]) -> str` — `databases:` + entradas con sangría 2/4, todos los valores entre comillas dobles, LF.
  - `validar_entradas(entradas: list[dict]) -> list[str]` — mensajes de error en español; vacía = válida. Incluye las reglas de Global Constraints y, además, llama a `generar_config_oracle.validar(leer_bases(escribir_yaml(entradas)))`.
  - `fusionar(existentes: list[dict], recibidas: list[dict]) -> list[dict]` — `recibidas` viene del navegador (`nombre`, `url`, `username`, `password`, `cdb`, `tipo`, `codigo_instalacion_erp`, y `nombre_original` si se renombra). Contraseña vacía → la de la existente; props no editables de la existente se conservan; entradas nuevas llevan los valores por defecto.
  - `para_navegador(entradas: list[dict]) -> list[dict]` — sin `password`; añade `password_variable: "${VAR}"` si la contraseña es una variable, y `tiene_password: bool`.
  - `codigo_desde_docker_name(nombre: str | None) -> str` — `"110001_90647_libra_pulse"` → `"110001:90647"`; si no casa `^(\d+)_(\d+)_`, `""`.
  - Constantes `CLAVES_FORMULARIO = ("url", "username", "password", "cdb", "tipo", "codigo_instalacion_erp")`, `POR_DEFECTO = {"queryTimeout": "5", "maxOpenConns": "2", "maxIdleConns": "2", "connMaxLifetime": "24h"}`.

- [ ] **Step 1: Write the failing tests**

```python
def test_ida_y_vuelta_password_rara():
    e = [{"nombre": "libra", "props": {"username": "PULSE_MON", "password": 'a#b"c\\d$e:f',
          "url": "h:1521/S", **POR_DEFECTO}}]
    assert leer_entradas(escribir_yaml(e))[0]["props"]["password"] == 'a#b"c\\d$e:f'

def test_dolar_se_escribe_doble():
    assert '"a$$b"' in escribir_yaml([{"nombre": "x", "props": {"password": "a$b"}}])

def test_fusionar_password_vacia_conserva_la_anterior_y_las_variables():
    prev = leer_entradas('databases:\n  libra:\n    password: ${ORA_PWD}\n    queryTimeout: 9\n    url: h:1/S\n')
    nueva = fusionar(prev, [{"nombre": "libra", "url": "h:1/S", "username": "U", "password": ""}])
    assert nueva[0]["props"]["password"] == "${ORA_PWD}"
    assert nueva[0]["props"]["queryTimeout"] == "9"

def test_entrada_nueva_lleva_valores_por_defecto():
    n = fusionar([], [{"nombre": "nueva", "url": "h:1/S", "username": "U", "password": "p"}])
    assert {k: n[0]["props"][k] for k in POR_DEFECTO} == POR_DEFECTO

def test_validar_rechaza_nombre_url_salto_y_dos_raices():
    # nombre "Mal-Nombre", url "sinpuerto", password con "\n", dos tipo: cdb con cdb "c1"
    # -> 4 mensajes, uno por caso

def test_para_navegador_no_devuelve_password():
    # ninguna clave "password" en la salida; tiene_password True; password_variable "${ORA_PWD}" cuando aplica

def test_codigo_desde_docker_name():
    assert codigo_desde_docker_name("110001_90647_libra_pulse") == "110001:90647"
    assert codigo_desde_docker_name("libra_pulse") == ""
    assert codigo_desde_docker_name(None) == ""

def test_lee_el_ejemplo_actual_de_latest():
    # YAML de 9 líneas como el de LATEST (sin comillas, codigo entre comillas): 1 entrada, 9 props, valores exactos
```

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest tests/oracle/test_config_bd.py -q`
Expected: FAIL (`ModuleNotFoundError: config_bd`)

- [ ] **Step 3: Implement `configs/oracle/config_bd.py`** with the interfaces above. `leer_entradas` recorre `_recorrer` y guarda cada `prop` con `_valor`; al leer, `$$` → `$` y se des-escapan `\"` y `\\` solo en valores entre comillas dobles (comprobar que `_valor` no lo hace ya; si no, hacerlo aquí). Orden de props al escribir: `username`, `password`, `url`, `cdb`, `tipo`, `codigo_instalacion_erp`, y luego el resto en su orden original; omitir claves con valor vacío (`cdb`, `tipo`, `codigo_instalacion_erp`).

- [ ] **Step 4: Run to verify they pass** — `python -m pytest tests/oracle -q`, todo en verde (incluidos los 21 tests existentes).

- [ ] **Step 5: Commit** — `git add configs/oracle/config_bd.py tests/oracle/test_config_bd.py && git commit -m "feat(oracle): modelo de la configuración de BD para el wizard"`

---

### Task 2: Aplicar la configuración (`aplicar_config.py`)

**Files:**
- Create: `configs/oracle/aplicar_config.py`
- Test: `tests/oracle/test_aplicar_config.py`

**Interfaces:**
- Consumes: `escribir_yaml`, `validar_entradas` (Task 1); CLI de `generar_config_oracle.py` (`main(argv)`: 0 ok, 2 inválida, 1 E/S).
- Produces:
  - `@dataclass Rutas`: `dbs="/data/oracle-exporter/oracle-databases.yaml"`, `omitido="/data/oracle-exporter/.wizard-omitido"`, `bandera="/run/pulse-config/wizard-pendiente"`, `base="/opt/oracle-exporter/oracle-exporter-base.yaml"`, `toml="/opt/oracle-exporter/oracle-metrics.toml"`, `salida="/run/oracle-exporter"`, `alert="/etc/alloy/oracle-alert-targets.json"`, `targets="/etc/alloy/oracle-targets.json"`.
  - `aplicar(entradas: list[dict], rutas: Rutas, sistema: Sistema) -> dict` — `{"ok": bool, "errores": list[str]}`. Pasos (spec 5.5): validar → escribir temporal + `os.replace` (600) guardando copia del anterior → `generar_config_oracle.main([...])` (si ≠ 0, restaurar el anterior y devolver error) → targets (`[{"targets": ["127.0.0.1:9161"]}]` o `[]`) → `sistema.reiniciar_exporter()` → `sistema.dashboard_inicio(uid)` → borrar `rutas.bandera`. Con 0 entradas: borra el fichero de config y los generados, crea `rutas.omitido`, targets `[]`, reinicia, inicio `galileo-overview`.
  - `omitir(rutas: Rutas) -> None` — crea `rutas.omitido`, borra `rutas.bandera`.
  - `wizard_pendiente(rutas: Rutas) -> bool` — no hay `dbs` (o sin entradas) y no hay `omitido`.
  - `class Sistema` con `reiniciar_exporter()` (`supervisorctl restart oracle-exporter`) y `dashboard_inicio(uid: str)` (GET/PUT `http://127.0.0.1:3000/api/org/preferences` con Basic de `GRAFANA_ADMIN_USER`/`GRAFANA_ADMIN_PASSWORD`; solo cambia si `homeDashboardUID` actual ∈ {"", "oracle-resumen", "galileo-overview"}). Los tests usan un `Sistema` falso que registra llamadas.

- [ ] **Step 1: Write the failing tests** (en `tmp_path`, con `Rutas` apuntando allí y el `base`/`toml` reales de `configs/oracle`):
  - `test_aplicar_genera_config_y_reinicia`: 1 entrada válida → `ok`, existe `salida/config.yaml` con permisos 600 (omitir la comprobación de modo en Windows), targets con 9161, llamadas `["reiniciar", ("inicio", "oracle-resumen")]`, sin bandera.
  - `test_aplicar_invalida_deja_el_anterior`: fichero previo con contenido X; dos entradas `tipo: cdb` mismo `cdb` → `ok False`, fichero sigue siendo X, sin llamadas al sistema.
  - `test_quitar_la_ultima`: previo con 1 entrada; `aplicar([])` → sin `dbs`, crea `omitido` (quitar todas es una decisión explícita: el wizard no vuelve a saltar tras reiniciar), sin bandera, targets `[]`, llamadas `["reiniciar", ("inicio", "galileo-overview")]`, `wizard_pendiente` False.
  - `test_omitir_y_pendiente`: sin nada → `wizard_pendiente` True; tras `omitir` → False.
  - `test_dashboard_inicio_respeta_preferencia_ajena`: `Sistema` con un cliente HTTP falso que devuelve `homeDashboardUID: "otro"` → no hay PUT.

- [ ] **Step 2: Run to verify they fail** — `python -m pytest tests/oracle/test_aplicar_config.py -q` → FAIL (módulo no existe).

- [ ] **Step 3: Implement `configs/oracle/aplicar_config.py`.** `Sistema` recibe en el constructor `ejecutar=subprocess.run` y `http=urllib.request.urlopen` para poder sustituirlos en tests.

- [ ] **Step 4: Run to verify they pass** — `python -m pytest tests/oracle -q` en verde.

- [ ] **Step 5: Commit** — `feat(oracle): aplicar la configuración del wizard sin reiniciar el contenedor`

---

### Task 3: Probar conexión (`probar_conexion.py`)

**Files:**
- Create: `configs/oracle/probar_conexion.py`
- Test: `tests/oracle/test_probar_conexion.py`

**Interfaces:**
- Produces:
  - `VISTAS = (...)` — tupla con los objetos que concede `docs/oracle/scripts/crear_usuario_pulse.sql` (`sys.v_$...`, `sys.dba_...` y demás `GRANT SELECT ON`), en minúsculas.
  - `probar(url: str, usuario: str, password: str, conectar=None, timeout: int = 5) -> dict` — `{"ok": bool, "version": str, "contenedor": str, "faltan": list[str], "error": str}`. Conecta (`oracledb.connect(user, password, dsn=url, tcp_connect_timeout=timeout)`, modo thick con `oracledb.init_oracle_client()` una sola vez si existe `/opt/oracle/instantclient`), lee `version` y `SYS_CONTEXT('USERENV','CON_NAME')`, y por cada vista ejecuta `SELECT 1 FROM <vista> WHERE ROWNUM = 1`; las que dan ORA-00942/ORA-01031 van a `faltan`. `ok` = conectó. El `error` no debe contener la contraseña (sustituirla por `***` si aparece).
  - `expandir_password(valor: str, entorno: dict) -> str | None` — `${VAR}` → `entorno["VAR"]` o `None` si falta; `$$` → `$`.

- [ ] **Step 1: Write the failing tests**
  - `test_vistas_coinciden_con_el_script`: parsear los `GRANT SELECT ON (\S+) TO` del `.sql` (leerlo como `latin-1`) y comparar con `set(VISTAS)`.
  - `test_probar_con_conexion_falsa`: conexión falsa con versión `"19.20.0.0.0"`, contenedor `"DESA_LATEST"` y una vista que lanza error `ORA-00942` → `ok True`, `faltan == [esa vista]`.
  - `test_error_no_filtra_password`: conectar falso que lanza `Exception("ORA-01017 ... secreto")` con password `secreto` → `"secreto" not in r["error"]`.
  - `test_expandir_password`.

- [ ] **Step 2: Run to verify they fail.**
- [ ] **Step 3: Implement.** `import oracledb` dentro de `probar` (los tests pasan `conectar` y no lo necesitan).
- [ ] **Step 4: Run to verify they pass** — `python -m pytest tests/oracle -q`.
- [ ] **Step 5: Commit** — `feat(oracle): probar la conexión y los grants desde el wizard`

---

### Task 4: Servicio HTTP y página (`servicio_config.py`, `wizard-oracle.html`)

**Files:**
- Create: `configs/oracle/servicio_config.py`, `configs/oracle/wizard-oracle.html`
- Test: `tests/oracle/test_servicio_config.py`

**Interfaces:**
- Consumes: Tasks 1–3.
- Produces (rutas bajo `/config/oracle/`, JSON salvo la página):

| Método y ruta | Respuesta |
|---|---|
| `GET /config/oracle/` | `wizard-oracle.html` |
| `GET /config/oracle/api/bd` | `{"bases": para_navegador(...), "codigo_sugerido": codigo_desde_docker_name(DOCKER_NAME), "pendiente": bool}` |
| `POST /config/oracle/api/probar` | cuerpo: una BD del formulario (+ `nombre_original`); si `password` vacía se usa la guardada (expandida). → resultado de `probar` |
| `POST /config/oracle/api/guardar` | cuerpo `{"bases": [...]}` → `fusionar` + `aplicar` → `{"ok", "errores"}` |
| `POST /config/oracle/api/omitir` | `omitir` → `{"ok": true}` |
| `GET /config/oracle/api/estado` | `oracledb_up` por BD desde `http://127.0.0.1:9090/api/v1/query?query=oracledb_up` → `{"<bd>": 0|1}` |

  - `crear_servidor(puerto: int, rutas: Rutas, sistema: Sistema, probar=probar_conexion.probar) -> ThreadingHTTPServer` (enlazado a `127.0.0.1`); `main()` arranca en 9180.
  - Todo `POST` exige `Origin` (o, si falta, `Referer`) con el mismo host que la cabecera `Host`; si no, 403. Cuerpo máximo 64 KB. Un `threading.Lock` serializa `guardar`.

- [ ] **Step 1: Write the failing tests** (servidor en puerto 0 en un hilo, `Rutas` en `tmp_path`, `Sistema` y `probar` falsos):
  - `test_get_bd_no_devuelve_password`
  - `test_guardar_y_releer`
  - `test_post_con_origin_ajeno_403_y_sin_cambios`
  - `test_probar_usa_password_guardada_si_viene_vacia`
  - `test_omitir_quita_pendiente`
- [ ] **Step 2: Run to verify they fail.**
- [ ] **Step 3: Implement `servicio_config.py`.**
- [ ] **Step 4: Implement `wizard-oracle.html`** según el boceto de la spec 5.4 (tabla de BD, formulario de edición, botones *Añadir BD*, *Probar conexión*, *Ahora no*, *Guardar y aplicar*; tras guardar, consultar `api/estado` a los 10 s y pintar ● OK / ● sin conexión). JS sin dependencias, `fetch` con rutas relativas, textos en español, estilo claro y sobrio. Campo contraseña con placeholder "(sin cambios)" cuando `tiene_password`, y texto "variable de entorno ${VAR}" cuando `password_variable`.
- [ ] **Step 5: Run to verify tests pass** — `python -m pytest tests/oracle -q`.
- [ ] **Step 6: Commit** — `feat(oracle): servicio y página del wizard de BD Oracle`

---

### Task 5: Integración en la imagen

**Files:**
- Modify: `Dockerfile` (apt + pip de `oracledb`, copiar los 5 ficheros nuevos a `/opt/oracle-exporter/`, quitar `\r` también de `*.html`)
- Modify: `supervisord.conf` (programa nuevo)
- Modify: `entrypoint.sh` (fuente en `/data`, migración, bandera, nginx)

- [ ] **Step 1: Dockerfile.** Añadir `python3-pip` al `apt-get install` y, en un `RUN` propio, `pip3 install --no-cache-dir --break-system-packages oracledb==<última 3.x estable>` (versión fijada). Copiar `config_bd.py aplicar_config.py probar_conexion.py servicio_config.py wizard-oracle.html` junto a los que ya se copian.
- [ ] **Step 2: supervisord.** Programa `[program:pulse-config]`: `command=python3 /opt/oracle-exporter/servicio_config.py`, `user=root`, `autorestart=true`, `priority=30`, `environment=LD_LIBRARY_PATH="/opt/oracle/instantclient",ORACLE_HOME="/opt/oracle/instantclient",NLS_LANG="AMERICAN_AMERICA.AL32UTF8"`, logs en `/var/log/supervisor/pulse-config.{log,err}` con `5MB`. Comentario en español explicando por qué corre como root (reinicia `oracle-exporter` por el socket de supervisord).
- [ ] **Step 3: entrypoint — origen y migración.** `ORA_DBS=/data/oracle-exporter/oracle-databases.yaml`; antes de generar: si existe `/etc/oracle-exporter/oracle-databases.yaml`, es fichero, no tiene `CAMBIAR` fuera de comentarios y no existe `$ORA_DBS` → `install -m 600 -o telemetry -g telemetry` a `$ORA_DBS` y `echo "[entrypoint] Configuración Oracle migrada a $ORA_DBS"`. El resto del bloque usa `$ORA_DBS`. Mantener que nada de esto aborte el script.
- [ ] **Step 4: entrypoint — bandera.** `mkdir -p /run/pulse-config && chmod 755 /run/pulse-config`; si `python3 -c` con `aplicar_config.wizard_pendiente(Rutas())` es True → `touch /run/pulse-config/wizard-pendiente`, si no, borrarla.
- [ ] **Step 5: entrypoint — nginx.** En el `server` generado:
  - `location /config/` con el mismo `if ($allow = "0") { return 302 .../login; }`, `add_header Set-Cookie $set_auth_cookie;`, `proxy_set_header Host $host;` y `proxy_pass http://127.0.0.1:9180;`.
  - `location = /`: igual que `location /` y, además, redirección al wizard cuando `$allow = 1` y existe la bandera:
    ```nginx
    set $wizard "$allow";
    if (-f /run/pulse-config/wizard-pendiente) { set $wizard "${wizard}1"; }
    if ($wizard = "11") { add_header Set-Cookie $set_auth_cookie always; return 302 $scheme://$http_host/config/oracle/; }
    ```
    (la cookie debe ir en el 302 para que la entrada desde LIBRA con `?token=` no pierda la sesión).
- [ ] **Step 6: Verificar sintaxis.** Construir la imagen local siguiendo el procedimiento ya usado en el repo (configs copiados con `docker create` + `docker cp`, ver memoria del proyecto) y `docker exec <c> nginx -t` → `syntax is ok`; `supervisorctl status pulse-config` → `RUNNING`.
- [ ] **Step 7: Commit** — `feat(oracle): integrar el wizard en la imagen (nginx, supervisord, entrypoint)`

---

### Task 6: Retirar el archivo de GALUPDATE y documentación

**Files:**
- Modify: `dockerfiles_version.xml` (quitar la línea del `<archivo nombre="oracle-databases.yaml" …/>`)
- Modify: `.github/workflows/release.yml` (quitar el paso `S3 | Plantilla Oracle → …`)
- Delete: `configs/oracle/oracle-databases.yaml` (antes, `grep -rn "oracle-databases.yaml"` en tests y scripts: si algo lo usa, moverlo a `tests/oracle/` como fixture)
- Modify: `README.md`, `docs/oracle/metricas-oracle-pulse.md` (sustituir "editar oracle-databases.yaml" por el wizard: primera vez, "Ahora no", volver a abrirlo en `/config/oracle/`, migración automática; las referencias al formato del YAML pasan a describir el fichero en `/data/oracle-exporter/`)
- Modify: `configs/grafana/provisioning/dashboards-oracle/oracle-resumen.json` — enlace "Configurar BD Oracle" → `/config/oracle/` en `links` del dashboard (UTF-8, CRLF, `json.dumps(indent=2, ensure_ascii=False)` + CRLF final, como en cambios anteriores).

- [ ] **Step 1:** Cambios de arriba.
- [ ] **Step 2:** `grep -rn "oracle-databases.yaml" --include=* . | grep -v docs/superpowers` → solo referencias que describen el nuevo fichero en `/data` o la migración.
- [ ] **Step 3:** `python -m pytest tests/oracle -q` en verde; `python -c "import json;json.load(open('configs/grafana/provisioning/dashboards-oracle/oracle-resumen.json',encoding='utf-8'))"`.
- [ ] **Step 4: Commit** — `feat(oracle): retirar oracle-databases.yaml de GALUPDATE; documentar el wizard`

---

### Task 7: Verificación de extremo a extremo (contenedor local + `libraoracledb26ai`)

Sin cambios de código salvo correcciones. Imagen local construida como en Task 5; BD local `LIBRA/LIBRA@localhost:1521/LIBRA` (playground, se puede modificar sin confirmación); usuario de pruebas `PULSE_PRUEBA` creado con `docs/oracle/scripts/crear_usuario_pulse.sql` y borrado al terminar.

- [ ] Primera vez: `curl -i "http://localhost:<p>/?token=<hmac>"` → 302 a `/config/oracle/` con `Set-Cookie`.
- [ ] "Ahora no" → `/` ya no redirige.
- [ ] Alta de la BD local → *Probar* OK sin `faltan`; revocar un grant → *Probar* lo lista.
- [ ] Guardar → en ≤ 30 s `oracledb_up{database="..."} 1` en Prometheus sin reiniciar el contenedor; inicio = `oracle-resumen`.
- [ ] Editar sin contraseña → sigue conectando.
- [ ] Quitar la última BD → exporter "en espera" en su log, inicio `galileo-overview`.
- [ ] `docker restart` → configuración conservada.
- [ ] Migración: arrancar con `/etc/oracle-exporter/oracle-databases.yaml` válido y `/data` vacío → copiado y Oracle activo.
- [ ] Limpieza: contenedor, imagen, usuario `PULSE_PRUEBA`, grants revocados restaurados.
