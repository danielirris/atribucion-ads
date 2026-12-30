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
import parejas                     # noqa: E402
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
    if ruta in ("77", "88"):
        return (200, {"id": ruta, "access_token": CLAVE_PAG}) if MUNDO["pagina_ok"] else error(10, "No")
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
                 **({"optimization_goal": "OFFSITE_CONVERSIONS"} if MUNDO.get("pixel") else {}),
                 "promoted_object": {**({"pixel_id": next((c["promoted_object"].get("pixel_id") for q, c in POSTS if q == "act_1/adsets"
                                                           and ruta != "s1"), MUNDO["pixel"])} if MUNDO.get("pixel") else {}),
                                     "page_id": next((c["promoted_object"]["page_id"] for q, c in POSTS if q == "act_1/adsets"
                                                      and ruta != "s1"), MUNDO.get("pagina", "77")),
                                     "whatsapp_phone_number": "573000004001"}}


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
fichas = {f["nivel"]: f for f in db.filas("SELECT * FROM preparacion")}
caso("La copia queda anotada con su original y su anuncio adentro", set(fichas) == {"adset", "ad"}
     and fichas["adset"]["id"] == str(r["exitosas"][0]["id"]) and fichas["adset"]["origen_id"] == "s1"
     and fichas["ad"]["adset_id"] == fichas["adset"]["id"] and not fichas["adset"]["fallo"], fichas)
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

# --- Parejas: cada número con su página oficial
LISTA = """Pareja oficial número → página para el perfil UNO (solo este):
3000004001 → Velas Ana (88000)
3000004002 → velas luz
Página vieja (77000) → sin número, no usar para anuncios."""
datos = parejas.leer_texto(LISTA)
sin = parejas.completar(datos, [{"id": "99", "name": "Velas Luz"}, {"id": "5", "name": "Otra"}])
caso("Entiende la lista tal cual y busca por nombre la que no trae identificador", not datos["errores"] and not sin
     and [(p["numero"], p["pagina_id"]) for p in datos["parejas"]] == [("3000004001", "88000"), ("3000004002", "99")]
     and datos["vetadas"][0]["pagina_id"] == "77000", (datos, sin))
malos = parejas.leer_texto("300 → X\n3000004001 → A (12345)\n+57 3000004001 → B (12346)")
caso("Avisa de un número incompleto o repetido", len(malos["errores"]) == 2, malos)
caso("Avisa si la clave no ve esa página", len(parejas.completar(parejas.leer_texto("3000004009 → Nadie"), [])) == 1)
datos["parejas"][0]["pagina_id"], datos["vetadas"][0]["pagina_id"] = "88", "77"     # las del Facebook inventado
parejas.guardar(1, LISTA, datos)


def paginas_puestas():
    return [c["promoted_object"]["page_id"] for q, c in POSTS if q == "act_1/adsets"]


mundo(NORMAL); r = duplicar(activar=True)
spec = creados()[0].get("object_story_spec") or {}
caso("Original en otra página: conjunto y anuncio salen en la oficial", paginas_puestas() == ["88"] and spec.get("page_id") == "88"
     and spec.get("instagram_user_id") == "pbia9" and spec["video_data"]["video_id"] == "v1" and "77" not in json.dumps(creados()), (r, creados()))
caso("Y avisa que empieza sin «me gusta»", any("estaba en otra página" in a for a in r["exitosas"][0]["avisos"]), r)
OFICIAL = {**NORMAL, "effective_object_story_id": "88_5", "object_story_spec": {**NORMAL["object_story_spec"], "page_id": "88"}}
mundo(OFICIAL, pagina="88"); r = duplicar()
caso("Original ya en la oficial: conserva la publicación", paginas_puestas() == ["88"] and creados()[0].get("object_story_id") == "88_5", creados())
mundo(NORMAL); r = duplicar(numeros={"s1": "573000004009"})
caso("Un número sin pareja no crea nada", not POSTS and "no tiene una página asignada" in (r["error_global"] or ""), (r, POSTS))
mundo(NORMAL); r = duplicar("ad", "a0")
caso("Anuncio suelto en un conjunto con otra página: no se crea y dice qué hacer", not POSTS and "Duplica el conjunto completo" in (r["error_global"] or ""), r)
mundo(OFICIAL, pagina="88"); r = duplicar("ad", "a0")
caso("Anuncio suelto en la página oficial: se crea", len(creados()) == 1 and creados()[0].get("object_story_id") == "88_5", r)
mundo({k: v for k, v in NORMAL.items() if k != "object_story_spec"}); r = duplicar()
caso("Una publicación ya hecha en otra página no se puede pasar: no crea nada", not POSTS and "no se puede pasar" in (r["error_global"] or ""), r)
mundo(NORMAL); r = copiar()
caso("La copia de las reglas también sale en la oficial", r["estado"] == "lista" and paginas_puestas() == ["88"]
     and creados()[0]["object_story_spec"]["page_id"] == "88", (r, creados()))
r = copiar()
caso("Y al repetirla no la duplica", r["estado"] == "lista" and len(creados()) == 1, (r, creados()))
C = [{"id": "s1", "page_id": "77"}]
av, puede = fb.paginas_de_copias(C, {"s1": "573000004001"}, 1)
caso("La ventana avisa el cambio de página antes de crear", puede and av[0][0] == "warning" and "Velas Ana" in av[0][1], av)
av, puede = fb.paginas_de_copias(C, {"s1": "573000004009"}, 1)
caso("Y no deja seguir con un número sin pareja", not puede and av[0][0] == "error", av)
db.ejecutar("INSERT INTO conexiones (id, alias, app_id, app_secret, token, activo) VALUES (2, 'Dos', '1', 's', ?, 1)", [CLAVE])
mundo(NORMAL); r = fb.duplicar_objeto("adset", "s1", 1, 5.0, conexion_id=2, cuenta_id="act_1", cuenta_nombre="C", moneda="USD")
caso("Otro perfil sin parejas sigue igual que antes", paginas_puestas() == ["77"] and creados() == [MISMA], (r, creados()))
fc = parejas.para_flujochat()
caso("FlujoChat recibe la lista, sin claves", len(fc) == 1 and fc[0]["parejas"][0]["paginaId"] == "88"
     and CLAVE not in json.dumps(fc) and "texto" not in json.dumps(fc), fc)
parejas.guardar(1, "", parejas.leer_texto(""))
caso("Lista vacía: sin restricción", parejas.de(1) == {} and parejas.pagina_de({}, "1") is None)

# --- El pixel es el del producto de la campaña
import flujochat_source as fs      # noqa: E402
from unittest import mock          # noqa: E402

os.environ["FLUJOCHAT_SSO_SECRET"], fs.config.FLUJOCHAT_API_URL = "s" * 48, "https://api.ejemplo.test"
db.upsert_anuncio("a0", "Anuncio 0", adset_id="s1", campaign_id="c1", conexion_id=1)
FC = [200, []]


def prod(nombre, pixel, *anuncios):          # los dos productos atienden el mismo número
    return {"id": nombre, "nombre": nombre, "pixel": pixel, "anuncios": list(anuncios), "numeros": ["+57 300 000 4001"]}


def fc_post(url, **k):
    x = mock.Mock(status_code=FC[0] if url.endswith("/ads/pixeles") else 404)
    x.json.return_value = {"productos": FC[1], "parejas": []}
    return x


def flujochat(*productos, estado=200):
    FC[:] = [estado, list(productos)]
    fs._PIXELES.update(cuando=0.0, datos=None)


def pixeles_puestos():
    return [c["promoted_object"].get("pixel_id") for q, c in POSTS if q == "act_1/adsets"]


fs.requests.post = fc_post
velas, duelo = prod("Velas", "px-velas", "a0"), prod("Duelo", None, "z1")
flujochat(velas, duelo)
mundo(NORMAL, pixel="px-viejo"); r = duplicar()
caso("La copia lleva el pixel del producto, no el del original", pixeles_puestos() == ["px-velas"] and r["exitosas"], (r, POSTS))
flujochat(prod("Velas", "px-velas", "z1"), prod("Origami", "px-ori", "a0"))
mundo(NORMAL, pixel="px-viejo"); duplicar()
caso("Dos productos en el mismo número: manda el de la campaña", pixeles_puestos() == ["px-ori"], pixeles_puestos())
mundo(NORMAL, pixel="px-viejo"); r = copiar()
caso("La copia de las reglas también, y se enciende", r["estado"] == "lista" and pixeles_puestos() == ["px-ori"], r)
flujochat(prod("Duelo", None, "a0"))
mundo(NORMAL, pixel="px-viejo"); r = duplicar()
caso("Producto sin pixel: no crea nada y nombra al producto", not POSTS and "«Duelo» no tiene pixel" in (r["error_global"] or ""), r)
rev = fb.revisar_duplicado("adset", "s1", 5.0, 1, "act_1", "USD")
caso("Comprobar lo dice igual", rev == [{"que": "Pixel", "ok": False, "error": r["error_global"]}], rev)
mundo(NORMAL, pixel="px-viejo"); r = copiar()
caso("Las reglas tampoco crean", r["estado"] == "mala" and not POSTS, (r, POSTS))
mundo(NORMAL); r = duplicar()
caso("Un conjunto que no usa pixel se copia igual que antes", r["exitosas"] and pixeles_puestos() == [None], r)
flujochat(prod("Velas", "px-velas"))
mundo(NORMAL, pixel="px-viejo"); r = duplicar()
caso("No se sabe el producto: no adivina", not POSTS and "todavía no sabe de qué producto" in (r["error_global"] or ""), r)
flujochat(estado=500)
mundo(NORMAL, pixel="px-viejo"); r = duplicar()
caso("FlujoChat no contesta: no crea nada", not POSTS and "FlujoChat no contestó" in (r["error_global"] or ""), r)
mundo(NORMAL, pixel="px-viejo"); r = copiar()
caso("Y las reglas lo vuelven a intentar", r["estado"] == "error" and not POSTS, r)
flujochat(velas)
mundo(NORMAL, pixel="px-viejo"); r = duplicar("ad", "a0")
caso("Anuncio suelto en un conjunto con otro pixel: dice qué hacer", not POSTS and "Duplica el conjunto completo" in (r["error_global"] or ""), r)
mundo(NORMAL, pixel="px-velas"); r = duplicar("ad", "a0")
caso("Anuncio suelto con el pixel correcto: se crea", len(creados()) == 1, r)
CO = {"id": "s1", "campaign_id": "c1", "usa_pixel": True, "pixel_id": "px-viejo"}
av, puede = fb.pixeles_de_copias("adset", [CO], {"s1": "573000004001"})
caso("La ventana avisa antes", puede and av == [("warning", av[0][1])] and "«Velas»" in av[0][1], av)
av, puede = fb.pixeles_de_copias("adset", [{**CO, "pixel_id": "px-velas"}], {"s1": "573000004009"})
caso("Y avisa si el número elegido no es de ese producto", puede and [x[0] for x in av] == ["caption", "warning"], av)
caso("El identificador del pixel no sale en los avisos", "px-" not in str(av))

print(f"\n{sum(BIEN)} de {len(BIEN)}")
sys.exit(not all(BIEN))
