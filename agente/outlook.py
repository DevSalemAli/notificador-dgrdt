"""
Outlook web (OWA): envía el mail desde la casilla compartida y guarda el PDF del enviado.

Hace lo mismo que harías a mano en el Chrome del notificador:
  1) Redactar (Para / Asunto), elegir "De: relaciones.laborales@…".
  2) Pegar el cuerpo con negritas + tu firma de texto (reemplaza la firma automática con imagen).
  3) Adjuntar los PDF que dicen "Se adjunta…" (Adjuntar archivo → Examinar este equipo).
  4) Enviar.
  5) Ir a "Elementos enviados", abrir el mail y usar "Imprimir" de Outlook; la impresión se
     intercepta y se guarda como PDF (mismo formato que Ctrl+P → Guardar como PDF).
"""
import datetime as dt
import html as _html
import os
import re
import time
import urllib.parse

import navegador

OWA = "https://outlook.cloud.microsoft"
T_LARGO = 60_000
RX_ABIERTO = re.compile(r"outlook\.(office|office365|cloud\.microsoft)[^/]*/mail")
RX_LOGIN = re.compile(r"login\.|microsoftonline", re.I)

RX_CUERPO = re.compile(r"^(Cuerpo del mensaje|Message body)", re.I)
RX_ENVIAR = re.compile(r"^(Enviar|Send)$", re.I)
RX_ACEPTAR = re.compile(r"^(Aceptar|OK)$", re.I)
# «Espere a enviar · Los datos adjuntos aún se están cargando. Puede enviar el mensaje cuando esté adjunto.»
RX_CARGANDO = re.compile(r"a[uú]n se est[aá]n? cargando|espere a enviar|still (being )?(uploading|loading)|wait to send", re.I)


class NoSalio(Exception):
    """Outlook no envió el mail (la redacción sigue abierta)."""


# Intercepta window.print() de Outlook (que imprime desde un iframe) y guarda el HTML a imprimir.
# Solo actúa cuando el agente prende la bandera; si imprimís vos a mano, funciona normal.
INIT_PRINT = r"""(() => { try {
  const orig = window.print ? window.print.bind(window) : null;
  const fake = function(){
    let top = null; try { top = window.top; } catch(e) {}
    let activo = false; try { activo = !!(window.__notifInterceptPrint || (top && top.__notifInterceptPrint)); } catch(e) {}
    if (activo) {
      const dest = top || window;
      try { dest.__printHTML = document.documentElement.outerHTML; } catch(e) {}
      try { dest.__printRequested = (dest.__printRequested || 0) + 1; } catch(e) {}
      return;
    }
    return orig && orig();
  };
  Object.defineProperty(window, 'print', { value: fake, writable: true, configurable: true });
  window.__notifCaptura = true;
} catch(e) {} })();"""


def preparar(ctx):
    """Se llama una vez por conexión al Chrome del notificador."""
    ctx.add_init_script(INIT_PRINT)


# ----------------------------------------------------------------- utilidades
def cuerpo_html(texto):
    """Texto con **negritas** -> HTML con un <div> por renglón (como lo arma Outlook)."""
    out = []
    for ln in str(texto or "").replace("\r\n", "\n").split("\n"):
        if not ln.strip():
            out.append("<div><br></div>")
            continue
        h = _html.escape(ln)
        h = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", h)
        h = re.sub(r"(https?://[^\s<]+)", r'<a href="\1">\1</a>', h)
        out.append(f"<div>{h}</div>")
    return "".join(out)


def cuerpo_plano(texto):
    return re.sub(r"\*\*(.+?)\*\*", r"\1", str(texto or ""))


def _esperar_sesion(page, t, url=None):
    """Espera a que Outlook esté abierto con la sesión iniciada. Si pide entrar (o no contesta) avisa en la web; pasado
    el límite, el trabajo se descarta."""
    e = navegador.Espera(t, "Outlook")
    pedida = time.time()
    while True:
        u, codigo = page.url or "", navegador.caido(page)
        if RX_ABIERTO.search(u) and not codigo:
            e.termino("Outlook: sesión iniciada, sigo." if e.login else "Outlook: volvió a andar, sigo.")
            return
        if codigo:
            e.avisar(f"⏳ Outlook no anda ({codigo}): es el servidor de Microsoft o la conexión. Pruebo de nuevo cada "
                     "20 segundos y, si vuelve, sigo.")
            if time.time() - pedida > 20:
                navegador.ir(page, url or OWA + "/mail/")
                pedida = time.time()
        elif RX_LOGIN.search(u) and not e.login:
            try:
                page.bring_to_front()
            except Exception:
                pass
            e.avisar("✋ Outlook pide iniciar sesión: hacelo en la Ventana remota (espero).", login=True)
        e.vuelta(page, 1)


# ----------------------------------------------------------------- los enviados del buzón compartido
# En «Elementos enviados» de relaciones.laborales@ quedan TODAS las notificaciones: las de la app y las hechas a mano.
RX_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
_FILAS = r"""() => [...document.querySelectorAll('[role=option]')].slice(0, 25).map((o, i) => {
  const f = [...o.querySelectorAll('[title]')].find(x => /\d{1,2}\/\d{1,2}\/\d{4}\s+\d{1,2}:\d{2}/.test(x.title || ''));
  return {i, etiqueta: (o.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim(),
          cuando: f ? f.title.trim() : '', corta: f ? (f.innerText || '').replace(/\s+/g, ' ').trim() : ''};
})"""
_MARCAR_ENVIADOS = r"""(buzon) => {
  const items = [...document.querySelectorAll('[role=treeitem]')];
  items.forEach(e => e.removeAttribute('data-notif-enviados'));
  const i = items.findIndex(e => (e.innerText || '').toLowerCase().includes(buzon));
  if (i < 0) return -2;
  for (let j = i + 1; j < items.length; j++) {
    const tx = (items[j].innerText || '').trim();
    if (/@/.test(tx)) break;                                  // empieza otro buzón
    if (/Elementos enviados|Sent Items/i.test(tx)) { items[j].setAttribute('data-notif-enviados', '1'); return j; }
  }
  return -1;
}"""
# la búsqueda mira todo el buzón, no solo los enviados: también trae respuestas automáticas, rebotes y reenvíos
RX_NO_ORIGINAL = re.compile(r"(^|\s)(re|rv|fwd?|tr)\s*:\s*$|respuesta autom|no se puede entregar|automatic reply|undeliverable", re.I)
_SALIR = "button[aria-label^='Salir de la b']:visible, button[aria-label^='Exit search']:visible"      # está solo mientras se busca


def _plano(x):
    return re.sub(r"[^a-z0-9]", "", str(x or "").lower())


def _numero_ex(texto):
    m = re.search(r"EX-\d{4}-0*(\d{5,9})", texto or "", re.I)
    if not m:
        raise RuntimeError(f"No entiendo el número de expediente «{texto}».")
    return m.group(1).zfill(8)


def _buzon(cfg):
    return ((cfg.get("remitente") or "relaciones.laborales@").split("@")[0]).strip().lower()


def _filas(page, numero):
    """Los mails de la lista que nombran ese número. Solo lee la lista: no abre ni marca ninguno."""
    res = []
    for f in page.evaluate(_FILAS):
        if numero not in f["etiqueta"].replace("-", ""):
            continue
        e = re.sub(r"^((Tiene datos adjuntos|No leído|Marcado|Importancia alta|Respondido|Reenviado)\s*)+", "", f["etiqueta"], flags=re.I)
        i = e.upper().find("EX-")
        para, resto = (e[:i], e[i:]) if i > 0 else ("", e)
        corte = resto.find(" " + f["corta"] + " ") if f["corta"] else -1      # «asunto 09:16 primeras palabras del mail»
        res.append({"i": f["i"], "etiqueta": f["etiqueta"], "cuando": f["cuando"], "original": not RX_NO_ORIGINAL.search(para),
                    "para": [x.strip() for x in para.split(";") if x.strip()],
                    "emails": [x for x in dict.fromkeys(x.lower() for x in RX_EMAIL.findall(para)) if not x.endswith("buenosaires.gob.ar")],
                    "asunto": (resto[:corte] if corte > 0 else resto[:170]).strip()})
    return res


def _enviados(page, numero, cfg, t):
    """Busca un número en «Elementos enviados» del buzón compartido y deja la lista a la vista. Devuelve sus filas."""
    return _buscar(page, numero, lambda: _filas(page, numero), cfg, t)


def _buscar(page, consulta, leer, cfg, t):
    """Busca en el buzón compartido y deja la lista a la vista. `leer()`: las filas que sirven."""
    for recargar in (False, True):
        try:
            return _buscar_enviados(page, consulta, leer, cfg, t, recargar)
        except Exception as e:
            if recargar:
                raise
            t.anotar(f"Outlook: recargo y vuelvo a buscar ({str(e).splitlines()[0][:120]})")


RX_VACIO = re.compile(r"\bnada\b|sin resultados|no (hay|encontramos|se encontraron) resultados|nothing|no results", re.I)


def _sin_resultados(page):
    """¿Outlook dice que no encontró nada? (mientras busca, en ese mismo lugar dice «Buscando…»)"""
    try:
        e = page.locator("#EmptyState_MainMessage:visible").first
        return bool(e.count() and RX_VACIO.search(e.inner_text(timeout=2000)))
    except Exception:
        return False


def _buscar_enviados(page, consulta, leer, cfg, t, recargar):
    buzon = _buzon(cfg)
    nodo = page.locator("[role=treeitem]").filter(has_text=re.compile(re.escape(buzon), re.I)).first
    if recargar or not RX_ABIERTO.search(page.url or "") or not nodo.count():
        navegador.ir(page, (_base(page) if "outlook" in (page.url or "") else OWA) + "/mail/")
        _esperar_sesion(page, t)
    nodo.wait_for(state="visible", timeout=40000)
    if page.evaluate(_MARCAR_ENVIADOS, buzon) < 0:          # el buzón compartido está cerrado: se abre
        nodo.click(timeout=10000)
        navegador.pausa(page, 2)
        if page.evaluate(_MARCAR_ENVIADOS, buzon) < 0:
            raise RuntimeError(f"No encontré «Elementos enviados» de {buzon}@ en Outlook.")
    page.locator("[data-notif-enviados='1']").first.click(timeout=10000)
    navegador.pausa(page, 1.5)
    caja = page.locator("#topSearchInput, input[aria-label*='Buscar'], input[placeholder*='Buscar']").first
    caja.wait_for(state="visible", timeout=20000)
    caja.click(timeout=10000)
    caja.fill(consulta)
    caja.press("Enter")
    fin, vacio = time.time() + 25, 0    # aparecen las filas, o el aviso de que no hay nada
    while time.time() < fin:
        navegador.pausa(page, 1)
        if leer():
            navegador.pausa(page, 1.5)  # que termine de llegar la lista
            return leer()
        vacio = vacio + 1 if _sin_resultados(page) else 0
        if vacio >= 3:                  # lo dice tres segundos seguidos: no hay
            return []
    if not recargar:
        raise RuntimeError("la búsqueda no respondió")
    return []


def cuando_llego(page, archivo, cfg, t, maximo=6):
    """Día y hora de los mails del buzón compartido que traen ese PDF (se busca por el nombre del adjunto). Solo lee la
    lista: no abre ninguno ni lo marca como leído. Devuelve ["Lun 14/12/2026 19:27", …]."""
    nombre = re.sub(r"\s*\(\d+\)(?=\.pdf$)", "", os.path.basename(archivo or "").replace('"', " "), flags=re.I).strip()
    if len(_plano(nombre)) < 6:
        return []
    salir = page.locator(_SALIR).first
    leer = lambda: [f for f in page.evaluate(_FILAS) if f["cuando"]] if salir.count() else []
    cuando = list(dict.fromkeys(f["cuando"] for f in _buscar(page, f'attachment:"{nombre}"', leer, cfg, t)))[:maximo]
    t.anotar(f"Outlook: «{nombre}» " + ("llegó el " + " · ".join(cuando) if cuando else "no está en ningún mail de la lista"))
    try:
        salir.click(timeout=5000)          # vuelve a «Elementos enviados»: los que están sin leer no quedan a la vista
    except Exception:
        pass
    return cuando


def buscar_mails_previos(page, expediente, cfg, t, maximo=15):
    """Los mails ya enviados de ese expediente, con sus destinatarios (para saber el email de una parte)."""
    numero = _numero_ex(expediente)
    filas = _enviados(page, numero, cfg, t)[:maximo]
    t.anotar(f"Outlook: {len(filas)} mail/s enviado/s con {numero} en {_buzon(cfg)}@")
    return [{k: f[k] for k in ("para", "emails", "asunto", "cuando")} for f in filas]


def ya_enviado(page, notif, expediente, documento, cfg, t, menos=()):
    """¿Esta misma notificación ya salió, de la app o a mano? Mira los enviados de ese expediente: el mismo asunto (o el
    mismo documento notificado) y algún destinatario en común. `menos`: los que ya se tuvieron en cuenta («cuando»).
    Devuelve {"asunto", "para", "cuando"} o None."""
    mios = {d.strip().lower() for d in (notif.get("destinatarios") or [])}
    doc = re.sub(r"\D", "", (re.search(r"-\d{4}-0*(\d{5,9})-", documento or "") or ["", ""])[1])
    asunto = _plano(notif.get("asunto"))
    for f in _enviados(page, _numero_ex(expediente), cfg, t):
        mismo = _plano(f["asunto"]) == asunto or (bool(doc) and doc in f["asunto"].replace("-", ""))
        # (Outlook muestra algunos destinatarios por el nombre: si no hay ninguna dirección a la vista, alcanza con el asunto)
        if mismo and f["original"] and f["cuando"] not in menos and (not f["emails"] or mios & set(f["emails"])):
            return {"asunto": f["asunto"], "para": f["para"], "cuando": f["cuando"]}
    return None


def _base(page):
    m = re.match(r"(https://outlook\.[^/]+)", page.url or "")
    return m.group(1) if m else OWA


def _limpio(s):
    s = str(s or "").replace("/", "-")          # 24/11/2026 -> 24-11-2026 (no se pierde la fecha)
    return re.sub(r'[<>:"\\|?*\x00-\x1f]', "", s).strip()


# ----------------------------------------------------------------- envío
def enviar(page_outlook, notif, adjuntos, cfg, prueba, t):
    ctx = page_outlook.context
    _esperar_sesion(page_outlook, t)
    base = _base(page_outlook)

    dest = [cfg.get("correo_prueba")] if prueba else list(notif.get("destinatarios") or [])
    dest = [d.strip() for d in dest if d and "@" in d]
    if not dest:
        raise RuntimeError("No hay destinatarios con email válido.")
    asunto = ("[PRUEBA] " if prueba else "") + (notif.get("asunto") or "").strip()

    url = (f"{base}/mail/deeplink/compose?to=" + urllib.parse.quote(";".join(dest)) +
           "&subject=" + urllib.parse.quote(asunto))
    page = ctx.new_page()
    try:
        navegador.ir(page, url)
        _esperar_sesion(page, t, url)
        cuerpo = page.get_by_role("textbox", name=RX_CUERPO).first
        cuerpo.wait_for(state="visible", timeout=T_LARGO)
        navegador.pausa(page, 2.5)  # que Outlook termine de cargar la firma automática

        remitente = (cfg.get("remitente") or "").strip()
        if remitente:
            _elegir_remitente(page, remitente, t)

        texto = (notif.get("cuerpo") or "").rstrip()
        firma = (cfg.get("firma") or "").strip()
        if firma:
            texto = texto + "\n\n" + firma          # firma de texto en lugar de la firma automática
        else:
            texto = texto + "\n"                    # sin firma propia: queda la de Outlook abajo
        _pegar_cuerpo(page, cuerpo, texto, t, reemplazar_todo=bool(firma))

        if adjuntos:
            _adjuntar(page, adjuntos, t)

        _verificar_antes_de_enviar(page, dest, asunto, remitente, adjuntos, texto, t)

        navegador.ultimo_control(t)                 # si lo descartaron (o ya quedó viejo), no sale
        hora_envio = dt.datetime.now()
        boton = page.get_by_role("button", name=RX_ENVIAR).first
        boton.click()
        try:
            _esperar_envio(page, t, boton)
        except NoSalio as e:
            raise RuntimeError(f"No salió el mail: {e}. Quedó guardado en Borradores de Outlook, sin enviar.") from None
        t.anotar("Mail enviado: " + asunto)
        return {"para": dest, "asunto": asunto, "hora": hora_envio.isoformat(timespec="seconds"),
                "adjuntos": [os.path.basename(a) for a in adjuntos]}
    finally:
        try:
            if not page.is_closed():
                page.close()
        except Exception:
            pass


def _elegir_remitente(page, remitente, t):
    de = page.locator("button[id$='_FROM']").first
    try:
        de.wait_for(state="visible", timeout=10000)
    except Exception:
        raise RuntimeError("No veo el campo «De» en la redacción (activá 'Mostrar siempre De' en Outlook).")
    if remitente.lower() in (de.get_attribute("aria-label") or "").lower():
        return
    de.click()
    navegador.pausa(page, 0.8)
    op = page.get_by_role("menuitemradio", name=re.compile(re.escape(remitente), re.I)).first
    if op.count():
        op.click()
    else:
        otra = page.get_by_role("menuitem", name=re.compile(r"(Otra dirección|Other email)", re.I)).first
        otra.click()
        navegador.pausa(page, 0.8)
        campo = page.locator("input[aria-label^='De'], input[aria-label^='From']").first
        campo.fill(remitente)
        campo.press("Enter")
    navegador.pausa(page, 1.2)
    if remitente.lower() not in (de.get_attribute("aria-label") or "").lower():
        raise RuntimeError("No pude poner «De: " + remitente + "».")
    t.anotar("De: " + remitente)


def _pegar_cuerpo(page, cuerpo, texto, t, reemplazar_todo=True):
    """Pega el cuerpo con negritas. Con reemplazar_todo reemplaza también la firma automática;
    si no, lo pega al principio y deja la firma de Outlook debajo."""
    h = cuerpo_html(texto)
    plano = cuerpo_plano(texto)
    cuerpo.click()
    navegador.pausa(page, 0.3)
    page.evaluate(
        """([el, html, plano, todo]) => {
            el.focus();
            const s = window.getSelection(); const r = document.createRange();
            if (todo) { r.selectNodeContents(el); } else { r.setStart(el, 0); r.collapse(true); }
            s.removeAllRanges(); s.addRange(r);
            const dt = new DataTransfer(); dt.setData('text/html', html); dt.setData('text/plain', plano);
            el.dispatchEvent(new ClipboardEvent('paste', {clipboardData: dt, bubbles: true, cancelable: true}));
        }""",
        [cuerpo.element_handle(), h, plano, reemplazar_todo],
    )
    navegador.pausa(page, 1.5)
    actual = cuerpo.inner_text()
    primera = next((l for l in plano.split("\n") if l.strip()), "")[:50]
    ultima = next((l for l in reversed(plano.split("\n")) if l.strip()), "")[:40]
    if primera and primera not in actual:
        raise RuntimeError("No pude escribir el cuerpo del mail en Outlook.")
    if ultima and ultima not in actual:
        raise RuntimeError("El cuerpo quedó incompleto en Outlook.")
    if reemplazar_todo and cuerpo.evaluate("e => !!e.querySelector('[data-signature-name] img, #Signature img')"):
        t.anotar("Aviso: quedó la firma automática de Outlook además de la de texto.")


def _adjuntar(page, rutas, t):
    """Adjuntar archivo → Examinar este equipo; si el botón está escondido, usa el selector oculto."""
    nombres = [os.path.basename(r) for r in rutas]
    hecho = False
    boton = page.get_by_role("button", name="Adjuntar archivo", exact=True).first
    if boton.count() and boton.is_visible():
        boton.click()
        navegador.pausa(page, 0.8)
        examinar = page.get_by_role("menuitem", name=re.compile(r"Examinar este equipo|Browse this computer", re.I)).first
        if examinar.count():
            with page.expect_file_chooser(timeout=15000) as fc:
                examinar.click()
            fc.value.set_files(rutas)
            hecho = True
    if not hecho:
        inp = page.locator("input[type=file][data-testid='local-computer-filein']:not([accept='image/*'])").first
        if not inp.count():
            raise RuntimeError("No encontré cómo adjuntar archivos en Outlook.")
        inp.set_input_files(rutas)
    # esperar que cada adjunto aparezca ya subido (con su tamaño en KB/MB)
    fin = time.time() + 120
    while time.time() < fin:
        listos = 0
        for n in nombres:
            chip = page.get_by_role("option", name=re.compile(re.escape(n[:40]), re.I)).first
            if chip.count():
                lab = chip.get_attribute("aria-label") or ""
                if re.search(r"\d+\s*(KB|MB|bytes)", lab, re.I):
                    listos += 1
        if listos == len(nombres):
            break
        navegador.pausa(page, 1)
    else:
        raise RuntimeError("Los adjuntos no terminaron de subir a Outlook.")
    # el tamaño aparece enseguida, pero la subida puede seguir (si se aprieta «Enviar» antes, Outlook frena el envío)
    barra = page.get_by_role("progressbar")
    fin = time.time() + 60
    while time.time() < fin and any(barra.nth(i).is_visible() for i in range(min(barra.count(), 6))):
        navegador.pausa(page, 1)
    navegador.pausa(page, 1.5)
    t.anotar("Adjuntos: " + ", ".join(nombres))


def _verificar_antes_de_enviar(page, dest, asunto, remitente, adjuntos, texto, t):
    para = page.locator("div[aria-label='Para']").first.inner_text().lower()
    faltan = [d for d in dest if d.lower() not in para]
    if faltan:
        raise RuntimeError("Outlook no cargó estos destinatarios: " + ", ".join(faltan))
    subj = page.locator("input[aria-label='Asunto']").first
    if subj.input_value().strip() != asunto.strip():
        subj.fill(asunto)
    if remitente:
        de = page.locator("button[id$='_FROM']").first.get_attribute("aria-label") or ""
        if remitente.lower() not in de.lower():
            raise RuntimeError("El remitente no quedó en " + remitente)


def _cartel(page):
    """El cartel de Outlook que está a la vista, o None."""
    for rol in ("alertdialog", "dialog"):
        d = page.get_by_role(rol)
        for i in range(min(d.count(), 6)):
            if d.nth(i).is_visible():
                return d.nth(i)
    return None


def _redaccion_abierta(page):
    """¿Sigue a la vista la redacción? Con un cartel abierto Outlook esconde el resto de la página para los lectores de
    pantalla (aria-hidden): por eso se busca incluyendo lo escondido y se mira si se ve en pantalla."""
    c = page.get_by_role("textbox", name=RX_CUERPO, include_hidden=True)
    return any(c.nth(i).is_visible() for i in range(min(c.count(), 4)))


def _esperar_envio(page, t, boton=None, tope_s=180):
    """Espera que Outlook cierre la redacción: eso es «enviado». Si avisa que los adjuntos todavía se están cargando,
    acepta, espera y vuelve a apretar «Enviar» (`boton`). Nunca da por enviado un mail que sigue en pantalla: el 17/12 un
    cartel así escondió la redacción, se tomó por enviado y el mail quedó en Borradores. Lanza NoSalio."""
    fin, reenvios, visto, fallas = time.time() + tope_s, 0, "", 0
    while time.time() < fin:
        if page.is_closed():
            return
        try:
            d = _cartel(page)
            txt = re.sub(r"\s+", " ", d.inner_text(timeout=3000)).strip() if d is not None else ""
            if d is not None and RX_CARGANDO.search(txt):
                if reenvios >= 12:
                    raise NoSalio("Outlook sigue diciendo que los adjuntos se están cargando")
                t.anotar("Outlook: los adjuntos todavía se estaban cargando; espero y vuelvo a apretar «Enviar».")
                d.get_by_role("button", name=RX_ACEPTAR).first.click(timeout=5000)
                navegador.pausa(page, 5)
                if boton is not None and _redaccion_abierta(page):
                    navegador.ultimo_control(t)
                    boton.click(timeout=10000)
                    reenvios += 1
                continue
            if d is not None and re.search(r"adjunt|attach", txt, re.I):
                b = d.get_by_role("button", name=re.compile(r"^(Enviar|Send)", re.I)).first
                if b.count():                       # «¿olvidó adjuntar?» → enviar igual
                    t.anotar("Outlook preguntó: " + txt[:200])
                    b.click(timeout=5000)
                    navegador.pausa(page, 2)
                    continue
            # la redacción se cerró: enviado. Sin cartel vale lo de siempre (no hay cuerpo del mensaje a la vista); con un
            # cartel abierto, además no tiene que verse en pantalla (el cartel lo esconde sin cerrarlo)
            if not page.get_by_role("textbox", name=RX_CUERPO).count() and (d is None or not _redaccion_abierta(page)):
                return
            if d is not None and txt != visto:
                visto = txt
                t.anotar("Outlook muestra un cartel: " + txt[:200])
            if d is None:
                cuerpo = page.locator("body").inner_text(timeout=3000)
                if re.search(r"(no se pudo enviar|couldn't be sent|could not be sent)", cuerpo, re.I):
                    raise NoSalio("Outlook dice que no se pudo enviar el mensaje")
            fallas = 0
        except NoSalio:
            raise
        except Exception:
            if page.is_closed():
                return
            fallas += 1
            if fallas > 10:
                raise NoSalio("no pude ver si Outlook lo mandó")
        navegador.pausa(page, 1)
    raise NoSalio("Outlook no lo mandó" + (f" (muestra: «{visto[:160]}»)" if visto else ""))


# ----------------------------------------------------------------- PDF del enviado
_HEADER = ('<div style="font-size:8px;font-family:Arial,Helvetica,sans-serif;width:100%;padding:0 0.45in;'
           'display:flex;justify-content:space-between"><span class="date"></span><span>{titulo}</span><span></span></div>')
_FOOTER = ('<div style="font-size:8px;font-family:Arial,Helvetica,sans-serif;width:100%;padding:0 0.45in;'
           'display:flex;justify-content:space-between"><span>{url}</span>'
           '<span><span class="pageNumber"></span>/<span class="totalPages"></span></span></div>')


def _recien_enviado(page, asunto, t):
    """El mail que el agente acaba de mandar: aparece arriba de todo en los enviados."""
    base = _base(page)
    clave = re.sub(r"\s+", " ", asunto).strip()[:70]
    fin = time.time() + 90
    while time.time() < fin:
        navegador.ir(page, f"{base}/mail/sentitems")
        _esperar_sesion(page, t)
        try:
            page.get_by_role("option").first.wait_for(timeout=30000)
        except Exception:
            pass
        for _ in range(10):
            cand = page.get_by_role("option").filter(has_text=clave)
            if cand.count():
                return cand.first
            navegador.pausa(page, 2)
    return None


def _enviado_antes(page, asunto, cuando, cfg, t):
    """Un mail que ya estaba enviado (por ejemplo, a mano): se busca por el número de su expediente."""
    for f in _enviados(page, _numero_ex(asunto), cfg, t):
        if _plano(f["asunto"]) == _plano(asunto) and cuando in ("", f["cuando"]):
            item = page.get_by_role("option").nth(f["i"])
            if re.sub(r"\s+", " ", item.get_attribute("aria-label") or "").strip() == f["etiqueta"]:
                return item
    return None


def _con_captura(page, t):
    """La captura de la impresión se instala al cargar la página. Si esta se cargó sin ella, Ctrl+P abriría el cuadro de
    imprimir del navegador y Outlook quedaría trabado: se recarga."""
    if not page.evaluate("() => !!window.__notifCaptura"):
        navegador.ir(page, _base(page) + "/mail/")
        _esperar_sesion(page, t)
        if not page.evaluate("() => !!window.__notifCaptura"):
            raise RuntimeError("No pude preparar Outlook para guardar el mail en PDF.")


def pdf_del_enviado(page, notif, info_envio, carpeta, prueba, t):
    """Busca el mail en Elementos enviados, lo imprime con Outlook y lo guarda como PDF."""
    import config
    _esperar_sesion(page, t)
    _con_captura(page, t)
    asunto, cuando = info_envio.get("asunto") or notif.get("asunto") or "", info_envio.get("cuando") or ""
    item = None if cuando else _recien_enviado(page, asunto, t)
    if item is None and re.search(r"EX-\d{4}-\d{5,9}", asunto):
        item = _enviado_antes(page, asunto, cuando, config.cargar(), t)
    if item is None:
        raise RuntimeError("No encontré el mail en Elementos enviados: puede que no haya salido (fijate en Borradores).")
    item.click()
    navegador.pausa(page, 2.5)
    titulo_pag = page.title() or ""
    m = re.search(r":\s*(.+?)\s*-\s*Outlook", titulo_pag)
    titulo = f"Elementos enviados: {m.group(1)} - Outlook" if m else "Elementos enviados - Outlook"
    url = page.url

    page.evaluate("() => { window.__notifInterceptPrint = true; window.__printRequested = 0; window.__printHTML = null; }")
    try:
        item.focus()
        page.keyboard.press("Control+p")
        fin = time.time() + 60
        while time.time() < fin:
            if page.evaluate("() => window.__printRequested || 0"):
                break
            navegador.pausa(page, 0.5)
        html_print = page.evaluate("() => window.__printHTML")
    finally:
        page.evaluate("() => { window.__notifInterceptPrint = false; }")
    if not html_print:
        raise RuntimeError("Outlook no generó la vista de impresión del mail.")

    nombre = "Mail enviado - " + _limpio(asunto)[:100] + ".pdf"
    ruta = os.path.join(carpeta, nombre)
    p = page.context.new_page()
    try:
        p.set_content(html_print, wait_until="load")
        p.emulate_media(media="print")
        p.pdf(path=ruta, format="A4", print_background=True, display_header_footer=True,
              header_template=_HEADER.format(titulo=_html.escape(titulo)),
              footer_template=_FOOTER.format(url=_html.escape(url[:110] + ("…" if len(url) > 110 else ""))),
              margin={"top": "0.5in", "bottom": "0.5in", "left": "0.45in", "right": "0.45in"})
    finally:
        p.close()
    t.anotar("PDF del enviado: " + nombre)
    return ruta
