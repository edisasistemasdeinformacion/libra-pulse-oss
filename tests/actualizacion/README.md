# Prueba de actualización desde la 1.0.75

`test_actualizacion.py` comprueba que una instalación existente de Pulse 1.0.75
(la de master, la que tienen los clientes) se actualiza a la imagen de esta rama
sin perder datos. Hace lo mismo que GALUPDATE al actualizar: para el contenedor,
lo borra y crea otro con la imagen nueva y los mismos volúmenes.

## Qué hace

1. **1.0.75**: arranca con `/data` y `/apps/resources` vacíos (dos volúmenes
   Docker desechables) y mete datos:
   - un dashboard propio en `/apps/resources` y otro guardado desde la API;
   - la página de inicio que ponían las versiones anteriores (`galileo-overview`);
   - una traza que ya está en un bloque de Tempo (`/flush`) y otra que solo
     está en el WAL del ingester;
   - una métrica y un log por OTLP.
2. **Versión nueva**: crea el contenedor con los `<archivo>` que puede copiar
   GALUPDATE antes de arrancarlo: el `oracle-databases.yaml` de las betas
   intermedias en `/etc/oracle-exporter` y el `dashboards.yaml` de la 1.0.75
   (si el cliente lo subió, GALUPDATE lo vuelve a copiar en cada arranque).
   Comprueba:
   - arranque sin `ERROR` en el log, todos los programas de supervisord en
     `RUNNING` y `/check` en 204;
   - Tempo 3 listo, sin errores en su log, con la traza del bloque y recibiendo
     trazas nuevas;
   - la métrica y el log de antes siguen;
   - los dashboards del cliente siguen (el de `/apps/resources` en
     *Personalizadas* y sin duplicar);
   - el entrypoint restaura el `dashboards.yaml` de la imagen, aparecen las
     carpetas de los providers nuevos y la página de inicio pasa a
     `pulse-inicio`;
   - el YAML de Oracle se migra a `/data/oracle-exporter` (telemetry, 600) y el
     exporter se activa.
3. **Segundo arranque** (contenedor recreado sin el `oracle-databases.yaml`,
   que GALUPDATE marca obsoleto, con el `dashboards.yaml` antiguo otra vez y con `galileo-overview` elegido otra vez como inicio): las
   migraciones no se repiten (no vuelve a cambiar el inicio ni a migrar el
   YAML) y todo lo anterior sigue.

La traza que solo estaba en el WAL de Tempo 2.x se pierde: Tempo 3 ya no tiene
ingesters y no lee ese WAL. Es lo que ocurre con las trazas de los últimos
minutos antes de actualizar; el test lo marca como `xfail`. Ese WAL se queda en
`/data/tempo/wal` sin que nadie lo use (unos pocos MB).

Lo que encontró la prueba y se arregló: el provider `custom-resources` (los
dashboards de `/apps/resources`) ya existía en la 1.0.75 sin carpeta. Al
actualizar, Grafana no mueve los dashboards de un provider ya cargado aunque
cambie su `folder`, así que los del cliente se quedaban en General y no en
*Personalizadas*. Pasa a llamarse `personalizadas`, como se hizo con
`galileo` → `galileo-carpeta`.

## Cómo lanzarla

Necesita Docker y bash (en Windows, Git Bash). Tarda unos 15 min con las
imágenes ya construidas y unos 30 si hay que construirlas. Arranca un solo
contenedor, sin puertos publicados, y al terminar lo borra junto con sus
volúmenes.

```bash
pip install pytest
PULSE_ACTUALIZACION=1 python -m pytest tests/actualizacion -v -rxs
```

Variables opcionales:

| Variable | Para qué |
|---|---|
| `PULSE_IMAGEN_ANTIGUA` | Imagen de la 1.0.75 ya disponible (p. ej. la de GHCR). Sin ella se construye del tag `v1.0.75` como `libra-pulse:v1.0.75-actualizacion` y se reutiliza en las siguientes ejecuciones. |
| `PULSE_IMAGEN_NUEVA` | Imagen de la versión nueva. Sin ella se construye la capa e2e con `tests/e2e/arrancar.sh` (`libra-pulse:e2e-actualizacion`). |
| `PULSE_CONSERVAR=1` | No borra el contenedor ni los volúmenes al terminar, para revisarlos. Bórralos después con `docker rm -f` y `docker volume rm`. |

La imagen de la 1.0.75 se construye con el `Dockerfile` del tag, igual que
GALUPDATE. Ese Dockerfile descarga `libra_pulse.zip` de S3, que hoy es el de
beta; el test lo sustituye por un ZIP con los ficheros del propio tag, para que
la 1.0.75 lleve su configuración y no la nueva.

En CI corre como job opcional (no obligatorio) de las PR a master:
*Prueba de actualización desde la 1.0.75 (opcional)* en `pr-master.yml`.
