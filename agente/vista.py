"""
Ventana remota EN VIVO por HTTP: ver y manejar el navegador del agente desde la web.

- La web abre una transmisión (GET /api/vista/stream) y el agente le va mandando una imagen
  nueva cada vez que la pantalla cambia (hasta ~8 por segundo). Es HTTP común, así que pasa
  por Vercel y por las redes de oficina (no usa websockets).
- Los clics, teclas y texto llegan por POST /api/vista/accion y se hacen en orden.

Playwright (modo sync) no se puede usar desde varios hilos: un hilo propio de la "vista" tiene
su conexión al navegador, atiende las acciones en orden y, mientras haya alguien mirando,
saca las fotos.
"""
import base64
import hashlib
import queue
import threading
import time

_COLA = queue.Queue()
_HILO = None
_LOCK = threading.Lock()
_CDP = {}            # página → sesión CDP (para capturar rápido)
_IDS = {}            # página → id de pestaña

# transmisión: último cuadro publicado + aviso a quienes esperan
_COND = threading.Condition()
_CUADRO = {"seq": 0, "img": b"", "meta": {}}
_ESTADO = {"tab": "", "hasta": 0.0, "actividad": 0.0, "hash": "", "forzar": False, "uso": 0.0,
           "pedida": "", "ocupado": 0.0}
_GEN = {"n": 0}     # generación del hilo de la vista: si uno se cuelga, se larga otro y el viejo se retira
SOLTAR_TRAS = 15    # segundos sin nadie mirando: se suelta la conexión al navegador (ver _trabajador)
TRABADO_TRAS = 50   # segundos en una sola operación = hilo colgado (ej. foto de una pestaña que no se dibuja)

# teclas permitidas desde la web
TECLAS = {"Enter": "Enter", "Tab": "Tab", "ShiftTab": "Shift+Tab", "Backspace": "Backspace",
          "Escape": "Escape", "Delete": "Delete", "ArrowUp": "ArrowUp", "ArrowDown": "ArrowDown",
          "ArrowLeft": "ArrowLeft", "ArrowRight": "ArrowRight", "SelectAll": "Control+a",
          "Home": "Home", "End": "End", "PageUp": "PageUp", "PageDown": "PageDown"}
ANCHO_MAX = 1280
CALIDAD = 50
RAPIDO, LENTO = 0.12, 0.35      # segundos entre fotos: después de actuar / en reposo


# ------------------------------------------------------------------ hilo de la vista
def _trabajador(gen):
    from playwright.sync_api import sync_playwright
    import navegador
    pw = sync_playwright().start()
    browser = None
    proxima = 0.0
    while True:
        if gen != _GEN["n"]:
            # este hilo quedó colgado y ya lo reemplazó otro: se retira sin tocar nada más
            try:
                if browser is not None:
                    browser.close()
            except Exception:
                pass
            return
        _ESTADO["ocupado"] = 0.0
        mirando = time.time() < _ESTADO["hasta"]
        try:
            t = _COLA.get(timeout=0.03 if mirando else 1.0)    # None = solo despertar
        except queue.Empty:
            t = None
        if t is None and not mirando:
            # Nadie mirando: al rato se suelta la conexión. Si no, Playwright va acumulando miles de
            # avisos de las páginas (Outlook no para) y la próxima foto tarda segundos en salir.
            if browser is not None and time.time() - _ESTADO["uso"] > SOLTAR_TRAS:
                try:
                    browser.close()      # conectado por CDP: solo se desconecta, el navegador sigue abierto
                except Exception:
                    pass
                browser = None
                _CDP.clear()
                _IDS.clear()
                _ESTADO["frente"] = ""
            continue
        _ESTADO["uso"] = time.time()
        try:
            if browser is None or not browser.is_connected():
                _CDP.clear()
                _IDS.clear()
                navegador.abrir_chrome()
                browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{navegador.PUERTO_CDP}")
            ctx = browser.contexts[0] if browser.contexts else browser.new_context()
        except Exception as e:
            if t is not None:
                t["res"]["error"] = f"{type(e).__name__}: {str(e)[:200]}"
                t["res"]["listo"].set()
            browser = None
            time.sleep(1)
            continue
        if t is not None:
            _ESTADO["ocupado"] = time.time()
            try:
                t["res"]["valor"] = t["fn"](ctx)
            except Exception as e:
                t["res"]["error"] = f"{type(e).__name__}: {str(e)[:200]}"
            finally:
                t["res"]["listo"].set()
            _ESTADO["ocupado"] = 0.0
            _ESTADO["actividad"] = time.time()
            _ESTADO["forzar"] = True
        if gen != _GEN["n"]:
            continue
        if time.time() < _ESTADO["hasta"]:
            ahora = time.time()
            if _ESTADO["forzar"] or ahora >= proxima:
                _ESTADO["forzar"] = False
                _ESTADO["ocupado"] = time.time()
                try:
                    _publicar(ctx)
                except Exception:
                    _CDP.clear()
                _ESTADO["ocupado"] = 0.0
                rapido = (time.time() - _ESTADO["actividad"]) < 4
                proxima = time.time() + (RAPIDO if rapido else LENTO)


def _ejecutar(fn, timeout=30):
    _arrancar()
    res = {"listo": threading.Event()}
    _COLA.put({"fn": fn, "res": res})
    if not res["listo"].wait(timeout):
        raise RuntimeError("La ventana remota no respondió a tiempo")
    if "error" in res:
        raise RuntimeError(res["error"])
    return res.get("valor")


def _arrancar():
    """Arranca el hilo de la vista; si el que hay quedó colgado (una operación de más de TRABADO_TRAS
    segundos), larga uno nuevo con su propia conexión: así la Ventana remota nunca queda muerta."""
    global _HILO
    with _LOCK:
        vivo = _HILO is not None and _HILO.is_alive()
        ocupado = _ESTADO.get("ocupado") or 0.0
        if vivo and ocupado and time.time() - ocupado > TRABADO_TRAS:
            vivo = False
            _ESTADO["ocupado"] = 0.0
            _CDP.clear()
            _IDS.clear()
            _ESTADO["frente"] = ""
        if not vivo:
            _GEN["n"] += 1
            _HILO = threading.Thread(target=_trabajador, args=(_GEN["n"],), name=f"vista{_GEN['n']}", daemon=True)
            _HILO.start()


# ------------------------------------------------------------------ pestañas y fotos
def _id(ctx, pg):
    tid = _IDS.get(pg)
    if tid:
        return tid
    try:
        s = ctx.new_cdp_session(pg)
        tid = s.send("Target.getTargetInfo")["targetInfo"]["targetId"]
        s.detach()
    except Exception:
        tid = f"p{id(pg)}"
    _IDS[pg] = tid
    return tid


def _paginas(ctx):
    """[(id estable de la pestaña, página)] en el orden del navegador."""
    return [(_id(ctx, pg), pg) for pg in ctx.pages if not pg.is_closed()]


def _pagina(ctx, tid):
    """La pestaña pedida; si no se pide o ya no existe: la que se está mirando o la que está al frente."""
    ps = _paginas(ctx)
    for buscado in (tid, _ESTADO.get("tab"), _tab_activa()):
        if buscado:
            for t, pg in ps:
                if t == buscado:
                    return pg
    if ps:
        return ps[0][1]
    return ctx.new_page()


def _a_jpeg(png, calidad=CALIDAD, ancho_max=ANCHO_MAX):
    """PNG → JPEG liviano (con Pillow). OJO: no se le pide JPEG al navegador porque el Chromium
    para ARM del servidor arma esas imágenes rotas; en PNG salen bien."""
    try:
        import io
        from PIL import Image
        im = Image.open(io.BytesIO(png)).convert("RGB")
        if im.width > ancho_max:
            im = im.resize((ancho_max, round(im.height * ancho_max / im.width)), Image.BILINEAR)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=max(20, min(int(calidad), 85)))
        return buf.getvalue(), "image/jpeg"
    except Exception:
        return png, "image/png"


def _visible(pg):
    try:
        return pg.evaluate("() => document.visibilityState") == "visible"
    except Exception:
        return False


def _png(ctx, pg):
    """Foto de la pestaña. Solo si se está dibujando (al frente): a una pestaña de fondo Chrome no le
    saca la foto nunca y el pedido por CDP no tiene límite de tiempo (dejaba colgada la vista)."""
    if not _visible(pg):
        try:
            pg.bring_to_front()
            pg.wait_for_timeout(150)
        except Exception:
            pass
        if not _visible(pg):
            return pg.screenshot(type="png", timeout=8000)      # con límite: si no sale, error y sigue
    try:
        s = _CDP.get(pg)
        if s is None:
            s = _CDP[pg] = ctx.new_cdp_session(pg)
        return base64.b64decode(s.send("Page.captureScreenshot", {"format": "png", "optimizeForSpeed": True})["data"])
    except Exception:
        _CDP.pop(pg, None)
        return pg.screenshot(type="png", timeout=8000)


def _capturar(ctx, pg, calidad=CALIDAD, previo=""):
    ancho, alto = pg.evaluate("() => [window.innerWidth, window.innerHeight]")
    png = _png(ctx, pg)
    huella = hashlib.md5(png).hexdigest()[:16]
    if previo and previo == huella:
        return {"igual": True, "hash": huella, "ancho": ancho, "alto": alto}
    img, tipo = _a_jpeg(png, calidad)
    return {"img": img, "tipo": tipo, "hash": huella, "ancho": ancho, "alto": alto}


def _tab_activa():
    """Id de la pestaña que está al frente en el navegador (Chrome la lista primera en /json/list)."""
    try:
        import json
        import urllib.request
        import navegador
        with urllib.request.urlopen(f"http://127.0.0.1:{navegador.PUERTO_CDP}/json/list", timeout=2) as r:
            for t in json.loads(r.read().decode("utf-8")):
                if t.get("type") == "page":
                    return t.get("id", "")
    except Exception:
        pass
    return ""


def _arreglar_login(pg):
    """Si el login de Buenos Aires Ciudad quedó abierto mucho tiempo, al entrar SADE/GEDO devuelven
    «400 Bad Request» (oidc_callback): la sesión igual quedó iniciada, así que se vuelve a la aplicación."""
    try:
        u = pg.url or ""
        if "oidc_callback" in u and "400" in (pg.title() or ""):
            pg.goto("https://eut-pr.apps.buenosaires.gob.ar/gedo-web/" if "eut-pr" in u
                    else "https://eue-pr.apps.buenosaires.gob.ar/expedientes-web/", wait_until="domcontentloaded")
    except Exception:
        pass


def _publicar(ctx):
    """Saca la foto de la pestaña que está AL FRENTE en el navegador y, si cambió, la publica.
    Sigue al frente (lo que esté haciendo el agente o lo que elijas en la web): no se fuerza otra
    pestaña, porque Chrome no dibuja las de fondo y además le cambiaría la pestaña a un trabajo."""
    pedida = _ESTADO.get("pedida") or ""
    if pedida:                                   # la web eligió otra pestaña: se la trae al frente una vez
        _ESTADO["pedida"] = ""
        try:
            _pagina(ctx, pedida).bring_to_front()
        except Exception:
            pass
    pg = _pagina(ctx, _tab_activa())
    _arreglar_login(pg)
    tid = _id(ctx, pg)
    if tid != _ESTADO["tab"]:
        _ESTADO["hash"] = ""                     # otra pestaña: mandar la foto aunque sea igual
    cap = _capturar(ctx, pg, previo=_ESTADO["hash"])
    if cap.get("igual"):
        return
    _ESTADO["hash"] = cap["hash"]
    _ESTADO["tab"] = tid
    try:
        titulo = pg.title()
    except Exception:
        titulo = ""
    meta = {"ancho": cap["ancho"], "alto": cap["alto"], "id": tid, "url": pg.url[:400],
            "titulo": (titulo or pg.url)[:90], "pestanias": len(ctx.pages), "tipo": cap["tipo"]}
    with _COND:
        _CUADRO["seq"] += 1
        _CUADRO["img"] = cap["img"]
        _CUADRO["meta"] = meta
        _COND.notify_all()


# ------------------------------------------------------------------ transmisión (la usa agente.py)
def mirar(tab=""):
    """Alguien abrió (o sigue con) la transmisión: seguir sacando fotos unos segundos más."""
    _arrancar()
    if tab and tab != _ESTADO["tab"]:
        _ESTADO["pedida"] = tab
        _ESTADO["hash"] = ""
    _ESTADO["hasta"] = time.time() + 6
    _ESTADO["uso"] = time.time()


def nueva_mirada(tab=""):
    """Al conectarse una transmisión: mandar enseguida la pantalla actual (aunque no haya cambiado)."""
    mirar(tab)
    _ESTADO["hash"] = ""
    _ESTADO["forzar"] = True
    _COLA.put(None)          # despertar al hilo de la vista ya (no esperar hasta 1 s)
    with _COND:
        return _CUADRO["seq"]


def esperar_cuadro(ultimo, timeout=2.0):
    """Espera un cuadro más nuevo que `ultimo`. Devuelve (seq, img, meta) o None si no hubo cambios."""
    with _COND:
        if _CUADRO["seq"] <= ultimo:
            _COND.wait(timeout)
        if _CUADRO["seq"] > ultimo:
            return _CUADRO["seq"], _CUADRO["img"], dict(_CUADRO["meta"])
    return None


# ------------------------------------------------------------------ pedidos de la web
def pestanias():
    def f(ctx):
        res = []
        for t, pg in _paginas(ctx):
            try:
                titulo = pg.title()
            except Exception:
                titulo = ""
            res.append({"id": t, "titulo": (titulo or pg.url)[:90], "url": pg.url[:300],
                        "activa": t == _ESTADO["tab"]})
        return res
    return _ejecutar(f)


def captura(tid, calidad=CALIDAD, previo=""):
    return _ejecutar(lambda ctx: _capturar(ctx, _pagina(ctx, tid), calidad, previo))


def accion(tid, d, con_captura=False):
    """Hace la acción en el navegador del servidor. La pantalla nueva llega por la transmisión
    (o, si se pide, en la respuesta)."""
    tipo = str(d.get("tipo") or "")

    def ir(pg, url):
        url = str(url or "").strip()
        pg.goto(url if "://" in url else "https://" + url, wait_until="domcontentloaded")

    def f(ctx):
        if tipo == "nueva":
            pg = ctx.new_page()
            if str(d.get("url") or "").strip():
                ir(pg, d.get("url"))
            pg.bring_to_front()
        else:
            pg = _pagina(ctx, tid)
            if tipo == "click":
                pg.bring_to_front()
                pg.mouse.click(float(d["x"]), float(d["y"]))
            elif tipo == "texto":
                pg.keyboard.type(str(d.get("texto") or ""), delay=5)
            elif tipo == "tecla":
                pg.keyboard.press(TECLAS.get(str(d.get("tecla")), "Enter"))
            elif tipo == "scroll":
                pg.mouse.move(float(d.get("x", 400)), float(d.get("y", 300)))
                pg.mouse.wheel(0, float(d.get("dy", 400)))
            elif tipo == "ir":
                ir(pg, d.get("url"))
            elif tipo == "atras":
                pg.go_back(wait_until="domcontentloaded")
            elif tipo == "recargar":
                pg.reload(wait_until="domcontentloaded")
            elif tipo == "cerrar":
                if len(ctx.pages) > 1:
                    pg.close()
                    pg = ctx.pages[-1]
                    pg.bring_to_front()
            elif tipo == "activar":
                pg.bring_to_front()
            else:
                raise ValueError("acción desconocida")
        _ESTADO["tab"] = _id(ctx, pg)          # la transmisión sigue a la pestaña que quedó a la vista
        if not con_captura:
            return {"ok": True, "id": _ESTADO["tab"]}
        if tipo in ("click", "tecla", "texto", "scroll"):
            pg.wait_for_timeout(300)
        cap = _capturar(ctx, pg)
        cap["id"] = _ESTADO["tab"]
        return {"ok": True, "id": _ESTADO["tab"], "captura": cap}
    return _ejecutar(f, timeout=45)
