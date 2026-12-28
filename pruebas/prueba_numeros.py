"""De dónde sale el WhatsApp de cada conjunto, con un Facebook inventado: no usa internet ni la base
real. Correr: python pruebas/prueba_numeros.py"""
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta

os.environ["STORAGE_ROOT"] = tempfile.mkdtemp()
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from facebook_business.api import FacebookAdsApi, FacebookResponse          # noqa: E402
from facebook_business.exceptions import FacebookRequestError              # noqa: E402

import db                          # noqa: E402
import facebook_api as fb          # noqa: E402
import flujochat_source as fs      # noqa: E402
import numeros                     # noqa: E402

A, B = "573000004001", "573000004002"
RELOJ = [datetime(2026, 12, 27, 9)]
db.ahora = lambda: RELOJ[0]
db.init_db()
CLAVE = "EAA" + "x" * 40
FB, PEDIDOS, CHATS = {}, [], [{}]


def llamar(self, method, path, params=None, **k):
    partes = [str(x) for x in path] if isinstance(path, (list, tuple)) else str(path).split("/")
    PEDIDOS.append("/".join(x for x in partes if x))
    assert method == "GET", "Buscar el número no debe cambiar nada en Facebook"
    r = FB.get("/".join(x for x in partes if x), 100)
    if isinstance(r, int):
        raise FacebookRequestError("x", {}, 400, {}, json.dumps({"error": {
            "message": f"Error con {CLAVE} en https://graph.facebook.com/x?access_token={CLAVE}", "code": r}}))
    return FacebookResponse(body=json.dumps(r), http_status=200, headers={}, call={})


FacebookAdsApi.call = llamar
api = FacebookAdsApi.init(access_token="x", crash_log=False)
fb._api_para_conexion = lambda c: api if c == 1 else None
fs.chats_por_anuncio = lambda *a: CHATS[0]


def mundo(chats=None, **conjuntos):
    """conjuntos: nombre → dict(promo, enlace, pagina, crudo, estado, con)."""
    for t in ("anuncios", "wa_conjuntos"):
        db.ejecutar(f"DELETE FROM {t}")
    FB.clear(); PEDIDOS.clear(); CHATS[0] = chats
    for s, c in conjuntos.items():
        promo = c.get("promo", {"pixel_id": "55", "custom_event_type": "PURCHASE"})
        FB[s] = promo if isinstance(promo, int) else {
            "destination_type": c.get("destino", "WHATSAPP"), "promoted_object": promo}
        FB[f"{s}/ads"] = c.get("ads") or {"data": [{"id": f"ad-{s}", "effective_status": "ACTIVE", "creative": {
            "id": "1", "effective_object_story_id": "7001_1", "object_story_spec": {"video_data": {
                "call_to_action": {"type": "WHATSAPP_MESSAGE", "value": {"link": c.get(
                    "enlace", "https://api.whatsapp.com/send")}}}}}}]}
        if "pagina" in c:
            FB["7001"] = c["pagina"]
        db.upsert_anuncio(f"ad-{s}", s, s, 1, None, c.get("estado", "ACTIVE"), c.get("con", 1), "act_1", "C1",
                          whatsapp=c.get("crudo"))
    numeros.actualizar()
    return ver()


def ver():
    return {a["adset_id"]: (a["whatsapp"], a["wa_fuente"], a["wa_alerta"] or a["wa_motivo"]) for a in db.obtener_anuncios()}


BIEN = []


def caso(que, ok, x=""):
    BIEN.append(bool(ok))
    print(f"{'✅' if ok else '❌'} {que} → {x}")


PAG = {"id": "7001", "whatsapp_number": "+57 300 000 4001"}
r = mundo({}, s=dict(promo={"page_id": "7001", "whatsapp_phone_number": "+57 300 000 4001"}))["s"]
caso("1 · Conjunto", r == (A, "conjunto", ""), r)
r = mundo({"ad-s": {A: 2}}, s=dict(crudo=A))["s"]
caso("1 · Conjunto, ya venía en la lista: ni un llamado extra", r[0] == A and not PEDIDOS, r)
for enlace in ("https://api.whatsapp.com/send?phone=573000004001&text=hola", "https://wa.me/573000004001",
               "https%3A%2F%2Fapi.whatsapp.com%2Fsend%2F%3Ftext%3Da%26phone%3D%2B573000004001"):
    r = mundo({}, s=dict(enlace=enlace))["s"]
    caso("2 · Anuncio", r == (A, "anuncio", ""), enlace[:45])
r = mundo({"ad-s": {B: 57}}, s=dict(pagina=PAG))["s"]
caso("3 · Chats: enlace sin número y página con otro (el caso de RITUALES)", r == (B, "chats", "") and "7001" not in PEDIDOS, r)
r = mundo({}, s=dict(pagina=PAG))["s"]
caso("4 · Página", r == (A, "pagina", ""), r)
r = mundo({"ad-t": {B: 9}}, s=dict(pagina=PAG), t={})
caso("4 · La página dice uno y otro conjunto suyo recibe por otro: no se usa", r["s"][0] is None and "varios" in r["s"][2] and r["t"][0] == B, r["s"])
r = mundo({}, s=dict(pagina=10))["s"]
caso("5 · Sin permiso en la página", r[:2] == (None, "") and r[2] == "sin permiso en la página", r)
r = mundo({}, s={"promo": 190, "ads": 190, "pagina": 190})["s"]
FB["s/ads"] = 190
caso("5 · Token vencido", r[2] == "token sin acceso", r)
todo = json.dumps(db.filas("SELECT * FROM wa_conjuntos"))
caso("El token nunca se guarda", CLAVE not in todo and "graph.facebook" not in todo and "190" in todo)
r = mundo({}, s=dict(pagina={"id": "7001"}))["s"]
caso("5 · Nadie sabe", r[0] is None and r[2], r)
r = mundo(None, s=dict(pagina={"id": "7001"}))["s"]
caso("5 · FlujoChat caído", r[0] is None, r)
r = mundo({"ad-s": {A: 3, B: 2}}, s=dict(pagina=PAG))["s"]
caso("Chats por dos números: no adivina", r[0] is None and "varios números" in r[2], r)
r = mundo({"ad-s": {B: 3}}, s=dict(enlace="https://wa.me/573000004001"))["s"]
caso("Anuncio y chats no coinciden", r == (B, "chats", "Número distinto: anuncio 4001 / chats 4002"), r)
r = mundo({"ad-s": {"5213300001111": 3}}, s=dict(crudo="523300001111"))["s"]
caso("52 y 521 son el mismo número", r[2] == "" and r[1] == "conjunto", r)
r = mundo({}, s=dict(crudo="no"))["s"]
caso("No manda a WhatsApp", r[0] == "no", r)
r = mundo({}, s=dict(estado="PAUSED"))["s"]
caso("Apagado: no gasta llamados", not PEDIDOS and "apagado" in r[2], r)
r = mundo({}, s=dict(con=2))["s"]
caso("Cuenta sin token", "token" in r[2], r)

mundo({"ad-s": {B: 5}}, s=dict(pagina=PAG)); n = len(PEDIDOS)
RELOJ[0] += timedelta(hours=5); numeros.actualizar(); igual = len(PEDIDOS) == n
CHATS[0] = {}; numeros.actualizar(); queda = ver()["s"]
RELOJ[0] += timedelta(hours=2); numeros.actualizar()
caso("Guarda 6 horas y después refresca", igual and len(PEDIDOS) > n, (n, len(PEDIDOS)))
caso("Sin chats nuevos conserva el último número", queda[:2] == (B, "chats"), queda)
mundo({}, s=dict(pagina=17, promo=17)); n = len(PEDIDOS)
caso("Facebook pide esperar: no insiste", n == 1, PEDIDOS)
r = mundo({}, s=dict(pagina=PAG)); CHATS[0] = {"ad-s": {B: 1}}; numeros.actualizar()
caso("Llega el primer chat por otro número: corrige la página", ver()["s"][:2] == (B, "chats"), ver()["s"])

mundo({"ad-s": {B: 5}}, s=dict(pagina=PAG)); r = numeros.de_conjunto(api, "s")
caso("Al duplicar: seguro, con candidatos para elegir", r["seguro"] and r["candidatos"] == [B, A], r["candidatos"])
mundo({}, s=dict(pagina=PAG)); r = numeros.de_conjunto(api, "s")
caso("Al duplicar: el de la página pide confirmar", not r["seguro"] and r["numero"] == A and r["usa"], r["fuente"])
try:
    fb._preparar_origen(api, {"id": "s", "name": "X", "destination_type": "WHATSAPP"}, {}); r = "copió"
except fb.SinNumero as e:
    r = str(e)
caso("Las reglas no copian con el número de la página", "página" in r, r)
src, n = fb._preparar_origen(api, {"id": "s", "name": "X", "destination_type": "WHATSAPP"}, {"s": B})
caso("Si la persona elige, va ese", n == B and src["promoted_object"]["whatsapp_phone_number"] == B)
numeros.anotar_pedido("s", B); numeros.actualizar(); r = ver()["s"]; CHATS[0] = {"ad-s": {A: 1}}; numeros.actualizar()
caso("Copia sin comprobar: lo dice, y avisa si los chats llegan a otro", r[:2] == (B, "pedido") and "pedido 4002 / chats 4001" in ver()["s"][2], ver()["s"])
caso("Explica qué dijo cada lugar", True, " | ".join(numeros.explicar(json.loads(db.filas("SELECT hechos FROM wa_conjuntos")[0]["hechos"]))))

# Ventas: una sin monto legible cuenta como venta de 0, y un dudoso no cuenta hasta aprobarlo.
venta = {"id": "v1", "hora": "2026-12-27T14:00:00Z", "adId": "ad-s", "pais": "CO", "monto": None, "montoUsd": None,
         "moneda": None, "producto": "Velas"}
def traer(*v):
    fs._traer = lambda desde: {"ventas": list(v), "completo": True}
    return fs._sincronizar(), db.ventas_por_ext(fs.HOJA)
r, hay = traer({**venta, "valida": True})
caso("Una venta sin monto legible cuenta, con valor 0", r["insertadas"] == 1 and hay["v1"][1] == 0, hay)
r, hay = traer({**venta, "valida": True, "monto": 8000, "moneda": "COP", "montoUsd": 2.05})
caso("Si después llega el monto, se corrige", hay["v1"][1:] == (2.05, "USD") and len(hay) == 1, hay)
r, hay = traer({**venta, "valida": False, "monto": 8000, "moneda": "COP"})
caso("Un dudoso no cuenta", hay == {}, hay)

print(f"\n{sum(BIEN)} de {len(BIEN)}")
sys.exit(not all(BIEN))
