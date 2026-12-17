-- =============================================================================
-- mide_coste_consultas.sql
-- Coste real que el exporter de Libra Pulse provoca en la BD.
--
-- Solo lectura. Ejecutar con un usuario DBA (o con SELECT sobre V$SQL y
-- V$SESSION) conectado al mismo PDB que vigila Pulse, después de que el
-- exporter lleve al menos 30 minutos funcionando. La medición tarda los
-- minutos que se indiquen (10 por defecto).
--
-- Toma dos fotos de V$SQL (sentencias analizadas por el usuario de
-- monitorización) separadas por una espera y proyecta la diferencia a una
-- hora. Las cifras son aproximadas: V$SQL pierde las sentencias que salen de
-- la shared pool durante la espera.
-- =============================================================================
SET VERIFY OFF FEEDBACK OFF PAGESIZE 100 LINESIZE 200 TRIMSPOOL ON
ACCEPT usuario CHAR   DEFAULT 'PULSE_MON' PROMPT 'Usuario de monitorización [PULSE_MON]: '
ACCEPT minutos NUMBER DEFAULT 10          PROMPT 'Minutos de medición [10]: '

PROMPT
PROMPT == Sesiones del exporter ==
SELECT s.sid,
       s.status,
       TO_CHAR(s.logon_time, 'DD-MM-YYYY HH24:MI:SS') conectada_desde,
       ROUND((SYSDATE - s.logon_time) * 24, 2)         horas
  FROM v$session s
 WHERE s.username = UPPER('&usuario')
 ORDER BY s.logon_time;

PROMPT
PROMPT == Consumo durante la medición y proyección por hora (espere &minutos min) ==
SET SERVEROUTPUT ON
DECLARE
  -- Diferencia entre dos fotos de V$SQL del usuario de monitorización
  v_cpu0 NUMBER; v_ela0 NUMBER; v_eje0 NUMBER; v_get0 NUMBER; v_fis0 NUMBER;
  v_cpu1 NUMBER; v_ela1 NUMBER; v_eje1 NUMBER; v_get1 NUMBER; v_fis1 NUMBER;
  v_ncpu NUMBER;
  v_fact NUMBER := 60 / &minutos;

  PROCEDURE foto(p_cpu OUT NUMBER, p_ela OUT NUMBER, p_eje OUT NUMBER, p_get OUT NUMBER, p_fis OUT NUMBER) IS
  BEGIN
    SELECT NVL(SUM(q.cpu_time), 0), NVL(SUM(q.elapsed_time), 0), NVL(SUM(q.executions), 0),
           NVL(SUM(q.buffer_gets), 0), NVL(SUM(q.disk_reads), 0)
      INTO p_cpu, p_ela, p_eje, p_get, p_fis
      FROM v$sql q
     WHERE q.parsing_schema_name = UPPER('&usuario');
  END foto;
BEGIN
  foto(v_cpu0, v_ela0, v_eje0, v_get0, v_fis0);
  dbms_session.sleep(&minutos * 60);
  foto(v_cpu1, v_ela1, v_eje1, v_get1, v_fis1);

  SELECT o.value INTO v_ncpu FROM v$osstat o WHERE o.stat_name = 'NUM_CPUS';

  dbms_output.put_line('Por hora (proyectado desde &minutos min):');
  dbms_output.put_line('  CPU (s)             : ' || ROUND((v_cpu1 - v_cpu0) / 1e6 * v_fact, 1));
  dbms_output.put_line('  Tiempo total (s)    : ' || ROUND((v_ela1 - v_ela0) / 1e6 * v_fact, 1));
  dbms_output.put_line('  Ejecuciones         : ' || ROUND((v_eje1 - v_eje0) * v_fact));
  dbms_output.put_line('  Lecturas lógicas    : ' || ROUND((v_get1 - v_get0) * v_fact));
  dbms_output.put_line('  Lecturas físicas    : ' || ROUND((v_fis1 - v_fis0) * v_fact));
  dbms_output.put_line('  % de CPU del server : ' || ROUND((v_cpu1 - v_cpu0) / 1e6 * v_fact / 3600 / v_ncpu * 100, 3)
                       || ' % (' || v_ncpu || ' CPU)');
END;
/

PROMPT
PROMPT == Sentencias más caras del exporter (top 15 por CPU, acumulado en la shared pool) ==
COLUMN texto FORMAT A70 TRUNCATED
SELECT sql_id, ejecuciones, cpu_ms_ejec, gets_ejec, cpu_s, texto
  FROM (SELECT q.sql_id,
               SUM(q.executions)                                               ejecuciones,
               ROUND(SUM(q.cpu_time) / 1000 / GREATEST(SUM(q.executions), 1), 1) cpu_ms_ejec,
               ROUND(SUM(q.buffer_gets) / GREATEST(SUM(q.executions), 1))      gets_ejec,
               ROUND(SUM(q.cpu_time) / 1e6, 1)                                 cpu_s,
               MAX(SUBSTR(REPLACE(q.sql_text, CHR(10), ' '), 1, 70))           texto
          FROM v$sql q
         WHERE q.parsing_schema_name = UPPER('&usuario')
         GROUP BY q.sql_id
         ORDER BY SUM(q.cpu_time) DESC)
 WHERE ROWNUM <= 15;

UNDEFINE usuario minutos
