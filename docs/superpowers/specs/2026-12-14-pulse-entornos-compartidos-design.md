# Pulse en entornos compartidos (varios PDB por CDB)

Fecha: 14-12-2026. Estado: pendiente de aprobar.

## 1. Intención

Instalar un único Pulse que vigile un entorno compartido de LIBRA: varios PDB
dentro de uno o varios CDB (DESA, DEMOS, PLUG&GO…). El número de PDB varía por
entorno (3, 5, 10, 30…), así que **todo se decide en `oracle-databases.yaml`,
sin tocar código por instalación**. Primer destino: el CDB `CDB` de
`srvoracle19c-1` (Oracle 19c), con `DESA_LATEST` entre sus PDB.

## 2. Objetivos, no objetivos y anti-objetivos

**Objetivos**
- N PDB por Pulse, en uno o varios CDB.
- Las métricas de instancia (SO, CPU, límites, arranque) se leen **una vez por
  CDB**, no una vez por PDB.
- Las alertas de instancia saltan una vez por CDB.
- Errores de instancia del `alert.log` del CDB (archiver, FRA, procesos de
  fondo) visibles cuando haya usuario `C##`.
- Compatibilidad total: una instalación actual (una BD, sin marcas nuevas)
  funciona igual que hoy sin cambiar su fichero.

**No objetivos**
- Una sola conexión `C##` que lea todos los PDB con vistas `CDB_*` (descartado,
  ver apartado 4).
- Filtrar el `alert.log` del CDB por PDB (el exporter no exporta `CON_ID`).
- Instrumentación PL/SQL (fase 2, issue #17).

**Anti-objetivos (sería un fracaso aunque funcione)**
- Exigir `C##` para que Pulse funcione.
- Que un PDB mal configurado impida vigilar los demás.
- Duplicar mensajes del `alert.log` en Loki.

## 3. Restricciones

- Exporter oficial `oracledb_exporter` 2.x, un solo proceso para todas las BD.
  - Cada `[[metric]]` admite `databases = ["a", "b"]`: solo se ejecuta en esas
    conexiones; sin el campo, en todas; con `[]`, en ninguna.
  - Cada BD admite `labels:` propios. Si una BD define un label, el exporter lo
    añade a las métricas de todas (vacío donde no se define).
  - El `alert.log` es global (`log.disable`): no se puede activar por BD. Con
    `perDatabaseFiles: true` escribe `alert-<nombre>.log` por conexión.
- El catálogo `oracle-metrics.toml` es fijo en la imagen; los nombres de
  conexión los pone cada instalación.
- Sin Diagnostics Pack. `C##` opcional.
- El entrypoint no puede romper el arranque del resto de Pulse (bloque Oracle
  opcional, `set -e`).

## 4. Enfoques considerados

| Enfoque | Qué supone | Decisión |
|---|---|---|
| **A. Cada entrada declara su tipo y su CDB** | Pulse genera el catálogo por conexión: métricas de PDB en los PDB, de instancia en el `C##` (o en un PDB por CDB si no hay `C##`). Label `cdb`. | **Elegido** por el usuario: escala, `C##` opcional, sin duplicados. |
| B. Dejarlo como está y deduplicar en paneles | Todas las métricas en todos los PDB; `max by` en paneles y alertas. | Descartado: N lecturas iguales de instancia y sin `alert.log` del CDB. |
| C. Una conexión `C##` con `CDB_*` y `CON_ID` | Reescribir todo el catálogo. | Descartado: consultas caras sobre todos los PDB y obliga a `C##`. |

## 5. Diseño

### 5.1 `oracle-databases.yaml`

Dos claves nuevas por entrada, ambas opcionales:

```yaml
databases:
  desa_latest:
    username: PULSE_MON
    password: ${PULSE_DESA_LATEST}
    url: srvoracle19c-1:1521/DESA_LATEST
    cdb: cdb1                # CDB al que pertenece (nombre libre)
    codigo_instalacion_erp: "110001:90527"   # MENU_PARAM.CODIGO_INSTALACION_ERP
  demo_x:
    username: PULSE_MON
    password: ${PULSE_DEMO_X}
    url: srvoracle19c-1:1521/DEMO_X
    cdb: cdb1
  cdb1:
    username: C##PULSE_MON
    password: ${PULSE_CDB1}
    url: srvoracle19c-1:1521/CDB
    tipo: cdb                # conexión a CDB$ROOT
    cdb: cdb1
```

- `cdb`: agrupa PDB del mismo CDB. Sin `cdb` la entrada es independiente
  (como hoy: BD no CDB o un PDB solo).
- `tipo`: `pdb` (por defecto) o `cdb`. Como mucho un `tipo: cdb` por cada
  valor de `cdb`.
- Las claves `cdb` y `tipo` las consume el entrypoint: **no llegan al
  exporter**. `cdb` se traduce a `labels: { cdb: <valor> }`.
- `codigo_instalacion_erp`: el valor de `MENU_PARAM.CODIGO_INSTALACION_ERP`
  de ese PDB, copiado a mano. Opcional; sin él el label va vacío. No aplica a
  `tipo: cdb`.
- Las tres claves (`cdb`, `tipo`, `codigo_instalacion_erp`) se traducen a
  `labels:` del exporter. `codigo_instalacion_erp` se publica como
  `libra_codigo_instalacion`, el mismo nombre de label que ya llevan en Loki los
  logs OTLP de libra7 (`libra.codigo_instalacion` en `loki-config.yaml`), para
  filtrar métricas de Oracle y logs de una instalación con el mismo valor.
- Descartado: que Pulse lea `MENU_PARAM` por su cuenta (exige permiso sobre un
  esquema que cambia por instalación y obliga a cruzar series en cada panel).
- Una contraseña por variable de entorno (`${VAR}`), como hoy.

### 5.2 Reparto de métricas

Métricas de **instancia**: `instancia`, `so`, `so_tiempo` y los procesos de
`limites`. Métricas de **PDB**: el resto (`sysstat`, `esperas`, `sesiones*`,
`bloqueo*`, `sesion_bd`, `sql_texto`, `top_sql`, `tablespace`, `invalidos*`,
`jobs_fallidos*`, `sesion_cerrada`, `segmento`) y las sesiones de `limites`.

`limites` se parte en dos `[[metric]]` con el mismo `context` (mismos nombres
de serie que hoy): procesos (instancia) y sesiones (PDB). Medido en la BD
local (14-12-2026): desde un PDB, `V$PROCESS` devuelve todos los procesos de la
instancia (151 frente a 154 desde root), mientras que `V$SESSION` solo trae las
del PDB más las de fondo, y `sessions` se puede fijar por PDB
(`ISPDB_MODIFIABLE = TRUE`). Así cada PDB sigue vigilando su propio límite de
sesiones y el de procesos se vigila una vez por CDB.

| Entrada | Ejecuta |
|---|---|
| Sin `cdb` | Todo (como hoy) |
| `tipo: cdb` | Solo instancia |
| PDB de un CDB **con** entrada `tipo: cdb` | Solo PDB |
| PDB de un CDB **sin** entrada `tipo: cdb` | Solo PDB, salvo el primero de ese CDB (orden del fichero), que además ejecuta instancia |

El entrypoint calcula las dos listas (`instancia` y `pdb`) y genera
`/run/oracle-exporter/oracle-metrics.toml` añadiendo `databases = [...]` a cada
`[[metric]]` según su grupo. El grupo de cada métrica se marca en el TOML fijo
con un comentario reconocible (p. ej. `# grupo: instancia`) justo antes del
`[[metric]]`; sin marca, la métrica es de PDB. Si una lista queda vacía se
escribe `databases = []` (desactivada).

Si nada usa `cdb`/`tipo`, el TOML generado es idéntico al fijo (sin
`databases`) y el comportamiento es el de hoy.

### 5.3 `alert.log`

- El exporter sigue escribiendo `alert-<nombre>.log` por conexión (no se puede
  evitar por BD).
- Si un CDB tiene entrada `tipo: cdb`, su fichero ya contiene los mensajes de
  todos sus PDB. Para no duplicar, **Alloy no lee** los ficheros de los PDB de
  ese CDB: el entrypoint genera la lista de ficheros a leer (como hoy genera
  `oracle-targets.json`) y Alloy la usa en `local.file_match`.
- Sin `tipo: cdb`, se leen los ficheros de cada PDB, como hoy.
- Loki recibe además el label `cdb` (se añade en Alloy desde la misma lista).
- Consecuencia aceptada: con `C##`, los mensajes del `alert.log` se filtran por
  CDB, no por PDB.

### 5.4 Usuario `C##PULSE_MON`

Script nuevo `docs/oracle/scripts/crear_usuario_pulse_cdb.sql` (Windows-1252,
CRLF, sin BOM), a ejecutar como SYS en `CDB$ROOT`:

- `CREATE USER C##PULSE_MON … CONTAINER=ALL` (un usuario `C##` no admite
  `CONTAINER=CURRENT`: ORA-65094).
- `GRANT CREATE SESSION` y `SELECT` sobre `V_$INSTANCE`, `V_$PROCESS`,
  `V_$PARAMETER`, `V_$OSSTAT`, `V_$DIAG_ALERT_EXT`, todos `CONTAINER=CURRENT`
  (solo en root: el usuario existe en los PDB pero no puede entrar en ellos).
- `ALTER USER C##PULSE_MON SET CONTAINER_DATA=ALL CONTAINER=CURRENT`. **Es
  imprescindible**: sin él, desde root `V$DIAG_ALERT_EXT` solo devuelve los
  mensajes del root (medido en local: 4012 filas de `CON_ID` 1; con él, además
  las de cada PDB y de la instancia), y no tendría sentido dejar de leer los
  ficheros de los PDB (5.3).

Solo lectura, sin Diagnostics Pack. El DBA debe aceptar que el usuario común
existe en todos los PDB y ve datos de sistema de todos ellos.

El CI (`release.yml`) sube hoy solo `oracle-databases.yaml` a
`assets/oracle/`: se añade la subida de `crear_usuario_pulse.sql` y del nuevo
script (cierra la Revisión 10).

### 5.5 Grafana

- **Toda serie lleva `cdb` con valor**: el entrypoint pone `labels: { cdb:
  <nombre de la entrada> }` a las entradas sin `cdb`. Así los paneles nunca
  tienen que distinguir instalaciones con y sin `cdb`, ni mixtas.
- Variable `cdb` nueva en los dashboards de Oracle; `database` pasa a
  depender de ella y se saca de una métrica de PDB (p. ej.
  `oracledb_sysstat_valor`), así que la conexión `C##` no aparece en el
  desplegable de BD.
- Variable *Instalación* (`libra_codigo_instalacion`) en los dashboards de
  Oracle, que filtra `database`. Distinguir pruebas de producción se hace por
  ese código; no hay clave `entorno` (decisión del usuario).
- Paneles de instancia (arranque, CPU del SO, procesos): filtran por
  `cdb=~"$cdb"`, no por `database`. Paneles de PDB: como hoy.
- Alertas (`oracle-alertas.yaml`): la de procesos agrupa `max by (cdb)`; la
  de sesiones sigue `max by (database)`.
- Paneles de `alert.log`: filtro por `cdb` además de `database`.

### 5.6 Carga

Con 30 PDB: ~60 conexiones (2 por PDB) y el catálogo de PDB cada 15 s en cada
uno. No se cambian intervalos en esta entrega; se añade al apartado 12 de
`docs/oracle/metricas-oracle-pulse.md` cómo medirlo y queda como riesgo
documentado. `maxOpenConns`/`maxIdleConns` siguen siendo configurables por
entrada.

## 6. Errores y validación (entrypoint)

- `tipo` con valor distinto de `pdb`/`cdb`, dos `tipo: cdb` con el mismo `cdb`,
  o `tipo: cdb` sin `cdb`: aviso en el log del contenedor y Oracle desactivado
  (como hoy con `CAMBIAR`). El resto de Pulse arranca.
- Un PDB que no conecta no afecta a los demás (comportamiento actual del
  exporter: `oracledb_up{database=…} 0`).

## 7. Pruebas

En la BD local (playground 26ai), que ya tiene dos PDB abiertos (`LIBRA` y
`REPOSITORIO`):
1. Fichero actual sin claves nuevas: mismas series que hoy.
2. Dos PDB con `cdb` y sin `tipo: cdb`: las métricas de instancia salen una
   sola vez (del primero); las de PDB, de los dos.
3. Igual con `tipo: cdb`: instancia solo desde la conexión `C##`; Loki recibe
   el `alert.log` del CDB y no los de los PDB.
4. Paneles y alertas de instancia: una serie por CDB.
5. Fichero con `tipo` inválido: Oracle desactivado, resto de Pulse en marcha.

## 8. Decidido por el constructor (marcado como propuesta)

- Nombres de claves `cdb` y `tipo`, y la marca `# grupo: instancia` en el TOML.
- Generar TOML y lista de ficheros en el entrypoint con `python3` sin
  librerías externas (está en la imagen como dependencia de `supervisor`, sin
  PyYAML): el YAML del cliente es plano y se lee línea a línea.
- La marca `# grupo: instancia` se pone por `context`, no por la posición de
  los comentarios actuales del TOML (algunos están delante de la métrica
  equivocada).
- "Primer PDB del CDB" como lector de instancia cuando no hay `C##`.
