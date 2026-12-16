"""
Notificación por TAD a la empresa (GEDO → «Notificaciones Electronicas» → «Nueva Notificación Variable").

Pasos (los mismos que a mano):
  1) Añadir Destinatarios: Destinatario de Buzón Digital · CUIT + número (solo dígitos) → Buscar → Añadir.
  2) Seleccionar template de la notificación: Referencia = número de EX; texto = el mensaje de TAD de la app.
  3) Añadir Documentos: Documento SADE (el RE y la PV): Tipo Actuación, Año, Número, Ecosistema GCABA,
     Repartición → Buscar → Añadir.
  4) «Confirmar» (abajo del template) → «Generar Notificación y enviar».
  5) Número de la notificación → se descarga (Consultas) y se vincula al EX en el paso de vincular.

`ensayo=True` hace 1) a 3) y para: nunca toca «Confirmar» ni «Generar» (sirve para probar sin enviar).
"""
import os
import re
import time

import gedo
import navegador

SECCIONES = ("Añadir Destinatarios", "Seleccionar template de la notificación", "Añadir Documentos",
             "Trámites relacionados", "Tipo de Notificación")
RX_NUM = re.compile(r"\b([A-Z]{2,6})\s*-\s*(\d{4})\s*-\s*(\d{2,9})(?:\s*-\s*)+GCABA\s*-\s*([A-Z0-9]+)\b", re.I)


def leer_bloque(n):
    """Campos de la notificación TAD que manda la web (o, si viene solo el bloque de texto, los saca de ahí)."""
    txt = n.get("cuerpo") or ""
    def campo(k):
        m = re.search(rf"^\s*{k}\s*:[ \t]*(.*)$", txt, re.I | re.M)
        return m.group(1).strip() if m else ""
    mensaje = (n.get("mensaje") or "").strip()
    if not mensaje:
        m = re.search(r"^\s*Mensaje\s*:\s*", txt, re.I | re.M)
        mensaje = txt[m.end():].strip() if m else ""
    docs = []
    for m in RX_NUM.finditer(n.get("documentos_a_vincular") or campo("Documentos a vincular")):
        d = f"{m.group(1).upper()}-{m.group(2)}-{m.group(3)}-GCABA-{m.group(4).upper()}"
        if d not in docs:
            docs.append(d)
    return {
        "cuit": re.sub(r"\D", "", n.get("cuit") or campo("CUIT")),
        "empresa": (n.get("para") or campo("Empresa")).strip(),
        "referencia": (n.get("referencia") or campo("Expediente")).strip(),
        "documentos": docs,
        "mensaje": mensaje,
    }


# ---------------------------------------------------------------- ayudas de ZK
def _quieto(page, ms=25000):
    """Espera a que ZK termine («Procesando…»)."""
    fin = time.time() + ms / 1000
    page.wait_for_timeout(400)
    while time.time() < fin:
        try:
            if not page.locator(".z-loading, .z-apply-loading").count():
                break
        except Exception:
            break
        page.wait_for_timeout(300)
    page.wait_for_timeout(300)


def _secciones(page):
    return page.evaluate(
        r"""(nombres) => {
          const out = {};
          for (const e of document.querySelectorAll('span, div, label, td')) {
            const tx = (e.innerText || '').trim();
            if (nombres.includes(tx) && !(tx in out) && e.getBoundingClientRect().height > 0)
              out[tx] = e.getBoundingClientRect().top + scrollY;
          }
          return out;
        }""", list(SECCIONES))


def _rango(page, seccion):
    s = _secciones(page)
    if seccion not in s:
        raise RuntimeError(f"No encontré la sección «{seccion}» del formulario de TAD.")
    y0 = s[seccion]
    siguientes = [v for k, v in s.items() if v > y0 + 5]
    return y0, (min(siguientes) if siguientes else 10 ** 6)


def _ids(page, selector, rango, texto=None):
    """ids de los elementos visibles (selector) dentro de la franja vertical de una sección."""
    y0, y1 = rango
    return page.evaluate(
        r"""([sel, y0, y1, txt]) => [...document.querySelectorAll(sel)].filter(e => {
              const r = e.getBoundingClientRect(), y = r.top + scrollY;
              if (!(r.width > 0 && r.height > 0 && y >= y0 && y < y1)) return false;
              if (txt === null) return true;
              return new RegExp(txt, 'i').test((e.innerText || e.value || e.title || '').trim().replace(/\s+/g, ' '));
            }).map(e => e.id).filter(Boolean)""",
        [selector, y0, y1, texto])


def _uno(page, selector, rango, texto=None, que=""):
    ids = _ids(page, selector, rango, texto)
    if not ids:
        raise RuntimeError(f"No encontré {que or selector} en el formulario de TAD.")
    return page.locator(f"#{ids[0]}")


def _boton(page, rango, texto, envio=False):
    if re.search(r"Generar|Enviar tarea|Confirmar", texto, re.I) and not envio:
        raise RuntimeError(f"«{texto}» solo se toca al enviar de verdad.")
    return _uno(page, "button", rango, rf"^{texto}$", f"el botón «{texto}»")


def _escribir(loc, valor):
    loc.click()
    loc.fill(str(valor))
    loc.press("Tab")


def _elegir_combo(page, combo_id, texto, t):
    """Elige una opción de un combo de ZK (abre la lista y hace clic en la opción exacta)."""
    combo = page.locator(f"#{combo_id}")
    inp = combo.locator("input").first
    for intento in range(3):
        if intento == 1:                       # plan B: escribir para filtrar la lista
            inp.click(); inp.fill(texto)
        combo.locator(".z-combobox-button, a").first.click()
        page.wait_for_timeout(900)
        item = page.locator(".z-combobox-popup.z-combobox-open .z-comboitem").filter(
            has_text=re.compile(rf"^\s*{re.escape(texto)}\s*$")).first
        if item.count():
            item.scroll_into_view_if_needed()
            item.click()
            _quieto(page)
            if (inp.input_value() or "").strip().upper() == texto.upper():
                return
        page.keyboard.press("Escape")
        page.wait_for_timeout(400)
    raise RuntimeError(f"No pude elegir «{texto}» en el formulario de TAD.")


def _mensajes(page, t):
    """Cartelitos de ZK (Error / Información) → los cierra y devuelve sus textos."""
    return gedo._cerrar_mensajes(page, t)


def _texto_rango(page, rango):
    y0, y1 = rango
    return page.evaluate(
        r"""([y0, y1]) => [...document.querySelectorAll('span, td, label, div')].filter(e => {
              const r = e.getBoundingClientRect(), y = r.top + scrollY;
              return r.width > 0 && r.height > 0 && y >= y0 && y < y1 && !e.querySelector('span, td, label, div');
            }).map(e => (e.innerText || '').trim()).filter(Boolean).join(' | ')""",
        [y0, y1])


# ---------------------------------------------------------------- pasos
def abrir_formulario(page, t):
    page = gedo.abrir(page, t)
    _quieto(page)
    page.locator(".z-tab").filter(has_text=re.compile(r"Notificaciones\s+Electr", re.I)).first.click()
    _quieto(page)
    page.locator(".z-tab").filter(has_text=re.compile(r"^\s*Nueva Notificaci.n Variable\s*$", re.I)).first.click()
    _quieto(page)
    # (la pestaña «Nueva Notificación» tiene un formulario igual, oculto: siempre se usa el visible)
    page.locator(".z-label:visible").filter(has_text=re.compile(r"^\s*Añadir Destinatarios\s*$")).first.wait_for(
        state="visible", timeout=30000)
    t.anotar("TAD: formulario «Nueva Notificación Variable» abierto.")
    return page


def agregar_destinatario(page, cuit, t):
    rango = _rango(page, "Añadir Destinatarios")
    combos = _ids(page, ".z-combobox", rango)
    if not combos:
        raise RuntimeError("No encontré el tipo de destinatario (CUIT/DNI).")
    _elegir_combo(page, combos[0], "CUIT", t)
    num = _uno(page, "input.z-longbox", rango, None, "el campo del número de CUIT")
    _escribir(num, cuit)
    _quieto(page)
    _boton(page, rango, "Buscar").click()
    _quieto(page)
    msgs = _mensajes(page, t)
    if any(re.search(r"no (se )?encontr|no existe|inv[aá]lid|no posee|sin buz", m, re.I) for m in msgs):
        raise RuntimeError(f"TAD no encontró el CUIT {cuit}: {msgs[-1][:200]}")
    datos = _texto_rango(page, rango)
    t.anotar(f"TAD: CUIT {cuit} → {datos[:220]}")
    _boton(page, rango, "Añadir").click()
    _quieto(page)
    msgs = _mensajes(page, t)
    if any(re.search(r"error|no se pudo|debe", m, re.I) for m in msgs):
        raise RuntimeError("TAD no añadió el destinatario: " + msgs[-1][:200])
    # el destinatario tiene que aparecer en la grilla de la derecha (con el CUIT)
    fin = time.time() + 15
    cuit_guiones = f"{cuit[:2]}-{cuit[2:10]}-{cuit[10:]}"
    while time.time() < fin:
        txt = _texto_rango(page, _rango(page, "Añadir Destinatarios"))
        if cuit in txt.replace("-", "") or cuit_guiones in txt:
            break
        page.wait_for_timeout(500)
    else:
        raise RuntimeError(f"El CUIT {cuit} no quedó en la lista de destinatarios.")
    return datos


def completar_texto(page, referencia, mensaje, t):
    rango = _rango(page, "Seleccionar template de la notificación")
    ref = _uno(page, "input.z-textbox", rango, None, "el campo «Referencia»")
    _escribir(ref, referencia)
    area = page.locator("textarea[placeholder*='Ingresar texto']:visible").first
    area.click()
    area.fill(mensaje)
    area.press("Tab")
    _quieto(page)
    t.anotar(f"TAD: referencia «{referencia}» y texto ({len(mensaje)} caracteres) cargados.")


def agregar_documento(page, numero, t):
    import expediente
    tipo, anio, num, rep = expediente.partes(numero)
    normal = f"{tipo}-{anio}-{num}-GCABA-{rep}"
    rango = _rango(page, "Añadir Documentos")
    _escribir(_uno(page, "input[placeholder='Tipo Actuación']", rango, None, "«Tipo Actuación»"), tipo)
    _quieto(page)
    _escribir(_uno(page, "input[placeholder='Año']", rango, None, "«Año»"), anio)
    _escribir(_uno(page, "input[placeholder='Número']", rango, None, "«Número»"), num)
    eco = _ids(page, ".z-combobox", rango)
    if eco:
        inp = page.locator(f"#{eco[0]} input").first
        if (inp.input_value() or "").strip().upper() != "GCABA":
            _elegir_combo(page, eco[0], "GCABA", t)
    _escribir(_uno(page, "input[placeholder='Reparticion']", rango, None, "«Repartición»"), rep)
    _quieto(page)
    _boton(page, rango, "Buscar").click()
    _quieto(page)
    msgs = _mensajes(page, t)
    if any(re.search(r"no (se )?encontr|no existe|inv[aá]lid|error", m, re.I) for m in msgs):
        raise RuntimeError(f"TAD no encontró {normal}: {msgs[-1][:200]}")
    _boton(page, _rango(page, "Añadir Documentos"), "Añadir").click()
    _quieto(page)
    msgs = _mensajes(page, t)
    if any(re.search(r"error|no se pudo|ya fue|debe", m, re.I) for m in msgs):
        raise RuntimeError(f"TAD no añadió {normal}: {msgs[-1][:200]}")
    fin = time.time() + 15
    while time.time() < fin:
        if num in _texto_rango(page, _rango(page, "Añadir Documentos")):
            t.anotar(f"TAD: documento {normal} añadido.")
            return normal
        page.wait_for_timeout(500)
    raise RuntimeError(f"{normal} no quedó en la lista de documentos de TAD.")


def armar(page, datos, t):
    """1) a 3): deja el formulario completo, SIN confirmar ni enviar."""
    page = abrir_formulario(page, t)
    quien = agregar_destinatario(page, datos["cuit"], t)
    completar_texto(page, datos["referencia"], datos["mensaje"], t)
    hechos = [agregar_documento(page, d, t) for d in datos["documentos"]]
    return {"destinatario": quien, "documentos": hechos, "page": page}


def confirmar(page, t):
    """4a) «Confirmar» (abajo del template): arma el «Contenido de la Notificación» (vista previa). No envía."""
    rango = _rango(page, "Seleccionar template de la notificación")
    _boton(page, rango, "Confirmar", envio=True).click()
    _quieto(page)
    msgs = _mensajes(page, t)
    if any(re.search(r"error|debe|obligatori|complet|seleccion", m, re.I) for m in msgs):
        raise RuntimeError("TAD no aceptó el contenido al confirmar: " + msgs[-1][:200])
    t.anotar("TAD: contenido confirmado (vista previa armada).")
    try:     # que la vista previa quede a la vista en la Ventana remota
        page.locator(".z-label:visible, span:visible").filter(
            has_text=re.compile(r"^\s*Contenido de la Notificaci.n\s*$")).first.scroll_into_view_if_needed()
    except Exception:
        pass


RX_GENERADA = re.compile(r"generado correctamente la notificaci[oó]n.{0,80}?n[uú]mero\s+([A-Z]{2,6}-\d{4}-\d{5,9}-+GCABA-[A-Z0-9]+)",
                         re.I | re.S)


def notificacion_generada(page):
    """Número de la notificación si GEDO ya muestra «Se ha generado correctamente la notificación y se le
    ha asignado el número NOTIF-…» (por ejemplo, porque se tocó «Generar» a mano en la Ventana remota)."""
    try:
        txt = page.evaluate(
            r"""() => [...document.querySelectorAll('div, span, td')].filter(e => {
                  const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0;
                }).map(e => e.innerText || '').filter(x => /generado correctamente la notificaci/i.test(x))
                  .sort((a, b) => a.length - b.length)[0] || ''""")
    except Exception:
        return None
    m = RX_GENERADA.search(txt or "")
    return re.sub(r"-+", "-", m.group(1)).upper() if m else None


def generar_y_enviar(page, conocidos, carpeta, t, al_enviar=None):
    """4b) «Generar Notificación y enviar» (si pide firma: «Firmar con Certificado») → número → PDF.
    Nunca la manda dos veces: si ya figura generada, usa ese número; si GEDO dice «Primero deberá
    confirmar el contenido» (y no se generó nada), confirma de nuevo y reintenta una sola vez."""
    numero = notificacion_generada(page)
    if numero:
        t.anotar(f"TAD: la notificación ya estaba generada ({numero}): no la vuelvo a enviar.")
    reintento = False
    while not numero:
        antes = gedo._numeros(page) | set(conocidos)
        boton = page.locator("button:visible").filter(has_text=re.compile(r"^\s*Generar Notificaci.n y enviar\s*$")).first
        navegador.ultimo_control(t)                       # si lo descartaron (o ya quedó viejo), no sale
        if al_enviar:
            al_enviar()
        boton.click()
        t.anotar("TAD: «Generar Notificación y enviar»…")
        fin = time.time() + 300
        firmado = False
        pedir_confirmar = False
        while time.time() < fin and not numero:
            page.wait_for_timeout(1500)
            numero = notificacion_generada(page)          # el cartel de «se ha generado correctamente»
            if numero:
                break
            vs = gedo._ventanas(page)
            if not firmado and any("Firmar con Certificado" in " ".join(v["botones"]) for v in vs):
                if gedo._click_js(page, "", r"^Firmar con [Cc]ertificado"):
                    firmado = True
                    t.anotar("TAD: «Firmar con Certificado»…")
                continue
            for v in vs:
                if re.search(r"(seguro|confirma|desea)", v["texto"], re.I) and any(b in ("Sí", "Si", "Yes", "Aceptar") for b in v["botones"]):
                    t.anotar("TAD pregunta: " + v["texto"][:160])
                    gedo._click_js(page, v["titulo"] or "", r"^(Sí|Si|Yes|Aceptar)$")
            textos = " ".join(v["texto"] for v in vs)
            vistos = gedo._numeros(page) | {re.sub(r"-+", "-", m.group(0)) for m in gedo.RX_NUMERO.finditer(textos)}
            nuevos = sorted(n for n in vistos - antes if not n.startswith(("EX-", "RE-", "PV-", "IF-")))
            if nuevos:
                numero = nuevos[0]
                t.anotar("TAD dice: " + (textos[:220] or "(sin mensaje)"))
                break
            errores = [v["texto"] for v in vs if re.search(r"(error|no se pudo|fall[oó])", v["texto"], re.I)]
            if errores:
                numero = notificacion_generada(page)
                if numero:
                    break
                if re.search(r"confirmar el contenido", errores[-1], re.I) and not reintento:
                    pedir_confirmar = True
                    break
                raise RuntimeError("TAD informó un error al generar la notificación: " + errores[-1][:200])
        if numero or not pedir_confirmar:
            break
        # GEDO no tomó el «Confirmar» (y no generó nada): se confirma otra vez y se reintenta UNA vez
        _mensajes(page, t)
        reintento = True
        t.anotar("TAD: GEDO pidió confirmar el contenido otra vez: confirmo y reintento.")
        confirmar(page, t)
    _mensajes(page, t)
    if not numero:
        raise RuntimeError("No apareció el número de la notificación TAD: revisá en GEDO → Notificaciones "
                           "Electronicas → Tablero de control si se envió (no la vuelvas a mandar sin mirar).")
    t.anotar("TAD: notificación generada " + numero)
    pdf = None
    try:
        pdf = gedo.descargar_documento(page, numero, carpeta, t)
    except (Exception, navegador.Cancelado) as e:         # ya salió: su número no se pierde
        t.anotar(f"TAD: no pude descargar {numero}: {e}")
    return numero, pdf


def notificar(page, n, caso, cfg, t, carpeta, confirmar_envio=None, ensayo=False, al_enviar=None):
    """Notifica por TAD. confirmar_envio(resumen) → True para enviar (si devuelve False, no se envía).
    `al_enviar()` se llama justo antes de «Generar Notificación y enviar» (desde ahí puede haber salido)."""
    datos = leer_bloque(n)
    datos["referencia"] = datos["referencia"] or caso.get("expediente") or ""
    if len(datos["cuit"]) != 11:
        raise RuntimeError(f"El CUIT de TAD tiene que tener 11 números (llegó «{n.get('cuit')}»).")
    if not datos["documentos"]:
        raise RuntimeError("No hay documentos SADE para adjuntar en TAD (RE / PV).")
    if not datos["mensaje"]:
        raise RuntimeError("Falta el texto (Mensaje) de la notificación TAD.")
    armado = armar(page, datos, t)
    page = armado["page"]
    res = {"cuit": datos["cuit"], "empresa": datos["empresa"], "documentos": armado["documentos"],
           "destinatario": armado["destinatario"]}
    if ensayo:
        res["ensayo"] = True
        return res
    confirmar(page, t)
    page.bring_to_front()
    if confirmar_envio and not confirmar_envio(f"CUIT {datos['cuit']} ({datos['empresa'] or 'empresa'}) · "
                                               + ", ".join(armado["documentos"])):
        res["no_enviada"] = True
        return res
    conocidos = set(armado["documentos"]) | {datos["referencia"], caso.get("expediente") or ""}
    numero, pdf = generar_y_enviar(page, conocidos, carpeta, t, al_enviar)
    res.update(numero=numero, pdf=pdf)
    return res
