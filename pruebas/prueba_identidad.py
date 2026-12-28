"""Duplicar con la identidad de Instagram de la página, con un Facebook inventado: no usa internet ni la
base real. Correr: python pruebas/prueba_identidad.py"""
import json
import os
import sys
import tempfile
from urllib.parse import urlparse

os.environ["STORAGE_ROOT"] = tempfile.mkdtemp()
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import db                          # noqa: E402
import facebook_api as fb          # noqa: E402
import requests                    # noqa: E402

db.init_db()
CLAVE, CLAVE_PAG = "EAAanuncios" + "x" * 30, "EAApagina" + "x" * 30
db.ejecutar("INSERT INTO conexiones (id, alias, app_id, app_secret, token, activo) VALUES (1, 'Uno', '1', 's', ?, 1)", [CLAVE])
fb._dormir = lambda s: None
REGISTRO = []
fb._log = lambda m, *a, **k: REGISTRO.append(str(m))
VIDEO = {"video_id": "v1", "message": "Hola", "image_hash": "h1", "image_url": "https://img.test/1",
         "call_to_action": {"type": "WHATSAPP_MESSAGE", "value": {"link": "https://api.whatsapp.com/send"}}}
NORMAL = {"id": "cr1", "effective_object_story_id": "77_5", "instagram_user_id": "real1", "url_tags": "a=b",
          "object_story_spec": {"page_id": "77", "instagram_user_id": "real1", "video_data": VIDEO}}
SALUDO = {**NORMAL, "id": "cr2", "object_story_spec": {**NORMAL["object_story_spec"],
          "video_data": {**VIDEO, "page_welcome_message": "{\"text\":\"Hola\"}"}}}
VARIAS = {**NORMAL, "id": "cr3", "asset_feed_spec": {"id": "9", "bodies": [{"text": "A"}, {"text": "B"}]}}
MUNDO, POSTS, PEDIDOS = {}, [], []


def error(codigo, texto):
    return 400, {"error": {"code": codigo, "message": texto, "type": "OAuthException"}}


def contesta(metodo, ruta, params, clave):
    if ruta.endswith("/page_backed_instagram_accounts"):
        assert clave == (CLAVE_PAG if MUNDO["pagina_ok"] else CLAVE)
        if MUNDO.get("sin_permiso"):
            return error(200, "Sin permiso en la página")
        if metodo == "POST":
            MUNDO["ident"] = "pbia9"
            return 200, {"id": "pbia9"}
        return 200, {"data": [{"id": MUNDO["ident"]}] if MUNDO["ident"] else []}
    assert clave == CLAVE, "la clave de la página solo sirve para su identidad"
    if ruta == "77":
        return (200, {"id": "77", "access_token": CLAVE_PAG}) if MUNDO["pagina_ok"] else error(10, "No")
    if metodo == "POST":
        return 200, {"id": f"n{len(POSTS)}", "success": True}
    if ruta == "s1/ads":
        if MUNDO.get("sin_leer"):
            return error(1, "No disponible")
        return 200, {"data": [{"id": f"a{i}", "name": f"Anuncio {i}", "status": "ACTIVE", "creative": c}
                              for i, c in enumerate(MUNDO["ads"])]}
    if ruta.endswith("/ads"):              # los de la copia; Meta aún no dice su publicación
        return 200, {"data": [{"id": f"x{i}", "name": c["name"], "status": c["status"], "creative": {"id": f"y{i}"}}
                              for i, (q, c) in enumerate(POSTS) if q == "act_1/ads"]}
    if ruta == "a0":
        return 200, {"id": "a0", "name": "Anuncio 0", "adset_id": "s1", "status": "ACTIVE", "creative": MUNDO["ads"][0]}
    if ruta == "c1":
        return 200, {"id": "c1", "name": "Campaña"}
    if ruta == "c1/adsets":
        return 200, {"data": []}
    return 200, {"id": ruta, "name": "Conjunto", "campaign_id": "c1", "daily_budget": "500",
                 "destination_type": "WHATSAPP", "targeting": {"geo_locations": {"countries": ["CO"]}},
                 "promoted_object": {"page_id": "77", "whatsapp_phone_number": "573000004001"}}


class Resp:
    def __init__(self, estado, cuerpo):
        self.status_code, self.text, self.headers, self.content = estado, json.dumps(cuerpo), {}, b""

    def json(self):
        return json.loads(self.text)


def pedir(self, metodo, url, params=None, data=None, headers=None, files=None, timeout=None, **k):
    ruta = urlparse(url).path.strip("/").partition("/")[2]
    todo = {**self.params, **(params or {}), **(data or {})}
    clave = todo.pop("access_token")
    PEDIDOS.append((metodo, ruta))
    if metodo == "POST":
        cuerpo = {a: json.loads(b) if isinstance(b, str) and b[:1] in "[{" else b for a, b in todo.items()}
        POSTS.append((ruta, cuerpo))
    return Resp(*contesta(metodo, ruta, todo, clave))


requests.Session.request = pedir


def mundo(*ads, ident="pbia9", pagina_ok=True, **x):
    MUNDO.clear()
    MUNDO.update(ads=list(ads), ident=ident, pagina_ok=pagina_ok, **x)
    fb._IDENTIDADES.clear()
    POSTS.clear(); PEDIDOS.clear()


def duplicar(nivel="adset", ident="s1", n=1, **k):
    return fb.duplicar_objeto(nivel, ident, n, 5.0, conexion_id=1, cuenta_id="act_1", cuenta_nombre="C", moneda="USD", **k)


def creados():
    return [c["creative"] for r, c in POSTS if r == "act_1/ads"]


BIEN = []


def caso(que, ok, x=""):
    BIEN.append(bool(ok))
    print(f"{'✅' if ok else '❌'} {que}" + ("" if ok else f" → {x}"))


mundo(NORMAL); r = duplicar()
MISMA = {"object_story_id": "77_5", "instagram_user_id": "pbia9", "url_tags": "a=b"}
caso("Conjunto: misma publicación, con la identidad de la página", creados() == [MISMA], (r, creados()))
caso("Todo nace en pausa", all(c.get("status") == "PAUSED" for q, c in POSTS if q in ("act_1/ads", "act_1/adsets")), POSTS)
caso("Si la página ya tiene identidad, no se crea otra", ("POST", "77/page_backed_instagram_accounts") not in PEDIDOS)
mundo(NORMAL); r = duplicar("ad", "a0", 2)
caso("Anuncio suelto, 2 copias: igual, y conserva los «me gusta»", creados() == [MISMA] * 2 and r["post_reutilizado"] == 2, r)
mundo(NORMAL, ident=""); r = duplicar()
orden = [q for q, _ in POSTS]
caso("Sin identidad: la crea antes que el conjunto", orden == ["77/page_backed_instagram_accounts", "act_1/adsets", "act_1/ads"]
     and creados() == [MISMA], orden)
mundo({**NORMAL, "instagram_user_id": "pbia9"}); duplicar()
caso("El original ya la usa: va el mismo creativo", creados() == [{"creative_id": "cr1"}], creados())
mundo(SALUDO); r = duplicar(); c = creados()[0]; v = c["object_story_spec"]["video_data"]
caso("Con mensaje de bienvenida: se conserva y se avisa", v["page_welcome_message"] and "image_url" not in v and v["image_hash"] == "h1"
     and (c["object_story_spec"]["page_id"], c["object_story_spec"]["instagram_user_id"]) == ("77", "pbia9")
     and "publicación nueva" in str(r["exitosas"][0]["avisos"]), (c, r))
mundo(VARIAS); duplicar(); c = creados()[0]
caso("Con varias versiones: se conservan", c["asset_feed_spec"] == {"bodies": [{"text": "A"}, {"text": "B"}]}
     and c["object_story_spec"]["instagram_user_id"] == "pbia9", c)
mundo(NORMAL, SALUDO); duplicar()
caso("Nunca sale una cuenta de Instagram real", len(creados()) == 2 and "real1" not in json.dumps(creados()), creados())
mundo(NORMAL, sin_permiso=True); r = duplicar()
caso("La página no deja: no crea nada y dice por qué", POSTS == [] and "Sin permiso en la página" in str(r["error_global"]), (POSTS, r))
mundo(NORMAL, sin_leer=True); r = duplicar()
caso("No se pueden leer los anuncios: no deja un conjunto vacío", POSTS == [] and r["fallidas"], (POSTS, r))
mundo(NORMAL, pagina_ok=False); duplicar()
caso("Meta no entrega la clave de la página: usa la de anuncios", creados() == [MISMA], creados())
mundo(NORMAL, ident=""); r = duplicar("ad", "a0", dry_run=True)
rev = fb.revisar_duplicado("adset", "s1", 5.0, 1, "act_1", "USD")
caso("Comprobar no crea nada, tampoco la identidad", all("validate_only" in str(c.get("execution_options")) for _, c in POSTS)
     and all(x["ok"] for x in rev) and rev, (POSTS, rev))
mundo(NORMAL, SALUDO)
def copiar():
    return fb.copia_exacta("s1", "Copia", 5.0, 1, "act_1", "C", "USD", None, lambda: True, lambda i: None)


r = copiar()
caso("La copia de las reglas también la usa", r["estado"] == "lista" and [c.get("instagram_user_id") or
     c["object_story_spec"]["instagram_user_id"] for c in creados()] == ["pbia9", "pbia9"], (r, creados()))
r = copiar()
caso("Y al repetirla no crea los anuncios otra vez", r["estado"] == "lista" and len(creados()) == 2, (r, creados()))
bit = json.dumps([dict(x) for x in db.filas("SELECT * FROM bitacora")], default=str)
caso("Ninguna clave en registros ni en la bitácora", not any(k in t for k in (CLAVE, CLAVE_PAG) for t in REGISTRO + [bit]))

print(f"\n{sum(BIEN)} de {len(BIEN)}")
sys.exit(not all(BIEN))
