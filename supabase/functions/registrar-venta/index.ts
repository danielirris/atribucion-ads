// registrar-venta — recibe una venta desde Scalechat (nodo "API externa") y la guarda en
// public.ventas. Sustituye a n8n: limpia los datos y hace upsert por venta_ref.
//
// Seguridad: exige la clave VENTAS_TOKEN (secreto de la función) en ?token=…, en la
// cabecera x-token o en el campo "token" del cuerpo. Sin ella responde 401. Escribe con la service role (solo existe aquí).
//
// Acepta POST con JSON (plano o anidado), POST de formulario, o GET con parámetros.
// Los nombres de campo son flexibles (nombre / nombre_cliente / name…, valor / monto…).

const SUPABASE_URL = Deno.env.get("SUPABASE_URL")!;
const SERVICE_KEY = Deno.env.get("SUPABASE_SERVICE_ROLE_KEY")!;
const TOKEN = Deno.env.get("VENTAS_TOKEN") ?? "";

type Json = Record<string, unknown>;

const json = (status: number, body: Json) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

// "Fecha de compra" -> "fecha_de_compra"; quita tildes, espacios, guiones y llaves {{ }}
const norm = (k: string) =>
  k.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase()
    .replace(/[{}]/g, "").trim().replace(/[\s\-.]+/g, "_");

// Aplana objetos anidados: {contact:{name:"x"}} -> {contact_name:"x", name:"x"}
function aplanar(obj: unknown, pref = "", out: Json = {}): Json {
  if (obj && typeof obj === "object" && !Array.isArray(obj)) {
    for (const [k, v] of Object.entries(obj as Json)) {
      const nk = norm(k);
      if (v && typeof v === "object" && !Array.isArray(v)) {
        aplanar(v, pref ? `${pref}_${nk}` : nk, out);
      } else {
        out[pref ? `${pref}_${nk}` : nk] = v;
        if (!(nk in out)) out[nk] = v; // también sin prefijo, sin pisar uno de primer nivel
      }
    }
  }
  return out;
}

function tomar(d: Json, ...claves: string[]): string | null {
  for (const c of claves) {
    const v = d[c];
    if (v !== undefined && v !== null) {
      const s = String(v).trim();
      // Variables de Scalechat sin reemplazar ({{valor}}) o vacías no cuentan.
      if (s && !/^\{\{.*\}\}$/.test(s) && s.toLowerCase() !== "null" && s.toLowerCase() !== "undefined") return s;
    }
  }
  return null;
}

// "$89.900" -> 89900 · "1.234,50" -> 1234.5 · "89.90" -> 89.9 · "92000 COP" -> 92000
function numero(s: string | null): number | null {
  if (!s) return null;
  let t = s.replace(/[^\d.,-]/g, "");
  if (!t) return null;
  const lp = t.lastIndexOf("."), lc = t.lastIndexOf(",");
  if (lp >= 0 && lc >= 0) {
    const dec = lp > lc ? "." : ",";
    const mil = dec === "." ? "," : ".";
    t = t.split(mil).join("").replace(dec, ".");
  } else if (lp >= 0 || lc >= 0) {
    const sep = lp >= 0 ? "." : ",";
    const partes = t.split(sep);
    const ultima = partes[partes.length - 1];
    // separador repetido, o seguido de exactamente 3 dígitos -> es de miles
    t = partes.length > 2 || ultima.length === 3 ? partes.join("") : partes.join(".");
  }
  const n = Number(t);
  return Number.isFinite(n) && n >= 0 ? Math.round(n * 100) / 100 : null;
}

const PREFIJOS: [string, string][] = [
  ["593", "EC"], ["591", "BO"], ["595", "PY"], ["598", "UY"], ["502", "GT"], ["503", "SV"],
  ["504", "HN"], ["505", "NI"], ["506", "CR"], ["507", "PA"], ["57", "CO"], ["52", "MX"],
  ["51", "PE"], ["56", "CL"], ["54", "AR"], ["58", "VE"], ["34", "ES"], ["1", "US"],
];
const NOMBRES: Json = {
  colombia: "CO", mexico: "MX", peru: "PE", chile: "CL", ecuador: "EC", argentina: "AR",
  bolivia: "BO", paraguay: "PY", uruguay: "UY", venezuela: "VE", guatemala: "GT",
  "costa_rica": "CR", panama: "PA", espana: "ES", "estados_unidos": "US", usa: "US",
};
const MONEDA: Json = {
  CO: "COP", MX: "MXN", PE: "PEN", CL: "CLP", EC: "USD", AR: "ARS", BO: "BOB", PY: "PYG",
  UY: "UYU", VE: "VES", GT: "GTQ", SV: "USD", HN: "HNL", NI: "NIO", CR: "CRC", PA: "USD",
  ES: "EUR", US: "USD",
};

function pais(valor: string | null, celular: string | null): string | null {
  if (valor) {
    const v = norm(valor);
    if (/^[a-z]{2}$/.test(v)) return v.toUpperCase();
    if (NOMBRES[v]) return NOMBRES[v] as string;
  }
  if (celular) for (const [p, c] of PREFIJOS) if (celular.startsWith(p)) return c;
  return null;
}

// ISO, "2026-11-26 15:30", "26/11/2026", "26/11/2026 15:30" -> ISO; si no se entiende, ahora
function fecha(s: string | null): string {
  if (s) {
    const m = s.match(/^(\d{1,2})[\/\-](\d{1,2})[\/\-](\d{4})(?:[ T](\d{1,2}):(\d{2}))?/);
    if (m) {
      const [, d, mo, y, h = "12", mi = "00"] = m;
      // Sin zona: se asume hora de Bogotá (UTC-5)
      return new Date(`${y}-${mo.padStart(2, "0")}-${d.padStart(2, "0")}T${h.padStart(2, "0")}:${mi}:00-05:00`).toISOString();
    }
    const t = Date.parse(s.includes("T") || /[zZ]|[+-]\d\d:?\d\d$/.test(s) ? s : s.replace(" ", "T") + "-05:00");
    if (!Number.isNaN(t)) return new Date(t).toISOString();
  }
  return new Date().toISOString();
}

const soloDigitos = (s: string | null) => (s ? s.replace(/\D/g, "") || null : null);
const slug = (s: string | null) => (s ? norm(s).replace(/[^a-z0-9_]/g, "").slice(0, 40) : "sin_producto");

Deno.serve(async (req) => {
  const url = new URL(req.url);
  if (!TOKEN) return json(500, { ok: false, error: "Falta configurar el secreto VENTAS_TOKEN en la función." });

  // Cuerpo: JSON, formulario o parámetros de la URL (todo se mezcla; el cuerpo gana).
  let cuerpo: unknown = {};
  const tipo = req.headers.get("content-type") ?? "";
  try {
    if (req.method !== "GET") {
      if (tipo.includes("application/x-www-form-urlencoded") || tipo.includes("multipart/form-data")) {
        cuerpo = Object.fromEntries((await req.formData()).entries());
      } else {
        const txt = await req.text();
        cuerpo = txt ? JSON.parse(txt) : {};
      }
    }
  } catch {
    return json(400, { ok: false, error: "El cuerpo no es JSON válido." });
  }
  const params = Object.fromEntries([...url.searchParams.entries()].filter(([k]) => k !== "token"));
  const crudo: Json = { ...params, ...(cuerpo as Json) };

  // La clave puede venir en ?token=, en la cabecera x-token o en el cuerpo ("token"), que es
  // donde Scalechat reemplaza con seguridad la variable de bot {{token-ventas}}.
  const recibido = url.searchParams.get("token") ?? req.headers.get("x-token")
    ?? (typeof crudo.token === "string" ? crudo.token.trim() : "");
  delete crudo.token; // nunca se guarda en payload
  if (recibido !== TOKEN) return json(401, { ok: false, error: "Token inválido." });

  const d = aplanar(crudo);

  const celular = soloDigitos(tomar(d, "celular", "telefono", "phone", "phone_number", "whatsapp", "wa_id", "numero", "contact_phone", "contacto_telefono"));
  const p = pais(tomar(d, "pais", "country", "country_code", "codigo_pais"), celular);
  const valor = numero(tomar(d, "valor", "monto", "monto_pagado", "valor_total", "total", "amount", "precio", "precio_actual", "value"));
  const producto = tomar(d, "producto", "producto_interes", "product", "curso", "programa");
  const fc = fecha(tomar(d, "fecha_compra", "fecha_de_compra", "fecha", "date", "fecha_venta", "created_at"));
  const contacto = tomar(d, "scalechat_contact_id", "contact_id", "contacto_id", "id_contacto", "contact_id_scalechat");
  const moneda = (tomar(d, "moneda", "currency") ?? (p ? (MONEDA[p] as string) : null) ?? "USD").toUpperCase();
  const confianza = numero(tomar(d, "confianza_ia", "confianza", "confidence"));

  if (valor === null) {
    return json(400, {
      ok: false,
      error: "No llegó un valor de venta legible (campo valor / monto).",
      campos_recibidos: Object.keys(d),
    });
  }

  // Misma persona + mismo producto + mismo día = la misma venta (reintentos no duplican).
  // Sin contacto ni celular no hay forma de saberlo: se usa un id único para no pisar
  // la venta de otra persona.
  const quien = contacto ?? celular;
  const ventaRef = tomar(d, "venta_ref", "id_venta", "transaction_id")
    ?? (quien ? `${quien}-${slug(producto)}-${fc.slice(0, 10)}` : `sin-contacto-${crypto.randomUUID()}`);

  const fila = {
    venta_ref: ventaRef,
    fecha_compra: fc,
    nombre_cliente: tomar(d, "nombre_cliente", "nombre", "name", "cliente", "full_name", "contact_name", "contacto_nombre"),
    celular,
    pais: p,
    producto,
    valor,
    moneda,
    medio_pago: tomar(d, "medio_pago", "metodo_pago", "metodo_de_pago", "banco", "payment_method"),
    numero_vendedor: soloDigitos(tomar(d, "numero_vendedor", "vendedor", "numero_api", "numero_negocio", "business_phone", "canal_numero")),
    ad_id: soloDigitos(tomar(d, "ad_id", "adid", "source_id", "referral_source_id", "anuncio_id")),
    ctwa_clid: tomar(d, "ctwa_clid", "clid"),
    scalechat_contact_id: contacto,
    comprobante_url: tomar(d, "comprobante_url", "comprobante", "imagen", "receipt", "url_comprobante"),
    validado_por: (tomar(d, "validado_por") ?? "ia").toLowerCase() === "humano" ? "humano" : "ia",
    confianza_ia: confianza !== null && confianza > 1 ? Math.min(confianza / 100, 1) : confianza,
    estado: ["por_validar", "confirmada", "anulada", "reembolsada"].includes(String(tomar(d, "estado") ?? "").toLowerCase())
      ? String(tomar(d, "estado")).toLowerCase() : "confirmada",
    origen: tomar(d, "origen") ?? "scalechat",
    notas: tomar(d, "notas", "nota", "observaciones"),
    payload: crudo,
  };

  const r = await fetch(`${SUPABASE_URL}/rest/v1/ventas?on_conflict=venta_ref`, {
    method: "POST",
    headers: {
      apikey: SERVICE_KEY,
      Authorization: `Bearer ${SERVICE_KEY}`,
      "Content-Type": "application/json",
      Prefer: "resolution=merge-duplicates,return=representation",
    },
    body: JSON.stringify(fila),
  });
  if (!r.ok) {
    return json(502, { ok: false, error: `Supabase respondió ${r.status}`, detalle: (await r.text()).slice(0, 300) });
  }
  const [guardada] = await r.json();
  return json(200, {
    ok: true,
    venta_ref: guardada?.venta_ref,
    valor: guardada?.valor,
    moneda: guardada?.moneda,
    pais: guardada?.pais,
    ad_id: guardada?.ad_id,
    producto: guardada?.producto,
  });
});
