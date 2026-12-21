# 📨 Notificador DGRDT

> ## 🤖 Modo automático (agente de escritorio)
> Con el acceso directo **«Notificador DGRDT»** del escritorio se abre una ventana de Chrome propia con la
> web del notificador. Ahí, después de generar la notificación, el botón **🚀 Notificar automáticamente** hace todo solo:
> 1. **Outlook web**: envía el mail desde `relaciones.laborales@buenosaires.gob.ar`, con las negritas, tu firma de texto y los PDF que dicen «Se adjunta…».
> 2. **PDF del enviado**: lo busca en «Elementos enviados» y lo imprime a PDF (mismo formato que Ctrl+P).
> 3. **GEDO**: Inicio de Documento → `NOTIF` → referencia `NOTIF. FEHAC. …` → importa el PDF → «Firmar con Certificado» → descarga.
> 4. **Expediente (SADE)**: busca el EX → Tramitar (o Adquirir) → vincula el IF/PV notificado y la notificación →
>    Realizar Pase (motivo estándar, Tramitación, repartición y sector configurables: por defecto DGRDT / COLECTIVA).
> 5. **Agenda**: fila en la planilla de audiencias (Google Sheets) y renglón en el Word de seguimiento (bajo el día de hoy).
>
> **Antes de enviar**, el agente busca el EX en SADE. Si SADE responde «El número SADE no existe» (por ejemplo, porque el
> acta lo trae mal escrito), el paso queda en ✋ y la web pide el número correcto: se corrige en el mail, la agenda y SADE,
> y la notificación sigue sola. También se puede elegir «Seguir sin SADE» y hacer la vinculación y el pase a mano.
> Además prueba **abrir el EX en Tramitación** (Tramitar, o «Adquirir» si está en el Buzón Grupal) y que GEDO tenga sesión:
> si el expediente lo tiene **otro usuario o grupo**, frena ANTES de mandar nada (🔄 Reintentar cuando te lo pasen /
> notificar igual y vincular a mano / cancelar).
>
> **📥 Traer el RE**: si la PV menciona una presentación (RE) que no subiste, la web lo avisa y el agente la busca en GEDO
> (barra «Ingrese número SADE» → Consultas → Descargar), la suma a los PDF y la IA vuelve a leer todo (emails, CUIT…) para
> que lo revises antes de notificar. Los PDF de la lista se abren con un clic.
>
> **🏛️ TAD**: si la notificación a la empresa va por TAD, el agente usa GEDO → Notificaciones Electronicas → Nueva
> Notificación Variable: destinatario por CUIT, Referencia = EX, el texto de la app, el RE y la PV como documentos SADE,
> «Confirmar» y **frena** para que revises el formulario en la Ventana remota; con «📨 Enviar por TAD» genera y envía,
> descarga la notificación y la vincula al EX junto con lo demás.
>
> **📂 Abrir expediente** (segundo botón de la web): subís la **presentación de un sindicato** y la IA saca los datos (los
> escaneos y las fotos giradas también); los revisás en un formulario y el agente hace el resto:
> 1. **GEDO**: `DOCPJ` → «Producirlo yo mismo» → referencia `PRESENTACION SINDICATO D/M/AA` → Datos Propios (CUIT y razón
>    social de la empresa) → importa el PDF → firma → **RE**.
> 2. **SADE**: Caratular Externo (trámite `MDEG0701A`, persona jurídica, documento «OTROS») → «Caratular» → Datos de Control
>    (sindicato / empresa / sindicato) → **EX**.
> 3. Tramita el EX, vincula el RE y hace el pase de siempre.
> 4. **Agenda la apertura**: una fila nueva en la planilla (todavía sin audiencia) y el renglón `APERTURA EX-… PARA FIJAR
>    AUDIENCIA` en el día de hoy del Word de seguimiento, con su formato (final en rojo). Si ya estaban, no los repite. El
>    renglón se puede editar en la web antes de empezar, y también queda listo para copiar.
>
> Cuando después se notifica la audiencia, «Notificar» completa **la misma fila** de la planilla y agrega su renglón en el
> Word sin repetir «APERTURA».
>
> **🚇 Denuncias de EMOVA** (en «Abrir expediente», botón «Denuncia de EMOVA»): soltás el PDF de la denuncia y la web lee
> sola la referencia, la fecha de la nota y los sindicatos denunciados (si soltás varias, quedan en fila y se hacen de a
> una con «➡️ Siguiente denuncia»). La hora del mail que la trajo la busca el agente en Outlook. Va con las partes al revés:
> EMOVA es la solicitante y denunciante, y el sindicato (UTA, AGTSYP, ASSRA…) el denunciado; los datos de cada uno se eligen
> con un toque y quedan **solo en el servidor** (`emova.json`), nunca en este repositorio.
> 1. **GEDO**: `ANEX` con la referencia de la denuncia (`Denuncia Medida de fuerza en la Línea B 16/12/26`) → **IF**.
> 2. **SADE**: carátula con los datos de EMOVA y la descripción `EMOVA MOVILIDAD S.A. - SINDICATO` → **EX**.
> 3. Vincula el IF y hace el pase a **Guarda Temporal** (no se puede deshacer: la primera vez frena antes, y también se
>    puede elegir «Lo hago yo»). Si algo falla, primero mira en SADE si el pase ya está hecho.
> 4. **Agenda**: fila en la pestaña «DENUNCIAS 2026» de la planilla y renglón `APERTURA EX-… EMOVA MOVILIDAD S.A. - SINDICATO
>    DENUNCIA … VINCULADO. REMITIDO A GT (Correo D/M, HH:MM Hs.)` en el Word (lo que quede pendiente, en rojo; cuando se
>    termina, se completa el mismo renglón). Código: `agente/emova.py`.
>
> **📝 Audiencia física**: si subís el **acta en papel escaneada**, la IA la lee y el agente la sube a GEDO como `ACTFO`.
> Si vinieron las dos partes, solo se vincula; si faltó una y hay nueva audiencia, se notifica **solo a la que faltó**; si
> va a reserva o a guarda temporal, solo se vincula. La planilla y el Word se llenan según lo que dice el acta.
>
> **Trabajo que se traba, trabajo que se descarta**: si un trabajo queda parado (esperando un inicio de sesión, un servidor
> caído o una respuesta) más de 10 minutos, se descarta solo y no se envía, no se firma ni se agenda nada después.
>
> Los datos de cada sindicato (CUIT, domicilio, correo, teléfono) salen de una **libreta** que se llena sola: si el
> sindicato es nuevo, el agente los busca en la carátula de su último expediente. Las direcciones se controlan con el mapa
> oficial de la Ciudad (USIG), que también da el código postal.
> «Firmar» y «Caratular» **no se pueden deshacer**: la primera vez el agente frena antes de cada uno para que mires (se
> vuelve a activar en ⚙️ Ajustes), y anota lo ya hecho con cada presentación para no firmar ni caratular dos veces.
> En **modo prueba** completa la carátula y la cancela. Código: `agente/apertura.py` y `agente/sindicatos.py`; la libreta
> (`sindicatos.json`) queda solo en la carpeta del agente, nunca en este repositorio.
>
> **Retomar**: si repetís un caso que ya se trabajó (mismo EX y mismo asunto o documento, últimas 36 h), pregunta
> «¿Sigo solo con lo que faltó?» para no mandar dos veces el mismo mail ni duplicar la agenda.
> Un mail solo cuenta como enviado si Outlook cerró la redacción: si avisa «Espere a enviar, los datos adjuntos aún se
> están cargando», el agente acepta, espera y lo vuelve a mandar; si igual no sale, el paso queda en error y el mail queda en
> Borradores (no se agenda nada). Al retomar, un mail que nunca apareció en Enviados se vuelve a buscar en Outlook antes de
> darlo por hecho. **¿Lo mandaste vos?** Destildá «Enviar el mail» y dejá tildado «Ya lo mandé yo: buscarlo en Enviados»:
> el agente lo encuentra y sigue con el PDF, GEDO, la vinculación y la agenda.
>
> **☁️ Agente en la nube** (para usarlo desde una PC donde no se puede instalar nada, como la del trabajo): el agente
> corre en un servidor gratis (Oracle Cloud «Always Free», Ubuntu) instalado con `servidor/instalar.sh`. En la web,
> después de generar: **🔒 Entrar al agente en la nube** con la clave (la sesión dura la jornada, o 7 días con
> «recordarme»; se puede cerrar y cambiar la clave en ⚙️ Ajustes del agente). Todo pasa por la misma web (Vercel reenvía
> `/nube` al servidor), así funciona aunque la red de la oficina bloquee otras direcciones. Para entrar a Outlook, GEDO,
> SADE y Google se usa **🖥️ Ventana remota** (botón fijo arriba a la derecha, o directo con
> `notificador-dgrdt.vercel.app/#ventana`): el escritorio del servidor **en video** (H.264, como un escritorio remoto),
> con mouse, teclado, rueda, copiar/pegar entre tu PC y el servidor y pantalla completa (⛶: ahí también funcionan
> Ctrl+W, Ctrl+T y Esc); se abre sola cuando el agente espera que inicies sesión. Necesita Chrome o Edge (si el
> navegador no puede, usa el «modo compatible» con fotos). Código: `agente/pantalla.py` (captura X11 → libyuv →
> x264, mouse/teclado XTEST) y `agente/escritorio.py` (reparto por HTTP). Las contraseñas de esas cuentas no las guarda el
> agente: las sesiones quedan en el navegador del servidor. SADE pide dos pasos: Buenos Aires Ciudad y después SADE.
>
> **También desde la web publicada** (notificador-dgrdt.vercel.app): con el agente abierto en la PC, después de generar
> aparece **🔌 Conectar con el agente de esta PC**. La primera vez el navegador pide permiso para acceder a apps del equipo
> (tocá «Permitir»); después se conecta solo. El agente le da acceso únicamente a esa web oficial.
>
> Los links de la planilla y del Word, la firma y el correo de prueba se cargan en **⚙️ Ajustes del agente**: quedan solo en
> la PC (`C:\Users\<usuario>\NotificadorDGRDT\config.json`), nunca en este repositorio.
>
> Antes de enviar, la web **controla** lo que escribió la IA contra los PDF (emails, números, fechas, horas, link de Meet,
> adjuntos) y **frena** si falta algo. Cada caso queda en `C:\Users\<usuario>\NotificadorDGRDT\casos\`.
>
> **Primera vez**: doble clic en `agente\INICIAR-NOTIFICADOR.bat` (instala todo y crea el acceso directo). En la ventana del
> notificador iniciá sesión una vez en Outlook, GEDO y Google. **Modo prueba** (⚙️ Ajustes del agente): el mail va solo a tu
> casilla, GEDO se saltea y la agenda se escribe en copias de prueba.
>
> Archivos: `agente/agente.py` (servidor local 127.0.0.1:8765) · `outlook.py` · `gedo.py` · `agenda_google.py` ·
> `apertura.py`, `sindicatos.py` y `emova.py` (abrir expedientes y denuncias) · `trabajos.py` (cola de pasos) · `navegador.py` (Chrome propio, puerto 9333). La carpeta `agente/` no se publica en Vercel.

Herramienta simple para generar las notificaciones por email de la **Dirección General de Relaciones del Trabajo (DGRDT)** del Gobierno de la Ciudad de Buenos Aires (GCABA).

**Subís la Providencia (PV) y la presentación (RE) en PDF → una IA los lee, detecta el escenario y te arma la notificación lista para Outlook** (asunto + destinatarios + cuerpo). Igual que cuando los pasás por el chat, pero como programa propio.

> Usa la IA **gratuita** de Google (Gemini). No requiere instalar nada ni saber programar.

---

## 🚀 Puesta en marcha (una sola vez, ~2 minutos)

### 1) Conseguir la clave gratis de Gemini
1. Entrá a **https://aistudio.google.com/apikey**
2. Iniciá sesión con tu cuenta de Google.
3. Tocá **“Create API key”** (Crear clave) y **copiala**.

> Es gratis. La capa gratuita alcanza de sobra para el uso diario de la oficina.

### 2) Cargar la clave en la app
1. Abrí **`index.html`** (doble clic → se abre en el navegador).
2. Abajo, en **⚙️ Clave de IA (Google Gemini)**, pegá la clave y tocá **“Guardar clave”**.

Listo. La clave queda guardada en tu navegador; no hay que volver a cargarla.

---

## 📝 Uso diario

1. Arrastrá a la app la **PV** y, si existe, el **RE** (podés soltar los dos juntos).
2. Tocá **“✨ Generar notificación”**.
3. En unos segundos aparece la notificación. Copiá con los botones **📋**:
   - **Destinatarios** → al campo *Para:* de Outlook
   - **Asunto** → al *Asunto*
   - **Cuerpo** → al cuerpo del mail
   (o **“Copiar todo”** de una).
4. Si algo quedó para ajustar, tenés dos formas:
   - **Editarlo directo** en pantalla antes de copiar, o
   - **Pedírselo a la IA por el chat** (abajo del resultado): escribí por ejemplo *"notificá solo a la empresa"*, *"la audiencia es virtual"* o *"sacá ese párrafo"* y lo rehace al instante, manteniendo el contexto de los documentos.

### 💬 Correcciones por chat (solo del caso actual)

Debajo del resultado hay un chat para ajustar **la notificación que estás viendo**: escribí por ejemplo *“notificá solo a la empresa”* o *“la audiencia es virtual”* y la rehace al instante. Estas correcciones aplican **solo a esa notificación** y no cambian nada permanente ni afectan a otros usuarios.

### 📐 Reglas permanentes (seguras)

Los formatos y reglas que valen siempre (los 9 escenarios, el espaciado, la incomparecencia, etc.) están **fijos en el programa**: iguales para todo el equipo y a salvo de cambios accidentales. Si aparece una regla nueva que debe aplicarse siempre, se actualiza el programa y se vuelve a publicar (no se editan desde la web, justamente por seguridad).

---

La IA combina todos los PDF: usa la **PV** para el escenario, las fechas y la modalidad, y el **RE** para los **datos de la empresa y los emails**. Reconoce los 9 escenarios (audiencia presencial/virtual con o sin presentación, cambio de fecha con o sin presentación, reserva de acta, nueva audiencia desde acta y resolución).

Si falta algún dato en los documentos, la IA lo marca con «FALTA: …» y lo aclara en una nota, en vez de inventarlo.

---

## 🔒 Privacidad

- Para leer los PDF, la app los envía a la **IA de Google (Gemini)**, igual que cuando subís un archivo a un chat de IA.
- La clave y los archivos **no se guardan** en ningún servidor propio: todo pasa entre tu navegador y Google.
- Si manejás documentación que **no puede salir de la oficina**, consultá antes con tu área de sistemas.

---

## ☁️ (Opcional) Publicarlo para el equipo con Vercel

Para que otros lo abran desde una URL en vez de un archivo:

1. Subí esta carpeta a un repositorio de GitHub.
2. En [vercel.com](https://vercel.com) → **Import Project** → elegí el repo → **Deploy** (detecta el `vercel.json`, deploy estático sin build).
3. Compartí la URL. Cada persona carga su propia clave de Gemini la primera vez.

```
├── index.html   ← toda la app (una sola pantalla)
├── vercel.json  ← deploy estático opcional
└── README.md
```

---

## ❓ Si algo no anda

- **“La clave de Gemini no es válida”** → revisá que la pegaste completa en ⚙️ (empieza con `AIza...`).
- **“Se alcanzó el límite gratuito”** → esperá unos minutos y reintentá. La web lee primero con el mejor modelo gratis
  (Gemini 4 Hydrogen, que permite unas 20 lecturas por día) y, cuando se agota o está saturado, sigue sola con los de
  respaldo (Gemini 3.8 Flash, 3.5 Flash…). Nunca usa modelos pagos.
- **No genera / error de red** → fijate que tengas internet y que la red de la oficina no bloquee `googleapis.com`.
- **Un PDF muy pesado** → si es muy grande, probá subir solo las páginas necesarias.
