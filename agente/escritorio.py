"""
Escritorio remoto: reparte el video de pantalla.py a quienes miran la Ventana remota y le pasa el mouse
y el teclado. El proceso se prende cuando alguien entra y se apaga solo a los 20 s de que se fue el último.

Protocolo hacia la web (GET /api/pantalla/stream): mensajes [tipo 1B][largo 4B big-endian][datos]
   1 cuadro clave · 2 cuadro delta · 3 info JSON · 4 cursor CSS · 5 latido · 6 texto copiado en el servidor
   7 / 8 clave / delta del video chico (mientras se mueve mucho la pantalla)
"""
import json
import os
import queue
import subprocess
import sys
import threading
import time

AQUI = os.path.dirname(os.path.abspath(__file__))
_LOCK = threading.RLock()
_MIRONES = []            # Miron conectados
_PROC = None
_ULTIMA_INFO = None
_ULTIMO_CURSOR = None
_FALLA = ""              # último motivo por el que no se pudo arrancar
_DESDE_VACIO = 0.0
_DISPONIBLE = None


def disponible():
    """¿Se puede usar acá? (servidor Linux con escritorio virtual y las bibliotecas de video)"""
    global _DISPONIBLE
    if _DISPONIBLE is None:
        ok = os.name == "posix" and bool(os.environ.get("DISPLAY"))
        if ok:
            import ctypes
            for lib in ("libx264.so.164", "libyuv.so.0", "libXtst.so.6", "libXdamage.so.1", "libXfixes.so.3", "libXext.so.6"):
                try:
                    ctypes.CDLL(lib)
                except OSError:
                    ok = False
                    break
        _DISPONIBLE = ok
    return _DISPONIBLE


class Miron:
    """Un navegador mirando: su cola de mensajes. Si se atrasa, se descarta lo viejo y se espera un cuadro clave."""
    def __init__(self):
        self.q = queue.Queue()
        self.espera = {"c": True, "m": True}         # hasta su cuadro clave, los delta no sirven
        self.atrasos = 0

    def ofrecer(self, tipo, datos):
        if tipo in (1, 2, 7, 8):
            if self.q.qsize() > 45:                  # ~2 s de atraso: red lenta → descartar y retomar al día
                with self.q.mutex:
                    self.q.queue.clear()
                self.espera, self.atrasos = {"c": True, "m": True}, self.atrasos + 1
                pedir_clave()
            cual = "c" if tipo in (1, 2) else "m"
            if tipo in (2, 8) and self.espera[cual]:
                return
            if tipo in (1, 7):
                self.espera[cual] = False
        self.q.put((tipo, datos))


def _arrancar():
    """Prende pantalla.py (con _LOCK tomado)."""
    global _PROC, _FALLA
    if _PROC is not None and _PROC.poll() is None:
        return True
    try:
        _PROC = subprocess.Popen([sys.executable, os.path.join(AQUI, "pantalla.py")], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
                                 env={**os.environ, "PYTHONUNBUFFERED": "1"})
    except Exception as e:
        _FALLA = f"{type(e).__name__}: {e}"
        _PROC = None
        return False
    threading.Thread(target=_leer, args=(_PROC,), daemon=True, name="pantalla-salida").start()
    threading.Thread(target=_leer_errores, args=(_PROC,), daemon=True, name="pantalla-errores").start()
    threading.Thread(target=_vigilar, args=(_PROC,), daemon=True, name="pantalla-vigia").start()
    return True


def _leer(p):
    global _ULTIMA_INFO, _ULTIMO_CURSOR
    f = p.stdout

    def exacto(n):
        b = b""
        while len(b) < n:
            c = f.read(n - len(b))
            if not c:
                return None
            b += c
        return b
    while True:
        cab = exacto(5)
        if cab is None:
            break
        datos = exacto(int.from_bytes(cab[1:], "big")) if cab[1:] != b"\0\0\0\0" else b""
        if datos is None:
            break
        tipo = cab[0]
        if tipo == 3:
            _ULTIMA_INFO = datos
        elif tipo == 4:
            _ULTIMO_CURSOR = datos
        with _LOCK:
            for m in list(_MIRONES):
                m.ofrecer(tipo, datos)
    with _LOCK:                           # se cortó (se apagó la pantalla o falló): avisar a los que miran
        for m in list(_MIRONES):
            m.q.put(None)


def _leer_errores(p):
    global _FALLA
    for linea in p.stderr:
        t = linea.decode("utf-8", "replace").strip()
        if t and "x264 [info]" not in t:
            _FALLA = t[:200]
            print("[escritorio]", t[:300], flush=True)


def _vigilar(p):
    """Apaga el proceso a los 20 s sin nadie mirando; baja los cuadros por segundo si hay un trabajo corriendo."""
    global _DESDE_VACIO
    fps = None
    while p.poll() is None:
        time.sleep(1.5)
        with _LOCK:
            if _MIRONES:
                _DESDE_VACIO = 0.0
            elif not _DESDE_VACIO:
                _DESDE_VACIO = time.time()
            elif time.time() - _DESDE_VACIO > 20:
                try:
                    p.stdin.close()
                except Exception:
                    pass
                break
        try:
            import trabajos
            n = 12 if trabajos.ocupado() else 20          # con un trabajo corriendo, más CPU para el trabajo
        except Exception:
            n = 20
        if n != fps:
            fps = n
            _enviar({"fps": n})
    try:
        p.wait(timeout=3)
    except Exception:
        p.kill()


def _enviar(o):
    p = _PROC
    if p is None or p.poll() is not None or p.stdin is None:
        return False
    try:
        p.stdin.write((json.dumps(o) + "\n").encode())
        p.stdin.flush()
        return True
    except Exception:
        return False


def pedir_clave():
    _enviar({"k": 1})


def suscribir():
    """Alguien entra a mirar. Devuelve su Miron (o lanza RuntimeError si no se puede)."""
    global _DESDE_VACIO
    with _LOCK:
        _DESDE_VACIO = 0.0
        if not _arrancar():
            raise RuntimeError("No pude abrir el escritorio: " + (_FALLA or "sin detalle"))
        m = Miron()
        _MIRONES.append(m)
        if _ULTIMA_INFO:
            m.q.put((3, _ULTIMA_INFO))
        if _ULTIMO_CURSOR:
            m.q.put((4, _ULTIMO_CURSOR))
        pedir_clave()
        return m


def desuscribir(m):
    with _LOCK:
        if m in _MIRONES:
            _MIRONES.remove(m)


# ---------------------------------------------------------------- entrada (mouse / teclado), en orden
_ORDEN = {}
_OCOND = threading.Condition()


def entrada(sesion, n, eventos):
    """Aplica los eventos de una tanda. La web manda varias tandas a la vez (sin esperar respuesta): acá
    se ordenan por su número; si falta una, se espera hasta 250 ms y se sigue."""
    sesion = str(sesion)[:40]
    with _OCOND:
        o = _ORDEN.get(sesion)
        if o is None:
            if len(_ORDEN) > 50:
                for k in [k for k, v in _ORDEN.items() if time.time() - v["t"] > 600]:
                    _ORDEN.pop(k, None)
            o = _ORDEN[sesion] = {"prox": n, "buf": {}, "t": 0.0}
        o["t"] = time.time()
        if n < o["prox"]:
            _aplicar(eventos)                    # llegó tarde (ya se siguió sin ella)
            return
        o["buf"][n] = eventos
        fin = time.time() + 0.25
        while o["prox"] not in o["buf"] and time.time() < fin:
            _OCOND.wait(0.05)
            if n < o["prox"]:
                return                           # otra tanda ya la aplicó
        if o["prox"] not in o["buf"]:
            o["prox"] = min(o["buf"])            # la que falta no llegó: se sigue desde la primera que hay
        while o["prox"] in o["buf"]:
            _aplicar(o["buf"].pop(o["prox"]))
            o["prox"] += 1
        _OCOND.notify_all()


def _aplicar(eventos):
    if isinstance(eventos, list) and eventos:
        _enviar({"e": eventos[:400]})
