# Aprendizajes para la skill "embudo-scalechat-ia"
Proyecto: Karina · 100 moldes de tricotín (7 países, 8 bots). Noviembre 2026.
Pega cada sección en la parte de la skill que corresponda. Los datos propios del producto (cuentas, precios) van en `FICHA_<producto>.md`, no en la skill.

---

## 1. Cobro por país con escalera de niveles
- Un solo flujo de cobro con **router** `field: country`, `op: equals` (acepta `CO|Colombia|colombia`). Una rama por país: VE, MX, CO, CL, EC, PE, AR + rama por defecto que pregunta el país.
- Precio en **niveles 1–7** por país (aporte consciente). El nivel lo decide el monto pagado, no la clienta.
- Países sin cuenta todavía (MX, AR): la rama dice que una asesora le pasa los datos y **notifica al admin**.
- Monedas que se mueven rápido (VES, ARS): revisar la escalera cada mes.

## 2. Plantilla y clonado a varios bots
- Generar los flujos con un **script generador** (`plantilla.py` + `ids_<bot>.json`) e importarlos con `importar_flujo_json`. No copiar a mano por la interfaz.
- **IDs de etiquetas por bot:** `crear_flujo` temporal con `add_tag` por NOMBRE → `exportar_flujo_json` → leer los `tagId` → sobrescribir. **IDs de secuencias:** sale de la URL al abrir la secuencia en la interfaz.
- Importar siempre con el **mismo nombre** (si no, duplica). Para flujos activos: `sobrescribir` + `confirm: true` + `confirmActive: true`. Scalechat guarda copia en el historial.
- **Verificar por script** que lo importado es idéntico a la plantilla (comparar JSON, prompt y disparadores), sobre todo si un subagente hizo la importación.
- **No activar flujos en bloque desde Claude.** Cada número sale en vivo cuando la dueña decide: ella pulsa ▶ en cada flujo y ⭐ "flujo de entrada" en el Principal.
- Navegar por la interfaz: en la URL, `?org=<id>` manda sobre el selector de bot. Usar una pestaña propia, porque la dueña trabaja en otra.

## 3. Campos de bot (variables globales)
- Un valor fijo para todo el bot (p. ej. una contraseña compartida) va en **Campos personalizados → sección "Campos de Bot"**, no en campos de contacto.
- Se usa como `{{nombre-del-campo}}`. Revisar que quede con guion (`{{token-ventas}}`) y no con guion bajo.

## 4. Verificación automática de comprobantes
- **La IA de Scalechat NO ve imágenes:** el registro dice "IA (text)". Un disparador de IA no puede leer el monto de un comprobante.
- **Solución:** el flujo "Pagó" llama con un nodo **API externa** (`http_request`) a una función propia (Supabase Edge Function). Esa función:
  1. descarga la imagen;
  2. la lee con un modelo de visión (GPT-4o con `json_schema`: monto, moneda, destinatario, referencia, estado);
  3. con **código fijo, no con la IA**, valida que se pagó a nuestras cuentas y calcula el nivel;
  4. registra la venta;
  5. responde **texto plano**.
- **Respuestas de la función:** `1`…`7` · `MENOR` · `OTRA_CUENTA` · `DUPLICADO` · `NO_COMPROBANTE` · `REVISAR`.
- **Cómo se usan en el flujo:**
  - `saveTo` del nodo guarda la respuesta tal cual.
  - Las condiciones comparan `variable nivel_verificado eq "4"`.
  - Cada nivel lleva a un mensaje con su contenido → etiqueta Pagó → baja de la secuencia → evento Purchase → aviso al admin.
- **`{{ultima_imagen}}` a veces llega VACÍA.** Doble respaldo:
  - esperar 4 s antes de llamar a la función;
  - activar **Ajustes → Webhook de imágenes** apuntando a la misma función. El POST trae `{event, phone, contactName, imageUrl, caption, conversationId, channel, timestamp}`. La función guarda la foto por celular y, si la variable llega vacía, usa la última foto de ese número (últimos 15 min).
- **Duplicados:** se detectan por la referencia del comprobante. El mismo comprobante enviado desde OTRO número responde `DUPLICADO`. En las pruebas, borrar las ventas de prueba o usar comprobantes nuevos.
- **Seguridad:** la función exige una contraseña (`{{token-ventas}}` en el cuerpo). Los secretos (contraseña, API key de OpenAI) los pone la dueña en Supabase → Edge Functions → Secrets. Claude nunca los escribe ni los repite.
  - Ojo: si la contraseña va en la URL del webhook, queda escrita en los registros de Supabase.

## 5. Mensajes mínimos (preferencia de la dueña: "ENTRE MENOS MENSAJE MEJOR")
- Al pagar: **un solo mensaje** con el contenido de su nivel. Sin "recibido", sin "verificando", sin tip.
- El disparador `comprobante_valido` NO pide datos. Su instrucción termina en: "al usarlo NO escribas ningún texto (el flujo verifica el pago y le envía su contenido)".
- **El prompt NO basta para callar a la IA.** Aunque decía "NO escribas ningún texto", el nodo IA escribía "¡Comprobante recibido y validado! 🎉" antes de verificar (incluso cuando después salía `DUPLICADO`).
  - **Solución determinista:** en el enrutador del Principal, una ruta ANTES de las de IA: etiqueta `Entregado` **Y** "Tipo de último mensaje = Imagen" → los nodos de verificación van directo en el Principal (sin pasar por la IA).
  - Formato JSON de esa fila: `{"op": "in", "field": "message_type", "values": ["image"]}`, con `"match": "all"` en la ruta.
  - Otros campos del enrutador que existen: `last_message` (último mensaje contiene), `variable`, `has_purchase`, `channel`, `source`, `ad_id`, `hour`, `weekday`, `interacted_24h`, `cf:<campo>`.
  - Regla general: si la IA no debe hablar en un caso concreto, sácalo de la IA con el enrutador; no confíes en el prompt.
- Botones en **MAYÚSCULA SOSTENIDA** y de 20 caracteres o menos.

## 6. Avisos a Telegram
- Las notificaciones de Scalechat (Ajustes → Notificaciones) **no fueron confiables**. Funcionó mandar el aviso **directo desde la función** (`sendPhoto` con la foto del comprobante; si falla, `sendMessage`).
  - Contenido del aviso: resultado, bot, nombre, celular, monto, producto y país completo.
- **Error típico:** `403 "the bot can't send messages to the bot"` = en el chat id se puso el número del bot, que es el número antes de los dos puntos del token.
  - El chat id correcto sale de **@userinfobot**. En un grupo empieza con `-100…`.
  - Hay que enviarle `/start` al bot antes de la primera prueba.
- Crear el bot: **@BotFather** → `/newbot` → nombre → usuario terminado en `bot` → copiar el token.

## 7. Pixel / Conversions API (Meta) con Scalechat
**Requisitos**
- El número debe estar en **API oficial (Cloud)**. Por QR no hay atribución a anuncios.
- Solo se atribuyen chats que empiezan en un anuncio **Click-to-WhatsApp** (traen `ctwa_clid`).
- **Scalechat no envía a Meta los eventos de chats sin `ctwa_clid`.** El diagnóstico lo dice: "NO se envía a Meta: este contacto NO vino de un anuncio". Por eso **no se puede probar el Pixel sin un clic real en un anuncio**.
- Meta permite **un solo conjunto de datos por Página** para mensajería. Para vender nichos distintos, mejor una Página por nicho. Cambiar el conjunto de una Página no pasa el historial y deja ciegas las campañas viejas.

**Crear el conjunto de datos (desde el portafolio comercial, no desde la cuenta publicitaria)**
1. business.facebook.com → **Configuración** → elegir el portafolio que tiene la Página, el WhatsApp y las cuentas publicitarias.
2. **Orígenes de datos → Conjuntos de datos y píxeles → Agregar** → nombre → **Crear**. Al crear se aceptan las Condiciones de las herramientas empresariales de Meta: pedir confirmación.
3. Meta pide de una vez qué **cuentas publicitarias** conectar.
4. En Configuración del negocio, "Conectar activos" del conjunto **solo deja cuentas publicitarias**. La Página se liga desde **Administrador de eventos → Conectar datos → Mensajes → Página de Facebook**.
   - Desde la vista de una cuenta publicitaria, "Mensajes" sale gris: entrar por el portafolio.
   - Si la Página no aparece en esa lista, puede estar ligada a otro conjunto (incluso de otro portafolio). La interfaz no muestra a cuál.
5. **Token:** Administrador de eventos → el conjunto → **Configuración → API de conversiones → Generar token de acceso**. Lo genera y guarda la dueña.

**Conectar en Scalechat (cada bot)**
- Ajustes → **Integraciones → Seguimiento de Conversiones de Facebook → Conectar**:
  - **Pixel** = ID del conjunto;
  - **Token CAPI**;
  - **ID de la Página** (obligatorio para WhatsApp; sin él Meta rechaza con código 100);
  - **Origen del evento**: vacío;
  - **Código de prueba**: opcional, y hay que **borrarlo después** o los eventos no cuentan.
- Los flujos ya llevan los bloques **Evento Facebook (CAPI)**: Lead en el primer mensaje, InitiateCheckout al mostrar el pago, Purchase al verificar.
  - Mejora pendiente: el Purchase va con valor fijo de 4 USD; conviene enviar el valor real del nivel.
- Error **"sin página asociada al conjunto de datos" (código 100)**: la Página no está ligada al conjunto. Si la interfaz no deja ligarla, hay que escribir a Soporte de Meta.

**Cómo probar**
- **Probar eventos** de Meta solo ofrece "Sitio web" u "Offline": no muestra eventos de mensajería.
- **Prueba de conexión (gratis):** después de guardar, el diagnóstico ya no dice "falta conectar Facebook CAPI".
- **Prueba real:**
  1. Anuncio Click-to-WhatsApp (en "Seguimiento" del anuncio, marcar el conjunto).
  2. Celular que **nunca** le haya escrito al bot.
  3. Clic en el anuncio → flujo completo → comprobante.
  4. `diagnosticar_conversacion` con ese número.
  5. Revisar la pestaña **Resumen** del conjunto en unos 20 min.

## 8. Diagnóstico (la herramienta más útil)
- `diagnosticar_conversacion(teléfono)` muestra la **Ruta del bot** paso a paso:
  - rama del enrutador y qué respondió la IA;
  - resultado del nodo API externa (`{nivel_verificado} = 4`);
  - condiciones;
  - si cada **Evento Facebook** se envió a Meta o por qué no;
  - secuencias y ventas.
- Usarla SIEMPRE antes de cambiar algo. El número de la prueba se puede sacar de la tabla de ventas de Supabase.
- El **Lead** solo se dispara en el primer mensaje de un contacto NUEVO. Para pruebas, usar números que nunca hayan escrito.

## 9. Reglas de trabajo con la dueña
- Nada que genere cobro sin su aprobación explícita.
- Claude nunca escribe contraseñas, tokens ni API keys. La dueña los pega donde van y no se repiten en el chat.
- Aceptar términos, crear conjuntos o borrar datos: preguntar antes, cada vez.
- Con varios Chrome conectados, preguntar en cuál trabajar. Meta y Scalechat pueden estar en navegadores distintos.
