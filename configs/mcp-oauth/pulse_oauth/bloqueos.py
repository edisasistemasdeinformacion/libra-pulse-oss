# Bloqueo temporal por intentos fallidos de login (por usuario o por IP).
# Solo biblioteca estándar. El servidor es un ThreadingHTTPServer: todo va bajo un lock.
# Nunca se registran contraseñas.
import threading
import time


class Bloqueos:
    """Tras `max_fallos` fallos dentro de `ventana` segundos, la clave queda bloqueada `espera` segundos."""

    def __init__(self, max_fallos: int = 5, ventana: int = 900, espera: int = 900):
        self.max_fallos = max_fallos
        self.ventana = ventana
        self.espera = espera
        self._lock = threading.Lock()
        # clave -> {"fallos": [instantes], "hasta": instante en que acaba el bloqueo (0 si no hay),
        #           "en_curso": intentos reservados con intentar() pendientes de fallo/liberar/acierto}
        self._estado: dict[str, dict] = {}

    def _purgar(self, ahora: float) -> None:
        """Quita las claves sin bloqueo vigente y sin fallos dentro de la ventana. Con el lock tomado."""
        for clave in list(self._estado):
            e = self._estado[clave]
            e["fallos"] = [t for t in e["fallos"] if ahora - t < self.ventana]
            if e["hasta"] <= ahora and not e["fallos"] and not e.get("en_curso"):
                del self._estado[clave]

    def bloqueado(self, clave: str, ahora: float | None = None) -> bool:
        ahora = time.time() if ahora is None else ahora
        with self._lock:
            self._purgar(ahora)
            e = self._estado.get(clave)
            return e is not None and ahora < e["hasta"]

    def intentar(self, *claves: str, ahora: float | None = None) -> bool:
        """Reserva un intento en todas las claves a la vez (todo o nada) antes de validar la contraseña.

        False si alguna está bloqueada o si sus fallos más los intentos en curso ya llegan a `max_fallos`:
        así N peticiones en paralelo no pasan todas el control antes de que se apunte ningún fallo.
        Cada reserva se cierra con fallo(), liberar() o acierto()."""
        ahora = time.time() if ahora is None else ahora
        with self._lock:
            self._purgar(ahora)
            for clave in claves:
                e = self._estado.get(clave)
                if e is not None and (ahora < e["hasta"] or len(e["fallos"]) + e.get("en_curso", 0) >= self.max_fallos):
                    return False
            for clave in claves:
                e = self._estado.setdefault(clave, {"fallos": [], "hasta": 0.0})
                e["en_curso"] = e.get("en_curso", 0) + 1
            return True

    def liberar(self, clave: str) -> None:
        """Devuelve un intento reservado que no ha resultado en fallo (p. ej. la IP tras un acierto)."""
        with self._lock:
            e = self._estado.get(clave)
            if e is not None and e.get("en_curso", 0) > 0:
                e["en_curso"] -= 1

    def fallo(self, clave: str, ahora: float | None = None) -> None:
        ahora = time.time() if ahora is None else ahora
        with self._lock:
            self._purgar(ahora)
            e = self._estado.setdefault(clave, {"fallos": [], "hasta": 0.0})
            if e.get("en_curso", 0) > 0:
                e["en_curso"] -= 1  # la reserva de intentar() pasa a ser un fallo
            if ahora < e["hasta"]:
                return  # ya bloqueada: los intentos durante el bloqueo no lo alargan
            e["fallos"].append(ahora)
            if len(e["fallos"]) >= self.max_fallos:
                e["hasta"] = ahora + self.espera
                e["fallos"] = []  # al acabar la espera empieza de cero

    def acierto(self, clave: str) -> None:
        with self._lock:
            self._estado.pop(clave, None)
