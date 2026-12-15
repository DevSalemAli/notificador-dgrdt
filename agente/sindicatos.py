"""
Libreta de sindicatos: CUIT, denominación, domicilio, correo y teléfono de cada sindicato, para no tener que
buscarlos en cada apertura (los piden los «Datos de Control» de SADE).

- Se guarda en BASE/sindicatos.json: queda SOLO en la máquina del agente (nunca en el código).
- Se llena sola: cada apertura guarda los datos que se usaron y, si falta un sindicato, se busca su último
  expediente en la planilla, se abre en SADE en solo lectura («Visualizar») y se leen los datos de su carátula
  (documento «Formulario Conciliaciones Laborales Colectivas»).
"""
import datetime as dt
import json
import os
import re
import threading
import unicodedata

from rutas import BASE

ARCHIVO = os.path.join(BASE, "sindicatos.json")
CAMPOS = ("nombre", "cuit", "domicilio", "correo", "telefono")
_LOCK = threading.Lock()


def clave(sigla):
    """«U.O.M.R.A.» y «uomra» son el mismo sindicato."""
    s = unicodedata.normalize("NFD", str(sigla or "")).encode("ascii", "ignore").decode().upper()
    return re.sub(r"[^A-Z0-9]", "", s)


def listar():
    try:
        with open(ARCHIVO, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def buscar(sigla):
    return listar().get(clave(sigla)) or {}


def _escribir(libreta):
    tmp = ARCHIVO + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(libreta, f, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(tmp, ARCHIVO)


def guardar(sigla, datos, origen=""):
    """Agrega o actualiza un sindicato. Un dato vacío no pisa al que ya estaba."""
    k = clave(sigla)
    if not k:
        return {}
    with _LOCK:
        libreta = listar()
        s = dict(libreta.get(k) or {})
        s["sigla"] = str(sigla).strip().upper()
        for c in CAMPOS:
            v = re.sub(r"\s+", " ", str((datos or {}).get(c) or "")).strip()[:250]
            if c == "cuit":
                v = re.sub(r"\D", "", v)
            if v:
                s[c] = v
        s["origen"] = str(origen or s.get("origen") or "")[:120]
        s["actualizado"] = dt.datetime.now().strftime("%d/%m/%Y")
        libreta[k] = s
        _escribir(libreta)
    return s


def borrar(sigla):
    with _LOCK:
        libreta = listar()
        hubo = libreta.pop(clave(sigla), None) is not None
        if hubo:
            _escribir(libreta)
    return hubo


# ------------------------------------------------------------------ la carátula («Carátula Variable» en PDF)
_RX_SECCION = re.compile(r"^[ \t]*(Solici\w{0,2}nte|Denunciado|Denunciante|Descripci[oó]n)[ \t]*$", re.I | re.M)
_ETIQUETAS = (("cuit", r"CUIT"), ("nombre", r"Denominaci[oó]n"), ("", r"Domicilio en CABA"), ("domicilio", r"Calle y altura"),
              ("barrio", r"Barrio"), ("comuna", r"Comuna"), ("seccion", r"Secci[oó]n"), ("manzana", r"Manzana"),
              ("parcela", r"Parcela"), ("correo", r"Correo electr[oó]nico"), ("telefono", r"Tel[eé]fono"),
              ("descripcion", r"Descripci[oó]n sobre la denuncia"))
_RX_ETIQUETA = re.compile(r"^[ \t]*(?:" + "|".join(f"({r})" for _, r in _ETIQUETAS) + r")[ \t]*:?[ \t]*", re.I | re.M)


def leer_caratula(texto):
    """Texto del PDF → {'solicitante': {...}, 'denunciado': {...}, 'denunciante': {...}, 'descripcion': '…'}."""
    texto = (texto or "").replace("\r", "")
    cortes = list(_RX_SECCION.finditer(texto))
    out = {"solicitante": {}, "denunciado": {}, "denunciante": {}, "descripcion": ""}
    for i, c in enumerate(cortes):
        nombre = c.group(1).lower()
        nombre = "solicitante" if nombre.startswith("solici") else "descripcion" if nombre.startswith("descrip") else nombre
        cuerpo = texto[c.end():cortes[i + 1].start() if i + 1 < len(cortes) else len(texto)]
        marcas = list(_RX_ETIQUETA.finditer(cuerpo))
        for j, m in enumerate(marcas):
            campo = _ETIQUETAS[next(k for k, g in enumerate(m.groups()) if g)][0]
            valor = cuerpo[m.end():marcas[j + 1].start() if j + 1 < len(marcas) else len(cuerpo)]
            valor = valor.split("\n\n")[0] if campo != "descripcion" else valor.split("\n")[0]
            valor = re.sub(r"\s+", " ", valor).strip()
            if campo == "descripcion":
                out["descripcion"] = out["descripcion"] or valor
            elif campo and nombre != "descripcion" and valor and not out[nombre].get(campo):
                out[nombre][campo] = re.sub(r"\D", "", valor) if campo == "cuit" else valor
    return out


def datos_de_caratula(pdf):
    """Los datos del sindicato (solicitante) que figuran en el PDF de la carátula."""
    from pypdf import PdfReader
    return leer_caratula("\n".join((p.extract_text() or "") for p in PdfReader(pdf).pages))


def leer_planilla(ctx, url_planilla):
    """Filas de datos de la planilla (una sola lectura: Google corta si se le pide muchas veces seguidas)."""
    import agenda_google as ag
    sid, gid = ag.ids_planilla(url_planilla)
    return [f for f in ag.leer_csv(ctx, sid, gid)[3:] if len(f) > 7] if sid else []


def expedientes_de(filas, sigla, maximo=4):
    """Los últimos expedientes de ese sindicato en la planilla (del más nuevo al más viejo)."""
    import agenda_google as ag
    k, vistos = clave(sigla), []
    for f in filas:
        ex = ag.clave_ex(f[6])
        if ex and clave(f[7]) == k:
            rep = re.search(r"GCABA\s*-\s*([A-Z0-9]+)", f[6], re.I)
            num = f"EX-{ex[0]}-{ex[1].zfill(8)}-GCABA-{(rep.group(1) if rep else 'DGRDT').upper()}"
            if num not in vistos:
                vistos.append(num)
    return sorted(vistos, key=lambda n: (n.split("-")[1], int(n.split("-")[2])), reverse=True)[:maximo]


def siglas_de(filas):
    """Todas las siglas que aparecen en la planilla con algún expediente (de la más usada a la menos)."""
    import agenda_google as ag
    cuenta = {}
    for f in filas:
        if f[7].strip() and ag.clave_ex(f[6]):
            cuenta.setdefault(clave(f[7]), [f[7].strip(), 0])[1] += 1
    return [s for s, _ in sorted(cuenta.values(), key=lambda x: -x[1])]


_RX_EMPRESA = re.compile(r"\bS\.?\s?A\.?\s?(S|U|I\.?C)?\.?\s*$|\bS\.?\s?R\.?\s?L\.?|\bLTDA\b|\bS\.?\s?C\.?\s?A\b|\bS\.?\s?E\.?\s*$|\bU\.?T\.?E\b", re.I)


def _es_del_sindicato(sigla, nombre):
    """¿El solicitante de la carátula es ese sindicato? (a veces el que pide la audiencia es la empresa)"""
    k, n = clave(sigla), clave(nombre)
    if not n:
        return False
    if k and (k in n or n in k):
        return True
    palabras = re.sub(r"[^A-Z ]", " ", unicodedata.normalize("NFD", str(nombre).upper()).encode("ascii", "ignore").decode()).split()
    letras = "".join(p[0] for p in palabras if p not in ("DE", "DEL", "LA", "LAS", "LOS", "EL", "Y", "E", "EN"))
    it = iter(letras)
    if len(k) > 2 and all(c in it for c in k):          # SMATA ⊂ Sindicato de Mecánicos y Afines del Transporte Automotor
        return True
    return not _RX_EMPRESA.search(str(nombre).strip())


def traer_de_sade(page, sigla, expedientes, carpeta, t):
    """Lee la carátula de los últimos expedientes del sindicato hasta juntar todos sus datos.
    Devuelve (pestaña, datos); `datos` queda vacío si ninguna sirve."""
    import apertura
    import expediente
    d = {}
    for ex in expedientes:
        if getattr(t, "revisar_cancelacion", None):
            t.revisar_cancelacion()
        try:
            page, ruta = expediente.bajar_caratula(page, ex, carpeta, t)
        except expediente.NoExiste:
            continue
        if not ruta:
            t.anotar(f"{ex}: no tiene carátula con los datos de las partes.")
            continue
        s = datos_de_caratula(ruta)["solicitante"]
        if not apertura.cuit_valido(s.get("cuit")) or not _es_del_sindicato(sigla, s.get("nombre")):
            t.anotar(f"{ex}: el solicitante no es {sigla} ({s.get('nombre') or 'sin datos'}).")
            continue
        if d and s["cuit"] != d["cuit"]:
            continue                                    # otra seccional con otro CUIT: no mezclar
        for c in CAMPOS:
            if s.get(c):
                d.setdefault(c, s[c])
        d.setdefault("origen", ex)
        if all(d.get(c) for c in CAMPOS):
            break
    return page, d
