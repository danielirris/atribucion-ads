"""Lo que Meta prepara, revisa o rechaza se ve en el panel. Facebook inventado: no usa internet, la base
real ni plata. Correr: python pruebas/prueba_preparacion.py"""
import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

os.environ["STORAGE_ROOT"] = tempfile.mkdtemp()
os.environ["APP_PASSWORD"] = ""
RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, RAIZ)
from facebook_business.api import FacebookAdsApi, FacebookResponse          # noqa: E402
from facebook_business.exceptions import FacebookRequestError              # noqa: E402

import db                          # noqa: E402
import facebook_api as fb          # noqa: E402
import flujochat_source as fc      # noqa: E402
import foto                        # noqa: E402
import preparacion as pr           # noqa: E402
import reglas                      # noqa: E402
import servicios                   # noqa: E402

RELOJ = [datetime(2026, 12, 30, 10, 0)]
db.ahora = lambda: RELOJ[0]
db.init_db(); db.init_db()          # repetirlo no daña nada
servicios.iniciar = lambda: None
fb._dormir = lambda s: None
con = db.agregar_conexion("Negocio", "token-inventado")
CLAVE = "EAA" + "x" * 40
OBJ, PEDIDOS, ERROR = {}, [], [None]
CUENTAS = [{"act_id": f"act_{n}", "account_id": str(n), "name": f"Cuenta {n}", "pais": "CO", "moneda": "USD"}
           for n in (1, 2, 3)]
fb._conexiones_efectivas = lambda: [{"id": con, "alias": "Negocio", "token": "t", "app_id": None, "app_secret": None}]
fb._cuentas_de = lambda c, api, renovar=False: CUENTAS


def error(code, texto="x", status=400):
    raise FacebookRequestError("x", {}, status, {}, json.dumps({"error": {"message": texto, "code": code}}))


def llamar(self, method, path, params=None, **k):
    assert method == "GET", "La revisión no puede cambiar nada en Facebook"
    params = params or {}
    PEDIDOS.append({"path": path, **params})
    if ERROR[0]:
        error(ERROR[0], f"falló https://graph.facebook.com/x?access_token={CLAVE}")
    ids = params["ids"].split(",")
    if ids[0].startswith("act_"):
        if RECHAZA[0] and RECHAZA[0] in params["fields"]:
            error(100)
        if "act_mala" in ids:
            error(100)
        cuerpo = {i: NUEVAS.get(i, {}) for i in ids}
    else:
        if any(i not in OBJ for i in ids):
            error(100, "no existe")
        cuerpo = {i: OBJ[i] for i in ids}
    return FacebookResponse(body=json.dumps(cuerpo), http_status=200, headers={}, call={})


RECHAZA, NUEVAS = [None], {}
FacebookAdsApi.call = llamar
api = FacebookAdsApi.init(access_token="x", crash_log=False)
fb._api_para_conexion = fb._api_desde = lambda *a: api
BIEN = []


def caso(n, ok, dato=""):
    BIEN.append(bool(ok))
    print(f"{'✅' if ok else '❌'} {n}" + (f" → {dato}" if not ok else ""))


def meta(i, estado, nombre=None, **mas):
    OBJ[i] = {"id": i, "name": nombre or i, "status": "PAUSED", "effective_status": estado,
              "created_time": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+0000"), **mas}
    return OBJ[i]


def pasa(**k):
    RELOJ[0] += timedelta(**k)


def linea(i):
    return next((x for x in pr.resumen() if x["id"] == i), None)


db.upsert_anuncio("a1", "Video 1", "c1", activo=1, conexion_id=con, cuenta_id="act_1", cuenta_nombre="Cuenta 1",
                  campaign_id="k1", campaign_nombre="VELAS | VENTAS", adset_nombre="VELAS | V1", effective_status="ACTIVE")

# 1. La copia se ve ANTES de que Facebook conteste.
VISTO = []


def duplica(estado_final="ok"):
    def f(nivel, obj, n, presu, activar, conexion, cuenta, cuenta_n, reut, dry, moneda, nums, fichas):
        VISTO.append(pr.resumen())
        if estado_final == "error":
            return {"exitosas": [], "fallidas": [{"nombre": "x", "error": f"no https://x?access_token={CLAVE}"}]}
        if estado_final == "limite":
            return {"exitosas": [], "fallidas": [{"nombre": "x", "error": "Facebook frenó (code 17)"}], "limite": True}
        pr.creada(fichas, 1, "k2", "VELAS | VENTAS — copia 1")
        pr.adentro("adset", "c2", "VELAS | V1 — copia", conexion_id=conexion, campaign_id="k2", origen_id="c1", origen="VELAS | V1")
        pr.adentro("ad", "a2", "Video 1", conexion_id=conexion, campaign_id="k2", adset_id="c2")
        return {"exitosas": [{"id": "k2", "anuncios_fallidos": ["Video dañado"] if estado_final == "media" else []}], "fallidas": []}
    fb._duplicar = f
    return fb.duplicar_objeto("campaign", "k1", 1, 4.0, conexion_id=con, cuenta_id="act_1", cuenta_nombre="Cuenta 1")


duplica()
v = VISTO[0][0]
caso("Sale en morado con «Duplicada de» antes de que Facebook conteste",
     (v["clase"], v["texto"], v["origen"], v["es_copia"]) == ("morado", "En alistamiento", "VELAS | VENTAS", True), v)
x = linea("k2")
caso("Con todo creado sigue en una sola línea, con lo que tiene adentro",
     len(pr.resumen()) == 1 and x["clase"] == "morado" and x["adentro"] == "1 conjunto, 1 anuncio", pr.resumen())
caso("Avisa que ya se duplicó hace poco", [c["id"] for c in pr.copias_recientes("k1")] == ["k2"] and not pr.copias_recientes("otra"))

# 2. Cambia sola: morado → azul → normal.
meta("k2", "PAUSED", campaign_id=None); meta("c2", "CAMPAIGN_PAUSED", campaign_id="k2"); meta("a2", "IN_PROCESS", adset_id="c2", campaign_id="k2")
pasa(minutes=1); PEDIDOS.clear(); pr.revisar()
caso("Un minuto después sigue en morado y gastó 3 solicitudes (una por nivel)", linea("k2")["clase"] == "morado" and len(PEDIDOS) == 3, (linea("k2"), len(PEDIDOS)))
meta("a2", "PENDING_REVIEW", adset_id="c2", campaign_id="k2")
pasa(minutes=1); PEDIDOS.clear(); pr.revisar()
caso("Pasa a azul, y ya solo pregunta por el que falta", linea("k2")["clase"] == "azul" and [p["ids"] for p in PEDIDOS] == ["a2"], PEDIDOS)
db.upsert_anuncio("a2", "Video 1", "c2", activo=0, conexion_id=con, cuenta_id="act_1", campaign_id="k2", effective_status="PAUSED")
meta("a2", "CAMPAIGN_PAUSED", adset_id="c2", campaign_id="k2")
pasa(minutes=1); pr.revisar()
caso("Termina «En pausa» y sigue diciendo de dónde salió", (linea("k2")["texto"], linea("k2")["origen"]) == ("En pausa", "VELAS | VENTAS"), linea("k2"))
caso("El anuncio queda igual en la tabla", db.obtener_anuncio("a2")["effective_status"] == "CAMPAIGN_PAUSED")
pasa(minutes=30); PEDIDOS.clear(); pr.revisar()
caso("Lo que ya terminó no gasta solicitudes", not PEDIDOS)
pasa(hours=22); antes = linea("k2"); pasa(hours=3)
caso("Se ve 24 horas y después sale del bloque", antes and not linea("k2"))

# 3. Fallos, en rojo y con motivo; nunca con claves.
duplica("limite")
x = pr.resumen()[0]
caso("Si Facebook no deja, sale en rojo con el motivo", (x["clase"], x["texto"], x["motivo"]) == ("rojo", "No se pudo duplicar", "Facebook frenó (code 17)"), x)
caso("Una que falló no cuenta como ya duplicada", all(c["estado"] != "FALLO" for c in pr.copias_recientes("k1")))
duplica("error")
caso("Un error con la clave no la guarda ni la muestra", CLAVE not in json.dumps(pr.filas(), default=str) and "No hubo conexión" in str(pr.resumen()))
db.ejecutar("DELETE FROM preparacion")
duplica("media")
caso("Si quedó a medias, lo dice", linea("k2")["texto"] == "Quedó incompleta" and "Video dañado" in linea("k2")["motivo"], linea("k2"))
db.ejecutar("DELETE FROM preparacion")
pr.pedir_copias("campaign", "k1", 1, con, "act_1", "Cuenta 1"); pasa(minutes=16); pr.revisar()
caso("Si el servidor se reinició a la mitad, no se queda en morado para siempre", pr.resumen()[0]["texto"] == "No se pudo duplicar")
db.ejecutar("DELETE FROM preparacion")

# 4. Hechas directamente en Facebook.
viejo = "2026-01-01T00:00:00+0000"
hijo = meta("a9", "DISAPPROVED", adset_id="c9", campaign_id="k9", ad_review_feedback={"global": {"Política": "Habla de la salud de la persona."}})
NUEVAS["act_2"] = {"campaigns": {"data": [meta("k9", "PAUSED", "Copia de afuera", source_campaign_id="k1",
                   adsets={"data": [meta("c9", "CAMPAIGN_PAUSED", campaign_id="k9", ads={"data": [hijo]})]}),
                   {**meta("k8", "PAUSED"), "created_time": viejo}]}}
PEDIDOS.clear(); n = pr.buscar()
x = linea("k9")
caso("Encuentra una copia hecha en Facebook con UNA solicitud para 3 cuentas", len(PEDIDOS) == 1 and n == 3, (len(PEDIDOS), n))
caso("Rechazada: rojo, motivo de Meta y su original", (x["clase"], x["texto"], x["origen"]) == ("rojo", "Rechazada por Meta", "VELAS | VENTAS") and "salud" in x["motivo"], x)
caso("No trae las viejas", not linea("k8"))
RECHAZA[0] = "campaign.created_time"; PEDIDOS.clear(); pr.buscar(); uno = len(PEDIDOS); PEDIDOS.clear(); pr.buscar()
caso("Si Facebook no acepta un filtro usa otro y lo recuerda", (uno, len(PEDIDOS)) == (2, 1), (uno, len(PEDIDOS)))
RECHAZA[0] = None
CUENTAS.append({"act_id": "act_mala", "name": "Mala"})
db.ejecutar("DELETE FROM preparacion"); pr.buscar()
caso("Una cuenta con error no tapa a las demás", bool(linea("k9")))
CUENTAS.pop()

# 5. Borradas y límites.
del OBJ["a9"]; pasa(minutes=40); pr.revisar()
caso("Lo que se borró en Facebook sale de la lista", "a9" not in pr.por_id())
meta("a7", "IN_PROCESS"); pr.anotar("a7", "ad", "Siete", "IN_PROCESS", conexion_id=con); pr.anotar("a6", "ad", "Seis", "IN_PROCESS", conexion_id=con)
pr.revisar()
caso("Si falta una del grupo, las demás sí se leen", pr.por_id()["a7"]["visto"] and "a6" not in pr.por_id())
ERROR[0] = 17; pasa(minutes=2); PEDIDOS.clear(); pr.revisar(); pasa(minutes=2); pr.revisar(); pr.buscar()
caso("Si Facebook frena, deja de preguntar", len(PEDIDOS) == 1 and pr.por_id()["a7"]["estado"] == "IN_PROCESS", len(PEDIDOS))
ERROR[0] = None; pr._ESPERA.clear()

# 6. La carga completa: nada encendido cambia y lo nuevo entra.
db.ejecutar("DELETE FROM preparacion")


def ad(i, estado, creado=None, **mas):
    return {"id": i, "name": f"Anuncio {i}", "adset_id": f"c-{i}", "campaign_id": f"k-{i}", "effective_status": estado,
            "created_time": creado or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+0000"),
            "campaign": {"name": f"Campaña {i}"}, "adset": {"name": f"Conjunto {i}", "daily_budget": "500"}, **mas}


LISTA = [{**ad("a1", "PENDING_REVIEW", viejo), "adset_id": "c1", "campaign_id": "k1"}, ad("n1", "PENDING_REVIEW"),
         ad("n2", "DISAPPROVED"), ad("n3", "DISAPPROVED", viejo), ad("n4", "PAUSED")]
fb._leer_anuncios = lambda api, act: LISTA if act == "act_1" else []
fb.numeros.actualizar_seguro = lambda *a: None
fb.cargar_todo()
t = {a["ad_id"]: a for a in db.obtener_anuncios()}
caso("El encendido que Meta revisa sigue encendido para las reglas", t["a1"]["activo"] == 1 and reglas.es_activo(t["a1"]))
caso("Los nuevos en revisión o rechazados ya salen, apagados",
     [(t[i]["activo"], t[i]["effective_status"]) for i in ("n1", "n2", "n3", "n4")]
     == [(0, "PENDING_REVIEW"), (0, "DISAPPROVED"), (0, "DISAPPROVED"), (0, "PAUSED")])
caso("Arriba no se llena de rechazos viejos", set(pr.por_id()) == {"a1", "n1", "n2"}, set(pr.por_id()))
F = pr.por_id()
caso("Etiqueta de fila: el viejo rechazado en rojo, el pausado sin etiqueta",
     pr.marca({"id": "n3", "ads": ["n3"], "estados": ["DISAPPROVED"], "activos": 0}, F)["clase"] == "rojo"
     and pr.marca({"id": "n4", "ads": ["n4"], "estados": ["PAUSED"], "activos": 0}, F) is None)
caso("Un anuncio rechazado no pinta la campaña que sigue encendida",
     pr.marca({"id": "k1", "ads": ["a1", "n3"], "estados": ["ACTIVE", "DISAPPROVED"], "activos": 1}, F) is None)

# 7. Lo que duplica Claude.
db.ejecutar("DELETE FROM preparacion")
c = {"clave": "abc:0", "estado": "running", "nombre": "VELAS | V1 | copia 1", "origenId": "c1", "origen": "VELAS | V1", "campanaId": "k1", "cuentaId": "act_1", "conjuntoId": None, "anuncios": []}
pr.recibir([c]); a = pr.resumen()[0]
pr.recibir([{**c, "conjuntoId": "c5", "anuncios": ["a5"], "estado": "done"}]); b = pr.resumen()
caso("Una copia de Claude sale en morado y no se repite al terminar",
     (a["clase"], a["origen"]) == ("morado", "VELAS | V1") and len(b) == 1 and b[0]["id"] == "c5" and pr.por_id()["c5"]["conexion_id"] == con, b)

# 8. Pantalla.
from streamlit.testing.v1 import AppTest      # noqa: E402
fb._leer_dias = lambda c, d, h: {}
fb.AdAccount = lambda act, api=None: act
for f in ("descargar_gasto_lifetime", "descargar_gasto_por_pais", "descargar_interaccion"):
    setattr(fb, f, lambda *a: {"partes": {}, "fallos": []})
RECH = "Texto con <script> y \"comillas\"; } body{display:none}"
pr.anotar("n2", "ad", "Anuncio n2", "DISAPPROVED", motivo=RECH, conexion_id=con)
at = AppTest.from_file(os.path.join(RAIZ, "app.py"), default_timeout=60)
at.session_state["f_estado"] = "Todos"
at.run()
textos = [m.value for m in at.markdown]
bloque = next((m for m in textos if 'class="prep"' in m), "")
caso("El bloque sale en la página sin errores", not at.exception and "En alistamiento" in bloque and "Duplicada de: VELAS | V1" in bloque, at.exception)
estilos = "".join(m for m in textos if ".mk-" in m and m.startswith("<style>"))
caso("El motivo de Meta no puede dañar la página", "<script>" not in bloque and "<script" not in estilos and "body{display" not in estilos)

print(f"\n{sum(BIEN)}/{len(BIEN)}")
sys.exit(0 if all(BIEN) else 1)
