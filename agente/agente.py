"""
AGENTE NOTIFICADOR DGRDT
========================
Servidor local (solo en esta PC, http://127.0.0.1:8765) que:
  1) muestra la misma web del Notificador, y
  2) recibe la orden "Notificar automáticamente" y la ejecuta en el Chrome del notificador:
     Outlook web (envía el mail) -> PDF del enviado -> GEDO (Notificación fehaciente) -> agenda.

Se inicia con INICIAR-NOTIFICADOR.bat (o el acceso directo del escritorio).
"""
import base64
import hashlib
import json
import mimetypes
import os
import re
import secrets
import sys
import struct
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

AQUI = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, AQUI)

import config      # noqa: E402
import navegador   # noqa: E402
import trabajos    # noqa: E402
from rutas import BASE, CASOS  # noqa: E402

PUERTO = 8765
VERSION = "2.3.1"


def _token_persistente():
    """Token fijo de esta PC (así la pestaña abierta sigue funcionando si se reinicia el agente)."""
    ruta = os.path.join(BASE, "token.txt")
    try:
        with open(ruta, "r", encoding="utf-8") as f:
            tok = f.read().strip()
            if len(tok) >= 20:
                return tok
    except Exception:
        pass
    tok = secrets.token_urlsafe(24)
    with open(ruta, "w", encoding="utf-8") as f:
        f.write(tok)
    return tok


TOKEN = _token_persistente()
INDEX = os.path.join(os.path.dirname(AQUI), "index.html")
# En un servidor en la nube el agente se usa por HTTPS con su nombre público (NOTIFICADOR_HOSTS).
HOSTS_REMOTOS = {h.strip().lower() for h in os.environ.get("NOTIFICADOR_HOSTS", "").split(",") if h.strip()}
HOSTS_OK = {f"127.0.0.1:{PUERTO}", f"localhost:{PUERTO}"} | HOSTS_REMOTOS
WEB_OFICIAL = "https://notificador-dgrdt.vercel.app"


def _clave_remota():
    """Clave para entrar al agente desde internet (solo existe en el servidor)."""
    try:
        with open(os.path.join(BASE, "clave_remota.txt"), "r", encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""


_FALLAS = []            # horarios de claves incorrectas (para frenar a quien pruebe claves)
_FALLAS_LOCK = threading.Lock()


def _bloqueado():
    with _FALLAS_LOCK:
        ahora = time.time()
        _FALLAS[:] = [x for x in _FALLAS if ahora - x < 600]
        return len(_FALLAS) >= 5


def _registrar_falla():
    with _FALLAS_LOCK:
        _FALLAS.append(time.time())
    time.sleep(1)


# ---- Sesiones del login (agente en la nube): cada entrada con la clave crea una sesión que vence.
# Se guardan solo las huellas (sha256) de los tokens: aunque alguien lea el archivo, no le sirven.
SESIONES_ARCHIVO = os.path.join(BASE, "sesiones.json")
DURACION_DIA = 14 * 3600            # una jornada
DURACION_RECORDAR = 7 * 24 * 3600   # «recordarme en esta PC»
_SESIONES = {}
_SES_LOCK = threading.Lock()


def _huella(tok):
    return hashlib.sha256(tok.encode("utf-8")).hexdigest()


def _guardar_sesiones():
    try:
        tmp = SESIONES_ARCHIVO + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_SESIONES, f)
        os.replace(tmp, SESIONES_ARCHIVO)
    except Exception:
        pass


def _cargar_sesiones():
    try:
        with open(SESIONES_ARCHIVO, "r", encoding="utf-8") as f:
            datos = json.load(f)
        ahora = time.time()
        _SESIONES.update({k: v for k, v in datos.items() if v.get("vence", 0) > ahora})
    except Exception:
        pass


def _nueva_sesion(recordar):
    tok = secrets.token_urlsafe(32)
    vence = time.time() + (DURACION_RECORDAR if recordar else DURACION_DIA)
    with _SES_LOCK:
        _SESIONES[_huella(tok)] = {"vence": vence, "creada": time.time()}
        _guardar_sesiones()
    return tok, vence


def _sesion_valida(tok):
    h = _huella(tok)
    with _SES_LOCK:
        s = _SESIONES.get(h)
        if not s:
            return False
        if s.get("vence", 0) < time.time():
            _SESIONES.pop(h, None)
            _guardar_sesiones()
            return False
        return True


def _cerrar_sesiones(salvo=None):
    with _SES_LOCK:
        for h in list(_SESIONES):
            if h != salvo:
                _SESIONES.pop(h, None)
        _guardar_sesiones()


_cargar_sesiones()
# Páginas web que pueden usar este agente desde el navegador (además de la que sirve él mismo).
# El navegador manda el encabezado Origin y una página no lo puede falsificar.
ORIGENES_WEB = {"https://notificador-dgrdt.vercel.app"} | {
    o.strip().rstrip("/") for o in os.environ.get("NOTIFICADOR_ORIGENES", "").split(",") if o.strip()}


def _dentro_de_casos(ruta):
    try:
        r = os.path.realpath(ruta)
        return os.path.commonpath([r, os.path.realpath(CASOS)]) == os.path.realpath(CASOS)
    except Exception:
        return False


_SADE = {"cuando": 0.0, "caido": ""}


def sade_caido():
    """¿Están caídos GEDO o Expediente Electrónico? Se pregunta por afuera del navegador, como mucho una vez por minuto y
    sin demorar la respuesta: devuelve lo último que se supo («GEDO (error 503)») o ""."""
    if time.time() - _SADE["cuando"] > 60:
        _SADE["cuando"] = time.time()
        threading.Thread(target=lambda: _SADE.update(caido=navegador.sade_caido()), daemon=True).start()
    return _SADE["caido"]


def estado_sesiones():
    """Mira las pestañas del Chrome del notificador para saber si hay sesión iniciada."""
    res = {"chrome": False, "outlook": False, "gedo": False}
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{navegador.PUERTO_CDP}/json/list", timeout=1.5) as r:
            tabs = json.loads(r.read().decode("utf-8"))
        res["chrome"] = True
        for t in tabs:
            if t.get("type") != "page":
                continue
            u = t.get("url", "")
            if ("outlook.office.com/mail" in u or "outlook.cloud.microsoft/mail" in u or "outlook.office365.com/mail" in u):
                res["outlook"] = True
            if re.search(r"(eut|eue)-pr\.apps\.buenosaires\.gob\.ar/(gedo-web|expedientes-web)", u):
                res["gedo"] = True
    except Exception:
        pass
    return res


class Handler(BaseHTTPRequestHandler):
    server_version = "AgenteDGRDT/" + VERSION

    def log_message(self, fmt, *args):  # silencio en consola
        pass

    # ---------- helpers ----------
    def _origen(self):
        """Origin de la página que llama, si es una de las permitidas (si no, "")."""
        o = (self.headers.get("Origin") or "").rstrip("/")
        return o if o in ORIGENES_WEB else ""

    def _cors(self):
        o = self._origen()
        if o:
            self.send_header("Access-Control-Allow-Origin", o)
            self.send_header("Access-Control-Allow-Private-Network", "true")
            self.send_header("Vary", "Origin")

    def _json(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self._cors()
        self.end_headers()
        self.wfile.write(data)

    def _host_ok(self):
        return (self.headers.get("Host", "") or "").lower() in HOSTS_OK

    def _es_remoto(self):
        """Pedido que llega desde internet (por el proxy HTTPS del servidor), no desde esta máquina."""
        return bool(self.headers.get("X-Forwarded-For")) or (self.headers.get("Host", "") or "").lower() in HOSTS_REMOTOS

    def _token_ok(self, query=None):
        tok = self.headers.get("X-Agente-Token", "")
        if not tok and query:
            tok = (urllib.parse.parse_qs(query).get("k") or [""])[0]
        if not tok:
            return False
        if self._es_remoto():
            return _sesion_valida(tok)        # desde internet: solo sesiones del login (vencen)
        return secrets.compare_digest(tok, TOKEN)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        return json.loads(self.rfile.read(n).decode("utf-8"))

    # ---------- OPTIONS (consulta previa del navegador para la web publicada) ----------
    def do_OPTIONS(self):
        if not self._host_ok() or not self._origen():
            self.send_response(403)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(204)
        self._cors()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Agente-Token")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self.end_headers()

    # ---------- GET ----------
    def do_GET(self):
        if not self._host_ok():
            return self._json({"error": "host no permitido"}, 403)
        url = urllib.parse.urlparse(self.path)
        ruta = url.path

        if ruta == "/api/emparejar":
            # la web publicada pide el token: solo se lo damos a las páginas permitidas.
            # Desde internet NO (fuera del navegador el Origin se puede falsificar): ahí se entra con la clave.
            if self._es_remoto() or not self._origen():
                return self._json({"error": "origen no permitido"}, 403)
            return self._json({"ok": True, "token": TOKEN, "version": VERSION})

        if ruta in ("/", "/index.html") and self._es_remoto():
            # en el servidor la página no lleva el token: se usa desde la web oficial con la clave
            data = (f'<!doctype html><meta charset="utf-8"><title>Agente Notificador DGRDT</title>'
                    f'<p style="font-family:sans-serif">Este es el agente del Notificador DGRDT en la nube. '
                    f'Usalo desde <a href="{WEB_OFICIAL}">{WEB_OFICIAL}</a> → «Conectar con el agente en la nube».</p>').encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if ruta in ("/", "/index.html"):
            with open(INDEX, "r", encoding="utf-8") as f:
                html = f.read()
            meta = f'<meta name="agente-token" content="{TOKEN}"><meta name="agente-version" content="{VERSION}">'
            html = html.replace("<head>", "<head>\n" + meta, 1)
            data = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return

        if not ruta.startswith("/api/"):
            return self._json({"error": "no encontrado"}, 404)
        if not self._token_ok(url.query if ruta == "/api/archivo" else None):
            return self._json({"error": "token inválido"}, 401)

        if ruta == "/api/estado":
            import escritorio
            return self._json({"ok": True, "version": VERSION, "base": BASE, "remoto": self._es_remoto(),
                               "escritorio": escritorio.disponible(),      # video en vivo (Ventana remota fluida)
                               "windows": os.name == "nt", **estado_sesiones(), "sade_caido": sade_caido(),
                               "config": config.cargar()})
        if ruta == "/api/config":
            return self._json(config.cargar())
        if ruta == "/api/pantalla/stream":
            # escritorio remoto en VIDEO: [tipo 1B][largo 4B][datos] (ver escritorio.py). Dura hasta 55 s por
            # conexión; la web abre la siguiente antes de que termine y cambia sin cortes.
            import escritorio
            if not escritorio.disponible():
                return self._json({"error": "este agente no tiene escritorio remoto"}, 501)
            try:
                m = escritorio.suscribir()
            except RuntimeError as e:
                return self._json({"error": str(e)}, 500)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Cache-Control", "no-store, no-transform")
            self.send_header("X-Accel-Buffering", "no")
            self._cors()
            self.end_headers()
            fin = time.time() + 55
            try:
                while time.time() < fin:
                    try:
                        msg = m.q.get(timeout=5)
                    except Exception:
                        msg = (5, b"")                    # latido (nada cambió)
                    tanda, cortar = [], False
                    while True:
                        if msg is None:
                            cortar = True
                            break
                        tanda.append(bytes([msg[0]]) + len(msg[1]).to_bytes(4, "big") + msg[1])
                        try:
                            msg = m.q.get_nowait()
                        except Exception:
                            break
                    if tanda:
                        b = b"".join(tanda)
                        if len(b) < 1024:             # relleno (tipo 5): que ningún proxy retenga envíos chiquitos
                            n = 1024 - len(b)
                            b += b"\x05" + n.to_bytes(4, "big") + b"\0" * n
                        self.wfile.write(b)
                        self.wfile.flush()
                    if cortar:
                        break
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            finally:
                escritorio.desuscribir(m)
            return
        if ruta == "/api/vista/stream":
            # transmisión en vivo de la ventana remota: [4 bytes largo meta][4 bytes largo imagen][meta JSON][imagen]
            import vista
            q = urllib.parse.parse_qs(url.query)
            ultimo = vista.nueva_mirada((q.get("id") or [""])[0])
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Cache-Control", "no-store, no-transform")
            self.send_header("X-Accel-Buffering", "no")
            self._cors()
            self.end_headers()
            fin = time.time() + 25
            try:
                while time.time() < fin:
                    vista.mirar()
                    cuadro = vista.esperar_cuadro(ultimo, timeout=2.0)
                    if cuadro:
                        ultimo, img, meta = cuadro
                        datos = json.dumps(meta, ensure_ascii=False).encode("utf-8")
                    else:
                        img, datos = b"", b'{"latido":1}'
                    self.wfile.write(struct.pack(">II", len(datos), len(img)) + datos + img)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            return
        if ruta == "/api/vista/pestanias":
            import vista
            try:
                return self._json(vista.pestanias())
            except Exception as e:
                return self._json({"error": str(e)}, 500)
        if ruta == "/api/vista/captura":
            import vista
            q = urllib.parse.parse_qs(url.query)
            try:
                c = vista.captura((q.get("id") or [""])[0], int((q.get("q") or [str(vista.CALIDAD)])[0]),
                                  (q.get("h") or [""])[0])
            except Exception as e:
                return self._json({"error": str(e)}, 500)
            igual = c.get("igual")
            self.send_response(204 if igual else 200)       # 204 = la pantalla no cambió
            if not igual:
                self.send_header("Content-Type", c.get("tipo") or "image/jpeg")
                self.send_header("Content-Length", str(len(c["img"])))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Hash", c["hash"])
            self.send_header("X-Ancho", str(c["ancho"]))
            self.send_header("X-Alto", str(c["alto"]))
            self.send_header("Access-Control-Expose-Headers", "X-Ancho, X-Alto, X-Hash")
            self._cors()
            self.end_headers()
            if not igual:
                self.wfile.write(c["img"])
            return
        if ruta == "/api/sindicatos":
            import sindicatos
            return self._json({"sindicatos": sindicatos.listar()})
        if ruta == "/api/emova":
            import emova
            return self._json(emova.datos())
        if ruta == "/api/trabajos":
            return self._json(trabajos.listar())
        if ruta.startswith("/api/trabajos/"):
            t = trabajos.obtener(ruta.split("/")[3])
            return self._json(t.to_dict() if t else {"error": "no existe"}, 200 if t else 404)
        if ruta == "/api/archivo":
            q = urllib.parse.parse_qs(url.query)
            p = (q.get("ruta") or [""])[0]
            if not p or not _dentro_de_casos(p) or not os.path.isfile(p):
                return self._json({"error": "archivo no permitido"}, 403)
            ctype = mimetypes.guess_type(p)[0] or "application/octet-stream"
            with open(p, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Disposition", "inline; filename*=UTF-8''" + urllib.parse.quote(os.path.basename(p)))
            self._cors()
            self.end_headers()
            self.wfile.write(data)
            return
        return self._json({"error": "no encontrado"}, 404)

    def _crear(self, datos):
        """Pone un trabajo en la cola. «repetido»: ese mismo caso ya se está haciendo, y se sigue ese."""
        t = trabajos.crear(datos)
        return self._json({"id": t.id, "repetido": t.datos is not datos})

    # ---------- POST ----------
    def do_POST(self):
        if not self._host_ok():
            return self._json({"error": "host no permitido"}, 403)
        ruta = urllib.parse.urlparse(self.path).path
        if ruta == "/api/remoto/entrar":
            return self._entrar_remoto()
        if not self._token_ok():
            return self._json({"error": "token inválido"}, 401)
        try:
            body = self._body()
        except Exception:
            return self._json({"error": "JSON inválido"}, 400)

        if ruta == "/api/config":
            return self._json(config.guardar(body))
        if ruta == "/api/pantalla/entrada":
            # mouse y teclado del escritorio remoto: {"s": sesión, "n": número de tanda, "e": [eventos]}
            import escritorio
            try:
                escritorio.entrada(str(body.get("s") or ""), int(body.get("n") or 0), body.get("e") or [])
            except Exception as e:
                return self._json({"error": str(e)[:200]}, 500)
            return self._json({"ok": True})
        if ruta == "/api/vista/accion":
            import vista
            try:
                r = vista.accion(str(body.get("id") or ""), body, con_captura=bool(body.get("captura")))
            except Exception as e:
                return self._json({"error": str(e)}, 500)
            c = r.get("captura")
            if c and not c.get("igual"):
                c["img"] = base64.b64encode(c["img"]).decode("ascii")
            return self._json(r)
        if ruta == "/api/remoto/salir":
            tok = self.headers.get("X-Agente-Token", "")
            with _SES_LOCK:
                _SESIONES.pop(_huella(tok), None)
                _guardar_sesiones()
            return self._json({"ok": True})
        if ruta == "/api/remoto/clave":
            # cambiar la clave del agente (pide la actual); cierra las demás sesiones
            if not self._es_remoto() or not _clave_remota():
                return self._json({"error": "Solo para el agente en la nube"}, 400)
            if _bloqueado():
                return self._json({"error": "Demasiados intentos con clave incorrecta: esperá 10 minutos"}, 429)
            actual = str(body.get("actual") or "").strip()
            nueva = str(body.get("nueva") or "").strip()
            if not secrets.compare_digest(actual.encode("utf-8"), _clave_remota().encode("utf-8")):
                _registrar_falla()
                return self._json({"error": "La clave actual no es correcta"}, 401)
            if len(nueva) < 10:
                return self._json({"error": "La clave nueva tiene que tener al menos 10 caracteres"}, 400)
            ruta_clave = os.path.join(BASE, "clave_remota.txt")
            tmp = ruta_clave + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(nueva)
            try:
                os.chmod(tmp, 0o600)
            except Exception:
                pass
            os.replace(tmp, ruta_clave)
            _cerrar_sesiones(salvo=_huella(self.headers.get("X-Agente-Token", "")))
            return self._json({"ok": True})
        if ruta == "/api/sindicatos":
            # libreta de sindicatos: guardar o borrar uno
            import sindicatos
            if body.get("borrar"):
                return self._json({"ok": sindicatos.borrar(body["borrar"])})
            if not sindicatos.clave(body.get("sigla")):
                return self._json({"error": "falta la sigla del sindicato"}, 400)
            return self._json({"ok": True, "sindicato": sindicatos.guardar(body["sigla"], body.get("datos") or {}, "cargado a mano")})
        if ruta == "/api/trabajos":
            if body.get("tipo") == "abrir_expediente":
                # presentación de un sindicato → RE en GEDO → carátula (EX) → vincular y pase → agenda
                import apertura
                mal = apertura.revisar(body.get("datos") or {}, body.get("pasos") or {})
                if not (body.get("archivos") or []) and (body.get("pasos") or {}).get("gedo", True):
                    mal.append("falta el PDF de la " + ("denuncia" if (body.get("datos") or {}).get("denuncia") else "presentación"))
                if mal:
                    return self._json({"error": "Revisá los datos: " + "; ".join(mal)}, 400)
                return self._crear({k: body.get(k) for k in ("tipo", "caso", "datos", "archivos", "pasos", "re", "expediente", "texto", "prueba")})
            if body.get("tipo") == "datos_sindicato":
                if not (body.get("sigla") or "").strip():
                    return self._json({"error": "falta la sigla del sindicato"}, 400)
                return self._crear({"tipo": "datos_sindicato", "sigla": str(body["sigla"])[:60], "caso": {"sigla": str(body["sigla"])[:60]}})
            if body.get("tipo") == "hora_mail":
                # denuncias de EMOVA: cuándo llegó el mail que trajo ese PDF
                if not str(body.get("archivo") or "").strip():
                    return self._json({"error": "falta el nombre del PDF"}, 400)
                return self._crear({"tipo": "hora_mail", "archivo": str(body["archivo"])[:200]})
            if body.get("tipo") == "buscar_mails":
                # antes de notificar: los destinatarios de los mails ya enviados de este expediente
                if not ((body.get("caso") or {}).get("expediente") or "").strip():
                    return self._json({"error": "falta el número de expediente"}, 400)
                return self._crear({"tipo": "buscar_mails", "caso": body.get("caso") or {}})
            if body.get("tipo") == "traer_re":
                # antes de notificar: traer de SADE/GEDO la presentación (RE) que acompaña a la PV
                if not ((body.get("caso") or {}).get("expediente") or "").strip():
                    return self._json({"error": "falta el número de expediente"}, 400)
                return self._crear({"tipo": "traer_re", "caso": body.get("caso") or {},
                                    "documentos": [str(x)[:80] for x in (body.get("documentos") or [])][:4]})
            # (audiencia física: si vinieron las dos partes no hay a quién notificar, solo se genera y se vincula el acta)
            if not (body.get("notificaciones") or []) and not body.get("acta_fisica"):
                return self._json({"error": "no hay notificaciones"}, 400)
            return self._crear(body)
        if ruta.startswith("/api/trabajos/") and ruta.endswith("/responder"):
            # respuesta a una pregunta del agente (ej. el número de EX correcto)
            t = trabajos.obtener(ruta.split("/")[3])
            ok = bool(t) and t.responder(body)
            return self._json({"ok": ok} if ok else {"error": "No hay ninguna pregunta pendiente"}, 200 if ok else 409)
        if ruta.startswith("/api/trabajos/") and ruta.endswith("/cancelar"):
            t = trabajos.obtener(ruta.split("/")[3])
            if t:
                trabajos.cancelar(t)
            return self._json({"ok": bool(t)})
        if ruta == "/api/abrir":
            if os.name != "nt" or self._es_remoto():
                return self._json({"error": "Abrir carpetas solo funciona en la PC donde corre el agente"}, 501)
            p = body.get("ruta") or ""
            if p and _dentro_de_casos(p) and os.path.exists(p):
                os.startfile(p)
                return self._json({"ok": True})
            return self._json({"error": "ruta no permitida"}, 403)
        if ruta == "/api/navegador":
            # abre la ventana del notificador y las pestañas que falten (Outlook / GEDO)
            if not navegador.chrome_activo():
                navegador.abrir_chrome([navegador.URL_OUTLOOK, navegador.URL_GEDO])
            else:
                ses = estado_sesiones()
                if not ses["outlook"]:
                    navegador.abrir_url(navegador.URL_OUTLOOK)
                if not ses["gedo"]:
                    navegador.abrir_url(navegador.URL_GEDO)
            return self._json({"ok": True})
        return self._json({"error": "no encontrado"}, 404)

    def _entrar_remoto(self):
        """La web oficial entra al agente de la nube con la clave y recibe el token."""
        if not self._origen():
            return self._json({"error": "origen no permitido"}, 403)
        clave = _clave_remota()
        if not clave:
            return self._json({"error": "Este agente no tiene acceso desde internet"}, 404)
        if _bloqueado():
            return self._json({"error": "Demasiados intentos con clave incorrecta: esperá 10 minutos"}, 429)
        try:
            datos = self._body()
        except Exception:
            datos = {}
        dada = str(datos.get("clave") or "").strip()
        if dada and secrets.compare_digest(dada.encode("utf-8"), clave.encode("utf-8")):
            tok, vence = _nueva_sesion(bool(datos.get("recordar")))
            return self._json({"ok": True, "token": tok, "vence": int(vence), "version": VERSION})
        _registrar_falla()
        return self._json({"error": "Clave incorrecta"}, 401)


def _ya_corriendo():
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{PUERTO}/", timeout=1.5) as r:
            return r.status == 200
    except Exception:
        return False


def main():
    abrir_web = "--sin-web" not in sys.argv
    # sin consola (pythonw): todo lo que se imprime va a un log
    if sys.stdout is None or sys.stderr is None or "--log" in sys.argv:
        from rutas import LOGS
        f = open(os.path.join(LOGS, "agente.log"), "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = f
    else:
        for s in (sys.stdout, sys.stderr):
            try:
                s.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    if _ya_corriendo():
        # ya hay un agente abierto: solo mostrar la web
        navegador.abrir_url(f"http://127.0.0.1:{PUERTO}/")
        return
    trabajos.iniciar_trabajador()
    srv = ThreadingHTTPServer(("127.0.0.1", PUERTO), Handler)
    print(f"Agente Notificador DGRDT v{VERSION} escuchando en http://127.0.0.1:{PUERTO}", flush=True)
    if abrir_web:
        def _abrir():
            try:
                navegador.abrir_url(f"http://127.0.0.1:{PUERTO}/")
            except Exception:
                webbrowser.open(f"http://127.0.0.1:{PUERTO}/")
        threading.Timer(0.8, _abrir).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
