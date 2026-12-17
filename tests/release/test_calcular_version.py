# Tests de scripts/calcular_version.sh: lo ejecutan de verdad en un repo git
# temporal con commits, merges y tags, como hace release.yml en la CI.
# Ejecutar desde la raíz del repo:  python -m pytest tests/release -q
import os
import shutil
import subprocess

import pytest

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SCRIPT = os.path.join(RAIZ, "scripts", "calcular_version.sh")


def _bash():
    # En Windows, el bash de Git (no el de WSL de System32)
    if os.name == "nt":
        exec_path = subprocess.run(["git", "--exec-path"], capture_output=True,
                                   text=True, check=True).stdout.strip()
        raiz_git = os.path.normpath(os.path.join(exec_path, "..", "..", ".."))
        candidato = os.path.join(raiz_git, "bin", "bash.exe")
        if os.path.isfile(candidato):
            return candidato
        return None
    return shutil.which("bash")


BASH = _bash()
pytestmark = pytest.mark.skipif(not BASH or not shutil.which("git"),
                                reason="sin bash o sin git")


class Repo:
    def __init__(self, ruta):
        self.ruta = str(ruta)
        self.git("init", "-q", "-b", "beta")
        self.git("config", "user.name", "pruebas")
        self.git("config", "user.email", "pruebas@ejemplo.invalid")
        self.git("config", "commit.gpgsign", "false")
        self.git("config", "tag.gpgsign", "false")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.ruta, capture_output=True,
                              text=True, encoding="utf-8", check=True).stdout.strip()

    def escribir(self, nombre, texto):
        ruta = os.path.join(self.ruta, nombre)
        os.makedirs(os.path.dirname(ruta), exist_ok=True)
        with open(ruta, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(texto)

    def commit(self, nombre="codigo.txt", texto=None, mensaje="cambio"):
        self.escribir(nombre, texto if texto is not None else mensaje + "\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", mensaje)
        return self.git("rev-parse", "HEAD")

    def tag(self, nombre, ref="HEAD"):
        self.git("tag", nombre, ref)

    def calcular(self, rama):
        r = subprocess.run([BASH, SCRIPT, rama], cwd=self.ruta, capture_output=True,
                           text=True, encoding="utf-8")
        salida = dict(l.split("=", 1) for l in r.stdout.splitlines() if "=" in l and not l.startswith("::"))
        return r.returncode, salida, r.stdout + r.stderr


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path)


def _beta_con_version(repo, serie):
    repo.commit("VERSION", serie + "\n", "VERSION " + serie)


def _merge_a_master(repo, rama_master_existe=True):
    """Merge --no-ff de beta en master (como el botón de la PR beta->master)."""
    if rama_master_existe:
        repo.git("checkout", "-q", "master")
    else:
        repo.git("checkout", "-q", "--orphan", "master")
        repo.git("rm", "-rq", "--cached", ".")
        repo.git("clean", "-fdq")
        repo.commit("inicio.txt", "inicio\n", "inicio de master")
    repo.git("merge", "-q", "--no-ff", "--allow-unrelated-histories", "-m", "Merge beta", "beta")
    return repo.git("rev-parse", "HEAD")


# ── beta ─────────────────────────────────────────────────────────────────────

def test_beta_version_1_1_sale_siguiente_patch(repo):
    _beta_con_version(repo, "1.1")
    repo.tag("v1.1.0")
    repo.commit(mensaje="a")
    repo.tag("v1.1.4")
    repo.commit(mensaje="b")
    repo.tag("v1.1.5-beta")
    repo.tag("v1.0.300-beta")   # otra serie: no cuenta
    repo.tag("v1.10.9-beta")    # 1.10 no es 1.1
    repo.commit(mensaje="c")
    rc, s, log = repo.calcular("beta")
    assert rc == 0, log
    assert s == {"version": "1.1.6", "tag": "v1.1.6-beta", "crear_tag": "true"}


def test_beta_version_2_0_sin_tags_sale_2_0_0_beta(repo):
    _beta_con_version(repo, "1.1")
    repo.tag("v1.1.118-beta")
    repo.tag("v1.1.118")
    _beta_con_version(repo, "2.0")
    rc, s, log = repo.calcular("beta")
    assert rc == 0, log
    assert s == {"version": "2.0.0", "tag": "v2.0.0-beta", "crear_tag": "true"}


def test_beta_reintento_reutiliza_el_tag_de_head(repo):
    _beta_con_version(repo, "2.0")
    repo.tag("v2.0.0-beta")
    rc, s, log = repo.calcular("beta")
    assert rc == 0, log
    assert s == {"version": "2.0.0", "tag": "v2.0.0-beta", "crear_tag": "false"}


@pytest.mark.parametrize("contenido", ["2", "2.0.0", "v2.0", ""])
def test_beta_version_invalida_falla(repo, contenido):
    _beta_con_version(repo, contenido)
    rc, _, log = repo.calcular("beta")
    assert rc == 1
    assert "::error::VERSION debe contener MAJOR.MINOR" in log


def test_beta_version_con_crlf(repo):
    repo.commit("VERSION", "2.0\r\n", "VERSION con CRLF")
    rc, s, log = repo.calcular("beta")
    assert rc == 0, log
    assert s["version"] == "2.0.0"


def test_rama_desconocida_falla(repo):
    _beta_con_version(repo, "1.1")
    rc, _, log = repo.calcular("feat/x")
    assert rc == 1
    assert "::error::uso:" in log


# ── master ───────────────────────────────────────────────────────────────────

def test_promocion_a_master_sale_2_0_0(repo):
    _beta_con_version(repo, "1.1")
    repo.tag("v1.1.118-beta")
    _merge_a_master(repo, rama_master_existe=False)
    repo.tag("v1.1.118")
    repo.git("checkout", "-q", "beta")
    _beta_con_version(repo, "2.0")
    repo.tag("v2.0.0-beta")
    _merge_a_master(repo)
    rc, s, log = repo.calcular("master")
    assert rc == 0, log
    assert s == {"version": "2.0.0", "tag": "v2.0.0", "crear_tag": "true"}


def test_master_falla_si_el_head_de_beta_no_tiene_su_tag(repo):
    # Se mergea antes de que la build de beta etiquete su HEAD: no se puede
    # promocionar el tag anterior con código nuevo.
    _beta_con_version(repo, "1.1")
    repo.tag("v1.1.7-beta")
    repo.commit("entrypoint.sh", "nuevo\n", "código nuevo sin build de beta")
    _merge_a_master(repo, rama_master_existe=False)
    rc, s, log = repo.calcular("master")
    assert rc == 1, log
    assert "no tiene su tag" in log
    assert "version" not in s


def test_master_admite_beta_por_delante_solo_en_ficheros_sin_build(repo):
    # README.md y .github/** no lanzan la build de beta (paths-ignore)
    _beta_con_version(repo, "1.1")
    repo.tag("v1.1.7-beta")
    repo.commit("README.md", "doc\n", "solo README")
    repo.commit(".github/workflows/release.yml", "x\n", "solo workflow")
    _merge_a_master(repo, rama_master_existe=False)
    rc, s, log = repo.calcular("master")
    assert rc == 0, log
    assert s == {"version": "1.1.7", "tag": "v1.1.7", "crear_tag": "true"}


def test_master_sin_merge_usa_head(repo):
    # Fast-forward: HEAD de master es el HEAD de beta
    _beta_con_version(repo, "1.1")
    repo.tag("v1.1.7-beta")
    repo.git("checkout", "-q", "-b", "master")
    rc, s, log = repo.calcular("master")
    assert rc == 0, log
    assert s["tag"] == "v1.1.7"


def test_master_sin_builds_de_beta_falla(repo):
    _beta_con_version(repo, "1.1")
    _merge_a_master(repo, rama_master_existe=False)
    rc, _, log = repo.calcular("master")
    assert rc == 1
    assert "promover siempre desde beta" in log


def test_master_ya_publicada_en_otro_commit_falla(repo):
    _beta_con_version(repo, "1.1")
    repo.tag("v1.1.7-beta")
    _merge_a_master(repo, rama_master_existe=False)
    repo.tag("v1.1.7")
    repo.git("checkout", "-q", "beta")
    repo.commit("README.md", "doc\n", "solo README")
    _merge_a_master(repo)
    rc, _, log = repo.calcular("master")
    assert rc == 1
    assert "ya está publicada como v1.1.7" in log


def test_master_reintento_con_el_tag_en_head(repo):
    _beta_con_version(repo, "1.1")
    repo.tag("v1.1.7-beta")
    _merge_a_master(repo, rama_master_existe=False)
    repo.tag("v1.1.7")
    rc, s, log = repo.calcular("master")
    assert rc == 0, log
    assert s == {"version": "1.1.7", "tag": "v1.1.7", "crear_tag": "false"}
