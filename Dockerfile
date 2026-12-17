# =============================================================================
# Libra Pulse — Imagen todo-en-uno
# =============================================================================
# Contexto de build: raíz del repositorio
#   docker build -t libra-telemetry -f single-container/Dockerfile .
#
# Incluye: Grafana 13.2.3 · Loki 3.7.11 · Prometheus v3.17.0
#          Tempo 3.1.2 · Grafana Alloy v1.20.1
# Supervisor: supervisord
# =============================================================================

# ── Fuentes: extraer binarios/assets de imágenes oficiales ───────────────────
FROM grafana/grafana:13.2.3     AS src-grafana
FROM grafana/loki:3.7.11         AS src-loki
FROM prom/prometheus:v3.17.0    AS src-prometheus
FROM grafana/tempo:3.1.2        AS src-tempo
FROM grafana/alloy:v1.20.1      AS src-alloy

# ── Runtime ───────────────────────────────────────────────────────────────────
FROM ubuntu:24.04

# upgrade: aplica los parches de seguridad publicados después de la imagen
# base (p. ej. glibc), que de otro modo llegarían solo al salir una ubuntu:24.04 nueva.
RUN apt-get update && \
    apt-get upgrade -y --no-install-recommends && \
    apt-get install -y --no-install-recommends supervisor curl wget unzip ca-certificates nginx apache2-utils gettext-base libnginx-mod-http-js libaio1t64 python3-pip && \
    rm -rf /var/lib/apt/lists/* && \
    ln -s /usr/lib/x86_64-linux-gnu/libaio.so.1t64 /usr/lib/x86_64-linux-gnu/libaio.so.1

# ── python-oracledb: "Probar conexión" del wizard de BD Oracle ───────────────
# Versión fijada. Se usa en modo thick con el Instant Client de la imagen para
# conectar igual que el exporter.
RUN pip3 install --no-cache-dir --break-system-packages oracledb==3.4.2

# ── Descargar, verificar (SHA256) y extraer configuraciones ─────────────────
# release.yml publica libra_pulse.zip.sha256 junto al ZIP y reescribe las dos
# URL con el mismo cb=, para que CloudFront no sirva el hash de otra build.
# Si el ZIP llega corrupto o no coincide con el hash, el build falla antes de
# descomprimir. El hash se toma solo como 64 caracteres: el nombre del fichero
# lo pone este RUN, no el .sha256 descargado.
RUN wget -q \
         "https://libraupdate.libracloud.com/auto/beta/galileo/recursos_docker/libra_pulse/libra_pulse.zip" \
         -O /tmp/libra_pulse.zip && \
    wget -q \
         "https://libraupdate.libracloud.com/auto/beta/galileo/recursos_docker/libra_pulse/libra_pulse.zip.sha256" \
         -O /tmp/libra_pulse.zip.sha256 && \
    echo "$(cut -c1-64 /tmp/libra_pulse.zip.sha256)  /tmp/libra_pulse.zip" > /tmp/libra_pulse.zip.check && \
    sha256sum --strict -c /tmp/libra_pulse.zip.check && \
    unzip /tmp/libra_pulse.zip -d /tmp/libra_pulse && \
    rm /tmp/libra_pulse.zip /tmp/libra_pulse.zip.sha256 /tmp/libra_pulse.zip.check

# ── Grafana: binario + assets web completos (el más pesado, ~400 MB) ─────────
COPY --from=src-grafana /usr/share/grafana /usr/share/grafana

# ── Binarios de los demás servicios ──────────────────────────────────────────
COPY --from=src-loki       /usr/bin/loki        /usr/local/bin/loki
COPY --from=src-prometheus /bin/prometheus      /usr/local/bin/prometheus
COPY --from=src-tempo      /tempo               /usr/local/bin/tempo
COPY --from=src-alloy      /bin/alloy           /usr/local/bin/alloy

# ── Oracle: Instant Client basic-lite + exporter oficial (oracledb_exporter) ─
# Versiones fijadas y verificadas por SHA-256. El exporter (compilado con
# godror) necesita las librerías de cliente de Oracle (libclntsh). sqlplus, de
# la misma descarga, lo usa el informe Statspack (informe_statspack.py).
RUN wget -q "https://download.oracle.com/otn_software/linux/instantclient/2326200/instantclient-basiclite-linux.x64-23.26.2.0.0.zip" -O /tmp/ic.zip && \
    echo "c5e97765e633ad02597b8274c35efe5c10bd249a3285e34ee58fa7b318243225  /tmp/ic.zip" | sha256sum -c - && \
    wget -q "https://download.oracle.com/otn_software/linux/instantclient/2326200/instantclient-sqlplus-linux.x64-23.26.2.0.0.zip" -O /tmp/ic-sqlplus.zip && \
    echo "2c8848b97b4ccfebd70d9c9ce53fcef7770dfef117a52ba96ae4113d52dc65ac  /tmp/ic-sqlplus.zip" | sha256sum -c - && \
    unzip -q /tmp/ic.zip -d /opt/oracle && \
    unzip -q -o /tmp/ic-sqlplus.zip -d /opt/oracle && \
    mv /opt/oracle/instantclient_* /opt/oracle/instantclient && \
    rm /tmp/ic.zip /tmp/ic-sqlplus.zip && \
    wget -q "https://github.com/oracle/oracle-db-appdev-monitoring/releases/download/v2.5.3/oracledb_exporter-2.5.3.linux-amd64.tar.gz" -O /tmp/exporter.tar.gz && \
    echo "ca5ded5283c71a5b564875798aaf717554fa0b305ae0348998a37f73552e74e2  /tmp/exporter.tar.gz" | sha256sum -c - && \
    mkdir -p /opt/oracle-exporter && \
    tar -xzf /tmp/exporter.tar.gz -C /tmp && \
    mv /tmp/oracledb_exporter-*/oracledb_exporter /opt/oracle-exporter/oracledb_exporter && \
    chmod 755 /opt/oracle-exporter/oracledb_exporter && \
    rm -rf /tmp/exporter.tar.gz /tmp/oracledb_exporter-*

# ── Orígenes de datos de Grafana dentro de la imagen ─────────────────────────
# Grafana 13.2 trae prometheus, loki y tempo como plugins en
# data/plugins-bundled, con la versión fijada por la imagen de Grafana. Pulse no
# los descarga al arrancar (preinstall_disabled en grafana.ini, entrypoint.sh):
# funciona sin salida a internet. Si una subida de Grafana cambia o quita
# alguno, el build falla aquí y hay que revisar esta lista y el README.
RUN for p in prometheus:13.2.1 loki:13.2.0 tempo:13.2.2; do \
        id="${p%%:*}"; version="${p#*:}"; \
        grep -q "\"version\": \"${version}\"" "/usr/share/grafana/data/plugins-bundled/${id}/plugin.json" \
        || { echo "Falta el plugin ${id} ${version} en la imagen de Grafana" >&2; exit 1; }; \
    done

# ── Apps de Drilldown dentro de la imagen ────────────────────────────────────
# Con preinstall_disabled, Grafana ya no baja del catálogo las apps de
# Drilldown. Se meten en data/plugins-bundled, junto a los orígenes de datos:
# - grafana-lokiexplore-app: Drilldown → Logs, con la pestaña Patterns que usan
#   la ayuda y la wiki de los logs de Galileo (pattern_ingester de Loki).
# - grafana-metricsdrilldown-app: Drilldown → Metrics, sobre Prometheus.
# - grafana-exploretraces-app: Drilldown → Traces, sobre Tempo.
# Versiones fijadas, compatibles con Grafana 13.2.3 (grafanaDependency del
# catálogo; metricsdrilldown 3.1 y posteriores piden 13.3) y verificadas por
# SHA-256. Están firmadas por Grafana. Al subir Grafana, revisar esta lista y
# la tabla del README.
RUN set -e; \
    for p in \
        grafana-lokiexplore-app:3.4.0:a896b459f3d04d56b9e559f56f07a4df587faee55a8e3bf877aacf5f9d637383 \
        grafana-metricsdrilldown-app:3.0.0:413f162e141b3eefce04511300b0cc1b60da51069a5517f6c02b7a36b87d3667 \
        grafana-exploretraces-app:3.2.1:27dc3ea1a683e674b517cfe4528461e22d1442d042be727c5f298078af7792d6; do \
        id="${p%%:*}"; resto="${p#*:}"; version="${resto%%:*}"; sha="${resto#*:}"; \
        wget -q "https://grafana.com/api/plugins/${id}/versions/${version}/download" -O "/tmp/${id}.zip"; \
        echo "${sha}  /tmp/${id}.zip" | sha256sum -c -; \
        rm -rf "/usr/share/grafana/data/plugins-bundled/${id}"; \
        unzip -q "/tmp/${id}.zip" -d /usr/share/grafana/data/plugins-bundled; \
        chmod -R a+rX "/usr/share/grafana/data/plugins-bundled/${id}"; \
        grep -q "\"version\": *\"${version}\"" "/usr/share/grafana/data/plugins-bundled/${id}/plugin.json"; \
        rm "/tmp/${id}.zip"; \
    done

# ── MCP de Grafana (oficial, Apache-2.0): consultas de IA a Pulse ───────────
# Versión fijada y verificada por SHA-256. Corre en solo lectura y cada
# llamada lleva el token de Grafana de la persona (ver supervisord.conf).
RUN wget -q "https://github.com/grafana/mcp-grafana/releases/download/v2.7.0/mcp-grafana_Linux_x86_64.tar.gz" -O /tmp/mcp-grafana.tar.gz && \
    echo "7effe16905cfae78590bea387109fe26cfc0a1d03e79ad2dd260f8b1f0ab9025  /tmp/mcp-grafana.tar.gz" | sha256sum -c - && \
    tar -xzf /tmp/mcp-grafana.tar.gz -C /usr/local/bin mcp-grafana && \
    chmod 755 /usr/local/bin/mcp-grafana && \
    rm /tmp/mcp-grafana.tar.gz

# ── Directorios destino de configuraciones ────────────────────────────────────
RUN mkdir -p \
    /etc/alloy \
    /etc/loki \
    /etc/prometheus \
    /etc/grafana/provisioning/datasources \
    /etc/grafana/provisioning/dashboards \
    /etc/grafana/provisioning/dashboards-portal \
    /etc/grafana/provisioning/dashboards-lrs \
    /etc/grafana/provisioning/dashboards-oracle \
    /etc/grafana/provisioning/dashboards-weblogic \
    /etc/grafana/provisioning/dashboards-ayuda \
    /etc/grafana/provisioning/dashboards-inicio \
    /etc/grafana/provisioning/dashboards-sondas \
    /opt/pulse-sondas \
    /etc/grafana/provisioning/alerting \
    /etc/oracle-exporter \
    /etc/nginx/conf.d \
    /apps/resources

# ── Instalar todo desde el ZIP ────────────────────────────────────────────────
RUN cp /tmp/libra_pulse/configs/alloy/config.alloy \
       /etc/alloy/config.alloy && \
    cp /tmp/libra_pulse/configs/loki/loki-config.yaml \
       /etc/loki/local-config.yaml && \
    cp /tmp/libra_pulse/configs/prometheus/prometheus.yml \
       /etc/prometheus/prometheus.yml && \
    cp /tmp/libra_pulse/configs/tempo/tempo-config.yaml \
       /etc/tempo.yaml && \
    # Puerto 3100: solo POST /loki/api/v1/push hacia Loki (127.0.0.1:3101)
    cp /tmp/libra_pulse/configs/nginx/loki-push.conf \
       /etc/nginx/conf.d/loki-push.conf && \
    cp /tmp/libra_pulse/configs/grafana/provisioning/datasources/datasources.yaml \
       /etc/grafana/provisioning/datasources/datasources.yaml && \
    cp -r /tmp/libra_pulse/configs/grafana/provisioning/dashboards/. \
       /etc/grafana/provisioning/dashboards/ && \
    # Copia de referencia de los providers: el entrypoint la restaura si
    # GALUPDATE deja un dashboards.yaml antiguo en su sitio
    mkdir -p /opt/pulse-grafana && \
    cp /tmp/libra_pulse/configs/grafana/provisioning/dashboards/dashboards.yaml \
       /opt/pulse-grafana/dashboards.yaml && \
    cp -r /tmp/libra_pulse/configs/grafana/provisioning/dashboards-portal/. \
       /etc/grafana/provisioning/dashboards-portal/ && \
    cp -r /tmp/libra_pulse/configs/grafana/provisioning/dashboards-lrs/. \
       /etc/grafana/provisioning/dashboards-lrs/ && \
    cp -r /tmp/libra_pulse/configs/grafana/provisioning/dashboards-oracle/. \
       /etc/grafana/provisioning/dashboards-oracle/ && \
    cp -r /tmp/libra_pulse/configs/grafana/provisioning/dashboards-weblogic/. \
       /etc/grafana/provisioning/dashboards-weblogic/ && \
    cp -r /tmp/libra_pulse/configs/grafana/provisioning/dashboards-ayuda/. \
       /etc/grafana/provisioning/dashboards-ayuda/ && \
    cp -r /tmp/libra_pulse/configs/grafana/provisioning/dashboards-inicio/. \
       /etc/grafana/provisioning/dashboards-inicio/ && \
    cp -r /tmp/libra_pulse/configs/grafana/provisioning/dashboards-sondas/. \
       /etc/grafana/provisioning/dashboards-sondas/ && \
    cp -r /tmp/libra_pulse/configs/grafana/provisioning/alerting/. \
       /etc/grafana/provisioning/alerting/ && \
    # Sondas de disponibilidad: el entrypoint genera la config de Alloy en cada
    # arranque; las vacías de aquí solo cubren un Alloy arrancado sin entrypoint.
    cp /tmp/libra_pulse/configs/sondas/generar_sondas.py /opt/pulse-sondas/ && \
    sed -i 's/\r//' /opt/pulse-sondas/generar_sondas.py && \
    chmod 755 /opt/pulse-sondas/generar_sondas.py && \
    echo '{"modules": {"pulse_reserva": {"prober": "tcp", "timeout": "5s"}}}' > /etc/alloy/sondas-blackbox.yml && \
    echo '[]' > /etc/alloy/sondas-targets.json && \
    cp /tmp/libra_pulse/configs/oracle/oracle-metrics.toml \
       /tmp/libra_pulse/configs/oracle/oracle-exporter-base.yaml \
       /tmp/libra_pulse/configs/oracle/generar_config_oracle.py \
       /tmp/libra_pulse/configs/oracle/informe_statspack.py \
       /tmp/libra_pulse/configs/oracle/sql_texto.py \
       /tmp/libra_pulse/configs/oracle/credenciales_sql.py \
       /tmp/libra_pulse/configs/oracle/run-oracle-exporter.sh \
       /tmp/libra_pulse/configs/oracle/rotate-oracle-alert.sh \
       /tmp/libra_pulse/configs/oracle/config_bd.py \
       /tmp/libra_pulse/configs/oracle/aplicar_config.py \
       /tmp/libra_pulse/configs/oracle/probar_conexion.py \
       /tmp/libra_pulse/configs/oracle/servicio_config.py \
       /tmp/libra_pulse/configs/oracle/wizard-oracle.html \
       /opt/oracle-exporter/ && \
    sed -i 's/\r//' /opt/oracle-exporter/*.sh /opt/oracle-exporter/*.yaml /opt/oracle-exporter/*.toml /opt/oracle-exporter/*.py /opt/oracle-exporter/*.html && \
    chmod 755 /opt/oracle-exporter/*.sh && \    
    # pulse-oauth (login OAuth del MCP): paquete Python que arranca Supervisor
    mkdir -p /opt/pulse-oauth && \
    cp -r /tmp/libra_pulse/configs/mcp-oauth/pulse_oauth /opt/pulse-oauth/ && \
    rm -rf /opt/pulse-oauth/pulse_oauth/__pycache__ && \
    sed -i 's/\r//' /opt/pulse-oauth/pulse_oauth/*.py /opt/pulse-oauth/pulse_oauth/*.html && \
    chmod -R a+rX /opt/pulse-oauth && \
    # Secretos por programa: Supervisor los pasa solo a quien los necesita
    cp /tmp/libra_pulse/configs/supervisor/con-secretos.sh /usr/local/bin/pulse-con-secretos && \
    sed -i 's/\r//' /usr/local/bin/pulse-con-secretos && \
    chmod 755 /usr/local/bin/pulse-con-secretos && \
    cp /tmp/libra_pulse/supervisord.conf \
       /etc/supervisor/conf.d/libra-pulse.conf && \
    cp /tmp/libra_pulse/entrypoint.sh \
       /entrypoint.sh && \
    sed -i 's/\r//' /entrypoint.sh && \
    chmod +x /entrypoint.sh && \
    cp /tmp/libra_pulse/configs/grafana/assets/edisa_logo.png \
       /usr/share/grafana/public/img/edisa-icono-azul.png && \
    cp /tmp/libra_pulse/configs/grafana/assets/libra_logo.png \
       /usr/share/grafana/public/img/libra-logo-azul.png && \
    B64_ICONO=$(base64 -w0 /usr/share/grafana/public/img/edisa-icono-azul.png) && \
    B64_LOGO=$(base64 -w0 /usr/share/grafana/public/img/libra-logo-azul.png) && \
    cp /usr/share/grafana/public/img/grafana_icon.svg \
       /usr/share/grafana/public/img/grafana_original.svg && \
    printf '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 200 60"><image href="data:image/png;base64,%s" width="200" height="60" preserveAspectRatio="xMidYMid meet"/></svg>' "$B64_LOGO" \
        > /usr/share/grafana/public/img/grafana_icon.svg && \
    cp /usr/share/grafana/public/img/edisa-icono-azul.png \
       /usr/share/grafana/public/img/fav32.png && \
    cp /usr/share/grafana/public/img/edisa-icono-azul.png \
       /usr/share/grafana/public/build/img/fav32.png && \
    cp /usr/share/grafana/public/img/edisa-icono-azul.png \
       /usr/share/grafana/public/img/apple-touch-icon.png && \
    printf '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 55 55"><image href="data:image/png;base64,%s" width="55" height="55" preserveAspectRatio="xMidYMid meet"/></svg>' "$B64_ICONO" \
        > /usr/share/grafana/public/img/grafana_icon_nav.svg && \
    # Logo del menú (MenuLogo) y logo de carga: el nombre de la variable cambia
    # con cada build de Grafana (13.2.3: "f" en el menú y "r" en la carga). Solo
    # se cambian los <img> cuyo último atributo es alt:"Grafana"; los que llevan
    # más atributos (bienvenida, "Powered by" de los paneles embebidos) no.
    grep -rlE '"img",\{(className:[A-Za-z_$][A-Za-z0-9_$]*,)?src:[A-Za-z_$][A-Za-z0-9_$]*,alt:"Grafana"\}' /usr/share/grafana/public/build/ | \
        xargs --no-run-if-empty sed -i -E 's#"img",\{(className:[A-Za-z_$][A-Za-z0-9_$]*,)?src:[A-Za-z_$][A-Za-z0-9_$]*,alt:"Grafana"\}#"img",{\1src:"public/img/grafana_icon_nav.svg",alt:"Grafana"}#g' && \
    grep -rl 'LoginTitle="Welcome to Grafana"' /usr/share/grafana/public/build/ | \
        xargs --no-run-if-empty sed -i 's/LoginTitle="Welcome to Grafana"/LoginTitle="Welcome to Pulse"/g' && \
    grep -rl 'AppTitle="Grafana"' /usr/share/grafana/public/build/ | \
        xargs --no-run-if-empty sed -i 's/AppTitle="Grafana"/AppTitle="Libra Pulse"/g' && \
    # Logo del login: los nombres de variable cambian con cada build de Grafana
    # (13.2.3: ${D||f}), así que se busca cualquier identificador.
    grep -rlE 'src:`\$\{[A-Za-z_$][A-Za-z0-9_$]*\|\|[A-Za-z_$][A-Za-z0-9_$]*\}`,alt:"Grafana"' /usr/share/grafana/public/build/ | \
        xargs --no-run-if-empty sed -i -E 's#src:`\$\{([A-Za-z_$][A-Za-z0-9_$]*)\|\|[A-Za-z_$][A-Za-z0-9_$]*\}`,alt:"Grafana"#src:`${\1||"public/img/grafana_icon.svg"}`,alt:"Grafana"#g' && \
    grep -rl 'GetLoginSubTitle=()=>null' /usr/share/grafana/public/build/ | \
        xargs --no-run-if-empty sed -i 's#GetLoginSubTitle=()=>null#GetLoginSubTitle=()=>(0,t.jsxs)("span",{children:["Libra Pulse v0.0.0",(0,t.jsx)("br",{}),"Powered by Grafana ",(0,t.jsx)("img",{src:"public/img/grafana_original.svg",style:{height:"14px",verticalAlign:"middle"},alt:"Grafana"})]})#g' && \
    grep -rl 'url:"https://community.grafana.com/?utm_source=grafana_footer"}];function' /usr/share/grafana/public/build/ | \
        xargs --no-run-if-empty sed -i 's#url:"https://community.grafana.com/?utm_source=grafana_footer"}];function#url:"https://community.grafana.com/?utm_source=grafana_footer"},{target:"_blank",id:"opensource",text:"Open Source - Pulse (AGPLv3)",icon:"github",url:"https://github.com/edisasistemasdeinformacion/libra-pulse-oss"}];function#g' && \
    sed -i 's/\[\[\.AppTitle\]\]/Libra Pulse/g' /usr/share/grafana/public/views/index.html && \
    sed -i "s|url('[^']*LoadingLogo[^']*')|url('public/img/edisa-icono-azul.png')|g" /usr/share/grafana/public/views/index.html && \
    sed -i 's/aria-label="Loading Grafana"/aria-label="Loading Libra Pulse"/g' /usr/share/grafana/public/views/index.html && \
    # Comprobación: si una versión nueva de Grafana cambia el código compilado,
    # el build falla en lugar de publicar la imagen sin la marca.
    B=/usr/share/grafana/public/build && \
    for patron in '"img",{src:"public/img/grafana_icon_nav.svg",alt:"Grafana"}' \
                  '||"public/img/grafana_icon.svg"}`,alt:"Grafana"' \
                  'LoginTitle="Welcome to Pulse"' \
                  'AppTitle="Libra Pulse"' \
                  '"Libra Pulse v0.0.0"' \
                  'Open Source - Pulse (AGPLv3)'; do \
        grep -rqF "$patron" "$B" || { echo "MARCA NO APLICADA: $patron" >&2; exit 1; }; \
    done && \
    grep -rqE 'className:[A-Za-z_$][A-Za-z0-9_$]*,src:"public/img/grafana_icon_nav.svg",alt:"Grafana"' "$B" || \
        { echo "MARCA NO APLICADA: logo del menú" >&2; exit 1; } && \
    rm -rf /tmp/libra_pulse

# ── Directorios de datos en tiempo de build ───────────────────────────────────
RUN mkdir -p \
    /data/grafana \
    /data/prometheus \
    /data/loki/chunks \
    /data/loki/rules \
    /data/loki/compactor \
    /data/tempo/blocks \
    /data/tempo/wal \
    /data/tempo/generator \
    /data/tempo/backend-scheduler \
    /data/alloy \
    /data/oracle-exporter/alert \
    /var/log/galileo \
    /var/log/grafana \
    /var/log/supervisor

# ── Usuario sin privilegios para los servicios ────────────────────────────────
RUN useradd -r -s /bin/false telemetry && \
    chown -R telemetry:telemetry \
        /data \
        /etc/alloy \
        /etc/loki \
        /etc/prometheus \
        /etc/oracle-exporter \
        /apps/resources \
        /var/log/galileo \
        /var/log/grafana

# ── Volúmenes ─────────────────────────────────────────────────────────────────
# /data            → persistencia de todos los servicios
# /var/log/galileo → logs de servicios Galileo (montar read-only desde el host)
VOLUME ["/data", "/var/log/galileo"]

# ── Puertos expuestos ─────────────────────────────────────────────────────────
# 80    → Nginx (proxy → Grafana)
# 4317  → OTel gRPC (Alloy)
# 4318  → OTel HTTP (Alloy)
# 3100  → Loki, solo ingesta: nginx deja pasar POST /loki/api/v1/push
# Alloy UI (12345), Loki, Prometheus y Tempo escuchan solo por loopback.
EXPOSE 80 3100 4317 4318

LABEL com.libra.service=OTROS_SERVICIOS

ENTRYPOINT ["/entrypoint.sh"]