"""
Expediente Electrónico (SADE): vincula documentos al expediente y realiza el pase.

Pasos (los mismos que a mano):
  1) En la barra de búsqueda de arriba se busca el EX → fila del expediente → Acciones: Tramitar
     (si no está adquirido: Adquirir → Sí).
  2) Pestaña Documentos → Número SADE (Actuación / Año / Número / Repartición) → «Vincular Documentos»
     (uno por uno: el IF/PV notificado y la/s notificación/es fehaciente/s).
  3) «Realizar Pase» → Motivo, Estado: Tramitación, Repartición: DGRDT, Sector: COLECTIVAS → «Realizar Pase».
"""
import re
import time

import navegador

URL_EE = navegador.URL_EE
RX_NUM = re.compile(r"^\s*([A-Z]{2,6})\s*-\s*(\d{4})\s*-\s*(\d{2,9})(?:\s*-\s*)+GCABA\s*-\s*([A-Z0-9]+)", re.I)


RX_CORTO = re.compile(r"^\s*([A-Z]{2,6})\s*-\s*(\d{4})\s*-\s*(\d{2,9})\s*-?\s*$", re.I)


class NoExiste(Exception):
    """El número de expediente no existe en SADE (por ejemplo, mal escrito en el acta)."""


class NoSePuedeAbrir(Exception):
    """SADE no deja abrir el EX en Tramitación (asignado a otro usuario o a un grupo ajeno):
    no se va a poder vincular ni hacer el pase hasta que se lo pasen al usuario."""


SI = ("Sí", "Si", "SI", "SÍ", "Yes")          # SADE pregunta a veces en castellano y a veces en inglés
RX_SI = r"^(Sí|Si|SI|SÍ|Yes)$"
RX_ASIGNADA = re.compile(r"asignad|no se encuentra en su buz|adquir", re.I)


def _es_login(u):
    return bool(navegador.RX_LOGIN_SADE.search(u or ""))


def partes(num):
    m = RX_NUM.match(num or "")
    if not m:
        raise RuntimeError(f"Número SADE inválido: {num}")
    # SADE usa 8 dígitos con ceros adelante (EX-2026-01234567), aunque en las actas a veces
    # se escriba sin el cero (EX-2026-1234567): sin esto la búsqueda no lo encuentra.
    return m.group(1).upper(), m.group(2), m.group(3).zfill(8), m.group(4).upper()


def normalizar(num, reparticion=""):
    """Número escrito a mano → 'EX-2026-01234567-GCABA-DGRDT'. Acepta '- -', minúsculas y espacios;
    si falta la repartición (ej. 'EX-2026-1234567') usa la que se indique. ValueError si no se entiende."""
    s = (num or "").strip().upper()
    m = RX_NUM.match(s)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}-GCABA-{m.group(4)}"
    m = RX_CORTO.match(s)
    if m and reparticion:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}-GCABA-{reparticion.upper()}"
    raise ValueError(f"No entiendo el número «{num}» (formato: EX-AAAA-NNNNNNNN-GCABA-REPARTICIÓN).")


def patron(num):
    """Regex que encuentra ESE número en un texto, escrito con o sin ceros y con o sin '-GCABA-REP'."""
    tipo, anio, numero, rep = partes(num)
    return re.compile(rf"\b{tipo}\s*-\s*{anio}\s*-\s*0*{int(numero)}(?:(?:\s*-\s*)+GCABA\s*-\s*{rep})?\b", re.I)


def _ventanas(page):
    import gedo
    return gedo._ventanas(page)


def _click_js(page, titulo, rx):
    import gedo
    return gedo._click_js(page, titulo, rx)


def _cerrar_avisos(page, t):
    """Cierra cartelitos (Error / Información / Confirmación con OK) y devuelve sus textos."""
    textos = []
    for _ in range(4):
        vs = [v for v in _ventanas(page) if v["botones"] and set(v["botones"]) <= {"OK", "Aceptar", "Cerrar"}]
        if not vs:
            break
        v = vs[-1]
        textos.append(v["texto"])
        t.anotar("SADE dice: " + v["texto"][:220])
        _click_js(page, v["titulo"], r"^(OK|Aceptar|Cerrar)$")
        time.sleep(1)
    return textos


def _ee_listo(pg):
    """¿Esta pestaña muestra Expediente Electrónico con la sesión iniciada (barra de búsqueda visible)?"""
    try:
        if pg.is_closed():
            return False
        u = pg.url or ""
        if not ("eue-pr" in u and "expedientes-web" in u) or _es_login(u) or "login" in u:
            return False
        caja = pg.locator("input[placeholder*='número SADE']")
        return caja.count() > 0 and caja.first.is_visible()
    except Exception:
        return False


def _esperar_sesion(page, t):
    return navegador.esperar_sade(page, t, "SADE", URL_EE, _ee_listo)


def abrir(page, t):
    """Expediente Electrónico con la sesión iniciada, en el buzón. Devuelve la pestaña (puede ser otra)."""
    navegador.ir(page, URL_EE)
    page = _esperar_sesion(page, t)
    navegador.pausa(page, 1.5)
    return page


def _confirmar_si(page, t, rondas=3):
    """Contesta que sí a las preguntas de SADE (ej. «Se ha adquirido la tarea… indique la operación que
    desea realizar» Yes / No). Si quedan abiertas, tapan la pantalla y ningún clic llega."""
    hubo = False
    for _ in range(rondas):
        vs = [v for v in _ventanas(page) if any(b in SI for b in v["botones"])]
        if not vs:
            break
        for v in vs:
            t.anotar("SADE pregunta: " + v["texto"][:160] + " → Sí")
            _click_js(page, v["titulo"], RX_SI)
            hubo = True
        navegador.pausa(page, 2)
    return hubo


def _tramitacion(page, ex):
    return page.locator(".z-window").filter(has_text=re.compile(r"Expediente:\s*" + re.escape(ex[:16]))).last


def _buscar(page, expediente, t):
    """Busca el EX con la barra de arriba de SADE y espera el resultado.
    Si SADE responde «El número SADE no existe», cierra el cartel y lanza NoExiste."""
    tipo, anio, numero, rep = partes(expediente)
    ex_txt = f"EX-{anio}-{numero}"
    caja = page.locator("input[placeholder*='número SADE']").first
    caja.wait_for(state="visible", timeout=20000)
    caja.fill(f"EX-{anio}-{numero}- -GCABA-{rep}")
    page.locator("button[title='Buscar']").first.click()
    fin = time.time() + 30
    while time.time() < fin:
        try:
            filas = page.locator("tr").filter(has_text=ex_txt)
            for i in range(filas.count()):
                if filas.nth(i).is_visible():
                    return filas.nth(i)
            if any(re.search(r"no existe", v["texto"], re.I) for v in _ventanas(page)):
                _cerrar_avisos(page, t)
                raise NoExiste(f"{expediente} no existe en SADE.")
        except NoExiste:
            raise
        except Exception:
            # al apretar «Buscar», SADE cambia solo de página (…/panelUsuario.zul): mientras cambia no se puede
            # leer, pero el resultado aparece igual. Solo es un problema si terminó en el inicio de sesión.
            if page.is_closed() or _es_login(page.url):
                raise
        navegador.pausa(page, 1)
    raise RuntimeError(f"No encontré {ex_txt} en SADE.")


def _buscar_con_sesion(page, expediente, t):
    """Abre Expediente Electrónico (esperando el login si hace falta) y busca el EX. A veces la página
    carga y enseguida salta al login (la sesión venció en el medio): ahí se espera el login y se vuelve
    a buscar. Devuelve (pestaña, fila del resultado)."""
    for intento in range(3):
        page = abrir(page, t)
        try:
            return page, _buscar(page, expediente, t)
        except NoExiste:
            raise
        except Exception:
            if intento < 2 and (_es_login(page.url) or not _ee_listo(page)):
                t.anotar("SADE pidió iniciar sesión (o se cayó) en el medio: espero y vuelvo a buscar.")
                continue
            raise


def verificar(page, expediente, t):
    """Comprueba que el EX exista en SADE (solo lo busca: no lo abre ni lo adquiere).
    Devuelve (pestaña, datos de la fila: Tarea/Estado, Usuario Anterior…). Lanza NoExiste si no existe."""
    page, fila = _buscar_con_sesion(page, expediente, t)
    return page, _leer_fila(fila)


def en_guarda_temporal(page, expediente, t):
    """¿El EX ya está en Guarda Temporal? Lo dice la fila del buscador (no lo abre). Si la ventana del pase sigue abierta no
    se hizo, y no se la toca: se puede terminar ahí a mano."""
    env = _ventana_pase(page)
    if env.count() and env.is_visible():
        return False
    _, fila = verificar(page, expediente, t)
    return any(re.search(r"guarda\s+temporal", str(v), re.I) for v in fila.values())


def _leer_fila(fila):
    """Columnas de la fila de resultados → {'Tarea/Estado': 'Iniciación', 'Usuario Anterior': 'JPEREZ', …}."""
    try:
        d = fila.evaluate(
            r"""(tr) => {
              const grid = tr.closest('.z-grid, .z-listbox');
              const heads = grid ? [...grid.querySelectorAll('.z-column, .z-listheader')].map(h => (h.innerText || '').trim()) : [];
              const cells = [...tr.querySelectorAll(':scope > td')].map(td => (td.innerText || '').trim().replace(/\s+/g, ' '));
              return {heads, cells};
            }""")
        if d and len(d["heads"]) == len(d["cells"]):
            return {h: c for h, c in zip(d["heads"], d["cells"]) if h}
    except Exception:
        pass
    return {}


def _motivo_no_abre(ex_txt, info, avisos):
    estado = info.get("Tarea/Estado") or ""
    previo = info.get("Usuario Anterior") or ""
    m = f"SADE no me deja abrir {ex_txt} para vincular: está asignado a otro usuario o grupo"
    if estado or previo:
        m += " (" + ", ".join(x for x in (f"tarea «{estado}»" if estado else "",
                                          f"usuario anterior {previo}" if previo else "") if x) + ")"
    m += "."
    if avisos:
        m += " SADE dice: «" + re.sub(r"^\s*Error\s*", "", avisos[-1]).replace(" OK", "").strip()[:200] + "»."
    return m


def abrir_expediente(page, expediente, t, info=None):
    """Busca el EX y abre su ventana de Tramitación (Tramitar, o Adquirir → Sí → Tramitar).
    Lanza NoExiste (número mal escrito) o NoSePuedeAbrir (lo tiene otro usuario o grupo)."""
    tipo, anio, numero, rep = partes(expediente)
    ex_txt = f"EX-{anio}-{numero}"
    page, _fila = _buscar_con_sesion(page, expediente, t)     # NoExiste si el número está mal
    def fila_visible():
        fin = time.time() + 30
        while time.time() < fin:
            filas = page.locator("tr").filter(has_text=ex_txt)
            for i in range(filas.count()):
                if filas.nth(i).is_visible():
                    return filas.nth(i)
            time.sleep(1)
        raise RuntimeError(f"No encontré {ex_txt} en SADE.")

    fila_visible()
    time.sleep(3)   # la lista de resultados se vuelve a dibujar un instante después
    fila_info = _leer_fila(fila_visible())
    vistas = set()

    def elegir(opcion):
        for _ in range(4):
            _confirmar_si(page, t, rondas=1)      # una pregunta abierta taparía el clic
            fila = fila_visible()
            boton = fila.locator("a.z-combobox-button").first
            try:
                boton.click(timeout=8000)
            except Exception:
                boton.evaluate("b => b.click()")    # por código, aunque algo lo tape
            time.sleep(1.2)
            pop = page.locator(".z-combobox-popup.z-combobox-open")
            if pop.count():
                vistas.update(x.strip() for x in pop.last.locator(".z-comboitem").all_inner_texts() if x.strip())
                item = pop.last.locator(".z-comboitem").filter(has_text=re.compile(rf"^\s*{opcion}\s*$")).first
                if item.count():
                    item.click()
                    time.sleep(3)
                    return True
                page.keyboard.press("Escape")
            time.sleep(1.5)
        return False

    if not elegir("Tramitar"):
        raise NoSePuedeAbrir(_motivo_no_abre(ex_txt, fila_info, []) + (
            " Opciones que da SADE: " + ", ".join(sorted(vistas)) + "." if vistas else ""))
    adquirido = False
    for _ in range(3):
        if _tramitacion(page, ex_txt).count() and _tramitacion(page, ex_txt).is_visible():
            t.anotar(f"SADE: expediente {ex_txt} abierto en Tramitación.")
            return _tramitacion(page, ex_txt)
        avisos = _cerrar_avisos(page, t)
        _confirmar_si(page, t)                    # confirmaciones «¿Desea…?» → Sí / Yes
        if any(RX_ASIGNADA.search(a) for a in avisos):
            # en el buzón del grupo: «Adquirir» la toma. Si eso también falla, la tiene otro usuario.
            if adquirido or not elegir("Adquirir"):
                raise NoSePuedeAbrir(_motivo_no_abre(ex_txt, fila_info, avisos))
            adquirido = True
            if info is not None:
                info["adquirido"] = True
            # «Se ha adquirido la tarea… indique la operación que desea realizar» → Yes (abre la tramitación)
            _confirmar_si(page, t)
            avisos = _cerrar_avisos(page, t)
            if any(re.search(r"^\s*Error\b|no se puede", a, re.I) for a in avisos):
                raise NoSePuedeAbrir(_motivo_no_abre(ex_txt, fila_info, avisos))
            if not _tramitacion(page, ex_txt).count():
                elegir("Tramitar")
        time.sleep(2)
    raise RuntimeError(f"No pude abrir {ex_txt} en Tramitación.")


def verificar_tramitable(page, expediente, t):
    """Antes de notificar: el EX existe y SADE deja abrirlo en Tramitación (para vincular y hacer el pase
    al final). Lo abre, lee sus documentos y lo vuelve a cerrar sin tocar nada.
    Devuelve (pestaña, documentos del EX, ¿lo tomó del Buzón Grupal?). Lanza NoExiste o NoSePuedeAbrir."""
    info = {}
    win = abrir_expediente(page, expediente, t, info)
    page = win.page
    docs = sorted(_documentos_en_ventana(win))
    try:
        x = win.locator(".z-window-close").first
        if x.count() and x.is_visible():
            x.click()
            navegador.pausa(page, 1.5)
            for v in _ventanas(page):                  # «¿Desea salir…?» → Sí
                if any(b in SI for b in v["botones"]):
                    _click_js(page, v["titulo"], RX_SI)
                    navegador.pausa(page, 1.5)
    except Exception:
        pass
    navegador.ir(page, URL_EE)                          # vuelve al buzón (la ventana no queda abierta)
    return page, docs, bool(info.get("adquirido"))


def _documentos_en_ventana(win):
    txt = re.sub(r"\s+", " ", win.inner_text())
    return {re.sub(r"-+", "-", m.group(0)) for m in re.finditer(r"\b[A-Z]{2,6}-\d{4}-\d{2,9}-+GCABA-[A-Z0-9]+\b", txt)}


def vincular(page, win, numeros, t):
    """Vincula cada número SADE (si no estaba ya vinculado)."""
    hechos = []
    for num in numeros:
        tipo, anio, numero, rep = partes(num)
        normal = f"{tipo}-{anio}-{numero}-GCABA-{rep}"
        if normal in _documentos_en_ventana(win):
            t.anotar(f"SADE: {normal} ya estaba vinculado.")
            hechos.append(normal)
            continue
        fila = win.locator("tr, .z-row, .z-hbox").filter(has_text="Número SADE").first
        campos = win.locator("input.z-bandbox-input, input.z-intbox")
        # en la fila "Número SADE": [Actuación (bandbox)] [Año] [Número] [Ecosistema] [Repartición (bandbox)]
        act = win.locator("input.z-bandbox-input").nth(0)
        anio_in = win.locator("input.z-intbox").nth(0)
        num_in = win.locator("input.z-intbox").nth(1)
        rep_in = win.locator("input.z-bandbox-input").nth(1)
        for campo, valor in ((act, tipo), (anio_in, anio), (num_in, numero), (rep_in, rep)):
            campo.click()
            campo.fill(valor)
            campo.press("Tab")
            time.sleep(0.4)
        if not _click_js(page, "Expediente:", r"^Vincular Documentos$"):
            win.get_by_text("Vincular Documentos", exact=True).first.click()
        time.sleep(3)
        for v in _ventanas(page):
            if any(b in SI for b in v["botones"]):
                t.anotar("SADE pregunta: " + v["texto"][:160])
                _click_js(page, v["titulo"], RX_SI)
                time.sleep(3)
        avisos = _cerrar_avisos(page, t)
        fin = time.time() + 20
        while time.time() < fin and normal not in _documentos_en_ventana(win):
            time.sleep(1)
        if normal not in _documentos_en_ventana(win):
            raise RuntimeError(f"No se vinculó {normal}" + (f": {avisos[-1][:160]}" if avisos else ""))
        t.anotar(f"SADE: vinculado {normal}")
        hechos.append(normal)
    return hechos


def _ventana_pase(page):
    return page.locator(".z-window-modal, .z-window-highlighted").filter(has_text="Realizar Pase y Comunicar").last


def realizar_pase(page, win, cfg, t, ejecutar=True, confirmar=None):
    """`confirmar(paso, resumen)`, si está, frena con la ventana del pase completa, antes de apretar «Realizar Pase»."""
    env = completar_pase(page, win, cfg, t)
    if not ejecutar:
        return env
    if confirmar:
        vals = leer_pase(page, env) or {}
        confirmar("pase", ", ".join(v for v in vals.get("vals", []) if v) or cfg.get("pase_estado") or "Tramitación")
        if not (env.count() and env.is_visible()):           # ¿lo hiciste vos en la Ventana remota, o se cerró sola?
            raise RuntimeError("La ventana del pase ya no está abierta en SADE.")
    confirmar_pase(page, env, t)
    return env


def completar_pase(page, win, cfg, t):
    motivo = cfg.get("pase_motivo") or "SE REMITEN LAS PRESENTES ACTUACIONES A FIN DE LA PROSECUCIÓN DEL TRÁMITE."
    if not _click_js(page, "Expediente:", r"^Realizar Pase$"):
        win.get_by_text("Realizar Pase", exact=True).first.click()
    env = _ventana_pase(page)
    env.wait_for(state="visible", timeout=20000)
    time.sleep(1.5)
    # Motivo: editor de texto enriquecido (CKEditor dentro de un iframe)
    escrito = page.evaluate(
        """(txt) => {
            if (window.CKEDITOR && Object.keys(CKEDITOR.instances).length) {
                const inst = Object.values(CKEDITOR.instances).pop(); inst.setData('<p>' + txt + '</p>'); inst.fire('change'); return 'ck';
            }
            return null;
        }""",
        motivo,
    )
    if not escrito:
        fr = env.frame_locator("iframe").first
        body = fr.locator("body")
        body.click()
        body.press("Control+a")
        body.type(motivo, delay=5)
    time.sleep(0.6)
    # Estado / Repartición / Sector
    estado = (cfg.get("pase_estado") or "Tramitación").strip()
    if estado.lower() == "guarda temporal":
        _elegir_estado(page, env, estado, t)               # el destino lo pone SADE solo (queda deshabilitado)
        t.anotar("SADE: pase completado (sin confirmar) → " + ", ".join(v for v in (leer_pase(page, env) or {}).get("vals", []) if v))
        return env
    combos = env.locator("input.z-combobox-input")
    if combos.count():
        est = combos.first
        if (est.input_value() or "").strip().lower() != estado.lower():
            est.fill(estado)
            est.press("Tab")
    bandboxes = env.locator(".z-bandbox")
    _elegir_en_bandbox(page, bandboxes.nth(0), cfg.get("pase_reparticion") or "DGRDT", t)
    sector_radio = env.locator("label").filter(has_text=re.compile(r"^\s*Sector\s*$")).first
    if sector_radio.count():
        sector_radio.click()
        time.sleep(0.6)
    _elegir_en_bandbox(page, bandboxes.nth(1), cfg.get("pase_sector") or "COLECTIVA", t)
    _cerrar_avisos(page, t)
    vals = leer_pase(page, env) or {}
    t.anotar("SADE: pase completado (sin confirmar) → " + ", ".join(v for v in vals.get("vals", []) if v))
    return env


def _elegir_estado(page, env, estado, t):
    """Elige el estado del pase de la lista (no alcanza con escribirlo: de eso depende qué hace SADE con el destino) y
    controla que haya quedado."""
    plano = lambda x: re.sub(r"\s+", " ", str(x or "")).strip().lower()
    est = env.locator("input.z-combobox-input").first
    est.wait_for(state="visible", timeout=15000)
    vistas = []
    for _ in range(3):
        if plano(est.input_value()) == plano(estado):
            break
        boton = est.locator("xpath=..").locator("a.z-combobox-button").first
        try:
            boton.click(timeout=6000)
        except Exception:
            boton.evaluate("b => b.click()")
        ops = page.locator(".z-combobox-popup.z-combobox-open .z-comboitem")
        for _ in range(12):
            navegador.pausa(page, 0.4)
            if ops.count():
                break
        vistas = [re.sub(r"\s+", " ", x).strip() for x in ops.all_inner_texts()] or vistas
        igual = next((i for i, x in enumerate(vistas) if plano(x) == plano(estado)), None)
        if igual is not None and igual < ops.count():
            ops.nth(igual).click()
            navegador.pausa(page, 2)                       # SADE vuelve a dibujar el destino
            _cerrar_avisos(page, t)
        else:
            page.keyboard.press("Escape")
            navegador.pausa(page, 1)
    if plano(est.input_value()) != plano(estado):
        raise RuntimeError(f"No pude elegir «{estado}» en el estado del pase" + (
            ": SADE ofrece " + ", ".join(x for x in vistas if x) if vistas else "") + ".")


def _elegir_en_bandbox(page, bandbox, codigo, t):
    """Escribe el código; si SADE no lo acepta (campo en rojo), lo elige de la lista de la lupa."""
    inp = bandbox.locator("input").first
    inp.click()
    inp.fill(codigo)
    inp.press("Tab")
    time.sleep(1.5)
    if "z-bandbox-invalid" not in (inp.get_attribute("class") or ""):
        return
    bandbox.locator("a").first.click()                        # lupa
    time.sleep(2)
    ok = page.evaluate(
        r"""(cod) => {
          const pop = [...document.querySelectorAll('.z-bandbox-popup')].filter(p => p.getBoundingClientRect().width > 0).pop();
          if (!pop) return false;
          const fila = [...pop.querySelectorAll('tr.z-listitem')].find(tr => {
            const c = tr.querySelector('td'); return c && (c.innerText || '').trim().toUpperCase() === cod.toUpperCase();
          });
          if (!fila) return false;
          fila.click(); return true;
        }""",
        codigo,
    )
    time.sleep(1.5)
    if not ok or "z-bandbox-invalid" in (inp.get_attribute("class") or ""):
        raise RuntimeError(f"SADE no aceptó «{codigo}» (revisá el código en Ajustes del agente).")
    t.anotar(f"SADE: elegido «{codigo}» de la lista.")


def leer_pase(page, env):
    """Valores cargados en la ventana del pase (para controlar antes de confirmar)."""
    return page.evaluate(
        r"""() => {
          const w = [...document.querySelectorAll('.z-window-modal, .z-window-highlighted')].filter(x => (x.innerText||'').includes('Realizar Pase y Comunicar')).pop();
          if (!w) return null;
          const vals = [...w.querySelectorAll('input.z-combobox-input, input.z-bandbox-input')].map(i => i.value);
          const radios = [...w.querySelectorAll('input[type=radio]')].map(r => ({checked: r.checked, label: (r.parentElement && r.parentElement.innerText || '').trim()}));
          let motivo = null;
          if (window.CKEDITOR && Object.keys(CKEDITOR.instances).length) motivo = Object.values(CKEDITOR.instances).pop().getData();
          return {vals, radios, motivo};
        }"""
    )


def confirmar_pase(page, env, t):
    navegador.ultimo_control(t)
    if not _click_js(page, "Realizar Pase y Comunicar", r"^Realizar Pase$"):
        env.get_by_text("Realizar Pase", exact=True).first.click()
    time.sleep(3)
    for v in _ventanas(page):
        if any(b in SI for b in v["botones"]):
            t.anotar("SADE pregunta: " + v["texto"][:160])
            _click_js(page, v["titulo"], RX_SI)
            time.sleep(3)
    avisos = _cerrar_avisos(page, t)
    if any(re.search(r"(error|no se pudo|debe|obligatori)", a, re.I) for a in avisos):
        raise RuntimeError("SADE no hizo el pase: " + avisos[-1][:200])
    if env.count() and env.is_visible():
        raise RuntimeError("La ventana del pase sigue abierta (revisá en SADE).")
    t.anotar("SADE: pase realizado.")


def vincular_y_pase(page, expediente, numeros, cfg, t, hacer_pase=True, confirmar=None, al_vincular=None):
    win = abrir_expediente(page, expediente, t)
    page = win.page        # puede ser otra pestaña (si la sesión se inició en otra)
    hechos = vincular(page, win, numeros, t)
    if al_vincular:
        al_vincular()
    if hacer_pase:
        realizar_pase(page, win, cfg, t, confirmar=confirmar)
    return hechos


# ------------------------------------------------------------------ solo lectura: documentos de un expediente
RX_CARATULA = re.compile(r"Formulario Conciliaciones Laborales", re.I)


def visualizar(page, expediente, t):
    """Abre el EX en SOLO LECTURA (Acciones → «Visualizar»): no lo adquiere ni lo toca.
    Devuelve (pestaña, ventana con sus documentos)."""
    _, anio, numero, _ = partes(expediente)
    ex_txt = f"EX-{anio}-{numero}"
    page, _fila = _buscar_con_sesion(page, expediente, t)
    navegador.pausa(page, 2.5)                  # la lista de resultados se vuelve a dibujar un instante después
    win = page.locator(".z-window-modal").filter(has=page.locator(".z-tab", has_text="Datos de la Carátula")).last
    for _ in range(5):
        filas = page.locator("tr").filter(has_text=ex_txt).filter(has=page.locator("a.z-combobox-button"))
        visibles = [filas.nth(i) for i in range(filas.count()) if filas.nth(i).is_visible()]
        if visibles:
            visibles[-1].locator("a.z-combobox-button").first.click(timeout=8000)
            item = page.locator(".z-combobox-popup.z-combobox-open .z-comboitem").filter(
                has_text=re.compile(r"^\s*Visualizar\s*$"))
            for _ in range(6):
                navegador.pausa(page, 0.4)
                if item.count():
                    break
            if item.count():
                item.last.click()
                break
        navegador.pausa(page, 1)
    win.wait_for(state="visible", timeout=30000)
    return page, win


def bajar_caratula(page, expediente, carpeta, t):
    """Descarga la carátula con los datos de las partes («Formulario Conciliaciones Laborales Colectivas»)
    de un expediente, sin abrirlo en Tramitación. Devuelve (pestaña, ruta del PDF o "" si no la tiene)."""
    import os
    page, win = visualizar(page, expediente, t)
    fila = win.locator("tr.z-listitem, tr.z-row").filter(has_text=RX_CARATULA)
    boton = "button[title^='Descargar el documento']"
    ruta = ""
    for vuelta in range(8):                      # si hay muchos documentos, están en varias páginas
        for _ in range(12 if vuelta == 0 else 5):
            navegador.pausa(page, 0.5)
            if fila.count():
                break
        if fila.count():
            with page.expect_download(timeout=45000) as dl:
                fila.first.locator(boton).first.click()
            r = page.context.request.get(dl.value.url)
            m = RX_NUM.search(" ".join(fila.first.inner_text().split())) or re.search(r"[A-Z]{2,5}-\d{4}-\d+-GCABA-[A-Z0-9]+", fila.first.inner_text())
            ruta = os.path.join(carpeta, (re.sub(r"\s*-[\s-]*", "-", m.group(0)).strip() if m else "caratula") + ".pdf")
            if r.status == 200 and r.body()[:4] == b"%PDF":
                with open(ruta, "wb") as f:
                    f.write(r.body())
            else:
                dl.value.save_as(ruta)
            break
        sig = win.locator(".z-paging-next:not([disabled]):not(.z-paging-disabled)").first
        if not (sig.count() and sig.is_visible() and sig.is_enabled()):
            break
        sig.click()
        navegador.pausa(page, 1.5)
    navegador.ir(page, URL_EE)                           # vuelve al buzón (la ventana no queda abierta)
    return page, ruta
