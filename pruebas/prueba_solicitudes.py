"""Cuántas solicitudes se le hacen a Facebook: por día y por tipo, con sus frenos. Facebook inventado,
sin internet ni la base real. Correr: python pruebas/prueba_solicitudes.py"""
import json
import os
import sys
import tempfile
from datetime import datetime

os.environ["STORAGE_ROOT"] = tempfile.mkdtemp()
os.environ["APP_PASSWORD"] = ""
RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, RAIZ)
from facebook_business.adobjects.adaccount import AdAccount                 # noqa: E402
from facebook_business.api import FacebookAdsApi, FacebookResponse          # noqa: E402
from facebook_business.exceptions import FacebookRequestError              # noqa: E402

import db                          # noqa: E402
import facebook_api as fb          # noqa: E402

HOY = [datetime(2026, 12, 29, 10, 0)]
db.ahora = lambda: HOY[0]
db.init_db()
FALLA = []
USO = {"x-business-use-case-usage": json.dumps({"1": [{"call_count": 37, "total_time": 12}]})}


def llamar(self, method, path, params=None, **k):
    if FALLA:
        raise FacebookRequestError("x", {}, 400, {}, json.dumps({"error": {"code": FALLA.pop(), "message": "no"}}))
    cuerpo = {"success": True}
    if method == "GET":
        cuerpo = {"data": [{"id": "1"}]}
        if not (params or {}).get("after"):         # la primera página anuncia una segunda
            cuerpo["paging"] = {"next": "si", "cursors": {"after": "b"}}
    return FacebookResponse(body=json.dumps(cuerpo), http_status=200, headers=USO, call={})


FacebookAdsApi.call = llamar
api, BIEN = fb._api_desde("inventado", None, None), []


def caso(nombre, ok, dato=""):
    BIEN.append(bool(ok))
    print("OK   " if ok else "FALLA", nombre, dato)


def ver():
    return {(f["dia"], f["tipo"]): (f["n"], f["frenos"], f["uso_max"]) for f in db.solicitudes_fb()}


D = "2026-12-29"
cuenta = AdAccount("act_1", api=api)
list(cuenta.get_ads(params={"limit": 1}, fields=["id"]))
caso("cada página cuenta", ver().get((D, "Lista de anuncios")) == (2, 0, 37), ver())
list(cuenta.get_insights(params={"limit": 1}, fields=["spend"]))
caso("el gasto va aparte", ver().get((D, "Gasto y resultados")) == (2, 0, 37))
api.call("GET", ("55",), params={"fields": "daily_budget"})
api.call("POST", ("55",), params={"status": "PAUSED"})
caso("datos sueltos y cambios", ver()[(D, "Presupuestos y datos sueltos")][0] == 1 and ver()[(D, "Cambios")][0] == 1)
for codigo in (80004, 100):
    FALLA.append(codigo)
    try:
        api.call("GET", ("act_1", "insights"))
        caso("el error se sigue viendo", False)
    except FacebookRequestError as e:
        caso(f"el error {codigo} se sigue viendo", e.api_error_code() == codigo)
caso("solo el límite cuenta como freno", ver()[(D, "Gasto y resultados")] == (4, 1, 37))
HOY[0] = datetime(2026, 12, 30, 0, 1)
api.call("GET", "https://graph.facebook.com/v21.0/act_1/insights?x=1")
caso("a medianoche empieza otro día", ver()[("2026-12-30", "Gasto y resultados")][0] == 1 and len(ver()) == 5)
guardar, db.sumar_solicitud_fb = db.sumar_solicitud_fb, lambda *a: 1 / 0
caso("si no se puede contar, la solicitud sale igual", api.call("GET", ("55",)).is_success())
db.sumar_solicitud_fb = guardar

import servicios                   # noqa: E402
servicios.iniciar = lambda: None
from streamlit.testing.v1 import AppTest      # noqa: E402
at = AppTest.from_file(os.path.join(RAIZ, "app.py"), default_timeout=60)
at.session_state["_pagina"] = "actividad"
at.run()
tabla = next((t.value for t in at.dataframe if "Frenos" in t.value.columns), None)
caso("la Bitácora muestra la tabla", tabla is not None and list(tabla["Total"]) == [1, 8] and not at.exception,
     "" if tabla is None else tabla.to_dict("records"))

print(f"\n{sum(BIEN)} de {len(BIEN)} bien")
sys.exit(0 if all(BIEN) else 1)
