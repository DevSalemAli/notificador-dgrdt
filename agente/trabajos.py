"""
Cola de trabajos del agente.

Un "trabajo" = una notificación completa (uno o más mails + GEDO + agenda).
Se procesan de a uno, en un hilo aparte, porque el navegador se maneja de a una cosa por vez.

TRABAJO QUE SE TRABA, TRABAJO QUE SE DESCARTA. Ninguno puede estar parado más de 10 minutos (esperando que inicies
sesión, que vuelva un servidor, que contestes algo o que se destrabe el de adelante). Al pasar ese tiempo se descarta:
dice qué quedó hecho y qué falta, y después NO se envía, NO se firma y NO se agenda nada. (El 16/12 un mail trabado a
las 8 salió solo a las 12, cuando ya estaba mandado a mano.)
"""
import base64
import datetime as dt
import hashlib
import json
import os
import re
import threading
import time
import traceback
import uuid

import config
from navegador import Cancelado, Descartado, limite_espera
from rutas import CASOS

_TRABAJOS = {}
_COLA = []                              # los que esperan su turno, en orden de llegada
_HAY = threading.Condition()            # cuida la cola y avisa cuando llega un trabajo
_LOCK = threading.Lock()
_ACTUAL = []                            # el trabajo en curso (y, arriba, la búsqueda que se atiende mientras espera)

DE_OUTLOOK = ("buscar_mails", "hora_mail")                    # búsquedas: usan otra pestaña, se hacen aunque haya otro esperando
RAPIDOS = DE_OUTLOOK + ("traer_re", "datos_sindicato")         # solo leen y tardan poco: pasan adelante
VIEJO_S = 3600          # lo que pediste hace más de esto ya no se empieza a enviar ni a firmar
SILENCIO_S = 480        # sin dar señales todo este tiempo = el navegador se colgó
MINIMO_S = 240          # una pregunta espera por lo menos esto, aunque el trabajo ya haya estado parado antes
PROBAR_S = 20           # cada cuánto se fija si lo que estaba caído volvió


def _ahora():
    return dt.datetime.now().strftime("%H:%M:%S")


def limpiar_nombre(s, maxlen=90):
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", str(s or "")).strip()
    s = re.sub(r"\s+", " ", s)
    return s[:maxlen].rstrip(" .") or "caso"


def _plano(x):
    """Para comparar textos que la IA puede escribir con un punto o un espacio de diferencia."""
    return re.sub(r"[^a-z0-9]", "", str(x or "").lower())


def _clave(datos):
    """Qué pide este trabajo: dos con la misma clave son el mismo caso (no se hace dos veces a la vez)."""
    tipo, caso = datos.get("tipo") or "notificar", datos.get("caso") or {}
    ex = re.search(r"EX\s*-\s*(\d{4})\s*-\s*0*(\d+)", caso.get("expediente") or "", re.I)
    ex = "-".join(ex.groups()) if ex else ""
    if tipo == "datos_sindicato":
        return tipo + " " + _plano(datos.get("sigla"))
    if tipo == "hora_mail":
        return tipo + " " + _plano(datos.get("archivo"))
    if tipo in ("buscar_mails", "traer_re"):
        return f"{tipo} {ex}" if ex else ""
    if tipo == "notificar":
        que = _plano(caso.get("documento_notificado")) or _plano((datos.get("acta_fisica") or {}).get("referencia")) or \
            "|".join(sorted(_plano(n.get("asunto")) for n in datos.get("notificaciones") or [] if n))
        return f"notificar {ex} {que}" if ex and que else ""
    d = datos.get("datos") or {}
    que = _plano(d.get("referencia"))
    if que and d.get("denuncia") and datos.get("archivos"):     # dos denuncias del mismo día pueden llamarse igual: vale la nota
        que += " " + hashlib.sha256("".join(a.get("base64") or "" for a in datos["archivos"]).encode()).hexdigest()[:16]
    return f"{tipo} {_plano(d.get('empresa_nombre'))} {_plano(d.get('sigla'))} {que}" if que else ""


class Trabajo:
    def __init__(self, datos):
        self.id = uuid.uuid4().hex[:10]
        self.creado = dt.datetime.now()
        self.datos = datos
        self.tipo = datos.get("tipo") or "notificar"
        self.expediente = (datos.get("caso") or {}).get("expediente") or ""      # como lo mandó la web (después puede corregirse)
        self.clave = _clave(datos)
        self.estado = "en_cola"
        self.pasos = []
        self.log = []
        self.resultado = {}
        self.error = ""
        self.cancelar = False
        self.descartado = ""            # por qué se descartó (vacío si terminó o si todavía está en marcha)
        self.quedo = ""                 # al descartarse: qué quedó hecho y qué falta
        self.trabado = 0.0              # segundos que lleva parado (propios, o por el que tiene adelante en la cola)
        self.pedido = time.time()       # cuándo lo pediste (o le contestaste algo) por última vez
        self.empezo = False             # ¿ya hizo algo que no se deshace? (enviar, firmar…)
        self.anidado = False            # búsqueda atendida mientras otro trabajo espera
        self.pulso = time.time()        # última vez que dio señales (para detectar un navegador colgado)
        self.vence = None               # cuándo se descarta la espera que está en pantalla
        self.resumen = {}               # datos que van a resumen.json además de los pasos
        self.pregunta = None            # lo que el agente le pregunta al usuario (se ve en la web)
        self.respuesta = None
        self._evento = threading.Event()
        self.latido = None              # aviso a SADE de que seguimos acá, mientras se espera una respuesta
        self.atender = None             # mientras este espera: hacer las búsquedas de Outlook que estén en la cola
        caso = datos.get("caso") or {}
        nombre = "{} {} {} - {}".format(
            self.creado.strftime("%Y-%m-%d %H%M"),
            caso.get("expediente") or {"abrir_expediente": "APERTURA", "datos_sindicato": "SINDICATO",
                                       "hora_mail": "MAIL"}.get(self.tipo, "SIN-EX"),
            caso.get("sigla") or caso.get("sindicato") or "",
            caso.get("empresa") or "",
        )
        self.carpeta = os.path.join(CASOS, limpiar_nombre(nombre, 120))

    def titulo(self):
        """Cómo se nombra este trabajo en la web («SMATA - ACME S.A.»)."""
        caso = self.datos.get("caso") or {}
        partes = " - ".join(x for x in (caso.get("sigla") or caso.get("sindicato") or "", caso.get("empresa") or "") if x)
        return partes or caso.get("expediente") or ""

    # ---------- pasos ----------
    def paso(self, clave, titulo):
        p = {"clave": clave, "titulo": titulo, "estado": "pendiente", "detalle": "", "archivos": []}
        self.pasos.append(p)
        return p

    def set_paso(self, p, estado=None, detalle=None, archivo=None):
        with _LOCK:
            if estado:
                p["estado"] = estado
            if detalle is not None:
                p["detalle"] = detalle
            if archivo:
                p["archivos"].append(archivo)
        if estado in ("ok", "omitido") and p["clave"] != "archivos":
            self.trabado = 0.0          # avanzó: no está trabado
        if detalle:
            self.anotar(f"[{p['titulo']}] {detalle}")

    def anotar(self, msg):
        with _LOCK:
            self.log.append(f"{_ahora()}  {msg}")
            self.pulso = time.time()
        try:
            print(f"[{self.id}] {msg}", flush=True)
        except Exception:
            pass

    # ---------- esperas (ver navegador.Espera) ----------
    def esperando(self, msg):
        """El paso en curso espera algo del usuario (ej. iniciar sesión): se ve con ✋ en la web."""
        self.anotar(msg)
        with _LOCK:
            for p in self.pasos:
                if p["estado"] in ("corriendo", "esperando"):
                    p["estado"] = "esperando"
                    p["detalle"] = msg.replace("✋", "").strip()

    def seguir(self):
        self.vence = None
        with _LOCK:
            for p in self.pasos:
                if p["estado"] == "esperando":
                    p["estado"] = "corriendo"
                    p["detalle"] = ""

    def tocar(self):
        """Hiciste algo en este trabajo (contestar, iniciar sesión): el reloj arranca de nuevo."""
        self.trabado, self.pedido = 0.0, time.time()

    def margen(self):
        """Cuánto más puede estar parado, en segundos."""
        return 45 if self.anidado else max(limite_espera() - self.trabado, MINIMO_S)

    def respiro(self, seg, sistema=""):
        """Se llama en cada vuelta de una espera: ¿lo descartaron? Mientras tanto les corre el reloj a los que quedaron
        atrás en la cola y se atienden las búsquedas en Outlook. Devuelve si estás usando la Ventana remota."""
        self.revisar_cancelacion()
        self.pulso = time.time()
        self.trabado += seg
        _correr_reloj(seg)
        usando = _mirando()
        if self.atender and not usando and sistema != "Outlook":     # (no cambiarte la pestaña si la estás usando)
            self.atender()
            self.revisar_cancelacion()
        return usando

    def preguntar(self, p, texto, campo=None, valor="", botones=None, timeout_s=None, opcional=False, mientras=None):
        """Frena el paso y le pregunta algo al usuario en la web. Devuelve su respuesta (dict con
        'accion' y, si hay campo, su valor; `opcional`: el campo puede quedar vacío). Mientras espera,
        el paso se ve con ✋. Si nadie contesta a tiempo, el trabajo se DESCARTA (nunca sigue de largo).
        `mientras()` se prueba cada 20 segundos: si devuelve True, la pregunta ya no hace falta y vuelve con
        {'accion': 'solo'}."""
        limite = timeout_s or self.margen()
        with _LOCK:
            self.respuesta = None
            self._evento.clear()
            self.pregunta = {"paso": p["clave"], "texto": texto, "campo": campo, "valor": valor, "opcional": opcional,
                             "botones": botones or [{"accion": "seguir", "texto": "Seguir"}]}
            self.vence = time.time() + limite
            p["estado"] = "esperando"
            p["detalle"] = texto
        self.anotar("✋ " + texto)
        van, aviso, proba, solo = 0, time.time() + 240, time.time() + PROBAR_S, False
        try:
            while not self.cancelar and not self._evento.wait(1):
                van += 1
                usando = self.respiro(1)
                self.vence = time.time() + max(0, limite + (300 if usando else 0) - van)
                if van > limite + (300 if usando else 0):
                    raise Descartado(f"nadie contestó en {round(van / 60)} minutos: «{texto[:220]}»")
                if self.latido and time.time() > aviso:    # que SADE no cierre la sesión mientras contestás
                    aviso = time.time() + 240
                    try:
                        self.latido()
                    except Exception:
                        pass
                if mientras and time.time() > proba and not self._evento.is_set():
                    solo = bool(mientras())
                    proba = time.time() + PROBAR_S
                    if solo:
                        break
            self.revisar_cancelacion()
        finally:
            with _LOCK:
                r = dict(self.respuesta or {})
                self.pregunta = self.vence = None
                p["estado"] = "corriendo"
                p["detalle"] = ""
        if solo and not r:
            return {"accion": "solo"}
        self.tocar()
        return r

    def responder(self, datos):
        with _LOCK:
            if not self.pregunta:
                return False
            self.respuesta = dict(datos or {})
        self._evento.set()
        return True

    def revisar_cancelacion(self):
        if self.cancelar:
            raise Descartado(self.descartado) if self.descartado else Cancelado("lo descartaste vos")

    def permiso(self):
        """El último control, justo antes de lo que no se puede deshacer (ver navegador.ultimo_control)."""
        self.revisar_cancelacion()
        if not self.empezo and time.time() - self.pedido > VIEJO_S:
            raise Descartado("pasó más de una hora desde que lo pediste")
        self.empezo = True

    def cerrar(self, motivo):
        """Se descarta: no se hace nada más. Deja dicho qué quedó hecho y qué falta."""
        with _LOCK:
            hecho = [p for p in self.pasos if p["clave"] not in ("archivos", "verificar_ex") and (
                p["estado"] == "ok" or p["estado"] == "omitido" and p["detalle"].startswith("Ya est"))]
            falta = [p for p in self.pasos if p["estado"] in ("pendiente", "corriendo", "esperando", "error")
                     and p["clave"] not in ("archivos", "verificar_ex")]
            for p in self.pasos:
                if p["estado"] in ("corriendo", "esperando"):
                    p["estado"], p["detalle"] = "error", "Descartado: " + motivo
                elif p["estado"] == "pendiente":
                    p["estado"], p["detalle"] = "omitido", "No se hizo"
            if self.tipo in RAPIDOS:
                self.quedo = ""
            elif hecho:
                self.quedo = ("Quedó hecho: " + "; ".join(p["titulo"] + (f" ({p['detalle'][:80]})" if p["detalle"] else "") for p in hecho)
                              + ("." if not falta else ". Falta: " + "; ".join(p["titulo"] for p in falta) + "."))
            else:
                self.quedo = "No se envió ni se firmó nada."
            self.descartado, self.estado = motivo, "cancelado"
            self.pregunta = self.vence = None
        self.anotar(f"🗑️ Descartado: {motivo}. {self.quedo}")

    def to_dict(self):
        with _LOCK:
            return {
                "id": self.id,
                "tipo": self.tipo,
                "titulo": self.titulo(),
                "expediente": self.expediente,
                "estado": self.estado,
                "pasos": json.loads(json.dumps(self.pasos)),
                "log": list(self.log[-200:]),
                "resultado": dict(self.resultado),
                "error": self.error,
                "descartado": self.descartado,
                "quedo": self.quedo,
                "carpeta": self.carpeta,
                "creado": self.creado.isoformat(timespec="seconds"),
                "pregunta": json.loads(json.dumps(self.pregunta)) if self.pregunta else None,
                "vence_s": max(0, int(self.vence - time.time())) if self.vence else None,
                "adelante": _adelante(self) if self.estado == "en_cola" else None,
            }


# ---------------------------------------------------------------------------
def crear(datos):
    """Pone un trabajo en la cola. Si ese mismo caso ya se está haciendo devuelve ese (no se hace dos veces a la vez), y si
    todavía esperaba su turno, vale el pedido nuevo."""
    t = Trabajo(datos)
    with _HAY:
        for x in list(_TRABAJOS.values()):
            if t.clave and x.clave == t.clave:
                if x in _COLA:
                    _COLA.remove(x)
                    x.cerrar("lo pediste de nuevo: vale el último")
                elif x.estado == "corriendo" and not x.cancelar:
                    return x
        _TRABAJOS[t.id] = t
        _COLA.append(t)
        _HAY.notify_all()
    return t


def cancelar(t):
    """«Descartar» de la web. El que espera turno sale de la cola en el acto; el que está en marcha corta en el próximo
    control (y siempre antes de enviar, firmar, caratular o agendar)."""
    with _HAY:
        if t in _COLA:
            _COLA.remove(t)
            t.cancelar = True
            t.cerrar("lo descartaste vos")
            return
    if t.estado == "corriendo":
        t.cancelar = True
        t._evento.set()


def _tomar(timeout):
    """El próximo trabajo (primero los rápidos), o None si en ese tiempo no llegó ninguno."""
    with _HAY:
        if not _COLA:
            _HAY.wait(timeout)
        if not _COLA:
            return None
        t = next((x for x in _COLA if x.tipo in RAPIDOS), _COLA[0])
        _COLA.remove(t)
        t.estado = "corriendo"
        return t


def _correr_reloj(seg):
    """El trabajo en curso está parado: a los que esperan detrás les corre el mismo reloj."""
    limite = limite_espera()
    with _HAY:
        for q in list(_COLA):
            q.trabado += seg
            if q.trabado > limite:
                _COLA.remove(q)
                de = next((x.titulo() for x in _ACTUAL if x.tipo not in RAPIDOS), "")
                q.cerrar(f"estuvo {round(q.trabado / 60)} minutos esperando a que se destrabe " + (de or "el trabajo de adelante"))


def _adelante(t):
    """Para el que está en la cola: cuántos tiene adelante y en qué anda el que se está haciendo."""
    cola = [x for x in list(_COLA) if t.tipo not in RAPIDOS or x.tipo in RAPIDOS or x is t]    # (los rápidos pasan antes)
    antes = cola[:cola.index(t)] if t in cola else []
    act = next((x for x in _ACTUAL if x is not t), None)
    paso = next((p for p in (act.pasos if act else []) if p["estado"] in ("corriendo", "esperando")), None)
    return {"cuantos": len(antes) + bool(act), "titulo": act.titulo() if act else "", "id": act.id if act else "",
            "paso": paso["titulo"] if paso else "", "espera": (paso["detalle"] if paso and paso["estado"] == "esperando" else "")[:300]}


_VIEJOS = {}


def obtener(tid):
    """El trabajo, o lo que quedó anotado de él si el agente se reinició en el medio."""
    t = _TRABAJOS.get(tid)
    if t or not re.fullmatch(r"[0-9a-f]{10}", tid or ""):
        return t
    if tid not in _VIEJOS:
        _VIEJOS[tid] = None
        for d in sorted(os.listdir(CASOS), reverse=True)[:60]:
            try:
                with open(os.path.join(CASOS, d, "resumen.json"), encoding="utf-8") as f:
                    r = json.load(f)
            except Exception:
                continue
            if r.get("id") == tid:
                v = Trabajo({"tipo": r.get("tipo"), "caso": r.get("caso") or {}})
                v.id, v.carpeta, v.pasos, v.log = tid, os.path.join(CASOS, d), r.get("pasos") or [], r.get("log") or []
                v.resultado, v.error, v.estado = r.get("resultado") or {}, r.get("error") or "", r.get("estado") or "corriendo"
                v.descartado, v.quedo = r.get("descartado") or "", r.get("quedo") or ""
                if v.estado in ("corriendo", "en_cola"):
                    v.cerrar("el agente se reinició en el medio")
                _VIEJOS[tid] = v
                break
    return _VIEJOS[tid]


def ocupado():
    """¿Hay un trabajo corriendo ahora? (para repartir la CPU con el video de la Ventana remota)"""
    return bool(_ACTUAL)


def listar():
    with _HAY:
        ts = sorted(_TRABAJOS.values(), key=lambda x: x.creado, reverse=True)
    res = []
    for t in ts[:30]:
        paso = next((p for p in t.pasos if p["estado"] in ("corriendo", "esperando")), None)
        res.append({"id": t.id, "estado": t.estado, "tipo": t.tipo, "titulo": t.titulo(), "carpeta": t.carpeta,
                    "expediente": (t.datos.get("caso") or {}).get("expediente") or "",
                    "creado": t.creado.isoformat(timespec="seconds"), "descartado": t.descartado,
                    "paso": paso["titulo"] if paso else "", "pregunta": bool(t.pregunta),
                    "espera": paso["detalle"][:300] if paso and paso["estado"] == "esperando" else ""})
    return res


def _guardar_resumen(t):
    """Lo hecho hasta ahora, en la carpeta del caso. Se guarda después de CADA paso: si el trabajo se descarta (o el
    agente se reinicia), el próximo intento sabe qué no tiene que repetir."""
    if not os.path.isdir(t.carpeta):
        return
    with _LOCK:
        datos = {"id": t.id, "tipo": t.tipo, "estado": t.estado, "error": t.error, "descartado": t.descartado, "quedo": t.quedo,
                 "caso": t.datos.get("caso") or {}, **t.resumen, "pasos": t.pasos, "resultado": t.resultado, "log": t.log}
        texto = json.dumps(datos, ensure_ascii=False, indent=2)
    ruta = os.path.join(t.carpeta, "resumen.json")
    try:
        with open(ruta + ".tmp", "w", encoding="utf-8") as f:
            f.write(texto)
        os.replace(ruta + ".tmp", ruta)
    except OSError as e:
        t.anotar(f"No pude guardar el resumen del caso: {e}")


def _carpeta_libre(t):
    """La carpeta del caso (si en el mismo minuto ya hubo otro intento, una nueva: cada intento guarda lo suyo)."""
    base, n = t.carpeta, 2
    while os.path.exists(os.path.join(t.carpeta, "resumen.json")):
        t.carpeta, n = f"{base} ({n})", n + 1
    os.makedirs(t.carpeta, exist_ok=True)
    t.resultado["carpeta"] = t.carpeta


# ---------------------------------------------------------------------------
def _guardar_archivos(t):
    rutas = {}
    for a in t.datos.get("archivos") or []:
        nombre = limpiar_nombre(a.get("nombre") or "documento.pdf", 150)
        if not nombre.lower().endswith(".pdf"):
            nombre += ".pdf"
        ruta = os.path.join(t.carpeta, nombre)
        with open(ruta, "wb") as f:
            f.write(base64.b64decode(a.get("base64") or ""))
        rutas[a.get("nombre")] = ruta
        rutas[nombre] = ruta
    return rutas


def _resolver_adjuntos(notif, rutas):
    """Devuelve las rutas locales de los PDF que van adjuntos a esta notificación."""
    out = []
    for n in notif.get("adjuntos") or []:
        r = rutas.get(n) or rutas.get(limpiar_nombre(n, 150))
        if not r:
            # por si viene sin .pdf o con otro casing
            for k, v in rutas.items():
                if k and k.lower().replace(".pdf", "") == str(n).lower().replace(".pdf", ""):
                    r = v
                    break
        if r and r not in out:
            out.append(r)
    return out


def _pedir_expediente(t, p, caso, motivo):
    """Le pide al usuario el número de EX correcto. Devuelve el número normalizado,
    o None si elige seguir sin SADE (vincular y pase a mano)."""
    import expediente
    viejo = caso.get("expediente") or ""
    try:
        rep = expediente.partes(viejo)[3]
    except Exception:
        rep = "DGRDT"
    texto = motivo
    while True:
        r = t.preguntar(p, texto, campo="expediente", valor=viejo, botones=[
            {"accion": "seguir", "texto": "Seguir con este número"},
            {"accion": "saltear", "texto": "Seguir sin SADE (lo hago a mano)"}])
        if r.get("accion") == "saltear":
            return None
        try:
            return expediente.normalizar(r.get("expediente"), rep)
        except ValueError as e:
            texto = f"{e} Escribilo de nuevo:"


def _cambiar_expediente(t, caso, notifs, nuevo):
    """Reemplaza el EX equivocado por el correcto en el caso (agenda, SADE) y en lo que falta enviar (mails y TAD)."""
    import expediente
    viejo = caso.get("expediente") or ""
    rx = None
    try:
        rx = expediente.patron(viejo)
    except Exception:
        pass
    caso["expediente"] = nuevo
    if rx:
        for k in ("texto_interno", "ref_gedo"):
            if caso.get(k):
                caso[k] = rx.sub(nuevo, caso[k])
        for n in notifs:
            for k in ("asunto", "cuerpo", "referencia", "mensaje"):
                if n.get(k):
                    n[k] = rx.sub(nuevo, n[k])
    t.resultado["expediente_corregido"] = {"antes": viejo, "ahora": nuevo}
    t.anotar(f"Expediente corregido a mano: {viejo} → {nuevo}")


def _hechos(pasos):
    """Los pasos que ya están hechos: los de ese intento y los que ese intento, a su vez, ya había encontrado hechos."""
    return {p["clave"]: p for p in (pasos or []) if p.get("estado") == "ok"
            or (p.get("estado") == "omitido" and str(p.get("detalle") or "").startswith("Ya estaba"))}


def _trabajo_anterior(t, caso, mails, horas=36):
    """El último intento de este MISMO caso (mismo EX y mismo asunto del mail, mismo documento o los mismos PDF) de las
    últimas horas que dejó algo hecho. Devuelve {'cuando', 'hechos': {clave: paso}, 'firmando'} o None."""
    ex = (caso.get("expediente") or "").strip()
    if not ex or not os.path.isdir(CASOS):
        return None
    # el asunto lo reescribe la IA (puede cambiar un punto o un espacio): se compara sin puntuación,
    # y también vale el mismo documento notificado (la misma PV / el mismo IF del acta)
    asuntos = {_plano(n.get("asunto")) for n in mails if _plano(n.get("asunto"))}
    doc = (caso.get("documento_notificado") or "").strip().upper()
    hu = t.resumen.get("huella") or ""
    limite = time.time() - horas * 3600
    mejor = None
    for d in os.listdir(CASOS):
        ruta = os.path.join(CASOS, d, "resumen.json")
        try:
            mtime = os.path.getmtime(ruta)
            if mtime < limite or os.path.join(CASOS, d) == t.carpeta:
                continue
            with open(ruta, encoding="utf-8") as f:
                r = json.load(f)
        except Exception:
            continue
        c = r.get("caso") or {}
        log = "\n".join(r.get("log") or [])
        if (c.get("expediente") or "").strip() != ex or "MODO PRUEBA" in log:
            continue
        enviados = {_plano(m.group(1)) for m in re.finditer(r"Mail enviado: (.+)", log)}
        mismo = bool(asuntos & enviados) or (bool(doc) and (c.get("documento_notificado") or "").strip().upper() == doc) \
            or (bool(hu) and r.get("huella") == hu)
        if not mismo:
            continue
        hechos, firmando = _hechos(r.get("pasos")), (r.get("resultado") or {}).get("firmando") or ""
        if not firmando and not any(k.startswith(("mail", "gedo", "tad", "acta")) for k in hechos):
            continue
        if not mejor or mtime > mejor["mtime"]:
            mejor = {"mtime": mtime, "hechos": hechos, "firmando": firmando,
                     "cuando": dt.datetime.fromtimestamp(mtime).strftime("%d/%m a las %H:%M")}
    return mejor


def _numero_en(texto):
    """El primer número SADE completo de un texto ('IF-2026-01234567-GCABA-DGRDT') o ""."""
    m = RX_DOC.search(texto or "")
    return f"{m.group(1).upper()}-{m.group(2)}-{m.group(3)}-GCABA-{m.group(4).upper()}" if m else ""


def _usar_lo_hecho(tipo, i, p, previo, estado_mail, estado_tad, finales, t):
    """Paso que ya se hizo en el trabajo anterior: no se repite, pero se usan sus resultados."""
    archivos = [a for a in (previo.get("archivos") or []) if a and os.path.isfile(a)]
    detalle = re.sub(r"^(Ya estaba hecho: )+", "", previo.get("detalle") or "")
    if tipo in ("mail", "buscar"):
        estado_mail.setdefault(i, {})["enviado"] = True
    elif tipo == "pdf" and archivos:
        estado_mail.setdefault(i, {})["pdf"] = archivos[0]
    elif tipo in ("gedo", "tad"):
        num = _numero_en(detalle)
        if num:
            dest = estado_mail.setdefault(i, {}) if tipo == "gedo" else estado_tad.setdefault(i, {})
            dest["numero"] = num
            if archivos:
                dest["pdf"] = archivos[0]
                finales.append(archivos[0])
    t.set_paso(p, "omitido", "Ya estaba hecho: " + detalle[:200])
    for a in archivos:
        if a not in p["archivos"]:
            p["archivos"].append(a)


def _captura(pw_estado, t, p):
    """Captura de pantalla de la última pestaña usada, adjunta al paso (para diagnosticar)."""
    try:
        pg = pw_estado.get("ultima")
        if pg and not pg.is_closed():
            shot = os.path.join(t.carpeta, f"error_{p['clave']}.png")
            pg.screenshot(path=shot, full_page=False)
            if shot not in p["archivos"]:
                p["archivos"].append(shot)
    except Exception:
        pass


def _poner_numero(caso, notifs, numero):
    """Con el acta ya firmada en GEDO, completa su número donde la web dejó «IF-…» (mails, TAD, GEDO y Word)."""
    caso["documento_notificado"] = numero
    for k in ("texto_interno", "ref_gedo"):
        caso[k] = (caso.get(k) or "").replace("IF-…", numero)
    for n in notifs:
        for k in ("asunto", "cuerpo", "mensaje", "documentos_a_vincular"):
            if n.get(k):
                n[k] = n[k].replace("IF-…", numero)


def _ya_mandado(t, p, page, n, caso, cfg, menos=()):
    """¿Esta notificación ya salió? (por ejemplo, la mandaste a mano mientras el agente estaba ocupado). La busca en los
    enviados y, si está, pregunta. Devuelve los datos del mail que ya salió, o None si hay que mandarlo."""
    import outlook
    if not re.search(r"EX-\d{4}-\d{5,9}", caso.get("expediente") or "", re.I):
        return None
    try:
        m = outlook.ya_enviado(page, n, caso["expediente"], caso.get("documento_notificado") or "", cfg, t, menos)
    except Exception as e:
        t.anotar(f"No pude revisar si ya estaba enviado ({str(e)[:160]}): sigo.")
        return None
    if not m:
        return None
    r = t.preguntar(p, f"Ojo: esta notificación ya se mandó ({m['cuando'] or 'está en los enviados'}) a "
                       f"{', '.join(m['para'])[:300] or 'sus destinatarios'}. Todavía no mandé nada. ¿Qué hago?", botones=[
        {"accion": "usar", "texto": "✅ Usar ese mail y seguir"},
        {"accion": "enviar", "texto": "📧 Mandarlo de nuevo"},
        {"accion": "cancelar", "texto": "Descartar"}])
    if r.get("accion") == "cancelar":
        t.cancelar = True
        raise Cancelado("ya estaba notificado")
    return m if r.get("accion") == "usar" else None


def _con_pendientes(caso, pendientes):
    """El renglón del Word dice la verdad: lo que no se llegó a hacer va al final, en rojo, en vez de «VINCULADO.»."""
    texto = re.sub(r"\s*\bVINCULAD[OA]S?\b\.?", "", caso.get("texto_interno") or "").rstrip()
    if not pendientes or not texto:
        return caso
    return dict(caso, texto_interno=texto + " {{PENDIENTE " + " Y ".join(pendientes) + "}}")


def _si_anda_sade(t, p, que_hacer=None, aviso=""):
    """Si GEDO o Expediente Electrónico están caídos lo dice, prueba cada 20 segundos y, si vuelven, sigue solo.
    `que_hacer`: un botón para no esperar ({"accion", "texto"}). Devuelve qué está caído si lo elegiste, o ""."""
    import navegador
    que = navegador.sade_caido()
    if not que:
        return ""
    r = t.preguntar(p, f"Está caído {que}: es el servidor del Gobierno, no tu sesión. Pruebo cada 20 segundos y, si vuelve, "
                       "sigo solo. " + aviso,
                    botones=([que_hacer] if que_hacer else []) + [{"accion": "cancelar", "texto": "🗑️ Descartar"}],
                    mientras=lambda: not navegador.sade_caido())
    if r.get("accion") == "cancelar":
        t.cancelar = True
        raise Cancelado(f"estaba caído {que}")
    if r.get("accion") == "solo":
        t.anotar("SADE volvió a andar: sigo.")
        return ""
    return que


def _ejecutar(t, pw_estado):
    """Corre todos los pasos de un trabajo. pw_estado = dict con la conexión de Playwright."""
    import agenda
    import apertura
    import gedo
    import impresion
    import outlook

    cfg = config.cargar()
    prueba = bool(t.datos.get("prueba")) or bool(cfg.get("modo_prueba"))
    pasos_ok = t.datos.get("pasos") or {}
    caso = t.datos["caso"] = t.datos.get("caso") or {}
    notifs = [n for n in (t.datos.get("notificaciones") or []) if n]
    mails = [n for n in notifs if "TAD" not in str(n.get("via", "")).upper()]
    tads = [n for n in notifs if "TAD" in str(n.get("via", "")).upper()]
    # audiencia física: el acta llega escaneada y primero hay que generarla en GEDO (ACTFO); si ya tiene su número, solo
    # se vincula. {"archivo": el PDF escaneado, "referencia": «ACT. AUD. SIGLA - EMPRESA 16/12/26»}
    acta = t.datos.get("acta_fisica") or None
    generar_acta = bool(acta) and not caso.get("documento_notificado")

    if prueba and not cfg.get("correo_prueba"):
        raise RuntimeError("Modo prueba activo pero falta el 'correo de prueba' en la configuración.")

    # armar la lista de pasos (para que la web los muestre desde el principio)
    p_arch = t.paso("archivos", "Preparar carpeta del caso")
    plan = []
    # Antes de enviar nada: ¿el EX existe en SADE? Si el acta lo trae mal, se corrige acá
    # (en el mail, la agenda y SADE) y la notificación sigue sola.
    hace_tad = bool(tads) and pasos_ok.get("tad", False)
    hace_ee = (bool(mails) and pasos_ok.get("gedo", True) or hace_tad or bool(acta)) and pasos_ok.get("vincular", cfg.get("vincular", True))
    if caso.get("expediente") and not prueba and pasos_ok.get("verificar_ex", hace_ee):
        plan.append(("verificar_ex", 0, t.paso("verificar_ex", "Verificar el expediente en SADE")))
    if generar_acta:
        plan.append(("acta", 0, t.paso("acta", "GEDO: generar el acta (ACTFO)")))
    for i, n in enumerate(mails):
        sufijo = f" ({n.get('para')})" if len(mails) > 1 and n.get("para") else ""
        manda = pasos_ok.get("mail", True)
        # sin «Enviar el mail» pero con su PDF: lo mandaste vos. Se busca en Enviados y se sigue con su PDF, GEDO y vincular
        busca = not manda and pasos_ok.get("pdf_mail", False) and not prueba
        if manda or busca:
            plan.append(("mail" if manda else "buscar", i,
                         t.paso(f"mail{i}", ("Enviar mail" if manda else "Buscar en Enviados el mail que ya mandaste") + sufijo)))
            if pasos_ok.get("pdf_mail", True):
                plan.append(("pdf", i, t.paso(f"pdf{i}", "PDF del mail enviado" + sufijo)))
                if pasos_ok.get("gedo", True):
                    plan.append(("gedo", i, t.paso(f"gedo{i}", "GEDO: Notificación fehaciente" + sufijo)))
    for i, n in enumerate(tads):
        if hace_tad:
            plan.append(("tad", i, t.paso(f"tad{i}", "TAD: notificar a " + (n.get("para") or "la empresa"))))
    if hace_ee:
        plan.append(("vincular", 0, t.paso("vincular", "Expediente: vincular y hacer el pase")))
    if pasos_ok.get("imprimir", cfg.get("imprimir")):
        plan.append(("imprimir", 0, t.paso("imprimir", "Imprimir")))
    url_planilla = cfg.get("agenda_excel_prueba") if prueba else cfg.get("agenda_excel")
    url_word = cfg.get("agenda_word_prueba") if prueba else cfg.get("agenda_word")
    if pasos_ok.get("agenda_excel", True) and url_planilla:
        plan.append(("excel", 0, t.paso("excel", "Agendar en la planilla" + (" (copia de prueba)" if prueba else ""))))
    if pasos_ok.get("agenda_word", True) and url_word:
        plan.append(("word", 0, t.paso("word", "Agendar en el Word de seguimiento" + (" (copia de prueba)" if prueba else ""))))

    # 1) carpeta + PDFs
    t.set_paso(p_arch, "corriendo")
    rutas = _guardar_archivos(t)
    unicas = list(dict.fromkeys(rutas.values()))
    t.resumen["huella"] = apertura.huella(unicas)
    t.set_paso(p_arch, "ok", f"{len(unicas)} PDF guardados en la carpeta del caso")
    if prueba:
        t.anotar(f"⚠️ MODO PRUEBA: los mails van solo a {cfg.get('correo_prueba')}, GEDO se saltea y la agenda va a las copias de prueba.")

    estado_mail = {}   # i -> dict(enviado, pdf, numero: el de la notificación en GEDO)
    estado_tad = {}    # i -> dict(numero, pdf)
    finales = []       # PDFs finales para imprimir
    sin_sade = False   # el usuario eligió seguir sin SADE (vincular y pase a mano)
    caidos = ""        # GEDO/SADE estaba caído y el usuario eligió mandar solo el mail: lo demás queda pendiente
    acta_pdf = ""      # el acta ya firmada en GEDO (lo que se adjunta)
    de_nuevo = False   # el usuario ya dijo que quiere repetir todo, aunque se haya mandado antes

    # ¿Este mismo caso ya se trabajó hace poco (ej. falló GEDO y se repite)? No volver a mandar el mail.
    ya_hecho, firmando = {}, ""
    previo = None if prueba else _trabajo_anterior(t, caso, mails)
    if previo:
        claves = {pp["clave"] for _, _, pp in plan}
        hechos = {k: v for k, v in previo["hechos"].items() if k in claves and k != "verificar_ex"}
        if "PENDIENTE" in (hechos.get("word") or {}).get("detalle", ""):
            del hechos["word"]                    # el renglón está, pero con algo pendiente: hay que completarlo
        # un mail que después no apareció en Enviados (falló su PDF) puede no haber salido: no se da por hecho. Al mandarlo
        # se mira primero en Outlook si salió y, si salió, pregunta (el 17/12 quedó en Borradores y se tomó por enviado)
        for k in [k for k in hechos if k.startswith("mail") and "pdf" + k[4:] in claves and "pdf" + k[4:] not in hechos]:
            del hechos[k]
        # solo si lo ya hecho incluye un ENVÍO o una firma de este mismo trabajo (mail / GEDO / TAD / acta)
        if any(k.startswith(("mail", "gedo", "tad", "acta")) for k in hechos):
            lista = "; ".join(v["titulo"] + (f" ({v['detalle'][:70]})" if v.get("detalle") else "") for v in hechos.values())
            r = t.preguntar(p_arch, f"Este caso ya se trabajó el {previo['cuando']} y quedó hecho: {lista}. "
                                    "¿Sigo solo con lo que faltó? (así no se manda dos veces el mismo mail)", botones=[
                {"accion": "retomar", "texto": "Sí, solo lo que faltó"},
                {"accion": "todo", "texto": "No, hacer todo de nuevo"},
                {"accion": "cancelar", "texto": "Descartar"}])
            if r.get("accion") == "cancelar":
                t.cancelar = True
                raise Cancelado("el caso ya se había trabajado")
            de_nuevo = r.get("accion") == "todo"
            if not de_nuevo:
                ya_hecho = hechos
                t.anotar("Retomo el trabajo anterior: no repito " + ", ".join(hechos))
            t.set_paso(p_arch, "ok")
        if previo["firmando"] and previo["firmando"] not in previo["hechos"] and not de_nuevo:
            firmando = previo["firmando"]        # se apretó «Firmar» (o «Generar») y no quedó anotado el número
    _guardar_resumen(t)

    def por_firmar(p):
        """Se llama justo antes de apretar «Firmar»: desde ahí el documento puede existir aunque algo falle."""
        def f():
            t.resultado["firmando"] = p["clave"]
            _guardar_resumen(t)
        return f

    def numero_de_antes(p, que, donde, tipo):
        """¿El intento anterior se cortó justo al firmar? Se pregunta el número: nunca se hace dos veces."""
        if firmando != p["clave"]:
            return ""
        return _pedir_numero(t, p, f"La vez pasada {que} y no quedó anotado el número. Fijate en {donde}: si salió, escribilo.",
                             "documento", tipo, [{"accion": "seguir", "texto": "Seguir con este número"},
                                                 {"accion": "hacer", "texto": "No salió: hacerlo ahora"}])[1]

    def verificar(p):
        """ANTES de mandar nada: SADE anda, hay sesión, el EX existe y GEDO está listo."""
        nonlocal sin_sade, caidos
        import expediente
        solo_mail = bool(mails) and pasos_ok.get("mail", True) and not generar_acta
        caidos = _si_anda_sade(
            t, p, {"accion": "mail", "texto": "📧 Mandar solo el mail ahora"} if solo_mail else None,
            "Todavía no se envió nada." + (" Si elegís «Mandar solo el mail», lo de GEDO y la vinculación quedan pendientes: "
                                           "cuando vuelva, tocá «Notificar» otra vez y hago solo lo que falta." if solo_mail else ""))
        if caidos:
            return t.set_paso(p, "omitido", f"Sin verificar: está caído {caidos}. Va solo el mail.")
        fase = "sade"
        det = ""
        while True:
            try:
                if fase == "sade":
                    # solo se BUSCA: para saber que existe no hace falta abrirlo ni adquirirlo
                    # (si al final lo tiene otro usuario, el paso de vincular pregunta qué hacer)
                    page = pw_estado["pagina"]("expediente")
                    page, fila = expediente.verificar(page, caso["expediente"], t)
                    estado = " · ".join(x for x in (fila.get("Tarea/Estado") or "",
                                                    ("usuario anterior " + fila["Usuario Anterior"])
                                                    if fila.get("Usuario Anterior") else "") if x)
                    det = f"{caso['expediente']} existe en SADE" + (f" ({estado})" if estado else "")
                    fase = "gedo"
                if pasos_ok.get("gedo", True) or generar_acta:
                    gedo.preparar_sesion(pw_estado["pagina"]("gedo"), t)
                    det += " · GEDO con sesión"
                return t.set_paso(p, "ok", det)
            except expediente.NoExiste:
                nuevo = _pedir_expediente(t, p, caso, f"{caso['expediente']} no existe en SADE "
                                          "(¿está mal escrito en el acta?). Escribí el número correcto:")
                if not nuevo:
                    sin_sade = True
                    return t.set_paso(p, "omitido", "Seguís sin SADE: la vinculación y el pase quedan para hacer a mano.")
                _cambiar_expediente(t, caso, notifs, nuevo)
            except Exception as e:
                no_abre = isinstance(e, expediente.NoSePuedeAbrir)
                if not no_abre:
                    t.anotar(traceback.format_exc()[-1200:])
                    _captura(pw_estado, t, p)
                if fase == "gedo":
                    texto = f"GEDO no está listo ({str(e)[:200]}). Iniciá sesión en la Ventana remota y tocá «Reintentar»."
                    saltear = "Seguir igual"
                elif no_abre:
                    texto = f"{e} Pedí que te lo pasen (o tomalo vos) y tocá «Reintentar»."
                    saltear = "Notificar igual (vinculo y paso a mano)"
                else:
                    texto = f"No pude verificar el expediente en SADE: {str(e)[:220]}. Mirá la Ventana remota y reintentá."
                    saltear = "Notificar igual (vinculo y paso a mano)"
                r = t.preguntar(p, texto + " Todavía no se envió nada.", botones=[
                    {"accion": "reintentar", "texto": "🔄 Reintentar"},
                    {"accion": "saltear", "texto": saltear},
                    {"accion": "cancelar", "texto": "Descartar (no enviar nada)"}])
                if r.get("accion") == "reintentar":
                    continue
                if r.get("accion") != "saltear":
                    t.cancelar = True
                    raise Cancelado("el expediente lo tiene otro usuario o grupo" if no_abre else "SADE no estaba listo")
                if fase == "gedo":
                    return t.set_paso(p, "ok", det + " · GEDO sin verificar")
                sin_sade = True
                return t.set_paso(p, "omitido", ("El expediente lo tiene otro usuario o grupo" if no_abre else "No se pudo verificar en SADE")
                                  + ": la vinculación y el pase quedan para hacer a mano.")

    def hacer_acta(p):
        """Audiencia física: el acta escaneada se sube a GEDO como ACTFO (acta firma ológrafa) y se firma."""
        nonlocal acta_pdf
        pdf = rutas.get(acta.get("archivo")) or rutas.get(limpiar_nombre(acta.get("archivo"), 150)) or (unicas[0] if len(unicas) == 1 else "")
        if not pdf:
            raise RuntimeError("No encuentro el PDF del acta escaneada.")
        ref = (acta.get("referencia") or "").strip()
        if prueba:
            _poner_numero(caso, notifs, "IF-0000-00000000-GCABA-PRUEBA")
            acta_pdf = pdf
            return t.set_paso(p, "omitido", f"Modo prueba: en GEDO no se genera nada (referencia: {ref or '-'})")
        res = {"numero": numero_de_antes(p, "el acta se mandó a firmar", "GEDO (Avisos)", "IF")}
        while not res["numero"]:
            t.revisar_cancelacion()
            try:
                res = gedo.acta_firmada(pw_estado["pagina"]("gedo"), ref, pdf, t.carpeta, cfg, t, al_firmar=por_firmar(p))
            except Exception as e:
                t.anotar(traceback.format_exc()[-1500:])
                _captura(pw_estado, t, p)
                que, n = _pedir_numero(t, p, f"No pude generar el acta en GEDO: {str(e)[:260]} Todavía no se notificó a nadie. Podés "
                                             "reintentar o, si la firmaste vos, escribir su número.", "documento", "IF", [
                    {"accion": "reintentar", "texto": "🔄 Reintentar"},
                    {"accion": "seguir", "texto": "Seguir con este IF"},
                    {"accion": "cancelar", "texto": "Descartar"}])
                if que == "cancelar":
                    t.cancelar = True
                    raise Cancelado("el acta no se generó en GEDO")
                res = {"numero": n}
        t.resultado.pop("firmando", None)
        numero, acta_pdf = res["numero"], res.get("pdf") or ""
        _poner_numero(caso, notifs, numero)
        t.resultado["acta"] = numero
        t.set_paso(p, "ok", numero, archivo=acta_pdf or None)
        _guardar_resumen(t)                       # ya está firmada: que nunca se firme dos veces
        if mails and not acta_pdf:
            try:
                acta_pdf = gedo.descargar_documento(pw_estado["pagina"]("gedo"), numero, t.carpeta, t)
                p["archivos"].append(acta_pdf)
            except Exception as e:
                t.anotar(f"No pude descargar {numero}: {str(e)[:200]}. Adjunto el acta como la subiste.")
                acta_pdf = pdf

    def mandar(p, i):
        n = mails[i]
        if any("IF-…" in (n.get(k) or "") for k in ("asunto", "cuerpo")):
            raise RuntimeError("Falta el número del acta en el mail: no lo mando.")
        adj = _resolver_adjuntos(n, rutas)
        if acta_pdf:                              # el acta firmada en GEDO, no la escaneada
            adj = [acta_pdf]
        else:
            faltan = [a for a in (n.get("adjuntos") or []) if not any(os.path.basename(x).lower() == limpiar_nombre(a, 150).lower() for x in adj)]
            if faltan:
                t.anotar("Aviso: no encontré estos adjuntos entre los PDF subidos: " + ", ".join(faltan))
        page = pw_estado["pagina"]("outlook")
        # (si este trabajo ya mandó otro mail igual a otra de las partes, ese no cuenta como repetido)
        iguales = [m for m in estado_mail.values() if m.get("enviado") and _plano(m.get("asunto")) == _plano(n.get("asunto"))]
        hallado = None if prueba or de_nuevo or any(not m.get("cuando") for m in iguales) else \
            _ya_mandado(t, p, page, n, caso, cfg, {m["cuando"] for m in iguales})
        if hallado:
            estado_mail[i] = {"enviado": True, **hallado}
            return t.set_paso(p, "ok", f"Ya se había mandado ({hallado['cuando'] or 'está en los enviados'}): uso ese, no lo mando de nuevo")
        info = outlook.enviar(page, n, adj, cfg, prueba, t)
        estado_mail[i] = {"enviado": True, **info}
        t.set_paso(p, "ok", "Enviado a " + ", ".join(info.get("para") or []) + (f" · {len(adj)} adjunto/s" if adj else ""))

    def buscar_enviado(p, i):
        """«Enviar el mail» destildado y su PDF tildado: el mail lo mandaste vos. Se busca en Enviados (mismo asunto o
        documento y algún destinatario en común) para seguir con su PDF, GEDO y la vinculación."""
        import navegador
        if not re.search(r"EX-\d{4}-\d{5,9}", caso.get("expediente") or "", re.I):
            raise RuntimeError("Sin el número de expediente no puedo buscar en Enviados el mail que mandaste.")
        page = pw_estado["pagina"]("outlook")
        usados = {m["cuando"] for m in estado_mail.values() if m.get("cuando")}
        m = None
        for vuelta in range(2):                   # recién mandado: Outlook puede tardar un momento en encontrarlo
            m = outlook.ya_enviado(page, mails[i], caso["expediente"], caso.get("documento_notificado") or "", cfg, t, usados)
            if m or vuelta:
                break
            navegador.pausa(page, 15)
        if not m:
            raise RuntimeError(f"No encontré en Enviados el mail de {caso['expediente']} (con el mismo asunto o documento y algún "
                               "destinatario en común). Si lo acabás de mandar, esperá un minuto y tocá «Notificar» de nuevo.")
        estado_mail[i] = {"enviado": True, **m}
        t.set_paso(p, "ok", f"Ya se había mandado ({m['cuando'] or 'está en los enviados'}) a {', '.join(m['para'])[:200]}: uso ese")

    def notificacion_en_gedo(p, i):
        pdf_mail = estado_mail.get(i, {}).get("pdf")
        if not pdf_mail:
            return t.set_paso(p, "omitido", "No hay PDF del mail")
        ref = caso.get("ref_gedo") or ""
        if prueba:
            return t.set_paso(p, "omitido", "Modo prueba: en GEDO no se genera nada (referencia: " + (ref or "-") + ")")
        if caidos:
            return t.set_paso(p, "error", f"Pendiente: estaba caído {caidos}. Cuando vuelva, tocá «Notificar» otra vez y hago solo lo que falta.")
        n = numero_de_antes(p, "la notificación se mandó a firmar", "GEDO (Avisos)", "")
        res = {"numero": n, "pdf": ""} if n else gedo.notificacion_fehaciente(
            pw_estado["pagina"]("gedo"), ref, pdf_mail, t.carpeta, cfg, prueba, t, al_firmar=por_firmar(p))
        t.resultado.pop("firmando", None)
        estado_mail[i].update(res)
        if res.get("pdf"):
            finales.append(res["pdf"])
        t.resultado.setdefault("gedo", []).append(res)
        t.set_paso(p, "ok", (res.get("numero") or "Documento preparado (sin firmar)"), archivo=res.get("pdf") or None)

    def por_tad(p, i):
        n = tads[i]
        if prueba:
            return t.set_paso(p, "omitido", "Modo prueba: no se notifica por TAD (CUIT " + str(n.get("cuit") or "-") + ")")
        if caidos:
            return t.set_paso(p, "error", f"Pendiente: estaba caído {caidos}. Cuando vuelva, tocá «Notificar» otra vez.")
        if not caso.get("expediente"):
            raise RuntimeError("Falta el número de expediente para la referencia de TAD.")
        import tad

        def ok_envio(resumen):
            # antes de «Generar Notificación y enviar»: el formulario queda armado y confirmado en
            # GEDO, a la vista en la Ventana remota (se puede apagar en Ajustes: tad_confirmar)
            if not cfg.get("tad_confirmar", True):
                return True
            r = t.preguntar(p, "La notificación por TAD quedó armada en GEDO (" + resumen + "). Mirala en la "
                               "Ventana remota (destinatario, texto y documentos) y decime si la envío.", botones=[
                {"accion": "enviar", "texto": "📨 Enviar por TAD"},
                {"accion": "saltear", "texto": "No enviar (la termino a mano)"}])
            return r.get("accion") == "enviar"

        de_antes = numero_de_antes(p, "la notificación por TAD se mandó a generar",
                                   "GEDO → Notificaciones Electronicas → Tablero de control", "")
        res = {"numero": de_antes, "cuit": n.get("cuit")} if de_antes else tad.notificar(
            pw_estado["pagina"]("gedo"), n, caso, cfg, t, t.carpeta, confirmar_envio=ok_envio, al_enviar=por_firmar(p))
        t.resultado.pop("firmando", None)
        if res.get("no_enviada"):
            return t.set_paso(p, "omitido", "No se envió: quedó armada en GEDO → Notificaciones Electronicas "
                                            "(podés terminarla a mano desde la Ventana remota)")
        estado_tad[i] = res
        if res.get("pdf"):
            finales.append(res["pdf"])
        t.resultado.setdefault("tad", []).append(res)
        t.set_paso(p, "ok", (res.get("numero") or "Notificación enviada") +
                   f" · CUIT {res.get('cuit') or n.get('cuit')}", archivo=res.get("pdf") or None)

    def vincular(p):
        notifs_gedo = [x.get("numero") for x in estado_mail.values() if x.get("numero")]
        notifs_gedo += [x.get("numero") for x in estado_tad.values() if x.get("numero")]
        numeros = ([caso["documento_notificado"]] if caso.get("documento_notificado") else []) + notifs_gedo
        if prueba:
            return t.set_paso(p, "omitido", "Modo prueba: no se vincula ni se hace el pase (" + (", ".join(numeros) or "-") + ")")
        if caidos:
            return t.set_paso(p, "error", f"Pendiente: estaba caído {caidos}. Cuando vuelva, tocá «Notificar» otra vez y hago solo lo que falta.")
        if not notifs_gedo and (not acta or any(tp in ("gedo", "tad") for tp, _, _ in plan)):      # (en la audiencia física puede no haber a quién)
            return t.set_paso(p, "omitido", "No hay notificación (GEDO o TAD) para vincular")
        if not numeros:
            return t.set_paso(p, "omitido", "El acta no se generó en GEDO: no hay nada para vincular")
        if sin_sade:
            return t.set_paso(p, "omitido", "A mano (elegiste seguir sin SADE): vincular " + ", ".join(numeros))
        if not caso.get("expediente"):
            raise RuntimeError("Falta el número de expediente para vincular.")
        import expediente
        hechos = None
        while True:
            page = pw_estado["pagina"]("expediente")
            try:
                hechos = expediente.vincular_y_pase(page, caso["expediente"], numeros, cfg, t)
                break
            except expediente.NoExiste:
                nuevo = _pedir_expediente(t, p, caso, f"{caso['expediente']} no existe en SADE. "
                                          "Escribí el número correcto para vincular y hacer el pase:")
                if not nuevo:
                    break
                _cambiar_expediente(t, caso, [], nuevo)
            except expediente.NoSePuedeAbrir as e:
                # lo demás ya está hecho: no repetir todo, esperar a que se lo pasen
                r = t.preguntar(p, f"{e} Pedí que te lo pasen y tocá «Reintentar» (lo anterior ya está hecho: "
                                   f"falta vincular {', '.join(numeros)}).", botones=[
                    {"accion": "reintentar", "texto": "🔄 Reintentar"},
                    {"accion": "saltear", "texto": "Lo vinculo a mano"}])
                if r.get("accion") != "reintentar":
                    break
        if hechos is None:
            return t.set_paso(p, "omitido", "A mano: vincular " + ", ".join(numeros))
        t.resultado["vinculados"] = hechos
        t.set_paso(p, "ok", "Vinculados: " + ", ".join(hechos) +
                   f" · pase a {cfg.get('pase_reparticion')} / {cfg.get('pase_sector')}")

    def imprimir(p):
        docs = finales or [x.get("pdf") for x in estado_mail.values() if x.get("pdf")]
        if os.name != "nt":
            return t.set_paso(p, "omitido", "El agente está en la nube: imprimí los PDF desde los links de cada paso")
        if not docs:
            return t.set_paso(p, "omitido", "No hay documentos para imprimir")
        impresion.imprimir(docs, pw_estado, t)
        t.set_paso(p, "ok", f"{len(docs)} documento/s enviados a la impresora")

    def agendar(p, donde):
        envios = [q for tp, _, q in plan if tp in ("mail", "buscar", "tad")]
        if acta and not caso.get("documento_notificado"):
            return t.set_paso(p, "omitido", "No se agendó: el acta no se generó en GEDO")
        if envios and all(q["estado"] == "error" for q in envios):    # no se notificó: todavía no hay nada que agendar
            return t.set_paso(p, "omitido", "No se agendó: no se llegó a notificar")
        if donde == "excel":
            if "docs.google.com" in url_planilla:
                import agenda_google
                det = agenda_google.agendar_planilla(pw_estado["contexto"](), url_planilla, t.datos, estado_mail, t)
            else:
                det = agenda.agendar_excel(url_planilla, t.datos, estado_mail, t)
            return t.set_paso(p, "omitido" if det.startswith("No corresponde") else "ok", det)
        pend = [nombre for clave, nombre in (("gedo", "NOTIF. EN GEDO"), ("tad", "TAD"), ("vincular", "VINCULAR"))
                if any(tp == clave and (q["estado"] == "error" or q["detalle"].startswith("No hay")) for tp, _, q in plan)]
        datos = dict(t.datos, caso=_con_pendientes(caso, pend))
        if "google.com" in url_word:
            import agenda_google
            det = agenda_google.agendar_seguimiento(pw_estado["contexto"](), url_word, datos, estado_mail, t)
        else:
            det = agenda.agendar_word(url_word, datos, estado_mail, t)
        if pend:
            det += " · en rojo: PENDIENTE " + " Y ".join(pend)
        t.set_paso(p, "omitido" if det.startswith("El caso no tiene") else "ok", det)

    for tipo, i, p in plan:
        t.revisar_cancelacion()
        if p["clave"] in ya_hecho:
            if tipo == "acta":
                acta_pdf = next((a for a in ya_hecho["acta"].get("archivos") or [] if os.path.isfile(a)), "")
                _poner_numero(caso, notifs, _numero_en(ya_hecho["acta"].get("detalle")))
            _usar_lo_hecho(tipo, i, p, ya_hecho[p["clave"]], estado_mail, estado_tad, finales, t)
            _guardar_resumen(t)
            continue
        if tipo == "verificar_ex" and "vincular" in ya_hecho:
            # ya se vinculó y se hizo el pase: no volver a abrir (ni adquirir) el expediente
            t.set_paso(p, "omitido", "El expediente ya estaba vinculado y con el pase hecho")
            continue
        t.set_paso(p, "corriendo")
        try:
            if tipo == "verificar_ex":
                verificar(p)
            elif tipo == "acta":
                hacer_acta(p)
            elif tipo == "mail":
                mandar(p, i)
            elif tipo == "buscar":
                buscar_enviado(p, i)
            elif tipo == "pdf":
                if not estado_mail.get(i, {}).get("enviado"):
                    t.set_paso(p, "omitido", "No se envió el mail")
                else:
                    ruta_pdf = outlook.pdf_del_enviado(pw_estado["pagina"]("outlook"), mails[i], estado_mail[i], t.carpeta, prueba, t)
                    estado_mail[i]["pdf"] = ruta_pdf
                    t.set_paso(p, "ok", os.path.basename(ruta_pdf), archivo=ruta_pdf)
            elif tipo == "gedo":
                notificacion_en_gedo(p, i)
            elif tipo == "tad":
                por_tad(p, i)
            elif tipo == "vincular":
                vincular(p)
            elif tipo == "imprimir":
                imprimir(p)
            else:
                agendar(p, tipo)
        except Exception as e:                    # (un «Descartar» no entra acá: corta todo el trabajo)
            t.set_paso(p, "error", str(e)[:400])
            t.anotar(traceback.format_exc()[-1500:])
            _captura(pw_estado, t, p)             # captura de pantalla para diagnosticar
        _guardar_resumen(t)


RX_DOC = re.compile(r"\b([A-Z]{2,6})\s*-\s*(\d{4})\s*-\s*(\d{2,9})(?:\s*-\s*)+GCABA\s*-\s*([A-Z0-9]+)\b", re.I)


def _ejecutar_traer_re(t, pw_estado):
    """ANTES de notificar (botón «📥 Traer el RE» de la web): mira el expediente en SADE (¿se puede
    abrir para vincular?), busca la presentación (RE) que acompaña a la PV, la descarga de GEDO y la
    deja en la carpeta del caso para que la web la sume a los PDF y la vuelva a leer con la IA."""
    import expediente
    import gedo
    caso = t.datos.get("caso") or {}
    ex = (caso.get("expediente") or "").strip()
    if not ex:
        raise RuntimeError("Falta el número de expediente.")
    pedidos = []
    for x in (t.datos.get("documentos") or []):
        m = RX_DOC.search(str(x or ""))
        if m:
            n = f"{m.group(1).upper()}-{m.group(2)}-{m.group(3)}-GCABA-{m.group(4).upper()}"
            if n not in pedidos:
                pedidos.append(n)
    p_ex = t.paso("verificar_ex", "Buscar el expediente en SADE")
    p_re = t.paso("buscar_re", "Buscar la presentación (RE)")
    p_bajar = t.paso("bajar_re", "Descargar de GEDO")
    os.makedirs(t.carpeta, exist_ok=True)
    t.resultado["carpeta"] = t.carpeta

    # 1) el expediente: ¿existe? (solo se busca; se abre únicamente si hay que buscar el RE adentro)
    docs_ex = []
    t.set_paso(p_ex, "corriendo")
    try:
        page = pw_estado["pagina"]("expediente")
        if pedidos:
            page, fila = expediente.verificar(page, ex, t)
            det = f"{ex} existe en SADE" + (f" ({fila['Tarea/Estado']})" if fila.get("Tarea/Estado") else "")
        else:
            page, docs_ex, adq = expediente.verificar_tramitable(page, ex, t)
            t.resultado["documentos_ex"] = docs_ex
            det = f"{ex}: {len(docs_ex)} documento/s" + (
                " · lo tomé del Buzón Grupal («Adquirir»): ahora está en tu Buzón de Tareas" if adq else "")
        t.resultado["asignacion"] = "ok"
        t.set_paso(p_ex, "ok", det)
    except expediente.NoExiste:
        t.set_paso(p_ex, "error", f"{ex} no existe en SADE (¿está mal escrito?)")
        t.resultado["asignacion"] = "no_existe"
    except Exception as e:
        aviso = str(e) if isinstance(e, expediente.NoSePuedeAbrir) else f"No pude abrir el expediente: {str(e)[:200]}"
        t.resultado["asignacion"] = aviso
        t.set_paso(p_ex, "error", aviso)
        if not isinstance(e, expediente.NoSePuedeAbrir):
            t.anotar(traceback.format_exc()[-1200:])
            _captura(pw_estado, t, p_ex)
    t.revisar_cancelacion()

    # 2) qué RE traer: el/los que menciona la PV; si no, el último RE del expediente
    t.set_paso(p_re, "corriendo")
    if not pedidos:
        res = sorted((d for d in docs_ex if d.upper().startswith("RE-")),
                     key=lambda d: int(expediente.partes(d)[2]), reverse=True)
        if res:
            pedidos = res[:1]
            t.set_paso(p_re, "ok", f"La PV no dice el número: tomo el último RE del expediente, {pedidos[0]}")
        else:
            t.set_paso(p_re, "error", "La PV no menciona ningún RE y no encontré uno en el expediente.")
            t.set_paso(p_bajar, "omitido", "No hay nada para descargar")
            return
    else:
        t.set_paso(p_re, "ok", ", ".join(pedidos) + (" (está en el expediente)" if docs_ex and all(
            p in docs_ex for p in pedidos) else ""))

    # 3) descargarlos de GEDO (consulta por número)
    t.set_paso(p_bajar, "corriendo")
    traidos = []
    for num in pedidos[:4]:
        t.revisar_cancelacion()
        try:
            ruta = gedo.descargar_documento(pw_estado["pagina"]("gedo"), num, t.carpeta, t)
            traidos.append({"numero": num, "archivo": ruta})
            p_bajar["archivos"].append(ruta)
        except Exception as e:
            t.anotar(f"No pude descargar {num}: {e}")
            t.anotar(traceback.format_exc()[-1200:])
            _captura(pw_estado, t, p_bajar)
    t.resultado["documentos"] = traidos
    if traidos:
        t.set_paso(p_bajar, "ok", "Descargado: " + ", ".join(x["numero"] for x in traidos))
    else:
        t.set_paso(p_bajar, "error", "No pude descargar " + ", ".join(pedidos) + " (mirá la Ventana remota)")


def _ejecutar_buscar_mails(t, pw_estado):
    """ANTES de notificar (empresa que no compareció, o un email que falta): busca en Outlook los mails
    ya enviados de este expediente y devuelve sus destinatarios, para notificar a todos en un solo mail."""
    import outlook
    cfg = config.cargar()
    ex = ((t.datos.get("caso") or {}).get("expediente") or "").strip()
    if not ex:
        raise RuntimeError("Falta el número de expediente.")
    p = t.paso("buscar_mails", "Buscar en Outlook los mails anteriores del expediente")
    t.set_paso(p, "corriendo")
    mails = outlook.buscar_mails_previos(pw_estado["pagina"]("outlook"), ex, cfg, t)
    emails = list(dict.fromkeys(e for m in mails for e in m["emails"]))
    t.resultado["mails"] = mails
    t.resultado["emails"] = emails
    if mails:
        t.set_paso(p, "ok", f"{len(mails)} mail/s anterior/es · " + (", ".join(emails) or "sin direcciones a la vista"))
    else:
        t.set_paso(p, "ok", "No hay mails anteriores de este expediente en los enviados de " +
                   (cfg.get("remitente") or "relaciones.laborales@"))


def _ejecutar_hora_mail(t, pw_estado):
    """Denuncias de EMOVA: cuándo llegó el mail que trajo ese PDF (para el «Correo 14/12, 19:17 Hs.» del Word) y si alguien ya
    la anotó. Es una ayuda: si no se encuentra, la fecha se escribe a mano."""
    import agenda_google
    import outlook
    cfg = config.cargar()
    p = t.paso("hora_mail", "Buscar en Outlook el mail de la denuncia")
    t.set_paso(p, "corriendo")
    t.resultado["correos"] = []
    horas = [f"{int(m[1])}/{int(m[2])}, {int(m[3]):02d}:{m[4]}" for m in (
        re.search(r"(\d{1,2})/(\d{1,2})/\d{4}\s+(\d{1,2}):(\d{2})", c) for c in
        outlook.cuando_llego(pw_estado["pagina"]("outlook"), str(t.datos.get("archivo") or ""), cfg, t)) if m]
    ya = {}
    try:
        ya = agenda_google.denuncias_anotadas(pw_estado["contexto"](), cfg.get("agenda_word") or "", horas)
    except Exception as e:
        t.anotar(f"No pude mirar en el Word si ya estaba anotada ({str(e)[:160]}).")
    t.resultado["correos"] = [{"cuando": h, "ya": ya.get(h, "")[:200]} for h in horas]
    t.set_paso(p, "ok", "Llegó el " + " · ".join(horas) if horas else "No encontré el mail de ese PDF")


# ---------------------------------------------------------------------------
def _numero_sade(texto, tipo="", reparticion="DGRDT"):
    """Número SADE escrito a mano → 'RE-2026-01234567-GCABA-DGRDT' (o "" si no se entiende o es de otro tipo)."""
    import expediente
    try:
        n = expediente.normalizar(texto, reparticion)
    except ValueError:
        return ""
    return n if not tipo or n.startswith(tipo + "-") else ""


def _pedir_numero(t, p, texto, campo, tipo, botones, valor="", opcional=False, timeout_s=None):
    """Pregunta con un campo para escribir un número SADE. Si elige «seguir», insiste hasta que el número sirva
    (nunca se toma un número mal escrito como si no hubiera ninguno). Devuelve (acción, número)."""
    pregunta = texto
    while True:
        r = t.preguntar(p, pregunta, campo=campo, valor=valor, botones=botones, opcional=opcional, timeout_s=timeout_s)
        if r.get("accion") != "seguir":
            return r.get("accion"), ""
        escrito = (r.get(campo) or "").strip()
        n = _numero_sade(escrito, tipo)
        if n or (opcional and not escrito):
            return "seguir", n
        valor = escrito
        pregunta = f"«{escrito[:40]}» no es un número {tipo or 'SADE'} válido (ej.: {tipo or 'IF'}-2026-01234567-GCABA-DGRDT). " + texto


DESPUES_DE_CARATULAR_S = 1800          # con el expediente ya creado, lo que se pregunta espera más (media hora)


class SinPase(Exception):
    """El usuario prefirió hacer el pase a mano."""


def _ejecutar_abrir_expediente(t, pw_estado):
    """Abre un expediente con la presentación de un sindicato (los datos ya los revisó el usuario en la web):
    GEDO (DOCPJ → RE) → Caratular Externo + Datos de Control (EX) → vincular el RE y pase → agenda.
    Con una denuncia de EMOVA es lo mismo, pero ANEX → IF y pase a Guarda Temporal (ver emova.py)."""
    import agenda_google
    import apertura
    import emova
    import expediente
    import sindicatos
    cfg = config.cargar()
    d = t.datos.get("datos") or {}
    den = bool(d.get("denuncia"))
    doc, la_nota, freno = ("IF", "la denuncia", "denuncia_confirmar") if den else ("RE", "la presentación", "apertura_confirmar")
    pasos = t.datos.get("pasos") or {}
    prueba = bool(t.datos.get("prueba")) or bool(cfg.get("modo_prueba"))
    sigla, empresa = (d.get("sigla") or "").strip(), (d.get("empresa_nombre") or "").strip()
    re_num = _numero_sade(t.datos.get("re"), doc)            # (en las denuncias, el IF)
    ex = _numero_sade(t.datos.get("expediente"), "EX")

    p_arch = t.paso("archivos", f"Preparar {la_nota}")
    p_gedo = t.paso("gedo", f"GEDO: subir y firmar {la_nota} ({'ANEX → IF' if den else doc})")
    p_car = t.paso("caratula", "SADE: caratular el expediente (EX)")
    p_vin = t.paso("vincular", "SADE: tramitar, vincular el IF y pasar a Guarda Temporal" if den else
                   "SADE: tramitar, vincular el RE y hacer el pase")
    # (una página de la web abierta desde antes no manda estos dos: sigue como siempre)
    url_planilla, url_word = cfg.get("agenda_excel") or "", cfg.get("agenda_word") or ""
    p_xls = p_doc = None
    if pasos.get("planilla") and "docs.google.com" in url_planilla:
        p_xls = t.paso("planilla", "Agendar en la planilla" + (" (pestaña DENUNCIAS)" if den else ""))
    if pasos.get("word") and "google.com" in url_word:
        p_doc = t.paso("word", "Agendar en el Word de seguimiento")

    if prueba:
        t.resultado["prueba"] = True
    vinculado = []                                          # se llena al vincular (el pase puede quedar para hacer a mano)

    def publicar():
        t.resultado["re"], t.resultado["ex"] = re_num, ex
        t.resultado["texto"] = emova.renglon(t.datos.get("texto"), ex, re_num, d, p_vin["estado"] != "error" or vinculado) if den else \
            apertura.texto_renglon(t.datos.get("texto"), ex, re_num, sigla, empresa, d.get("motivo"))
        t.resumen.update(caso={"sigla": sigla, "empresa": empresa, "expediente": ex}, datos=d)
        _guardar_resumen(t)

    def frenar(p):
        """La primera vez (apertura_confirmar, denuncia_confirmar) se frena antes de cada paso que no se puede deshacer."""
        textos = {
            "firmar": (la_nota.capitalize() + " quedó lista en GEDO ({}). Mirala en la Ventana remota: ¿la firmo?", "✍️ Firmar"),
            "caratular": ("La carátula quedó completa ({}). Mirala en la Ventana remota: ¿genero el expediente? "
                          "(al apretar «Caratular» SADE lo crea)", "📂 Caratular"),
            "datos_control": ("Los Datos de Control quedaron completos ({}). Miralos en la Ventana remota: ¿los guardo?",
                              "💾 Guardar"),
            "pase": ("El IF ya está vinculado y el pase quedó completo ({}). Miralo en la Ventana remota: ¿lo hago? "
                     "(no se puede deshacer)", "📤 Hacer el pase"),
        }

        def f(paso, resumen):
            if not cfg.get(freno, True):
                return
            texto, boton = textos[paso]
            botones = [{"accion": "seguir", "texto": boton}]
            if paso == "pase":
                botones.append({"accion": "a_mano", "texto": "Lo hago yo"})
            elif paso != "datos_control":                   # ahí el expediente ya existe: no se puede cancelar
                botones.append({"accion": "cancelar", "texto": "Cancelar"})
            # (con el expediente ya creado se espera más: no conviene dejar sus Datos de Control a medias)
            r = t.preguntar(p, texto.format(resumen), botones=botones,
                            timeout_s=DESPUES_DE_CARATULAR_S if paso in ("datos_control", "pase") else None).get("accion")
            if r == "a_mano":                               # lo demás ya está: se sigue con la agenda
                raise SinPase()
            if r == "cancelar":
                t.cancelar = True
                raise Cancelado("lo frenaste antes de " + paso)
        return f

    # 1) la presentación (un solo PDF) y qué se hizo ya con ella
    t.set_paso(p_arch, "corriendo")
    publicar()
    rutas = list(dict.fromkeys(_guardar_archivos(t).values()))
    t.resultado["carpeta"] = t.carpeta
    h, pdf, caratulado, firmando = apertura.clave_registro(rutas, re_num), "", False, False
    if rutas:
        fecha = re.sub(r"\D+", "-", d.get("fecha_presentacion") or "").strip("-")
        pdf = apertura.pdf_unico(rutas, t.carpeta, limpiar_nombre(
            f"{'Denuncia EMOVA' if den else 'Presentacion'} {sigla} {fecha}".strip(), 60) + ".pdf")
    if h:
        previo = {} if prueba else apertura.registro(h)
        # (si la web ya mandó esos mismos números, es la continuación: no hay nada que preguntar)
        if ((previo.get("re") or re_num) != re_num or (previo.get("ex") or ex) != ex
                or (previo.get("firmando") and not (previo.get("re") or re_num))
                or (previo.get("caratulado") and not (previo.get("ex") or ex))
                or (previo.get("vinculado") and pasos.get("vincular", True))):
            hecho = " · ".join(x for x in (previo.get("re") or (
                "se mandó a firmar en GEDO (sin número anotado)" if previo.get("firmando") else ""), previo.get("ex") or (
                "se apretó «Caratular» (sin número anotado)" if previo.get("caratulado") else ""),
                "vinculado y con el pase hecho" if previo.get("vinculado") else "") if x)
            r = t.preguntar(p_arch, f"Con esta misma {la_nota[3:]} ya se trabajó el {previo.get('cuando')}: {hecho}. "
                                    "¿Sigo solo con lo que falta? (así no se crea otro expediente)", botones=[
                {"accion": "retomar", "texto": "Sí, solo lo que falta"},
                {"accion": "todo", "texto": "No, hacer todo de nuevo"},
                {"accion": "cancelar", "texto": "Cancelar"}])
            if r.get("accion") == "cancelar":
                t.cancelar = True
                raise Cancelado(f"esta {la_nota[3:]} ya se había trabajado")
            if r.get("accion") == "retomar":
                re_num, ex = re_num or previo.get("re") or "", ex or previo.get("ex") or ""
                caratulado = bool(previo.get("caratulado")) and not ex
                firmando = bool(previo.get("firmando")) and not re_num
                if previo.get("vinculado"):
                    pasos = dict(pasos, vincular=False)
                publicar()
            else:
                apertura.anotar_registro(h, nuevo=True)
    if not prueba:
        apertura.anotar_registro(h, sigla=sigla, empresa=empresa, **({"re": re_num} if re_num else {}))
        if den:
            emova.guardar(d)                                # son los datos que el usuario acaba de revisar
        elif sigla and apertura.cuit_valido(d.get("sindicato_cuit")):
            # la libreta: son los datos que el usuario acaba de revisar
            sindicatos.guardar(sigla, {"nombre": d.get("sindicato_nombre"), "cuit": d.get("sindicato_cuit"),
                                       "domicilio": d.get("sindicato_domicilio"), "correo": d.get("sindicato_correo"),
                                       "telefono": d.get("sindicato_telefono")}, "revisado en una apertura")
    t.set_paso(p_arch, "ok", os.path.basename(pdf) + (f" ({len(rutas)} PDF unidos)" if len(rutas) > 1 else "")
               if pdf else f"Sin PDF ({la_nota} ya está en GEDO)")

    def falla(p, e):
        t.anotar(traceback.format_exc()[-1500:])
        _captura(pw_estado, t, p)

    if not prueba and (not re_num and pasos.get("gedo", True) or not ex and pasos.get("caratular", True) or pasos.get("vincular", True)):
        _si_anda_sade(t, p_arch, aviso="Todavía no se subió ni se firmó nada." if not re_num else "")
        t.set_paso(p_arch, "ok")

    # 2) GEDO → RE
    if re_num:
        t.set_paso(p_gedo, "omitido", "Ya está en GEDO: " + re_num)
    elif prueba or not pasos.get("gedo", True):
        t.set_paso(p_gedo, "omitido", "Modo prueba: en GEDO no se genera nada" if prueba else "Sin subir a GEDO")
    else:
        t.set_paso(p_gedo, "corriendo")
        if firmando:
            _, re_num = _pedir_numero(t, p_gedo, f"La vez pasada {la_nota} se mandó a firmar y no quedó anotado el "
                                      f"número. Fijate en GEDO (Avisos): si salió el {doc}, escribilo.", "documento", doc, [
                {"accion": "seguir", "texto": f"Seguir con este {doc}"},
                {"accion": "subir", "texto": "No se firmó: subirla de nuevo"}])
        while not re_num:
            t.revisar_cancelacion()
            try:
                re_num = apertura.presentacion(pw_estado["pagina"]("gedo"), d, pdf, t.carpeta, cfg, t, frenar(p_gedo),
                                               al_firmar=lambda: apertura.anotar_registro(h, firmando=True))
            except Exception as e:
                falla(p_gedo, e)
                que, re_num = _pedir_numero(
                    t, p_gedo, f"No pude terminar {la_nota} en GEDO: {str(e)[:260]} Podés reintentar o, si la "
                               f"firmaste vos, escribir el {doc}.", "documento", doc, [
                        {"accion": "reintentar", "texto": "🔄 Reintentar"},
                        {"accion": "seguir", "texto": f"Seguir con este {doc}"},
                        {"accion": "cancelar", "texto": "Cancelar"}])
                if que == "cancelar":
                    t.cancelar = True
                    t.set_paso(p_gedo, "error", str(e)[:300])
                    raise Cancelado(f"{la_nota} no se subió a GEDO")
        apertura.anotar_registro(h, re=re_num, firmando=False)
        t.set_paso(p_gedo, "ok", re_num)
    publicar()

    # 3) Expediente Electrónico → EX
    estado = {"caratulado": caratulado, "antes": {}}

    def al_caratular():
        estado["caratulado"] = True
        apertura.anotar_registro(h, caratulado=True)

    def al_numero(numero):
        t.resultado["ex"] = numero
        hoy = dt.date.today()                               # la fecha de apertura de la planilla, aunque se agende otro día
        apertura.anotar_registro(h, ex=numero, abierto=apertura.registro(h).get("abierto") or f"{hoy.day}/{hoy.month}/{hoy.year}")

    def no_se_creo():
        estado["caratulado"] = False
        apertura.anotar_registro(h, caratulado=False)

    def pedir_ex(motivo):
        """Se apretó «Caratular» pero falta el número (o terminar los Datos de Control a mano). Devuelve el EX, "" si lo
        termina el usuario, o None si no se había creado (y entonces sí se puede caratular de nuevo)."""
        valor = t.resultado.get("ex") or ""
        buscar = estado["antes"] is not None                # ¿se sabe qué había antes en el buzón?
        while True:
            botones = [{"accion": "seguir", "texto": "Ya está: seguir con este expediente"},
                       {"accion": "repetir", "texto": "No se creó: caratular de nuevo"},
                       {"accion": "saltear", "texto": "Lo termino a mano"}]
            if t.resultado.get("ex"):                       # SADE ya dio el número: seguro que existe
                botones.pop(1)
            que, n = _pedir_numero(t, p_car, motivo, "expediente", "EX", botones, valor=valor, opcional=buscar,
                                   timeout_s=DESPUES_DE_CARATULAR_S)
            if que not in ("seguir", "repetir"):
                return ""
            if n:
                return n
            # dejó el campo vacío, o dice que no se creó: se busca en el Buzón de Tareas
            seguros, otros = apertura.nuevos_en_buzon(pw_estado["pagina"]("expediente"), t, estado["antes"], d,
                                                      intentos=1) if buscar else ([], [])
            if len(seguros) == 1:                           # su carátula dice que es el de esta apertura
                t.anotar(f"SADE: {seguros[0]} es el de esta apertura" + (" (sí se había creado)." if que == "repetir" else "."))
                return seguros[0]
            if que == "repetir" and not (seguros or otros):
                return None
            otros = seguros + otros
            valor = otros[0] if otros else ""
            motivo = (("Ojo: en" if que == "repetir" else "En") + " tu Buzón de Tareas apareció " + ", ".join(otros[:4])
                      + ": confirmá cuál es el de esta apertura." if otros else
                      "No encontré el número en tu Buzón de Tareas: escribí el expediente que generó SADE.")
            if que == "repetir":                            # ya se le mostró lo que hay: si insiste, se le cree
                buscar = False

    if ex:
        t.set_paso(p_car, "omitido", "Ya está caratulado: " + ex)
    elif not prueba and not pasos.get("caratular", True):
        t.set_paso(p_car, "omitido", "Sin caratular")
    elif prueba:
        t.set_paso(p_car, "corriendo")
        try:
            apertura.ensayar_caratula(pw_estado["pagina"]("expediente"), d, t)
            t.set_paso(p_car, "ok", "Modo prueba: completé la carátula y la cancelé (no se creó ningún expediente)")
        except Exception as e:
            falla(p_car, e)
            t.set_paso(p_car, "error", str(e)[:400])
    else:
        t.set_paso(p_car, "corriendo")
        if caratulado:
            estado["antes"] = None                          # no se sabe qué había en el buzón: hay que escribirlo
            ex = pedir_ex("La vez pasada se apretó «Caratular» y no quedó anotado el número. Fijate en tu Buzón de "
                          "Tareas de SADE y, si se creó, escribí el expediente:")
            if ex is None:
                no_se_creo()
        while not ex and not estado["caratulado"]:
            t.revisar_cancelacion()
            try:
                page = apertura.abrir_ee(pw_estado["pagina"]("expediente"), t)
                estado["antes"] = apertura.buzon(page)
                ex = apertura.caratular(page, d, t, estado["antes"], confirmar=frenar(p_car),
                                        preguntar=lambda *a: t.preguntar(p_car, *a, timeout_s=DESPUES_DE_CARATULAR_S),
                                        al_caratular=al_caratular, al_numero=al_numero)
            except Exception as e:
                falla(p_car, e)
                if estado["caratulado"] and not isinstance(e, apertura.NoCaratulo):
                    ya = t.resultado.get("ex")
                    ex = pedir_ex((f"SADE ya creó {ya}, pero no pude terminar los Datos de Control" if ya else
                                   "Apreté «Caratular» (el expediente ya puede estar creado) y no pude terminar")
                                  + f": {str(e)[:260]} Miralo en la Ventana remota: si faltan los Datos de Control, completalos "
                                  "y guardalos, y tocá «Ya está» (si no ves el número, dejá el campo vacío y lo busco en tu "
                                  "Buzón de Tareas).")
                    if ex is not None:
                        break
                    no_se_creo()
                    continue
                if estado["caratulado"]:
                    no_se_creo()                            # SADE la rechazó: no se creó nada
                que, ex = _pedir_numero(
                    t, p_car, f"No pude caratular: {str(e)[:300]} Todavía no se creó ningún expediente.", "expediente", "EX", [
                        {"accion": "reintentar", "texto": "🔄 Reintentar"},
                        {"accion": "seguir", "texto": "Lo caratulé yo: seguir con este EX"},
                        {"accion": "saltear", "texto": "Lo termino a mano"}])
                if que not in ("seguir", "reintentar"):
                    break
        if ex:
            al_numero(ex)
            if den:
                emova.guardar(d)
            elif sigla and d.get("sindicato_domicilio"):    # en la libreta queda el domicilio como lo escribe SADE
                sindicatos.guardar(sigla, {"domicilio": d["sindicato_domicilio"]}, ex)
            t.set_paso(p_car, "ok", ex)
        else:
            con_re = f" con {re_num}" if re_num else ""      # no quedó hecho: no se puede dar por terminado
            t.set_paso(p_car, "error", (
                f"A mano: el expediente ya se creó. Completá sus Datos de Control y vinculale {re_num or 'el ' + doc} (o volvé a "
                "tocar el botón de la web con su número y lo sigo yo)") if estado["caratulado"] else
                "A mano: caratular el expediente" + con_re)
    publicar()

    # 4) tramitar + vincular el RE + pase de siempre
    if prueba or not pasos.get("vincular", True):
        t.set_paso(p_vin, "omitido", "Modo prueba: no se vincula ni se hace el pase" if prueba else
                   "Ya estaba hecho" if ex and re_num and h and apertura.registro(h).get("vinculado") else "Sin vincular")
    elif not (ex and re_num):
        t.set_paso(p_vin, "omitido", "Falta " + (f"el {doc}" if ex else "el expediente") + " para vincular")
    else:
        t.set_paso(p_vin, "corriendo")
        esperas = 0

        def ya_pasado():
            """Denuncias: si algo falla, primero se mira si el pase no está hecho (a mano, o en un intento anterior)."""
            try:
                return den and expediente.en_guarda_temporal(pw_estado["pagina"]("expediente"), ex, t)
            except Exception as e:
                t.anotar(f"No pude mirar en SADE si {ex} ya está en Guarda Temporal ({str(e)[:160]}).")
                return False

        while True:
            t.revisar_cancelacion()
            try:
                hechos = expediente.vincular_y_pase(pw_estado["pagina"]("expediente"), ex, [re_num], dict(cfg, **emova.PASE) if den else cfg,
                                                    t, confirmar=frenar(p_vin) if den else None, al_vincular=lambda: vinculado.append(re_num))
                apertura.anotar_registro(h, vinculado=True)
                t.resultado["vinculados"] = hechos
                t.set_paso(p_vin, "ok", f"Vinculado {', '.join(hechos)} · pase a " + (
                    emova.PASE["pase_estado"] if den else f"{cfg.get('pase_reparticion')} / {cfg.get('pase_sector')}"))
                break
            except SinPase:
                # (no se toca SADE: la ventana del pase quedó abierta y completa para que lo hagas vos)
                t.set_paso(p_vin, "error", f"A mano: el pase a Guarda Temporal de {ex} ({re_num} ya está vinculado). Cuando lo "
                                           "hagas, tocá «Seguir con lo que falta» y completo el Word")
                break
            except Exception as e:
                if isinstance(e, expediente.NoExiste) and estado["caratulado"] and esperas < 3:
                    esperas += 1                            # recién creado: SADE tarda un momento en encontrarlo
                    t.anotar(f"SADE todavía no encuentra {ex} (recién creado): espero y vuelvo a buscar.")
                    time.sleep(10)
                    continue
                falla(p_vin, e)
                if ya_pasado():
                    vinculado.append(re_num)
                    apertura.anotar_registro(h, vinculado=True)
                    t.set_paso(p_vin, "ok", f"{ex} ya está en Guarda Temporal")
                    break
                r = t.preguntar(p_vin, f"No pude vincular o hacer el pase de {ex}: {str(e)[:260]}", botones=[
                    {"accion": "reintentar", "texto": "🔄 Reintentar"},
                    {"accion": "saltear", "texto": "Lo termino a mano"}])
                if r.get("accion") != "reintentar":
                    t.set_paso(p_vin, "error", f"A mano: vincular {re_num} en {ex} y hacer el pase" + (" a Guarda Temporal" if den else ""))
                    break
        publicar()

    # 5) la agenda: fila nueva en la planilla y renglón en el Word (si ya estaban, no los repite). El expediente ya
    # existe: se anota aunque la vinculación haya quedado para hacer a mano.
    def en_planilla():
        fila = {"expediente": ex, "presentacion": re_num, "sigla": sigla, "empresa": empresa,
                "motivo": d.get("motivo_planilla"), "fecha_presentacion": d.get("fecha_presentacion")}
        agendar = agenda_google.agendar_denuncia if den else agenda_google.agendar_apertura
        return agendar(pw_estado["contexto"](), url_planilla, fila, t, apertura.registro(h).get("abierto") or "")

    def en_word():
        return agenda_google.agendar_apertura_word(pw_estado["contexto"](), url_word, t.resultado["texto"], {"empresa": empresa}, t,
                                                   marcado=emova.marcar(t.resultado["texto"]) if den else None)

    for p, agendar in ((p_xls, en_planilla), (p_doc, en_word)):
        if p is None:
            continue
        t.revisar_cancelacion()
        if prueba or not (ex and re_num):
            t.set_paso(p, "omitido", "Modo prueba: no se agenda" if prueba else
                       "Falta " + (f"el {doc}" if ex else "el expediente") + " para agendar")
            continue
        t.set_paso(p, "corriendo")
        try:
            t.set_paso(p, "ok", agendar())
        except Exception as e:
            falla(p, e)
            t.set_paso(p, "error", str(e)[:400])

    if not prueba and cfg.get(freno, True) and all(p["estado"] == "ok" for p in (p_gedo, p_car, p_vin)):
        config.guardar({freno: False})
        t.anotar(f"Primera {'denuncia' if den else 'apertura'} completa: desde ahora va de corrido, sin frenar (se puede cambiar en "
                 "⚙️ Ajustes).")


def _ejecutar_datos_sindicato(t, pw_estado):
    """Completa la libreta: busca el último expediente del sindicato en la planilla y lee su carátula en SADE
    (solo lectura)."""
    import sindicatos
    cfg = config.cargar()
    sigla = (t.datos.get("sigla") or "").strip()
    p = t.paso("sindicato", f"Buscar los datos de {sigla} en sus expedientes anteriores")
    t.set_paso(p, "corriendo")
    os.makedirs(t.carpeta, exist_ok=True)
    filas = sindicatos.leer_planilla(pw_estado["contexto"](), cfg.get("agenda_excel"))
    exs = sindicatos.expedientes_de(filas, sigla)
    if not exs:
        t.set_paso(p, "error", f"No hay expedientes de {sigla} en la planilla: completá los datos a mano (quedan guardados para la próxima)")
        return
    _, d = sindicatos.traer_de_sade(pw_estado["pagina"]("expediente"), sigla, exs, t.carpeta, t)
    if not d:
        t.set_paso(p, "error", f"No encontré los datos de {sigla} en {', '.join(exs)}: completalos a mano (quedan guardados para la próxima)")
        return
    origen = d.pop("origen", "")
    t.resultado["sindicato"] = sindicatos.guardar(sigla, d, origen)
    t.set_paso(p, "ok", f"{sigla}: datos tomados de la carátula de {origen}")


def iniciar_trabajador():
    hilo = threading.Thread(target=_bucle, name="trabajador", daemon=True)
    hilo.start()
    threading.Thread(target=_vigilar, name="vigilante", daemon=True).start()
    return hilo


def _mirando():
    """¿Hay alguien usando la Ventana remota?"""
    try:
        import escritorio
        import vista
        return bool(escritorio._MIRONES) or time.time() < vista._ESTADO["hasta"]
    except Exception:
        return False


_EJECUTORES = {"notificar": _ejecutar, "traer_re": _ejecutar_traer_re, "buscar_mails": _ejecutar_buscar_mails,
               "hora_mail": _ejecutar_hora_mail, "abrir_expediente": _ejecutar_abrir_expediente,
               "datos_sindicato": _ejecutar_datos_sindicato}


def _correr(t, estado):
    """Hace un trabajo de punta a punta y deja anotado cómo terminó."""
    import gedo
    t.estado, t.pulso = "corriendo", time.time()
    t.latido = lambda: estado.get("ctx") and gedo.mantener_sesion(estado["ctx"])
    if not t.anidado:
        t.atender = lambda: _atender_busquedas(t, estado)
    _ACTUAL.append(t)
    try:
        if t.tipo not in DE_OUTLOOK:
            _carpeta_libre(t)
        _EJECUTORES.get(t.tipo, _ejecutar)(t, estado)
        t.estado = "con_errores" if any(p["estado"] == "error" for p in t.pasos) else "ok"
    except Cancelado as e:
        t.cerrar(str(e) or "lo descartaste vos")
    except Exception as e:
        t.error = str(e)
        t.anotar("ERROR: " + traceback.format_exc()[-2000:])
        for p in t.pasos:                       # que ningún paso quede «trabajando» para siempre
            if p["estado"] in ("corriendo", "esperando"):
                p["estado"] = "error"
        t.estado = "error"
    finally:
        _ACTUAL.remove(t)
        t.latido = t.atender = None
        t.datos.pop("archivos", None)           # los PDF ya están en la carpeta del caso: que no ocupen memoria
        _guardar_resumen(t)


def _atender_busquedas(t, estado):
    """Mientras un trabajo espera algo de SADE o tuyo, hace las búsquedas en Outlook que estén en la cola (usan otra
    pestaña) y deja adelante la que estaba: buscar un mail no queda nunca atrás de otra cosa trabada."""
    with _HAY:
        q = next((x for x in _COLA if x.tipo in DE_OUTLOOK), None)
        if not q:
            return
        _COLA.remove(q)
        q.estado, q.anidado = "corriendo", True
    previa = estado.get("ultima")
    try:
        _correr(q, estado)
    finally:
        estado["ultima"], t.pulso = previa, time.time()
        try:
            if previa and not previa.is_closed():
                previa.bring_to_front()
        except Exception:
            pass


def _vigilar():
    """Último recurso: si el navegador se cuelga, el trabajo deja de dar señales y no hay espera que lo corte. A los 8
    minutos se descarta y, en la nube, el agente se reinicia solo (el navegador y las sesiones quedan abiertos)."""
    while True:
        time.sleep(20)
        t = _ACTUAL[-1] if _ACTUAL else None
        if not t or time.time() - t.pulso < SILENCIO_S:
            continue
        with _HAY:
            cola = list(_COLA)
            _COLA.clear()
        for x in list(_ACTUAL) + cola:
            x.descartado, x.cancelar = "el navegador dejó de responder", True
            x.cerrar(x.descartado)
            _guardar_resumen(x)
        if os.name == "posix":
            print("El navegador no responde: reinicio el agente.", flush=True)
            os._exit(75)


def _bucle():
    from playwright.sync_api import sync_playwright
    import agenda_google
    import gedo
    import navegador

    estado = {"pw": None, "browser": None, "ctx": None, "ultima": None}

    def asegurar():
        import outlook
        if estado["pw"] is None:
            estado["pw"] = sync_playwright().start()
        b = estado.get("browser")
        if b is None or not b.is_connected():
            estado["browser"], estado["ctx"] = navegador.conectar(estado["pw"])
            outlook.preparar(estado["ctx"])   # intercepta la impresión de Outlook (para el PDF)
        return estado["ctx"]

    def pagina(cual):
        ctx = asegurar()
        pg = navegador.pestania(ctx, cual)
        estado["ultima"] = pg
        return pg

    estado["pagina"] = pagina
    estado["contexto"] = asegurar

    def soltar():
        """Se desconecta del Chrome (sin cerrarlo) para no quedar 'enganchado' mientras inicias sesión."""
        try:
            if estado.get("browser"):
                estado["browser"].close()
        except Exception:
            pass
        estado["browser"] = None

    def login_en_curso():
        import urllib.request
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{navegador.PUERTO_CDP}/json/list", timeout=2) as r:
                tabs = json.loads(r.read().decode("utf-8"))
            return any(re.search(r"identidad-gcaba|cas-pr|cas\.buenosaires|accounts\.google|login\.microsoftonline|login\.live",
                                 x.get("url", "")) for x in tabs if x.get("type") == "page")
        except Exception:
            return True

    def descanso():
        """Cada 4 minutos sin trabajo: mantener viva la sesión de SADE (desde la pestaña abierta)."""
        if not navegador.chrome_activo():
            return
        solo = os.name == "posix" and not _mirando()        # en la nube y sin nadie usando la Ventana remota
        if login_en_curso() and not solo:                   # puede que estés iniciando sesión
            return
        ctx = asegurar()
        if solo:                                            # (un login que quedó abierto no corta la sesión de la otra)
            navegador.ordenar_sade(ctx)
        for pg in navegador.pestanias_sade(ctx):
            if navegador.caido(pg):                         # había quedado en el «503»: se vuelve a probar
                navegador.ir(pg, navegador.URL_GEDO)
        gedo.mantener_sesion(ctx)
        if solo:                                            # en la nube: que no quede la memoria ocupada
            agenda_google.cerrar_pestanias(ctx, config.cargar())

    while True:
        t = _tomar(240)
        try:
            if t:
                _correr(t, estado)
            else:
                descanso()
        except Exception:
            if t:
                traceback.print_exc()
        except BaseException:                  # que nada mate a este hilo: sin él no anda ningún trabajo
            traceback.print_exc()
        soltar()
