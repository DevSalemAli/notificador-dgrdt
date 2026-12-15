"""
Apertura de un expediente con la presentación de un sindicato (los mismos pasos que a mano):

  1) GEDO: Inicio de Documento → DOCPJ → Producirlo yo mismo → «Sí» → Referencia → Datos Propios
     (CUIT sin guiones y razón social → Guardar) → Seleccionar Archivo → Firmar Yo Mismo → RE-…
  2) Expediente Electrónico: Caratular Externo → datos de la empresa → «Caratular» → «Datos de Control»
     (sindicato / empresa / sindicato) → Guardar → EX-…
  3) Tramitar, vincular el RE y hacer el pase de siempre (expediente.vincular_y_pase).
  4) Agendar: fila nueva en la planilla y renglón en el Word de seguimiento (agenda_google).

OJO, dos botones que NO se pueden deshacer ni repetir:
  - «Producirlo yo mismo» ya deja una tarea en el buzón de GEDO (aunque después se cancele, y GEDO no deja
    borrarla): si algo falla, la próxima vez se REUTILIZA esa misma tarea en vez de crear otra.
  - «Caratular» ya crea el expediente, ANTES de completar los Datos de Control: nunca se aprieta dos veces.
"""
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import time
import unicodedata

import expediente
import gedo
import navegador
from rutas import BASE

TIPO_GEDO = "DOCPJ"                       # «Documentación personas jurídicas.» (numera como RE-…)
RX_TIPO = r"persona[s]?\s+jur[ií]dica"
TRAMITE = "MDEG0701A"                     # CONCILIACIONES LABORALES COLECTIVAS
TAREAS_GEDO = os.path.join(BASE, "tareas_gedo.json")   # tareas DOCPJ que el agente dejó empezadas
REGISTRO = os.path.join(BASE, "aperturas.json")         # qué se hizo ya con cada presentación (por su contenido)
RX_EX = re.compile(r"\bEX\s*-\s*(\d{4})\s*-\s*(\d{5,9})(?:\s*-\s*)+GCABA\s*-\s*([A-Z0-9]+)", re.I)


class SinDomicilio(Exception):
    """SADE no reconoce la dirección en el formulario (el botón «Autocompletar» no se habilita)."""


# ------------------------------------------------------------------ textos y números
def norm(s):
    s = unicodedata.normalize("NFD", str(s or "")).encode("ascii", "ignore").decode().upper()
    return re.sub(r"\s+", " ", re.sub(r"[^A-Z0-9 ]", " ", s)).strip()


def solo_numeros(s):
    return re.sub(r"\D", "", str(s or ""))


def cuit_valido(c):
    c = solo_numeros(c)
    if len(c) != 11:
        return False
    s = sum(int(a) * b for a, b in zip(c, (5, 4, 3, 2, 7, 6, 5, 4, 3, 2)))
    d = 11 - s % 11
    return int(c[10]) == {11: 0, 10: 9}.get(d, d)


def ex_largo(ex):
    """EX-2026-01234567-GCABA-DGRDT → EX-2026-01234567- -GCABA-DGRDT (como lo escribe SADE)."""
    _, anio, numero, rep = expediente.partes(ex)
    return f"EX-{anio}-{numero}- -GCABA-{rep}"


def texto_apertura(ex, re_num, sigla, empresa, motivo):
    """El renglón para el seguimiento: APERTURA EX-… SINDICATO - EMPRESA PTCION SINDICATO RE-…. PARA FIJAR AUDIENCIA
    (si no es por audiencia, termina con el motivo: «… ACDO ART 223 BIS»)."""
    empresa = (empresa or "").strip()
    punto = "" if empresa.endswith(".") else "."
    m = (motivo or "").strip().upper()
    final = "PARA FIJAR AUDIENCIA" if "AUDIENCIA" in m or not m else m
    return (f"APERTURA {ex_largo(ex) if ex else 'EX-…'}. {sigla} - {empresa}{punto} "
            f"PTCION {sigla} {re_num or 'RE-…'}. {final}")


def texto_renglon(a_mano, ex, re_num, sigla, empresa, motivo):
    """El renglón que va al Word: el que se arma solo o, si lo editaste en la web, el tuyo con los números ya puestos."""
    s = re.sub(r"\s+", " ", str(a_mano or "")).strip()
    if not s:
        return texto_apertura(ex, re_num, sigla, empresa, motivo)
    if re_num:
        s = s.replace("RE-…", re_num)
    if ex:
        s = s.replace("EX-…", ex_largo(ex), 1)
        # el número que vale es el que dio SADE (en el texto pudo quedar el de otro intento, o sin «GCABA»)
        s, n = re.subn(r"\bEX\s*-\s*\d{4}\s*-\s*\d{5,9}(?:(?:\s*-\s*)+GCABA\s*-\s*[A-Z0-9]+)?", ex_largo(ex), s, count=1, flags=re.I)
        if not n:
            s = f"APERTURA {ex_largo(ex)}. " + re.sub(r"^APERTURA\b[\s.:-]*", "", s, flags=re.I)
    return s


def revisar(d, pasos):
    """Control de los datos antes de empezar. Devuelve la lista de lo que falta o está mal."""
    mal = []
    falta = lambda clave: not str(d.get(clave) or "").strip()
    if pasos.get("gedo", True) or pasos.get("caratular", True):
        if falta("empresa_nombre"):
            mal.append("falta el nombre de la empresa")
        if not cuit_valido(d.get("empresa_cuit")):
            mal.append("el CUIT de la empresa no es válido")
        if falta("sigla"):
            mal.append("falta la sigla del sindicato")
    if pasos.get("gedo", True) and falta("referencia"):
        mal.append("falta la referencia para GEDO")
    if pasos.get("caratular", True):
        if falta("empresa_calle") or not str(d.get("empresa_altura") or "").strip().isdigit():
            mal.append("falta la calle o la altura de la empresa")
        if not cuit_valido(d.get("sindicato_cuit")):
            mal.append("el CUIT del sindicato no es válido")
        for clave, nombre in (("sindicato_nombre", "el nombre"), ("sindicato_domicilio", "el domicilio"),
                              ("sindicato_correo", "el correo")):
            if falta(clave):
                mal.append(f"falta {nombre} del sindicato")
        if not falta("sindicato_domicilio") and not _altura(d["sindicato_domicilio"]):
            mal.append("el domicilio del sindicato tiene que terminar en la altura (ej.: ADOLFO ALSINA 477)")
    return mal


# ------------------------------------------------------------------ qué se hizo con cada presentación
def huella(rutas):
    """Identifica la presentación por su contenido (aunque cambie el nombre del archivo)."""
    partes = []
    for r in rutas:
        with open(r, "rb") as f:
            partes.append(hashlib.sha256(f.read()).hexdigest())
    return hashlib.sha256("".join(sorted(partes)).encode()).hexdigest()[:24] if partes else ""


def clave_registro(rutas, re_num=""):
    """Con qué clave se anota la apertura: el contenido del PDF o, si no se subió (se retoma con el RE ya
    generado), la de la apertura que generó ese RE."""
    if rutas:
        return huella(rutas)
    if not re_num:
        return ""
    return next((k for k, r in _registros().items() if r.get("re") == re_num), "re " + re_num)


def _registros():
    try:
        with open(REGISTRO, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def registro(h):
    return _registros().get(h) or {}


def anotar_registro(h, nuevo=False, **datos):
    """Se escribe en el momento de cada paso que no se puede repetir (firmar, caratular, vincular)."""
    if not h:
        return
    todos = _registros()
    r = {} if nuevo else dict(todos.get(h) or {})
    r.update(datos)
    r["cuando"] = dt.datetime.now().strftime("%d/%m a las %H:%M")
    r["ts"] = int(time.time())
    todos[h] = r
    for k in sorted(todos, key=lambda k: todos[k].get("ts", 0))[:-400]:
        todos.pop(k)
    tmp = REGISTRO + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(todos, f, ensure_ascii=False, indent=1)
    os.replace(tmp, REGISTRO)


def pdf_unico(rutas, carpeta, nombre):
    """GEDO acepta un solo archivo: si la presentación vino en varios PDF, se unen en el orden en que se subieron."""
    destino = os.path.join(carpeta, nombre)
    if len(rutas) == 1:
        shutil.copyfile(rutas[0], destino)
        return destino
    from pypdf import PdfWriter
    w = PdfWriter()
    for r in rutas:
        w.append(r)
    with open(destino, "wb") as f:
        w.write(f)
    return destino


def _mensajes(page):
    """Textos de los globitos de error de ZK (validaciones de campos) que están a la vista."""
    try:
        return page.evaluate(r"""() => [...document.querySelectorAll('.z-errorbox, .z-notification')]
            .filter(x => x.getBoundingClientRect().width > 0).map(x => (x.innerText || '').trim()).filter(Boolean)""")
    except Exception:
        return []


def _expedientes_en(texto):
    return [f"EX-{m.group(1)}-{m.group(2).zfill(8)}-GCABA-{m.group(3).upper()}" for m in RX_EX.finditer(texto or "")]


# ------------------------------------------------------------------ 1) GEDO: la presentación (DOCPJ → RE)
def _leer_tareas():
    try:
        with open(TAREAS_GEDO, encoding="utf-8") as f:
            return [x for x in json.load(f) if isinstance(x, str)]
    except Exception:
        return []


def _guardar_tareas(lista):
    with open(TAREAS_GEDO, "w", encoding="utf-8") as f:
        json.dump(lista[-20:], f, ensure_ascii=False)


def _minutos_cerca(marca):
    """GEDO muestra la tarea con fecha y minuto: se acepta el minuto anotado, el anterior y el siguiente."""
    try:
        m = dt.datetime.strptime(marca, "%d-%m-%Y %H:%M")
    except ValueError:
        return []
    return [(m + dt.timedelta(minutes=k)).strftime("%d-%m-%Y %H:%M") for k in (0, 1, -1)]


def _tarea_empezada(page, t):
    """¿Quedó una tarea DOCPJ de un intento anterior del agente? La abre («Ejecutar») y devuelve su marca."""
    for marca in _leer_tareas():
        for minuto in _minutos_cerca(marca):
            filas = page.locator("tr.z-listitem, tr.z-row").filter(has_text=minuto).filter(
                has_text="Confeccionar Documento").filter(has_text=re.compile(RX_TIPO, re.I))
            visibles = [filas.nth(i) for i in range(filas.count()) if filas.nth(i).is_visible()]
            if len(visibles) != 1:
                continue
            visibles[0].locator("button").last.click()           # Acciones: «Ejecutar» → ▶
            try:
                prod = gedo._ventana(page, "Producir documento")
                prod.wait_for(state="visible", timeout=20000)
                t.anotar(f"GEDO: uso la tarea que había quedado empezada ({minuto}) en vez de crear otra.")
                return marca
            except Exception:
                return None
    return None


def _elegir_docpj(page, win, t):
    inp = win.locator("input.z-bandbox-input").first
    for _ in range(2):
        inp.click()
        inp.fill("")
        inp.type(TIPO_GEDO, delay=60)
        inp.press("Tab")                                   # con Enter solo, GEDO a veces no lo toma
        for _ in range(16):
            navegador.pausa(page, 0.5)
            if re.search(RX_TIPO, win.inner_text(), re.I):
                return
    raise RuntimeError(f"GEDO no reconoció el tipo de documento {TIPO_GEDO}.")


def _campo_propio(prod, rotulo):
    """Campo de la pestaña «Datos Propios» por su rótulo (CUIT / Razón social)."""
    return prod.locator("tr").filter(has_text=re.compile(rf"^\s*{rotulo}", re.I)).locator("input:visible").first


def _ya_firmada(page, t, referencia):
    """En un reintento: ¿el intento anterior llegó a firmarla? Busca en el buzón de GEDO (Avisos) un RE que no
    estaba antes de apretar «Firmar». Devuelve su número o "" (así nunca se firma dos veces lo mismo)."""
    antes = getattr(t, "antes_firma", None)
    if antes is None:
        return ""
    navegador.pausa(page, 3)
    nuevos = sorted(n for n in gedo._numeros(page) - antes if n.startswith("RE-"))
    if len(nuevos) > 1:                                     # más de uno: el que dice la misma referencia
        con_ref = [n for n in nuevos if any(norm(referencia) in norm(f) for f in
                   page.locator("tr").filter(has_text=n).all_inner_texts())]
        nuevos = con_ref if len(con_ref) == 1 else []
    if nuevos:
        t.anotar(f"GEDO: la presentación ya había quedado firmada ({nuevos[0]}): no la firmo de nuevo.")
        return nuevos[0]
    return ""


def presentacion(page, datos, pdf, carpeta, cfg, t, confirmar=None, al_firmar=None):
    """Sube la presentación a GEDO como DOCPJ y la firma. Devuelve el número 'RE-…'.
    `confirmar(paso, resumen)` frena antes de firmar (corta con una excepción si el usuario no quiere seguir);
    `al_firmar()` se llama justo antes de apretar «Firmar» (desde ahí el RE puede existir)."""
    referencia = (datos.get("referencia") or "").strip()[:250]
    cuit = solo_numeros(datos.get("empresa_cuit"))
    razon = (datos.get("empresa_nombre") or "").strip()
    if not (referencia and razon and len(cuit) == 11):
        raise RuntimeError("Faltan datos para GEDO (referencia, CUIT o razón social).")
    if not os.path.exists(pdf):
        raise RuntimeError("No encuentro el PDF de la presentación.")
    page.goto(gedo.URL_GEDO, wait_until="domcontentloaded")
    gedo._esperar_sesion(page, t, timeout_s=1800)
    navegador.pausa(page, 2)
    firmada = _ya_firmada(page, t, referencia)
    if firmada:
        return firmada

    # a) la tarea: la que quedó empezada, o una nueva
    marca = _tarea_empezada(page, t)
    if not marca:
        gedo._click_texto(page, "Inicio de Documento")
        win = gedo._ventana(page, "Iniciar Producción de Documento")
        win.wait_for(state="visible", timeout=20000)
        navegador.pausa(page, 0.6)
        _elegir_docpj(page, win, t)
        marca = dt.datetime.now().strftime("%d-%m-%Y %H:%M")
        _guardar_tareas(_leer_tareas() + [marca])          # desde acá la tarea ya existe en el buzón
        gedo._click_texto(win, "Producirlo yo mismo")
        fin = time.time() + 30
        while time.time() < fin:
            navegador.pausa(page, 0.7)
            vs = gedo._ventanas(page)
            if any(v["titulo"].startswith("Producir documento") for v in vs):
                break
            for v in vs:                                   # «…datos propios obligatorios… ¿Desea continuar?» → Sí
                if any(b in expediente.SI for b in v["botones"]):
                    t.anotar("GEDO pregunta: " + v["texto"][:130] + " → Sí")
                    gedo._click_js(page, v["titulo"], expediente.RX_SI)
                    navegador.pausa(page, 1)
    prod = gedo._ventana(page, "Producir documento")
    prod.wait_for(state="visible", timeout=30000)
    navegador.pausa(page, 1)

    # b) referencia
    ref = prod.locator("input.z-textbox").first
    ref.fill(referencia)
    ref.press("Tab")
    navegador.pausa(page, 0.6)

    # c) Datos Propios: CUIT sin guiones + razón social → el «Guardar» de ADENTRO de la pestaña
    prod.locator("li.z-tab", has_text="Datos Propios").first.click()
    _campo_propio(prod, "CUIT").wait_for(state="visible", timeout=15000)
    for rotulo, valor in (("CUIT", cuit), ("Raz[oó]n social", razon)):
        c = _campo_propio(prod, rotulo)
        c.click()
        c.fill(valor)
        c.press("Tab")
        navegador.pausa(page, 0.4)
    guardar = [b for b in prod.locator("button").filter(has_text=re.compile(r"^\s*Guardar\s*$")).all() if b.is_visible()]
    guardar.sort(key=lambda b: b.bounding_box()["y"])
    if len(guardar) < 2:                                   # el de abajo (el único) dejaría un borrador: no tocarlo
        raise RuntimeError("No encontré el «Guardar» de la pestaña Datos Propios de GEDO.")
    guardar[0].click()
    aviso = ""
    for _ in range(20):
        navegador.pausa(page, 0.5)
        vs = [v for v in gedo._ventanas(page) if not v["titulo"].startswith("Producir documento")]
        if vs:
            aviso = vs[-1]["texto"]
            gedo._click_js(page, vs[-1]["titulo"], r"^(OK|Aceptar)$")
            navegador.pausa(page, 1)
            break
    if not re.search(r"obligatorios completos|guardad", aviso, re.I):
        raise RuntimeError("GEDO no guardó los datos propios: " + (aviso or " ".join(_mensajes(page)) or "sin respuesta")[:200])

    # d) el PDF
    prod.locator("li.z-tab", has_text="Producción").first.click()
    navegador.pausa(page, 1)
    with page.expect_file_chooser(timeout=20000) as fc:
        gedo._click_texto(prod, "Seleccionar Archivo")
    fc.value.set_files(pdf)
    nombre = os.path.basename(pdf)
    fin = time.time() + 90
    while time.time() < fin and nombre[:30] not in prod.inner_text():
        navegador.pausa(page, 0.5)
    if nombre[:30] not in prod.inner_text():
        raise RuntimeError("GEDO no tomó el PDF de la presentación. " + " ".join(gedo._cerrar_mensajes(page, t))[:200])
    avisos = gedo._cerrar_mensajes(page, t)
    if any(re.search(r"\berror\b|no se pudo|no es v[aá]lido|excede|supera", a, re.I) for a in avisos):
        raise RuntimeError("GEDO rechazó el PDF: " + avisos[-1][:200])

    # e) control antes de firmar: lo que quedó en pantalla es lo que se revisó en la web
    if norm(ref.input_value()) != norm(referencia):
        raise RuntimeError(f"La referencia quedó «{ref.input_value()[:80]}» en GEDO: no firmo.")
    t.anotar(f"GEDO: DOCPJ listo para firmar («{referencia}», CUIT {cuit}, {razon}).")
    antes = t.antes_firma = gedo._numeros(page)
    if confirmar:
        confirmar("firmar", f"referencia «{referencia}», CUIT {cuit}, razón social {razon}")

    # f) firmar (si mientras preguntaba lo firmaste vos en la Ventana remota, solo se busca el número)
    if al_firmar:
        al_firmar()
    if any(v["titulo"].startswith("Producir documento") for v in gedo._ventanas(page)):
        if not gedo._click_js(page, "Producir documento", r"^Firmar Yo Mismo"):
            gedo._click_texto(prod, "Firmar Yo Mismo el Documento")
    numero = gedo._firmar(page, referencia, antes, t, prefijos=("RE-",))
    _guardar_tareas([m for m in _leer_tareas() if m != marca])
    return numero


# ------------------------------------------------------------------ 2) EE: caratular externo
_T_CARATULA = "Caratular Expediente Externo"
_MARCAR = r"""([tit, et, k]) => {
  const w = [...document.querySelectorAll('.z-window-modal, .z-window-highlighted')]
    .filter(x => x.getBoundingClientRect().width > 0 && (x.innerText || '').includes(tit)).pop();
  if (!w) return 0;
  const l = [...w.querySelectorAll('span.z-label, label')]
    .find(s => s.getBoundingClientRect().width > 0 && (s.innerText || '').trim().replace(/[\s:*]+$/, '') === et);
  if (!l) return 0;
  const q = l.getBoundingClientRect();
  const c = [...w.querySelectorAll('input:not([type=checkbox]):not([type=radio]), textarea')]
    .filter(i => { const r = i.getBoundingClientRect(); return r.width > 0 && r.x >= q.right - 6 && r.y < q.bottom + 4 && r.bottom > q.y - 4; })
    .sort((a, b) => a.getBoundingClientRect().x - b.getBoundingClientRect().x);
  w.querySelectorAll('[data-campo^="' + k + '-"]').forEach(x => x.removeAttribute('data-campo'));
  c.forEach((x, i) => x.setAttribute('data-campo', k + '-' + i));
  return c.length;
}"""


def _campo(page, etiqueta, n=0):
    """El campo que está a la derecha de esa etiqueta, en la ventana «Caratular Expediente Externo»."""
    k = re.sub(r"\W", "", norm(etiqueta))
    if page.evaluate(_MARCAR, [_T_CARATULA, etiqueta, k]) <= n:
        raise RuntimeError(f"No encontré el campo «{etiqueta}» en la carátula.")
    return page.locator(f'[data-campo="{k}-{n}"]').first


def _escribir(page, campo, valor, espera=0.35):
    campo.click()
    campo.fill(valor)
    campo.press("Tab")
    navegador.pausa(page, espera)


def completar_caratula(page, datos, t):
    """Completa «Caratular Expediente Externo» SIN apretar «Caratular» y controla lo que quedó cargado."""
    cuit = solo_numeros(datos["empresa_cuit"])
    w = page.locator(".z-window-modal, .z-window-highlighted").filter(has_text="Motivo externo").last
    w.wait_for(state="visible", timeout=20000)
    navegador.pausa(page, 1)
    motivo = (datos.get("motivo") or "AUDIENCIA").strip().upper()
    descripcion = f"{datos['sigla']} - {datos['empresa_nombre']}"
    _escribir(page, _campo(page, "Motivo externo"), motivo)

    # código de trámite: se escribe y se elige de la lista que aparece
    cod = w.locator("input.z-bandbox-input").first
    cod.click()
    cod.fill("")
    cod.type(TRAMITE, delay=50)
    fila = page.locator(".z-bandbox-popup.z-bandbox-open tr.z-listitem").filter(has_text=TRAMITE)
    for _ in range(20):
        navegador.pausa(page, 0.4)
        if fila.count():
            break
    if not fila.count():
        raise RuntimeError(f"SADE no ofreció el trámite {TRAMITE}.")
    fila.first.locator("td").first.click()
    navegador.pausa(page, 1)
    _escribir(page, _campo(page, "Descripción Adicional del Trámite"), descripcion)

    w.locator("label.z-radio-content", has_text=re.compile(r"^\s*Persona jur[ií]dica\s*$", re.I)).first.click()
    navegador.pausa(page, 1.2)                             # habilita «Razón Social»
    for i, parte in enumerate((cuit[:2], cuit[2:10], cuit[10])):
        _escribir(page, _campo(page, "Cuit/Cuil", i), parte)
    tipo = _campo(page, "Tipo de documento")
    tipo.locator("xpath=..").locator("a.z-combobox-button").first.click()
    op = page.locator(".z-combobox-popup.z-combobox-open .z-comboitem").filter(has_text=re.compile(r"OTROS"))
    for _ in range(12):
        navegador.pausa(page, 0.4)
        if op.count():
            break
    op.first.click()
    navegador.pausa(page, 1)                               # cambia el campo del número (queda de 11)
    _escribir(page, _campo(page, "Número de Documento"), cuit[2:10])
    _escribir(page, _campo(page, "Razón Social"), datos["empresa_nombre"])
    # domicilio: se escribe y se sigue, sin usar el desplegable (acá anda mal)
    dom = w.locator("input.z-combobox-input.z-combobox-rightedge:visible").first
    direccion = f"{datos['empresa_calle']} {datos['empresa_altura']}".strip()
    _escribir(page, dom, direccion, 0.8)
    for etiqueta, clave, largo in (("Piso", "empresa_piso", 4), ("Dpto", "empresa_depto", 3), ("Cp", "empresa_cp", 10)):
        if (datos.get(clave) or "").strip():
            _escribir(page, _campo(page, etiqueta), datos[clave].strip()[:largo])

    # control: lo que quedó en cada campo
    leer = lambda etiqueta, n=0: _campo(page, etiqueta, n).input_value().strip()
    quedo = {"Motivo externo": (leer("Motivo externo"), motivo), "Trámite": (cod.input_value().strip(), TRAMITE),
             "Descripción": (leer("Descripción Adicional del Trámite"), descripcion),
             "CUIT": ("".join(leer("Cuit/Cuil", i) for i in range(3)), cuit),
             "Número de documento": (leer("Número de Documento"), cuit[2:10]),
             "Razón social": (leer("Razón Social"), datos["empresa_nombre"]),
             "Domicilio": (dom.input_value().strip(), direccion),
             "CP": (leer("Cp"), (datos.get("empresa_cp") or "").strip())}
    mal = [f"{k} quedó «{a}» en vez de «{b}»" for k, (a, b) in quedo.items() if norm(a) != norm(b)]
    if "OTROS" not in tipo.input_value().upper():
        mal.append("no quedó elegido «OTROS» en el tipo de documento")
    if mal:
        raise RuntimeError("La carátula no quedó bien cargada (no la generé): " + "; ".join(mal)[:300])
    t.anotar(f"SADE: carátula completa → {motivo} · {TRAMITE} · {descripcion} · CUIT {cuit} · {direccion}")
    return w


# ------------------------------------------------------------------ «Datos de Control» (formulario controlado)
# Los campos tienen nombre fijo (el mismo formulario es el tipo CMDEL de GEDO: sirve para ensayarlo sin caratular).
_SOLICITANTE = {"cuit": "cuit", "nombre": "denominacion1", "domicilio": "domicilio_caba",
                "correo": "correo_electronico", "telefono": "telefono"}
_DENUNCIADO = {"cuit": "cuit_empre_denun", "nombre": "denominacion2", "domicilio": "domicilio_caba_empre_denun"}
_DENUNCIANTE = {"cuit": "denunciante_cuit", "domicilio": "denunciante_domicilio"}
_DESCRIPCION = "descripcion_denuncia"
# palabras de las direcciones que en SADE pueden estar escritas de otra forma (o no estar)
_RUIDO = {"AV", "AVDA", "AVENIDA", "CALLE", "DE", "DEL", "LA", "LAS", "LOS", "EL", "DR", "DOCTOR", "GRAL", "GENERAL",
          "PTE", "PRES", "PRESIDENTE", "TTE", "TENIENTE", "CNEL", "CORONEL", "ING", "INGENIERO", "PJE", "PASAJE",
          "STA", "SANTA", "N", "NRO"}
_AV = ("AV", "AVDA", "AVENIDA")


def _f(page, nombre):
    return page.locator(f"input[name='{nombre}']:visible, textarea[name='{nombre}']:visible").first


def _sugerencias(campo):
    """Direcciones del desplegable de ESE campo (esté abierto o no)."""
    try:
        l = campo.evaluate(r"""i => { const p = document.getElementById(i.id.replace(/-real$/, '-pp'));
            return p ? [...p.querySelectorAll('.z-comboitem')].map(x => (x.innerText || x.textContent || '').replace(/\u00a0/g, ' ').trim()) : []; }""")
    except Exception:
        l = []
    return list(dict.fromkeys(x for x in l if x))


def _elegir_sugerencia(campo, texto):
    """Elige una opción del desplegable por código (el clic común a veces no llega: la tapa el formulario)."""
    return campo.evaluate(r"""(i, txt) => { const p = document.getElementById(i.id.replace(/-real$/, '-pp'));
        const o = p && [...p.querySelectorAll('.z-comboitem')]
            .find(x => (x.innerText || x.textContent || '').replace(/\u00a0/g, ' ').trim() === txt);
        if (!o) return false; o.click(); return true; }""", texto)


def _altura(direccion):
    ps = norm(direccion).split()
    return ps[-1] if len(ps) > 1 and ps[-1].isdigit() else ""


def _palabras(direccion):
    """Las palabras que identifican la calle (sin la altura, ni «Av.», ni iniciales, ni títulos)."""
    return [p for p in norm(direccion).split()[:-1] if p not in _RUIDO and (p.isdigit() or len(p) > 1)]


def _variantes(direccion):
    """Formas de buscar la calle (SADE busca el texto tal cual DENTRO del nombre oficial):
    «Tte. Gral. Juan D. Perón 1500» → … → PERON 1500."""
    s = unicodedata.normalize("NFC", str(direccion or "")).upper().replace("Ñ", "\x01")   # la Ñ importa; los acentos no
    s = unicodedata.normalize("NFD", s).encode("ascii", "ignore").decode()
    s = re.sub(r"\s+", " ", re.sub(r"[^A-Z0-9.'\x01 ]", " ", s)).strip().replace("\x01", "Ñ")
    ps = s.split()
    altura, calle = ps[-1], ps[:-1]
    sin_av = calle[1:] if len(calle) > 1 and calle[0].strip(".") in _AV + ("CALLE",) else calle
    sin = [p for p in sin_av if p.strip(".") not in _RUIDO] or sin_av
    largas = [p for p in sin if len(p.strip(".")) > 1] or sin
    out = []
    for c in (calle, sin_av, sin, largas[-2:], largas[-1:]):
        t = " ".join(c + [altura])
        if c and t not in out:
            out.append(t)
    return out


def _mejor(opciones, direccion):
    """La opción de SADE que es ESA dirección (todas las palabras de la calle y la misma altura), o None."""
    pedido, av = set(_palabras(direccion)), norm(direccion).split()[0] in _AV
    sirven = [o for o in opciones if not (pedido - set(_palabras(o)))]
    if not sirven:
        return None
    puntaje = lambda o: (len(set(_palabras(o)) - pedido), 0 if (norm(o).split()[0] == "AV") == av else 1)
    sirven.sort(key=puntaje)
    return sirven[0] if len(sirven) == 1 or puntaje(sirven[0]) != puntaje(sirven[1]) else None


def _buscar_direccion(page, campo, texto, sirve, limite=3.0):
    """Escribe en el campo y devuelve las direcciones que ofrece SADE y cumplen `sirve`. Se escribe de una sola
    vez y se sale con Tab: letra por letra, SADE autocompleta en el medio y se mezclan."""
    campo.click()
    campo.fill("XX")                                       # arranque limpio: así SADE toma siempre el cambio
    campo.press("Tab")
    navegador.pausa(page, 0.9)
    campo.click()
    campo.fill(texto)
    campo.press("Tab")
    fin = time.time() + limite
    while time.time() < fin:
        navegador.pausa(page, 0.2)
        ops = [o for o in _sugerencias(campo) if sirve(o)]
        if ops:
            return ops
    return []


def _cercanas(page, campo, direccion, n=6):
    """Puertas que SADE sí tiene en esa calle, de la más cercana a la más lejana."""
    altura, pedido = _altura(direccion), set(_palabras(direccion))
    sirve = lambda o: _altura(o) and not (pedido - set(_palabras(o)))
    for texto in _variantes(direccion)[::-1][:2]:
        for corte in (altura[:-1], altura[:-2]):
            if not corte:
                continue
            ops = _buscar_direccion(page, campo, texto[:-len(altura)] + corte, sirve)
            ops = [o for o in ops if len(_altura(o)) == len(altura)] or ops
            if ops:
                return sorted(ops, key=lambda o: abs(int(_altura(o)) - int(altura)))[:n]
    return []


def _autocompletar(page, nombre):
    """El botón «Autocompletar» que está al lado de ese domicilio."""
    return _f(page, nombre).locator(
        "xpath=ancestor::*[.//button[normalize-space()='Autocompletar']][1]//button[normalize-space()='Autocompletar']").first


def domicilio(page, nombre, direccion, t):
    """Carga un domicilio y aprieta «Autocompletar» (sección, manzana, parcela, comuna y barrio). El botón se
    habilita solo si se elige una dirección del desplegable. Lanza SinDomicilio (texto, parecidas) si SADE no la tiene."""
    campo, boton = _f(page, nombre), _autocompletar(page, nombre)
    altura = _altura(direccion)
    if not altura or not _palabras(direccion):
        raise SinDomicilio(f"«{direccion}» no tiene calle y altura.", [])
    vistas = []
    for ronda in range(2):                                 # si SADE no contestó nada, se prueba todo una vez más
        for texto in _variantes(direccion):
            buscadas = set(_palabras(texto))
            ops = _buscar_direccion(page, campo, texto, lambda o: _altura(o) == altura and buscadas & set(_palabras(o)))
            vistas += [o for o in ops if o not in vistas]
            elegida = _mejor(ops, direccion)
            if elegida and _tomar_direccion(page, nombre, campo, boton, elegida):
                t.anotar(f"SADE: domicilio {elegida} → {_f(page, nombre + '_dgbarrio').input_value()}, "
                         f"{_f(page, nombre + '_dgcomuna').input_value()}")
                return elegida
        if not vistas:
            vistas = _cercanas(page, campo, direccion)
        if vistas:
            break
    raise SinDomicilio(f"SADE no tiene la dirección «{direccion}».", vistas)


def _tomar_direccion(page, nombre, campo, boton, elegida):
    """Elige la dirección del desplegable y aprieta «Autocompletar». True si SADE la completó."""
    for _ in range(2):
        _elegir_sugerencia(campo, elegida)
        for _ in range(12):
            navegador.pausa(page, 0.25)
            if boton.is_enabled():
                break
        if boton.is_enabled():
            break
    if not boton.is_enabled():
        return False
    boton.click()
    for _ in range(30):
        navegador.pausa(page, 0.3)
        if _f(page, nombre + "_dgcomuna").input_value().strip():
            return True
    return False


def completar_datos_control(page, datos, t, preguntar=None):
    """Completa «Datos de Control» sin apretar «Guardar». `preguntar(texto, campo, valor, botones)` se usa si SADE
    no reconoce un domicilio."""
    _f(page, _DENUNCIADO["cuit"]).wait_for(state="visible", timeout=60000)
    navegador.pausa(page, 1)
    sind = {"cuit": solo_numeros(datos["sindicato_cuit"]), "nombre": datos["sindicato_nombre"],
            "domicilio": datos["sindicato_domicilio"], "correo": datos["sindicato_correo"],
            "telefono": solo_numeros(datos.get("sindicato_telefono")) or "0"}      # SADE solo acepta números
    emp = {"cuit": solo_numeros(datos["empresa_cuit"]), "nombre": datos["empresa_nombre"],
           "domicilio": f"{datos['empresa_calle']} {datos['empresa_altura']}".strip()}
    motivo = (datos.get("motivo") or "AUDIENCIA").strip().upper()
    esperado = {_DESCRIPCION: motivo}
    for campos, valores in ((_SOLICITANTE, sind), (_DENUNCIADO, emp), (_DENUNCIANTE, sind)):
        for clave, nombre in campos.items():
            if clave == "domicilio":
                continue
            _escribir(page, _f(page, nombre), valores[clave])
            esperado[nombre] = valores[clave]
    _escribir(page, _f(page, _DESCRIPCION), motivo)

    sin_auto = []
    for quien, nombre, valores in (("del sindicato", _SOLICITANTE["domicilio"], sind),
                                   ("de la empresa", _DENUNCIADO["domicilio"], emp),
                                   ("del sindicato", _DENUNCIANTE["domicilio"], sind)):
        while True:
            try:
                valores["domicilio"] = domicilio(page, nombre, valores["domicilio"], t)
                break
            except SinDomicilio as e:
                if not preguntar:
                    raise
                vistas = e.args[1] if len(e.args) > 1 else []
                r = preguntar(f"SADE no tiene el domicilio {quien}: «{valores['domicilio']}»."
                              + (" Las más parecidas que tiene: " + "; ".join(vistas[:6]) + "." if vistas else "")
                              + " Escribí cuál va (calle y altura) o completalo vos en la Ventana remota.",
                              "domicilio", vistas[0] if vistas else valores["domicilio"], [
                                  {"accion": "seguir", "texto": "Probar con esta dirección"},
                                  {"accion": "amano", "texto": "Ya la completé yo en la Ventana remota"}])
                if r.get("accion") == "amano":
                    sin_auto.append(nombre)
                    break
                valores["domicilio"] = (r.get("domicilio") or "").strip() or valores["domicilio"]

    # control: lo que quedó en el formulario
    mal = []
    for nombre, valor in esperado.items():
        quedo = _f(page, nombre).input_value().strip()
        if norm(quedo) != norm(valor):
            _escribir(page, _f(page, nombre), valor, 0.8)        # un segundo intento
            quedo = _f(page, nombre).input_value().strip()
            if norm(quedo) != norm(valor):
                mal.append(f"{nombre}: «{quedo}» en vez de «{valor}»")
    for nombre in (_SOLICITANTE["domicilio"], _DENUNCIADO["domicilio"], _DENUNCIANTE["domicilio"]):
        if nombre not in sin_auto and not _f(page, nombre + "_dgcomuna").input_value().strip():
            mal.append(f"{nombre} sin autocompletar")
    errores = _mensajes(page)
    if mal or errores:
        raise RuntimeError("Los Datos de Control no quedaron bien: " + "; ".join(mal + errores)[:300])
    t.anotar("SADE: Datos de Control completos (solicitante, denunciado, denunciante y descripción).")
    return {"sindicato_domicilio": sind["domicilio"], "empresa_domicilio": emp["domicilio"]}


# ------------------------------------------------------------------ caratular de punta a punta
def buzon(page):
    """Expedientes de tu «Buzón de Tareas»: {'EX-…': texto de la fila}."""
    try:
        pestana = page.locator("li.z-tab").filter(has_text=re.compile(r"^\s*Buz[oó]n de Tareas\s*$")).first
        if "z-tab-selected" not in (pestana.get_attribute("class") or ""):
            pestana.click()
        navegador.pausa(page, 2.5)
        filas = page.evaluate(r"""() => [...document.querySelectorAll('tr.z-listitem, tr.z-row')]
            .filter(t => t.getBoundingClientRect().width > 0).map(t => (t.innerText || '').replace(/\s+/g, ' ').trim())""")
    except Exception:
        return {}
    out = {}
    for f in filas:
        for ex in _expedientes_en(f):
            out.setdefault(ex, f)
    return out


def abrir_ee(page, t):
    page.goto(expediente.URL_EE, wait_until="domcontentloaded")
    page = expediente._esperar_sesion(page, t)
    navegador.pausa(page, 2)
    return page


def _atender(page, t, vistos):
    """Contesta lo que SADE va mostrando (confirmaciones → Sí, avisos → OK). Junta en `vistos` los textos."""
    for v in gedo._ventanas(page):
        botones = set(v["botones"])
        if not botones or len(botones) > 3:
            continue                                        # es una ventana de trabajo, no un cartel
        if botones & set(expediente.SI):
            t.anotar("SADE pregunta: " + v["texto"][:160] + " → Sí")
            vistos.append(v["texto"])
            gedo._click_js(page, v["titulo"], expediente.RX_SI)
            navegador.pausa(page, 1.5)
        elif botones <= {"OK", "Aceptar", "Cerrar"}:
            t.anotar("SADE dice: " + v["texto"][:220])
            vistos.append(v["texto"])
            gedo._click_js(page, v["titulo"], r"^(OK|Aceptar|Cerrar)$")
            navegador.pausa(page, 1.2)


def ensayar_caratula(page, datos, t):
    """Modo prueba: completa la carátula y la cancela (no crea ningún expediente)."""
    page = abrir_ee(page, t)
    page.get_by_text("Caratular Externo", exact=True).first.click()
    completar_caratula(page, datos, t)
    gedo._click_js(page, _T_CARATULA, r"^Cancelar$")
    navegador.pausa(page, 2)


def caratular(page, datos, t, antes, confirmar=None, preguntar=None, al_caratular=None, al_numero=None):
    """Genera el expediente (la pestaña ya está en Expediente Electrónico: abrir_ee). Devuelve 'EX-…-GCABA-DGRDT'.
    `antes`: expedientes que ya estaban en el buzón. `confirmar(paso, resumen)` frena antes de «Caratular» y antes de
    guardar los Datos de Control. `al_caratular()` se llama justo ANTES de apretar «Caratular» (desde ahí el
    expediente puede existir) y `al_numero(ex)` apenas se conoce el número."""
    page.get_by_text("Caratular Externo", exact=True).first.click()
    completar_caratula(page, datos, t)
    if confirmar:
        confirmar("caratular", f"{datos['sigla']} - {datos['empresa_nombre']}, CUIT {datos['empresa_cuit']}, "
                               f"{datos['empresa_calle']} {datos['empresa_altura']}")

    numeros, vistos = [], []

    def anotar_numero(textos):
        for tx in textos:
            for ex in _expedientes_en(tx):
                if ex not in antes and ex not in numeros:
                    numeros.append(ex)
                    t.anotar("SADE: expediente " + ex)
                    if al_numero:
                        al_numero(ex)

    if al_caratular:
        al_caratular()
    # «Caratular» → aparecen los Datos de Control (el expediente ya está creado)
    form = page.locator(f"input[name='{_DENUNCIADO['cuit']}']:visible")
    if not form.count() and not gedo._click_js(page, _T_CARATULA, r"^Caratular$"):
        # la carátula ya no está abierta: ¿la generaste vos en la Ventana remota mientras preguntaba?
        navegador.pausa(page, 4)
        _atender(page, t, vistos)
        anotar_numero(vistos)
        if not form.count() and not numeros:
            seguros, otros = nuevos_en_buzon(page, t, antes, datos, intentos=2)
            anotar_numero(seguros)
            if otros and not numeros:
                raise RuntimeError(f"La ventana de la carátula se cerró y en tu buzón apareció {', '.join(otros)}: no pude "
                                   "confirmar si es el de esta apertura.")
        if not form.count() and not numeros:
            raise NoCaratulo("La ventana de la carátula se cerró sin generar el expediente.")
        if not form.count():
            raise RuntimeError("El expediente ya estaba generado y no encuentro abiertos sus Datos de Control.")
    fin = time.time() + 90
    while time.time() < fin and not form.count():
        navegador.pausa(page, 1)
        _atender(page, t, vistos)
        anotar_numero(vistos)
        rechazo = _mensajes(page) + [v for v in vistos if re.search(r"^\s*error|debe |obligatori|inv[aá]lid|no se pudo", v, re.I)]
        if rechazo and not form.count() and not numeros and page.evaluate(_MARCAR, [_T_CARATULA, "Motivo externo", "X"]):
            # la ventana sigue abierta con un error. Antes de decir que no se creó, se mira el buzón.
            creado, dudosos = nuevos_en_buzon(page, t, antes, datos, intentos=1)
            if creado:
                anotar_numero(creado)
                raise RuntimeError("SADE creó el expediente pero mostró un error: " + rechazo[-1][:200])
            if dudosos:
                raise RuntimeError(f"SADE mostró un error ({rechazo[-1][:150]}), pero en tu buzón apareció "
                                   f"{', '.join(dudosos)}: no pude confirmar si es el de esta apertura.")
            raise NoCaratulo("SADE no aceptó la carátula: " + rechazo[-1][:250])
    if not form.count():
        raise RuntimeError("No aparecieron los «Datos de Control» después de caratular.")

    datos.update(completar_datos_control(page, datos, t, preguntar))    # los domicilios, como los escribe SADE
    if confirmar:
        confirmar("datos_control", "solicitante, denunciado y denunciante completos")
    vistos.clear()
    if form.count() and not _guardar_control(page):         # (si no está, lo guardaste vos en la Ventana remota)
        raise RuntimeError("No encontré el «Guardar» de los Datos de Control.")
    fin = time.time() + 120
    while time.time() < fin:
        navegador.pausa(page, 1)
        _atender(page, t, vistos)
        anotar_numero(vistos)
        errores = _mensajes(page)
        if errores and form.count():
            raise RuntimeError("SADE no guardó los Datos de Control: " + errores[-1][:250])
        if numeros and not form.count():
            break
        if not form.count() and time.time() > fin - 105:     # se cerró sin decir el número: se busca en el buzón
            break
    if not numeros:
        numeros, otros = nuevos_en_buzon(page, t, antes, datos)
        if numeros and al_numero:
            al_numero(numeros[0])
        if not numeros:
            raise RuntimeError("SADE generó la carátula pero no encontré el número del expediente (" + (
                f"en tu buzón apareció {', '.join(otros)}: fijate si es ese" if otros else "miralo en tu Buzón de Tareas") + ").")
    return numeros[0]


def _guardar_control(page):
    """Aprieta el «Guardar» de los Datos de Control (el que está en la misma ventana que el formulario)."""
    return page.evaluate(r"""n => {
      let e = [...document.querySelectorAll('input')].find(i => i.name === n && i.getBoundingClientRect().width > 0);
      for (; e; e = e.parentElement) {
        const b = [...e.querySelectorAll('button, .z-button')]
          .filter(b => b.getBoundingClientRect().width > 0 && (b.innerText || '').trim() === 'Guardar');
        if (b.length) { b[b.length - 1].click(); return true; }
      }
      return false; }""", _DENUNCIADO["cuit"])


class NoCaratulo(Exception):
    """SADE rechazó la carátula: el expediente NO se creó (se puede corregir y volver a intentar)."""


def _es_de_esta(page, ex, datos, t):
    """¿Ese expediente es el de esta apertura? Lo dice su carátula, que se mira en solo lectura («Visualizar»): el CUIT
    de la empresa y la descripción «SINDICATO - EMPRESA». Devuelve True, False o None (no se pudo saber)."""
    try:
        page, win = expediente.visualizar(page, ex, t)
        win.locator(".z-tab", has_text="Datos de la Carátula").first.click()
        navegador.pausa(page, 2)
        campos = win.evaluate("""w => [...w.querySelectorAll('input, textarea')].map(e => (e.value || '').trim()).filter(Boolean)""")
    except Exception as e:
        t.anotar(f"SADE: no pude mirar la carátula de {ex} ({str(e)[:120]}).")
        return None
    if not any(re.match(r"[A-Z]{3,6}\d{3,5}[A-Z]?\b", c) for c in campos):     # no cargó el código de trámite
        return None
    if solo_numeros(datos["empresa_cuit"])[2:10] not in campos:
        t.anotar(f"SADE: {ex} es de otra empresa, no es el de esta apertura.")
        return False
    return True if norm(f"{datos['sigla']} - {datos['empresa_nombre']}") in [norm(c) for c in campos] else None


def nuevos_en_buzon(page, t, antes, datos, intentos=4):
    """Expedientes que aparecieron en el Buzón de Tareas. La lista no nombra a la empresa, así que se mira la carátula de
    cada uno. Devuelve (seguros, otros): `seguros` son los de esta apertura; `otros`, los que no se pudo saber (hay que
    preguntar). Los de otra empresa (alguien te pasó uno justo en ese momento) no cuentan."""
    es, otros = {}, []
    for vuelta in range(intentos):
        if vuelta:
            navegador.pausa(page, 3)
        page = abrir_ee(page, t)
        nuevos = [ex for ex in buzon(page) if ex not in antes][:4]             # (los últimos están primeros)
        for ex in nuevos:
            if es.get(ex) is None:
                es[ex] = _es_de_esta(page, ex, datos, t)
        seguros, otros = [ex for ex in nuevos if es[ex]], [ex for ex in nuevos if es[ex] is None]
        if seguros or (otros and vuelta):
            return seguros, otros
    return [], otros
