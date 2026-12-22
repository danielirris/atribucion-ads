# Bots "Karina · 100 moldes de tricotín": lo que te toca hacer

Bots con la plantilla: DIANA 1, DIANA 2, DIANA 3, CAROLINA 1, CAROLINA 2, CAROLINA 4, JHULIANA 1, JHULIANA 2.
No se tocan: CAROLINA 3 (Amigurumis) ni SARHA.

---

## Paso 0 · Activar los flujos (solo en 6 bots)
DIANA 1 y DIANA 2 ya están activos. En **CAROLINA 1, CAROLINA 2, CAROLINA 4, DIANA 3, JHULIANA 1 y JHULIANA 2** los flujos quedaron en **borrador**. El bot no contesta hasta que hagas esto.

⚠️ Hazlo solo en los bots cuyo WhatsApp ya está listo para vender. Desde ese momento Karina le contesta a **cualquiera** que escriba a ese número.

En cada bot:
1. Menú izquierdo → **Flujos**.
2. En cada tarjeta que empieza por **COD** (son 9: [1], [2], [3], [5], [6], [6b], [7], [8] y [10]), pulsa el ícono **▶ "Activar flujo"**. Debe cambiar a **Activo**.
   En DIANA 3 ya está activo `COD [10] Humano`.
3. En la tarjeta **COD [1] Principal**, pulsa la **⭐ "Marcar como flujo de entrada"**. Debe aparecer la etiqueta **"★ Flujo de entrada"**.
4. **No actives** `VENTA Registrar en Supabase`: es un borrador viejo que ya no se usa.
5. La secuencia **COD Recordatorio pago** ya está activa, no hay que tocarla.

---

## Paso 6 · Token de ventas (para que cada venta llegue al Dashboard)

El token es una contraseña compartida entre Scalechat y Supabase. Tiene que ser **exactamente el mismo** en los dos lados.

### 6.1 Ten el token a la mano
- Si guardaste el valor que pusiste en Supabase como `VENTAS_TOKEN`, úsalo.
- Si no lo guardaste, Supabase no te deja volver a verlo. Crea uno nuevo:
  1. Entra a supabase.com → proyecto **Ventas por WhatsApp** → menú **Edge Functions** → pestaña **Secrets**.
  2. Busca `VENTAS_TOKEN` → **Edit** (o bórralo y créalo de nuevo con el mismo nombre).
  3. Pega un valor largo y sin espacios. Por ejemplo, genera una contraseña de 32 caracteres en tu gestor de contraseñas.
  4. **Save**. Copia ese valor; lo vas a pegar 8 veces.

### 6.2 Pégalo en cada uno de los 8 bots
En Scalechat, con el bot seleccionado abajo a la izquierda:
1. Menú izquierdo → **Campos personalizados**.
2. Baja a la segunda sección, **Campos de Bot** ("Variables globales con un valor fijo para toda la organización").
3. Botón **Añadir**.
4. **Nombre:** `token-ventas`
5. **Valor:** pega el token.
6. Guarda. Debajo del nombre debe aparecer exactamente **`{{token-ventas}}`**. Si aparece con guion bajo (`{{token_ventas}}`), avísame y lo ajusto.

Repite en los 8 bots. Cambia de bot con el selector de abajo a la izquierda y fíjate en el nombre antes de guardar.

### 6.3 Comprobar
Cuando lo tengas en DIANA 2, haz una prueba de punta a punta. Avísame y reviso que la venta llegó a Supabase con su país.

---

## Paso 6b · Webhook de imágenes (para que se verifiquen los comprobantes)
Sin esto el bot a veces no "ve" la foto del comprobante. DIANA 2 ya lo tiene.
En cada bot: **Ajustes → Webhook de imágenes** → pega su URL (cambia `TU_TOKEN` por el mismo valor de `token-ventas`) → **Guardar**.

| Bot | URL |
|---|---|
| DIANA 1 | `https://kuomsnjrvymjngvxwouj.supabase.co/functions/v1/verificar-comprobante?webhook=1&bot=DIANA1&token=TU_TOKEN` |
| DIANA 3 | `https://kuomsnjrvymjngvxwouj.supabase.co/functions/v1/verificar-comprobante?webhook=1&bot=DIANA3&token=TU_TOKEN` |
| CAROLINA 1 | `https://kuomsnjrvymjngvxwouj.supabase.co/functions/v1/verificar-comprobante?webhook=1&bot=CAROLINA1&token=TU_TOKEN` |
| CAROLINA 2 | `https://kuomsnjrvymjngvxwouj.supabase.co/functions/v1/verificar-comprobante?webhook=1&bot=CAROLINA2&token=TU_TOKEN` |
| CAROLINA 4 | `https://kuomsnjrvymjngvxwouj.supabase.co/functions/v1/verificar-comprobante?webhook=1&bot=CAROLINA4&token=TU_TOKEN` |
| JHULIANA 1 | `https://kuomsnjrvymjngvxwouj.supabase.co/functions/v1/verificar-comprobante?webhook=1&bot=JHULIANA1&token=TU_TOKEN` |
| JHULIANA 2 | `https://kuomsnjrvymjngvxwouj.supabase.co/functions/v1/verificar-comprobante?webhook=1&bot=JHULIANA2&token=TU_TOKEN` |

Cómo se verifica un comprobante: la foto llega a la función `verificar-comprobante` (Supabase) → OpenAI GPT-4o la lee
(monto, moneda, a quién se pagó, referencia) → el código valida que el pago fue a nuestras cuentas, calcula el nivel 1–7
con la tabla del país y registra la venta → el bot envía UN solo mensaje con el contenido de ese nivel.

## Paso 4 · Facebook CAPI (Pixel + token de Meta), en cada bot
Sin esto, los eventos Lead, InitiateCheckout y Purchase **no llegan a Meta**.
1. Scalechat → **Ajustes → Integraciones** → Facebook / Conversions API.
2. Pega el **Pixel ID** y el **token de acceso de Conversions API**. Salen de Meta Events Manager → tu Pixel → Configuración → "Generar token de acceso".
3. Guarda. Repite en los 8 bots, con el Pixel que corresponda a la cuenta publicitaria de cada uno.

## Paso 5 · Notificaciones (Telegram)
Ya lo hiciste en CAROLINA. Falta en los otros bots: **Ajustes → Notificaciones** → token del bot de Telegram y chat → **Guardar notificaciones**.
De ahí dependen los avisos de comprobante recibido, de México y Argentina (sin cuenta todavía) y de "quiere hablar con una persona".

## Paso 7 · Reactivar tu chat de prueba en DIANA 2
Tu número quedó **en pausa** porque en la prueba se activó "pasar a humano".
**Bandeja** → abre tu chat → botón **Reactivar el bot**. Para empezar la prueba desde cero, en **Contactos** quítale a tu contacto las etiquetas Bienvenida, Comprometido, Entregado y Quiere_humano.

## Paso 8 · Limpieza (opcional)
Puedes borrar desde **Flujos**:
- En DIANA 2: los borradores `TMP tag id` y `TMP formato condicion`.
- En CAROLINA 1, CAROLINA 2, CAROLINA 4, DIANA 3, JHULIANA 1 y JHULIANA 2: el borrador `VENTA Registrar en Supabase`.

En esos 6 bots también puedes borrar el disparador `comprobante_venta` (**Disparadores IA**). Ya quedó apagado.

## Pendientes de contenido (cuando los tengas)
- **Cuenta de México y de Argentina:** me las pasas y las cargo en los 8 bots.
- **PDF de moldes y video:** súbelos **solo en DIANA 2** (flujos Principal, Entrega y Video). Después los copio a los otros 7.
- **Archivos de los bonos y link del grupo** del nivel 7.
- **Revisar cada mes** las escaleras de Argentina (ARS) y Venezuela (Bs), porque esas monedas se mueven rápido.
