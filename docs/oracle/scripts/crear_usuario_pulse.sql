-- =============================================================================
-- Libra Pulse - Usuario de monitorización de Oracle (mínimo privilegio)
-- =============================================================================
-- Ejecutar como SYS (o un DBA con GRANT OPTION sobre las vistas de SYS)
-- conectado AL PDB DE LIBRA (o a la BD si no es multitenant).
--
--   sqlplus sys@<servicio_pdb> as sysdba @crear_usuario_pulse.sql
--
-- Pide el nombre de usuario, la contraseña y, opcionalmente, el esquema de la
-- aplicación LIBRA (para el histórico de sesiones cerradas, KILL_SESSION_LOG,
-- el informe Statspack de U_BDINFO, PKG_SP_AWR_REPORT, las tablas del motor
-- de alertas, ALRT_*, y las tablas de Galileo y LISA: GALILEO_LOG,
-- LISA_TRANSACTIONS, LISA_FUNCTION_MAPPING y LISA_LOG). Solo concede lectura
-- sobre las vistas que usa Pulse (configs/oracle/oracle-metrics.toml) y, con el
-- esquema, EXECUTE sobre ese paquete (no modifica datos). Ninguna de ellas
-- requiere Oracle Diagnostics Pack.
--
-- Crea (si no existe) el perfil PULSE_MON_PERFIL, sin caducidad de contraseña,
-- para que la monitorización no se caiga sola a los 180 días. El resto de
-- límites (intentos fallidos, etc.) son los de DEFAULT.
-- La contraseña no puede contener comillas dobles.
-- Se detiene en el primer error (p. ej. si el usuario ya existe).
-- =============================================================================

SET VERIFY OFF
ACCEPT v_usuario  CHAR DEFAULT 'PULSE_MON' PROMPT 'Usuario de monitorización [PULSE_MON]: '
ACCEPT v_password CHAR PROMPT 'Contraseña: ' HIDE
ACCEPT v_esquema  CHAR DEFAULT '' PROMPT 'Esquema de LIBRA para KILL_SESSION_LOG, informe Statspack, alertas y Galileo/LISA (vacío = no): '

WHENEVER SQLERROR EXIT SQL.SQLCODE

-- Perfil sin caducidad de contraseña (DDL fija, sin valores del usuario)
DECLARE
  v_existe NUMBER;
BEGIN
  SELECT COUNT(*)
    INTO v_existe
    FROM dba_profiles p
   WHERE p.profile = 'PULSE_MON_PERFIL';
  IF v_existe = 0 THEN
    EXECUTE IMMEDIATE 'CREATE PROFILE pulse_mon_perfil LIMIT PASSWORD_LIFE_TIME UNLIMITED';
  END IF;
END;
/

CREATE USER &v_usuario IDENTIFIED BY "&v_password" PROFILE pulse_mon_perfil;
GRANT CREATE SESSION TO &v_usuario;

-- Vistas dinámicas (V$) usadas por las métricas
GRANT SELECT ON sys.v_$instance          TO &v_usuario;
GRANT SELECT ON sys.v_$sysstat           TO &v_usuario;
GRANT SELECT ON sys.v_$system_wait_class TO &v_usuario;
GRANT SELECT ON sys.v_$event_name        TO &v_usuario;
GRANT SELECT ON sys.v_$session           TO &v_usuario;
GRANT SELECT ON sys.v_$process           TO &v_usuario;
GRANT SELECT ON sys.v_$parameter         TO &v_usuario;
GRANT SELECT ON sys.v_$osstat            TO &v_usuario;
GRANT SELECT ON sys.v_$sgainfo           TO &v_usuario;
GRANT SELECT ON sys.v_$pgastat           TO &v_usuario;
GRANT SELECT ON sys.v_$sqlstats          TO &v_usuario;
GRANT SELECT ON sys.v_$sql               TO &v_usuario;

-- Dashboard Oracle - Statspack: eventos, segmentos, ficheros, latches, undo
-- y library cache
GRANT SELECT ON sys.v_$system_event      TO &v_usuario;
GRANT SELECT ON sys.v_$segstat           TO &v_usuario;
GRANT SELECT ON sys.v_$filestat          TO &v_usuario;
GRANT SELECT ON sys.v_$tempstat          TO &v_usuario;
GRANT SELECT ON sys.v_$datafile          TO &v_usuario;
GRANT SELECT ON sys.v_$tempfile          TO &v_usuario;
GRANT SELECT ON sys.v_$tablespace        TO &v_usuario;
GRANT SELECT ON sys.v_$latch             TO &v_usuario;
GRANT SELECT ON sys.v_$undostat          TO &v_usuario;
GRANT SELECT ON sys.v_$librarycache      TO &v_usuario;

-- Alert.log del propio PDB (texto completo hacia Loki)
GRANT SELECT ON sys.v_$diag_alert_ext    TO &v_usuario;

-- Vistas de diccionario
GRANT SELECT ON sys.dba_tablespace_usage_metrics TO &v_usuario;
GRANT SELECT ON sys.dba_tablespaces              TO &v_usuario;
GRANT SELECT ON sys.dba_temp_free_space          TO &v_usuario;
GRANT SELECT ON sys.dba_objects                  TO &v_usuario;
GRANT SELECT ON sys.dba_segments                 TO &v_usuario;
GRANT SELECT ON sys.dba_scheduler_job_run_details TO &v_usuario;

-- Dashboard Oracle - Alertas LIBRA: jobs del motor de alertas (JOB_ALERTAS,
-- JOB_ALERTA_<n>, JOB_CTRL_ALERTAS). Sin él solo fallan los colectores
-- alrt_motor y alrt_sin_job.
GRANT SELECT ON sys.dba_scheduler_jobs           TO &v_usuario;

-- Nombre de los segmentos LOB (TABLA.COLUMNA en vez de SYS_LOB...$$) en los
-- dashboards de almacenamiento. Sin él solo falla el colector segmento_lob.
GRANT SELECT ON sys.dba_lobs                     TO &v_usuario;

-- Histórico de sesiones cerradas de U_BDBLQ (opcional): lectura de
-- KILL_SESSION_LOG del esquema de LIBRA, si existe, y sinónimo privado con ese
-- nombre. Sin la tabla no se hace nada (como en los bloques de alertas y de
-- Galileo/LISA): con WHENEVER SQLERROR EXIT, un ORA-44002 cortaría el script.
-- Nombres validados con DBMS_ASSERT: no se concatenan valores sin comprobar.
DECLARE
  v_esquema   VARCHAR2(128);
  v_usuario   VARCHAR2(128);
  v_tabla     VARCHAR2(300);
  v_sentencia VARCHAR2(800);
BEGIN
  v_esquema := UPPER(TRIM('&v_esquema'));
  v_usuario := UPPER(TRIM('&v_usuario'));
  IF v_esquema IS NOT NULL THEN
    FOR r_tabla IN (SELECT t.table_name
                      FROM dba_tables t
                     WHERE t.owner = v_esquema
                       AND t.table_name = 'KILL_SESSION_LOG') LOOP
      v_tabla := dbms_assert.enquote_name(str => dbms_assert.schema_name(v_esquema), capitalize => FALSE)
                 || '.'
                 || dbms_assert.enquote_name(str => r_tabla.table_name, capitalize => FALSE);
      v_sentencia := 'GRANT SELECT ON ' || v_tabla || ' TO '
                     || dbms_assert.enquote_name(str => v_usuario, capitalize => FALSE);
      EXECUTE IMMEDIATE v_sentencia;
      v_sentencia := 'CREATE OR REPLACE SYNONYM '
                     || dbms_assert.enquote_name(str => v_usuario, capitalize => FALSE)
                     || '.'
                     || dbms_assert.enquote_name(str => r_tabla.table_name, capitalize => FALSE)
                     || ' FOR ' || v_tabla;
      EXECUTE IMMEDIATE v_sentencia;
    END LOOP;
  END IF;
END;
/

-- Alertas de LIBRA (opcional): lectura de las tablas del motor de alertas
-- (PKALRT) del esquema de LIBRA que existan y sinónimo privado con el mismo
-- nombre, como KILL_SESSION_LOG. Pulse publica el número, el tipo y el nombre
-- de cada alerta (su descripción, recortada a 60 caracteres: es el nombre de un
-- proceso), nunca sus textos ni sus destinatarios. Sin ellas solo fallan los
-- colectores alrt_* y lanzado_alerta.
DECLARE
  v_esquema   VARCHAR2(128);
  v_usuario   VARCHAR2(128);
  v_tabla     VARCHAR2(300);
  v_sentencia VARCHAR2(800);
BEGIN
  v_esquema := UPPER(TRIM('&v_esquema'));
  v_usuario := UPPER(TRIM('&v_usuario'));
  IF v_esquema IS NOT NULL THEN
    FOR r_tabla IN (SELECT t.table_name
                      FROM dba_tables t
                     WHERE t.owner = v_esquema
                       AND t.table_name IN ('ALRT_ALERTAS', 'ALRT_ALERTAS_COLA', 'ALRT_ALERTAS_AUX',
                                            'ALRT_ERRORES_LOG', 'ALRT_JOB')) LOOP
      v_tabla := dbms_assert.enquote_name(str => dbms_assert.schema_name(v_esquema), capitalize => FALSE)
                 || '.'
                 || dbms_assert.enquote_name(str => r_tabla.table_name, capitalize => FALSE);
      v_sentencia := 'GRANT SELECT ON ' || v_tabla || ' TO '
                     || dbms_assert.enquote_name(str => v_usuario, capitalize => FALSE);
      EXECUTE IMMEDIATE v_sentencia;
      v_sentencia := 'CREATE OR REPLACE SYNONYM '
                     || dbms_assert.enquote_name(str => v_usuario, capitalize => FALSE)
                     || '.'
                     || dbms_assert.enquote_name(str => r_tabla.table_name, capitalize => FALSE)
                     || ' FOR ' || v_tabla;
      EXECUTE IMMEDIATE v_sentencia;
    END LOOP;
  END IF;
END;
/

-- Quién lanzó las alertas y las peticiones web (opcional): lectura de
-- ALRT_ALERTAS_LOG (quién encoló una alerta que ya ha terminado) y de
-- ESTADO_SESION_ERP y ESTADO_SESION_PROGRAMA_ERP (usuario LIBRA y programa de
-- cada sesión web o de API del pool) del esquema de LIBRA, las que existan, y
-- sinónimo privado con el mismo nombre. Pulse solo publica el usuario LIBRA y
-- el programa. Sin ellas solo fallan los colectores lanzado_alerta y
-- lanzado_web.
DECLARE
  v_esquema   VARCHAR2(128);
  v_usuario   VARCHAR2(128);
  v_tabla     VARCHAR2(300);
  v_sentencia VARCHAR2(800);
BEGIN
  v_esquema := UPPER(TRIM('&v_esquema'));
  v_usuario := UPPER(TRIM('&v_usuario'));
  IF v_esquema IS NOT NULL THEN
    FOR r_tabla IN (SELECT t.table_name
                      FROM dba_tables t
                     WHERE t.owner = v_esquema
                       AND t.table_name IN ('ALRT_ALERTAS_LOG', 'ESTADO_SESION_ERP',
                                            'ESTADO_SESION_PROGRAMA_ERP')) LOOP
      v_tabla := dbms_assert.enquote_name(str => dbms_assert.schema_name(v_esquema), capitalize => FALSE)
                 || '.'
                 || dbms_assert.enquote_name(str => r_tabla.table_name, capitalize => FALSE);
      v_sentencia := 'GRANT SELECT ON ' || v_tabla || ' TO '
                     || dbms_assert.enquote_name(str => v_usuario, capitalize => FALSE);
      EXECUTE IMMEDIATE v_sentencia;
      v_sentencia := 'CREATE OR REPLACE SYNONYM '
                     || dbms_assert.enquote_name(str => v_usuario, capitalize => FALSE)
                     || '.'
                     || dbms_assert.enquote_name(str => r_tabla.table_name, capitalize => FALSE)
                     || ' FOR ' || v_tabla;
      EXECUTE IMMEDIATE v_sentencia;
    END LOOP;
  END IF;
END;
/

-- Informe Statspack de U_BDINFO desde Pulse (opcional): EXECUTE sobre
-- PKG_SP_AWR_REPORT del esquema de LIBRA, si el paquete existe. Es de derechos
-- del definidor y no modifica datos: lee las tablas de Statspack y, si falla,
-- deja el error en el log de LIBRA.
DECLARE
  v_esquema   VARCHAR2(128);
  v_usuario   VARCHAR2(128);
  v_existe    NUMBER;
  v_sentencia VARCHAR2(400);
BEGIN
  v_esquema := UPPER(TRIM('&v_esquema'));
  v_usuario := UPPER(TRIM('&v_usuario'));
  IF v_esquema IS NOT NULL THEN
    SELECT COUNT(*)
      INTO v_existe
      FROM dba_objects o
     WHERE o.owner = v_esquema
       AND o.object_name = 'PKG_SP_AWR_REPORT'
       AND o.object_type = 'PACKAGE'
       AND ROWNUM = 1;
    IF v_existe = 1 THEN
      v_sentencia := 'GRANT EXECUTE ON '
                     || dbms_assert.enquote_name(str => dbms_assert.schema_name(v_esquema),
                                                 capitalize => FALSE)
                     || '.PKG_SP_AWR_REPORT TO '
                     || dbms_assert.enquote_name(str => v_usuario, capitalize => FALSE);
      EXECUTE IMMEDIATE v_sentencia;
    END IF;
  END IF;
END;
/

-- Texto de las SQL desde Statspack (opcional): lectura de STATS$SQLTEXT y
-- STATS$SQL_SUMMARY de PERFSTAT, si existen. Las usa el recolector sql-texto
-- de Pulse cuando una SQL ya no está en memoria.
DECLARE
  v_usuario   VARCHAR2(128);
  v_sentencia VARCHAR2(400);
BEGIN
  v_usuario := UPPER(TRIM('&v_usuario'));
  FOR r_tabla IN (SELECT t.table_name
                    FROM dba_tables t
                   WHERE t.owner = 'PERFSTAT'
                     AND t.table_name IN ('STATS$SQLTEXT', 'STATS$SQL_SUMMARY')) LOOP
    v_sentencia := 'GRANT SELECT ON PERFSTAT.'
                   || dbms_assert.enquote_name(str => r_tabla.table_name, capitalize => FALSE)
                   || ' TO '
                   || dbms_assert.enquote_name(str => v_usuario, capitalize => FALSE);
    EXECUTE IMMEDIATE v_sentencia;
  END LOOP;
END;
/

-- Galileo y LISA (opcional): lectura de GALILEO_LOG, LISA_TRANSACTIONS,
-- LISA_FUNCTION_MAPPING y LISA_LOG del esquema de LIBRA, las que existan, y
-- sinónimo privado con el mismo nombre. Las usan los colectores
-- galileo_llamadas, lisa_peticiones y lisa_log (dashboard Galileo - Llamadas y
-- LISA): solo cuentan llamadas, errores y tiempos; no leen URL, cabeceras,
-- peticiones, respuestas ni mensajes. Sin ellas solo fallan esos colectores.
DECLARE
  v_esquema   VARCHAR2(128);
  v_usuario   VARCHAR2(128);
  v_tabla     VARCHAR2(300);
  v_sentencia VARCHAR2(600);
BEGIN
  v_esquema := UPPER(TRIM('&v_esquema'));
  v_usuario := UPPER(TRIM('&v_usuario'));
  IF v_esquema IS NOT NULL THEN
    FOR r_tabla IN (SELECT t.table_name
                      FROM dba_tables t
                     WHERE t.owner = v_esquema
                       AND t.table_name IN ('GALILEO_LOG', 'LISA_TRANSACTIONS',
                                            'LISA_FUNCTION_MAPPING', 'LISA_LOG')) LOOP
      v_tabla := dbms_assert.enquote_name(str => dbms_assert.schema_name(v_esquema), capitalize => FALSE)
                 || '.'
                 || dbms_assert.enquote_name(str => r_tabla.table_name, capitalize => FALSE);
      v_sentencia := 'GRANT SELECT ON ' || v_tabla
                     || ' TO ' || dbms_assert.enquote_name(str => v_usuario, capitalize => FALSE);
      EXECUTE IMMEDIATE v_sentencia;
      v_sentencia := 'CREATE OR REPLACE SYNONYM '
                     || dbms_assert.enquote_name(str => v_usuario, capitalize => FALSE)
                     || '.'
                     || dbms_assert.enquote_name(str => r_tabla.table_name, capitalize => FALSE)
                     || ' FOR ' || v_tabla;
      EXECUTE IMMEDIATE v_sentencia;
    END LOOP;
  END IF;
END;
/

-- Comprobación: una fila por vista concedida (31 vistas de SYS; con el esquema
-- de LIBRA, 1 más por KILL_SESSION_LOG, 5 por las tablas de alertas y 4 por las
-- de Galileo y LISA, las que existan; 2 más si la BD tiene Statspack)
SELECT COUNT(*) vistas_concedidas
  FROM dba_tab_privs p
 WHERE p.grantee = UPPER('&v_usuario')
   AND p.privilege = 'SELECT';

-- Informe Statspack: 1 si se ha concedido EXECUTE sobre PKG_SP_AWR_REPORT
SELECT COUNT(*) informe_statspack
  FROM dba_tab_privs p
 WHERE p.grantee = UPPER('&v_usuario')
   AND p.privilege = 'EXECUTE'
   AND p.table_name = 'PKG_SP_AWR_REPORT';

WHENEVER SQLERROR CONTINUE
UNDEFINE v_usuario
UNDEFINE v_password
UNDEFINE v_esquema
