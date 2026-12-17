# Login web de Pulse: cada usuario navega como él mismo

Fecha: 15-12-2026. Estado: aprobado (diseño corto).

## Intención

Hoy, quien entra en la web de Pulse por `/login` con un usuario de Grafana (p. ej.
`uxiop`) pasa la comprobación de contraseña, pero después nginx sobrescribe la
identidad en cada petición con `X-WEBAUTH-USER: <GRAFANA_ADMIN_USER>`: dentro todos
son el administrador. No se pueden dar permisos distintos por usuario, el registro
de Grafana lo atribuye todo al administrador y la cookie `libra_pulse_auth` es la
misma para todos, así que no se le puede retirar el acceso a uno solo. Es un error.

Arreglarlo es requisito previo del MCP para clientes
(`2026-12-15-pulse-mcp-oauth-design.md`): los usuarios que se creen para un cliente
no deben entrar en la web como administrador.

## Objetivos, no objetivos y anti-objetivos

- **Objetivo**: quien entra por `/login` navega como su usuario de Grafana, con su
  rol, su registro y su cierre de sesión.
- **No objetivo**: cambiar el acceso desde LIBRA. La pestaña de Pulse en GALUPDATE
  (enlace firmado de `PK_GAL_TELEMETRY.GET_URL_PANEL`) solo la ve `USUARIO_SOPORTE`
  y sigue entrando como `GRAFANA_ADMIN_USER`.
- **Anti-objetivos**: romper el enlace de GALUPDATE; degradar la cuenta de
  administrador; que un usuario borrado o desactivado en Grafana siga navegando.

## Opciones

- **Elegida**: dos caminos en nginx. Con el token HMAC de LIBRA (o su cookie), como
  hoy: auth proxy con el administrador. Con sesión propia de Grafana
  (`libra_pulse_session`, tras `/login`): nginx no pone `X-WEBAUTH-USER` y Grafana
  identifica al usuario por su sesión.
- **Descartada**: un usuario aparte (Viewer) para el enlace de LIBRA. Solo entra
  soporte de EDISA por ahí, así que ser administrador es aceptable.
- **Descartada**: configurar `headers = Role:X-WEBAUTH-ROLE` en `[auth.proxy]`.
  Grafana sincronizaría el rol de la cuenta de administrador a Viewer en cada acceso
  desde LIBRA.

## Diseño

1. **Comprobar antes de tocar nada**, en el Pulse de LATEST: con qué usuario y rol
   navega hoy quien entra por `/login`, y con cuál el enlace de GALUPDATE.
2. **`/login`**: deja de conceder `libra_pulse_auth`. Grafana emite su
   `libra_pulse_session` como siempre.
3. **`location /`** y el resto de rutas que hoy ponen `X-WEBAUTH-USER`:
   - con el token HMAC válido o la cookie `libra_pulse_auth` (camino de LIBRA):
     igual que hoy;
   - si no, con cookie `libra_pulse_session`: se pasa a Grafana sin
     `X-WEBAUTH-USER` ni `X-WEBAUTH-ROLE` (vacías, para que no lleguen desde fuera) y
     con la cookie. Si la sesión no vale, Grafana devuelve a `/login`;
   - sin ninguna de las dos: 302 a `/login`, como hoy.
4. **`/logout`**: cierra las dos (Grafana y `libra_pulse_auth`), como hoy.
5. **`/mcp`** no cambia aquí (lo cubre el diseño del MCP).

Que el auth proxy siga activo no es un riesgo en el camino del paso 3: nginx vacía
siempre las cabeceras de identidad y Grafana solo se fía de ellas desde 127.0.0.1.

## Pruebas

- `uxiop` entra por `/login` → Grafana muestra `uxiop` y su rol; un Viewer no puede
  editar.
- `uxiop` desactivado o borrado → su sesión deja de valer.
- Enlace de GALUPDATE → entra como administrador, igual que hoy.
- Cabecera `X-WEBAUTH-USER: admin` enviada por el navegador → ignorada.
- `/logout` → vuelve a `/login` en los dos caminos.

## Lo que queda a quien lo construya

- Cómo se expresa en nginx la elección del camino (`map` sobre `$allow` y la cookie
  de sesión) y qué rutas además de `/` llevan hoy la identidad fija (`/api/`,
  `/public/`, websockets de live…).
- Actualizar el README (apartado de seguridad y altas de usuarios).
