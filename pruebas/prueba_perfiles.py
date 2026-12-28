"""Las claves que se comparten con FlujoChat, con FlujoChat y Facebook inventados: no usa internet ni la
base real. Correr: python pruebas/prueba_perfiles.py"""
import contextlib
import io
import json
import os
import sys
import tempfile
import types

os.environ["STORAGE_ROOT"] = tempfile.mkdtemp()
os.environ["FLUJOCHAT_SSO_SECRET"] = "s" * 48
os.environ["FLUJOCHAT_API_URL"] = "https://flujochat.test"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config                      # noqa: E402
import db                          # noqa: E402
import facebook_api as fb          # noqa: E402
import foto                        # noqa: E402
import ordenes                     # noqa: E402
import perfiles                    # noqa: E402
import requests                    # noqa: E402

BIEN = MAL = 0


def ver(nombre, bien):
    global BIEN, MAL
    BIEN, MAL = BIEN + bool(bien), MAL + (not bien)
    if not bien:
        print("  MAL:", nombre, file=sys.stderr)


db.init_db()
VIEJA, OTRA, NUEVA = "EAAvieja" + "x" * 30, "EAAotra" + "x" * 30, "EAAnueva" + "x" * 30
SECRETO = "secreto-app-inventado"
uno = db.agregar_conexion("BM 1 | MARTINA", VIEJA, "55", SECRETO)
dos = db.agregar_conexion("Pausada", OTRA)
db.actualizar_conexion(dos, activo=0)
PEDIDOS, RESPUESTA, FOTOS = [], {}, []


def post(url, data=None, headers=None, timeout=None):
    PEDIDOS.append((url.split(".test")[1], data, headers))
    cuerpo = RESPUESTA.pop("ordenes", {}) if url.endswith("ordenes") else {}
    return types.SimpleNamespace(status_code=200, ok=True, json=lambda: cuerpo)


requests.post = post
foto.tomar = lambda **k: FOTOS.append(k)
fb.probar_conexion = lambda t, a=None, s=None: (
    {"ok": False, "cuentas": [], "error": f"https://graph.test?access_token={t}"} if "mala" in t else
    {"ok": True, "cuentas": [], "error": None})


def llega(**clave):
    """FlujoChat manda una clave y, en la vuelta siguiente, recibe cómo quedó."""
    sobre = perfiles.cerrar({"claves": [{"perfil": "p1", "version": 1, "conexion": uno, "nombre": "Martina",
                                         "appId": "55", "appSecret": None, "token": NUEVA, **clave}]}, "plataforma")
    RESPUESTA["ordenes"] = {"ordenes": [], "claves": sobre}
    ordenes.vuelta()
    RESPUESTA["ordenes"] = {"ordenes": []}
    ordenes.vuelta()
    return json.loads(PEDIDOS[-1][1])["claves"]


salida = io.StringIO()
with contextlib.redirect_stdout(salida):
    # Solo manda las claves si se las piden.
    RESPUESTA["ordenes"] = {"ordenes": []}
    ordenes.vuelta()
    ver("sin pedirlas no salen", [p[0] for p in PEDIDOS] == ["/ads/ordenes"])
    ver("dice que sabe recibir claves", json.loads(PEDIDOS[0][1])["claves"] == [])
    RESPUESTA["ordenes"] = {"ordenes": [], "perfiles": True}
    ordenes.vuelta()
    ruta, cuerpo, cabeza = PEDIDOS[-1]
    ver("las manda a su ruta", ruta == "/ads/perfiles")
    ver("van cifradas", VIEJA.encode() not in cuerpo and SECRETO.encode() not in cuerpo)
    ver("y firmadas", cabeza["x-flujochat-firma"] == perfiles.firmar(
        cuerpo, ahora=int(cabeza["x-flujochat-firma"].split(".")[0])))
    ver("solo las activas", perfiles.abrir(json.loads(cuerpo)["sobre"], "flujochat") == {"conexiones": [
        {"id": uno, "nombre": "BM 1 | MARTINA", "appId": "55", "appSecret": SECRETO, "token": VIEJA}]})

    # Una clave nueva reemplaza la de su conexión, sin cambiarle el número.
    r = llega()
    ver("contesta que quedó", r == [{"perfil": "p1", "version": 1, "conexion": uno, "error": None}])
    c = db.obtener_conexion(uno)
    ver("misma conexión y mismo nombre", c["token"] == NUEVA and c["alias"] == "BM 1 | MARTINA")
    ver("vuelve a leer Facebook", len(FOTOS) == 1)
    r = llega(token="EAAmala" + "x" * 30, version=2)
    ver("una mala no reemplaza", r[0]["error"] and db.obtener_conexion(uno)["token"] == NUEVA)
    ver("y el motivo no trae la clave", "EAAmala" not in json.dumps(r) and "://" not in r[0]["error"])
    r = llega(perfil="p2", conexion=None, nombre="Sofia", token=OTRA)
    creada = r[0]["conexion"]
    ver("un perfil nuevo crea su conexión",
        creada not in (uno, dos) and db.obtener_conexion(creada)["alias"] == "Sofia")
    r = llega(perfil="p2", conexion=None, nombre="Sofia", token=OTRA)
    ver("repetirla no crea otra", r[0]["conexion"] == creada and len(db.obtener_conexiones()) == 3)
    ver("contesta una sola vez", perfiles.RESPUESTAS == [])
    antes = db.obtener_conexiones()
    RESPUESTA["ordenes"] = {"ordenes": [], "claves": perfiles.cerrar({"claves": []}, "plataforma", "o" * 48)}
    ordenes.vuelta()
    ver("un sobre ajeno no cambia nada", db.obtener_conexiones() == antes)

ver("nada en los registros", not any(x in salida.getvalue() for x in ("EAA", SECRETO)))
config.APP_ID, config.APP_SECRET = "1", "del-entorno"
visto = []
fb.FacebookSession = lambda **k: visto.append(k["app_secret"])
fb.FacebookAdsApi = lambda s: s
for app in ("1", None, "66"):
    fb._api_desde("t", app, None)
ver("el App Secret del entorno solo va con su app", visto == ["del-entorno", "del-entorno", None])
print(f"{BIEN} bien, {MAL} mal")
sys.exit(bool(MAL))
