"""
Escritorio remoto del servidor (Linux + Xvfb): video en vivo y mouse/teclado reales.

Lo usa la Ventana remota de la web. Corre como PROCESO APARTE del agente (si X o el compresor fallan,
el agente sigue andando): `python pantalla.py [--fps 20]` con DISPLAY apuntando al escritorio virtual.

- Captura: XShm copia la pantalla solo cuando XDamage avisa que algo cambió (quieta = 0 trabajo).
- Color: libyuv (BGRA → I420, ~1,5 ms por cuadro de 1600×1000; el de ffmpeg tardaba ~12).
- Video: libx264 por ctypes (ultrafast/zerolatency, sin cuadros de demora; cuadro clave a pedido).
- Entrada: XTEST con teclado latinoamericano (ñ, acentos con tecla muerta, @, ¿, ¡) y rueda.
- Portapapeles: xclip (pegar texto de tu PC y traer lo que copiás en el servidor).

stdout (binario): mensajes [tipo 1B][largo 4B big-endian][datos]
   1 = cuadro clave (H.264 Annex-B) · 2 = cuadro delta · 3 = info JSON {w,h,codec} · 4 = cursor CSS · 6 = texto copiado
   7 / 8 = clave / delta de la versión chica (solo mientras se mueve una parte grande de la pantalla)
stdin: una línea JSON por pedido: {"e": [[...eventos...]]} · {"k": 1} (cuadro clave) · {"fps": 10}
Eventos: ["m",x,y] mover · ["d",b,x,y] apretar · ["u",b,x,y] soltar · ["w",dx,dy,x,y] rueda (muescas) ·
         ["k",tecla,[mods]] tecla · ["t",texto] escribir · ["p",texto] pegar
"""
import ctypes as C
import json
import os
import queue
import select
import subprocess
import sys
import threading
import time
import unicodedata

FPS_MAX = 20
QP_NITIDO, QP_MOV = 21, 27             # calidad de los cuadros completos y de los cuadros de movimiento
MOV_W, MOV_H = 1064, 664               # con mucho movimiento se manda en este tamaño; quieto → completo y nítido
AREA_MOV = 0.12                        # «mucho movimiento» = cambió más del 12% de la pantalla
SALIDA = sys.stdout.buffer
_SAL_LOCK = threading.Lock()


def emitir(tipo, datos):
    with _SAL_LOCK:
        SALIDA.write(bytes([tipo]) + len(datos).to_bytes(4, "big") + datos)
        SALIDA.flush()


def log(m):
    print("[pantalla]", m, file=sys.stderr, flush=True)


# ------------------------------------------------------------------ X11 por ctypes
X = C.CDLL("libX11.so.6")
XE = C.CDLL("libXext.so.6")
XDM = C.CDLL("libXdamage.so.1")
XFX = C.CDLL("libXfixes.so.3")
XTS = C.CDLL("libXtst.so.6")
LIBC = C.CDLL("libc.so.6", use_errno=True)
YUV = C.CDLL("libyuv.so.0")

DPY = C.c_void_p


def _f(lib, nombre, res, args):
    g = getattr(lib, nombre)
    g.restype = res
    g.argtypes = args
    return g


XOpenDisplay = _f(X, "XOpenDisplay", DPY, [C.c_char_p])
XDefaultScreen = _f(X, "XDefaultScreen", C.c_int, [DPY])
XRootWindow = _f(X, "XRootWindow", C.c_ulong, [DPY, C.c_int])
XDefaultVisual = _f(X, "XDefaultVisual", C.c_void_p, [DPY, C.c_int])
XDefaultDepth = _f(X, "XDefaultDepth", C.c_int, [DPY, C.c_int])
XDisplayWidth = _f(X, "XDisplayWidth", C.c_int, [DPY, C.c_int])
XDisplayHeight = _f(X, "XDisplayHeight", C.c_int, [DPY, C.c_int])
XPending = _f(X, "XPending", C.c_int, [DPY])
XConnectionNumber = _f(X, "XConnectionNumber", C.c_int, [DPY])
XSync = _f(X, "XSync", C.c_int, [DPY, C.c_int])
XFlush = _f(X, "XFlush", C.c_int, [DPY])
XNextEvent = _f(X, "XNextEvent", C.c_int, [DPY, C.c_void_p])
XStringToKeysym = _f(X, "XStringToKeysym", C.c_ulong, [C.c_char_p])
XKeysymToKeycode = _f(X, "XKeysymToKeycode", C.c_ubyte, [DPY, C.c_ulong])
XkbKeycodeToKeysym = _f(X, "XkbKeycodeToKeysym", C.c_ulong, [DPY, C.c_uint, C.c_uint, C.c_uint])
XDisplayKeycodes = _f(X, "XDisplayKeycodes", C.c_int, [DPY, C.POINTER(C.c_int), C.POINTER(C.c_int)])
XChangeKeyboardMapping = _f(X, "XChangeKeyboardMapping", C.c_int, [DPY, C.c_int, C.c_int, C.POINTER(C.c_ulong), C.c_int])
XGetAtomName = _f(X, "XGetAtomName", C.c_char_p, [DPY, C.c_ulong])
XSetErrorHandler = _f(X, "XSetErrorHandler", C.c_void_p, [C.c_void_p])
XFree = _f(X, "XFree", C.c_int, [C.c_void_p])

ERR_CB = C.CFUNCTYPE(C.c_int, C.c_void_p, C.c_void_p)(lambda d, e: 0)   # un error de X no mata el proceso
XSetErrorHandler(ERR_CB)


class XImage(C.Structure):
    _fields_ = [("width", C.c_int), ("height", C.c_int), ("xoffset", C.c_int), ("format", C.c_int), ("data", C.c_void_p),
                ("byte_order", C.c_int), ("bitmap_unit", C.c_int), ("bitmap_bit_order", C.c_int), ("bitmap_pad", C.c_int),
                ("depth", C.c_int), ("bytes_per_line", C.c_int), ("bits_per_pixel", C.c_int),
                ("red_mask", C.c_ulong), ("green_mask", C.c_ulong), ("blue_mask", C.c_ulong)]


class ShmInfo(C.Structure):
    _fields_ = [("shmseg", C.c_ulong), ("shmid", C.c_int), ("shmaddr", C.c_void_p), ("readOnly", C.c_int)]


class XFixesCursorImage(C.Structure):
    _fields_ = [("x", C.c_short), ("y", C.c_short), ("width", C.c_ushort), ("height", C.c_ushort),
                ("xhot", C.c_ushort), ("yhot", C.c_ushort), ("cursor_serial", C.c_ulong),
                ("pixels", C.POINTER(C.c_ulong)), ("atom", C.c_ulong), ("name", C.c_char_p)]


class XEvent(C.Union):
    _fields_ = [("type", C.c_int), ("pad", C.c_long * 24)]


XShmCreateImage = _f(XE, "XShmCreateImage", C.POINTER(XImage), [DPY, C.c_void_p, C.c_uint, C.c_int, C.c_char_p,
                                                               C.POINTER(ShmInfo), C.c_uint, C.c_uint])
XShmAttach = _f(XE, "XShmAttach", C.c_int, [DPY, C.POINTER(ShmInfo)])
XShmGetImage = _f(XE, "XShmGetImage", C.c_int, [DPY, C.c_ulong, C.POINTER(XImage), C.c_int, C.c_int, C.c_ulong])
shmget = _f(LIBC, "shmget", C.c_int, [C.c_int, C.c_size_t, C.c_int])
shmat = _f(LIBC, "shmat", C.c_void_p, [C.c_int, C.c_void_p, C.c_int])
shmctl = _f(LIBC, "shmctl", C.c_int, [C.c_int, C.c_int, C.c_void_p])
XDamageQueryExtension = _f(XDM, "XDamageQueryExtension", C.c_int, [DPY, C.POINTER(C.c_int), C.POINTER(C.c_int)])
XDamageCreate = _f(XDM, "XDamageCreate", C.c_ulong, [DPY, C.c_ulong, C.c_int])
XDamageSubtract = _f(XDM, "XDamageSubtract", None, [DPY, C.c_ulong, C.c_ulong, C.c_ulong])
XFixesCreateRegion = _f(XFX, "XFixesCreateRegion", C.c_ulong, [DPY, C.c_void_p, C.c_int])


class XRectangle(C.Structure):
    _fields_ = [("x", C.c_short), ("y", C.c_short), ("width", C.c_ushort), ("height", C.c_ushort)]


XFixesFetchRegion = _f(XFX, "XFixesFetchRegion", C.POINTER(XRectangle), [DPY, C.c_ulong, C.POINTER(C.c_int)])
I420Scale = _f(YUV, "I420Scale", C.c_int, [C.c_void_p, C.c_int] * 3 + [C.c_int, C.c_int] + [C.c_void_p, C.c_int] * 3 + [C.c_int, C.c_int, C.c_int])
XFixesQueryExtension = _f(XFX, "XFixesQueryExtension", C.c_int, [DPY, C.POINTER(C.c_int), C.POINTER(C.c_int)])
XFixesSelectCursorInput = _f(XFX, "XFixesSelectCursorInput", None, [DPY, C.c_ulong, C.c_ulong])
XFixesGetCursorImage = _f(XFX, "XFixesGetCursorImage", C.POINTER(XFixesCursorImage), [DPY])
XTestFakeKeyEvent = _f(XTS, "XTestFakeKeyEvent", C.c_int, [DPY, C.c_uint, C.c_int, C.c_ulong])
XTestFakeButtonEvent = _f(XTS, "XTestFakeButtonEvent", C.c_int, [DPY, C.c_uint, C.c_int, C.c_ulong])
XTestFakeMotionEvent = _f(XTS, "XTestFakeMotionEvent", C.c_int, [DPY, C.c_int, C.c_int, C.c_int, C.c_ulong])
ARGBToI420 = _f(YUV, "ARGBToI420", C.c_int, [C.c_void_p, C.c_int] + [C.c_void_p, C.c_int] * 3 + [C.c_int, C.c_int])

CURSORES = {"xterm": "text", "text": "text", "ibeam": "text", "hand2": "pointer", "hand1": "pointer", "pointer": "pointer",
            "hand": "pointer", "pointing_hand": "pointer", "watch": "wait", "wait": "wait", "left_ptr_watch": "progress",
            "progress": "progress", "crosshair": "crosshair", "cross": "crosshair", "fleur": "move", "move": "move",
            "all-scroll": "all-scroll", "grabbing": "grabbing", "closedhand": "grabbing", "grab": "grab", "openhand": "grab",
            "not-allowed": "not-allowed", "crossed_circle": "not-allowed", "no-drop": "no-drop", "copy": "copy", "help": "help",
            "question_arrow": "help", "col-resize": "col-resize", "row-resize": "row-resize", "sb_h_double_arrow": "ew-resize",
            "sb_v_double_arrow": "ns-resize", "ew-resize": "ew-resize", "ns-resize": "ns-resize", "e-resize": "e-resize",
            "w-resize": "w-resize", "n-resize": "n-resize", "s-resize": "s-resize", "nwse-resize": "nwse-resize",
            "nesw-resize": "nesw-resize", "zoom-in": "zoom-in", "zoom-out": "zoom-out"}


DEPURAR = os.environ.get("PANTALLA_DEPURAR") == "1"
# dibujos de los cursores que usa el Chromium del servidor (sin tema de cursores no tienen nombre)
CURSORES_DIBUJO = {"7af84de8cf": "default", "596b1ef7e3": "text", "33b3135651": "pointer", "72ffe04956": "progress",
                   "f35bf8138b": "crosshair", "27ac7a202a": "move", "6929a5805c": "grab", "b9bd25b18b": "ew-resize",
                   "ee3c2cd2a1": "ns-resize", "f1d3ff8443": "none", "17d2b3ae12": "default"}


# ------------------------------------------------------------------ x264 por ctypes (API 164)
class X264:
    def __init__(self, w, h, fps):
        L = C.CDLL("libx264.so.164")
        self.L = L
        param = C.create_string_buffer(32768)
        _f(L, "x264_param_default_preset", C.c_int, [C.c_void_p, C.c_char_p, C.c_char_p])
        if L.x264_param_default_preset(param, b"ultrafast", b"zerolatency"):
            raise RuntimeError("x264: preset")
        ints = C.cast(param, C.POINTER(C.c_int))
        if ints[9] != 2 or ints[10] != 8:               # i_csp = I420, 8 bits: confirma la estructura esperada
            raise RuntimeError("x264: versión de la biblioteca no esperada")
        ints[7], ints[8] = w, h
        parse = _f(L, "x264_param_parse", C.c_int, [C.c_void_p, C.c_char_p, C.c_char_p])
        for k, v in {"fps": f"{fps}/1", "keyint": "infinite", "min-keyint": "1", "scenecut": "0", "bframes": "0",
                     "force-cfr": "1",                  # sin esto espera un cuadro más para saber la duración
                     "crf": "23", "vbv-maxrate": "6000", "vbv-bufsize": "1500", "threads": "1",
                     "no-deblock": "1", "repeat-headers": "1", "annexb": "1", "aud": "0"}.items():
            parse(param, k.encode(), v.encode())
        _f(L, "x264_param_apply_profile", C.c_int, [C.c_void_p, C.c_char_p])(param, b"baseline")
        self.enc = _f(L, "x264_encoder_open_164", C.c_void_p, [C.c_void_p])(param)
        if not self.enc:
            raise RuntimeError("x264 no abrió el compresor")
        self.encode = _f(L, "x264_encoder_encode", C.c_int, [C.c_void_p, C.POINTER(C.c_void_p), C.POINTER(C.c_int),
                                                            C.c_void_p, C.c_void_p])
        init = _f(L, "x264_picture_init", None, [C.c_void_p])
        self.pic, self.out = C.create_string_buffer(8192), C.create_string_buffer(8192)
        init(self.pic), init(self.out)
        self.y = (C.c_uint8 * (w * h))()
        self.u = (C.c_uint8 * (w * h // 4))()
        self.v = (C.c_uint8 * (w * h // 4))()
        ip, qp = C.cast(self.pic, C.POINTER(C.c_int)), C.cast(self.pic, C.POINTER(C.c_uint64))
        ip[10], ip[11], ip[12], ip[13], ip[14] = 2, 3, w, w // 2, w // 2          # img: csp, planos, strides
        qp[8], qp[9], qp[10] = C.addressof(self.y), C.addressof(self.u), C.addressof(self.v)
        self.ip, self.pts, self.n = ip, C.cast(self.pic, C.POINTER(C.c_int64)), 0
        self.w, self.h = w, h

    def cuadro(self, clave=False, qp=0):
        self.ip[0] = 1 if clave else 0            # X264_TYPE_IDR / AUTO
        self.ip[1] = qp + 1 if qp else 0          # i_qpplus1: calidad fija de este cuadro (0 = automática)
        self.pts[2] = self.n
        self.n += 1
        nal, cant = C.c_void_p(), C.c_int()
        tam = self.encode(self.enc, C.byref(nal), C.byref(cant), self.pic, self.out)
        if tam <= 0:
            return b"", False
        datos = C.string_at(C.cast(nal.value + 24, C.POINTER(C.c_void_p))[0], tam)
        return datos, bool(C.cast(self.out, C.POINTER(C.c_int))[3])


def codec_de(datos):
    """'avc1.PPCCLL' a partir del SPS de un cuadro clave (Annex-B)."""
    i = datos.find(b"\x00\x00\x01\x67")
    if i >= 0:
        return "avc1." + datos[i + 4:i + 7].hex()
    return "avc1.42c028"


# ------------------------------------------------------------------ captura y video
class Pantalla(threading.Thread):
    def __init__(self, fps):
        super().__init__(daemon=True, name="captura")
        self.fps = fps
        self.forzar = True            # al empezar: cuadro clave ya
        self.info = None
        self.dpy = XOpenDisplay(None)
        if not self.dpy:
            raise RuntimeError("no pude abrir el escritorio virtual (DISPLAY)")
        d = self.dpy
        scr = XDefaultScreen(d)
        self.root = XRootWindow(d, scr)
        self.w, self.h = XDisplayWidth(d, scr) & ~1, XDisplayHeight(d, scr) & ~1
        self.shm = ShmInfo()
        self.img = XShmCreateImage(d, XDefaultVisual(d, scr), XDefaultDepth(d, scr), 2, None, C.byref(self.shm), self.w, self.h)
        im = self.img.contents
        if im.bits_per_pixel != 32:
            raise RuntimeError(f"pantalla de {im.bits_per_pixel} bits (se espera 32)")
        self.shm.shmid = shmget(0, im.bytes_per_line * im.height, 0o1600)
        self.shm.shmaddr = shmat(self.shm.shmid, None, 0)
        im.data = self.shm.shmaddr
        XShmAttach(d, C.byref(self.shm))
        XSync(d, 0)
        shmctl(self.shm.shmid, 0, None)         # se borra sola cuando el proceso termina
        ev, er = C.c_int(), C.c_int()
        XDamageQueryExtension(d, C.byref(ev), C.byref(er))
        self.ev_dano = ev.value
        self.dano = XDamageCreate(d, self.root, 3)          # 3 = avisar cuando haya algún cambio
        XFixesQueryExtension(d, C.byref(ev), C.byref(er))
        self.ev_cursor = ev.value + 1                       # XFixesCursorNotify
        XFixesSelectCursorInput(d, self.root, 1)
        XSync(d, 0)
        self.x264 = X264(self.w, self.h, FPS_MAX)
        self.mov = X264(MOV_W, MOV_H, FPS_MAX)
        self.clave_mov = True
        self.region = XFixesCreateRegion(d, None, 0)
        self.cursor = None
        self._r, self._w = os.pipe()
        os.set_blocking(self._r, False)

    def _area(self):
        """Cuánto cambió la pantalla desde la última captura (0 a 1)."""
        try:
            XDamageSubtract(self.dpy, self.dano, 0, self.region)
            n = C.c_int()
            rs = XFixesFetchRegion(self.dpy, self.region, C.byref(n))
            a = sum(rs[i].width * rs[i].height for i in range(n.value)) if rs and n.value > 0 else 0
            if rs:
                XFree(rs)
            return min(1.0, a / (self.w * self.h))
        except Exception:
            return 1.0

    def pedir_clave(self):
        self.forzar = True
        self.clave_mov = True
        try:
            os.write(self._w, b"k")
        except OSError:
            pass

    def _leer_cursor(self):
        try:
            p = XFixesGetCursorImage(self.dpy)
            if not p:
                return
            c = p.contents
            nombre = (c.name or b"").decode("latin-1").strip().lower()
            if not nombre and c.atom:
                n = XGetAtomName(self.dpy, c.atom)
                nombre = (n or b"").decode("latin-1").lower()
            ancho, alto, pix = c.width, c.height, c.pixels
            huella = None
            if not CURSORES.get(nombre) and ancho and pix:
                import hashlib
                px = (C.c_ulong * (ancho * alto)).from_address(C.addressof(pix.contents))
                huella = hashlib.md5(b"".join((v & 0xffffffff).to_bytes(4, "little") for v in px)).hexdigest()[:10]
            XFree(p)
            css = CURSORES.get(nombre)
            if css is None and huella:
                css = CURSORES_DIBUJO.get(huella)
                if css is None and DEPURAR:
                    log(f"cursor desconocido {ancho}x{alto} {huella}")
            if css is None and ancho <= 1 and alto <= 1:
                css = "none"
            css = css or "default"
            if css != self.cursor:
                self.cursor = css
                emitir(4, css.encode())
        except Exception:
            pass

    def _medir(self, cap, conv, comp, tam):
        m = getattr(self, "_m", None)
        if m is None:
            m = self._m = {"t": time.time(), "n": 0, "cap": 0.0, "conv": 0.0, "comp": 0.0, "tam": 0}
        for k, v in (("n", 1), ("cap", cap), ("conv", conv), ("comp", comp), ("tam", tam)):
            m[k] += v
        if time.time() - m["t"] >= 2:
            n = m["n"]
            log(f"{n / (time.time() - m['t']):.1f} cuadros/s · captura {m['cap']/n*1000:.1f} ms · color {m['conv']/n*1000:.1f} ms · "
                f"video {m['comp']/n*1000:.1f} ms · {m['tam']/n/1024:.1f} KB/cuadro")
            self._m = None

    def run(self):
        d, ev = self.dpy, XEvent()
        fd = XConnectionNumber(d)
        sucio, ultimo, nitido, borroso, ult_grande = True, 0.0, False, False, 0.0
        self._leer_cursor()
        try:
            while True:
                if not XPending(d) and not self.forzar and not sucio:
                    # quieto después de movimiento: en 0,12 s mandar la imagen completa y nítida
                    espera = max(0.0, ultimo + 0.12 - time.time()) if borroso else 5
                    listos = select.select([fd, self._r], [], [], espera)[0]
                    if not listos and borroso:
                        sucio = nitido = True
                    if self._r in listos:
                        try:
                            os.read(self._r, 4096)
                        except OSError:
                            pass
                while XPending(d):
                    XNextEvent(d, C.byref(ev))
                    if ev.type == self.ev_dano:
                        sucio = True
                    elif ev.type == self.ev_cursor:
                        self._leer_cursor()
                if not (sucio or self.forzar):
                    continue
                falta = ultimo + 1.0 / max(1, self.fps) - time.time()
                if falta > 0:
                    time.sleep(falta)               # no más de fps cuadros por segundo
                    continue
                clave, self.forzar = self.forzar, False
                t0 = time.perf_counter()
                area = self._area()                     # (lo que cambie desde acá vuelve a avisar)
                ahora = time.time()
                grande = area > AREA_MOV
                # movimiento = dos cambios grandes seguidos; un cambio grande suelto (abrir una página) va nítido
                movimiento = grande and not clave and not nitido and ahora - ult_grande < 0.25
                if grande:
                    ult_grande = ahora
                XShmGetImage(d, self.root, self.img, 0, 0, 0xFFFFFFFF)
                sucio = False
                im, x = self.img.contents, self.x264
                t1 = time.perf_counter()
                ARGBToI420(im.data, im.bytes_per_line, x.y, self.w, x.u, self.w // 2, x.v, self.w // 2, self.w, self.h)
                t2 = time.perf_counter()
                if movimiento:
                    m = self.mov
                    I420Scale(x.y, self.w, x.u, self.w // 2, x.v, self.w // 2, self.w, self.h,
                              m.y, MOV_W, m.u, MOV_W // 2, m.v, MOV_W // 2, MOV_W, MOV_H, 2)
                    cl, self.clave_mov = self.clave_mov, False
                    datos, es_clave = m.cuadro(cl, QP_MOV)
                    tipo = 7 if es_clave else 8
                    borroso = True
                else:
                    datos, es_clave = x.cuadro(clave, QP_NITIDO)
                    tipo = 1 if es_clave else 2
                    borroso = False
                nitido = False
                ultimo = time.time()
                if DEPURAR:
                    if os.environ.get("PANTALLA_CADA") == "1":
                        log(f"tipo {tipo} área {area*100:.0f}% · {1000*(time.perf_counter()-t2):.1f} ms · {len(datos)/1024:.1f} KB")
                    self._medir(t1 - t0, t2 - t1, time.perf_counter() - t2, len(datos))
                if not datos:
                    continue
                if tipo == 1:
                    info = {"w": self.w, "h": self.h, "codec": codec_de(datos)}
                    if info != self.info:
                        self.info = info
                        emitir(3, json.dumps(info).encode())
                        if self.cursor:
                            emitir(4, self.cursor.encode())
                emitir(tipo, datos)
        except Exception as e:
            log(f"captura: {type(e).__name__}: {e}")
            os._exit(3)


# ------------------------------------------------------------------ mouse y teclado (XTEST)
MUERTAS = {"́": 0xfe51, "̀": 0xfe50, "̂": 0xfe52, "̃": 0xfe53, "̈": 0xfe57, "̧": 0xfe5b}
TECLAS = {"Enter": "Return", "Backspace": "BackSpace", "Tab": "Tab", "Escape": "Escape", "Delete": "Delete", "Insert": "Insert",
          "Home": "Home", "End": "End", "PageUp": "Prior", "PageDown": "Next", "ArrowUp": "Up", "ArrowDown": "Down",
          "ArrowLeft": "Left", "ArrowRight": "Right", "ContextMenu": "Menu", "CapsLock": "Caps_Lock", "Pause": "Pause",
          "PrintScreen": "Print", " ": "space", **{f"F{i}": f"F{i}" for i in range(1, 13)}}
MODS = {"shift": "Shift_L", "ctrl": "Control_L", "alt": "Alt_L", "altgr": "ISO_Level3_Shift", "meta": "Super_L"}


class Entrada(threading.Thread):
    def __init__(self, pantalla):
        super().__init__(daemon=True, name="entrada")
        self.cola = queue.Queue()
        self.p = pantalla
        try:
            subprocess.run(["setxkbmap", "latam"], timeout=5, stderr=subprocess.DEVNULL)
        except Exception:
            pass
        self.dpy = XOpenDisplay(None)
        self._mapear()

    def _mapear(self):
        d = self.dpy
        a, b = C.c_int(), C.c_int()
        XDisplayKeycodes(d, C.byref(a), C.byref(b))
        self.mapa, libres = {}, []
        for kc in range(a.value, b.value + 1):
            syms = [XkbKeycodeToKeysym(d, kc, 0, n) for n in range(4)]
            if not any(syms):
                libres.append(kc)
            for nivel, s in enumerate(syms):
                if s and s not in self.mapa:
                    self.mapa[s] = (kc, nivel)      # 0 = sola, 1 = shift, 2 = altgr, 3 = altgr+shift
        libres = [kc for kc in libres if kc >= 90]          # (las teclas bajas son las del teclado físico)
        for par in ("áÁ", "éÉ", "íÍ", "óÓ", "úÚ", "üÜ"):
            if libres and not all(ord(c) in self.mapa for c in par):
                kc = libres.pop(0)
                XChangeKeyboardMapping(d, kc, 2, (C.c_ulong * 2)(ord(par[0]), ord(par[1])), 1)
                self.mapa[ord(par[0])], self.mapa[ord(par[1])] = (kc, 0), (kc, 1)
        XSync(d, 0)
        time.sleep(0.1)
        self.libre = libres[-1] if libres else None
        self.mods = {k: XKeysymToKeycode(d, XStringToKeysym(v.encode())) for k, v in MODS.items()}

    @staticmethod
    def _sym(ch):
        o = ord(ch)
        if ch == "\n":
            return XStringToKeysym(b"Return")
        if ch == "\t":
            return XStringToKeysym(b"Tab")
        return o if 0x20 <= o <= 0xff else 0x01000000 + o

    def _tecla(self, kc, mods=()):
        d = self.dpy
        ms = [self.mods[m] for m in mods if self.mods.get(m)]
        for m in ms:
            XTestFakeKeyEvent(d, m, 1, 0)
        XTestFakeKeyEvent(d, kc, 1, 0)
        XTestFakeKeyEvent(d, kc, 0, 0)
        for m in reversed(ms):
            XTestFakeKeyEvent(d, m, 0, 0)

    def _char(self, ch):
        s = self._sym(ch)
        if s in self.mapa:
            kc, nivel = self.mapa[s]
            self._tecla(kc, {0: (), 1: ("shift",), 2: ("altgr",), 3: ("altgr", "shift")}[nivel])
            return
        desc = unicodedata.normalize("NFD", ch)
        if len(desc) == 2 and desc[1] in MUERTAS and MUERTAS[desc[1]] in self.mapa:      # á = ´ + a
            kc, nivel = self.mapa[MUERTAS[desc[1]]]
            self._tecla(kc, {0: (), 1: ("shift",), 2: ("altgr",), 3: ("altgr", "shift")}[nivel])
            self._char(desc[0])
            return
        if self.libre:            # cualquier otro carácter: se asigna a una tecla libre
            arr = (C.c_ulong * 1)(s)
            XChangeKeyboardMapping(self.dpy, self.libre, 1, arr, 1)
            XSync(self.dpy, 0)
            time.sleep(0.03)
            self._tecla(self.libre)
            XSync(self.dpy, 0)
            time.sleep(0.03)

    def _pegar(self, texto):
        if len(texto) > 200 or "\n" in texto:
            try:
                subprocess.run(["xclip", "-selection", "clipboard", "-in"], input=texto.encode("utf-8"),
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
                self._tecla(self.mapa.get(self._sym("v"), (0, 0))[0], ("ctrl",))
                return
            except Exception:
                pass
        for ch in texto:
            self._char(ch)

    def _copiado(self):
        """Después de Ctrl+C / Ctrl+X en el servidor: manda el texto copiado a la web."""
        time.sleep(0.25)
        try:
            r = subprocess.run(["xclip", "-selection", "clipboard", "-o"], capture_output=True, timeout=2)
            if r.returncode == 0 and r.stdout and len(r.stdout) < 500_000:
                emitir(6, r.stdout)
        except Exception:
            pass

    def run(self):
        d = self.dpy
        while True:
            evs = self.cola.get()
            for e in evs:
                try:
                    t = e[0]
                    if t == "m":
                        XTestFakeMotionEvent(d, -1, int(e[1]), int(e[2]), 0)
                    elif t in ("d", "u"):
                        XTestFakeMotionEvent(d, -1, int(e[2]), int(e[3]), 0)
                        if t == "d":
                            sost = [self.mods[m] for m in (e[4] if len(e) > 4 else []) if self.mods.get(m)]
                            for m in sost:
                                XTestFakeKeyEvent(d, m, 1, 0)
                            self._sostenidas = sost
                        XTestFakeButtonEvent(d, int(e[1]), 1 if t == "d" else 0, 0)
                        XFlush(d)
                        time.sleep(0.004)
                        if t == "u":
                            for m in reversed(getattr(self, "_sostenidas", [])):
                                XTestFakeKeyEvent(d, m, 0, 0)
                            self._sostenidas = []
                    elif t == "w":
                        XTestFakeMotionEvent(d, -1, int(e[3]), int(e[4]), 0)
                        for n, b_mas, b_menos in ((int(e[2]), 5, 4), (int(e[1]), 7, 6)):
                            for _ in range(min(abs(n), 15)):
                                b = b_mas if n > 0 else b_menos
                                XTestFakeButtonEvent(d, b, 1, 0)
                                XTestFakeButtonEvent(d, b, 0, 0)
                    elif t == "k":
                        nombre, mods = str(e[1]), [m for m in (e[2] if len(e) > 2 else []) if m in MODS]
                        s = XStringToKeysym(TECLAS[nombre].encode()) if nombre in TECLAS else (self._sym(nombre) if len(nombre) == 1 else 0)
                        kc, nivel = self.mapa.get(s, (0, 0))
                        if kc:
                            if nivel in (1, 3) and "shift" not in mods:
                                mods = mods + ["shift"]
                            if nivel in (2, 3) and "altgr" not in mods:
                                mods = mods + ["altgr"]
                            self._tecla(kc, mods)
                            if nombre.lower() in ("c", "x") and "ctrl" in mods:
                                XFlush(d)
                                threading.Thread(target=self._copiado, daemon=True).start()
                    elif t == "t":
                        for ch in str(e[1])[:2000]:
                            self._char(ch)
                    elif t == "p":
                        self._pegar(str(e[1])[:200_000])
                except Exception as ex:
                    log(f"entrada {e[:1]}: {type(ex).__name__}: {ex}")
            XFlush(d)


def main():
    fps = FPS_MAX
    if "--fps" in sys.argv:
        fps = int(sys.argv[sys.argv.index("--fps") + 1])
    try:
        pantalla = Pantalla(fps)
        entrada = Entrada(pantalla)
    except Exception as e:
        log(f"no pude iniciar: {type(e).__name__}: {e}")
        sys.exit(2)
    pantalla.start()
    entrada.start()
    for linea in sys.stdin:                 # hasta que el agente cierre la entrada
        try:
            o = json.loads(linea)
        except Exception:
            continue
        if o.get("k"):
            pantalla.pedir_clave()
        if o.get("fps"):
            pantalla.fps = max(1, min(FPS_MAX, int(o["fps"])))
        if o.get("e"):
            entrada.cola.put(o["e"])
    os._exit(0)


if __name__ == "__main__":
    main()
