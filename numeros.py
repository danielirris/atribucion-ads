"""
numeros.py — a qué WhatsApp llegan los mensajes de cada conjunto (v199)

Facebook casi nunca dice el número del conjunto. Se busca en este orden y se usa el primero:
  1. conjunto  su `promoted_object`, pedido campo por campo. Si solo trae el identificador del número,
               FlujoChat dice cuál es (lo lee con la clave de WhatsApp del canal)
  2. anuncio   el botón o el enlace de WhatsApp del creativo
  3. chats     por qué número entraron sus chats de 7 días en FlujoChat, si todos fueron por el mismo
  4. pagina    el número de la página, si no se le conoce otro
Si el del anuncio no es el de los chats queda `alerta`: las reglas no lo tocan y duplicar pide elegir.
Un número de la página se muestra, pero para duplicar hay que confirmarlo: la página puede decir uno y
los mensajes llegar a otro.

Lo de Facebook se guarda 6 horas. Los chats se miran cada vez: no gastan llamados de Facebook.
"""
import json
import re
import threading
from collections import defaultdict
from datetime import timedelta
from typing import Optional
from urllib.parse import unquote

import db
import flujochat_source

HORAS_CACHE = 6
HORAS_ERROR = 1              # con un error de Facebook se vuelve a intentar antes
SEGUROS = ("conjunto", "anuncio", "chats")      # con estos se puede duplicar sin preguntar
CAMPOS_PROMO = ("promoted_object{page_id,whatsapp_phone_number,whats_app_business_phone_number_id,"
                "pixel_id,custom_event_type}")
_CAMPOS_CREATIVO = "id,effective_object_story_id,object_story_spec,asset_feed_spec"
_LOCK = threading.Lock()     # una puesta al día a la vez

_ENLACE = re.compile(r"(?:api\.whatsapp\.com/send/?\?(?:[^\s\"'<>]*&)?phone=|wa\.me/|whatsapp://send/?\?"
                     r"(?:[^\s\"'<>]*&)?phone=)[+\s]*(\d{8,15})(?!\d)", re.IGNORECASE)


def _fb():
    import facebook_api      # facebook_api también usa este módulo
    return facebook_api


def limpio(texto) -> str:
    """El texto de un error, sin claves ni direcciones."""
    t = re.sub(r"https?://\S+", "", str(texto or ""))
    return re.sub(r"\bEA[A-Za-z0-9]{12,}|access_token\S*", "[clave]", t).strip()[:220]


# --------------------------------------------------------------------------- #
#  Decidir (sin internet)
# --------------------------------------------------------------------------- #
def _unicos(numeros) -> list:
    """Sin repetir el mismo número escrito de dos formas (52 y 521)."""
    salida = []
    for n in numeros:
        n = _fb().solo_digitos(n)
        if n and not any(_fb().mismo_numero(n, x) for x in salida):
            salida.append(n)
    return salida


def _fines(numeros) -> str:
    return " y ".join(n[-4:] for n in numeros)


def decidir(h: dict, otros_de_la_pagina=()) -> dict:
    """{"numero", "fuente", "motivo", "alerta"} a partir de lo que dijo cada lugar.
    `h`: {"conjunto", "anuncio", "pagina", "pedido"}: {"numero", "error"} y "chats": {número: cuántos}
    o None si FlujoChat no contestó. `numero` "no" = no manda a WhatsApp."""
    def de(lugar, campo="numero"):
        return (h.get(lugar) or {}).get(campo) or ""
    del_conjunto = "" if de("conjunto") == "no" else de("conjunto")
    del_anuncio = _unicos((h.get("anuncio") or {}).get("numeros") or [])
    escrito = del_conjunto or (del_anuncio[0] if len(del_anuncio) == 1 else "")
    pedido = de("pedido")
    chats = _unicos(h["chats"]) if h.get("chats") else []
    esperado = escrito or pedido
    if esperado and chats and not any(_fb().mismo_numero(esperado, n) for n in chats):
        return {"numero": chats[0] if len(chats) == 1 else "", "fuente": "chats", "motivo": "",
                "alerta": f"Número distinto: {'anuncio' if escrito else 'pedido'} {esperado[-4:]} / "
                          f"chats {_fines(chats)}"}

    def listo(numero, fuente):
        return {"numero": numero, "fuente": fuente, "motivo": "", "alerta": ""}
    if escrito:
        return listo(escrito, "conjunto" if del_conjunto else "anuncio")
    if len(chats) == 1:
        return listo(chats[0], "chats")
    if pedido:
        return listo(pedido, "pedido")
    if de("conjunto") == "no" and not h.get("boton") and not chats:
        return listo("no", "conjunto")
    pagina = de("pagina")
    otros = [n for n in _unicos(otros_de_la_pagina) if pagina and not _fb().mismo_numero(n, pagina)]
    if pagina and not chats and not otros and len(del_anuncio) < 2:
        return listo(pagina, "pagina")
    # El motivo más útil primero: lo que la persona puede arreglar.
    errores = [de(x, "error") for x in ("conjunto", "anuncio", "pagina")]
    motivo = (next((e for e in errores if "token" in e), "")
              or (f"los chats entran por varios números: {_fines(chats)}" if chats else "")
              or ("el anuncio trae varios números" if len(del_anuncio) > 1 else "")
              or (f"sin chats todavía y la página usa varios números: {_fines([pagina, *otros])}"
                  if otros else "")
              or next((e for e in errores if e), "")
              or ("está apagado: se busca al duplicarlo o encenderlo" if h.get("sin_leer") else "")
              or ("FlujoChat no contestó" if h.get("chats") is None else "sin chats todavía"))
    return {"numero": "", "fuente": "", "motivo": motivo, "alerta": ""}


def explicar(h: dict) -> list:
    """Qué dijo cada lugar, en una línea cada uno: para ver cuál falla y por qué."""
    def linea(nombre, d, vacio):
        d = d or {}
        ns = d.get("numeros") or ([d["numero"]] if d.get("numero") else [])
        if ns == ["no"]:
            return f"{nombre}: no manda a WhatsApp"
        return f"{nombre}: " + (_fines(ns) if ns else d.get("detalle") or d.get("error") or vacio)
    chats = h.get("chats")
    return [linea("Conjunto", h.get("conjunto"), "Facebook no entrega el número"),
            linea("Anuncio", h.get("anuncio"), "está apagado, no se consultó" if h.get("sin_leer")
                  else "el enlace no trae número"),
            "Chats: " + ("FlujoChat no contestó" if chats is None else ", ".join(
                f"{c} por el {n[-4:]}" for n, c in chats.items()) or "ninguno en 7 días"),
            linea("Página", h.get("pagina"), "sin consultar")]


def explicado(adset_id) -> list:
    f = db.filas("SELECT hechos FROM wa_conjuntos WHERE adset_id = ?", [str(adset_id or "")])
    return explicar(json.loads(f[0]["hechos"])) if f else []


# --------------------------------------------------------------------------- #
#  Leer en Facebook
# --------------------------------------------------------------------------- #
def _error(e, que: str) -> dict:
    """{"error": motivo corto, "detalle": lo que dijo Facebook sin claves}."""
    fb = _fb()
    try:
        cod = int(e.api_error_code())
    except Exception:
        cod = None
    corto = ("Facebook pidió esperar" if fb._es_rate_limit(e) else "token sin acceso" if cod == 190 else
             f"sin permiso en {que}" if cod in (3, 10, 100) or 200 <= (cod or 0) <= 299 else
             "Facebook no contestó")
    texto = limpio(fb._fmt_fb_error(e)) if cod is not None else type(e).__name__
    return {"numero": "", "error": corto, "detalle": f"{corto} ({texto})"}


def _sin_identificador() -> dict:
    """Facebook dio el identificador del número, pero FlujoChat no sabe cuál es."""
    corto = ("FlujoChat no contestó" if flujochat_source.numeros_conectados() is None
             else "su número no está conectado en FlujoChat")
    return {"error": corto, "detalle": f"Facebook solo dio el identificador: {corto}"}


def _en_creativo(x) -> list:
    """Los números de WhatsApp escritos en un creativo: en el botón o en cualquier enlace."""
    if isinstance(x, dict):
        directos = [v for k, v in x.items() if k in ("whatsapp_number", "whatsapp_phone_number")
                    and isinstance(v, (str, int))]
        return directos + [n for v in x.values() for n in _en_creativo(v)]
    if isinstance(x, (list, tuple)):
        return [n for v in x for n in _en_creativo(v)]
    return _ENLACE.findall(unquote(x)) if isinstance(x, str) else []


def _leer_facebook(api, adset_id: str, h: dict) -> bool:
    """Pregunta por el conjunto y sus anuncios. Devuelve False si Facebook pidió esperar."""
    fb = _fb()
    if not (h.get("conjunto") or {}).get("numero"):
        fb._contar_llamado()
        try:
            src = fb._a_dict(fb.AdSet(adset_id, api=api).api_get(
                fields=["destination_type", "optimization_goal", CAMPOS_PROMO]))
            promo = fb._a_dict(src.get("promoted_object") or {})
            n = fb._numero_de(src)
            h["conjunto"] = {"numero": n or ("" if fb._usa_whatsapp(src) or not (
                src.get("destination_type") or promo) else "no"), "error": ""}
            if not n and promo.get("whats_app_business_phone_number_id"):
                h["conjunto"].update(_sin_identificador())
            h["pagina_id"] = str(promo.get("page_id") or h.get("pagina_id") or "")
        except Exception as e:
            h["conjunto"] = _error(e, "la cuenta")
            if fb._es_rate_limit(e):
                return False
    fb._contar_llamado()
    try:
        ads = [fb._a_dict(a) for a in fb.AdSet(adset_id, api=api).get_ads(
            fields=["effective_status", f"creative{{{_CAMPOS_CREATIVO}}}"], params={"limit": 25})]
    except Exception as e:
        h["anuncio"] = {**_error(e, "el anuncio"), "numeros": []}
        return not fb._es_rate_limit(e)
    creativos = [fb._a_dict(a.get("creative") or {}) for a in ads
                 if a.get("effective_status") not in ("DELETED", "ARCHIVED")]
    h["anuncio"] = {"numeros": _unicos(n for c in creativos for n in _en_creativo(c)), "error": ""}
    h["boton"] = "WHATSAPP_MESSAGE" in json.dumps(creativos, default=str)
    for c in creativos:
        if not h.get("pagina_id"):
            h["pagina_id"] = str(fb._a_dict(c.get("object_story_spec") or {}).get("page_id")
                                 or str(c.get("effective_object_story_id") or "").partition("_")[0])
    return True


def leer_pagina(api, pagina_id: str) -> dict:
    """{"numero", "error", "detalle"?} del WhatsApp de una página."""
    if not pagina_id:
        return {"numero": "", "error": "Facebook no dice de qué página es"}
    _fb()._contar_llamado()
    try:
        r = api.call("GET", (str(pagina_id),), params={"fields": "whatsapp_number"}).json()
        n = _fb().solo_digitos(r.get("whatsapp_number"))
        return {"numero": n, "error": "" if n else "Facebook no entrega el número de la página"}
    except Exception as e:
        return _error(e, "la página")


# --------------------------------------------------------------------------- #
#  Guardar y consultar
# --------------------------------------------------------------------------- #
def _filas() -> dict:
    return {f["adset_id"]: {**f, "hechos": json.loads(f["hechos"] or "{}")}
            for f in db.filas("SELECT * FROM wa_conjuntos")}


def _guardar(adset_id: str, h: dict, r: dict, cuando: Optional[str]) -> None:
    db.ejecutar("INSERT OR REPLACE INTO wa_conjuntos VALUES (?, ?, ?, ?, ?, ?, ?)",
                [adset_id, r["numero"], r["fuente"], r["motivo"], r["alerta"],
                 json.dumps(h, ensure_ascii=False), cuando])


def _chats_de(todos: Optional[dict], ad_ids, antes: Optional[dict]) -> Optional[dict]:
    """Los chats de esos anuncios por número. Sin chats en 7 días vale lo último que se supo."""
    suma = defaultdict(int)
    for i in ad_ids:
        for n, c in ((todos or {}).get(str(i)) or {}).items():
            suma[n] += c
    if suma:
        return dict(sorted(suma.items(), key=lambda x: -x[1]))
    return antes or (None if todos is None else {})


def _vencido(f: Optional[dict]) -> bool:
    cuando = db.a_fecha((f or {}).get("cuando"))
    if not cuando:
        return True
    h = f["hechos"]
    malo = any((h.get(x) or {}).get("error") for x in ("conjunto", "anuncio", "pagina"))
    return db.ahora() - cuando > timedelta(hours=HORAS_ERROR if malo else HORAS_CACHE)


def _otros(hechos: dict) -> dict:
    """{página: [números que usan sus conjuntos]}: si hay más de uno, la página no decide."""
    salida = defaultdict(list)
    for h in hechos.values():
        if h.get("pagina_id"):
            conj = (h.get("conjunto") or {}).get("numero")
            salida[h["pagina_id"]] += [*([conj] if conj not in ("", "no", None) else []),
                                       *((h.get("anuncio") or {}).get("numeros") or []),
                                       *(h.get("chats") or {})]
    return salida


def actualizar() -> None:
    """Pone al día el número de todos los conjuntos. Facebook solo se consulta por los encendidos
    cuyo dato ya venció."""
    with _LOCK:
        fb, viejas = _fb(), _filas()
        conjuntos = defaultdict(list)
        for a in db.obtener_anuncios():
            if a.get("adset_id"):
                conjuntos[str(a["adset_id"])].append(a)
        chats, hechos, cuando = flujochat_source.chats_por_anuncio(), {}, {}
        apis, frenadas = {}, set()

        def api_de(con):
            if con not in apis:
                apis[con] = fb._api_para_conexion(con) if fb.SDK_DISPONIBLE else None
            return apis[con]
        for ident, ads in conjuntos.items():
            f = viejas.get(ident)
            h = dict(f["hechos"]) if f else {}
            cuando[ident] = f["cuando"] if f else None
            crudo = next((a["wa_crudo"] for a in ads if a.get("wa_crudo")), "")
            if crudo:
                h["conjunto"] = {"numero": crudo, "error": ""}
            h["chats"] = _chats_de(chats, [a["ad_id"] for a in ads], h.get("chats"))
            con = ads[0].get("conexion_id")
            encendido = any(a.get("effective_status") == "ACTIVE" for a in ads)
            if not crudo and encendido and _vencido(f) and con not in frenadas:
                if api_de(con) is None:
                    h["conjunto"] = {"numero": "", "error": "la cuenta no tiene token"}
                elif _leer_facebook(api_de(con), ident, h):
                    h["pagina"] = None              # se vuelve a leer abajo si hace falta
                    cuando[ident] = db.a_texto(db.ahora())
                else:
                    frenadas.add(con)
            h["sin_leer"] = not encendido and not cuando[ident]
            hechos[ident] = h
        paginas, otros = {}, _otros(hechos)
        for ident, h in hechos.items():
            con, r = conjuntos[ident][0].get("conexion_id"), decidir(h)
            if (not r["numero"] and not r["alerta"] and not h["sin_leer"] and not h.get("pagina")
                    and con not in frenadas and api_de(con) is not None):
                llave = (con, h.get("pagina_id") or "")
                if llave not in paginas:
                    paginas[llave] = leer_pagina(api_de(con), llave[1])
                h["pagina"] = paginas[llave]
            r = decidir(h, otros.get(h.get("pagina_id"), ()))
            _guardar(ident, h, r, cuando[ident])


def actualizar_seguro() -> None:
    """Igual, pero un tropiezo aquí nunca detiene la carga de anuncios ni las reglas."""
    try:
        actualizar()
    except Exception as e:
        print(f"[numeros] no se pudo poner al día ({type(e).__name__})", flush=True)


def de_conjunto(api, adset_id: str, max_seg: int = 0) -> dict:
    """El número de UN conjunto, leído ahora (al duplicar). Trae además "seguro" (se puede copiar sin
    preguntar), "usa" (manda a WhatsApp), "candidatos" para elegir y "hechos"."""
    adset_id = str(adset_id)
    viejas = _filas()
    f = viejas.get(adset_id)
    cuando = db.a_fecha((f or {}).get("cuando"))
    h = dict(f["hechos"]) if f else {}
    if not cuando or (db.ahora() - cuando).total_seconds() >= max_seg:
        if (h.get("conjunto") or {}).get("numero") == "no" or (h.get("conjunto") or {}).get("error"):
            h.pop("conjunto")
        ads = [a["ad_id"] for a in db.obtener_anuncios() if str(a.get("adset_id") or "") == adset_id]
        h["chats"] = _chats_de(flujochat_source.chats_por_anuncio(30), ads, h.get("chats"))
        if api is not None and _leer_facebook(api, adset_id, h):
            cuando = db.ahora()
            h["pagina"] = leer_pagina(api, h.get("pagina_id"))
        h["sin_leer"] = False
    otros = _otros({**{i: x["hechos"] for i, x in viejas.items()}, adset_id: h})
    r = decidir(h, otros.get(h.get("pagina_id"), ()))
    _guardar(adset_id, h, r, db.a_texto(cuando) if cuando else None)
    conj = (h.get("conjunto") or {}).get("numero")
    return {**r, "hechos": h, "seguro": bool(r["numero"] and r["fuente"] in SEGUROS and not r["alerta"]),
            "usa": bool(h.get("boton") or h.get("chats") or (conj and conj != "no")),
            "pagina_id": h.get("pagina_id") or "",
            "candidatos": _unicos([*(h.get("chats") or {}), *([conj] if conj not in ("no", None) else []),
                                   *((h.get("anuncio") or {}).get("numeros") or []),
                                   (h.get("pedido") or {}).get("numero"),
                                   (h.get("pagina") or {}).get("numero")])}


def copia_confirmada_por_pagina(api, pagina_id, esperado: str) -> bool:
    """Facebook no devolvió el número de una copia. Si el de la página es el mismo que se pidió, la
    copia solo pudo quedar con ese: sin número usaría el de la página."""
    return bool(pagina_id) and _fb().mismo_numero(leer_pagina(api, pagina_id)["numero"], esperado)


def anotar_pedido(adset_id, numero: str, pagina_id="") -> None:
    """Una copia creada aquí cuyo número Facebook no dejó comprobar: se anota el que se pidió."""
    h = {"pedido": {"numero": numero}, "pagina_id": str(pagina_id or ""), "chats": {}}
    _guardar(str(adset_id), h, decidir(h), None)
