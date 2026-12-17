"""
Denuncias de EMOVA (medidas de fuerza en el subte): las aperturas en las que presenta la EMPRESA y no un sindicato.

Se abren igual que las otras (apertura.py), con estas diferencias:
  - GEDO: el PDF va como ANEX (sale un IF-…) y la referencia es la de la denuncia más la fecha de la nota.
  - SADE: la carátula lleva los datos de EMOVA. En los «Datos de Control» EMOVA es solicitante y denunciante, y el
    sindicato es el denunciado (uno solo, aunque la denuncia nombre a dos).
  - El pase es a «Guarda Temporal»: el destino lo pone SADE y NO se puede deshacer.
  - Se agenda en la pestaña «DENUNCIAS <año>» de la planilla y en el Word, con su propio renglón.

Los datos de EMOVA y de los tres sindicatos son siempre los mismos: están en BASE/emova.json, solo en la máquina del
agente (nunca en el código), y se actualizan con lo que se revisa en cada denuncia.
"""
import json
import os
import re
import threading
import unicodedata

from rutas import BASE

ARCHIVO = os.path.join(BASE, "emova.json")
SINDICATOS = ("AGTSYP", "UTA", "ASSRA")
PASE = {"pase_estado": "Guarda Temporal", "pase_motivo": "SE ORDENA LA GUARDA TEMPORAL DE LAS PRESENTES ACTUACIONES"}
_EMPRESA = {"nombre": "empresa_nombre", "cuit": "empresa_cuit", "calle": "empresa_calle", "altura": "empresa_altura",
            "piso": "empresa_piso", "depto": "empresa_depto", "cp": "empresa_cp", "correo": "empresa_email",
            "telefono": "empresa_telefono"}
_SINDICATO = {"nombre": "sindicato_nombre", "cuit": "sindicato_cuit", "domicilio": "sindicato_domicilio"}
_RX_HECHO = re.compile(r"\s*VINCULADO\.?\s*(?:SE\s+REMITI[OÓ]|REMITIDO)\s+A\s+G\.?\s?T\b\.?", re.I)
_RX_PENDIENTE = re.compile(r"\bPENDIENTE\b.*$", re.I)
_PARTE = r"(?:AGTSYP|UTA|ASSRA|PREMETRO)\b"
_RX_IDENTIFICACION = re.compile(rf"^.*?\b{_PARTE}(?:\s*[-/]\s*{_PARTE})*\.?|^(?:APERTURA\s+)?EX-\d{{4}}-\d+[-\s]*GCABA-[A-Z0-9]+\.?", re.I)
_LOCK = threading.Lock()


def datos():
    """{"empresa": {nombre, cuit, calle, altura, cp, correo, telefono}, "sindicatos": {"UTA": {nombre, cuit, domicilio}, …}}"""
    try:
        with open(ARCHIVO, encoding="utf-8") as f:
            d = json.load(f)
        return {"empresa": dict(d.get("empresa") or {}), "sindicatos": dict(d.get("sindicatos") or {})}
    except Exception:
        return {"empresa": {}, "sindicatos": {}}


def guardar(d):
    """Guarda los datos que se revisaron en una denuncia. Un dato vacío no pisa al que ya estaba."""
    limpio = lambda k, v: re.sub(r"\D", "", str(v or "")) if k == "cuit" else re.sub(r"\s+", " ", str(v or "")).strip()[:250]
    with _LOCK:
        todo = datos()
        antes = json.dumps(todo, sort_keys=True)
        todo["empresa"].update({k: limpio(k, d.get(c)) for k, c in _EMPRESA.items() if limpio(k, d.get(c))})
        quien = str(d.get("denunciado") or "").strip().upper()
        if quien in SINDICATOS:
            s = dict(todo["sindicatos"].get(quien) or {})
            s.update({k: limpio(k, d.get(c)) for k, c in _SINDICATO.items() if limpio(k, d.get(c))})
            todo["sindicatos"][quien] = s
        if json.dumps(todo, sort_keys=True) != antes:
            tmp = ARCHIVO + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(todo, f, ensure_ascii=False, indent=1, sort_keys=True)
            os.replace(tmp, ARCHIVO)
    return todo


def revisar(d, pasos):
    """Control de los datos antes de empezar. Devuelve la lista de lo que falta o está mal."""
    import apertura
    mal = []
    falta = lambda clave: not str(d.get(clave) or "").strip()
    subir, caratular = pasos.get("gedo", True), pasos.get("caratular", True)
    if (subir or caratular) and falta("sigla"):
        mal.append("falta elegir el sindicato denunciado")
    if subir and falta("referencia"):
        mal.append("falta la referencia para GEDO")
    if caratular:
        if falta("motivo"):
            mal.append("falta qué se denuncia (la referencia de la nota)")
        if falta("empresa_nombre"):
            mal.append("falta el nombre de EMOVA")
        if not apertura.cuit_valido(d.get("empresa_cuit")):
            mal.append("el CUIT de EMOVA no es válido")
        if falta("empresa_calle") or not str(d.get("empresa_altura") or "").strip().isdigit():
            mal.append("falta la calle o la altura de EMOVA")
        if falta("empresa_email"):
            mal.append("falta el correo de EMOVA (SADE lo pide)")
        if falta("sindicato_nombre"):
            mal.append("falta el nombre del sindicato denunciado")
        if not apertura.cuit_valido(d.get("sindicato_cuit")):
            mal.append("el CUIT del sindicato denunciado no es válido")
        if not apertura._altura(d.get("sindicato_domicilio")):
            mal.append("el domicilio del sindicato tiene que terminar en la altura (ej.: MORENO 1234)")
    return mal


def _sin_acentos(s):
    return unicodedata.normalize("NFD", str(s or "")).encode("ascii", "ignore").decode()


def renglon(a_mano, ex, num, d, hecho=True):
    """El renglón del Word. Lo arma la web (ahí se ve y se puede cambiar); acá se le ponen los números que dio SADE.
    `hecho`: True si se vinculó y se hizo el pase, "vinculado" si falta el pase, False si faltan los dos. Lo que falta no
    puede figurar como hecho: queda pendiente al final."""
    import apertura
    s = re.sub(r"\s+", " ", str(a_mano or "")).strip()
    if not s:
        empresa, que = (d.get("empresa_nombre") or "").strip(), _sin_acentos(d.get("motivo")).upper().strip(" .")
        s = (f"APERTURA EX-… {empresa} - {d.get('sigla') or ''} {que or 'DENUNCIA MEDIDA DE FUERZA'}. "
             "SE GENERÓ IF-…. VINCULADO. REMITIDO A GT")
    if hecho is not True:
        s = re.sub(r"\s+", " ", _RX_PENDIENTE.sub("", _RX_HECHO.sub(" VINCULADO." if hecho else "", s))).strip() + (
            " PENDIENTE REMITIR A GT" if hecho else " PENDIENTE VINCULAR Y REMITIR A GT")
    return apertura.con_numeros(s, ex, num, "IF-…")


def marcar(texto):
    """Formato del Word: «APERTURA EX-… EMOVA - SINDICATOS» en negrita, lo demás normal y lo que quedó pendiente en rojo."""
    s = re.sub(r"\s+", " ", re.sub(r"\*\*|\{\{|\}\}", "", texto or "")).strip()
    m = _RX_IDENTIFICACION.match(s)
    fin = m.end() if m else 0
    cola = _RX_PENDIENTE.search(s, fin)
    corte = cola.start() if cola else len(s)
    return (f"**{s[:fin]}**" if fin else "") + s[fin:corte] + (f"{{{{{s[corte:]}}}}}" if cola else "")
