"""Una sola foto de Meta: el Dashboard, los gráficos, las reglas y lo que se manda a FlujoChat dan
lo mismo en Hoy, Ayer y 7 días. Datos inventados, sin internet ni la base real.
Correr: python pruebas/prueba_foto.py"""
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta

os.environ["STORAGE_ROOT"] = tempfile.mkdtemp()
os.environ["APP_PASSWORD"] = ""
RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, RAIZ)
import db                          # noqa: E402
import facebook_api as fb          # noqa: E402
import flujochat_source as fc      # noqa: E402
import foto                        # noqa: E402
import fx                          # noqa: E402
import horarias                    # noqa: E402
import ordenes                     # noqa: E402
import reglas                      # noqa: E402
import servicios                   # noqa: E402

RELOJ = [datetime(2026, 12, 28, 10, 15)]
db.ahora = lambda: RELOJ[0]
db.init_db()
servicios.iniciar = lambda: None
fb._dormir = lambda s: None
fb.descargar_gasto_lifetime = lambda: {"partes": {}, "fallos": []}
fb.descargar_gasto_por_pais = lambda *a: {"partes": {}, "fallos": []}
fb.descargar_interaccion = lambda *a: {"partes": {}, "fallos": []}
fb._freno_general_reciente = lambda *a: False
DOLAR = [0.00025]
fx._consultar = lambda m: DOLAR[0] if m == "COP" else 0.05

con = db.agregar_conexion("Negocio", "token-inventado")
CUENTAS = [("act_1", "Cuenta dólares", "USD"), ("act_2", "Cuenta pesos", "COP"), ("act_3", "Cuenta tres", "USD")]
fb._conexiones_efectivas = lambda: [{"id": con, "alias": "Negocio", "token": "t", "app_id": None, "app_secret": None}]
fb._api_desde = lambda *a: None
fb.AdAccount = lambda act, api=None: act
fb._cuentas_de = lambda c, api: [{"act_id": a, "account_id": a[4:], "name": n, "pais": "CO", "moneda": m,
                                  "zona": "America/Bogota"} for a, n, m in CUENTAS]
CAIDAS, PEDIDOS, SUBE = set(), [], [1.0]
ANUNCIOS = {"act_1": ["a1", "a2"], "act_2": ["p1", "p2", "p3"], "act_3": ["x-sin-lista"]}


def leer_dias(cuenta, desde, hasta):
    PEDIDOS.append((cuenta, desde, hasta))
    if cuenta in CAIDAS:
        raise RuntimeError("se cayó")
    dias, d = {}, datetime.fromisoformat(desde)
    while d <= datetime.fromisoformat(hasta):
        n = d.day
        dias[d.date().isoformat()] = [
            {"spend": (3.337 + n * .113 + i) * (4000 if cuenta == "act_2" else 1) * SUBE[0], "conv": 2 + i + n % 3,
             "impressions": 900.0, "clicks": 30.0, "compras": 0.0, "compras_valor": 0.0, "dia": d.date().isoformat(),
             "ad_id": ad, "adset_id": f"c-{ad}", "campaign_id": f"k-{ad}"} for i, ad in enumerate(ANUNCIOS[cuenta])]
        d += timedelta(days=1)
    return dias


fb._leer_dias = leer_dias
for act, nombre, moneda in CUENTAS:
    for ad in ANUNCIOS[act]:
        if ad != "x-sin-lista":
            db.upsert_anuncio(ad, f"Anuncio {ad}", f"c-{ad}", activo=int(ad != "p3"), conexion_id=con,
                              cuenta_id=act, cuenta_nombre=nombre, cuenta_moneda=moneda, campaign_id=f"k-{ad}",
                              campaign_nombre=f"Campaña {ad}", adset_nombre=f"Conjunto {ad}",
                              effective_status="PAUSED" if ad == "p3" else "ACTIVE")
VENTAS = [("a1", 0, 5.11), ("p1", 0, 3.07), (None, 0, 2.03), ("otro", 1, 4.44), ("a2", 1, 6.01), ("p3", 3, 7.77), ("a1", 6, 1.01),
          ("a1", 7, 99.0)]
fc.config.flujochat_configurado = lambda: True
fc._traer = lambda desde: {"completo": True, "ventas": [
    {"id": f"v{i}", "hora": (RELOJ[0] - timedelta(days=d) + timedelta(hours=4)).isoformat() + "Z", "adId": ad,
     "pais": "MX", "moneda": "MXN", "monto": 77, "montoUsd": usd, "valida": True} for i, (ad, d, usd) in enumerate(VENTAS)]}
fc.sincronizar()
ENVIADOS = []
fc.enviar_resumen = lambda estado: ENVIADOS.append(fc.armar_resumen(estado)) or True

BIEN = []


def caso(n, ok, dato=""):
    BIEN.append(bool(ok))
    print(f"{'✅' if ok else '❌'} {n}" + (f" → {dato}" if dato != "" and not ok else ""))


def num(txt):
    if txt == "—":
        return None
    return float(re.sub(r"<[^>]+>|US\$|\s|x$|%", "", txt).replace(".", "").replace(",", ".").replace("+", ""))


def dashboard(rango):
    from streamlit.testing.v1 import AppTest
    at = AppTest.from_file(os.path.join(RAIZ, "app.py"), default_timeout=60)
    at.session_state["f_rango"] = rango
    at.run()
    assert not at.exception, at.exception
    caja = next(m.value for m in at.markdown if 'class="caja"' in m.value)
    v = {t: num(x) for t, x in re.findall(r'<div class="caja-l[^>]*>([^<]+)</div><div class="caja-v[^>]*>(.*?)</div>', caja)}
    return (v["Gasto"], v["Ventas"], v["Ingresos"], v["Conversaciones (Meta)"], v["Costo por conversación"]), at


def sumar(dias, desde, hasta):
    t = [sum(d[k] for d in dias if desde <= d["dia"] <= hasta) for k in ("gasto", "ventas", "ingresos", "conv")]
    return tuple(round(x, 2) for x in (*t, t[0] / t[3]))


reglas.poner_al_dia(foto.tomar())
hoy = RELOJ[0].date()
f = foto.actual()
for nombre, rango, a, b in (("Hoy", "Hoy", 0, 0), ("Ayer", "Ayer", 1, 1), ("7 días", "Últimos 7 días", 6, 0)):
    desde, hasta = (hoy - timedelta(days=a)).isoformat(), (hoy - timedelta(days=b)).isoformat()
    panel, at = dashboard(rango)
    resumen = sumar(ENVIADOS[-1]["dias"], desde, hasta)
    por_ad = [d for x in ENVIADOS[-1]["gasto"]["anuncios"] for d in x["dias"] if desde <= d["dia"] <= hasta]
    ads = (round(sum(d["usd"] for d in por_ad), 2), sum(d["conv"] for d in por_ad))
    caso(f"{nombre}: Dashboard = resumen que va a FlujoChat = suma por anuncio",
         panel == resumen and ads == (panel[0], panel[3]), (panel, resumen, ads))
    print(f"     gasto {panel[0]} · ventas {panel[1]:.0f} · ingresos {panel[2]} · conversaciones {panel[3]:.0f} · costo {panel[4]}")
textos = " ".join(c.value for c in at.caption)
caso("Dice la hora de Meta y el dólar usado", "Datos de Meta de las 10:15 AM · 1 USD = 4.000,00 COP" in textos, textos[:300])
caso("Está el botón «Actualizar ahora»", any(b.label == "Actualizar ahora" for b in at.button))
g = ENVIADOS[-1]["gasto"]
caso("Manda la hora, el dólar y las cuentas que faltan",
     g["cuando"].startswith("2026-12-28T10:15:00") and g["tasas"] == {"COP": 0.00025} and g["faltan"] == [], g["cuando"])

# Las reglas de cada hora parten de una foto nueva, con los mismos números que las pantallas.
horarias.numeros.actualizar_seguro = lambda *a: None
horarias._leer_ventas = lambda a: ""
fc.producto_de_numero = lambda n: "VELAS"
fb.cargar_todo = lambda *a, **k: None
db.set_config("ultima_actualizacion", db.a_texto(RELOJ[0]))
for a in db.obtener_anuncios():
    db.ejecutar("UPDATE anuncios SET whatsapp = '573000000001' WHERE ad_id = ?", [a["ad_id"]])
RELOJ[0] = datetime(2026, 12, 28, 11, 0, 5)
SUBE[0], foto._FOTO["ts"] = 1.31, 0
aj = {**horarias.DEFECTO, "cuentas": [c[0] for c in CUENTAS], "productos": ["VELAS"]}
datos = horarias.leer_datos(aj, RELOJ[0])
reglas.poner_al_dia(foto.actual())
de_reglas = sum(c["gasto"] for c in datos["conjuntos"])
panel, _ = dashboard("Hoy")
sin_lista = sum(d["usd"] for x in ENVIADOS[-1]["gasto"]["anuncios"] if x["adId"] == "x-sin-lista" for d in x["dias"]
                if d["dia"] == hoy.isoformat())
caso("Reglas de cada hora: mismo gasto que el Dashboard", round(de_reglas + sin_lista, 2) == panel[0], (de_reglas, sin_lista, panel))
c = next(c for c in datos["conjuntos"] if c["id"] == "c-p1")
suyo = next(x for x in ENVIADOS[-1]["gasto"]["anuncios"] if x["adId"] == "p1")["dias"][-1]
caso("Costo por conversación = gasto ÷ Conversaciones (Meta), igual en las reglas",
     abs(horarias.costo_conv(c) - suyo["usd"] / suyo["conv"]) < 1e-9)

# El dólar no cambia a mitad de una foto.
DOLAR[0] = 0.0003
db.ejecutar("DELETE FROM config_kv WHERE clave LIKE 'fx_%'")
caso("El dólar solo cambia con una foto nueva", fx.tasa_a_usd("COP") == 0.00025 and dashboard("Hoy")[0] == panel)

# Una cuenta que no responde: sus datos siguen sumando, se dice cuál es y las reglas no la usan.
CAIDAS.add("act_2")
RELOJ[0] = datetime(2026, 12, 28, 11, 20)
f = foto.tomar(max_edad=0)
reglas.poner_al_dia(f)
falta = ENVIADOS[-1]["gasto"]["faltan"]
caso("Si una cuenta falla, lo dice con la hora de sus datos",
     [x["nombre"] for x in falta] == ["Cuenta pesos"] and falta[0]["cuando"].startswith("2026-12-28T11:00:05"), falta)
_, at = dashboard("Hoy")
caso("El aviso sale arriba en el Dashboard", any("Cuenta pesos" in w.value and "11:00 AM" in w.value for w in at.warning),
     [w.value for w in at.warning])
datos = horarias.leer_datos(aj, RELOJ[0])
caso("Las reglas no deciden con datos viejos",
     all(not c["leido"] for c in datos["conjuntos"] if c["cuenta_id"] == "act_2") and
     any("Cuenta pesos" in x for x in datos["fallos"]), datos["fallos"])
foto._FOTO, fb._HORAS = None, {}
f = foto.tomar()
caso("Sin nada guardado, dice «Falta la cuenta»", f["faltan"][0]["cuando"] is None and
     any("Falta la cuenta Cuenta pesos" in w.value for w in dashboard("Hoy")[1].warning))
CAIDAS.clear()

# Cuándo se toma: cada 15 minutos, a medianoche y cuando se pide.
RELOJ[0] = datetime(2026, 12, 28, 23, 55)
foto.tomar(max_edad=0)
caso("La siguiente llega a medianoche, no a los 15 minutos", 295 <= foto._espera() <= 306, foto._espera())
RELOJ[0] = datetime(2026, 12, 29, 0, 0, 5)
caso("Al empezar el día, la de ayer ya no sirve", foto._espera() == 0 and not foto.hay())
n = len(PEDIDOS)
foto.actual(), foto.actual()
caso("Leerla no gasta llamadas a Facebook", foto.hay() and len(PEDIDOS) - n == 3, len(PEDIDOS) - n)


class R:
    status_code = 200

    def json(self):
        return {"ordenes": [], "foto": True}


tomas = []
foto_tomar, foto.tomar = foto.tomar, lambda **k: tomas.append(k)
ordenes.requests.post = lambda *a, **k: R()
ordenes.vuelta()
import time                        # noqa: E402
time.sleep(.2)
caso("«Actualizar ahora» desde FlujoChat toma una foto", tomas == [{"a_fondo": True}], tomas)

print(f"\n{sum(BIEN)} de {len(BIEN)}")
sys.exit(0 if all(BIEN) else 1)
