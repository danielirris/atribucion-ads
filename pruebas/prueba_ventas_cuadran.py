"""Plataforma y el Resumen de FlujoChat deben sumar lo mismo en las mismas fechas. FlujoChat es
inventado: no usa internet ni la base real. Correr: python pruebas/prueba_ventas_cuadran.py"""
import os
import sys
import tempfile
import threading
from datetime import datetime, timedelta, timezone

os.environ["STORAGE_ROOT"] = tempfile.mkdtemp()
os.environ["FLUJOCHAT_API_URL"] = "https://flujochat.invalid"
os.environ["FLUJOCHAT_SSO_SECRET"] = "x" * 40
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import db                          # noqa: E402
import flujochat_source as fs      # noqa: E402
import fx                          # noqa: E402

HOY = datetime(2026, 12, 30, 9)
db.ahora = lambda: HOY
fx.tasa_a_usd = lambda moneda: {"USD": 1.0, "MXN": .05}[moneda]
db.init_db()
COMPROBANTES, PEDIDO, bien, mal = {}, [None], 0, 0


def cuenta(c):
    """La regla de FlujoChat (packages/db/src/counted-sales.ts)."""
    return (c["duda"] or "approved") == "approved" and (
        c["nivel"] >= 1 or c["veredicto"] == "MENOR" or c["detectada"] is not None)


def comprobante(i, usd, ad="ad1", dias=0, nivel=1, veredicto="OK", duda=None, detectada=None, revisar=False):
    COMPROBANTES[i] = {"usd": usd, "ad": ad, "nivel": nivel, "veredicto": veredicto, "duda": duda,
                       "detectada": detectada, "revisar": revisar, "hora": HOY - timedelta(days=dias, hours=1)}


def traer(desde):
    if PEDIDO[0]:
        return PEDIDO[0]
    filas = [{"id": i, "bot": "P", "producto": "P", "pais": "MX", "montoUsd": c["usd"], "adId": c["ad"],
              "valida": cuenta(c), "hora": (c["hora"] + timedelta(hours=5)).replace(
                  tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")} for i, c in COMPROBANTES.items()]
    return {"completo": True, "ventas": sorted(filas, key=lambda f: f["hora"])}


fs._traer = traer
RANGOS = {"hoy": (0, 0), "ayer": (1, 1), "7 días": (6, 0), "30 días": (29, 0)}


def resumen(desde, hasta):
    por_ad = {}
    for c in COMPROBANTES.values():
        if cuenta(c) and desde <= c["hora"] < hasta:
            n, usd = por_ad.get(c["ad"] or "(sin anuncio)", (0, 0))
            por_ad[c["ad"] or "(sin anuncio)"] = (n + 1, round(usd + (c["usd"] or 0), 2))
    # Y las de Supabase, como se las manda la plataforma.
    for v in fs.otras_ventas():
        if desde.isoformat()[:10] <= v["dia"] < hasta.isoformat()[:10]:
            n, usd = por_ad.get(v["adId"] or "(sin anuncio)", (0, 0))
            por_ad[v["adId"] or "(sin anuncio)"] = (n + v["ventas"], round(usd + v["usd"], 2))
    return por_ad


def plataforma(desde, hasta):
    return {ad: (v["num_ventas"], round(sum(t * fx.tasa_a_usd(m) for m, t in v["por_moneda"].items()), 2))
            for ad, v in db.ventas_agg_por_ad(desde, hasta, "todas").items()}


def caso(nombre, ok, detalle=""):
    global bien, mal
    bien, mal = bien + bool(ok), mal + (not ok)
    if not ok:
        print("❌", nombre, detalle)


def cuadra(nombre, leer=True):
    """Tabla, total y gráfica de cada rango contra el Resumen."""
    r = fs.sincronizar() if leer else {"ok": True}
    medianoche = HOY.replace(hour=0)
    aviso = db.lectura_ventas("FlujoChat")["motivo"] if leer else ""
    fallos = [aviso] if aviso or not r["ok"] else []
    for rango, (a, b) in RANGOS.items():
        d, h = medianoche - timedelta(days=a), medianoche - timedelta(days=b - 1)
        uno, otro = plataforma(d, h), resumen(d, h)
        dias = db.ventas_diarias_totales(d, h)
        total = (sum(x["num"] for x in dias.values()), round(sum(t * fx.tasa_a_usd(m)
                 for x in dias.values() for m, t in x["por_moneda"].items()), 2))
        if uno != otro or total != (sum(n for n, _ in otro.values()), round(sum(u for _, u in otro.values()), 2)):
            fallos.append((rango, "Plataforma", uno, total, "Resumen", otro))
    caso(nombre, not fallos, fallos)


# Lo de cada clase cuenta (o no) igual en las dos pantallas.
comprobante("ok", 11.06)
comprobante("menor", 3.52, ad="ad2", nivel=0, veredicto="MENOR", detectada="cuenta")
comprobante("menor-sin-monto", None, ad="ad2", nivel=0, veredicto="MENOR")
comprobante("revisar", 18.93, ad="ad3", nivel=6, revisar=True)
comprobante("dudoso", 9.0, nivel=2, duda="open")
comprobante("rechazado", 9.0, nivel=2, duda="rejected")
comprobante("otra-cuenta", 7.0, nivel=0, veredicto="OTRA_CUENTA")
comprobante("sin-anuncio", 4.0, ad=None, dias=1)
comprobante("vieja", 5.0, ad="ad4", dias=20)
cuadra("OK, MENOR, «revisar», dudosos y rechazados")
caso("MENOR y «revisar» suman; dudoso, rechazado y otra cuenta no",
     sum(n for n, _ in plataforma(HOY.replace(hour=0), HOY.replace(hour=23)).values()) == 4)

# Lo del 30 de diciembre: la misma foto dos veces, una aprobada a mano y la otra eliminada.
comprobante("foto-1", 16.09, ad="ad8", nivel=0, veredicto="OTRA_CUENTA", duda="open")
comprobante("foto-2", 16.09, ad="ad8", nivel=6, veredicto="manual", detectada="manual")
cuadra("Dos comprobantes de la misma foto, uno registrado a mano")
del COMPROBANTES["foto-2"]
cuadra("Se elimina el repetido en FlujoChat")
COMPROBANTES["foto-1"].update(duda="approved", detectada="manual", nivel=7)
cuadra("Se aprueba a mano el otro")
caso("Queda una sola venta en ese anuncio", plataforma(HOY.replace(hour=0), HOY)["ad8"] == (1, 16.09))
comprobante("foto-2", 16.09, ad="ad8", nivel=6, veredicto="manual", detectada="manual")
cuadra("Se recupera el eliminado")
del COMPROBANTES["foto-2"]
COMPROBANTES["ok"].update(usd=12.5, ad="ad9")
cuadra("Eliminado otra vez, y otro que cambia de monto y de anuncio")

# Dos lecturas a la vez (el botón, o el contenedor viejo y el nuevo al desplegar).
comprobante("a-la-vez", 6.0, ad="ad5")
real, juntas = db.ventas_por_ext, threading.Barrier(4)


def a_la_vez(hoja):
    r = real(hoja)
    juntas.wait(5)
    return r


db.ventas_por_ext = a_la_vez
hilos = [threading.Thread(target=fs._sincronizar) for _ in range(4)]
[h.start() for h in hilos]; [h.join() for h in hilos]
db.ventas_por_ext = real
cuadra("Cuatro lecturas a la vez no repiten la venta", leer=False)

# Las de Supabase suman en las dos pantallas; las de otra fuente, en ninguna, y se dice.
previas = sum(n for n, _ in plataforma(HOY - timedelta(days=29), HOY).values())
db.insertar_venta("ad1", 40.0, HOY - timedelta(days=9), None, "Supabase", ext_id="s1", moneda="USD")
db.insertar_venta("(sin anuncio)", 9.0, HOY - timedelta(days=9), None, "Supabase", ext_id="s2", moneda="USD")
db.insertar_venta("ad1", 180.0, HOY - timedelta(days=12), None, "Supabase", ext_id="s3", moneda="MXN")
cuadra("Las ventas de Supabase suman en las dos")
caso("Son 3 más", sum(n for n, _ in plataforma(HOY - timedelta(days=29), HOY).values()) == previas + 3)
db.insertar_venta("ad1", 40.0, HOY - timedelta(days=9), None, "Excel", ext_id="e1", moneda="USD")
cuadra("Una venta de Excel no entra en el total")
caso("Se avisa aparte", db.ventas_que_no_suman(HOY - timedelta(days=30), HOY) == {
    "Excel": {"num": 1, "por_moneda": {"USD": 40.0}}}, db.ventas_que_no_suman())

# Un fallo de FlujoChat no borra nada.
antes = plataforma(HOY - timedelta(days=40), HOY)
PEDIDO[0] = {"completo": True, "ventas": []}
fs.sincronizar()
caso("Una respuesta vacía no borra ventas", plataforma(HOY - timedelta(days=40), HOY) == antes)
PEDIDO[0] = None


def incompleta(desde):
    raise RuntimeError("FlujoChat respondió 500")


fs._traer = incompleta
caso("Un error no borra ventas", not fs.sincronizar()["ok"] and plataforma(HOY - timedelta(days=40), HOY) == antes)
fs._traer = traer

# Las filas repetidas que ya estuvieran guardadas se limpian al arrancar.
db.ejecutar("DROP INDEX uq_ventas_flujochat")
db.ejecutar("INSERT INTO ventas (ad_id, valor_venta, hora_venta, hoja_origen, ext_id, moneda) "
            "SELECT ad_id, valor_venta, hora_venta, hoja_origen, ext_id, moneda FROM ventas WHERE ext_id = 'menor'")
db.init_db()
cuadra("Las repetidas de antes se limpian al arrancar", leer=False)

print(f"{bien} de {bien + mal}")
sys.exit(1 if mal else 0)
