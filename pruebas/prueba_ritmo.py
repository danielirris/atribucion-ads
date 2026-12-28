"""Encender y apagar cuando Facebook solo acepta un cambio cada 30 segundos, con un Facebook y un
reloj inventados: no usa internet, no espera de verdad ni toca la base real.
Correr: python pruebas/prueba_ritmo.py"""
import json
import os
import sys
import tempfile

os.environ["STORAGE_ROOT"] = tempfile.mkdtemp()
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from facebook_business.api import FacebookAdsApi, FacebookResponse          # noqa: E402
from facebook_business.exceptions import FacebookRequestError              # noqa: E402

import db                          # noqa: E402
import facebook_api as fb          # noqa: E402
import horarias                    # noqa: E402
import ordenes                     # noqa: E402

db.init_db()
RELOJ, ESPERAS, CAMBIOS, FALLAS = [0.0], [], [], []
RITMO = (613, "(#613) Calls to this API have exceeded the concurrent request rate limit of 1 calls per 30 seconds.")
LARGO = (613, "(#613) Calls to this API have exceeded the rate limit.")
OTRO = (100, "Invalid parameter")


def llamar(self, method, path, params=None, **k):
    if method == "GET":
        return FacebookResponse(body=json.dumps({"id": "s1", "effective_status": "ACTIVE"}), http_status=200,
                                headers={}, call={})
    CAMBIOS.append((RELOJ[0], params))
    falla = FALLAS.pop(0) if FALLAS else None
    if falla:
        raise FacebookRequestError("x", {}, 400, {}, json.dumps({"error": {
            "code": falla[0], "message": falla[1], "error_subcode": 4841018}}))
    return FacebookResponse(body='{"success": true}', http_status=200, headers={}, call={})


def dormir(s):
    ESPERAS.append(s)
    RELOJ[0] += s


FacebookAdsApi.call = llamar
api = FacebookAdsApi.init(access_token="x", crash_log=False)
fb._api_para_conexion = lambda c: api
fb._dormir = dormir
ordenes.time.monotonic = lambda: RELOJ[0]
BIEN = []


def caso(que, ok, x=""):
    BIEN.append(bool(ok))
    print(f"{'✅' if ok else '❌'} {que} → {x}")


def con(*fallas):
    FALLAS[:] = fallas
    ESPERAS.clear(); CAMBIOS.clear()


con()
r = fb.cambiar_estado("s1", "adset", True, 1)
caso("Sin límite, enciende a la primera y no espera", r["ok"] and ESPERAS == [] and len(CAMBIOS) == 1, ESPERAS)
con(RITMO)
r = fb.cambiar_estado("s1", "adset", True, 1)
caso("Con el límite de 30 s, espera y enciende", r["ok"] and ESPERAS == [31] and CAMBIOS[-1][1] == {"status": "ACTIVE"}, ESPERAS)
con(RITMO, RITMO)
r = fb.cambiar_estado("s1", "adset", False, 1)
caso("Apagar también espera, hasta dos veces", r["ok"] and ESPERAS == [31, 31], ESPERAS)
con(*[RITMO] * 9)
r = horarias._otra_vez(lambda: fb.cambiar_estado("s1", "adset", True, 1))
caso("Si no se puede, lo dice claro y las reglas no lo repiten sin parar",
     not r["ok"] and r["error"] == fb.SIN_RITMO and len(CAMBIOS) == 3, (len(CAMBIOS), ESPERAS))
con(LARGO, LARGO)
r = fb.cambiar_estado("s1", "adset", True, 1)
caso("Un límite que no dice cada cuánto no deja esperando", not r["ok"] and ESPERAS == [], ESPERAS)
con(OTRO, OTRO)
r = fb.cambiar_estado("s1", "adset", True, 1)
caso("Otro error no se repite", not r["ok"] and ESPERAS == [] and len(CAMBIOS) == 1, r["error"])

# Al crear copias: la espera no deja encender después de las 12:00.
con(RITMO)
fb._con_backoff(lambda: fb.AdSet("s1", api=api).api_update(params={"status": "ACTIVE"}), puede=lambda: True)
caso("Una copia espera los 30 s antes de encenderse", ESPERAS == [31] and len(CAMBIOS) == 2, ESPERAS)
con(RITMO)
try:
    fb._con_backoff(lambda: fb.AdSet("s1", api=api).api_update(params={"status": "ACTIVE"}), puede=lambda: False)
    tarde = False
except fb._Tarde:
    tarde = True
caso("Si dan las 12:00 esperando, no la enciende", tarde and len(CAMBIOS) == 1, len(CAMBIOS))

# Varias órdenes desde FlujoChat: entre todas no esperan más de dos minutos.
db.upsert_anuncio("ad-1", "Anuncio", "s1", 1, None, "ACTIVE", "ACTIVE", 1, "act_1", "C1")
con(*[RITMO] * 40)
cola = [{"id": str(i), "adId": "ad-1", "nivel": "adset", "encender": True} for i in range(8)]


class Respuesta:
    status_code = 200
    def json(self): return {"ordenes": cola}


ordenes.requests.post = lambda *a, **k: Respuesta()
ordenes.config.flujochat_configurado = lambda: True
ordenes.firmar = lambda c: "x"
ordenes.vuelta()
caso("Ocho órdenes frenadas: máximo dos minutos y todas tienen respuesta",
     sum(ESPERAS) <= 120 and len(ordenes._RESPUESTAS) == 8 and not any(x["ok"] for x in ordenes._RESPUESTAS), sum(ESPERAS))

print(f"\n{sum(BIEN)} de {len(BIEN)}")
sys.exit(not all(BIEN))
