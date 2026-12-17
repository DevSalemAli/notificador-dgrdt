"""
GEDO (SADE GCABA): importa un PDF, lo firma y descarga el documento final.

Pasos (los mismos que a mano):
  Inicio de Documento → Documento Electrónico: NOTIF → Producirlo yo mismo →
  Referencia + Seleccionar Archivo (el PDF) → Firmar Yo Mismo el Documento → firmar →
  número …-AAAA-…-GCABA-DGRDT → descargar el PDF.

Lo usan la notificación fehaciente (NOTIF, el PDF del mail enviado), el acta de una audiencia física (ACTFO, el acta
escaneada) y las denuncias de EMOVA (ANEX). La presentación de un sindicato (DOCPJ) está en apertura.py.
"""
import datetime as dt
import json
import os
import re
import time

import navegador
from rutas import BASE

URL_GEDO = navegador.URL_GEDO
RX_NUMERO = re.compile(r"\b[A-Z]{2,6}-\d{4}-\d{5,9}-+GCABA-[A-Z0-9]+\b")
RX_SI = r"^(Sí|Si|SI|SÍ|Yes)$"
# cómo nombra GEDO a cada tipo: se controla que haya tomado el correcto y sirve para encontrar su tarea en el buzón
TIPOS = {
    "NOTIF": r"notificaci[oó]n\s+fehaciente",
    "ACTFO": r"ol[oó]grafa",
    "ANEX": r"\banexo\b",
    "DOCPJ": r"persona[s]?\s+jur[ií]dica",
}
# lo que dice «Iniciar Producción de Documento» cuando tomó ese tipo, si no nombra al tipo (mirado en GEDO el 16/12/2026)
DESCRIPCION = {
    "ANEX": r"adjunta\s+informaci[oó]n\s+propia",
    "ACTFO": r"42\s*-\s*SECLYT\s*-\s*2012",
}
TAREAS = os.path.join(BASE, "tareas_gedo.json")      # documentos que el agente dejó empezados en el buzón


def _listo(page):
    """¿Esta pestaña muestra GEDO con la sesión iniciada?"""
    u = page.url or ""
    try:
        return "gedo-web" in u and "login" not in u and "oidc_callback" not in u \
            and page.get_by_text("Inicio de Documento").count() > 0
    except Exception:
        return False


def _esperar_sesion(page, t):
    return navegador.esperar_sade(page, t, "GEDO", URL_GEDO, _listo)


def abrir(page, t):
    """GEDO con la sesión iniciada y el buzón limpio, sin ventanas de antes. Devuelve la pestaña."""
    navegador.ir(page, URL_GEDO)
    page = _esperar_sesion(page, t)
    navegador.pausa(page, 1.5)
    return page


def preparar_sesion(page, t):
    """Antes de notificar: GEDO abierto con la sesión iniciada (si pide login, espera con ✋)."""
    navegador.ir(page, URL_GEDO)
    return _esperar_sesion(page, t)


def _ventana(page, titulo):
    return page.locator(".z-window-modal, .z-window-highlighted").filter(has_text=titulo).last


def _click_texto(scope, texto, exacto=True, timeout=15000):
    el = scope.get_by_text(texto, exact=exacto).last
    el.wait_for(state="visible", timeout=timeout)
    el.click()
    return el


def _cerrar_mensajes(page, t):
    """Cierra cartelitos de ZK (Error / Información) y devuelve su texto."""
    textos = []
    for _ in range(3):
        box = page.locator(".z-messagebox-window").filter(has=page.locator("button"))
        if not box.count() or not box.last.is_visible():
            break
        txt = re.sub(r"\s+", " ", box.last.inner_text())
        textos.append(txt)
        t.anotar("GEDO dice: " + txt[:200])
        btn = box.last.get_by_role("button").first
        btn.click()
        navegador.pausa(page, 1)
    return textos


# ------------------------------------------------------------------ tareas que quedaron empezadas
# OJO: «Producirlo yo mismo» ya deja una tarea en el buzón de GEDO, aunque después se cancele, y GEDO no deja borrarla:
# si algo falla, la próxima vez se REUTILIZA esa misma tarea en vez de crear otra.
def _leer_tareas():
    try:
        with open(TAREAS, encoding="utf-8") as f:
            lista = json.load(f)
    except Exception:
        return []
    # (las primeras versiones guardaban solo la fecha: eran todas DOCPJ)
    return [x if isinstance(x, dict) else {"tipo": "DOCPJ", "marca": x} for x in lista if isinstance(x, (str, dict))]


def _guardar_tareas(lista):
    with open(TAREAS, "w", encoding="utf-8") as f:
        json.dump(lista[-20:], f, ensure_ascii=False)


def tarea_terminada(marca):
    """El documento ya se firmó: esa tarea no está más en el buzón."""
    _guardar_tareas([x for x in _leer_tareas() if x["marca"] != marca])


def _minutos_cerca(marca):
    """GEDO muestra la tarea con fecha y minuto: se acepta el minuto anotado, el anterior y el siguiente."""
    try:
        m = dt.datetime.strptime(marca, "%d-%m-%Y %H:%M")
    except ValueError:
        return []
    return [(m + dt.timedelta(minutes=k)).strftime("%d-%m-%Y %H:%M") for k in (0, 1, -1)]


def _tarea_empezada(page, acronimo, t):
    """¿Quedó una tarea de ese tipo de un intento anterior del agente? La abre («Ejecutar») y devuelve su marca."""
    for tarea in _leer_tareas():
        if tarea.get("tipo") != acronimo:
            continue
        for minuto in _minutos_cerca(tarea["marca"]):
            filas = page.locator("tr.z-listitem, tr.z-row").filter(has_text=minuto).filter(
                has_text="Confeccionar Documento").filter(has_text=re.compile(TIPOS[acronimo], re.I))
            visibles = [filas.nth(i) for i in range(filas.count()) if filas.nth(i).is_visible()]
            if len(visibles) != 1:
                continue
            visibles[0].locator("button").last.click()           # Acciones: «Ejecutar» → ▶
            try:
                _ventana(page, "Producir documento").wait_for(state="visible", timeout=20000)
                t.anotar(f"GEDO: uso la tarea que había quedado empezada ({minuto}) en vez de crear otra.")
                return tarea["marca"]
            except Exception:
                return None
    return None


# ------------------------------------------------------------------ producir un documento
def _elegir_tipo(page, win, acronimo, t):
    """Escribe el acrónimo y controla que GEDO haya tomado ESE tipo de documento."""
    rx = re.compile("|".join(x for x in (TIPOS.get(acronimo) or re.escape(acronimo), DESCRIPCION.get(acronimo)) if x), re.I)
    inp = win.locator("input.z-bandbox-input").first
    for tecla in ("Enter", "Tab") if acronimo == "NOTIF" else ("Tab", "Tab"):     # (con Enter solo, a veces no lo toma)
        inp.click()
        inp.fill("")
        inp.type(acronimo, delay=60)
        inp.press(tecla)
        for _ in range(16):
            navegador.pausa(page, 0.5)
            if rx.search(win.inner_text()):
                return
    # plan B: abrir el buscador de tipos y elegir la fila con ese acrónimo
    win.locator("a[id$='-btn']").first.click()
    navegador.pausa(page, 1.5)
    pop = page.locator(".z-bandbox-popup.z-bandbox-open").first
    buscar = pop.locator("input.z-textbox").first
    buscar.fill(acronimo)
    navegador.pausa(page, 2.5)
    filas = pop.locator("tr.z-treerow")
    for i in range(filas.count()):
        celdas = [c.strip() for c in filas.nth(i).locator("td").all_inner_texts()]
        if len(celdas) > 1 and celdas[1].upper() == acronimo.upper():
            filas.nth(i).locator("td").first.click()
            break
    navegador.pausa(page, 2)
    if not rx.search(win.inner_text()):
        raise RuntimeError(f"GEDO no reconoció el tipo de documento {acronimo}.")


def iniciar(page, acronimo, t):
    """Deja abierta la ventana «Producir documento» de ese tipo: la tarea que haya quedado empezada o una nueva.
    Devuelve (ventana, marca de la tarea)."""
    marca = _tarea_empezada(page, acronimo, t)
    if not marca:
        _click_texto(page, "Inicio de Documento")
        win = _ventana(page, "Iniciar Producción de Documento")
        win.wait_for(state="visible", timeout=20000)
        navegador.pausa(page, 0.6)
        _elegir_tipo(page, win, acronimo, t)
        t.revisar_cancelacion()
        marca = dt.datetime.now().strftime("%d-%m-%Y %H:%M")
        _guardar_tareas(_leer_tareas() + [{"tipo": acronimo, "marca": marca}])    # desde acá la tarea ya existe en el buzón
        _click_texto(win, "Producirlo yo mismo")
        fin = time.time() + 30
        while time.time() < fin:
            navegador.pausa(page, 0.7)
            vs = _ventanas(page)
            if any(v["titulo"].startswith("Producir documento") for v in vs):
                break
            for v in vs:                                   # «…datos propios obligatorios… ¿Desea continuar?» → Sí
                if any(re.search(RX_SI, b) for b in v["botones"]):
                    t.anotar("GEDO pregunta: " + v["texto"][:130] + " → Sí")
                    _click_js(page, v["titulo"], RX_SI)
                    navegador.pausa(page, 1)
    prod = _ventana(page, "Producir documento")
    prod.wait_for(state="visible", timeout=30000)
    navegador.pausa(page, 1)
    return prod, marca


def importar_pdf(page, prod, pdf, t):
    """«Seleccionar Archivo»: sube el PDF a la ventana «Producir documento»."""
    with page.expect_file_chooser(timeout=20000) as fc:
        _click_texto(prod, "Seleccionar Archivo")
    fc.value.set_files(pdf)
    nombre = os.path.basename(pdf)[:30]
    fin = time.time() + 90
    while time.time() < fin and nombre not in prod.inner_text():
        navegador.pausa(page, 0.5)
    tomado = nombre in prod.inner_text()
    avisos = _cerrar_mensajes(page, t)
    if not tomado or any(re.search(r"\berror\b|no se pudo|no es v[aá]lido|excede|supera", a, re.I) for a in avisos):
        raise RuntimeError("GEDO no tomó el PDF" + (": " + avisos[-1][:200] if avisos else "."))


def ya_firmado(page, t, referencia, prefijos):
    """En un reintento: ¿el intento anterior llegó a firmarlo? Busca en el buzón de GEDO (Avisos) un número que no estaba
    antes de apretar «Firmar» (`t.antes_firma`). Devuelve ese número o "": así nunca se firma dos veces lo mismo."""
    antes = getattr(t, "antes_firma", None)
    if antes is None:
        return ""
    navegador.pausa(page, 3)
    plano = lambda x: re.sub(r"[^a-z0-9]", "", str(x or "").lower())
    nuevos = sorted(n for n in _numeros(page) - antes if n.startswith(tuple(prefijos)))
    if len(nuevos) > 1:                                     # más de uno: el que dice la misma referencia
        con_ref = [n for n in nuevos if any(plano(referencia) in plano(f) for f in
                   page.locator("tr").filter(has_text=n).all_inner_texts())]
        nuevos = con_ref if len(con_ref) == 1 else []
    if nuevos:
        t.anotar(f"GEDO: ya había quedado firmado ({nuevos[0]}): no lo firmo de nuevo.")
        return nuevos[0]
    return ""


def producir(page, acronimo, referencia, pdf, carpeta, t, prefijos, firmar=True, al_firmar=None, confirmar=None):
    """Importa un PDF en GEDO con ese tipo de documento, lo firma y lo descarga. `al_firmar()` se llama justo antes de
    apretar «Firmar» (desde ahí el documento puede existir) y `confirmar(paso, resumen)`, si está, frena antes de eso.
    Devuelve {"numero", "pdf", "referencia", "firmado"}."""
    referencia = re.sub(r"\s+", " ", referencia or "").strip()[:250]
    if not referencia:
        raise RuntimeError("Falta la referencia para GEDO.")
    if not os.path.exists(pdf or ""):
        raise RuntimeError("No encuentro el PDF para importar en GEDO.")
    page = abrir(page, t)
    numero = ya_firmado(page, t, referencia, prefijos)
    if not numero:
        prod, marca = iniciar(page, acronimo, t)
        ref = prod.locator("input.z-textbox").first
        ref.fill(referencia)
        ref.press("Tab")
        navegador.pausa(page, 0.5)
        importar_pdf(page, prod, pdf, t)
        t.anotar(f"GEDO: {acronimo}, referencia «{referencia}» y PDF importado.")
        if not firmar:
            _click_texto(prod, "Guardar")
            navegador.pausa(page, 2)
            _cerrar_mensajes(page, t)
            t.anotar("GEDO: documento guardado SIN firmar (modo prueba / firma desactivada).")
            return {"numero": "", "pdf": "", "referencia": referencia, "firmado": False}
        # antes de firmar se anotan los números que ya están en pantalla, para no confundirlos con el nuevo
        antes = t.antes_firma = _numeros(page)
        if confirmar:
            confirmar("firmar", f"{acronimo}, referencia «{referencia}»")
        navegador.ultimo_control(t)
        if al_firmar:
            al_firmar()
        # (si mientras preguntaba lo firmaste vos en la Ventana remota, la ventana ya no está: solo se busca el número)
        if not confirmar or any(v["titulo"].startswith("Producir documento") for v in _ventanas(page)):
            if not _click_js(page, "Producir documento", r"^Firmar Yo Mismo"):
                _click_texto(prod, "Firmar Yo Mismo el Documento")
        numero = _firmar(page, referencia, antes, t, prefijos)
        tarea_terminada(marca)
    t.antes_firma = None                                    # (el próximo documento de este trabajo es otro)
    # Descargar: si falla no importa, el documento ya existe y su número no se pierde
    pdf_final = ""
    try:
        pdf_final = _descargar(page, numero, carpeta, t)
    except Exception as e:
        t.anotar("No pude descargar el documento firmado desde Avisos (" + str(e)[:120] + "): lo busco por número.")
        try:            # plan B: barra de búsqueda → Consultas → Descargar (el mismo camino que el RE)
            pdf_final = descargar_documento(page, numero, carpeta, t)
        except (Exception, navegador.Cancelado) as e2:
            t.anotar("No pude descargar el documento firmado: " + str(e2)[:200])
    except navegador.Cancelado:
        pass                                                # corta en el próximo paso, con este ya anotado
    return {"numero": numero, "pdf": pdf_final, "referencia": referencia, "firmado": True}


def notificacion_fehaciente(page, referencia, pdf_mail, carpeta, cfg, prueba, t, al_firmar=None):
    """La notificación (NOTIF): el PDF del mail enviado."""
    return producir(page, cfg.get("gedo_tipo_documento") or "NOTIF", referencia, pdf_mail, carpeta, t, ("PV-", "IF-"),
                    firmar=not prueba and cfg.get("gedo_firmar", True), al_firmar=al_firmar)


def acta_firmada(page, referencia, pdf, carpeta, cfg, t, al_firmar=None):
    """El acta de una audiencia física (ACTFO, «acta firma ológrafa»): el acta escaneada."""
    return producir(page, "ACTFO", referencia, pdf, carpeta, t, ("IF-",), al_firmar=al_firmar)


def _ventanas(page):
    """Ventanas emergentes visibles de GEDO con su título y sus botones (para decidir qué apretar)."""
    return page.evaluate(r"""() => [...document.querySelectorAll('.z-window-modal, .z-window-highlighted, .z-messagebox-window')]
      .filter(w => w.getBoundingClientRect().width > 0)
      .map(w => ({
        titulo: ((w.querySelector('[class*="-header"]') || {}).innerText || '').trim(),
        texto: (w.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 400),
        botones: [...w.querySelectorAll('button, .z-button')].filter(b => b.getBoundingClientRect().width > 0)
                   .map(b => (b.innerText || b.title || '').trim().replace(/\s+/g, ' ')).filter(Boolean)
      }))""")


def _numeros(page):
    try:
        txt = page.locator("body").inner_text()
    except Exception:
        return set()
    return {re.sub(r"-+", "-", m.group(0)) for m in RX_NUMERO.finditer(txt)}


def _click_js(page, titulo_ventana, rx_boton):
    """Aprieta un botón de una ventana de GEDO por código (los clics comunes a veces no llegan,
    por la vista previa del PDF). Devuelve el texto del botón o None."""
    return page.evaluate(
        r"""([tit, src]) => {
          const rx = new RegExp(src);
          const wins = [...document.querySelectorAll('.z-window-modal, .z-window-highlighted, .z-messagebox-window')]
            .filter(w => w.getBoundingClientRect().width > 0 && (!tit || (w.innerText || '').includes(tit)));
          for (const w of wins.reverse()) {
            const b = [...w.querySelectorAll('button, .z-button')]
              .find(b => b.getBoundingClientRect().width > 0 && rx.test((b.innerText || b.title || '').trim().replace(/\s+/g, ' ')));
            if (b) { b.click(); return (b.innerText || b.title || '').trim(); }
          }
          return null;
        }""",
        [titulo_ventana, rx_boton],
    )


def _firmar(page, referencia, antes, t, prefijos=("PV-", "IF-")):
    """Ventana «Firma De Documento» → «Firmar con Certificado». Si no la reconoce, espera a que
    firmes vos. El número se toma comparando con los que ya estaban en pantalla (`antes`);
    `prefijos`: cómo puede empezar (la notificación es PV-/IF-, la presentación es RE-)."""
    hecho = None
    for _ in range(40):
        navegador.pausa(page, 1)
        vs = _ventanas(page)
        if any("Firma De Documento" in v["titulo"] or "Firmar con Certificado" in " ".join(v["botones"]) for v in vs):
            hecho = _click_js(page, "", r"^Firmar con [Cc]ertificado")
            if hecho:
                break
    if hecho:
        t.anotar("GEDO: «Firmar con Certificado»…")
    else:
        t.anotar("✋ No encontré «Firmar con Certificado»: firmá vos en la pestaña de GEDO (yo espero el número).")
    # confirmaciones y espera del número nuevo
    # (acá no se corta aunque lo descarten: ya se firmó y hay que saber el número)
    fin = time.time() + 300
    while time.time() < fin:
        navegador.pausa(page, 2)
        vs = _ventanas(page)
        for v in vs:
            if re.search(r"(seguro|confirma|desea firmar|desea continuar)", v["texto"], re.I):
                t.anotar("GEDO pregunta: " + v["texto"][:150])
                _click_js(page, v["titulo"] or "", r"^(Sí|Si|Aceptar|Firmar|Confirmar)$")
        nuevos = sorted(n for n in _numeros(page) - antes if n.startswith(tuple(prefijos)))
        if nuevos:
            num = next((n for n in nuevos if n.startswith(prefijos[0])), nuevos[0])
            t.anotar("GEDO: documento firmado " + num)
            navegador.pausa(page, 1.5)
            _cerrar_mensajes(page, t)
            return num
        errores = [v["texto"] for v in vs if re.search(r"(error|no se pudo|fall[oó])", v["texto"], re.I)]
        if errores:
            raise RuntimeError("GEDO informó un error al firmar: " + errores[-1][:200])
    raise RuntimeError("No apareció el número del documento firmado (revisá la pestaña de GEDO).")


def _descargar(page, numero, carpeta, t):
    """Descarga el PDF firmado desde 'Avisos' del buzón (fila del documento → Descargar)."""
    page = abrir(page, t)
    fila = page.locator("tr").filter(has_text=numero).first
    fila.wait_for(state="visible", timeout=30000)
    return _descargar_fila(page, fila, numero, carpeta, t)


def descargar_documento(page, numero, carpeta, t):
    """Cualquier documento por su número (ej. el RE de la presentación): barra «Ingrese número SADE»
    de GEDO → pestaña Consultas → fila del documento → Acciones «Descargar» → ▶. Devuelve la ruta."""
    page = abrir(page, t)
    numero = re.sub(r"-+", "-", numero.strip().upper())
    caja = page.locator("input[placeholder*='número SADE']").first
    caja.wait_for(state="visible", timeout=30000)
    caja.fill(numero)
    caja.press("Enter")
    fin = time.time() + 45
    fila = None
    while time.time() < fin and fila is None:
        navegador.pausa(page, 1)
        filas = page.locator("tr").filter(has=page.locator("td", has_text=numero))
        for i in range(filas.count()):
            f = filas.nth(i)
            if f.locator("input.z-combobox-input").count():      # la fila de resultados (con Acciones)
                fila = f
                break
        msgs = _cerrar_mensajes(page, t)
        if any(re.search(r"no (existe|se encontr)|sin resultados|no tiene permiso", m, re.I) for m in msgs):
            raise RuntimeError(f"GEDO no encontró {numero}: {msgs[-1][:160]}")
    if fila is None:
        raise RuntimeError(f"GEDO no mostró {numero} en Consultas.")
    fila.scroll_into_view_if_needed()
    return _descargar_fila(page, fila, numero, carpeta, t)


def _descargar_fila(page, fila, numero, carpeta, t):
    combo = fila.locator("input.z-combobox-input").first
    if combo.count() and "Descargar" not in (combo.input_value() or ""):
        combo.fill("Descargar")
    destino = os.path.join(carpeta, numero + ".pdf")
    ctx = page.context
    paginas_antes = set(ctx.pages)
    try:
        with page.expect_download(timeout=45000) as dl:
            fila.locator("button").last.click()
        # se vuelve a pedir el archivo con la sesión (más confiable que la carpeta temporal de descargas)
        r = ctx.request.get(dl.value.url)
        if r.status == 200 and r.body()[:4] == b"%PDF":
            with open(destino, "wb") as f:
                f.write(r.body())
        else:
            dl.value.save_as(destino)
    except Exception:
        # a veces GEDO abre el PDF en una pestaña en vez de descargarlo
        nuevas = [p for p in ctx.pages if p not in paginas_antes]
        if not nuevas:
            raise
        url = nuevas[-1].url
        r = ctx.request.get(url)
        if r.status != 200 or not r.body()[:4] == b"%PDF":
            raise RuntimeError("GEDO no entregó el PDF del documento.")
        with open(destino, "wb") as f:
            f.write(r.body())
        nuevas[-1].close()
    t.anotar("GEDO: descargado " + os.path.basename(destino))
    return destino


def mantener_sesion(ctx):
    """Evita que SADE cierre la sesión por inactividad, desde la MISMA pestaña que está abierta: la página
    manda un aviso mínimo («sigo acá»), sin recargar ni abrir nada. Devuelve cuántas pestañas avisaron.

    OJO: no pedir GEDO ni Expediente por detrás (así era hasta el 15/12): SADE admite una sola pantalla por
    usuario y, al pedir otra, la que estaba abierta quedaba vieja y volvía al inicio de sesión."""
    n = 0
    for pg in navegador.pestanias_sade(ctx):
        try:
            n += bool(pg.evaluate("""() => {
              if (!window.zk || !window.zAu || !zk.Desktop) return false;
              const d = zk.Desktop.$();
              if (!d) return false;
              zAu.send(new zk.Event(d, 'dummy', null, {ignorable: true, serverAlive: true}), 0);
              return true; }"""))
        except Exception:
            pass
    return n
