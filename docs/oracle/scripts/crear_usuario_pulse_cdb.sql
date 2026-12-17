-- =============================================================================
-- Libra Pulse - Usuario común de monitorización del CDB (entornos compartidos)
-- =============================================================================
-- OPCIONAL. Solo para entornos con varios PDB en el mismo CDB. Permite a Pulse
-- leer UNA vez por CDB los datos de la instancia (SO, CPU, procesos, arranque)
-- y el alert.log del CDB, que incluye los errores de instancia (archiver, FRA,
-- procesos de fondo) que desde un PDB no se ven, y los mensajes de cada PDB.
--
-- Ejecutar como SYS conectado a CDB$ROOT (SHOW CON_NAME debe devolver CDB$ROOT):
--
--   sqlplus / as sysdba @crear_usuario_pulse_cdb.sql
--
-- Qué crea:
--   - Usuario común (nombre con prefijo C##), por defecto C##PULSE_MON.
--     Oracle obliga a crearlo en todos los contenedores (CONTAINER=ALL), pero
--     CREATE SESSION y las lecturas se conceden solo en CDB$ROOT: no puede
--     entrar en ningún PDB ni leer sus datos de aplicación.
--   - Perfil común C##PULSE_MON_PERFIL sin caducidad de contraseña.
--   - CONTAINER_DATA=ALL: imprescindible para que, desde CDB$ROOT, las vistas
--     V$ devuelvan también las filas de los PDB (sin él, V$DIAG_ALERT_EXT solo
--     trae los mensajes del root). Da visibilidad de datos de sistema de todos
--     los PDB (procesos, alert.log), nunca de sus tablas.
-- Ninguna vista requiere Oracle Diagnostics Pack.
-- En cada PDB a vigilar sigue haciendo falta el usuario local de
-- crear_usuario_pulse.sql.
-- La contraseña no puede contener comillas dobles.
-- Se detiene en el primer error (p. ej. si el usuario ya existe).
-- =============================================================================

SET VERIFY OFF
ACCEPT v_usuario  CHAR DEFAULT 'C##PULSE_MON' PROMPT 'Usuario común de monitorización [C##PULSE_MON]: '
ACCEPT v_password CHAR PROMPT 'Contraseña: ' HIDE

WHENEVER SQLERROR EXIT SQL.SQLCODE

-- Debe ejecutarse en la raíz del CDB
DECLARE
  v_contenedor VARCHAR2(128) := SYS_CONTEXT('USERENV', 'CON_NAME');
BEGIN
  IF v_contenedor <> 'CDB$ROOT' THEN
    raise_application_error(-20001, 'Ejecutar en CDB$ROOT; conectado a ' || v_contenedor);
  END IF;
END;
/

-- Perfil común sin caducidad de contraseña (DDL fija, sin valores del usuario)
DECLARE
  v_existe NUMBER;
BEGIN
  SELECT COUNT(*)
    INTO v_existe
    FROM dba_profiles p
   WHERE p.profile = 'C##PULSE_MON_PERFIL';
  IF v_existe = 0 THEN
    EXECUTE IMMEDIATE 'CREATE PROFILE c##pulse_mon_perfil LIMIT PASSWORD_LIFE_TIME UNLIMITED CONTAINER=ALL';
  END IF;
END;
/

CREATE USER &v_usuario IDENTIFIED BY "&v_password" PROFILE c##pulse_mon_perfil CONTAINER=ALL;
GRANT CREATE SESSION TO &v_usuario CONTAINER=CURRENT;

-- Vistas de instancia usadas por las métricas de grupo "instancia"
GRANT SELECT ON sys.v_$instance  TO &v_usuario CONTAINER=CURRENT;
GRANT SELECT ON sys.v_$process   TO &v_usuario CONTAINER=CURRENT;
GRANT SELECT ON sys.v_$parameter TO &v_usuario CONTAINER=CURRENT;
GRANT SELECT ON sys.v_$osstat    TO &v_usuario CONTAINER=CURRENT;
GRANT SELECT ON sys.v_$sgainfo   TO &v_usuario CONTAINER=CURRENT;
GRANT SELECT ON sys.v_$pgastat   TO &v_usuario CONTAINER=CURRENT;
GRANT SELECT ON sys.v_$latch     TO &v_usuario CONTAINER=CURRENT;

-- Alert.log del CDB (texto completo hacia Loki)
GRANT SELECT ON sys.v_$diag_alert_ext TO &v_usuario CONTAINER=CURRENT;

-- Ver desde CDB$ROOT las filas de todos los contenedores
ALTER USER &v_usuario SET CONTAINER_DATA=ALL CONTAINER=CURRENT;

-- Comprobación: 8 vistas concedidas
SELECT COUNT(*) vistas_concedidas
  FROM dba_tab_privs p
 WHERE p.grantee = UPPER('&v_usuario')
   AND p.privilege = 'SELECT';

-- Verificación opcional, conectado como el usuario nuevo: debe haber filas del
-- root (CON_ID 1) y de los PDB.
--   SELECT con_id, COUNT(*) FROM v$diag_alert_ext GROUP BY con_id ORDER BY con_id;

WHENEVER SQLERROR CONTINUE
UNDEFINE v_usuario
UNDEFINE v_password
