"""
Agenda en Google: planilla "COLECTIVAS 2026" (Google Sheets) y Word de seguimiento (.docx en Drive).

Se hace en el Chrome del notificador (con tu sesión de Google), igual que a mano:
  - Planilla: lee los datos (exportación CSV de la sesión) para ubicar la fila, y escribe con el
    teclado usando el "Cuadro de nombre" para ir a cada celda. Respeta las validaciones
    (sindicato de la lista, casillas, fórmulas de la columna C).
  - Word de seguimiento: descarga el .docx para ubicar el día de hoy y escribe el renglón con el
    teclado en Google Docs (debajo del encabezado del día; si el día o la semana no existen, los crea).
"""
import csv
import datetime as dt
import io
import re
import time
import unicodedata

import navegador

DIAS = ["LUNES", "MARTES", "MIÉRCOLES", "JUEVES", "VIERNES", "SÁBADO", "DOMINGO"]
MOTIVOS = ["SALARIALES", "ART 223 BIS", "CONDICIONES LABORALES", "PREMIOS", "OTROS", "SIN ESPECIFICAR",
           "SOSTENIMIENTO DE TRABAJO", "APLICACION DE CCT", "CERTIF LIBRE CONFLICT COLEC"]
APERTURAS = {"audiencia_presencial", "audiencia_virtual", "audiencia_sin_presentacion_presencial",
             "audiencia_sin_presentacion_virtual"}
NUEVA_FECHA = {"cambio_fecha_con_presentacion", "cambio_fecha_sin_presentacion", "nueva_audiencia_acta",
               "acta_firma_nueva_fecha"}

COL = {"A": 0, "B": 1, "C": 2, "D": 3, "E": 4, "F": 5, "G": 6, "H": 7, "I": 8, "J": 9}
BLOQUES_AUD = [10 + 4 * k for k in range(16)]   # K, O, S, … : Fecha Aud. | Virtual | PV | Fecha Notif.
COL_ESTADO = 74      # BW «ESTADO R/AA/R/C»: desplegable estricto (Reserva, Acto Administrativo, Reabierto, Cierre)
# La guarda temporal va como «Cierre» en la BW (así la cargan en la oficina; la casilla CM «GUARDA
# TEMPORAL» no se usa: está destildada en todas las filas).
ESTADOS = {"RESERVA": "Reserva", "CIERRE": "Cierre", "GUARDA TEMPORAL": "Cierre"}


def estado_acta(caso):
    """«Reserva» o «Cierre» según lo que dice el acta (o el escenario, si la IA no lo indicó)."""
    r = re.sub(r"[_\s]+", " ", (caso.get("resultado_acta") or "")).strip().upper()
    if r in ESTADOS:
        return ESTADOS[r]
    esc = caso.get("escenario") or ""
    return {"cierre_empresa_ausente": "Cierre", "reserva": "Reserva"}.get(esc, "")


def ajustar_interno(caso, t):
    """El texto del Word SIEMPRE empieza con «**[APERTURA ]EX SIGLA - EMPRESA**.», nunca lleva corchetes
    (la IA a veces copia los «[EX]» del modelo) y dice lo que ordenó el acta: RESERVA, CIERRE o GUARDA
    TEMPORAL (lo mismo que hace la web; acá por si se editó a mano)."""
    t = (t or "").strip()
    if not t:
        return t
    t = re.sub(r"\[([^\]\n]{0,160})\]", r"\1", t).replace("[", "").replace("]", "")
    ex = (caso.get("expediente") or "").strip()
    m_ex = re.search(r"EX-\d{4}-\d+", ex, re.I)
    num_ex = m_ex.group(0).upper() if m_ex else ""
    sigla = (caso.get("sigla") or caso.get("sindicato") or "").strip()
    empresa = (caso.get("empresa") or "").strip()
    partes = " - ".join(x for x in (sigla, empresa) if x)
    if num_ex:
        apertura = bool(re.match(r"^\**\s*APERTURA\b", t, re.I))
        ident = ("APERTURA " if apertura else "") + ex + (" " + partes if partes else "")
        m = re.match(r"^\*\*(.+?)\*\*\.?\s*", t)
        if m and num_ex in m.group(1).upper():
            falta = (sigla and _norm(sigla) not in _norm(m.group(1))) or (empresa and _norm(empresa) not in _norm(m.group(1)))
            if falta:
                t = f"**{ident}**. " + t[m.end():]
        elif num_ex not in t.upper():
            t = f"**{ident}**. " + re.sub(r"^\**\s*APERTURA\s*\**\.?\s*", "", t, flags=re.I)
    res = re.sub(r"[_\s]+", " ", (caso.get("resultado_acta") or "")).strip().upper()
    if res == "CIERRE":
        t = re.sub(r"RESERVA(\s+POR\s+\d+\s+D[IÍ]AS)?", "CIERRE", t, flags=re.I)
    elif res == "GUARDA TEMPORAL" and "GUARDA TEMPORAL" not in t.upper():
        t = re.sub(r"RESERVA(\s+POR\s+\d+\s+D[IÍ]AS)?|\bCIERRE\b", "GUARDA TEMPORAL", t, count=1, flags=re.I)
    return re.sub(r"[ \t]{2,}", " ", t)


# ----------------------------------------------------------------- utilidades
def _norm(s):
    s = unicodedata.normalize("NFD", str(s or "")).encode("ascii", "ignore").decode().upper()
    return re.sub(r"[^A-Z0-9]", "", s)


def letra(idx):
    s, n = "", idx + 1
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def clave_ex(s):
    m = re.search(r"EX\s*-?\s*(\d{4})\s*-\s*(\d{5,9})", str(s or ""), re.I)
    return (m.group(1), m.group(2).lstrip("0")) if m else None


def ex_formato_planilla(ex):
    k = clave_ex(ex)
    if not k:
        return ex
    m = re.search(r"GCABA\s*-\s*([A-Z]+)", ex or "", re.I)
    rep = (m.group(1) if m else "DGRDT").upper()
    num = re.search(r"EX\s*-?\s*\d{4}\s*-\s*(\d{5,9})", ex, re.I).group(1)
    return f"EX-{k[0]}-{num}- -GCABA-{rep}"


def fecha_ddmmaaaa(s):
    m = re.match(r"^\s*(\d{1,2})/(\d{1,2})/(\d{2,4})\s*$", str(s or ""))
    if not m:
        return ""
    a = int(m.group(3))
    a = a + 2000 if a < 100 else a
    return f"{int(m.group(1))}/{int(m.group(2))}/{a}"


def ids_planilla(url):
    m = re.search(r"/spreadsheets/d/([A-Za-z0-9_-]+)", url or "")
    g = re.search(r"gid=(\d+)", url or "")
    return (m.group(1) if m else None), (g.group(1) if g else "0")


def id_documento(url):
    m = re.search(r"/(?:document|file)/d/([A-Za-z0-9_-]+)", url or "")
    return m.group(1) if m else None


def _pagina(ctx, url_parcial, url, t):
    for p in ctx.pages:
        if url_parcial in (p.url or ""):
            p.bring_to_front()
            return p
    p = ctx.new_page()
    navegador.ir(p, url)
    return p


def cerrar_pestanias(ctx, cfg):
    """Cierra la planilla y el Word de la agenda cuando hace rato que no se usan: abiertos varios días llegan a ocupar
    más de 1 GB cada uno y el servidor se queda sin memoria. Se vuelven a abrir solos, y no se pierde nada: cada paso
    termina releyendo en Google lo que escribió."""
    ids = []
    for k in ("agenda_excel", "agenda_word", "agenda_excel_prueba", "agenda_word_prueba"):
        ids += [x for x in (ids_planilla(cfg.get(k))[0], id_documento(cfg.get(k))) if x]
    suyas = [p for p in ctx.pages if any(f"/d/{i}" in (p.url or "") for i in ids)]
    if len(suyas) < len(ctx.pages):                  # (si se cierran todas las pestañas, se cierra el navegador)
        for p in suyas:
            p.close()
    return len(suyas)


def _esperar_google(page, t, url):
    """Espera a que esté abierto el documento, con la sesión iniciada. Pasado el límite, el trabajo se descarta."""
    e = navegador.Espera(t, "Google")
    pedida = time.time()
    while True:
        u, codigo = page.url or "", navegador.caido(page)
        if "docs.google.com" in u and "accounts.google" not in u and not codigo:
            e.termino("Google: sesión iniciada, sigo." if e.login else "Google: volvió a andar, sigo.")
            return
        if codigo:
            e.avisar(f"⏳ Google no anda ({codigo}). Pruebo de nuevo cada 20 segundos y, si vuelve, sigo.")
            if time.time() - pedida > 20:
                navegador.ir(page, url)
                pedida = time.time()
        elif "accounts.google" in u and not e.login:
            try:
                page.bring_to_front()
            except Exception:
                pass
            e.avisar("✋ Google pide iniciar sesión: hacelo en la Ventana remota (espero).", login=True)
        e.vuelta(page)


# ----------------------------------------------------------------- PLANILLA
def leer_csv(ctx, sheet_id, gid, timeout_s=90):
    """Los datos de una hoja. Si se la lee varias veces seguidas Google contesta «429» por unos segundos: se espera."""
    fin = time.time() + timeout_s
    while True:
        r = ctx.request.get(f"https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=csv&gid={gid}")
        if r.status == 200 and "text/csv" in (r.headers.get("content-type") or ""):
            return list(csv.reader(io.StringIO(r.text())))
        if r.status not in (429, 500, 502, 503):
            raise RuntimeError("No pude leer la planilla (¿sesión de Google iniciada en la ventana del notificador?).")
        if time.time() > fin:
            raise RuntimeError(f"Google no me deja leer la planilla en este momento (error {r.status}): probá en unos minutos.")
        time.sleep(4)


def _sindicato_de_lista(ctx, sheet_id, sigla):
    try:
        filas = leer_csv(ctx, sheet_id, "131388646")   # pestaña "Lista Sindicatos"
        lista = [f[0].strip() for f in filas if f and f[0].strip()]
    except Exception:
        return sigla
    n = _norm(sigla)
    for v in lista:
        if _norm(v) == n:
            return v
    cand = [v for v in lista if _norm(v).startswith(n) or n.startswith(_norm(v))]
    return cand[0] if len(cand) == 1 else None


def _ir_a(page, ref):
    nb = page.locator("#t-name-box")
    nb.click()
    nb.fill(ref)
    nb.press("Enter")
    time.sleep(0.7)


class Texto(str):
    """Valor que tiene que quedar tal cual. Al escribir en una columna, Google propone completar con lo que ya hay más
    arriba («AGTSYP» → «AGTSYP - UTA») y con Tab lo acepta: antes hay que borrar la propuesta."""


class Opcion(str):
    """Valor de una celda con desplegable: se elige la opción EXACTA de la lista. Si solo se tipea y se aprieta Tab,
    Google se queda con la primera que contiene el texto (con «SEC» cargaba «FAECYS - SEC»)."""


def _elegir_opcion(page, valor):
    opciones = page.locator(".waffle-data-validation-auto-complete-row").locator("visible=true")
    textos = []
    for _ in range(15):
        time.sleep(0.2)
        textos = [x.strip() for x in opciones.all_inner_texts()]
        if textos:
            break
    if len(textos) > 1 and valor.strip() in textos:
        opciones.nth(textos.index(valor.strip())).click()
        time.sleep(0.4)


def _tipear_fila(page, valores):
    """valores: lista de str | Opcion (desplegable) | None (saltar) | True (tildar casilla) | False (dejar casilla)."""
    for v in valores:
        if v is True:
            page.keyboard.press("Space")
            time.sleep(0.2)
        elif isinstance(v, str) and v != "":
            page.keyboard.type(v, delay=8)
            if isinstance(v, Opcion):
                _elegir_opcion(page, v)
            elif isinstance(v, Texto):
                time.sleep(0.35)                 # (la propuesta aparece un instante después, seleccionada)
                page.keyboard.press("Delete")
                time.sleep(0.1)
        page.keyboard.press("Tab")
        time.sleep(0.25)
    time.sleep(0.5)


def _abrir_planilla(ctx, sheet_id, gid, t):
    """La pestaña de la planilla lista para escribir, parada en la hoja de los expedientes."""
    url = f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit#gid={gid}"
    page = _pagina(ctx, f"/spreadsheets/d/{sheet_id}", url, t)
    _esperar_google(page, t, url)
    page.locator("#t-name-box").wait_for(state="visible", timeout=60000)
    if re.findall(r"gid=(\d+)", page.url or "")[-1:] not in ([], [gid]):
        navegador.ir(page, url)             # había quedado abierta en otra hoja («Lista Sindicatos»…)
        page.locator("#t-name-box").wait_for(state="visible", timeout=60000)
    time.sleep(1.5)
    return page


def _fila_de(filas, ex):
    """Índice de la fila del expediente (la última, si aparece más de una vez) o None."""
    k = clave_ex(ex)
    return max((i for i, f in enumerate(filas) if k and len(f) > 6 and clave_ex(f[6]) == k), default=None)


def _fila_libre(filas):
    """Índice de la primera fila libre debajo del último expediente. Saltea las que alguien esté cargando en
    este momento (ya tienen fecha, motivo o empresa, pero todavía no el número)."""
    cargada = lambda f: any(c.strip() for k, c in enumerate(f[:9]) if k not in (COL["C"], COL["D"]))
    i = max((i for i, f in enumerate(filas) if len(f) > 6 and f[6].strip()), default=3) + 1
    while i < len(filas) and cargada(filas[i]):
        i += 1
    return i


def _valores_apertura(ctx, sheet_id, caso, abierto, t):
    """Columnas A a I de un expediente nuevo."""
    sind = _sindicato_de_lista(ctx, sheet_id, caso.get("sigla") or "")
    if not sind:
        t.anotar(f"Aviso: el sindicato «{caso.get('sigla')}» no está en la lista de la planilla; quedó vacío.")
    motivo = (caso.get("motivo") or "SIN ESPECIFICAR").upper()
    if motivo not in MOTIVOS:
        motivo = "SIN ESPECIFICAR"
    return [
        fecha_ddmmaaaa(caso.get("fecha_presentacion")) or "",   # A fecha presentación
        abierto,                                                # B fecha apertura
        None,                                                   # C días hábiles (fórmula)
        True,                                                   # D APERTURA (casilla)
        Opcion(motivo),                                         # E motivo
        caso.get("presentacion") or "",                         # F GEDO presentación
        ex_formato_planilla(caso.get("expediente") or ""),      # G expediente
        Opcion(sind or ""),                                     # H sindicato
        (caso.get("empresa") or "").upper(),                    # I razón social
    ]


def agendar_apertura(ctx, url, caso, t, abierto=""):
    """Expediente recién abierto: fila nueva, todavía sin audiencia. Cuando se notifica la audiencia,
    agendar_planilla encuentra el expediente y completa esa misma fila."""
    sheet_id, gid = ids_planilla(url)
    if not sheet_id:
        raise RuntimeError("El link de la planilla no es válido.")
    ex = caso.get("expediente") or ""
    if not clave_ex(ex):
        raise RuntimeError("Falta el número de expediente para agendar.")
    page = _abrir_planilla(ctx, sheet_id, gid, t)
    hoy = dt.date.today()
    valores = _valores_apertura(ctx, sheet_id, caso, abierto or f"{hoy.day}/{hoy.month}/{hoy.year}", t)
    filas = leer_csv(ctx, sheet_id, gid)             # recién antes de escribir: en la oficina también la están usando
    fila = _fila_de(filas, ex)
    if fila is not None:
        return f"Ya estaba en la fila {fila + 1}"
    fila = _fila_libre(filas)
    navegador.ultimo_control(t)
    _ir_a(page, f"A{fila + 1}")
    _tipear_fila(page, valores)
    for _ in range(6):                               # verificación: volver a leer
        time.sleep(2.5)
        filas = leer_csv(ctx, sheet_id, gid)
        f = filas[fila] if len(filas) > fila else []
        if len(f) > 8 and clave_ex(f[6]) == clave_ex(ex) and all(
                _norm(f[k]) == _norm(valores[k]) for k in (COL["E"], COL["F"], COL["H"], COL["I"])):
            return f"Fila {fila + 1} nueva (apertura)" + ("" if valores[COL["H"]] else
                                                          f" · «{caso.get('sigla')}» no está en la lista de sindicatos: elegilo a mano")
    raise RuntimeError(f"Escribí la apertura en la fila {fila + 1} de la planilla pero no pude verificarla (revisala).")


# ------------------------------------------------------------------ denuncias de EMOVA: pestaña «DENUNCIAS <año>»
_DEN = {"presentada": 1, "apertura": 2, "ex": 4, "denunciante": 5, "denunciado": 6, "gedo": 7, "cant": 8, "descripcion": 9}   # B a J


def _hoja_denuncias(ctx, sheet_id, anio):
    """(nombre, gid) de la pestaña de las denuncias: se busca por el nombre, porque cada año es otra."""
    r = ctx.request.get(f"https://docs.google.com/spreadsheets/d/{sheet_id}/htmlview", timeout=60000)
    hojas = re.findall(r'items\.push\(\{name:\s*"((?:[^"\\]|\\.)*)".*?gid:\s*"(\d+)"', r.text()) if r.status == 200 else []
    if not hojas:
        raise RuntimeError("No pude leer las pestañas de la planilla (¿sesión de Google iniciada en la ventana del notificador?).")
    den = [(n.strip(), g) for n, g in hojas if re.match(r"\s*DENUNCIAS\b", n, re.I)]
    del_anio = [x for x in den if str(anio) in x[0]] or (den if len(den) == 1 else [])
    if not del_anio:
        raise RuntimeError(f"La planilla no tiene una pestaña «DENUNCIAS {anio}».")
    return del_anio[0]


def agendar_denuncia(ctx, url, caso, t, abierto=""):
    """Una denuncia de EMOVA: fila nueva en la pestaña de las denuncias. El denunciante, el denunciado y la descripción se
    copian de la última fila con los mismos sindicatos (así quedan escritos siempre igual)."""
    sheet_id, _ = ids_planilla(url)
    if not sheet_id:
        raise RuntimeError("El link de la planilla no es válido.")
    ex, partes = caso.get("expediente") or "", (caso.get("sigla") or "").strip()
    if not clave_ex(ex):
        raise RuntimeError("Falta el número de expediente para agendar.")
    hoy = dt.date.today()
    abierto = abierto or f"{hoy.day}/{hoy.month}/{hoy.year}"
    hoja, gid = _hoja_denuncias(ctx, sheet_id, hoy.year)
    page = _abrir_planilla(ctx, sheet_id, gid, t)
    filas = leer_csv(ctx, sheet_id, gid)             # recién antes de escribir: en la oficina también la están usando
    celda = lambda f, que: f[_DEN[que]] if len(f) > _DEN[que] else ""
    ya = next((i for i, f in enumerate(filas) if clave_ex(celda(f, "ex")) == clave_ex(ex)), None)
    if ya is not None:
        return f"Ya estaba en la fila {ya + 1} de «{hoja}»"
    ultima = max((i for i, f in enumerate(filas) if clave_ex(celda(f, "ex"))), default=None)
    if ultima is None:
        raise RuntimeError(f"No encontré las denuncias anteriores en la pestaña «{hoja}»: no escribo nada.")
    nombres = [x for x in re.split(r"\s+-\s+", partes) if x]
    iguales = [f for f in filas[:ultima + 1] if _norm(celda(f, "denunciado")) == _norm(partes)
               and all(_norm(x) in _norm(celda(f, "descripcion")) for x in nombres)]
    como = iguales[-1] if iguales else None
    fila = ultima + 1                                # (se saltean las que alguien esté cargando en este momento)
    while fila < len(filas) and any(celda(filas[fila], q).strip() for q in _DEN):
        fila += 1
    valores = {"presentada": fecha_ddmmaaaa(caso.get("fecha_presentacion")), "apertura": abierto, "ex": ex_formato_planilla(ex),
               "denunciante": celda(como, "denunciante") if como else (caso.get("empresa") or "").upper(),
               "denunciado": celda(como, "denunciado") if como else partes, "gedo": caso.get("presentacion") or "", "cant": "1",
               "descripcion": celda(como, "descripcion") if como else "EMOVA C/ " + " / ".join(nombres)}
    navegador.ultimo_control(t)
    _ir_a(page, f"B{fila + 1}")
    _tipear_fila(page, [valores["presentada"], valores["apertura"], None, *(Texto(valores[q]) for q in (
        "ex", "denunciante", "denunciado", "gedo")), valores["cant"], Texto(valores["descripcion"])])
    igual = lambda q, v: (fecha_ddmmaaaa(v) == fecha_ddmmaaaa(valores[q]) if q in ("presentada", "apertura") else
                          clave_ex(v) == clave_ex(ex) if q == "ex" else _norm(v) == _norm(valores[q]))
    mal = []
    for _ in range(6):                               # verificación: volver a leer
        time.sleep(2.5)
        filas = leer_csv(ctx, sheet_id, gid)
        f = filas[fila] if len(filas) > fila else []
        mal = [q for q in _DEN if not igual(q, celda(f, q))]
        if not mal:
            return f"Fila {fila + 1} nueva en «{hoja}»"
    raise RuntimeError(f"Escribí la denuncia en la fila {fila + 1} de «{hoja}» pero quedó distinta en: {', '.join(mal)} (revisala).")


def denuncias_anotadas(ctx, url, horas):
    """¿Cuáles de esos mails («14/12, 19:17») ya tienen su denuncia de EMOVA abierta en el Word? (la pudo haber hecho otra
    persona de la oficina). Devuelve {hora: renglón}."""
    doc_id, res = id_documento(url), {}
    pars = [p for p in _parrafos(_descargar_docx(ctx, doc_id)) if re.match(r"\W*APERTURA\b.*\bEMOVA\b", p, re.I)] if doc_id and horas else []
    for h in horas:
        m = re.match(r"\D*(\d{1,2})/(\d{1,2})\D+(\d{1,2})[:.](\d{2})", h)
        if not m:
            continue
        dia, mes, hora, minuto = (int(x) for x in m.groups())
        rx = re.compile(rf"(?<!\d)0?{dia}\s*[/.-]\s*0?{mes}(?:[/.-]\d{{2,4}})?\D{{1,14}}0?{hora}\s*[:.]\s*{minuto:02d}(?!\d)")
        ya = next((p for p in pars if rx.search(p)), "")
        if ya:
            res[h] = ya
    return res


def _numero_de(doc):
    """'IF-2026-01234567-GCABA-DGRDT' → '1234567' (para comparar documentos escritos con o sin ceros y espacios)."""
    m = re.search(r"[A-Z]{2,6}\s*-\s*\d{4}\s*-\s*0*(\d{4,9})", str(doc or ""), re.I)
    return m.group(1) if m else ""


def _audiencia_cargada(f, fecha, doc):
    """¿La fila ya tiene esa audiencia (la misma fecha, con el mismo documento o sin ninguno)? Devuelve su columna."""
    for c in BLOQUES_AUD:
        if len(f) > c and f[c].strip() and fecha_ddmmaaaa(f[c]) == fecha:
            otro = _numero_de(f[c + 2]) if len(f) > c + 2 else ""
            if not otro or not _numero_de(doc) or otro == _numero_de(doc):
                return c
    return None


def agendar_planilla(ctx, url, datos, estado_mail, t):
    caso = datos.get("caso") or {}
    esc = caso.get("escenario") or ""
    sheet_id, gid = ids_planilla(url)
    if not sheet_id:
        raise RuntimeError("El link de la planilla no es válido.")
    if esc not in APERTURAS and esc not in NUEVA_FECHA:
        estado = estado_acta(caso)
        if not estado:
            return "No corresponde agendar en la planilla para este escenario."
        return _marcar_estado(ctx, sheet_id, gid, caso, estado, t)
    fecha_aud = fecha_ddmmaaaa(caso.get("audiencia_fecha"))
    if not fecha_aud:
        raise RuntimeError("Falta la fecha de audiencia para agendar.")
    virtual = (caso.get("modalidad") or "").lower().startswith("virt")
    hoy = dt.date.today()
    hoy_s = f"{hoy.day}/{hoy.month}/{hoy.year}"
    doc = caso.get("documento_notificado") or ""

    page = _abrir_planilla(ctx, sheet_id, gid, t)
    nueva = _valores_apertura(ctx, sheet_id, caso, hoy_s, t) if esc in APERTURAS else []
    filas = leer_csv(ctx, sheet_id, gid)
    fila_ex = _fila_de(filas, caso.get("expediente"))

    if esc in APERTURAS and fila_ex is None:
        fila = _fila_libre(filas)             # índice 0-based; en la planilla es fila+1
        valores = nueva + [
            None,                                                   # J trabajadores afectados
            fecha_aud,                                              # K fecha aud.
            True if virtual else False,                             # L virtual
            doc,                                                    # M PV
            hoy_s,                                                  # N fecha notif.
        ]
        navegador.ultimo_control(t)
        _ir_a(page, f"A{fila + 1}")
        _tipear_fila(page, valores)
        res = f"Fila {fila + 1} nueva (apertura)"
        verif_fila, verif_col = fila, 10
    else:
        if fila_ex is None:
            raise RuntimeError("No encontré el expediente en la planilla para agregar la nueva audiencia.")
        f = filas[fila_ex]
        ya = _audiencia_cargada(f, fecha_aud, doc)
        if ya is not None:                    # la cargaste a mano (o un intento anterior): no se repite
            return f"Fila {fila_ex + 1}: la audiencia del {fecha_aud} ya estaba cargada (columna {letra(ya)})"
        libre = next((c for c in BLOQUES_AUD if len(f) <= c or not f[c].strip()), None)
        if libre is None:
            raise RuntimeError("El expediente ya tiene las 16 audiencias cargadas en la planilla.")
        navegador.ultimo_control(t)
        _ir_a(page, f"{letra(libre)}{fila_ex + 1}")
        # (en la audiencia física, si vinieron las dos partes, quedaron notificadas ahí mismo: va la fecha del acta)
        _tipear_fila(page, [fecha_aud, True if virtual else False, doc, fecha_ddmmaaaa(caso.get("fecha_notificacion")) or hoy_s])
        res = f"Fila {fila_ex + 1}: audiencia en columna {letra(libre)}"
        verif_fila, verif_col = fila_ex, libre

    # verificación: volver a leer
    time.sleep(3)
    for _ in range(5):
        filas2 = leer_csv(ctx, sheet_id, gid)
        if len(filas2) > verif_fila and len(filas2[verif_fila]) > verif_col:
            valor = filas2[verif_fila][verif_col].strip()
            if valor and fecha_ddmmaaaa(valor) == fecha_aud:
                return res + f" · {fecha_aud}" + (" virtual" if virtual else "")
        time.sleep(2)
    raise RuntimeError("Escribí en la planilla pero no pude verificar la fecha cargada (revisala).")


def _marcar_estado(ctx, sheet_id, gid, caso, valor, t):
    """Actas de reserva o cierre: en la fila del expediente, columna BW («ESTADO R/AA/R/C»), elige el valor."""
    filas = leer_csv(ctx, sheet_id, gid)
    fila_ex = _fila_de(filas, caso.get("expediente"))
    if fila_ex is None:
        raise RuntimeError(f"No encontré el expediente en la planilla para marcarlo como «{valor}».")
    col = letra(COL_ESTADO)
    if len(filas[fila_ex]) > COL_ESTADO and filas[fila_ex][COL_ESTADO].strip().lower() == valor.lower():
        return f"Fila {fila_ex + 1}: ya estaba en «{valor}» (columna {col})"
    page = _abrir_planilla(ctx, sheet_id, gid, t)
    navegador.ultimo_control(t)
    _ir_a(page, f"{col}{fila_ex + 1}")
    page.keyboard.type(valor, delay=20)          # es un desplegable: escribir la opción exacta y Enter
    time.sleep(0.8)
    page.keyboard.press("Enter")
    time.sleep(3)
    for _ in range(5):
        filas2 = leer_csv(ctx, sheet_id, gid)
        if len(filas2) > fila_ex and len(filas2[fila_ex]) > COL_ESTADO and filas2[fila_ex][COL_ESTADO].strip().lower() == valor.lower():
            return f"Fila {fila_ex + 1}: estado «{valor}» (columna {col})"
        time.sleep(2)
    raise RuntimeError(f"Escribí «{valor}» en la columna {col} (fila {fila_ex + 1}) pero no pude verificarlo: revisalo.")


# ----------------------------------------------------------------- WORD DE SEGUIMIENTO
def _descargar_docx(ctx, doc_id):
    r = ctx.request.get(f"https://drive.google.com/uc?export=download&id={doc_id}")
    if r.status != 200 or len(r.body()) < 1000:
        raise RuntimeError("No pude descargar el Word de seguimiento.")
    return r.body()


def _parrafos(docx_bytes, n=None):
    """Los renglones del Word (los `n` primeros, o todos)."""
    import docx
    d = docx.Document(io.BytesIO(docx_bytes))
    return [p.text.strip() for p in d.paragraphs[:n]]


def encabezado_dia(f):
    return f"{DIAS[f.weekday()]} {f.day}-{f.month}-{f.strftime('%y')}"


def encabezado_semana(f):
    lunes = f - dt.timedelta(days=f.weekday())
    viernes = lunes + dt.timedelta(days=4)
    return f"LUNES {lunes.day}-{lunes.month}-{lunes.strftime('%y')}  al VIERNES {viernes.day}-{viernes.month}-{viernes.strftime('%y')}"


RX_DIA = re.compile(r"^(LUNES|MARTES|MI[EÉ]RCOLES|JUEVES|VIERNES|S[AÁ]BADO|DOMINGO)\s+(\d{1,2})-(\d{1,2})-(\d{2,4})\b", re.I)


def _fecha_de(txt):
    m = RX_DIA.match(txt or "")
    if not m:
        return None
    a = int(m.group(4))
    a = a + 2000 if a < 100 else a
    try:
        return dt.date(a, int(m.group(3)), int(m.group(2)))
    except ValueError:
        return None


# «2 de 5» al lado de la casilla de búsqueda (los nombres internos de Docs cambian seguido: se busca por el contenido)
_CUENTA = r"""() => {
  let e = document.activeElement;
  for (let i = 0; e && i < 7; i++, e = e.parentElement) {
    const c = [...e.querySelectorAll('*')].find(x => !x.children.length && /^\s*\d+\s+\D+\s+\d+\s*$/.test(x.textContent));
    if (c) return c.textContent;
  }
  return '';
}"""


def _buscar_en_docs(page, texto, cual=1):
    """Ctrl+F en Google Docs: deja seleccionada la aparición número `cual` del texto."""
    page.keyboard.press("Control+f")
    for _ in range(40):               # la casilla toma el foco sola; el documento está en otro marco (nunca es un INPUT)
        time.sleep(0.15)
        if page.evaluate("() => !!document.activeElement && document.activeElement.tagName === 'INPUT'"):
            break
    else:
        raise RuntimeError("No se abrió la búsqueda (Ctrl+F) en el Word de seguimiento.")
    page.keyboard.press("Control+a")  # por si quedó la búsqueda anterior
    page.keyboard.type(texto)
    actual, total = 0, 0
    for _ in range(12):
        time.sleep(0.4)
        n = [int(x) for x in re.findall(r"\d+", page.evaluate(_CUENTA) or "")]
        actual, total = (n + [0, 0])[:2]
        if total:
            break
    if not total:
        page.keyboard.press("Escape")
        raise RuntimeError(f"No encontré «{texto}» en el Word de seguimiento.")
    for _ in range(total):
        if actual == min(cual, total):
            break
        page.keyboard.press("Enter")
        time.sleep(0.5)
        actual = int((re.findall(r"\d+", page.evaluate(_CUENTA) or "") or [0])[0])
    page.keyboard.press("Escape")
    time.sleep(0.6)


def _negrita_activa(page):
    try:
        return page.locator("#boldButton").first.get_attribute("aria-pressed") == "true"
    except Exception:
        return None


RX_MARCAS = re.compile(r"(\*\*.+?\*\*|\{\{.+?\}\})")        # **negrita** · {{negrita y rojo: lo que queda pendiente}}


def _tipear_marcado(page, texto):
    """Escribe en Google Docs respetando **negritas**: lo marcado en negrita, el resto normal
    (como el resto de los renglones del Word de seguimiento). El rojo se pone después (_final_en_rojo)."""
    for parte in RX_MARCAS.split(texto):
        if not parte:
            continue
        neg = bool(RX_MARCAS.fullmatch(parte))
        contenido = parte[2:-2] if neg else parte
        actual = _negrita_activa(page)
        if actual is not None and actual != neg:
            page.keyboard.press("Control+b")
            time.sleep(0.2)
        page.keyboard.type(contenido, delay=4)


def _color(page, rgb):
    """Pinta lo que está seleccionado."""
    page.locator("#textColorButton").click(timeout=8000)
    page.locator(".docs-material-colorpalette-cell").filter(
        has=page.locator(f'[style*="rgb({rgb})"]')).locator("visible=true").first.click(timeout=8000)
    time.sleep(0.4)


def _final_en_rojo(page, marcado, t, salto=False):
    """Pone en rojo el final {{…}} del renglón recién escrito. Se pinta al final, seleccionándolo: si se escribiera
    en rojo, la viñeta también quedaría roja. `salto`: ya se apretó Enter (el cursor está en el renglón de abajo)."""
    m = re.search(r"\{\{(.+?)\}\}\s*$", marcado)
    if not m:
        return
    if salto:
        page.keyboard.press("ArrowLeft")
    for _ in m.group(1):
        page.keyboard.press("Shift+ArrowLeft")
    time.sleep(0.3)
    try:
        _color(page, "255, 0, 0")
    except Exception:
        t.anotar("Aviso: no pude poner en rojo el final del renglón del Word (quedó en negro).")
        page.keyboard.press("Escape")
        time.sleep(0.3)
    page.keyboard.press("ArrowRight")             # suelta la selección: el cursor queda al final del renglón
    if salto:
        page.keyboard.press("ArrowRight")
    time.sleep(0.2)


def _linea_vacia_sin_vineta(page):
    """Con el cursor al inicio de un renglón con viñeta: agrega arriba un renglón vacío SIN viñeta."""
    page.keyboard.press("Enter")
    time.sleep(0.2)
    page.keyboard.press("ArrowUp")
    time.sleep(0.2)
    page.keyboard.press("Backspace")     # en un renglón vacío con viñeta, quita la viñeta
    time.sleep(0.2)
    page.keyboard.press("ArrowDown")
    time.sleep(0.2)


def agendar_seguimiento(ctx, url, datos, estado_mail, t, fecha=None):
    caso = datos.get("caso") or {}
    marcado = ajustar_interno(caso, caso.get("texto_interno"))     # EX + partes siempre; cierre ≠ reserva
    marcado = re.sub(r"\.\*\*\.", ".**", marcado)                       # "S.A.**." -> "S.A.**"
    if "**" not in marcado:                                             # sin marca: la identificación va en negrita
        m = re.match(r"^(APERTURA\s+)?(EX-[^.]*?-\s*-?\s*GCABA-[A-Z]+[^.]*?)(\.|\s)", marcado)
        if m:
            marcado = "**" + marcado[:m.end(2)] + "**" + marcado[m.end(2):]
    if not marcado:
        return "El caso no tiene texto interno: no se agendó en el Word."
    doc_id = id_documento(url)
    if not doc_id:
        raise RuntimeError("El link del Word de seguimiento no es válido.")
    pars = _parrafos(_descargar_docx(ctx, doc_id))
    i, dia = _ya_anotado(pars, caso, marcado)
    if i is not None:                         # lo anotaste a mano, o quedó de un intento anterior: no se repite
        return _completar_renglon(ctx, doc_id, pars, i, marcado, dia, t)
    nota = ""
    if re.match(r"^\**\s*APERTURA\b", marcado, re.I):
        # la apertura ya tiene su propio renglón: el de la audiencia va sin «APERTURA» (como se hace a mano)
        dia = _apertura_anotada(pars, caso.get("expediente"))
        if dia:
            marcado = re.sub(r"^(\**)\s*APERTURA\s+", r"\1", marcado, flags=re.I)
            nota = f" (sin «APERTURA»: ya estaba anotada el {dia.lower()})"
    return _agregar_renglon(ctx, doc_id, marcado, pars, t, fecha) + nota


RX_FECHA_HORA = re.compile(r"\b(\d{1,2})[/-](\d{1,2})(?:[/-]\d{2,4})?\b(?:[^\d/]{1,12}(\d{1,2})(?:[:.](\d{2}))?\s*H)?", re.I)
_RESOLVIO = {"CIERRE": r"\bCIERRE\b|\bSE CERRO\b|\bSE CIERRA\b", "RESERVA": r"\bRESERVA\b", "GUARDA TEMPORAL": r"\bGUARDA TEMPORAL\b",
             "ACUERDO": r"\bACUERDO\b", "ACTO": r"\bACTO ADMINISTRATIVO\b|\bRESOLUCION\b|\bDISPOSICION\b"}


def _que_dice(renglon):
    """Lo que distingue a un renglón de otro del mismo expediente: las fechas y horas que nombra, y qué se resolvió."""
    s = unicodedata.normalize("NFD", renglon or "").encode("ascii", "ignore").decode().upper()
    s = re.sub(r"\b[A-Z]{2,6}\s*-\s*\d{4}\s*-\s*\d{5,9}[-\s]*GCABA\s*-\s*[A-Z0-9]+", " ", s)
    fechas = {(int(d), int(m)): (int(h), int(mi or 0)) if h else None for d, m, h, mi in RX_FECHA_HORA.findall(s)}
    return fechas, {k for k, rx in _RESOLVIO.items() if re.search(rx, s)}


def _ya_anotado(pars, caso, marcado):
    """¿Esto mismo ya está anotado en los últimos 3 días del Word (a mano, o por un intento anterior)? Es el mismo
    expediente con la misma audiencia fijada o, si no se fijó ninguna, con la misma resolución. Devuelve (índice del
    renglón, día) o (None, "")."""
    k, dia, dias = clave_ex(caso.get("expediente")), "", 0
    f = re.match(r"^\s*(\d{1,2})/(\d{1,2})", str(caso.get("audiencia_fecha") or ""))
    fecha = (int(f.group(1)), int(f.group(2))) if f else None
    h = re.match(r"^\s*(\d{1,2})(?:[:.](\d{2}))?", str(caso.get("audiencia_hora") or ""))
    hora = (int(h.group(1)), int(h.group(2) or 0)) if h else None
    resolvio = _que_dice(marcado)[1]
    for i, p in enumerate(pars):
        if _fecha_de(p) and " al " not in p:
            dia, dias = p, dias + 1
            if dias > 3:
                break
        elif k and clave_ex(p) == k:
            fechas, dijo = _que_dice(p)
            if fecha in fechas and (not hora or fechas[fecha] in (None, hora)) or not fecha and resolvio & dijo:
                return i, dia
    return None, ""


def _completar_renglon(ctx, doc_id, pars, i, marcado, dia, t):
    """El renglón ya estaba. Si había quedado algo pendiente al final (en rojo), lo actualiza con lo que se hizo ahora."""
    viejo = re.search(r"PENDIENTE (?:NOTIF\. EN GEDO|TAD|VINCULAR|REMITIR)\b.*$", pars[i])
    queda = re.search(r"\{\{(.+?)\}\}\s*$", marcado)
    nuevo = queda.group(1) if queda else "VINCULADO." if re.search(r"\bVINCULAD[OA]", marcado) else ""
    if not queda and re.search(r"\bREMITIDO A GT\b", marcado):                  # las denuncias: vinculado y pase
        nuevo = "REMITIDO A GT" if re.search(r"\bVINCULAD[OA]", pars[i]) else "VINCULADO. REMITIDO A GT"
    if not viejo or viejo.group(0).strip() == nuevo:
        return f"Ya estaba anotado el {dia.lower()}: no lo repito"
    viejo = viejo.group(0).strip()
    page = _abrir_word(ctx, doc_id, t)
    navegador.ultimo_control(t)
    _buscar_en_docs(page, viejo, 1 + sum(p.count(viejo) for p in pars[:i]))      # queda seleccionado
    if not queda:
        _color(page, "0, 0, 0")
        if not marcado.endswith("**") and _negrita_activa(page):
            page.keyboard.press("Control+b")
            time.sleep(0.2)
    if nuevo:
        page.keyboard.type(nuevo, delay=4)
    else:
        page.keyboard.press("Delete")
    k = clave_ex(pars[i])
    for _ in range(12):
        time.sleep(5)
        try:
            ahora = [p for p in _parrafos(_descargar_docx(ctx, doc_id), i + 12) if clave_ex(p) == k]
        except Exception:
            continue
        if ahora and not any(viejo in p for p in ahora):
            return f"Completé el renglón del {dia.lower()}: «{nuevo or 'sin pendientes'}»"
    raise RuntimeError("Cambié el final del renglón en el Word de seguimiento pero todavía no lo veo guardado (revisalo).")


def _abrir_word(ctx, doc_id, t):
    """La pestaña del Word de seguimiento lista para escribir."""
    url = f"https://docs.google.com/document/d/{doc_id}/edit"
    page = _pagina(ctx, f"/document/d/{doc_id}", url, t)
    _esperar_google(page, t, url)
    page.locator(".kix-appview-editor").first.wait_for(state="visible", timeout=60000)
    time.sleep(2.5)
    page.locator(".kix-appview-editor").first.click(position={"x": 200, "y": 150})
    time.sleep(0.4)
    return page


def _apertura_anotada(pars, ex):
    """¿El Word ya tiene el renglón «APERTURA EX-…» de este expediente? Devuelve el día en que se anotó, o ""."""
    k, dia = clave_ex(ex), ""
    for p in pars:
        if _fecha_de(p) and " al " not in p:
            dia = p
        elif k and re.match(r"^\W*APERTURA", p, re.I) and clave_ex(p) == k:
            return dia or "principio"
    return ""


def marcar_apertura(texto, empresa=""):
    """Formato de las aperturas en el Word: «APERTURA EX-… SINDICATO - EMPRESA» en negrita, la presentación normal y
    lo que queda pendiente («PARA FIJAR AUDIENCIA») en rojo. Vale también si el texto se editó a mano en la web."""
    s = re.sub(r"\s+", " ", re.sub(r"\*\*|\{\{|\}\}", "", texto or "")).strip()
    m = re.search(r"\s(?:PTCI[OÓ]N|PRESENTACI[OÓ]N)\b", s, re.I)
    i = s.upper().find(empresa.upper()) if empresa else -1
    if m:
        fin = m.start()
    elif i >= 0:
        fin = i + len(empresa) + (s[i + len(empresa):i + len(empresa) + 1] == ".")
    else:
        m = re.match(r"(?:APERTURA\s+)?EX-\d{4}-\d+[-\s]*GCABA-[A-Z0-9]+\.?", s, re.I)
        fin = m.end() if m else 0
    cola = re.search(r"(?<=\s)(?:(?:PARA|PENDIENTE(?:\s+DE)?)\s+(?:FIJAR|NOTIFICAR|AGENDAR)|FALTA)\b.*$", s[fin:], re.I)
    corte = fin + cola.start() if cola else len(s)
    return (f"**{s[:fin]}**" if fin else "") + s[fin:corte] + (f"{{{{{s[corte:]}}}}}" if cola else "")


def agendar_apertura_word(ctx, url, texto, caso, t, fecha=None, marcado=None):
    """El renglón de la apertura, en el día de hoy del Word de seguimiento. `marcado`: el mismo renglón con su formato,
    si no es el de las aperturas de los sindicatos."""
    doc_id = id_documento(url)
    if not doc_id:
        raise RuntimeError("El link del Word de seguimiento no es válido.")
    if not clave_ex(texto):
        raise RuntimeError("Falta el número de expediente en el texto de la apertura.")
    pars = _parrafos(_descargar_docx(ctx, doc_id))
    dia = _apertura_anotada(pars, texto)
    if dia and marcado:                       # si le había quedado algo pendiente, lo completa
        i = next(i for i, p in enumerate(pars) if re.match(r"^\W*APERTURA", p, re.I) and clave_ex(p) == clave_ex(texto))
        return _completar_renglon(ctx, doc_id, pars, i, marcado, dia, t)
    if dia:
        return f"Ya estaba anotada el {dia.lower()}"
    return _agregar_renglon(ctx, doc_id, marcado or marcar_apertura(texto, caso.get("empresa") or ""), pars, t, fecha)


def _agregar_renglon(ctx, doc_id, marcado, pars, t, fecha=None):
    """Escribe un renglón (ya marcado con negritas y rojo) arriba de todo en el día de hoy; si el día o la semana
    no existen, los crea. `pars`: los renglones que tiene ahora el Word."""
    texto = RX_MARCAS.sub(lambda m: m.group(0)[2:-2], marcado)
    texto = re.sub(r"(?<=[A-Za-zÁÉÍÓÚÑáéíóúñ])\.\.(?!\.)", ".", texto)   # "S.A.." -> "S.A."
    hoy = fecha or dt.date.today()
    dia = encabezado_dia(hoy)
    semana = encabezado_semana(hoy)
    clave = texto[:60]
    ya = sum(clave in p for p in pars)            # la apertura y la audiencia del mismo día empiezan igual
    pars = pars[:80]
    i_dia = next((i for i, p in enumerate(pars) if _fecha_de(p) == hoy and " al " not in p), None)
    semana_actual = bool(pars) and _fecha_de(pars[0]) is not None and " al " in pars[0] and \
        (_fecha_de(pars[0]) == hoy - dt.timedelta(days=hoy.weekday()))

    page = _abrir_word(ctx, doc_id, t)
    navegador.ultimo_control(t)
    if i_dia is not None:
        # Hay encabezado de hoy: el renglón va primero en el bloque del día.
        # Se escribe al principio del primer renglón del día (hereda la viñeta y el formato).
        blancos = 0
        for p in pars[i_dia + 1:]:
            if p:
                break
            blancos += 1
        # los lunes, el título del día también está adentro del de la semana: va la segunda aparición
        _buscar_en_docs(page, pars[i_dia], 1 + sum(p.count(pars[i_dia]) for p in pars[:i_dia]))
        page.keyboard.press("End")
        for _ in range(blancos + 1):
            page.keyboard.press("ArrowRight")
        _tipear_marcado(page, marcado)
        page.keyboard.press("Enter")
        _final_en_rojo(page, marcado, t, salto=True)
        det = f"Agregado debajo de «{dia}»"
    elif semana_actual:
        # La semana existe pero falta el día: el día nuevo va arriba de todo en la semana,
        # copiando el formato del encabezado del último día (viñeta + negrita).
        blancos = 0
        for p in pars[1:]:
            if p:
                break
            blancos += 1
        page.keyboard.press("Control+Home")
        page.keyboard.press("End")
        for _ in range(blancos + 1):
            page.keyboard.press("ArrowRight")          # inicio del encabezado del último día
        page.keyboard.type(dia, delay=4)
        page.keyboard.press("Enter")                    # [DÍA NUEVO][DÍA ANTERIOR]
        _linea_vacia_sin_vineta(page)                   # renglón vacío debajo del día nuevo
        _tipear_marcado(page, marcado)
        page.keyboard.press("Enter")                    # [RENGLÓN][DÍA ANTERIOR]
        _final_en_rojo(page, marcado, t, salto=True)
        _linea_vacia_sin_vineta(page)
        _linea_vacia_sin_vineta(page)
        det = f"Creado el día «{dia}» y agregado el renglón"
    else:
        # Semana nueva: se abren renglones vacíos arriba de todo y se completan uno por uno:
        # [SEMANA][vacío][• DÍA][vacío][• RENGLÓN][vacío ×4][semana anterior…]
        page.keyboard.press("Control+Home")
        for _ in range(9):
            page.keyboard.press("Enter")
            time.sleep(0.1)
        page.keyboard.press("Control+Home")              # renglón vacío nº 1

        def bajar():
            page.keyboard.press("ArrowDown")
            time.sleep(0.15)
            page.keyboard.press("Home")
            time.sleep(0.15)

        page.keyboard.type(semana, delay=4)              # 1: semana
        bajar()                                          # 2: vacío
        bajar()                                          # 3: día (con viñeta)
        page.keyboard.type(dia, delay=4)
        page.keyboard.press("Control+Shift+8")
        time.sleep(0.3)
        bajar()                                          # 4: vacío
        bajar()                                          # 5: renglón (con viñeta)
        page.keyboard.press("Control+Shift+8")
        time.sleep(0.3)
        _tipear_marcado(page, marcado)
        _final_en_rojo(page, marcado, t)
        det = f"Creada la semana «{semana}», el día y el renglón"

    # verificación (Drive tarda unos segundos en guardar el .docx)
    for _ in range(12):
        time.sleep(5)
        try:
            if sum(clave in p for p in _parrafos(_descargar_docx(ctx, doc_id))) > ya:
                return det
        except Exception:
            pass
    raise RuntimeError("Escribí en el Word de seguimiento pero todavía no veo el renglón guardado (revisalo).")
