"""Con qué cuenta de Instagram sale un anuncio: siempre la de su página de Facebook («Usar página de
Facebook», page-backed), nunca una cuenta de Instagram real. Sin red: solo arma lo que se envía a Meta."""

# Lo que se lee de cada creativo para poder copiarlo.
CAMPOS = "id,effective_object_story_id,object_story_id,object_story_spec,asset_feed_spec,url_tags,instagram_user_id"


def _buscar(dato, clave):
    if isinstance(dato, dict):
        return bool(dato.get(clave)) or any(_buscar(x, clave) for x in dato.values())
    return isinstance(dato, list) and any(_buscar(x, clave) for x in dato)


def publicacion(cr: dict) -> str:
    return str(cr.get("effective_object_story_id") or cr.get("object_story_id") or "")


def pagina(cr: dict) -> str:
    """La página del anuncio original: la copia usa la misma."""
    return str((cr.get("object_story_spec") or {}).get("page_id") or publicacion(cr).partition("_")[0])


def se_rearma(cr: dict) -> bool:
    """¿Hay que armar el anuncio de nuevo en vez de usar la misma publicación? Sí cuando trae varias
    versiones de texto o video, o un mensaje de bienvenida: Meta no documenta que se conserven al
    usar la publicación. El precio es que la copia empieza sin los «me gusta» del original."""
    return bool(cr.get("asset_feed_spec")) or _buscar(cr.get("object_story_spec") or {}, "page_welcome_message") \
        or not publicacion(cr)


def _cambiar(dato, viejo: str, nuevo: str):
    """La misma estructura con el identificador de la página cambiado donde aparezca suelto."""
    if isinstance(dato, dict):
        return {k: _cambiar(v, viejo, nuevo) for k, v in dato.items()}
    if isinstance(dato, list):
        return [_cambiar(x, viejo, nuevo) for x in dato]
    return nuevo if str(dato) == viejo else dato


def creativo(cr: dict, instagram: str, otra_pagina: str = "") -> dict:
    """Lo que va en `creative` al crear la copia. Vacío si no se pudo leer el original. Con `otra_pagina`
    el anuncio se arma de nuevo en esa página: una publicación no se puede pasar de una a otra."""
    mudar = bool(otra_pagina) and str(otra_pagina) != pagina(cr)
    if not mudar and str(cr.get("instagram_user_id") or "") == str(instagram) and cr.get("id"):
        return {"creative_id": cr["id"]}
    extra = {"url_tags": cr["url_tags"]} if cr.get("url_tags") else {}
    if not mudar and not se_rearma(cr):
        return {"object_story_id": publicacion(cr), "instagram_user_id": str(instagram), **extra}
    spec = {k: v for k, v in (cr.get("object_story_spec") or {}).items() if k != "instagram_actor_id"}
    if not spec.get("page_id"):
        return {}
    if mudar:
        if not any(isinstance(v, dict) for v in spec.values()) and not cr.get("asset_feed_spec"):
            return {}                    # es una publicación ya hecha: no trae con qué armarla
        spec = _cambiar(spec, pagina(cr), str(otra_pagina))
    for k, v in spec.items():            # Meta devuelve las dos, pero solo recibe una
        if isinstance(v, dict) and v.get("image_hash"):
            spec[k] = {a: b for a, b in v.items() if a not in ("image_url", "picture")}
    spec["instagram_user_id"] = str(instagram)
    if cr.get("asset_feed_spec"):
        extra["asset_feed_spec"] = {k: v for k, v in cr["asset_feed_spec"].items() if k != "id"}
    return {"object_story_spec": spec, **extra}
