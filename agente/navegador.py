"""
Navegador propio del Notificador (Chrome con un perfil separado).

- Se abre un Chrome "normal" con un perfil solo para el notificador
  (ahí iniciás sesión UNA vez en Outlook web y en GEDO, y queda guardada).
- El agente se conecta a ese Chrome por el puerto de depuración (CDP)
  usando Playwright, y desde ahí maneja las pestañas como si fueras vos.
"""
import glob
import os
import re
import subprocess
import time
import urllib.request

from rutas import BASE, PERFIL_CHROME

PUERTO_CDP = int(os.environ.get("NOTIFICADOR_CDP") or 9333)

URL_OUTLOOK = "https://outlook.office.com/mail/"
URL_GEDO = "https://eut-pr.apps.buenosaires.gob.ar/gedo-web/"

_CHROME = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
]
_EDGE = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]


WINDOWS = os.name == "nt"
if not WINDOWS:   # servidor Linux (nube)
    _CHROME = ["/usr/bin/google-chrome", "/usr/bin/google-chrome-stable", "/opt/google/chrome/chrome"]
    _EDGE = []


def _chromium_propio():
    """Chromium de Playwright: el del servidor en la nube, o el que se usa cuando la empresa
    bloquea el control de Chrome y Edge (a ese navegador no le aplican sus políticas)."""
    carpetas = [os.path.join(BASE, "navegador"), os.path.expandvars(r"%LOCALAPPDATA%\ms-playwright"),
                os.path.expanduser("~/.cache/ms-playwright")]
    for d in carpetas:
        exes = glob.glob(os.path.join(d, "chromium-*", "chrome-win*", "chrome.exe")) + \
               glob.glob(os.path.join(d, "chromium-*", "chrome-linux*", "chrome"))
        for exe in sorted(exes, reverse=True):
            return exe
    return None


def candidatos():
    """[(nombre, ejecutable, perfil)] en orden de preferencia: el que anduvo la última vez,
    o el elegido en Ajustes ("navegador"), y después Chrome → Edge → Chromium propio."""
    import config
    cfg = config.cargar()
    grupos = {
        "chrome": [c for c in _CHROME if os.path.exists(c)][:1],
        "edge": [c for c in _EDGE if os.path.exists(c)][:1],
        "chromium": [c for c in [_chromium_propio()] if c],
    }
    pref = (cfg.get("navegador") or "auto").lower()
    orden = [pref] if pref in grupos else ([cfg.get("navegador_usado")] if cfg.get("navegador_usado") in grupos else [])
    orden += [g for g in ("chrome", "edge", "chromium") if g not in orden]
    # cada navegador con su propio perfil (el de Chrome es el de siempre)
    perfiles = {"chrome": PERFIL_CHROME, "edge": PERFIL_CHROME + "-edge", "chromium": PERFIL_CHROME + "-chromium"}
    return [(g, exe, perfiles[g]) for g in orden for exe in grupos[g]]


def ejecutable_chrome():
    c = candidatos()
    if not c:
        raise RuntimeError("No encontré Google Chrome, Microsoft Edge ni el navegador propio del notificador.")
    return c[0][1]


def pausa(page, segundos):
    """Espera dejando que Playwright procese lo que pasa en el navegador.

    OJO: con time.sleep, Playwright no se entera de nada: page.url y la lista de pestañas
    quedan congeladas (por eso el agente no veía que ya habías iniciado sesión en SADE)."""
    try:
        if page is not None and not page.is_closed():
            page.wait_for_timeout(int(segundos * 1000))
            return
    except Exception:
        pass
    time.sleep(segundos)


# ------------------------------------------------------------------ trabajo que se traba, trabajo que se descarta
class Cancelado(BaseException):
    """El usuario descartó el trabajo. No hereda de Exception a propósito: así ningún «except Exception» del camino se
    la puede tragar, y después de un «Descartar» no se envía, no se firma y no se agenda nada más."""


class Descartado(Cancelado):
    """El trabajo se trabó (nadie inició sesión, el servidor está caído, nadie contestó) y se descarta solo."""


def limite_espera():
    """Cuánto puede estar trabado un trabajo, en segundos, antes de descartarse («descartar_min» en Ajustes)."""
    import config
    try:
        minutos = float(config.cargar().get("descartar_min") or 10)
    except (TypeError, ValueError):
        minutos = 10
    return min(max(minutos, 3), 60) * 60


def ultimo_control(t):
    """Justo antes de lo que no se puede deshacer (enviar, firmar, caratular, hacer el pase): corta si el trabajo se
    descartó o si lo pedido ya quedó viejo."""
    f = getattr(t, "permiso", None) or getattr(t, "revisar_cancelacion", None)
    if f:
        f()


def avisar_espera(t, msg):
    """Marca el paso como «esperando al usuario» (✋ en la web); si no se puede, solo lo anota."""
    (getattr(t, "esperando", None) or t.anotar)(msg)


def fin_espera(t):
    f = getattr(t, "seguir", None)
    if f:
        f()


class Espera:
    """Una espera por algo de afuera: que inicies sesión o que vuelva un servidor. Avisa en la web, se puede descartar
    en cualquier momento y nunca pasa del límite (ahí el trabajo se descarta solo)."""

    def __init__(self, t, sistema):
        margen = getattr(t, "margen", None)
        self.t, self.sistema = t, sistema
        self.limite = margen() if margen else limite_espera()
        self.van, self.aviso, self.login = 0.0, "", False

    def avisar(self, msg, login=False):
        if msg != self.aviso:
            avisar_espera(self.t, msg)
            self.aviso, self.login = msg, login
        self._vence()

    def _vence(self, usando=False):
        self.t.vence = time.time() + max(0, self.limite + (300 if usando else 0) - self.van)    # la web muestra cuánto falta

    def vuelta(self, page, segundos=1.5):
        """Una vuelta de la espera (pausa incluida)."""
        respiro = getattr(self.t, "respiro", None) or (lambda s, sistema="": self.t.revisar_cancelacion())
        pausa(page, segundos)                   # no time.sleep: así page.url se actualiza
        self.van += segundos
        usando = respiro(segundos, self.sistema)
        if self.aviso:
            self._vence(usando)
        # si en ese momento estás usando la Ventana remota (por ejemplo, entrando), no se corta justo ahí
        if self.van > self.limite + (300 if usando else 0):
            minutos = round(self.van / 60)
            raise Descartado((f"nadie inició sesión en {self.sistema}" if self.login else
                              f"{self.sistema} no respondió") + f" en {minutos} minutos")

    def termino(self, msg):
        if self.aviso:
            fin_espera(self.t)
            self.t.anotar(msg)
            tocar = getattr(self.t, "tocar", None)
            if self.login and tocar:
                tocar()                          # iniciaste sesión: estás ahí, el reloj arranca de nuevo


# El cartel que muestra el navegador cuando el servidor de SADE/GEDO (o el de Microsoft o Google) no anda
RX_CAIDO = re.compile(r"\b(50[0234])\b\W{0,3}\s*(?:-|–|:)?\s*(?:error|service|bad|gateway|internal|temporar)|"
                      r"service (?:temporarily )?unavailable|bad gateway|gateway time-?out|internal server error|"
                      r"application is not available|(?:servicio|sistema|sitio) (?:temporalmente )?(?:no disponible|fuera de servicio|en mantenimiento)", re.I)


def caido(page):
    """Si la pestaña muestra el cartel de un servidor caído («503 Service Unavailable»…), su código; si no, ""."""
    try:
        if (page.url or "").startswith("chrome-error:"):
            return "sin conexión"
        texto = page.evaluate("""() => {
            const b = document.body ? (document.body.innerText || '') : '';
            return (document.title || '') + '\\n' + (b.length < 2500 ? b : ''); }""") or ""
    except Exception:
        return ""
    return _codigo_caido(texto)


def _codigo_caido(texto):
    m = RX_CAIDO.search(texto or "")
    if not m:
        return ""
    n = m.group(1) or (re.search(r"\b50[0234]\b", texto) or [""])[0]
    return f"error {n}" if n else "fuera de servicio"


def responde(url, timeout=10):
    """¿El servidor atiende? Lo pregunta por afuera del navegador, sin sesión: "" si anda, o qué le pasa («error 503»)."""
    import urllib.error
    pedido = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "text/html"})

    class SinSeguir(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):     # el salto al inicio de sesión ya dice que está vivo
            return None
    try:
        with urllib.request.build_opener(SinSeguir).open(pedido, timeout=timeout):
            return ""
    except urllib.error.HTTPError as e:
        return f"error {e.code}" if e.code in (500, 502, 503, 504) else ""
    except Exception as e:
        return "" if re.search(r"ssl|certificate", str(e), re.I) else "no contesta"    # contestó: no está caído


def sade_caido():
    """GEDO y Expediente Electrónico: cuál está caído ahora («GEDO (error 503)»), o "" si los dos atienden."""
    mal = []
    for nombre, url in (("GEDO", URL_GEDO), ("Expediente Electrónico", URL_EE)):
        que = responde(url) and responde(url)    # dos veces: un tropezón suelto no cuenta
        if que:
            mal.append(f"{nombre} ({que})")
    return " y ".join(mal)


def ir(page, url):
    """Pide una página sin romperse si el servidor no contesta (el que llama espera y reintenta). True si cargó."""
    try:
        page.goto(url, wait_until="domcontentloaded")
        return True
    except Exception as e:
        if page.is_closed():
            raise
        return "interrupted by another navigation" in str(e)      # saltó sola a otra página (el login): es normal


RX_LOGIN_SADE = re.compile(r"identidad-gcaba|cas-pr|cas\.buenosaires", re.I)


def esperar_sade(page, t, nombre, url, listo):
    """Espera a que la pestaña muestre `nombre` (GEDO o Expediente Electrónico) con la sesión iniciada y la devuelve.
    `listo(page)`: ¿ya está la pantalla de trabajo? Mientras tanto:
      - si pide iniciar sesión, trae el login al frente (así se ve en la Ventana remota) y avisa con ✋;
      - si el servidor del Gobierno está caído (503…), lo dice y prueba de nuevo cada 20 segundos;
      - si quedó en otra página (el «Bad Request» del login viejo, en blanco…), la vuelve a pedir.
    No usa otras pestañas: con la sesión vencida siguen mostrando la pantalla vieja."""
    e, mia = Espera(t, nombre), _id(page)
    otros_login, ultima_url, desde, pedida = set(), None, time.time(), time.time()
    while True:
        if page.is_closed():
            page = page.context.new_page()
            ir(page, url)
            pedida, mia = time.time(), _id(page)
        if listo(page):
            e.termino(f"{nombre}: sesión iniciada, sigo." if e.login else f"{nombre}: volvió a andar, sigo.")
            return page
        u = page.url or ""
        if u != ultima_url:
            ultima_url, desde = u, time.time()
        quieta = time.time() - desde                # hace cuánto que está en esta página
        abiertas = _abiertas()                      # logins en OTRAS pestañas (también las que Playwright no ve)
        ahora = {x["id"] for x in abiertas if x["id"] != mia and RX_LOGIN_SADE.search(x["url"])}
        codigo = caido(page)
        if codigo:
            e.avisar(f"⏳ {nombre} está caído ({codigo}): es el servidor del Gobierno, no tu sesión. Pruebo de nuevo "
                     "cada 20 segundos y, si vuelve, sigo.")
            volver = time.time() - pedida > 20
        elif RX_LOGIN_SADE.search(u):
            # (el paso automático entre SADE y GEDO también muestra el login unos segundos: eso no es para vos)
            if quieta > 7 and not (e.aviso and e.login):
                try:
                    if not (abiertas and abiertas[0]["id"] in ahora):     # (si adelante ya hay un login, puede que estés ahí)
                        page.bring_to_front()
                except Exception:
                    pass
                e.avisar(f"✋ {nombre} pide iniciar sesión: hacelo en la Ventana remota (espero).", login=True)
            volver = bool(otros_login - ahora)      # se inició sesión en otra pestaña → se recarga esta
        else:
            propia = url.split("/")[2] in u and "oidc_callback" not in u
            if propia and quieta > 20 and not e.aviso:
                e.avisar(f"⏳ {nombre} está tardando en responder: sigo probando.")
            volver = "oidc_callback" in u or quieta > (40 if propia else 12)
        if volver:
            ir(page, url)
            ultima_url, desde, pedida = page.url, time.time(), time.time()
        otros_login = ahora
        e.vuelta(page)


def chrome_activo():
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{PUERTO_CDP}/json/version", timeout=1.5) as r:
            return r.status == 200
    except Exception:
        return False


def abrir_chrome(urls=None):
    """Abre la ventana del notificador (si no está abierta) y espera a que responda.
    Si un navegador no deja que el agente lo maneje (política de la empresa), prueba el siguiente."""
    if chrome_activo():
        return
    cands = candidatos()
    if not cands:
        raise RuntimeError("No encontré Google Chrome, Microsoft Edge ni el navegador propio del notificador.")
    probados = []
    for nombre, exe, perfil in cands:
        os.makedirs(perfil, exist_ok=True)
        args = [
            exe,
            f"--remote-debugging-port={PUERTO_CDP}",
            f"--user-data-dir={perfil}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-session-crashed-bubble",
            "--hide-crash-restore-bubble",
            "--disable-features=ChromeWhatsNewUI,PrivacySandboxSettings4,Prerender2",      # (ver `invisibles`)
            "--start-maximized",
        ]
        if not WINDOWS:   # servidor: pantalla virtual, en castellano, sin llavero del sistema
            # --disable-smooth-scrolling: sin placa de video la animación gasta 3 veces más CPU y no suma cuadros
            args += ["--lang=es-419", "--password-store=basic", "--disable-smooth-scrolling", "--window-position=0,0", "--window-size=1600,1000"]
        args += list(urls or [])
        if WINDOWS:
            # DETACHED: el navegador sigue abierto aunque se cierre el agente
            flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
            proc = subprocess.Popen(args, creationflags=flags, close_fds=True)
        else:
            proc = subprocess.Popen(args, start_new_session=True, close_fds=True,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(40):
            if chrome_activo():
                _recordar(nombre)
                return
            time.sleep(0.5)
        probados.append(nombre)
        try:
            proc.kill()      # no respondió: probablemente la empresa bloquea que lo maneje un programa
        except Exception:
            pass
    raise RuntimeError("Ningún navegador dejó que el agente lo maneje (" + ", ".join(probados) +
                       "). Si es la PC del trabajo, volvé a correr el instalador: instala un navegador propio.")


def _recordar(nombre):
    try:
        import config
        if config.cargar().get("navegador_usado") != nombre:
            config.guardar({"navegador_usado": nombre})
    except Exception:
        pass


def abrir_url(url):
    """Abre (o enfoca) una pestaña con esa URL en el Chrome del notificador."""
    if not chrome_activo():
        abrir_chrome([url])
        return
    import json
    # la misma aplicación aunque esté en su página de inicio de sesión (si no, cada pedido abría otra
    # pestaña de login: el 9/12 quedaron 7 abiertas)
    if "buenosaires.gob.ar" in url:
        misma = re.compile(r"buenosaires\.gob\.ar|gcba\.gob\.ar")
    elif "outlook" in url:
        misma = re.compile(r"outlook\.|microsoftonline|login\.live")
    else:
        misma = None
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{PUERTO_CDP}/json/list", timeout=2) as r:
            for t in json.loads(r.read().decode("utf-8")):
                u = t.get("url", "")
                if t.get("type") == "page" and (u.startswith(url) or (misma and misma.search(u))):
                    urllib.request.urlopen(f"http://127.0.0.1:{PUERTO_CDP}/json/activate/{t['id']}", timeout=2)
                    return
    except Exception:
        pass
    req = urllib.request.Request(f"http://127.0.0.1:{PUERTO_CDP}/json/new?{url}", method="PUT")
    urllib.request.urlopen(req, timeout=3)


def conectar(pw):
    """Devuelve (browser, context) del Chrome del notificador, abriéndolo si hace falta."""
    abrir_chrome()
    browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{PUERTO_CDP}")
    ctx = browser.contexts[0] if browser.contexts else browser.new_context()
    return browser, ctx


# GEDO y Expediente Electrónico usan LA MISMA pestaña: con dos abiertas, SADE termina cerrando la sesión
# (cada pantalla revisa sola si sigue siendo la única y, si no, vuelve al inicio de sesión).
_SADE = ("eut-pr.apps.buenosaires.gob.ar", "eue-pr.apps.buenosaires.gob.ar", "eu-pr.apps.buenosaires.gob.ar",
         "identidad-gcaba.apps.buenosaires.gob.ar", "cas-pr.apps.buenosaires.gob.ar", "cas.buenosaires.gob.ar")
_DOMINIOS = {
    "outlook": ("outlook.office.com", "outlook.cloud.microsoft", "outlook.office365.com", "login.microsoftonline.com"),
    "gedo": _SADE,
    "expediente": _SADE,
}
URL_EE = "https://eue-pr.apps.buenosaires.gob.ar/expedientes-web/"
_INICIO = {"outlook": URL_OUTLOOK, "gedo": URL_GEDO, "expediente": URL_EE}


def _abiertas():
    """Todas las pestañas según el propio navegador (la de adelante, primera): [{"id", "url", …}]."""
    import json
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{PUERTO_CDP}/json/list", timeout=2) as r:
            return [x for x in json.loads(r.read().decode("utf-8")) if x.get("type") == "page"]
    except Exception:
        return []


def _id(page):
    """El identificador de esa pestaña en el navegador, o ""."""
    try:
        s = page.context.new_cdp_session(page)
        try:
            return s.send("Target.getTargetInfo")["targetInfo"]["targetId"]
        finally:
            s.detach()
    except Exception:
        return ""


def invisibles(ctx, cual="gedo"):
    """Pestañas de esa aplicación que están abiertas pero el agente no puede manejar: [{"id", "url"}].

    Pasa al entrar desde un favorito mientras el agente está desconectado: Chrome carga la página por adelantado, la
    pestaña cambia de identificador y Playwright la ve sin dirección. El 16/12 eso dejó dos pestañas de SADE abiertas
    (SADE admite una) y al agente pidiendo iniciar sesión cuando ya habías entrado."""
    if all(pg.url for pg in ctx.pages):
        return []
    vistas = [_id(pg) for pg in ctx.pages if pg.url]
    if "" in vistas:                                       # una no contestó: no se sabe cuál es cuál
        return []
    return [x for x in _abiertas() if x["id"] not in vistas and any(d in x["url"] for d in _DOMINIOS[cual])]


def _cerrar(objetivo):
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{PUERTO_CDP}/json/close/{objetivo['id']}", timeout=3).close()
    except Exception:
        pass


def ordenar_sade(ctx):
    """Con nadie mirando: que quede UNA sola pestaña de SADE y el agente la pueda manejar (para que no venza la sesión).
    Si entraste en una que no ve, sigue en esa misma aplicación desde una propia y cierra la otra."""
    ocultas, propias = invisibles(ctx), pestanias_sade(ctx)
    if not ocultas and len(propias) < 2:
        return
    adentro = [x["url"] for x in ocultas if not RX_LOGIN_SADE.search(x["url"])]
    queda = next((pg for pg in propias if not RX_LOGIN_SADE.search(pg.url)), propias[0] if propias else None)
    if adentro or queda is None:
        queda = queda or ctx.new_page()
        ir(queda, URL_EE if any("expedientes-web" in u for u in adentro) else URL_GEDO)
    for x in ocultas:
        _cerrar(x)
    for pg in propias:
        if pg is not queda:
            try:
                pg.close()
            except Exception:
                pass


def pestanias_sade(ctx):
    """Pestañas abiertas de SADE (GEDO, Expediente Electrónico o su inicio de sesión)."""
    res = []
    for pg in ctx.pages:
        try:
            if not pg.is_closed() and any(d in pg.url for d in _SADE):
                res.append(pg)
        except Exception:
            pass
    return res


def pestania(ctx, cual):
    """La pestaña de Outlook o la de SADE (una sola para GEDO y Expediente); si no existe la abre.
    OJO: la de SADE puede estar en la otra aplicación: cada paso empieza yendo a la suya (page.goto)."""
    propia = _INICIO[cual].split("/")[2]                   # si hubiera más de una, la que ya está en esa aplicación
    # las que no puede manejar se cierran (menos un login o un mail a medio escribir: puede que estés ahí)
    sobran = [x for x in invisibles(ctx, cual) if not RX_LOGIN_SADE.search(x["url"]) and "compose" not in x["url"]]
    for pg in sorted(ctx.pages, key=lambda p: 0 if propia in (p.url or "") else 1):
        try:
            if any(d in pg.url for d in _DOMINIOS[cual]):
                pg.bring_to_front()
                break
        except Exception:
            pass
    else:
        pg = ctx.new_page()
        pg.goto(_INICIO[cual], wait_until="domcontentloaded")
    for x in sobran:
        _cerrar(x)
    return pg


if __name__ == "__main__":
    abrir_chrome([URL_OUTLOOK, URL_GEDO])
    print("Chrome del notificador abierto en el puerto", PUERTO_CDP)
