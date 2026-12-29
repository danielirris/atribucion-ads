"""El pixel de cada campaña es el de su PRODUCTO, nunca el del número ni el de la página.

La única fuente es la configuración del producto en FlujoChat (Ajustes → Links de entrega). De qué
producto es cada anuncio también lo dice FlujoChat: aquí no se guarda ni se adivina nada."""
import flujochat_source

DONDE = "Ponlo en FlujoChat: abre el producto → Ajustes → Links de entrega."


class SinPixel(Exception):
    """No se sabe el producto de la campaña o no tiene pixel: no se crea nada."""


class SinRespuesta(SinPixel):
    """FlujoChat no contestó: más tarde puede funcionar."""


def usa_pixel(conjunto: dict) -> bool:
    """Solo los que buscan compras en el pixel. Los de conversaciones se quedan como están."""
    promo = conjunto.get("promoted_object") or {}
    return bool(promo.get("pixel_id")) or conjunto.get("optimization_goal") == "OFFSITE_CONVERSIONS"


def productos():
    """Los productos con su pixel y sus anuncios. None si esta plataforma no está unida a FlujoChat."""
    try:
        datos = flujochat_source.pixeles_de_productos()
    except RuntimeError as e:
        raise SinRespuesta(f"No se pudo saber el pixel del producto: {e} No se creó nada.") from None
    return datos and datos["productos"]


def producto_de(lista: list, *grupos) -> dict:
    """El producto de una campaña. `grupos`: conjuntos de anuncios, del más cercano al más amplio (los
    del conjunto y después los de su campaña). Manda el primero que FlujoChat reconozca."""
    for ids in grupos:
        suyos = [p for p in lista if p["anuncios"] & set(ids)]
        if len(suyos) > 1:
            raise SinPixel("Hay anuncios de varios productos juntos (" + ", ".join(f"«{p['nombre']}»" for p in suyos)
                           + ") y no se sabe qué pixel usar. No se creó nada.")
        if suyos:
            return suyos[0]
    raise SinPixel("FlujoChat todavía no sabe de qué producto es esta campaña. No se creó nada. Pon el nombre del "
                   "producto en el de la campaña, o espera a que le escriba alguien.")


def con_pixel(producto: dict) -> dict:
    if not producto["pixel"]:
        raise SinPixel(f"«{producto['nombre']}» no tiene pixel. {DONDE} No se creó nada.")
    return producto


def de_conjunto(adset_id, campaign_id=None):
    """El producto (con pixel) de un conjunto ya guardado aquí. None si no hay FlujoChat."""
    lista = productos()
    if lista is None:
        return None
    import db
    suyos, hermanos = set(), set()
    for a in db.obtener_anuncios():
        if str(a.get("adset_id") or "") == str(adset_id):
            suyos.add(str(a["ad_id"]))
        if campaign_id and str(a.get("campaign_id") or "") == str(campaign_id):
            hermanos.add(str(a["ad_id"]))
    return con_pixel(producto_de(lista, suyos, hermanos))
