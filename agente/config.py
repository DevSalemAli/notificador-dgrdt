"""Configuración del agente (se guarda en C:\\Users\\<usuario>\\NotificadorDGRDT\\config.json)."""
import json
import os

from rutas import CONFIG

DEFAULTS = {
    # IA (Gemini, gratis): la clave se guarda acá para no tener que volver a cargarla
    "gemini_key": "",
    "gemini_model": "auto",
    # Outlook web
    "remitente": "relaciones.laborales@buenosaires.gob.ar",
    # Firma de texto del mail (se carga en ⚙️ Ajustes del agente). Vacía = se deja la firma de Outlook.
    "firma": "",
    # GEDO
    "gedo_tipo_documento": "NOTIF",
    "gedo_firmar": True,            # firmar yo mismo el documento al terminar
    # Expediente (SADE): vincular la notificación + el documento notificado y hacer el pase
    "vincular": True,
    "pase_motivo": "SE REMITEN LAS PRESENTES ACTUACIONES A FIN DE LA PROSECUCIÓN DEL TRÁMITE.",
    "pase_estado": "Tramitación",
    "pase_reparticion": "DGRDT",
    "pase_sector": "COLECTIVA",     # código del sector (se elige de la lista de la lupa)
    # TAD (GEDO → Notificaciones Electronicas): frenar antes de «Generar Notificación y enviar» para mirar
    # el formulario armado en la Ventana remota y confirmar desde la web (desde el 14/12: no, va de corrido)
    "tad_confirmar": False,
    # Abrir expediente: frenar antes de firmar, de «Caratular» y de guardar los Datos de Control para mirarlo en la
    # Ventana remota. Se apaga solo cuando sale bien la primera apertura completa.
    "apertura_confirmar": True,
    # Denuncias de EMOVA: lo mismo, y además antes del pase a Guarda Temporal (no se puede deshacer). Se apaga solo cuando
    # sale bien la primera completa.
    "denuncia_confirmar": True,
    # Trabajo que se traba, trabajo que se descarta: minutos que puede estar parado (esperando que inicies sesión, que
    # vuelva un servidor o que contestes) antes de descartarse solo. Después no se envía, no se firma y no se agenda nada.
    "descartar_min": 10,
    # Impresión física (además del PDF)
    "imprimir": False,
    # Navegador de la ventana del notificador: auto (Chrome → Edge → Chromium propio), chrome, edge o chromium
    "navegador": "auto",
    "navegador_usado": "",
    # Agenda: link de Google (o ruta de un archivo de Office en la PC). Vacío = no agendar.
    # Los links reales se cargan en ⚙️ Ajustes del agente (quedan solo en esta PC, no en el código).
    "agenda_excel": "",
    "agenda_word": "",
    # Modo prueba: el mail va SOLO a esta dirección, GEDO y el expediente se saltean
    # y la agenda va a las copias de prueba
    "modo_prueba": False,
    "correo_prueba": "",
    "agenda_excel_prueba": "",
    "agenda_word_prueba": "",
}


def cargar():
    datos = dict(DEFAULTS)
    if os.path.exists(CONFIG):
        try:
            with open(CONFIG, "r", encoding="utf-8") as f:
                datos.update(json.load(f))
        except Exception:
            pass
    return datos


def guardar(nuevos):
    datos = cargar()
    for k, v in (nuevos or {}).items():
        if k in DEFAULTS:
            datos[k] = v
    with open(CONFIG, "w", encoding="utf-8") as f:
        json.dump(datos, f, ensure_ascii=False, indent=2)
    return datos
