"""El revisor de permisos, con un Meta y un FlujoChat inventados: no usa internet ni la base real.
Correr: python pruebas/prueba_permisos.py"""
import contextlib
import io
import json
import os
import runpy
import sys
import tempfile
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.update(STORAGE_ROOT=tempfile.mkdtemp(), FLUJOCHAT_SSO_SECRET="s" * 48,
                  FLUJOCHAT_API_URL="https://api.ejemplo.test")
sys.path.insert(0, RAIZ)
import db                          # noqa: E402
import flujochat_source as fs      # noqa: E402

db.init_db()
CLAVES = {"Diana": "EAAdiana" + "x" * 30, "Otra": "EAAotra" + "x" * 30}
for alias, tok in CLAVES.items():
    db.ejecutar("INSERT INTO conexiones (alias, app_id, app_secret, token, activo) "
                "VALUES (?, '1', 'secreto-inventado', ?, 1)", [alias, tok])
CLAVE_PAG, IDENT = "EAApagina" + "x" * 30, [[{"id": "pbia1"}]]
VISTOS, ENVIOS, LIMITE = [], [], [1]


def malo(codigo, texto):
    return {"error": {"code": codigo, "message": texto}}


def meta(req):
    u, tok = urlparse(req.full_url), req.headers["Authorization"][7:]
    assert u.hostname == "graph.facebook.com" and tok not in req.full_url.split("input_token")[0]
    p = u.path.replace("/v27.0/", "")
    VISTOS.append((p, tok))
    if req.data:
        b = json.loads(req.data)
        ENVIOS.append(b)
        assert b["execution_options"] == ["validate_only"]
        if b.get("status") == "ACTIVE" and LIMITE[0]:
            LIMITE[0] -= 1
            return malo(613, "máximo 1 cambio cada 30 segundos")
        return {"success": True}
    objetivo = {"geo_locations": {"countries": ["CO"]}}
    conjunto = {"campaign_id": "c1", "destination_type": "WHATSAPP", "targeting": objetivo, "daily_budget": "20000",
                "promoted_object": {"page_id": "p1", "pixel_id": "x1", "whats_app_business_phone_number_id": "9001"}}
    listas = {
        "me/permissions": [{"permission": "ads_management", "status": "granted"}],
        "me/adaccounts": [{"id": "act_1", "name": "Cuenta", "currency": "COP", "account_status": 1}],
        "me/accounts": [{"id": "p1", "name": "Velas", "tasks": ["ADVERTISE"]}],
        "act_1/adsets": [{**conjunto, "id": "s1", "status": "ACTIVE", "effective_status": "ACTIVE"},
                         {**conjunto, "id": "s2", "status": "PAUSED", "effective_status": "PAUSED"}],
        "act_1/ads": [{"id": "a1", "adset_id": "s1", "effective_status": "ACTIVE",
                       "creative": {"id": "k1", "effective_object_story_id": "p1_5"}}],
        "act_1/campaigns": [{"id": "c1", "objective": "OUTCOME_SALES", "status": "ACTIVE"}],
        "act_1/adspixels": [{"id": "x1", "name": "Pixel"}]}
    if p == "p1" and "access_token" in u.query:
        return {"id": "p1", "access_token": CLAVE_PAG}
    if p == "p1/page_backed_instagram_accounts":
        assert tok == CLAVE_PAG
        return {"data": IDENT[0]}
    if p == "debug_token":
        return {"data": {"type": "SYSTEM_USER", "is_valid": True, "expires_at": 0, "scopes": ["ads_read"]}}
    if p in ("me", "p1", "x1"):
        return {"id": p, "name": "Nombre"}
    if p == "act_1":
        return {"user_tasks": ["ADVERTISE"], "funding_source": "55"}
    return {"data": listas.get(p, [])}


def abre(self, req, timeout=None):
    r = meta(req)
    b = io.BytesIO(json.dumps(r).encode())
    if "error" in r:
        raise urllib.error.HTTPError(req.full_url, 400, "x", {}, b)
    return b


class Resp:
    def __init__(self, filas, estado=200):
        self.status_code, self.filas = estado, filas

    def json(self):
        return {"numeros": self.filas}


FILA = {"numero": "+57 300 000 4001", "producto": "Velas", "id": "9001", "nombre": "Velas Ana", "estado": "CONNECTED"}
RESP, DORMIDAS = [None], []
urllib.request.OpenerDirector.open = abre
fs.requests.post = lambda *a, **k: RESP[0]
time.sleep = DORMIDAS.append


def correr(respuesta, *args):
    RESP[0] = respuesta
    fs._NUMEROS.update(cuando=0.0, lista=None, fallo=0.0)
    VISTOS.clear(); ENVIOS.clear(); DORMIDAS.clear(); LIMITE[0] = 1
    sys.argv, salida = ["revisar_permisos.py", *args], io.StringIO()
    with contextlib.redirect_stdout(salida):
        runpy.run_path(os.path.join(RAIZ, "revisar_permisos.py"), run_name="__main__")
    return salida.getvalue()


BIEN = []


def caso(que, ok, x=""):
    BIEN.append(bool(ok))
    print(f"{'✅' if ok else '❌'} {que}" + (f" → {x}" if x else ""))


t = correr(Resp([FILA]), "diana")
h = next(x.strip() for x in t.splitlines() if "h) número" in x)
caso("h) sale con la clave de WhatsApp del canal", "conjunto + clave de WhatsApp ***4001" in h, h)
caso("Muestra id, nombre y estado; el teléfono, tapado", "***4001 | id 9001 | Velas Ana | Velas | CONNECTED" in t and "3000004001" not in t)
caso("No le pide números de WhatsApp a Meta con la clave de anuncios", not any(
    "whatsapp" in p or "phone_numbers" in p or p == "9001" for p, _ in VISTOS))
caso("Solo la clave pedida", {tok for _, tok in VISTOS} == {CLAVES["Diana"], CLAVE_PAG} and "Otra" not in t)
caso("Ninguna clave sale en pantalla", not any(c in t for c in (*CLAVES.values(), CLAVE_PAG, "secreto-inventado")))
caso("Todo lo enviado es solo para validar", len(ENVIOS) >= 5)
caso("d) se prueba con la identidad de la página", {"object_story_id": "p1_5", "instagram_user_id": "pbia1"}
     in [b.get("creative") for b in ENVIOS] and "identidad de Instagram: la de la página" in t)
activar = next(x.strip() for x in t.splitlines() if "g) activar" in x)
caso("Si Meta pide esperar 30 segundos, espera y repite", DORMIDAS == [31] and activar.endswith("SÍ"), activar)
IDENT[0] = []
t = correr(Resp([FILA]), "Diana")
caso("Sin identidad no la crea: lo dice", "no existe; se crea sola al duplicar" in t
     and {"creative_id": "k1"} in [b.get("creative") for b in ENVIOS])
t = correr(Resp([{**FILA, "id": "9002"}]), "Diana")
caso("Un identificador que no está en FlujoChat no se adivina", "identificador que no está en FlujoChat" in t)
t = correr(Resp([{"numero": FILA["numero"], "producto": "Velas"}]), "Diana")
caso("Avisa si falta redesplegar la API", "falta redesplegar su API" in t)
t = correr(Resp([], 500), "Diana")
caso("Avisa si FlujoChat no contesta, y sigue con lo demás", "FlujoChat no contestó" in t and "b) crear campaña: SÍ" in t)
t = correr(Resp([FILA]))
caso("Sin nombre revisa todas", {tok for _, tok in VISTOS} == {*CLAVES.values(), CLAVE_PAG})

print(f"\n{sum(BIEN)} de {len(BIEN)}")
sys.exit(not all(BIEN))
