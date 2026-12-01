"""
Productos que escribe el usuario, para saber de cuál es cada campaña.

Cada producto tiene unas palabras. Una campaña es de ese producto si alguna sale COMPLETA
en su nombre (sin importar tildes, mayúsculas ni signos). Reglas:
- Lo que el usuario asigna a mano manda sobre las palabras.
- Si coinciden varios productos, la campaña queda en «Sin producto» hasta que él elija: así
  su gasto nunca se suma dos veces ni se le pone a un producto equivocado.
- Solo lee los nombres que la app ya tiene guardados. No consulta ni cambia nada en Facebook.
"""
import json
import re
import threading
import unicodedata
import uuid

import db

SIN = "sin"                     # id de la opción «Sin producto»
NOMBRE_SIN = "Sin producto"
_K_LISTA, _K_MANUAL = "productos_lista", "productos_manual"
_LOCK = threading.RLock()


def normalizar(txt) -> str:
    """Minúsculas, sin tildes y con un solo espacio entre palabras. Los signos y emojis
    separan palabras: "[18/8] TRICOTÍN🔥CO" → "18 8 tricotin co"."""
    txt = unicodedata.normalize("NFKD", str(txt or "")).casefold()
    txt = "".join(c for c in txt if not unicodedata.combining(c))
    return " ".join(re.findall(r"[a-z0-9]+", txt))


def separar(texto) -> list:
    """"tricotin, Moldes" → ["tricotin", "Moldes"], sin repetidas."""
    vistas = {}
    for p in re.split(r"[,;\n]", str(texto or "")):
        if normalizar(p):
            vistas.setdefault(normalizar(p), " ".join(p.split()))
    return list(vistas.values())


# ---- Lo guardado ----
def _leer(clave, tipo):
    try:
        v = json.loads(db.get_config(clave) or "null")
    except (ValueError, TypeError):
        v = None
    return v if isinstance(v, tipo) else tipo()


def _guardar(clave, valor) -> None:
    db.set_config(clave, json.dumps(valor, ensure_ascii=False))


def lista() -> list:
    """[{"id", "nombre", "palabras": [...]}], por nombre."""
    buenos = [p for p in _leer(_K_LISTA, list)
              if isinstance(p, dict) and p.get("id") and p["id"] != SIN
              and isinstance(p.get("nombre"), str) and isinstance(p.get("palabras"), list)]
    return sorted(buenos, key=lambda p: normalizar(p["nombre"]))


def manuales() -> dict:
    """Lo asignado a mano: {id de campaña: id de producto o SIN}."""
    return {str(k): v for k, v in _leer(_K_MANUAL, dict).items() if isinstance(v, str)}


def problemas(p: dict) -> list:
    """Por qué no se puede guardar este producto. [] si está bien."""
    nombre, malos = normalizar(p["nombre"]), []
    otros = [x for x in lista() if x["id"] != p.get("id")]
    if not nombre:
        malos.append("Escribe el nombre del producto.")
    elif nombre == normalizar(NOMBRE_SIN):
        malos.append(f"«{NOMBRE_SIN}» ya lo usa la app. Elige otro nombre.")
    elif any(normalizar(x["nombre"]) == nombre for x in otros):
        malos.append("Ya tienes un producto con ese nombre.")
    if not p["palabras"]:
        malos.append("Escribe al menos una palabra que salga en el nombre de sus campañas.")
    for w in p["palabras"]:
        if len(normalizar(w)) < 2:
            malos.append(f"«{w}» es muy corta: coincidiría con campañas de otros productos.")
        dueno = next((x["nombre"] for x in otros
                      if normalizar(w) in map(normalizar, x["palabras"])), None)
        if dueno:
            malos.append(f"«{w}» ya está en {dueno}. Usa una palabra distinta en cada producto.")
    return malos


def guardar(p: dict) -> list:
    """Crea o cambia un producto. Devuelve los problemas; si hay alguno, no guarda nada."""
    with _LOCK:
        p = {"id": p.get("id") or uuid.uuid4().hex[:12], "nombre": " ".join(p["nombre"].split()),
             "palabras": p["palabras"]}
        malos = problemas(p)
        if not malos:
            _guardar(_K_LISTA, [x for x in lista() if x["id"] != p["id"]] + [p])
        return malos


def borrar(producto_id: str) -> None:
    """Borra el producto y lo que se le asignó a mano. No toca las campañas."""
    with _LOCK:
        _guardar(_K_LISTA, [x for x in lista() if x["id"] != producto_id])
        _guardar(_K_MANUAL, {k: v for k, v in manuales().items() if v != producto_id})


def asignar(campanas, producto_id) -> None:
    """Asigna campañas a mano. `producto_id`: un producto, SIN, o None para volver a usar
    las palabras."""
    with _LOCK:
        m = manuales()
        for c in map(str, campanas):
            if producto_id is None:
                m.pop(c, None)
            else:
                m[c] = producto_id
        _guardar(_K_MANUAL, m)


# ---- De qué producto es cada campaña ----
class Clasificador:
    """Clasifica los anuncios por su campaña. Recibe TODOS los anuncios, no solo los
    visibles: si una campaña cambió de nombre, los que ya no se actualizan conservan el
    viejo, y todos deben quedar en el mismo producto."""

    def __init__(self, anuncios, productos=None):
        self.productos = lista() if productos is None else productos
        self.nombres = {p["id"]: p["nombre"] for p in self.productos}
        self._claves = [(p["id"], [f" {normalizar(w)} " for w in p["palabras"] if normalizar(w)])
                        for p in self.productos]
        self._manuales = {c: p for c, p in manuales().items() if p == SIN or p in self.nombres}
        self._por_nombre = {}
        self.campanas = {}      # {id: {"id", "nombre", "cuenta", "activa", …}}
        fechas = {}
        for a in anuncios:
            cid = str(a.get("campaign_id") or "")
            if not cid:
                continue
            c = self.campanas.setdefault(cid, {"id": cid, "nombre": "", "cuenta": "—",
                                               "anuncios": []})
            c["anuncios"].append(a)
            fecha = str(a.get("ultima_actualizacion") or "")
            if a.get("campaign_nombre") and (not c["nombre"] or fecha > fechas[cid]):
                c["nombre"], fechas[cid] = a["campaign_nombre"], fecha
                c["cuenta"] = a.get("cuenta_nombre") or "—"
        for cid, c in self.campanas.items():
            c["candidatos"] = self._candidatos(c["nombre"])
            c["a_mano"] = cid in self._manuales
            c["producto"] = self._manuales.get(cid) or self._elegir(c["candidatos"])
            c["duda"] = len(c["candidatos"]) > 1 and not c["a_mano"]

    def _candidatos(self, nombre) -> list:
        """Los productos con alguna palabra en ese nombre."""
        if nombre not in self._por_nombre:
            texto = f" {normalizar(nombre)} "
            self._por_nombre[nombre] = [pid for pid, claves in self._claves
                                        if any(k in texto for k in claves)]
        return self._por_nombre[nombre]

    @staticmethod
    def _elegir(candidatos) -> str:
        return candidatos[0] if len(candidatos) == 1 else SIN

    def de(self, anuncio) -> str:
        """Id del producto de un anuncio, o SIN."""
        c = self.campanas.get(str(anuncio.get("campaign_id") or ""))
        return c["producto"] if c else self._elegir(
            self._candidatos(anuncio.get("campaign_nombre") or ""))

    def nombre(self, producto_id) -> str:
        return self.nombres.get(producto_id, NOMBRE_SIN)

    def de_producto(self, producto_id) -> list:
        """Las campañas de un producto (o SIN)."""
        return [c for c in self.campanas.values() if c["producto"] == producto_id]
