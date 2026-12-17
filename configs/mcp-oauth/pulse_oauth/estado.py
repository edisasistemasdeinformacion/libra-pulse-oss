# Estado persistente de los tokens OAuth en /data/pulse-oauth/estado.db (SQLite, biblioteca estándar):
# - renovaciones gastadas: jti de cada token de renovación ya canjeado, hasta que caduca. Sobrevive a un
#   reinicio: un token de renovación robado y ya usado no vuelve a valer;
# - «no válido antes de» por usuario: los tokens de una sesión OAuth iniciada antes de esa fecha se
#   rechazan. Se mueve al revocar (python3 -m pulse_oauth revocar) y al detectar que el usuario ha
#   cambiado en Grafana (cambio de contraseña).
# El fichero es 600 y su directorio 700, de telemetry. Nunca se guardan tokens, solo su jti.
import os
import sqlite3
import threading
import time

FICHERO_ESTADO = "/data/pulse-oauth/estado.db"
TODOS = "*"  # clave de «no válido antes de» que afecta a todos los usuarios

_ESQUEMA = (
    "CREATE TABLE IF NOT EXISTS renovaciones_gastadas (jti TEXT PRIMARY KEY, caduca REAL NOT NULL)",
    "CREATE TABLE IF NOT EXISTS no_valido_antes (usuario TEXT PRIMARY KEY, instante REAL NOT NULL)",
)


def _clave(login: str) -> str:
    # Grafana no distingue mayúsculas en el login
    return login.strip().lower()


class EstadoTokens:
    """Acceso al estado persistente. Seguro entre hilos (un cerrojo) y entre procesos (bloqueo de SQLite)."""

    def __init__(self, ruta: str = FICHERO_ESTADO):
        self.ruta = ruta
        directorio = os.path.dirname(ruta) or "."
        os.makedirs(directorio, mode=0o700, exist_ok=True)
        # Se crea con 600 antes de que lo abra SQLite (que lo crearía según la umask); el diario
        # temporal de SQLite hereda los permisos del fichero
        os.close(os.open(ruta, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600))
        os.chmod(ruta, 0o600)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(ruta, timeout=10, isolation_level=None, check_same_thread=False)
        with self._lock:
            for sentencia in _ESQUEMA:
                self._db.execute(sentencia)

    def cerrar(self) -> None:
        with self._lock:
            self._db.close()

    # --- Renovaciones gastadas ----------------------------------------------------------

    def gastar(self, jti: object, caduca: float, ahora: float | None = None) -> bool:
        """True si es la primera vez que se canjea el jti; False si ya estaba gastado (o no vale).
        Purga los caducados: un token caducado se rechaza igualmente por su exp."""
        if not isinstance(jti, str) or not jti:
            return False
        ahora = time.time() if ahora is None else ahora
        with self._lock:
            self._db.execute("DELETE FROM renovaciones_gastadas WHERE caduca <= ?", (ahora,))
            cursor = self._db.execute(
                "INSERT OR IGNORE INTO renovaciones_gastadas (jti, caduca) VALUES (?, ?)", (jti, float(caduca)))
            return cursor.rowcount == 1

    # --- «No válido antes de» -----------------------------------------------------------

    def no_valido_antes(self, login: str) -> float:
        """Instante antes del cual no vale ninguna sesión OAuth del usuario (0 si no hay): el mayor entre
        el suyo y el de todos."""
        with self._lock:
            fila = self._db.execute(
                "SELECT MAX(instante) FROM no_valido_antes WHERE usuario IN (?, ?)", (_clave(login), TODOS)).fetchone()
        return float(fila[0]) if fila and fila[0] is not None else 0.0

    def invalidar(self, login: str, instante: float | None = None) -> bool:
        """Lleva el «no válido antes de» del usuario (o de todos, con TODOS) a `instante` (ahora por
        defecto). Nunca lo retrasa. True si ha cambiado."""
        instante = time.time() if instante is None else float(instante)
        with self._lock:
            cursor = self._db.execute(
                "INSERT INTO no_valido_antes (usuario, instante) VALUES (?, ?) "
                "ON CONFLICT(usuario) DO UPDATE SET instante = excluded.instante WHERE excluded.instante > instante",
                (_clave(login), instante))
            return cursor.rowcount == 1
