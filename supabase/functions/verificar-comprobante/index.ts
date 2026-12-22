// verificar-comprobante — la llama el flujo "COD [7] Pagó" de Scalechat (nodo API externa) con la
// imagen que mandó la clienta ({{ultima_imagen}}). Lee el comprobante con visión (OpenAI), valida que
// el pago fue a NUESTRAS cuentas, calcula el nivel (1–7) con la escalera del país, registra la venta en
// public.ventas y responde TEXTO PLANO que el flujo compara en sus condiciones:
//   "1".."7"       → nivel pagado (el flujo envía los bonos de ese nivel)
//   MENOR          → pagó menos que el mínimo de su país
//   OTRA_CUENTA    → el comprobante muestra otro destinatario
//   DUPLICADO      → ese comprobante ya lo usó otra persona
//   NO_COMPROBANTE → la imagen no es un comprobante / no se lee
//   REVISAR        → no se puede decidir solo (país sin cuenta, transacción rechazada, error) → humano
//
// Seguridad: exige VENTAS_TOKEN en el campo "token" del cuerpo (variable de bot {{token-ventas}}).
// Secretos: VENTAS_TOKEN, OPENAI_API_KEY (los pone el dueño en Supabase → Edge Functions → Secrets).

const SUPABASE_URL = Deno.env.get("SUPABASE_URL")!;
const SERVICE_KEY = Deno.env.get("SUPABASE_SERVICE_ROLE_KEY")!;
const TOKEN = Deno.env.get("VENTAS_TOKEN") ?? "";
const OPENAI_KEY = Deno.env.get("OPENAI_API_KEY") ?? "";
const MODELO = Deno.env.get("VISION_MODEL") ?? "gpt-4o";

type Json = Record<string, unknown>;
const texto = (status: number, body: string) =>
  new Response(body, { status, headers: { "content-type": "text/plain; charset=utf-8" } });

// ---------------- Reglas de negocio ----------------
const ESCALERA: Record<string, number[]> = {
  CO: [12000, 19000, 25000, 32000, 40000, 50000, 65000],
  PE: [10, 15, 20, 25, 35, 45, 60],
  EC: [4, 5, 7, 9, 11, 14, 18],
  CL: [4500, 7000, 9500, 12000, 15000, 19000, 24000],
  MX: [87, 135, 180, 230, 290, 360, 470],
  VE: [2800, 3800, 4700, 6500, 8500, 10500, 14000], // bolívares
  AR: [5000, 8000, 10500, 13500, 17000, 21000, 27000],
};
const MONEDA_DE: Record<string, string> = { CO: "COP", PE: "PEN", EC: "USD", CL: "CLP", MX: "MXN", VE: "VES", AR: "ARS" };
const PAIS_DE_MONEDA: Record<string, string> = { COP: "CO", PEN: "PE", CLP: "CL", MXN: "MX", VES: "VE", VEF: "VE", ARS: "AR" };
// Cuentas donde se recibe el dinero. Basta con que coincida un nombre o una terminación.
const DESTINOS: Record<string, { nombres: string[]; numeros: string[]; claves: string[] }> = {
  CO: { nombres: ["garay"], numeros: ["6936"], claves: ["copa2025"] },
  PE: { nombres: ["gianfranco"], numeros: ["8682"], claves: [] },
  EC: { nombres: ["joshue", "gruezo"], numeros: ["1629"], claves: [] },
  VE: { nombres: ["andres acosta", "acosta"], numeros: ["2177", "6242"], claves: [] },
  CL: { nombres: ["garay"], numeros: ["13262377", "530050165"], claves: ["global66"] },
  MX: { nombres: [], numeros: [], claves: [] }, // sin cuenta todavía
  AR: { nombres: [], numeros: [], claves: [] }, // sin cuenta todavía
};
const PREFIJOS: [string, string][] = [["593", "EC"], ["57", "CO"], ["52", "MX"], ["51", "PE"], ["56", "CL"], ["54", "AR"], ["58", "VE"]];

const norm = (s: string | null | undefined) =>
  (s ?? "").normalize("NFD").replace(/[̀-ͯ]/g, "").toLowerCase().trim();
const digitos = (s: string | null | undefined) => (s ?? "").replace(/\D/g, "");
const limpio = (v: unknown) => {
  const s = v === undefined || v === null ? "" : String(v).trim();
  return !s || /^\{\{.*\}\}$/.test(s) || ["null", "undefined"].includes(s.toLowerCase()) ? null : s;
};

function paisDeContacto(country: string | null, celular: string | null): string | null {
  const c = norm(country);
  const nombres: Record<string, string> = { colombia: "CO", peru: "PE", ecuador: "EC", chile: "CL", mexico: "MX", venezuela: "VE", argentina: "AR" };
  if (/^[a-z]{2}$/.test(c) && ESCALERA[c.toUpperCase()]) return c.toUpperCase();
  if (nombres[c]) return nombres[c];
  const d = digitos(celular);
  for (const [p, iso] of PREFIJOS) if (d.startsWith(p)) return iso;
  return null;
}

function nivel(pais: string, monto: number): number {
  const esc = ESCALERA[pais];
  let n = 0;
  esc.forEach((tope, i) => { if (monto >= tope) n = i + 1; });
  return n; // 0 = menor al mínimo
}

// ---------------- Visión ----------------
const ESQUEMA = {
  name: "comprobante",
  strict: true,
  schema: {
    type: "object",
    additionalProperties: false,
    properties: {
      es_comprobante: { type: "boolean", description: "true si la imagen es un comprobante/captura de un pago o transferencia" },
      legible: { type: "boolean", description: "true si el monto se lee con claridad" },
      monto: { type: ["number", "null"], description: "Monto pagado, como número sin separadores de miles. 32.000 COP → 32000; S/ 25,50 → 25.5" },
      moneda: { type: ["string", "null"], description: "Código ISO: COP, PEN, USD, CLP, MXN, VES o ARS" },
      banco_origen: { type: ["string", "null"], description: "App o banco desde donde se pagó (Nequi, Yape, BCP, Pichincha, Global66, Pago Móvil, SPEI…)" },
      destinatario_nombre: { type: ["string", "null"], description: "Nombre de quien RECIBE el dinero, tal cual aparece (puede venir enmascarado)" },
      destinatario_cuenta: { type: ["string", "null"], description: "Número, celular, cuenta, llave o alias de quien RECIBE, tal cual aparece" },
      referencia: { type: ["string", "null"], description: "Número de operación, aprobación o referencia" },
      fecha: { type: ["string", "null"], description: "Fecha y hora del pago tal cual aparece" },
      estado: { type: "string", enum: ["exitosa", "pendiente", "rechazada", "desconocido"] },
    },
    required: ["es_comprobante", "legible", "monto", "moneda", "banco_origen", "destinatario_nombre", "destinatario_cuenta", "referencia", "fecha", "estado"],
  },
};

async function leerComprobante(imagenUrl: string, paisHint: string | null): Promise<Json> {
  const img = await fetch(imagenUrl);
  if (!img.ok) throw new Error(`No se pudo descargar la imagen (${img.status})`);
  const tipo = (img.headers.get("content-type") ?? "image/jpeg").split(";")[0];
  const bytes = new Uint8Array(await img.arrayBuffer());
  if (bytes.length > 15_000_000) throw new Error("Imagen demasiado grande");
  let bin = "";
  for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  const dataUrl = `data:${tipo.startsWith("image/") ? tipo : "image/jpeg"};base64,${btoa(bin)}`;

  const pista = paisHint
    ? `La persona escribe desde ${paisHint} (moneda local ${MONEDA_DE[paisHint]}). Si el símbolo es "$" y no se aclara la moneda, usa ${MONEDA_DE[paisHint]}.`
    : "Si la moneda es ambigua, dedúcela por el banco o la app.";
  const r = await fetch("https://api.openai.com/v1/chat/completions", {
    method: "POST",
    headers: { Authorization: `Bearer ${OPENAI_KEY}`, "Content-Type": "application/json" },
    body: JSON.stringify({
      model: MODELO,
      temperature: 0,
      response_format: { type: "json_schema", json_schema: ESQUEMA },
      messages: [
        { role: "system", content: "Eres un verificador de comprobantes de pago de Latinoamérica. Extraes datos de la imagen sin inventar nada: si un dato no aparece, devuelves null." },
        { role: "user", content: [
          { type: "text", text: `Analiza este comprobante. ${pista} Distingue bien entre quien ENVÍA y quien RECIBE el dinero.` },
          { type: "image_url", image_url: { url: dataUrl, detail: "high" } },
        ] },
      ],
    }),
  });
  if (!r.ok) throw new Error(`OpenAI respondió ${r.status}: ${(await r.text()).slice(0, 200)}`);
  const j = await r.json();
  return JSON.parse(j.choices[0].message.content);
}

function validarDestino(pais: string, v: Json): "ok" | "no_visible" | "otra" {
  const d = DESTINOS[pais];
  const nombre = norm(v.destinatario_nombre as string);
  const cuenta = norm(v.destinatario_cuenta as string);
  const nums = digitos(v.destinatario_cuenta as string);
  const banco = norm(v.banco_origen as string);
  if (!nombre && !cuenta) return d.claves.some((k) => banco.includes(k)) ? "ok" : "no_visible";
  const coincide =
    d.nombres.some((n) => nombre.includes(n)) ||
    d.numeros.some((n) => nums.endsWith(n) || nums.includes(n)) ||
    d.claves.some((k) => cuenta.includes(k) || banco.includes(k));
  return coincide ? "ok" : "otra";
}

// ---------------- Supabase ----------------
const sb = (path: string, init: RequestInit = {}) =>
  fetch(`${SUPABASE_URL}/rest/v1/${path}`, {
    ...init,
    headers: { apikey: SERVICE_KEY, Authorization: `Bearer ${SERVICE_KEY}`, "Content-Type": "application/json", ...(init.headers ?? {}) },
  });

// Webhook de imágenes de Scalechat (Ajustes → Webhook de imágenes): guarda cada foto con su celular.
// URL a configurar: …/verificar-comprobante?webhook=1&token=<VENTAS_TOKEN>&bot=<nombre>
async function guardarImagen(req: Request, url: URL): Promise<Response> {
  if (url.searchParams.get("token") !== TOKEN) return texto(401, "no");
  let p: Json = {};
  const tipo = req.headers.get("content-type") ?? "";
  try {
    p = tipo.includes("form") ? Object.fromEntries((await req.formData()).entries()) as Json : await req.json();
  } catch { return texto(400, "no"); }
  const planos: [string, string][] = [];
  const recorrer = (o: unknown, pref = "") => {
    if (o && typeof o === "object") for (const [k, v] of Object.entries(o as Json)) recorrer(v, pref ? `${pref}.${k}` : k);
    else if (o !== null && o !== undefined) planos.push([pref, String(o)]);
  };
  recorrer(p);
  const img = planos.find(([k, v]) => /^https?:\/\//.test(v) && (/imag|url|media|file|link/i.test(k) || /\.(jpe?g|png|webp|heic)(\?|$)|inbound|r2\.dev/i.test(v)))?.[1];
  const tel = planos.find(([k, v]) => /phone|tel|celular|numero|wa_?id|from/i.test(k) && digitos(v).length >= 8)?.[1];
  console.log("webhook:", JSON.stringify({ campos: planos.map(([k]) => k), img: img ? img.slice(0, 60) : null, tel: !!tel }));
  if (!img) return texto(200, "sin imagen");
  await sb("imagenes_recibidas", {
    method: "POST", headers: { Prefer: "return=minimal" },
    body: JSON.stringify({ celular: digitos(tel) || null, url: img, origen: url.searchParams.get("bot"), payload: p }),
  });
  return texto(200, "ok");
}

// Aviso directo a Telegram (no depende de Scalechat). Secretos: TELEGRAM_BOT_TOKEN y TELEGRAM_CHAT_ID.
const TG_TOKEN = Deno.env.get("TELEGRAM_BOT_TOKEN") ?? "";
const TG_CHAT = Deno.env.get("TELEGRAM_CHAT_ID") ?? "";
const NOMBRE_PAIS: Record<string, string> = { CO: "Colombia", PE: "Perú", EC: "Ecuador", CL: "Chile", MX: "México", VE: "Venezuela", AR: "Argentina" };
const html = (s: unknown) => String(s ?? "—").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
async function avisarTelegram(resultado: string, a: { origen: string; nombre: string | null; celular: string | null; monto?: number; moneda?: string | null; pais?: string | null; imagen: string | null; anuncio: string | null; ad_id: string | null }) {
  if (!TG_TOKEN || !TG_CHAT) return;
  const ok = /^[1-7]$/.test(resultado);
  const motivo: Record<string, string> = { MENOR: "monto menor al mínimo", OTRA_CUENTA: "pagó a OTRA cuenta", DUPLICADO: "comprobante ya usado por otra persona", REVISAR: "revisar a mano" };
  const monto = a.monto ? `${a.monto.toLocaleString("es-CO")} ${a.moneda ?? ""}`.trim() : "—";
  const texto = [
    ok ? `✅ <b>VENTA VERIFICADA</b> · nivel ${resultado}` : `⚠️ <b>REVISAR COMPROBANTE</b>: ${html(motivo[resultado] ?? resultado)}`,
    `🤖 ${html(a.origen)}`, `👤 ${html(a.nombre)}`, `📱 ${html(a.celular)}`, `💰 ${html(monto)}`, `📦 100 moldes de tricotín`,
    `🌐 ${html(a.pais ? NOMBRE_PAIS[a.pais] ?? a.pais : null)}`,
  ].join("\n");
  const base = `https://api.telegram.org/bot${TG_TOKEN}`;
  try {
    let r = a.imagen
      ? await fetch(`${base}/sendPhoto`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ chat_id: TG_CHAT, photo: a.imagen, caption: texto, parse_mode: "HTML" }) })
      : null;
    if (!r || !r.ok) r = await fetch(`${base}/sendMessage`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ chat_id: TG_CHAT, text: texto, parse_mode: "HTML" }) });
    if (!r.ok) console.error("telegram:", r.status, (await r.text()).slice(0, 200));
  } catch (e) { console.error("telegram:", (e as Error).message); }
}

// Última foto que mandó ese celular en los últimos 15 min (por si {{ultima_imagen}} llega vacía).
async function ultimaFoto(celular: string): Promise<string | null> {
  const desde = new Date(Date.now() - 15 * 60_000).toISOString();
  for (let intento = 0; intento < 3; intento++) {
    const r = await sb(`imagenes_recibidas?celular=eq.${celular}&creado_en=gte.${encodeURIComponent(desde)}&order=creado_en.desc&limit=1&select=url`);
    const f = r.ok ? await r.json() : [];
    if (f.length) return f[0].url;
    await new Promise((ok) => setTimeout(ok, 2000));
  }
  return null;
}

Deno.serve(async (req) => {
  if (!TOKEN) return texto(500, "REVISAR");
  const url = new URL(req.url);
  if (url.searchParams.get("webhook")) return guardarImagen(req, url);
  let d: Json = {};
  try { d = await req.json(); } catch { return texto(400, "REVISAR"); }
  if (String(d.token ?? "").trim() !== TOKEN) return texto(401, "REVISAR");

  const celular = digitos(limpio(d.celular ?? d.telefono)) || null;
  let imagen = limpio(d.imagen ?? d.ultima_imagen ?? d.image_url);
  if (!imagen && celular) imagen = await ultimaFoto(celular);
  const paisContacto = paisDeContacto(limpio(d.country ?? d.pais), celular);
  const origen = limpio(d.origen) ?? "scalechat";
  const entrada = { ...d }; delete entrada.token;

  console.log("entrada:", JSON.stringify({ origen, celular: !!celular, pais: paisContacto, imagen: imagen ? imagen.slice(0, 60) : null, campos: Object.keys(entrada) }));
  if (!imagen) return texto(200, "NO_COMPROBANTE");
  if (!OPENAI_KEY) { console.error("Falta OPENAI_API_KEY"); return texto(200, "REVISAR"); }

  let v: Json;
  try { v = await leerComprobante(imagen, paisContacto); }
  catch (e) { console.error("visión:", (e as Error).message); return texto(200, "REVISAR"); }

  console.log("vision:", JSON.stringify({ es: v.es_comprobante, legible: v.legible, monto: v.monto, moneda: v.moneda, estado: v.estado }));
  if (!v.es_comprobante || !v.legible || typeof v.monto !== "number" || v.monto <= 0) return texto(200, "NO_COMPROBANTE");
  if (v.estado === "rechazada") return texto(200, "REVISAR");

  const moneda = limpio(v.moneda)?.toUpperCase() ?? null;
  // País del pago: por moneda (USD = Ecuador, Venezuela cobra en Bs); si no, el del contacto.
  let pais = (moneda && PAIS_DE_MONEDA[moneda]) || (moneda === "USD" ? "EC" : null) || paisContacto;
  if (!pais || !ESCALERA[pais]) return texto(200, "REVISAR");

  const destino = validarDestino(pais, v);
  const monto = v.monto as number;
  const n = nivel(pais, monto);
  const ref = limpio(v.referencia) ? digitos(v.referencia as string) || norm(v.referencia as string) : null;
  const hoy = new Date().toISOString().slice(0, 10);
  const ventaRef = ref ? `ref-${pais}-${ref}` : `${celular ?? "sin-tel"}-tricotin-${hoy}-${monto}`;

  // ¿Ese comprobante ya lo usó otra persona?
  const prev = await sb(`ventas?venta_ref=eq.${encodeURIComponent(ventaRef)}&select=celular`);
  const filas = prev.ok ? await prev.json() : [];
  const aviso = { origen, nombre: limpio(d.nombre), celular, monto: v.monto as number, moneda, pais, imagen, anuncio: limpio(d.anuncio), ad_id: digitos(limpio(d.ad_id)) || null };
  if (filas.length && filas[0].celular && celular && filas[0].celular !== celular) {
    await avisarTelegram("DUPLICADO", aviso);
    return texto(200, "DUPLICADO");
  }

  const sinCuenta = DESTINOS[pais].nombres.length === 0 && DESTINOS[pais].numeros.length === 0;
  const resultado = destino === "otra" ? "OTRA_CUENTA" : sinCuenta ? "REVISAR" : n === 0 ? "MENOR" : String(n);
  const confirmada = resultado !== "OTRA_CUENTA" && !sinCuenta && n > 0;

  const fila = {
    venta_ref: ventaRef,
    fecha_compra: new Date().toISOString(),
    nombre_cliente: limpio(d.nombre),
    celular,
    pais,
    producto: "100 moldes de tricotín",
    valor: monto,
    moneda: moneda ?? MONEDA_DE[pais],
    medio_pago: limpio(v.banco_origen),
    ad_id: digitos(limpio(d.ad_id)) || null,
    ctwa_clid: limpio(d.ctwa_clid),
    comprobante_url: imagen,
    validado_por: "ia",
    confianza_ia: destino === "ok" ? 0.95 : 0.7,
    estado: confirmada ? "confirmada" : "por_validar",
    origen,
    notas: `Nivel ${n || "menor"} · destino ${destino} · ${resultado}${ref ? " · ref " + ref : ""}`,
    payload: { entrada, vision: v },
  };
  const w = await sb("ventas?on_conflict=venta_ref", {
    method: "POST",
    headers: { Prefer: "resolution=merge-duplicates,return=minimal" },
    body: JSON.stringify(fila),
  });
  if (!w.ok) console.error("supabase:", w.status, (await w.text()).slice(0, 300));

  await avisarTelegram(resultado, aviso);
  return texto(200, resultado);
});
