"""
Cola de trabajos del agente.

Un "trabajo" = una notificación completa (uno o más mails + GEDO + agenda).
Se procesan de a uno, en un hilo aparte, porque el navegador se maneja de a una cosa por vez.
"""
import base64
import datetime as dt
import json
import os
import queue
import re
import threading
import time
import traceback
import uuid

import config
from rutas import CASOS

_TRABAJOS = {}
_COLA = queue.Queue()
_LOCK = threading.Lock()


def _ahora():
    return dt.datetime.now().strftime("%H:%M:%S")


def limpiar_nombre(s, maxlen=90):
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", str(s or "")).strip()
    s = re.sub(r"\s+", " ", s)
    return s[:maxlen].rstrip(" .") or "caso"


class Cancelado(Exception):
    pass


class Trabajo:
    def __init__(self, datos):
        self.id = uuid.uuid4().hex[:10]
        self.creado = dt.datetime.now()
        self.datos = datos
        self.estado = "en_cola"
        self.pasos = []
        self.log = []
        self.resultado = {}
        self.error = ""
        self.cancelar = False
        self.pregunta = None            # lo que el agente le pregunta al usuario (se ve en la web)
        self.respuesta = None
        self._evento = threading.Event()
        self.latido = None              # aviso a SADE de que seguimos acá, mientras se espera una respuesta
        caso = datos.get("caso") or {}
        nombre = "{} {} {} - {}".format(
            self.creado.strftime("%Y-%m-%d %H%M"),
            caso.get("expediente") or {"abrir_expediente": "APERTURA", "datos_sindicato": "SINDICATO"}.get(datos.get("tipo"), "SIN-EX"),
            caso.get("sigla") or caso.get("sindicato") or "",
            caso.get("empresa") or "",
        )
        self.carpeta = os.path.join(CASOS, limpiar_nombre(nombre, 120))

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
        if detalle:
            self.anotar(f"[{p['titulo']}] {detalle}")

    def anotar(self, msg):
        with _LOCK:
            self.log.append(f"{_ahora()}  {msg}")
        try:
            print(f"[{self.id}] {msg}", flush=True)
        except Exception:
            pass

    def esperando(self, msg):
        """El paso en curso espera algo del usuario (ej. iniciar sesión): se ve con ✋ en la web."""
        self.anotar(msg)
        with _LOCK:
            for p in self.pasos:
                if p["estado"] == "corriendo":
                    p["estado"] = "esperando"
                    p["detalle"] = msg.replace("✋", "").strip()

    def seguir(self):
        with _LOCK:
            for p in self.pasos:
                if p["estado"] == "esperando":
                    p["estado"] = "corriendo"
                    p["detalle"] = ""

    def preguntar(self, p, texto, campo=None, valor="", botones=None, timeout_s=3600, opcional=False):
        """Frena el paso y le pregunta algo al usuario en la web. Devuelve su respuesta (dict con
        'accion' y, si hay campo, su valor; `opcional`: el campo puede quedar vacío). Mientras espera,
        el paso se ve con ✋."""
        with _LOCK:
            self.respuesta = None
            self._evento.clear()
            self.pregunta = {"paso": p["clave"], "texto": texto, "campo": campo, "valor": valor, "opcional": opcional,
                             "botones": botones or [{"accion": "seguir", "texto": "Seguir"}]}
            p["estado"] = "esperando"
            p["detalle"] = texto
        self.anotar("✋ " + texto)
        fin, aviso = time.time() + timeout_s, time.time() + 240
        while not self._evento.wait(1):
            if self.cancelar or time.time() > fin:
                break
            if self.latido and time.time() > aviso:        # que SADE no cierre la sesión mientras contestás
                aviso = time.time() + 240
                try:
                    self.latido()
                except Exception:
                    pass
        with _LOCK:
            r = dict(self.respuesta or {})
            self.pregunta = None
            p["estado"] = "corriendo"
            p["detalle"] = ""
        self.revisar_cancelacion()
        if not r:
            raise RuntimeError("Nadie respondió la pregunta a tiempo.")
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
            raise Cancelado("Cancelado por el usuario")

    def to_dict(self):
        with _LOCK:
            return {
                "id": self.id,
                "tipo": self.datos.get("tipo") or "notificar",
                "estado": self.estado,
                "pasos": json.loads(json.dumps(self.pasos)),
                "log": list(self.log[-200:]),
                "resultado": dict(self.resultado),
                "error": self.error,
                "carpeta": self.carpeta,
                "creado": self.creado.isoformat(timespec="seconds"),
                "pregunta": json.loads(json.dumps(self.pregunta)) if self.pregunta else None,
            }


# ---------------------------------------------------------------------------
def crear(datos):
    t = Trabajo(datos)
    with _LOCK:
        _TRABAJOS[t.id] = t
    _COLA.put(t.id)
    return t


def obtener(tid):
    return _TRABAJOS.get(tid)


def ocupado():
    """¿Hay un trabajo corriendo ahora? (para repartir la CPU con el video de la Ventana remota)"""
    return any(t.estado == "corriendo" for t in list(_TRABAJOS.values()))


def listar():
    with _LOCK:
        ts = sorted(_TRABAJOS.values(), key=lambda x: x.creado, reverse=True)
    return [{"id": t.id, "estado": t.estado, "carpeta": t.carpeta, "creado": t.creado.isoformat(timespec="seconds")} for t in ts[:30]]


# ---------------------------------------------------------------------------
def _guardar_archivos(t):
    os.makedirs(t.carpeta, exist_ok=True)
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


def _cambiar_expediente(t, caso, mails, nuevo):
    """Reemplaza el EX equivocado por el correcto en el caso (agenda, SADE) y en los mails que faltan enviar."""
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
        for n in mails:
            for k in ("asunto", "cuerpo"):
                if n.get(k):
                    n[k] = rx.sub(nuevo, n[k])
    t.resultado["expediente_corregido"] = {"antes": viejo, "ahora": nuevo}
    t.anotar(f"Expediente corregido a mano: {viejo} → {nuevo}")


def _trabajo_anterior(caso, mails, tads, horas=36):
    """El último trabajo de este MISMO caso (mismo EX y mismo asunto del mail, o mismo documento si es
    solo TAD) de las últimas horas que dejó algo hecho. Devuelve {'cuando', 'hechos': {clave: paso}} o None."""
    ex = (caso.get("expediente") or "").strip()
    if not ex or not os.path.isdir(CASOS):
        return None
    # el asunto lo reescribe la IA (puede cambiar un punto o un espacio): se compara sin puntuación,
    # y también vale el mismo documento notificado (la misma PV / el mismo IF del acta)
    plano = lambda x: re.sub(r"[^a-z0-9]", "", str(x or "").lower())
    asuntos = {plano(n.get("asunto")) for n in mails if plano(n.get("asunto"))}
    doc = (caso.get("documento_notificado") or "").strip().upper()
    limite = time.time() - horas * 3600
    mejor = None
    for d in os.listdir(CASOS):
        ruta = os.path.join(CASOS, d, "resumen.json")
        try:
            mtime = os.path.getmtime(ruta)
            if mtime < limite:
                continue
            with open(ruta, encoding="utf-8") as f:
                r = json.load(f)
        except Exception:
            continue
        c = r.get("caso") or {}
        log = "\n".join(r.get("log") or [])
        if (c.get("expediente") or "").strip() != ex or "MODO PRUEBA" in log:
            continue
        enviados = {plano(m.group(1)) for m in re.finditer(r"Mail enviado: (.+)", log)}
        mismo = bool(asuntos & enviados) or (bool(doc) and (c.get("documento_notificado") or "").strip().upper() == doc)
        if not mismo:
            continue
        hechos = {p["clave"]: p for p in (r.get("pasos") or []) if p.get("estado") == "ok"}
        if not any(k.startswith(("mail", "gedo", "tad")) for k in hechos):
            continue
        if not mejor or mtime > mejor["mtime"]:
            mejor = {"mtime": mtime, "hechos": hechos,
                     "cuando": dt.datetime.fromtimestamp(mtime).strftime("%d/%m a las %H:%M")}
    return mejor


def _usar_lo_hecho(tipo, i, p, previo, estado_mail, estado_tad, finales, t):
    """Paso que ya se hizo en el trabajo anterior: no se repite, pero se usan sus resultados."""
    archivos = [a for a in (previo.get("archivos") or []) if a and os.path.isfile(a)]
    if tipo == "mail":
        estado_mail.setdefault(i, {})["enviado"] = True
    elif tipo == "pdf" and archivos:
        estado_mail.setdefault(i, {})["pdf"] = archivos[0]
    elif tipo in ("gedo", "tad"):
        m = RX_DOC.search(previo.get("detalle") or "")
        if m:
            num = f"{m.group(1).upper()}-{m.group(2)}-{m.group(3)}-GCABA-{m.group(4).upper()}"
            dest = estado_mail.setdefault(i, {}) if tipo == "gedo" else estado_tad.setdefault(i, {})
            dest["numero"] = num
            if archivos:
                dest["pdf"] = archivos[0]
                finales.append(archivos[0])
    t.set_paso(p, "omitido", "Ya estaba hecho: " + (previo.get("detalle") or "")[:200])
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


def _ejecutar(t, pw_estado):
    """Corre todos los pasos de un trabajo. pw_estado = dict con la conexión de Playwright."""
    import outlook
    import gedo
    import agenda
    import impresion

    cfg = config.cargar()
    prueba = bool(t.datos.get("prueba")) or bool(cfg.get("modo_prueba"))
    pasos_ok = t.datos.get("pasos") or {}
    caso = t.datos.get("caso") or {}
    notifs = [n for n in (t.datos.get("notificaciones") or []) if n]
    mails = [n for n in notifs if "TAD" not in str(n.get("via", "")).upper()]
    tads = [n for n in notifs if "TAD" in str(n.get("via", "")).upper()]

    if prueba and not cfg.get("correo_prueba"):
        raise RuntimeError("Modo prueba activo pero falta el 'correo de prueba' en la configuración.")

    # armar la lista de pasos (para que la web los muestre desde el principio)
    p_arch = t.paso("archivos", "Preparar carpeta del caso")
    plan = []
    # Antes de enviar nada: ¿el EX existe en SADE? Si el acta lo trae mal, se corrige acá
    # (en el mail, la agenda y SADE) y la notificación sigue sola.
    hace_tad = bool(tads) and pasos_ok.get("tad", False)
    hace_ee = (bool(mails) and pasos_ok.get("gedo", True) or hace_tad) and pasos_ok.get("vincular", cfg.get("vincular", True))
    if caso.get("expediente") and not prueba and pasos_ok.get("verificar_ex", hace_ee):
        plan.append(("verificar_ex", 0, t.paso("verificar_ex", "Verificar el expediente en SADE")))
    for i, n in enumerate(mails):
        sufijo = f" ({n.get('para')})" if len(mails) > 1 and n.get("para") else ""
        if pasos_ok.get("mail", True):
            plan.append(("mail", i, t.paso(f"mail{i}", "Enviar mail" + sufijo)))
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
    t.set_paso(p_arch, "ok", f"{len(set(rutas.values()))} PDF guardados en la carpeta del caso")
    t.resultado["carpeta"] = t.carpeta
    if prueba:
        t.anotar(f"⚠️ MODO PRUEBA: los mails van solo a {cfg.get('correo_prueba')}, GEDO se saltea y la agenda va a las copias de prueba.")

    estado_mail = {}   # i -> dict(enviado, pdf, gedo_numero, gedo_pdf)
    estado_tad = {}    # i -> dict(numero, pdf)
    finales = []       # PDFs finales para imprimir
    sin_sade = False   # el usuario eligió seguir sin SADE (vincular y pase a mano)

    # ¿Este mismo caso ya se trabajó hace poco (ej. falló GEDO y se repite)? No volver a mandar el mail.
    ya_hecho = {}
    previo = None if prueba else _trabajo_anterior(caso, mails, tads)
    if previo:
        claves = {pp["clave"] for _, _, pp in plan}
        hechos = {k: v for k, v in previo["hechos"].items() if k in claves and k != "verificar_ex"}
        # solo si lo ya hecho incluye un ENVÍO de este mismo trabajo (mail / GEDO / TAD)
        if any(k.startswith(("mail", "gedo", "tad")) for k in hechos):
            lista = "; ".join(v["titulo"] + (f" ({v['detalle'][:70]})" if v.get("detalle") else "") for v in hechos.values())
            r = t.preguntar(p_arch, f"Este caso ya se trabajó el {previo['cuando']} y quedó hecho: {lista}. "
                                    "¿Sigo solo con lo que faltó? (así no se manda dos veces el mismo mail)", botones=[
                {"accion": "retomar", "texto": "Sí, solo lo que faltó"},
                {"accion": "todo", "texto": "No, hacer todo de nuevo"},
                {"accion": "cancelar", "texto": "Cancelar"}])
            if r.get("accion") == "cancelar":
                t.cancelar = True
                raise Cancelado("Cancelado (el caso ya se había trabajado)")
            if r.get("accion") == "retomar":
                ya_hecho = hechos
                t.anotar("Retomo el trabajo anterior: no repito " + ", ".join(hechos))
            t.set_paso(p_arch, "ok")

    for tipo, i, p in plan:
        t.revisar_cancelacion()
        if p["clave"] in ya_hecho:
            _usar_lo_hecho(tipo, i, p, ya_hecho[p["clave"]], estado_mail, estado_tad, finales, t)
            continue
        if tipo == "verificar_ex" and "vincular" in ya_hecho:
            # ya se vinculó y se hizo el pase: no volver a abrir (ni adquirir) el expediente
            t.set_paso(p, "omitido", "El expediente ya estaba vinculado y con el pase hecho")
            continue
        t.set_paso(p, "corriendo")
        try:
            if tipo == "verificar_ex":
                # ANTES de mandar nada: sesión de SADE, el EX existe y se puede abrir para vincular
                # (si lo tiene otro usuario o grupo, avisar ahora y no después de notificar), y GEDO con sesión.
                import expediente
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
                        if pasos_ok.get("gedo", True):
                            gedo.preparar_sesion(pw_estado["pagina"]("gedo"), t)
                            det += " · GEDO con sesión"
                        t.set_paso(p, "ok", det)
                        break
                    except expediente.NoExiste:
                        nuevo = _pedir_expediente(t, p, caso, f"{caso['expediente']} no existe en SADE "
                                                  "(¿está mal escrito en el acta?). Escribí el número correcto:")
                        if not nuevo:
                            sin_sade = True
                            t.set_paso(p, "omitido", "Seguís sin SADE: la vinculación y el pase quedan para hacer a mano.")
                            break
                        _cambiar_expediente(t, caso, mails, nuevo)
                    except Cancelado:
                        raise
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
                            {"accion": "cancelar", "texto": "Cancelar (no enviar nada)"}])
                        if r.get("accion") == "reintentar":
                            continue
                        if r.get("accion") == "cancelar":
                            t.cancelar = True
                            raise Cancelado("Cancelado antes de enviar" + (": el expediente lo tiene otro usuario o grupo" if no_abre else ""))
                        if fase == "gedo":
                            t.set_paso(p, "ok", det + " · GEDO sin verificar")
                            break
                        sin_sade = True
                        t.set_paso(p, "omitido", ("El expediente lo tiene otro usuario o grupo" if no_abre else "No se pudo verificar en SADE")
                                   + ": la vinculación y el pase quedan para hacer a mano.")
                        break
            elif tipo == "mail":
                n = mails[i]
                adj = _resolver_adjuntos(n, rutas)
                faltan = [a for a in (n.get("adjuntos") or []) if not any(os.path.basename(x).lower() == limpiar_nombre(a, 150).lower() for x in adj)]
                if faltan:
                    t.anotar("Aviso: no encontré estos adjuntos entre los PDF subidos: " + ", ".join(faltan))
                page = pw_estado["pagina"]("outlook")
                info = outlook.enviar(page, n, adj, cfg, prueba, t)
                estado_mail[i] = {"enviado": True, **info}
                t.set_paso(p, "ok", "Enviado a " + ", ".join(info.get("para") or []) + (f" · {len(adj)} adjunto/s" if adj else ""))
            elif tipo == "pdf":
                if not estado_mail.get(i, {}).get("enviado"):
                    t.set_paso(p, "omitido", "No se envió el mail")
                    continue
                n = mails[i]
                page = pw_estado["pagina"]("outlook")
                ruta_pdf = outlook.pdf_del_enviado(page, n, estado_mail[i], t.carpeta, prueba, t)
                estado_mail[i]["pdf"] = ruta_pdf
                t.set_paso(p, "ok", os.path.basename(ruta_pdf), archivo=ruta_pdf)
            elif tipo == "gedo":
                pdf_mail = estado_mail.get(i, {}).get("pdf")
                if not pdf_mail:
                    t.set_paso(p, "omitido", "No hay PDF del mail")
                    continue
                if prueba:
                    t.set_paso(p, "omitido", "Modo prueba: en GEDO no se genera nada (referencia: " + (caso.get("ref_gedo") or "-") + ")")
                    continue
                ref = caso.get("ref_gedo") or ""
                while True:
                    page = pw_estado["pagina"]("gedo")
                    try:
                        res = gedo.notificacion_fehaciente(page, ref, pdf_mail, t.carpeta, cfg, prueba, t)
                        break
                    except RuntimeError as e:
                        if "no inició sesión" not in str(e):
                            raise
                        # la sesión venció en el medio: el mail ya salió, no hay que repetir todo
                        r = t.preguntar(p, "GEDO pide iniciar sesión y nadie lo hizo. Iniciá sesión en la Ventana "
                                           "remota y tocá «Reintentar» (el mail ya se envió).", botones=[
                            {"accion": "reintentar", "texto": "🔄 Reintentar"},
                            {"accion": "saltear", "texto": "La hago a mano en GEDO"}])
                        if r.get("accion") != "reintentar":
                            raise RuntimeError("GEDO sin sesión: la notificación fehaciente queda para hacer a mano.")
                estado_mail[i].update(res)
                if res.get("pdf"):
                    finales.append(res["pdf"])
                t.resultado.setdefault("gedo", []).append(res)
                t.set_paso(p, "ok", (res.get("numero") or "Documento preparado (sin firmar)"), archivo=res.get("pdf"))
            elif tipo == "tad":
                n = tads[i]
                if prueba:
                    t.set_paso(p, "omitido", "Modo prueba: no se notifica por TAD (CUIT " + str(n.get("cuit") or "-") + ")")
                    continue
                if sin_sade and not caso.get("expediente"):
                    raise RuntimeError("Falta el número de expediente para la referencia de TAD.")
                import tad

                def _ok_envio(resumen, p=p):
                    # antes de «Generar Notificación y enviar»: el formulario queda armado y confirmado en
                    # GEDO, a la vista en la Ventana remota (se puede apagar en Ajustes: tad_confirmar)
                    if not cfg.get("tad_confirmar", True):
                        return True
                    r = t.preguntar(p, "La notificación por TAD quedó armada en GEDO (" + resumen + "). Mirala en la "
                                       "Ventana remota (destinatario, texto y documentos) y decime si la envío.", botones=[
                        {"accion": "enviar", "texto": "📨 Enviar por TAD"},
                        {"accion": "saltear", "texto": "No enviar (la termino a mano)"}])
                    return r.get("accion") == "enviar"

                res = tad.notificar(pw_estado["pagina"]("gedo"), n, caso, cfg, t, t.carpeta, confirmar_envio=_ok_envio)
                if res.get("no_enviada"):
                    t.set_paso(p, "omitido", "No se envió: quedó armada en GEDO → Notificaciones Electronicas "
                                             "(podés terminarla a mano desde la Ventana remota)")
                    continue
                estado_tad[i] = res
                if res.get("pdf"):
                    finales.append(res["pdf"])
                t.resultado.setdefault("tad", []).append(res)
                t.set_paso(p, "ok", (res.get("numero") or "Notificación enviada") +
                           f" · CUIT {res.get('cuit') or n.get('cuit')}", archivo=res.get("pdf"))
            elif tipo == "vincular":
                notifs_gedo = [x.get("numero") for x in estado_mail.values() if x.get("numero")]
                notifs_gedo += [x.get("numero") for x in estado_tad.values() if x.get("numero")]
                numeros = ([caso["documento_notificado"]] if caso.get("documento_notificado") else []) + notifs_gedo
                if prueba:
                    t.set_paso(p, "omitido", "Modo prueba: no se vincula ni se hace el pase (" + (", ".join(numeros) or "-") + ")")
                    continue
                if not notifs_gedo:
                    t.set_paso(p, "omitido", "No hay notificación (GEDO o TAD) para vincular")
                    continue
                if sin_sade:
                    t.set_paso(p, "omitido", "A mano (elegiste seguir sin SADE): vincular " + ", ".join(numeros))
                    continue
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
                        # el mail y GEDO ya están hechos: no repetir todo, esperar a que se lo pasen
                        r = t.preguntar(p, f"{e} Pedí que te lo pasen y tocá «Reintentar» (el mail y la "
                                           "notificación en GEDO ya están hechos).", botones=[
                            {"accion": "reintentar", "texto": "🔄 Reintentar"},
                            {"accion": "saltear", "texto": "Lo vinculo a mano"}])
                        if r.get("accion") != "reintentar":
                            break
                if hechos is None:
                    t.set_paso(p, "omitido", "A mano: vincular " + ", ".join(numeros))
                    continue
                t.resultado["vinculados"] = hechos
                t.set_paso(p, "ok", "Vinculados: " + ", ".join(hechos) +
                           f" · pase a {cfg.get('pase_reparticion')} / {cfg.get('pase_sector')}")
            elif tipo == "imprimir":
                docs = finales or [x.get("pdf") for x in estado_mail.values() if x.get("pdf")]
                if os.name != "nt":
                    t.set_paso(p, "omitido", "El agente está en la nube: imprimí los PDF desde los links de cada paso")
                    continue
                if not docs:
                    t.set_paso(p, "omitido", "No hay documentos para imprimir")
                    continue
                impresion.imprimir(docs, pw_estado, t)
                t.set_paso(p, "ok", f"{len(docs)} documento/s enviados a la impresora")
            elif tipo == "excel":
                if "docs.google.com" in url_planilla:
                    import agenda_google
                    det = agenda_google.agendar_planilla(pw_estado["contexto"](), url_planilla, t.datos, estado_mail, t)
                else:
                    det = agenda.agendar_excel(url_planilla, t.datos, estado_mail, t)
                t.set_paso(p, "omitido" if det.startswith("No corresponde") else "ok", det)
            elif tipo == "word":
                if "google.com" in url_word:
                    import agenda_google
                    det = agenda_google.agendar_seguimiento(pw_estado["contexto"](), url_word, t.datos, estado_mail, t)
                else:
                    det = agenda.agendar_word(url_word, t.datos, estado_mail, t)
                t.set_paso(p, "omitido" if det.startswith("El caso no tiene") else "ok", det)
        except Cancelado:
            t.set_paso(p, "error", "Cancelado")
            raise
        except Exception as e:
            t.set_paso(p, "error", str(e)[:400])
            t.anotar(traceback.format_exc()[-1500:])
            _captura(pw_estado, t, p)     # captura de pantalla para diagnosticar
            # si falla el mail, no seguimos con lo que depende de él
            if tipo in ("mail", "pdf"):
                continue
    resumen = os.path.join(t.carpeta, "resumen.json")
    with open(resumen, "w", encoding="utf-8") as f:
        json.dump({"caso": caso, "pasos": t.pasos, "resultado": t.resultado, "log": t.log}, f, ensure_ascii=False, indent=2)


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


# ---------------------------------------------------------------------------
def _numero_sade(texto, tipo="", reparticion="DGRDT"):
    """Número SADE escrito a mano → 'RE-2026-01234567-GCABA-DGRDT' (o "" si no se entiende o es de otro tipo)."""
    import expediente
    try:
        n = expediente.normalizar(texto, reparticion)
    except ValueError:
        return ""
    return n if not tipo or n.startswith(tipo + "-") else ""


def _pedir_numero(t, p, texto, campo, tipo, botones, valor="", opcional=False):
    """Pregunta con un campo para escribir un número SADE. Si elige «seguir», insiste hasta que el número sirva
    (nunca se toma un número mal escrito como si no hubiera ninguno). Devuelve (acción, número)."""
    pregunta = texto
    while True:
        r = t.preguntar(p, pregunta, campo=campo, valor=valor, botones=botones, opcional=opcional)
        if r.get("accion") != "seguir":
            return r.get("accion"), ""
        escrito = (r.get(campo) or "").strip()
        n = _numero_sade(escrito, tipo)
        if n or (opcional and not escrito):
            return "seguir", n
        valor = escrito
        pregunta = f"«{escrito[:40]}» no es un número {tipo} válido (ej.: {tipo}-2026-01234567-GCABA-DGRDT). " + texto


def _ejecutar_abrir_expediente(t, pw_estado):
    """Abre un expediente con la presentación de un sindicato (los datos ya los revisó el usuario en la web):
    GEDO (DOCPJ → RE) → Caratular Externo + Datos de Control (EX) → vincular el RE y pase → agenda."""
    import agenda_google
    import apertura
    import expediente
    import sindicatos
    cfg = config.cargar()
    d = t.datos.get("datos") or {}
    pasos = t.datos.get("pasos") or {}
    prueba = bool(t.datos.get("prueba")) or bool(cfg.get("modo_prueba"))
    sigla, empresa = (d.get("sigla") or "").strip(), (d.get("empresa_nombre") or "").strip()
    re_num = _numero_sade(t.datos.get("re"), "RE")
    ex = _numero_sade(t.datos.get("expediente"), "EX")

    p_arch = t.paso("archivos", "Preparar la presentación")
    p_gedo = t.paso("gedo", "GEDO: subir y firmar la presentación (RE)")
    p_car = t.paso("caratula", "SADE: caratular el expediente (EX)")
    p_vin = t.paso("vincular", "SADE: tramitar, vincular el RE y hacer el pase")
    # (una página de la web abierta desde antes no manda estos dos: sigue como siempre)
    url_planilla, url_word = cfg.get("agenda_excel") or "", cfg.get("agenda_word") or ""
    p_xls = p_doc = None
    if pasos.get("planilla") and "docs.google.com" in url_planilla:
        p_xls = t.paso("planilla", "Agendar en la planilla")
    if pasos.get("word") and "google.com" in url_word:
        p_doc = t.paso("word", "Agendar en el Word de seguimiento")

    if prueba:
        t.resultado["prueba"] = True

    def publicar():
        t.resultado["re"], t.resultado["ex"] = re_num, ex
        t.resultado["texto"] = apertura.texto_renglon(t.datos.get("texto"), ex, re_num, sigla, empresa, d.get("motivo"))

    def frenar(p):
        """La primera vez (apertura_confirmar) se frena antes de cada paso que no se puede deshacer."""
        textos = {
            "firmar": ("La presentación quedó lista en GEDO ({}). Mirala en la Ventana remota: ¿la firmo?", "✍️ Firmar"),
            "caratular": ("La carátula quedó completa ({}). Mirala en la Ventana remota: ¿genero el expediente? "
                          "(al apretar «Caratular» SADE lo crea)", "📂 Caratular"),
            "datos_control": ("Los Datos de Control quedaron completos ({}). Miralos en la Ventana remota: ¿los guardo?",
                              "💾 Guardar"),
        }

        def f(paso, resumen):
            if not cfg.get("apertura_confirmar", True):
                return
            texto, boton = textos[paso]
            botones = [{"accion": "seguir", "texto": boton}]
            if paso != "datos_control":                     # ahí el expediente ya existe: no se puede cancelar
                botones.append({"accion": "cancelar", "texto": "Cancelar"})
            if t.preguntar(p, texto.format(resumen), botones=botones).get("accion") == "cancelar":
                t.cancelar = True
                raise Cancelado("Cancelado antes de " + {"firmar": "firmar", "caratular": "caratular"}[paso])
        return f

    # 1) la presentación (un solo PDF) y qué se hizo ya con ella
    t.set_paso(p_arch, "corriendo")
    publicar()
    rutas = list(dict.fromkeys(_guardar_archivos(t).values()))
    t.resultado["carpeta"] = t.carpeta
    h, pdf, caratulado, firmando = apertura.clave_registro(rutas, re_num), "", False, False
    if rutas:
        fecha = re.sub(r"\D+", "-", d.get("fecha_presentacion") or "").strip("-")
        pdf = apertura.pdf_unico(rutas, t.carpeta, limpiar_nombre(f"Presentacion {sigla} {fecha}".strip(), 60) + ".pdf")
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
            r = t.preguntar(p_arch, f"Con esta misma presentación ya se trabajó el {previo.get('cuando')}: {hecho}. "
                                    "¿Sigo solo con lo que falta? (así no se crea otro expediente)", botones=[
                {"accion": "retomar", "texto": "Sí, solo lo que falta"},
                {"accion": "todo", "texto": "No, hacer todo de nuevo"},
                {"accion": "cancelar", "texto": "Cancelar"}])
            if r.get("accion") == "cancelar":
                t.cancelar = True
                raise Cancelado("Cancelado (esta presentación ya se había trabajado)")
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
        if sigla and apertura.cuit_valido(d.get("sindicato_cuit")):
            # la libreta: son los datos que el usuario acaba de revisar
            sindicatos.guardar(sigla, {"nombre": d.get("sindicato_nombre"), "cuit": d.get("sindicato_cuit"),
                                       "domicilio": d.get("sindicato_domicilio"), "correo": d.get("sindicato_correo"),
                                       "telefono": d.get("sindicato_telefono")}, "revisado en una apertura")
    t.set_paso(p_arch, "ok", os.path.basename(pdf) + (f" ({len(rutas)} PDF unidos)" if len(rutas) > 1 else "")
               if pdf else "Sin PDF (la presentación ya está en GEDO)")

    def falla(p, e):
        t.anotar(traceback.format_exc()[-1500:])
        _captura(pw_estado, t, p)

    # 2) GEDO → RE
    if re_num:
        t.set_paso(p_gedo, "omitido", "Ya está en GEDO: " + re_num)
    elif prueba or not pasos.get("gedo", True):
        t.set_paso(p_gedo, "omitido", "Modo prueba: en GEDO no se genera nada" if prueba else "Sin subir a GEDO")
    else:
        t.set_paso(p_gedo, "corriendo")
        if firmando:
            _, re_num = _pedir_numero(t, p_gedo, "La vez pasada la presentación se mandó a firmar y no quedó anotado el "
                                      "número. Fijate en GEDO (Avisos): si salió el RE, escribilo.", "documento", "RE", [
                {"accion": "seguir", "texto": "Seguir con este RE"},
                {"accion": "subir", "texto": "No se firmó: subirla de nuevo"}])
        while not re_num:
            t.revisar_cancelacion()
            try:
                re_num = apertura.presentacion(pw_estado["pagina"]("gedo"), d, pdf, t.carpeta, cfg, t, frenar(p_gedo),
                                               al_firmar=lambda: apertura.anotar_registro(h, firmando=True))
            except Cancelado:
                t.set_paso(p_gedo, "error", "Cancelado")
                raise
            except Exception as e:
                falla(p_gedo, e)
                que, re_num = _pedir_numero(
                    t, p_gedo, f"No pude terminar la presentación en GEDO: {str(e)[:260]} Podés reintentar o, si la "
                               "firmaste vos, escribir el RE.", "documento", "RE", [
                        {"accion": "reintentar", "texto": "🔄 Reintentar"},
                        {"accion": "seguir", "texto": "Seguir con este RE"},
                        {"accion": "cancelar", "texto": "Cancelar"}])
                if que == "cancelar":
                    t.cancelar = True
                    t.set_paso(p_gedo, "error", str(e)[:300])
                    raise Cancelado("Cancelado: la presentación no se subió a GEDO")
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
            que, n = _pedir_numero(t, p_car, motivo, "expediente", "EX", botones, valor=valor, opcional=buscar)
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
                                        preguntar=lambda *a: t.preguntar(p_car, *a),
                                        al_caratular=al_caratular, al_numero=al_numero)
            except Cancelado:
                t.set_paso(p_car, "error", "Cancelado")
                raise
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
            if sigla and d.get("sindicato_domicilio"):      # en la libreta queda el domicilio como lo escribe SADE
                sindicatos.guardar(sigla, {"domicilio": d["sindicato_domicilio"]}, ex)
            t.set_paso(p_car, "ok", ex)
        else:
            con_re = f" con {re_num}" if re_num else ""      # no quedó hecho: no se puede dar por terminado
            t.set_paso(p_car, "error", (
                f"A mano: el expediente ya se creó. Completá sus Datos de Control y vinculale {re_num or 'el RE'} (o volvé a "
                "tocar el botón de la web con su número y lo sigo yo)") if estado["caratulado"] else
                "A mano: caratular el expediente" + con_re)
    publicar()

    # 4) tramitar + vincular el RE + pase de siempre
    if prueba or not pasos.get("vincular", True):
        t.set_paso(p_vin, "omitido", "Modo prueba: no se vincula ni se hace el pase" if prueba else
                   "Ya estaba hecho" if ex and re_num and h and apertura.registro(h).get("vinculado") else "Sin vincular")
    elif not (ex and re_num):
        t.set_paso(p_vin, "omitido", "Falta " + ("el RE" if ex else "el expediente") + " para vincular")
    else:
        t.set_paso(p_vin, "corriendo")
        esperas = 0
        while True:
            t.revisar_cancelacion()
            try:
                hechos = expediente.vincular_y_pase(pw_estado["pagina"]("expediente"), ex, [re_num], cfg, t)
                apertura.anotar_registro(h, vinculado=True)
                t.resultado["vinculados"] = hechos
                t.set_paso(p_vin, "ok", f"Vinculado {', '.join(hechos)} · pase a {cfg.get('pase_reparticion')} / {cfg.get('pase_sector')}")
                break
            except Cancelado:
                t.set_paso(p_vin, "error", "Cancelado")
                raise
            except Exception as e:
                if isinstance(e, expediente.NoExiste) and estado["caratulado"] and esperas < 3:
                    esperas += 1                            # recién creado: SADE tarda un momento en encontrarlo
                    t.anotar(f"SADE todavía no encuentra {ex} (recién creado): espero y vuelvo a buscar.")
                    time.sleep(10)
                    continue
                falla(p_vin, e)
                r = t.preguntar(p_vin, f"No pude vincular o hacer el pase de {ex}: {str(e)[:260]}", botones=[
                    {"accion": "reintentar", "texto": "🔄 Reintentar"},
                    {"accion": "saltear", "texto": "Lo termino a mano"}])
                if r.get("accion") != "reintentar":
                    t.set_paso(p_vin, "error", f"A mano: vincular {re_num} en {ex} y hacer el pase")
                    break

    # 5) la agenda: fila nueva en la planilla y renglón en el Word (si ya estaban, no los repite). El expediente ya
    # existe: se anota aunque la vinculación haya quedado para hacer a mano.
    def en_planilla():
        fila = {"expediente": ex, "presentacion": re_num, "sigla": sigla, "empresa": empresa,
                "motivo": d.get("motivo_planilla"), "fecha_presentacion": d.get("fecha_presentacion")}
        return agenda_google.agendar_apertura(pw_estado["contexto"](), url_planilla, fila, t, apertura.registro(h).get("abierto") or "")

    def en_word():
        return agenda_google.agendar_apertura_word(pw_estado["contexto"](), url_word, t.resultado["texto"], {"empresa": empresa}, t)

    for p, agendar in ((p_xls, en_planilla), (p_doc, en_word)):
        if p is None:
            continue
        t.revisar_cancelacion()
        if prueba or not (ex and re_num):
            t.set_paso(p, "omitido", "Modo prueba: no se agenda" if prueba else
                       "Falta " + ("el RE" if ex else "el expediente") + " para agendar")
            continue
        t.set_paso(p, "corriendo")
        try:
            t.set_paso(p, "ok", agendar())
        except Cancelado:
            t.set_paso(p, "error", "Cancelado")
            raise
        except Exception as e:
            falla(p, e)
            t.set_paso(p, "error", str(e)[:400])

    if not prueba and cfg.get("apertura_confirmar", True) and all(p["estado"] == "ok" for p in (p_gedo, p_car, p_vin)):
        config.guardar({"apertura_confirmar": False})
        t.anotar("Primera apertura completa: desde ahora va de corrido, sin frenar (se puede cambiar en ⚙️ Ajustes).")
    with open(os.path.join(t.carpeta, "resumen.json"), "w", encoding="utf-8") as f:
        json.dump({"caso": {"sigla": sigla, "empresa": empresa, "expediente": ex}, "tipo": "abrir_expediente", "datos": d,
                   "pasos": t.pasos, "resultado": t.resultado, "log": t.log}, f, ensure_ascii=False, indent=2)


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
    return hilo


def _mirando():
    """¿Hay alguien usando la Ventana remota?"""
    import escritorio
    import vista
    return bool(escritorio._MIRONES) or time.time() < vista._ESTADO["hasta"]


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

    while True:
        try:
            tid = _COLA.get(timeout=240)
        except queue.Empty:
            # cada 4 minutos sin trabajo: mantener viva la sesión de SADE (desde la pestaña abierta)
            try:
                if navegador.chrome_activo() and not login_en_curso():
                    gedo.mantener_sesion(asegurar())
                    if os.name == "posix" and not _mirando():       # en la nube: que no quede la memoria ocupada
                        agenda_google.cerrar_pestanias(estado["ctx"], config.cargar())
            except Exception:
                pass
            soltar()
            continue
        t = _TRABAJOS.get(tid)
        if not t:
            continue
        if t.cancelar:
            t.estado = "cancelado"
            continue
        t.estado = "corriendo"
        t.latido = lambda: estado.get("ctx") and gedo.mantener_sesion(estado["ctx"])
        try:
            if t.datos.get("tipo") == "traer_re":
                _ejecutar_traer_re(t, estado)
            elif t.datos.get("tipo") == "buscar_mails":
                _ejecutar_buscar_mails(t, estado)
            elif t.datos.get("tipo") == "abrir_expediente":
                _ejecutar_abrir_expediente(t, estado)
            elif t.datos.get("tipo") == "datos_sindicato":
                _ejecutar_datos_sindicato(t, estado)
            else:
                _ejecutar(t, estado)
            errores = [p for p in t.pasos if p["estado"] == "error"]
            t.estado = "con_errores" if errores else "ok"
        except Cancelado:
            t.estado = "cancelado"
        except Exception as e:
            t.estado = "error"
            t.error = str(e)
            t.anotar("ERROR: " + traceback.format_exc()[-2000:])
            for p in t.pasos:                       # que ningún paso quede «trabajando» para siempre
                if p["estado"] in ("corriendo", "esperando"):
                    p["estado"] = "error"
        finally:
            soltar()
