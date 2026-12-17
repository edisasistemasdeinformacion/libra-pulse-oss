# Tests estáticos del pipeline de publicación (release.yml) y del catálogo de GALUPDATE.
# Ejecutar desde la raíz del repo:  python -m pytest tests/release -q
import os
import re
import xml.etree.ElementTree as ET

import yaml

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
RELEASE = os.path.join(RAIZ, ".github", "workflows", "release.yml")


def _leer(*partes):
    with open(os.path.join(RAIZ, *partes), encoding="utf-8") as fh:
        return fh.read()


def _workflow():
    with open(RELEASE, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def _on(wf):
    # PyYAML (YAML 1.1) lee la clave «on» como True
    return wf.get("on", wf.get(True))


def _pasos_upload():
    return _workflow()["jobs"]["upload"]["steps"]


def _indice(pasos, nombre):
    for i, p in enumerate(pasos):
        if p.get("name", "").startswith(nombre):
            return i
    raise AssertionError(f"no hay paso «{nombre}»")


def test_concurrency_por_rama_sin_cancelar_los_push():
    c = _workflow()["concurrency"]
    assert "github.ref_name" in c["group"]
    assert "pull_request.number" in c["group"]
    # Solo se cancelan las PR: un push a beta o master que está publicando termina
    assert c["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"


def test_paths_sin_build_del_script_son_los_paths_ignore():
    ignorados = _on(_workflow())["push"]["paths-ignore"]
    assert ignorados == ["README.md", ".github/**"]
    script = _leer("scripts", "calcular_version.sh")
    patron = re.search(r"^PATHS_SIN_BUILD='([^']*)'$", script, re.M).group(1)
    rx = re.compile(patron)
    for ruta in ["README.md", ".github/workflows/release.yml", ".github/x/y.yml"]:
        assert rx.match(ruta), ruta
    for ruta in ["README.mdx", "docs/README.md", "entrypoint.sh", "VERSION", "x/.github/y"]:
        assert not rx.match(ruta), ruta


def test_la_version_la_calcula_el_script():
    pasos = _pasos_upload()
    meta = pasos[_indice(pasos, "Calcular versión")]
    assert meta["id"] == "meta"
    assert 'scripts/calcular_version.sh "${GITHUB_REF_NAME}"' in meta["run"]
    assert "git tag" not in meta["run"] and "git push" not in meta["run"]


def test_el_tag_se_crea_despues_de_subir_todo_a_s3():
    pasos = _pasos_upload()
    tag = _indice(pasos, "Crear tag")
    # (el snapshot de libra-pulse-oss etiqueta su propio repo, no este)
    con_git_tag = [i for i, p in enumerate(pasos) if re.search(r"^\s*git push origin", p.get("run", ""), re.M)]
    assert con_git_tag == [tag], "solo «Crear tag» sube tags a este repo"
    s3 = [i for i, p in enumerate(pasos) if "aws s3" in p.get("run", "")]
    assert s3 and max(s3) < tag
    assert _indice(pasos, "Agregar otros_servicios") < tag
    assert _indice(pasos, "CloudFront") < tag
    assert tag < _indice(pasos, "Crear release de GitHub")
    assert pasos[tag]["if"] == "github.event_name == 'push' && steps.meta.outputs.crear_tag == 'true'"


def test_rutas_fijas_con_cache_control_no_cache():
    release = _leer(".github", "workflows", "release.yml")
    assert 'aws s3 cp dockerfiles_version.xml "$DEST" --cache-control no-cache' in release
    assert 'aws s3 cp Dockerfile.tar "$DEST" --cache-control no-cache' in release


def test_copia_versionada_del_zip_sin_cambiar_la_ruta_fija():
    release = _leer(".github", "workflows", "release.yml")
    assert "galileo/recursos_docker/libra_pulse/${VERSION}/libra_pulse.zip" in release
    assert 'aws s3 cp libra_pulse.zip "$VERSIONADO"' in release
    assert 'aws s3 cp libra_pulse.zip.sha256 "${VERSIONADO}.sha256"' in release
    # La versionada va antes que la fija: la fija sigue siendo la última que se escribe
    assert release.index('"$VERSIONADO"') < release.index('aws s3 cp libra_pulse.zip "$DEST"')
    # El Dockerfile (lo que descarga GALILEO) sigue en la ruta fija
    assert "recursos_docker/libra_pulse/libra_pulse.zip" in _leer("Dockerfile")


def test_invalidacion_opcional_no_rompe_el_job():
    pasos = _pasos_upload()
    paso = pasos[_indice(pasos, "CloudFront")]
    assert paso["continue-on-error"] is True
    assert paso["env"]["DISTRIBUCION"] == "${{ vars.CLOUDFRONT_DISTRIBUTION_ID }}"
    assert 'if [ -z "$DISTRIBUCION" ]' in paso["run"]
    assert "::warning::" in paso["run"]


def test_release_de_github_tolera_el_reintento():
    pasos = _pasos_upload()
    run = pasos[_indice(pasos, "Crear release de GitHub")]["run"]
    assert run.index("gh release view") < run.index("gh release create")


def test_dashboards_yaml_no_es_archivo_de_galupdate():
    # GALUPDATE vuelve a copiar en cada arranque el archivo que se subió (p. ej.
    # el de la 1.0.75): los providers no pueden depender de él.
    servicio = ET.parse(os.path.join(RAIZ, "dockerfiles_version.xml")).getroot()
    nombres = [a.get("nombre") for a in servicio.iter("archivo")]
    assert "dashboards.yaml" not in nombres
    assert not [n for n in nombres if n.endswith((".yaml", ".yml"))]


def test_imagen_guarda_la_referencia_y_el_entrypoint_la_restaura():
    origen = "/tmp/libra_pulse/configs/grafana/provisioning/dashboards/dashboards.yaml"
    for dockerfile in ["Dockerfile", os.path.join("tests", "e2e", "Dockerfile.e2e")]:
        texto = _leer(dockerfile).replace("\\\n", " ")
        assert re.search(re.escape(origen) + r"\s+/opt/pulse-grafana/dashboards\.yaml", texto), dockerfile
    ep = _leer("entrypoint.sh")
    assert "PROVIDERS_IMAGEN=/opt/pulse-grafana/dashboards.yaml" in ep
    # Antes de arrancar Grafana (supervisord)
    assert ep.index("PROVIDERS_IMAGEN=") < ep.index("exec /usr/bin/supervisord")


def test_grafana_no_descarga_plugins_al_arrancar():
    # Sin salida a internet, los orígenes de datos son los de la imagen
    ep = _leer("entrypoint.sh")
    ini = ep[ep.index("cat > /etc/grafana/grafana.ini <<EOF"):]
    ini = ini[:ini.index("\nEOF\n")]
    plugins = ini[ini.index("[plugins]"):]
    for clave in ["preinstall_disabled = true", "preinstall_auto_update = false",
                  "public_key_retrieval_disabled = true"]:
        assert "\n" + clave + "\n" in plugins + "\n", clave
    for clave in ["check_for_updates = false", "check_for_plugin_updates = false",
                  "reporting_enabled = false"]:
        assert "\n" + clave + "\n" in ini + "\n", clave


def test_dockerfile_comprueba_los_plugins_de_la_imagen():
    texto = _leer("Dockerfile")
    for plugin in ["prometheus:", "loki:", "tempo:"]:
        assert plugin in texto
    assert "/usr/share/grafana/data/plugins-bundled/${id}/plugin.json" in texto
    # Y el README documenta las mismas versiones
    lista = re.search(r"for p in ((?:[a-z]+:[0-9.]+ ?)+); do", texto).group(1).split()
    readme = _leer("README.md")
    for p in lista:
        nombre, version = p.split(":")
        assert re.search(rf"`{nombre}`\s*\|\s*{re.escape(version)}", readme), p

def test_dockerfile_trae_las_apps_de_drilldown_fijadas():
    # Con preinstall_disabled, las apps de Drilldown van en la imagen: versión
    # fijada, SHA-256 y la misma lista en el README.
    texto = _leer("Dockerfile")
    apps = re.findall(r"^\s+(grafana-[a-z-]+-app):([0-9.]+):([0-9a-f]{64})", texto, re.M)
    ids = {a for a, _, _ in apps}
    assert {"grafana-lokiexplore-app", "grafana-metricsdrilldown-app", "grafana-exploretraces-app"} <= ids
    assert 'sha256sum -c -' in texto
    assert "/usr/share/grafana/data/plugins-bundled" in texto
    readme = _leer("README.md")
    for app, version, _ in apps:
        assert re.search(rf"`{app}`\s*\|\s*{re.escape(version)}\s*\|", readme), app
