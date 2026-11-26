# Guía: ventas de Scalechat → Supabase → Ads Command Center

> **Actualizado el 26/11/2026: ya no hace falta n8n.** Scalechat llama directamente a una
> función de Supabase (`registrar-venta`) desde el nodo **API externa** de un flujo. La
> función limpia los datos y guarda la venta en la tabla `ventas`. El resto de este
> documento (secciones 3 en adelante, con n8n) queda solo como alternativa.

## Camino recomendado (sin n8n)

```
Anuncio clic a WhatsApp (API oficial) → Scalechat guarda Ad ID
→ la IA valida la captura de pago → disparador de IA lanza el flujo "Venta confirmada"
→ nodo API externa (POST) → https://kuomsnjrvymjngvxwouj.supabase.co/functions/v1/registrar-venta?token=TU_TOKEN
→ tabla public.ventas → vista ventas_confirmadas → la app la lee cada pocos minutos
```

### Paso 1 · Crear el token (una vez)
Supabase → proyecto *Ventas por WhatsApp* → **Edge Functions → Secrets** (o *Project Settings →
Edge Functions*) → **Add new secret**: nombre `VENTAS_TOKEN`, valor un texto largo inventado
(por ejemplo, generado con `openssl rand -hex 24`). Sin ese secreto la función rechaza todo.

### Paso 2 · Nodo API externa en Scalechat
En el flujo que corre cuando la IA aprueba el pago:
- Método **POST** · URL `https://kuomsnjrvymjngvxwouj.supabase.co/functions/v1/registrar-venta?token=TU_TOKEN`
- Cuerpo JSON (los nombres son flexibles; la función entiende sinónimos):

```json
{
  "nombre_cliente": "{{nombre}}",
  "celular": "{{telefono}}",
  "producto": "{{producto-interes}}",
  "valor": "{{valor}}",
  "fecha_compra": "{{fecha_de_compra}}",
  "medio_pago": "{{banco}}",
  "numero_vendedor": "NÚMERO DE WHATSAPP API QUE VENDE",
  "pais": "{{country}}",
  "ad_id": "{{ad_id}}",
  "contact_id": "{{contact_id}}",
  "comprobante_url": "{{comprobante}}",
  "validado_por": "ia"
}
```

Lo que hace la función: valor `$89.900` → 89900; celular solo dígitos; si falta país lo
deduce del prefijo (+57 CO, +52 MX, +51 PE, +56 CL, +593 EC…) y la moneda del país; fecha
`26/11/2026` o ISO; `ad_id` solo dígitos; `venta_ref` = contacto + producto + día (un webhook
repetido no duplica). Guarda el JSON crudo en la columna `payload` para revisar el formato.
Respuestas: `200 {"ok":true,…}` · `401` token inválido · `400` sin valor legible (lista los
campos que llegaron).

### Paso 3 · Probar
```bash
curl -X POST "https://kuomsnjrvymjngvxwouj.supabase.co/functions/v1/registrar-venta?token=TU_TOKEN" -H "Content-Type: application/json" -d '{"nombre_cliente":"Prueba","celular":"+57 300 123 4567","producto":"Amigurumis","valor":"$92.000","ad_id":"120212345678901234","contact_id":"prueba-1"}'
```
Debe responder `"ok":true` con `valor: 92000, moneda: COP, pais: CO`. Luego borra la prueba en
Supabase (Table Editor → ventas) y, en la app, Configuración → Supabase → Sincronizar ahora.

### Paso 4 · La app (ya configurado)
Configuración → Fuentes de ventas → Supabase ya apunta a `ventas_confirmadas` con
`ad_id`, `valor`, `fecha_compra`, `producto`, `venta_ref` (dedup), `pais` y `moneda`.

---

# Anexo: versión con n8n (alternativa)

Objetivo: que cada venta cerrada por WhatsApp (embudo en Scalechat) quede escrita en
Supabase y que esta app la lea, la cruce con el anuncio de Facebook que la originó y la
muestre en el Dashboard (ventas, ingresos, ROAS y ganancia por anuncio/conjunto/campaña).

```
Anuncio de Facebook (clic a WhatsApp)
        │  Meta manda el "referral" con el ID del anuncio en el PRIMER mensaje
        ▼
Scalechat  ── guarda ad_id en el campo personalizado "Ad ID"
        │  ── embudo (IA + disparadores) ── pago confirmado
        │  ── Webhook (POST JSON)
        ▼
n8n  ── limpia los datos ── inserta/actualiza una fila en Supabase
        ▼
Supabase  tabla public.ventas
        ▼
Ads Command Center  ── lee la tabla cada pocos minutos (o "Sincronizar ahora")
        ── cruza ad_id con los anuncios cargados de Facebook
        ── atribuye la venta al período de presupuesto activo de ese anuncio
```

La pieza que lo hace posible es **`ad_id`**: el ID numérico del anuncio de Facebook.
Si la venta llega con ese dato, la app sabe exactamente a qué anuncio pertenece.

---

## 0. Lo que ya existe (revisado el 26/11/2026)

| Pieza | Estado |
|---|---|
| Scalechat: campos personalizados | Ya tienes `ad_id`, `valor`, `fecha_de_compra`, `banco`, `comprobante`, `precio-actual`, `producto-interes`, `nombre`. |
| Scalechat: disparadores | `captura_pago_h` (marca Comprador y lanza "AMI II [11] Captura recibida") y `comprobante_pago_marshmallows` (recopila valor → `comprobante`, método → `banco`). |
| Supabase | Proyecto **Ventas por WhatsApp** (`kuomsnjrvymjngvxwouj`, us-east-1), **sin tablas** todavía. |
| Ads Command Center | Lee Supabase con `SUPABASE_URL` + `SUPABASE_KEY` (ya puestas en EasyPanel) y un mapeo de columnas en **Configuración → Fuentes de ventas → Supabase**. Dedup por un id único. Atribuye por `ad_id` + fecha/hora. |

---

## 1. Facebook: que el anuncio entregue su ID a WhatsApp

1. Los anuncios deben ser **"Clic a WhatsApp"** (objetivo Interacción o Ventas, destino WhatsApp).
2. El número de WhatsApp del anuncio tiene que estar conectado a Scalechat por la **API oficial
   (WhatsApp Cloud)**. Por **QR / número personal no llega el referral**: Meta solo envía los
   datos del anuncio (`referral.source_id` = ID del anuncio, `ctwa_clid`, titular, URL) a
   números de la API oficial.
3. No hay nada más que configurar en Meta: el referral viene en el primer mensaje de cada
   persona que entra desde el anuncio.

> Para comprobarlo: entra por un anuncio real desde tu celular, escribe cualquier cosa y
> mira en Scalechat → Contactos que el campo **Ad ID** del contacto quedó lleno (un número
> largo, ej. `120212345678901234`). Si está vacío, el canal no es Cloud API o el anuncio no
> es de clic a WhatsApp.

---

## 2. Scalechat: capturar `ad_id` y avisar cuando hay venta

### 2.1 Guardar el ID del anuncio en el contacto
- Si el canal es Cloud API, Scalechat rellena **Ad ID** al entrar el contacto (es el campo que
  ya tienes). Verifica en un contacto de prueba.
- Si no se rellenara solo, en el **Flujo de entrada** añade una acción "Guardar variable" con
  el referral del mensaje al campo `ad_id` (el nombre exacto de la variable del referral
  depende de Scalechat; en su soporte pide "la variable del referral de Meta / ctwa").

### 2.2 Registrar la venta
Usa el flujo que ya se dispara con el pago: **"AMI II [11] Captura recibida"** (lo lanza el
disparador `captura_pago_h`). La validación la hace una persona en Hotmart, así que el
registro debe hacerse **cuando el humano confirma**, no cuando llega la captura. Dos formas:

- **Recomendada:** crea un flujo corto **"Venta confirmada"** y lánzalo desde la bandeja
  (botón de flujo) o con la etiqueta **Cliente**/etapa del Pipeline cuando valides el pago.
  Ese flujo hace: (1) pedir/guardar `valor`, `fecha_de_compra` y `producto-interes` si faltan;
  (2) **Webhook → n8n** con los datos del contacto; (3) añadir etiqueta `venta_registrada`.
- Alternativa automática: añade el Webhook al final de "Captura recibida" y marca la fila en
  Supabase como `estado = 'por_validar'`; cuando valides, cambias a `confirmada` (la app solo
  cuenta las confirmadas, ver §4).

### 2.3 El Webhook (nodo "Webhook" o "Petición HTTP" del flujo)
- Método **POST**, URL = la del Webhook de n8n (§3), cabecera `Content-Type: application/json`
  y una cabecera secreta `X-Token: <un-texto-largo>` para que nadie más pueda escribirte ventas.
- Cuerpo (JSON), usando las variables de Scalechat:

```json
{
  "contacto_id": "{{contact_id}}",
  "telefono": "{{telefono}}",
  "nombre": "{{nombre}}",
  "ad_id": "{{ad_id}}",
  "valor": "{{valor}}",
  "moneda": "COP",
  "pais": "CO",
  "producto": "{{producto-interes}}",
  "fecha_venta": "{{fecha_de_compra}}",
  "metodo_pago": "{{banco}}",
  "comprobante": "{{comprobante}}",
  "origen": "scalechat"
}
```

> `moneda` y `pais`: si vendes en varios países, usa el país del embudo (p. ej. el flujo
> de México manda `MXN`/`MX`) o derívalo del prefijo del teléfono en n8n (+57 → CO/COP,
> +52 → MX/MXN, +51 → PE/PEN, +56 → CL/CLP). La app convierte cada venta con su moneda.

---

## 3. n8n: recibir, limpiar y guardar en Supabase

Si no tienes n8n: en tu EasyPanel puedes crear un servicio desde la plantilla **n8n**
(gratis, abierto) con un dominio tipo `n8n.datibot.lat`. Guarda el workflow como
"Venta Scalechat → Supabase".

Nodos, en orden:

1. **Webhook** (Trigger) — método POST, ruta `venta-scalechat`, *Respond: When last node
   finishes*. Copia la **Production URL**: es la que va en Scalechat (§2.3).
2. **IF** — comprueba que `headers["x-token"]` sea tu texto secreto; si no, termina sin guardar.
3. **Code** (JavaScript) — normaliza los datos:

```js
const b = $json.body || $json;
const soloNumero = s => Number(String(s ?? '').replace(/[^0-9.,-]/g, '').replace(/\.(?=\d{3}(\D|$))/g, '').replace(',', '.')) || null;
const tel = String(b.telefono || '').replace(/\D/g, '');
const porPrefijo = { '57': ['CO','COP'], '52': ['MX','MXN'], '51': ['PE','PEN'], '56': ['CL','CLP'], '54': ['AR','ARS'], '1': ['US','USD'] };
let pais = b.pais || null, moneda = b.moneda || null;
if (!pais || !moneda) for (const p of Object.keys(porPrefijo).sort((a,c)=>c.length-a.length)) if (tel.startsWith(p)) { [pais, moneda] = porPrefijo[p]; break; }
const fecha = b.fecha_venta && !isNaN(Date.parse(b.fecha_venta)) ? new Date(b.fecha_venta).toISOString() : new Date().toISOString();
return [{ json: {
  scalechat_contact_id: String(b.contacto_id || tel),
  telefono: tel || null,
  nombre: b.nombre || null,
  ad_id: String(b.ad_id || '').replace(/\D/g, '') || null,
  valor: soloNumero(b.valor),
  moneda, pais,
  producto: b.producto || null,
  fecha_venta: fecha,
  metodo_pago: b.metodo_pago || null,
  comprobante_url: b.comprobante || null,
  origen: b.origen || 'scalechat',
  estado: 'confirmada'
}}];
```

4. **HTTP Request** — *upsert* en Supabase (así, si el webhook se repite, no duplica):
   - Método **POST**, URL `https://kuomsnjrvymjngvxwouj.supabase.co/rest/v1/ventas`
   - Cabeceras: `apikey: <SUPABASE_KEY secret>`, `Authorization: Bearer <SUPABASE_KEY secret>`,
     `Content-Type: application/json`, `Prefer: resolution=merge-duplicates,return=minimal`
   - Query: `on_conflict=scalechat_contact_id`
   - Body: el JSON del nodo Code.
   - (Si prefieres el nodo nativo **Supabase → Insert/Upsert**, usa las mismas credenciales.)
5. **Respond to Webhook** — `{"ok": true}`.

Prueba con **"Listen for test event"** y un `curl`:

```bash
curl -X POST "https://n8n.datibot.lat/webhook-test/venta-scalechat" -H "Content-Type: application/json" -H "X-Token: TU_SECRETO" -d '{"contacto_id":"prueba-1","telefono":"+573001234567","nombre":"Prueba","ad_id":"120212345678901234","valor":"89.900","producto":"Amigurumis","fecha_venta":"2026-11-26T15:30:00-05:00"}'
```

---

## 4. Supabase: la tabla `ventas`

Ejecuta esto una vez en **SQL Editor** del proyecto *Ventas por WhatsApp*:

```sql
create table public.ventas (
  id                   uuid primary key default gen_random_uuid(),
  creado_en            timestamptz not null default now(),
  fecha_venta          timestamptz not null default now(),
  scalechat_contact_id text unique,            -- dedup: una fila por venta/contacto
  telefono             text,
  nombre               text,
  ad_id                text,                   -- ID del anuncio de Facebook (texto, sin notación científica)
  valor                numeric(14,2) not null,
  moneda               text default 'COP',     -- COP, MXN, PEN, CLP, USD…
  pais                 text,                   -- CO, MX, PE, CL…
  producto             text,
  metodo_pago          text,
  comprobante_url      text,
  origen               text default 'scalechat',
  estado               text default 'confirmada' check (estado in ('por_validar','confirmada','anulada'))
);
create index ventas_ad_id_idx on public.ventas (ad_id);
create index ventas_fecha_idx on public.ventas (fecha_venta);
alter table public.ventas enable row level security;   -- sin políticas: solo la clave secret (service_role) lee/escribe

-- Vista que la app lee (solo confirmadas):
create view public.ventas_confirmadas as
  select id, fecha_venta, ad_id, valor, moneda, pais, producto, scalechat_contact_id
  from public.ventas where estado = 'confirmada';
```

Reglas:
- **`ad_id` es texto.** Si lo guardas como número, Postgres/Sheets lo convierten a
  `1.2021E+17` y deja de coincidir con Facebook.
- RLS activado y sin políticas = nadie puede leer con la clave pública; n8n y la app usan la
  clave **secret/service_role**, que la salta. Esa clave solo vive en n8n y en EasyPanel.
- Si una venta se anula, cambia `estado` a `anulada` (o bórrala) y en la app pulsa
  "Borrar importadas y volver a traer" en Configuración → Supabase.

---

## 5. Ads Command Center: leer la tabla y cruzar con los anuncios

1. **EasyPanel → servicio `anuncios` → Environment** (ya está):
   `SUPABASE_URL=https://kuomsnjrvymjngvxwouj.supabase.co` y `SUPABASE_KEY=<secret>`.
2. **App → Configuración → 🔗 Conectar Business**: conecta cada Business y pulsa
   **Recargar anuncios de Facebook**. Sin esto la app no conoce los anuncios y la venta
   quedaría "sin anuncio".
3. **App → Configuración → 📥 Fuentes de ventas → Supabase**:

   | Campo | Valor |
   |---|---|
   | Nombre de la tabla | `ventas_confirmadas` (o `ventas` si quieres ver también las por validar) |
   | Columna ID del anuncio | `ad_id` |
   | Columna valor de venta | `valor` |
   | Columna fecha/hora | `fecha_venta` |
   | Columna producto | `producto` |
   | Columna id único (dedup) | `scalechat_contact_id` (o `id`) |
   | Columna país | `pais` |
   | Columna moneda | `moneda` |

   Pulsa **Probar** (debe listar filas) y luego **Sincronizar ahora**.
4. **Business por fuente**: si cada Business vende un producto distinto, asigna la fuente
   Supabase al Business correcto para que las ventas sin `ad_id` se repartan bien.
5. A partir de ahí la app sincroniza sola cada pocos minutos (más espaciado de noche).
   Cada venta con `ad_id` se atribuye al **período de presupuesto** activo de ese anuncio a
   la hora de la venta: así el ROAS que ves es el del presupuesto que tenías puesto en ese
   momento.

---

## 6. Prueba de punta a punta (15 minutos)

1. Inserta una venta de prueba en Supabase con el `ad_id` de un anuncio activo real:
   ```sql
   insert into public.ventas (scalechat_contact_id, ad_id, valor, moneda, pais, producto)
   values ('prueba-1', '<ad_id real>', 89900, 'COP', 'CO', 'Amigurumis');
   ```
2. En la app: Configuración → Supabase → **Sincronizar ahora** → debe decir "1 insertada".
3. Dashboard: la venta aparece en el anuncio, suben Ventas e Ingresos, baja el Costo/venta.
4. Borra la prueba: `delete from public.ventas where scalechat_contact_id = 'prueba-1';` y en
   la app "Borrar importadas y volver a traer".
5. Después, una venta real desde WhatsApp: entra por el anuncio, simula el pago, confirma
   → en 1–3 minutos aparece sola.

---

## 7. Errores típicos

| Síntoma | Causa | Arreglo |
|---|---|---|
| La venta aparece como "(sin anuncio)" | `ad_id` vacío o el anuncio no está cargado | Revisa que el campo Ad ID se llene (canal Cloud API) y pulsa Recargar Facebook |
| "Sin período" al sincronizar | El anuncio existe pero no tiene período abierto (nunca se cargó su presupuesto) | Recargar Facebook; la próxima sincronización la atribuye |
| Probar devuelve 0 filas / error 401 | Clave incorrecta o RLS con clave pública | Usa la clave **secret** en `SUPABASE_KEY` |
| Ventas duplicadas | Webhook repetido sin upsert | Usa `on_conflict=scalechat_contact_id` + `Prefer: resolution=merge-duplicates` |
| `ad_id` tipo `1.2E+17` | Columna numérica o paso por Google Sheets | Columna `text`; en Sheets formato "Texto sin formato" |
| Valor mal leído (89.9 en vez de 89.900) | Separador de miles | El nodo Code lo normaliza; manda el valor sin símbolos cuando puedas |
