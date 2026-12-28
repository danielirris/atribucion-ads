"""
foto.py
La ÚNICA foto de Meta: gasto y conversaciones por anuncio y por día de los últimos 31 días.

Antes cada pantalla le preguntaba a Facebook por su cuenta y a su hora, y por eso el gasto de «Hoy»
salía distinto en cada una. Ahora se toma una sola foto cada 15 minutos (o al pulsar «Actualizar
ahora», o antes de que las reglas decidan) y de ella leen el Dashboard, los gráficos, las reglas, los
avisos de Telegram y FlujoChat.

- Los días son los de la operación (Bogotá, de 00:00 a ahora), también en cuentas de otra zona.
- El dólar se fija al tomarla: cada anuncio y día queda en centavos exactos (`usd`), así sumar por
  cuenta, por producto o por día siempre da lo mismo.
- Si una cuenta no responde, se deja lo último que entregó y queda en `faltan`: nunca se suma sin
  avisar.
"""
import threading
import time
from datetime import timedelta
from typing import Optional

import db
import facebook_api as fb
import fx

CADA_SEG = 15 * 60
REINTENTO_SEG = 3 * 60        # si acaba de faltar una cuenta (si sigue caída, cada 15 min)
ATRAS = 30                    # hoy y 30 días más
ATRAS_CORTA = 7               # la primera después de encender
MIN_SEG = 20                  # dos clics seguidos en «Actualizar ahora» usan la misma

_CAMPOS = ("spend", "impressions", "clicks", "conv", "compras", "compras_valor")
_LOCK = threading.Lock()      # una sola toma a la vez
_FOTO = None                  # se reemplaza entera: quien la está leyendo no ve cambios a medias
_NUEVA = threading.Event()    # hay una foto sin mandar a FlujoChat
_PARAR = threading.Event()
_HILO = None


# --------------------------------------------------------------------------- #
#  Tomarla
# --------------------------------------------------------------------------- #
def _ordenar(filas, tasa: float) -> dict:
    """{ad_id: {"adset_id", "campaign_id", "dias": {día: medidas + "usd"}}} de una cuenta."""
    anuncios = {}
    for f in filas:
        a = anuncios.setdefault(f["ad_id"], {"dias": {}})
        a["adset_id"], a["campaign_id"] = f.get("adset_id") or "", f.get("campaign_id") or ""
        d = a["dias"].setdefault(f["dia"], dict.fromkeys(_CAMPOS, 0.0))
        for k in _CAMPOS:
            d[k] += f[k]
    for a in anuncios.values():
        for d in a["dias"].values():
            d["usd"] = round(d["spend"] * tasa, 2)
            # El gasto en la moneda de la cuenta sale de los mismos centavos de dólar: si alguien lo
            # convierte con esta tasa, llega exactamente a `usd`.
            d["spend"] = d["usd"] / tasa if tasa else 0.0
    return anuncios


def _moneda_guardada(act: str) -> Optional[str]:
    return next((a["cuenta_moneda"] for a in db.obtener_anuncios()
                 if str(a.get("cuenta_id")) == act and a.get("cuenta_moneda")), None)


def tomar(a_fondo: bool = False, max_edad: float = MIN_SEG, atras: int = ATRAS) -> dict:
    """Toma una foto nueva y la deja para todas las pantallas. Si la última tiene menos de
    `max_edad` segundos, devuelve esa. `a_fondo`: también vuelve a pedir la última semana. `atras`:
    cuántos días antes de hoy. Nunca lanza errores."""
    global _FOTO
    with _LOCK:
        previa, ahora = _FOTO, db.ahora()
        if (previa and time.time() - previa["ts"] < max_edad
                and previa["intento"].date() == ahora.date()
                and previa["desde"] <= (ahora.date() - timedelta(days=atras)).isoformat()):
            return previa
        if a_fondo:
            fb.olvidar_recientes()
        t = time.time()
        desde, hoy = (ahora.date() - timedelta(days=atras)).isoformat(), ahora.date().isoformat()
        try:
            d = fb.descargar_filas(desde, hoy)
        except Exception as e:
            d = {"partes": {}, "fallos": [{"con": None, "act": None, "todo": True,
                                           "nombre": "tus cuentas", "motivo": fb.motivo_seguro(e)}]}
        nueva = _armar(previa, d, ahora, desde, hoy)
        fx.fijar(nueva["tasas"])
        _FOTO = nueva
        _NUEVA.set()
        falta = "; ".join(f"{x['nombre']}: {x['motivo']}" for x in _FOTO["faltan"][:5])
        print(f"[foto] {len(_FOTO['partes'])} cuentas en {time.time() - t:.1f}s"
              + (f" · FALTÓ: {falta}" if falta else ""), flush=True)
        return _FOTO


def _armar(previa, d, ahora, desde, hoy) -> dict:
    ts, tasas, partes, fallos = time.time(), {}, {}, list(d["fallos"])
    vistas = set()
    for (con, act), p in d["partes"].items():
        if act in vistas:                 # la misma cuenta por dos conexiones cuenta una vez
            continue
        moneda = (p["datos"]["moneda"] or _moneda_guardada(str(act)) or "").upper()
        if not moneda:                    # sin moneda no hay dólares: mejor decirlo que inventar
            fallos.append({"con": con, "act": act, "nombre": p["nombre"],
                           "motivo": "Facebook no dijo en qué moneda está"})
            continue
        vistas.add(act)
        tasas.setdefault(moneda, fx.tasa_a_usd(moneda, nueva=True))
        partes[(con, act)] = {"nombre": p["nombre"], "moneda": moneda, "cuando": ahora,
                              "anuncios": _ordenar(p["datos"]["filas"], tasas[moneda])}
    frescas = {str(act) for act in vistas}
    faltan = []
    for f in fallos:
        if f["act"] in vistas:
            continue
        # Lo último que entregó esa cuenta (o todas las de una conexión caída) sigue contando.
        viejas = {k: p for k, p in (previa or {"partes": {}})["partes"].items() if k[1] not in vistas
                  and (f.get("todo") or (f["act"] is None and k[0] == f["con"]) or k[1] == f["act"])}
        for k, p in viejas.items():
            vistas.add(k[1])
            partes[k] = {**p, "anuncios": _con_tasa(p, tasas)}
            faltan.append({"con": k[0], "act": k[1], "nombre": p["nombre"], "motivo": f["motivo"],
                           "cuando": p["cuando"]})
        if not viejas:
            faltan.append({"con": f["con"], "act": f["act"], "nombre": f["nombre"],
                           "motivo": f["motivo"], "cuando": None, "todo": bool(f.get("todo"))})
    return {"ts": ts, "intento": ahora, "desde": desde, "hoy": hoy, "partes": partes,
            # Si no respondió ninguna, los datos siguen siendo los de antes: la hora también.
            "cuando": ahora if frescas or not faltan else (previa or {}).get("cuando"),
            "frescas": frescas, "faltan": faltan, "tasas": tasas}


def _con_tasa(parte, tasas) -> dict:
    """Los datos viejos de una cuenta, con el dólar de esta foto: toda la foto usa uno solo."""
    tasa = tasas.setdefault(parte["moneda"], fx.tasa_a_usd(parte["moneda"], nueva=True))
    filas = [{"ad_id": i, "adset_id": a["adset_id"], "campaign_id": a["campaign_id"], "dia": dia, **m}
             for i, a in parte["anuncios"].items() for dia, m in a["dias"].items()]
    return _ordenar(filas, tasa)


def actual(desde: str = "") -> dict:
    """La foto de ahora. Solo espera a Facebook si no hay ninguna de hoy o si no llega hasta el día
    `desde` (la primera después de encender trae 8 días, para que la página abra pronto)."""
    f, hoy = _FOTO, db.ahora().date()
    if f and f["intento"].date() == hoy and (not desde or f["desde"] <= desde):
        return f
    corta = not desde or desde >= (hoy - timedelta(days=ATRAS_CORTA)).isoformat()
    return tomar(max_edad=CADA_SEG, atras=ATRAS_CORTA if corta and not f else ATRAS)


def hay(desde: str = "") -> bool:
    """¿Se puede mostrar ya, sin esperar a Facebook?"""
    f = _FOTO
    return bool(f and f["intento"].date() == db.ahora().date() and (not desde or f["desde"] <= desde))


# --------------------------------------------------------------------------- #
#  Leerla
# --------------------------------------------------------------------------- #
def cubre(desde: str, hasta: str) -> bool:
    """¿Esas fechas caben en la foto?"""
    hoy = db.ahora().date()
    return (hoy - timedelta(days=ATRAS)).isoformat() <= desde <= hasta <= hoy.isoformat()


def anuncios(f: dict):
    """(cuenta, parte, ad_id, anuncio) de todos los que tuvieron movimiento."""
    for (_con, act), p in f["partes"].items():
        for i, a in p["anuncios"].items():
            yield str(act), p, i, a


def metricas(f: dict, desde: str, hasta: str) -> dict:
    """{ad_id: cifras} entre dos días, con los mismos nombres que fb.descargar_insights y `usd`."""
    salida = {}
    for _act, _p, i, a in anuncios(f):
        dias = [m for d, m in a["dias"].items() if desde <= d <= hasta]
        if not dias:
            continue
        t = {k: sum(m[k] for m in dias) for k in (*_CAMPOS, "usd")}
        salida[i] = {
            "spend": t["spend"], "usd": round(t["usd"], 2),
            "cpm": t["spend"] / t["impressions"] * 1000 if t["impressions"] else 0.0,
            "ctr": t["clicks"] / t["impressions"] * 100 if t["impressions"] else 0.0,
            "impressions": t["impressions"], "clicks": t["clicks"], "conversaciones": t["conv"],
            "costo_conversacion": t["spend"] / t["conv"] if t["conv"] > 0 else None,
            "compras": t["compras"], "compras_valor": t["compras_valor"]}
    return salida


def para_reglas(f: dict, desde: str, hasta: str) -> dict:
    """Lo que leen las reglas: {"partes": {(con, act): {"nombre", "datos": {ad: {día: {"gasto",
    "conv"}}}}}, "fallos", "frescas"}. Una cuenta que no está en `frescas` trae datos viejos: sirve
    para mostrar, no para apagar nada."""
    return {
        "partes": {k: {"nombre": p["nombre"], "datos": {
            i: {d: {"gasto": m["spend"], "conv": m["conv"]} for d, m in a["dias"].items()
                if desde <= d <= hasta} for i, a in p["anuncios"].items()}}
            for k, p in f["partes"].items()},
        "fallos": f["faltan"], "frescas": f["frescas"]}


def gasto_diario(f: dict, desde: str, hasta: str) -> dict:
    """{ad_id: {día: gasto en la moneda de la cuenta}}."""
    return {i: {d: m["spend"] for d, m in a["dias"].items() if desde <= d <= hasta}
            for _act, _p, i, a in anuncios(f)}


def serie(f: dict, obj_id: str, nivel: str, desde: str, hasta: str) -> list:
    """Gasto por día de un anuncio, conjunto o campaña: [{"date", "spend"}]."""
    campo = {"adset": "adset_id", "campaign": "campaign_id"}.get(nivel)
    dias = {}
    for _act, _p, i, a in anuncios(f):
        if (a[campo] if campo else i) == str(obj_id):
            for d, m in a["dias"].items():
                if desde <= d <= hasta:
                    dias[d] = dias.get(d, 0.0) + m["spend"]
    return [{"date": d, "spend": g} for d, g in sorted(dias.items())]


def totales(f: dict) -> dict:
    """{día: {"gasto" (US$), "conv"}} de TODO lo que gastó, de cualquier anuncio."""
    dias = {}
    for _act, _p, _i, a in anuncios(f):
        for d, m in a["dias"].items():
            t = dias.setdefault(d, {"gasto": 0.0, "conv": 0.0})
            t["gasto"] += m["usd"]
            t["conv"] += m["conv"]
    return dias


def estado() -> tuple:
    """(atrasadas, sin_datos): las cuentas con datos anteriores y las que no tienen ninguno."""
    f = _FOTO or {"faltan": []}      # con datos de otro día, `cuando` lo dice en pantalla
    return ([x for x in f["faltan"] if x["cuando"]], [x for x in f["faltan"] if not x["cuando"]])


# --------------------------------------------------------------------------- #
#  Tarea automática: tomarla y mandarla a FlujoChat
# --------------------------------------------------------------------------- #
def _publicar() -> None:
    import reglas
    reglas.poner_al_dia(actual())


def _espera() -> float:
    """Segundos hasta la próxima foto; a medianoche se toma otra, para empezar el día en cero."""
    f, ahora = _FOTO, db.ahora()
    if not f or f["hoy"] != ahora.date().isoformat() or f["desde"] > (
            ahora.date() - timedelta(days=ATRAS)).isoformat():
        return 0
    recien = any(x["cuando"] and ahora - x["cuando"] < timedelta(seconds=CADA_SEG) for x in f["faltan"])
    cada = REINTENTO_SEG if recien and not fb._throttled_reciente() else CADA_SEG
    medianoche = (ahora.replace(hour=0, minute=0, second=5, microsecond=0) + timedelta(days=1))
    return max(0, min(f["ts"] + cada - time.time(), (medianoche - ahora).total_seconds()))


def _bucle() -> None:
    _PARAR.wait(20)                  # que la primera pantalla y las ventas vayan delante
    while not _PARAR.is_set():
        try:
            if not _NUEVA.wait(_espera()):
                if hay() and fb._freno_general_reciente():
                    _PARAR.wait(60)      # Facebook pidió ir más despacio
                    continue
                tomar(atras=ATRAS if _FOTO else ATRAS_CORTA)
            _NUEVA.clear()
            if not _PARAR.is_set():
                _publicar()
        except Exception as e:       # un tropiezo no puede dejar las pantallas sin datos nuevos
            print(f"[foto] la vuelta falló ({type(e).__name__})", flush=True)
            _PARAR.wait(60)


def iniciar() -> None:
    global _HILO
    if not (_HILO and _HILO.is_alive()):
        _PARAR.clear()
        _HILO = threading.Thread(target=_bucle, name="foto", daemon=True)
        _HILO.start()
