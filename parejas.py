"""La pareja oficial de cada número de WhatsApp: con qué página de Facebook salen sus anuncios.

Se escribe en Conexiones, una lista por cada Business, y se guarda en la base (este repositorio es
público: aquí no van números ni páginas). Si un Business no tiene lista, todo sigue como siempre."""
import json
import re

CLAVE = "parejas_numero_pagina"
_FLECHA = re.compile(r"→|=>|->|⇒")
_ID = re.compile(r"\((\d{5,20})\)")


class SinPareja(Exception):
    """El número no tiene pareja, o la página no es la suya: no se crea nada."""


def digitos(x) -> str:
    return re.sub(r"\D", "", str(x or ""))


def mismo(a, b) -> bool:
    """La lista suele traer los números sin el código del país: valen los últimos 10 dígitos."""
    a, b = digitos(a), digitos(b)
    return len(a) >= 10 and len(b) >= 10 and a[-10:] == b[-10:]


def _nombre(texto) -> str:
    return _ID.sub("", texto).strip(" .,;:")


def leer_texto(texto: str) -> dict:
    """Entiende «3001234567 → Mi página (123456)» y «Otra página (789) → sin número». El identificador es
    opcional. Las líneas sin flecha se pasan por alto. {"parejas", "vetadas", "errores"}"""
    parejas, vetadas, errores = [], [], []
    for linea in (texto or "").splitlines():
        partes = _FLECHA.split(linea, maxsplit=1)
        if len(partes) != 2 or linea.strip().endswith(":"):      # texto suelto o un título
            continue
        izq, der = (x.strip() for x in partes)
        numero, ident = digitos(izq), _ID.search(der)
        if re.match(r"sin n[uú]mero", der, re.I):
            suya = _ID.search(izq)
            vetadas.append({"pagina_id": suya[1] if suya else "", "pagina": _nombre(izq)})
        elif 10 <= len(numero) <= 15 and not re.search(r"[A-Za-z]", izq) and (ident or _nombre(der)):
            if any(mismo(numero, p["numero"]) for p in parejas):
                errores.append(f"El número {numero} está dos veces.")
            parejas.append({"numero": numero, "pagina_id": ident[1] if ident else "", "pagina": _nombre(der)})
        else:
            errores.append(f"No entendí esta línea: {linea.strip()[:120]}")
    return {"parejas": parejas, "vetadas": vetadas, "errores": errores}


def completar(datos: dict, paginas: list) -> list:
    """Pone el identificador a las que solo traen nombre, con las páginas que ve la clave
    ([{"id", "name"}]). Devuelve lo que no se pudo resolver."""
    faltan = []
    for x in datos["parejas"] + datos["vetadas"]:
        if x["pagina_id"]:
            continue
        iguales = [str(p["id"]) for p in paginas
                   if str(p.get("name") or "").strip().casefold() == x["pagina"].casefold()]
        if len(iguales) == 1:
            x["pagina_id"] = iguales[0]
        else:
            faltan.append(f"La clave {'ve varias páginas llamadas' if iguales else 'no ve ninguna página llamada'} "
                          f"«{x['pagina']}». Escribe su identificador entre paréntesis.")
    usadas = [p["pagina_id"] for p in datos["parejas"] if p["pagina_id"]]
    if set(usadas) & {v["pagina_id"] for v in datos["vetadas"] if v["pagina_id"]}:
        faltan.append("Una página está con número y también «sin número».")
    return faltan


def de_guardado(valor, conexion_id) -> dict:
    """La lista de un Business dentro de lo guardado, o {} si no tiene."""
    try:
        x = json.loads(valor or "{}").get(str(conexion_id or 0)) or {}
    except (ValueError, AttributeError):
        return {}
    return x if x.get("parejas") or x.get("vetadas") else {}


def de(conexion_id) -> dict:
    import db
    return de_guardado(db.get_config(CLAVE), conexion_id)


def guardar(conexion_id, texto: str, datos: dict) -> None:
    import db
    todo = json.loads(db.get_config(CLAVE) or "{}")
    todo.pop(str(conexion_id), None)
    if datos["parejas"] or datos["vetadas"]:
        todo[str(conexion_id)] = {"texto": texto.strip(), "parejas": datos["parejas"], "vetadas": datos["vetadas"]}
    db.set_config(CLAVE, json.dumps(todo, ensure_ascii=False))


def pagina_de(regla: dict, numero):
    """La página oficial de un número: {"numero", "pagina_id", "pagina"}. None si no hay regla."""
    if not regla:
        return None
    p = next((p for p in regla["parejas"] if mismo(p["numero"], numero)), None)
    if not p or not p["pagina_id"]:
        raise SinPareja(f"El número ***{digitos(numero)[-4:]} no tiene una página asignada en este perfil. "
                        "No se creó nada. Elige otro número o agrégalo en Conexiones.")
    return p


def nombre_de(regla: dict, pagina_id) -> str:
    return next((p["pagina"] for p in regla.get("parejas", []) + regla.get("vetadas", [])
                 if p["pagina_id"] == str(pagina_id) and p["pagina"]), str(pagina_id))


def para_flujochat() -> list:
    """Todas las listas, para que FlujoChat aplique lo mismo al crear campañas."""
    import db
    cuentas = {}
    for a in db.obtener_anuncios(solo_activos=False):
        if a.get("cuenta_id"):
            cuentas.setdefault(str(a.get("conexion_id") or 0), set()).add(str(a["cuenta_id"]).replace("act_", ""))
    salida = []
    for c in db.obtener_conexiones():
        r = de(c["id"])
        if r:
            salida.append({
                "perfil": str(c.get("alias") or "Business")[:200], "cuentas": sorted(cuentas.get(str(c["id"]), ()))[:200],
                "parejas": [{"numero": p["numero"], "paginaId": p["pagina_id"], "pagina": p["pagina"][:200]} for p in r["parejas"][:100] if p["pagina_id"]],
                "vetadas": [{"paginaId": p["pagina_id"], "pagina": p["pagina"][:200]} for p in r["vetadas"][:100] if p["pagina_id"]]})
    return salida[:50]
