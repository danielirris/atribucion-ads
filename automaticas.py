"""
automaticas.py
Reglas por conjunto de anuncios: cada 5 minutos se revisa cada regla encendida, dentro de su horario,
contra los conjuntos de sus cuentas: todas, o las de un grupo.

ESTA VERSIÓN SOLO SIMULA. Lee, decide y anota qué habría hecho. Aquí no hay ninguna llamada que
cambie algo en Facebook: ni apagar, ni encender, ni presupuestos, ni copias.

Cómo decide:
  - Una regla sirve para cuentas de cualquier moneda. Lo de cada conjunto se convierte a la moneda de
    la regla para comparar, y el presupuesto que pondría, a la de la cuenta.
  - Gasto y presupuesto salen de Meta; ventas, ingresos y conversaciones, de FlujoChat.
  - Un dato que no se puede calcular (dividir por 0, una lectura que falló) no cumple ninguna condición.
  - Una sola acción por conjunto en cada revisión: primero apagar, luego bajar, encender, subir y duplicar.
  - El intervalo se cuenta por conjunto, no por regla: dos reglas que suben no se encadenan. Para
    duplicar se cuenta por anuncio original, con todas sus copias.
  - Lo que una regla haría pero un tope general no deja queda como «frenada», con el motivo.
  - Lo simulado hoy se recuerda: si habría bajado a 5, la siguiente revisión parte de 5. Cada día, y
    cada vez que alguien cambia el conjunto de verdad, se vuelve a lo que dice Facebook.
"""
import json
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta

import config
import db
import facebook_api as fb
import flujochat_source
import foto
import fx
import reglas

CADA_MIN = 5
VENTANAS = (1, 2, 3, 7)
MAX_CONDICIONES, MAX_COPIAS = 12, 50
DIAS_FAMILIA = 3
TODAS = "todas"                           # el grupo con todas las cuentas, también las que se agreguen
HOLGURA = 0.02                            # lo que se mueve el dólar de un día a otro no es un cambio
EPS = 1e-6
CENTAVO = 0.01                            # el redondeo al pasar de una moneda a otra
MINIMOS = {"COP": 3500.0}                 # el piso que pidió el usuario, aunque Facebook no lo diga

# dato: (nombre, tipo). «dinero» va en la moneda de la regla.
DATOS = {
    "spend": ("Gasto", "dinero"), "sales": ("Ingresos", "dinero"), "salesCount": ("Ventas", "entero"),
    "roas": ("ROAS", "x"), "profitLoss": ("Ganancia", "dinero"),
    "conversations": ("Conversaciones", "entero"), "costPerConversation": ("Costo por conversación", "dinero"),
    "cpm": ("CPM", "dinero"), "dailyBudget": ("Presupuesto diario", "dinero"),
    "ageDays": ("Días desde que se creó", "entero"), "roas7d": ("ROAS de 7 días", "x"),
    "profit7d": ("Ganancia de 7 días", "dinero"), "lossStreakDays": ("Días seguidos en pérdida", "entero"),
    "hoursSinceChange": ("Horas desde el último cambio", "numero"),
    "profitDelta": ("Cambio de la ganancia desde la revisión anterior", "dinero"),
    "baseRoas": ("ROAS de hoy del anuncio con sus copias", "x"),
    "baseRoasPrev3d": ("ROAS de los 3 días anteriores del anuncio con sus copias", "x"),
    "baseSalesCount": ("Ventas de hoy del anuncio con sus copias", "entero"),
    "baseRepresentative": ("Es la mejor copia de su anuncio (1 = sí)", "entero"),
}
OPERADORES = {"gt": "más de", "gte": "al menos", "lt": "menos de", "lte": "máximo", "eq": "igual a"}
ACCIONES = {
    "pause": "Apagar", "activate": "Encender", "decrease_budget_pct": "Bajar el presupuesto un %",
    "set_budget": "Dejar el presupuesto en", "increase_budget_pct": "Subir el presupuesto un %",
    "duplicate": "Duplicar",
}
PRIORIDAD = {"apagar": 0, "bajar": 1, "encender": 2, "subir": 3, "duplicar": 4}
TOPES = {"tope_conjunto": 20.0, "tope_campana": 100.0, "hora_limite": 12}

_CORRIENDO = threading.Lock()
_HILO, _PARAR = None, threading.Event()


# --------------------------------------------------------------------------- #
#  Ajustes y grupos de cuentas
# --------------------------------------------------------------------------- #
def _json(clave, vacio):
    try:
        v = json.loads(db.get_config(clave) or "null")
    except ValueError:
        v = None
    return v if isinstance(v, type(vacio)) else vacio


def topes() -> dict:
    return {**TOPES, **{k: v for k, v in _json("auto_topes", {}).items() if k in TOPES}}


def guardar_topes(**cambios) -> None:
    db.set_config("auto_topes", json.dumps({**topes(), **{k: v for k, v in cambios.items() if k in TOPES}}))


def grupos() -> list:
    """[{"id", "nombre", "cuentas": [act_id]}]"""
    return _json("auto_grupos", [])


def grupo(ident):
    if ident == TODAS:
        return {"id": TODAS, "nombre": "Todas las cuentas", "cuentas": sorted(cuentas())}
    return next((g for g in grupos() if g["id"] == ident), None)


def guardar_grupo(nombre: str, cuentas, ident=None) -> str:
    lista = grupos()
    g = next((x for x in lista if x["id"] == ident), None)
    if g is None:
        g = {"id": f"g{max([int(x['id'][1:]) for x in lista], default=0) + 1}"}
        lista.append(g)
    g.update(nombre=nombre.strip()[:60], cuentas=sorted({str(c) for c in cuentas}))
    db.set_config("auto_grupos", json.dumps(lista, ensure_ascii=False))
    return g["id"]


def borrar_grupo(ident) -> bool:
    """False si alguna regla lo usa."""
    if any(r["grupo"] == ident for r in lista_reglas()):
        return False
    db.set_config("auto_grupos", json.dumps([g for g in grupos() if g["id"] != ident], ensure_ascii=False))
    return True


def todas_en_dolares() -> None:
    """Una sola vez: las reglas que ya estaban pasan a mirar todas las cuentas, y se quitan los grupos por
    moneda que creaba la importación. Siguen apagadas o encendidas como estaban."""
    if db.get_config("auto_todas_v1"):
        return
    de_moneda = {g["id"] for g in grupos() if g["nombre"] in ("Cuentas USD", "Cuentas COP", "Cuentas MXN")}
    for x in lista_reglas():
        # Un juego en pesos junto a otro en dólares era el mismo repetido: los dos mirarían todo.
        if x["grupo"] in de_moneda and x["moneda"] == "USD":
            guardar({**x, "grupo": TODAS})
    for g in de_moneda:
        borrar_grupo(g)
    db.set_config("auto_todas_v1", "1")


def cuentas() -> dict:
    """{act_id: {"nombre", "moneda"}} de las cuentas con anuncios."""
    return {str(a["cuenta_id"]): {"nombre": a.get("cuenta_nombre") or str(a["cuenta_id"]),
                                  "moneda": (a.get("cuenta_moneda") or "").upper()}
            for a in db.obtener_anuncios() if a.get("cuenta_id")}


# --------------------------------------------------------------------------- #
#  Las reglas
# --------------------------------------------------------------------------- #
def _fila(r) -> dict:
    return {**json.loads(r["datos"]), "id": r["id"], "activa": bool(r["activa"]), "orden": r["orden"]}


def lista_reglas() -> list:
    return [_fila(r) for r in db.filas("SELECT * FROM auto_reglas ORDER BY orden, id")]


def regla(ident):
    return next((_fila(r) for r in db.filas("SELECT * FROM auto_reglas WHERE id = ?", [ident])), None)


def nueva(moneda="USD") -> dict:
    return {"id": None, "nombre": "", "detalle": "", "moneda": moneda, "grupo": TODAS,
            "dias": list(range(7)), "desde": "07:00", "hasta": "22:00", "cada": 60, "ventana": 1,
            "accion": "pause", "valor": None, "copias": 1, "quitar": [], "min": None, "max": None,
            "condiciones": [{"dato": "spend", "op": "gte", "valor": 1.0}]}


def _minutos(hhmm) -> int:
    h, m = str(hhmm).split(":")
    h, m = int(h), int(m)
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ValueError
    return h * 60 + m


def problemas(r: dict) -> list:
    """Por qué no se puede guardar. [] si está bien."""
    malos = []
    if not str(r.get("nombre") or "").strip():
        malos.append("Ponle un nombre.")
    try:
        _minutos(r["desde"]), _minutos(r["hasta"])
    except (ValueError, KeyError, TypeError):
        malos.append("Revisa las horas: van como 07:00.")
    if not r.get("dias") or not set(r["dias"]) <= set(range(7)):
        malos.append("Elige al menos un día.")
    try:
        if not 1 <= int(r["cada"]) <= 1440:
            malos.append("El intervalo va de 1 a 1.440 minutos.")
        if int(r["ventana"]) not in VENTANAS:
            malos.append("Los datos pueden ser de 1, 2, 3 o 7 días.")
        if not r.get("moneda"):
            malos.append("Falta la moneda de la regla.")
        if r["accion"] not in ACCIONES:
            malos.append("Esa acción no existe.")
        elif r["accion"] not in ("pause", "activate"):
            v = float(r["valor"] or 0)
            if v <= 0:
                malos.append("El valor de la acción debe ser mayor que 0.")
            elif r["accion"] == "decrease_budget_pct" and v >= 100:
                malos.append("Bajar un 100 % o más no se puede: para eso está «Apagar».")
            if r["accion"] == "duplicate" and not 1 <= int(r["copias"] or 0) <= MAX_COPIAS:
                malos.append(f"Las copias van de 1 a {MAX_COPIAS}.")
        if r.get("min") and r.get("max") and float(r["min"]) > float(r["max"]):
            malos.append("El presupuesto mínimo es mayor que el máximo.")
        conds = r.get("condiciones") or []
        if not 1 <= len(conds) <= MAX_CONDICIONES:
            malos.append(f"Debe tener entre 1 y {MAX_CONDICIONES} condiciones.")
        for c in conds:
            for x in (c, *(c.get("o") or [])):
                float(x["valor"])
                if x["dato"] not in DATOS or x["op"] not in OPERADORES:
                    malos.append("Hay una condición que no se entiende.")
    except (KeyError, TypeError, ValueError):
        malos.append("Hay un número que no se entiende.")
    return malos


def guardar(r: dict) -> int:
    """Guarda una regla. Las nuevas nacen apagadas; editar no cambia si está encendida."""
    malos = problemas(r)
    if malos:
        raise ValueError(" ".join(malos))
    datos = json.dumps({k: r.get(k) for k in nueva() if k != "id"}, ensure_ascii=False)
    ahora = db.a_texto(db.ahora())
    if r.get("id"):
        db.ejecutar("UPDATE auto_reglas SET datos = ?, cambiado = ? WHERE id = ?", [datos, ahora, r["id"]])
        return r["id"]
    orden = db.filas("SELECT COALESCE(MAX(orden), 0) + 1 AS n FROM auto_reglas")[0]["n"]
    return db.ejecutar("INSERT INTO auto_reglas (orden, activa, datos, creado) VALUES (?, 0, ?, ?)",
                       [orden, datos, ahora])[1]


def activar(ident, encender: bool) -> None:
    db.ejecutar("UPDATE auto_reglas SET activa = ?, cambiado = ? WHERE id = ?",
                [int(encender), db.a_texto(db.ahora()), ident])


def borrar(ident) -> None:
    db.ejecutar("DELETE FROM auto_reglas WHERE id = ?", [ident])


def _condicion(c: dict) -> dict:
    sale = {"dato": c["metric"], "op": c["operator"], "valor": float(c["value"])}
    if c.get("or"):
        sale["o"] = [_condicion(x) for x in c["or"]]
    return sale


def desde_archivo(x: dict, moneda: str) -> dict:
    """Una regla del archivo de la otra plataforma, al modo de aquí: por conjunto y para todas las cuentas."""
    s, a, seg = x["schedule"], x["action"], x.get("safeguards") or {}
    conds = [_condicion(c) for c in x["conditions"]]
    if x.get("conditionMatch") == "any" and len(conds) > 1:
        conds = [{**conds[0], "o": [*(conds[0].get("o") or []), *conds[1:]]}]
    return {**nueva(moneda), "nombre": f"{str(x['name']).strip()} [{moneda}]",
            "detalle": str(x.get("description") or "")[:600],
            "dias": [int(d) for d in s["activeDays"]], "desde": s["startTime"], "hasta": s["endTime"],
            "cada": int(s["minIntervalMinutes"]), "ventana": int(x.get("evaluationWindowDays") or 1),
            "accion": a["type"], "valor": float(a["value"]) if a.get("value") is not None else None,
            "copias": int(a.get("duplicateCount") or 1),
            "quitar": [str(p).upper() for p in (a.get("countries") or {}).get("remove") or []],
            "min": seg.get("minBudget"), "max": seg.get("maxBudget"), "condiciones": conds}


def importar(contenido: bytes, moneda: str) -> dict:
    """Carga un archivo de reglas, TODAS apagadas. {"nuevas", "ya", "malas": [texto]}.
    Las que ya están (mismo nombre) no se repiten."""
    try:
        d = json.loads(contenido)
        filas = d["rules"] if isinstance(d, dict) else d
        assert isinstance(filas, list) and filas
    except (ValueError, KeyError, AssertionError, UnicodeDecodeError):
        raise ValueError("Ese archivo no trae reglas.") from None
    hay, res = {r["nombre"] for r in lista_reglas()}, {"nuevas": 0, "ya": 0, "malas": []}
    for i, x in enumerate(filas, 1):
        try:
            r = desde_archivo(x, moneda)
            malos = problemas(r)
        except (KeyError, TypeError, ValueError, AttributeError):
            r, malos = {"nombre": f"Regla {i}"}, ["No se entiende su formato."]
        if malos:
            res["malas"].append(f"{r['nombre']}: {' '.join(malos)}")
        elif r["nombre"] in hay:
            res["ya"] += 1
        else:
            guardar(r)
            hay.add(r["nombre"])
            res["nuevas"] += 1
    return res


# --------------------------------------------------------------------------- #
#  En palabras
# --------------------------------------------------------------------------- #
def dinero(v, moneda) -> str:
    v, dec = float(v), 0 if fb._offset_moneda(moneda) == 1 else 2
    if abs(v - round(v)) < 0.005:
        dec = 0
    return f"{reglas._num(v, dec)} {'US$' if moneda == 'USD' else moneda}"


def cantidad(dato, v, moneda) -> str:
    if v is None:
        return "sin dato"
    tipo = DATOS[dato][1]
    if tipo == "dinero":
        return dinero(v, moneda)
    if tipo == "entero":
        return reglas._num(float(v), 0)
    return reglas._num(float(v), 2 if tipo == "x" else 1)


def _cond_txt(c, moneda) -> str:
    if c["dato"] == "baseRepresentative" and c["valor"] == 1 and c["op"] in ("gte", "eq") and not c.get("o"):
        return "Es la mejor copia de su anuncio"
    uno = lambda x: f"{DATOS[x['dato']][0]} {OPERADORES[x['op']]} {cantidad(x['dato'], x['valor'], moneda)}"
    return " o ".join(map(uno, (c, *(c.get("o") or []))))


def frase_accion(r) -> str:
    v, m, a = r.get("valor"), r["moneda"], r["accion"]
    pct = f"{reglas._num(float(v or 0), 0)} %"
    if a == "pause":
        t = "apagar el conjunto"
    elif a == "activate":
        t = "encender el conjunto, si su campaña está encendida"
    elif a == "increase_budget_pct":
        t = f"subir el presupuesto {pct}" + (f", máximo {dinero(r['max'], m)}" if r.get("max") else "")
    elif a == "decrease_budget_pct":
        t = f"bajar el presupuesto {pct}" + (f", mínimo {dinero(r['min'], m)}" if r.get("min") else "")
    elif a == "set_budget":
        t = f"dejar el presupuesto en {dinero(v or 0, m)}"
    else:
        t = f"crear {r['copias']} copias de {dinero(v or 0, m)} al día"
        if r.get("quitar"):
            t += f", sin {', '.join(r['quitar'])}"
    return t


DIAS = ("dom", "lun", "mar", "mié", "jue", "vie", "sáb")        # 0 = domingo, como en el archivo


def frase_horario(r) -> str:
    dias = "todos los días" if len(set(r["dias"])) == 7 else ", ".join(
        DIAS[d] for d in sorted(r["dias"], key=lambda d: (d or 7)))
    return f"{r['desde']} a {r['hasta']}, {dias}. Espera {r['cada']} min por conjunto"


def frase(r) -> str:
    v = {1: "de hoy"}.get(r["ventana"], f"de {r['ventana']} días")
    conds = "; ".join(_cond_txt(c, r["moneda"]) for c in r["condiciones"])
    return f"Con los datos {v}, si: {conds}. Entonces: {frase_accion(r)}."


# --------------------------------------------------------------------------- #
#  Leer los datos
# --------------------------------------------------------------------------- #
_HOY = {}                      # {act_id: (cuándo, día, {ad_id: {"adset_id", "campaign_id", "dias"}})}


def _leer_hoy(actos: set, hoy: str, max_edad: float) -> tuple:
    """Solo lo de HOY y solo de esas cuentas: una consulta liviana por cuenta. (datos, motivos)."""
    faltan = {c for c in actos if c not in _HOY or _HOY[c][1] != hoy or time.time() - _HOY[c][0] > max_edad}
    motivos = {}
    if faltan:
        d, leidas = fb.descargar_filas(hoy, hoy, solo=faltan), set()
        for (_con, act), p in d["partes"].items():
            moneda = (p["datos"]["moneda"] or "").upper()
            if moneda:
                leidas.add(str(act))
                _HOY[str(act)] = (time.time(), hoy, foto._ordenar(p["datos"]["filas"], fx.tasa_a_usd(moneda)))
        general = next((f["motivo"] for f in d["fallos"] if not f["act"]), "no respondió")
        motivos = {str(f["act"]): f["motivo"] for f in d["fallos"] if f["act"]}
        motivos = {c: motivos.get(c, general) for c in faltan if c not in leidas}
    return {c: _HOY[c][2] for c in actos if c in _HOY and c not in motivos}, motivos


def _creado(texto):
    """La fecha de Facebook trae su zona horaria: se pasa a la de la operación."""
    t = str(texto or "").strip()
    try:
        d = datetime.fromisoformat(t.replace("Z", "+00:00"))
        if d.tzinfo:
            from zoneinfo import ZoneInfo
            return d.astimezone(ZoneInfo(config.APP_TZ)).replace(tzinfo=None, microsecond=0)
        return d
    except ValueError:
        return db.a_fecha(t[:19])


def _raiz(ident, origenes) -> str:
    vistos = set()
    while ident in origenes and ident not in vistos:
        vistos.add(ident)
        ident = origenes[ident]
    return ident


def _quien_apago(eventos) -> str:
    """"regla" | "mano" | "" (no consta): lo último que se sabe de cada conjunto."""
    if not eventos or eventos[-1]["valor_nuevo"] != 0:
        return ""
    return "regla" if (eventos[-1]["usuario"] or "") in ("Reglas", "Regla automática") else "mano"


def leer(actos: set, ahora: datetime, max_edad: float = 60) -> dict:
    """{"conjuntos", "avisos": [texto], "sin_revisar": [{"nombre", "motivo"}], "conv_de"} de esas
    cuentas. Solo lee."""
    import horarias
    avisos, hoy = [], ahora.date().isoformat()
    f = foto.actual((ahora.date() - timedelta(days=foto.ATRAS_CORTA)).isoformat())
    # A las cuentas sin nada encendido ni gasto de hoy no se les pregunta: no hay qué revisar.
    con_algo = {str(a.get("cuenta_id")) for a in db.obtener_anuncios() if reglas.es_activo(a)}
    con_algo |= {str(act) for act, _p, _i, a in foto.anuncios(f) if (a["dias"].get(hoy) or {}).get("spend")}
    actos = actos & con_algo
    de_hoy, motivos = _leer_hoy(actos, hoy, max_edad)
    nombres = cuentas()
    for act, motivo in sorted(motivos.items()):
        avisos.append(f"Facebook no entregó el gasto de {nombres.get(act, {}).get('nombre', act)}: {motivo}")
    problema = horarias._leer_ventas(ahora)
    if problema:
        avisos.append(f"{problema}: las reglas que usan ventas esperan")
    chats = flujochat_source.chats_por_dia()
    if chats is None:
        avisos.append("Las conversaciones son las de Meta: FlujoChat todavía no las entrega por día")

    # Gasto por anuncio y día: los días cerrados, de la foto; hoy, de la lectura recién hecha.
    medidas = {}
    for act, _p, i, a in foto.anuncios(f):
        medidas[i] = {"adset": a["adset_id"], "dias": {d: m for d, m in a["dias"].items()
                                                       if d != hoy or act not in de_hoy}}
    for filas in de_hoy.values():
        for i, a in filas.items():
            medidas.setdefault(i, {"adset": a["adset_id"], "dias": {}})["dias"].update(a["dias"])

    tasas = {}

    def tasa(m):
        return tasas.setdefault(m, fx.tasa_a_usd(m) or 1.0)
    ventas = defaultdict(lambda: defaultdict(lambda: [0, 0.0]))          # {ad: {día: [cuántas, US$]}}
    for v in db.filas("SELECT TRIM(COALESCE(ad_id,'')) AS ad_id, valor_venta AS valor, hora_venta AS hora, "
                      "UPPER(COALESCE(NULLIF(TRIM(moneda),''),'USD')) AS moneda FROM ventas_que_cuentan "
                      "WHERE hora_venta >= ?", [f["desde"]]):
        x = ventas[v["ad_id"]][v["hora"][:10]]
        x[0] += 1
        x[1] += float(v["valor"]) * tasa(v["moneda"])

    periodos = {r["ad_id"]: r for r in db.filas(
        "SELECT p.ad_id, p.presupuesto, p.hora_inicio, n.n FROM periodos p JOIN (SELECT ad_id, COUNT(*) AS n "
        "FROM periodos GROUP BY ad_id) n ON n.ad_id = p.ad_id WHERE p.hora_fin IS NULL ORDER BY p.hora_inicio")}
    encendidos = {r["adset_id"]: r["activo_desde"] for r in db.filas("SELECT * FROM reglas_conjuntos")}
    tocados, estados = defaultdict(list), defaultdict(list)
    for b in db.filas("SELECT obj_id, ts, accion, valor_nuevo, usuario FROM bitacora "
                      "WHERE accion IN ('estado', 'presupuesto') AND obj_id IS NOT NULL ORDER BY id"):
        tocados[b["obj_id"]].append(b["ts"])
        if b["accion"] == "estado":
            estados[b["obj_id"]].append(b)
    origenes = {r["adset_id"]: r["origen"] for r in db.filas("SELECT adset_id, origen FROM conjuntos_origen")}

    por_conjunto = defaultdict(list)
    for a in db.obtener_anuncios():
        if a.get("adset_id"):
            por_conjunto[str(a["adset_id"])].append(a)
    no_tocar, sin_revisar, conjuntos = reglas.no_tocar(), [], []
    familias = defaultdict(list)
    for ident, ads in por_conjunto.items():
        a, ids = ads[0], [str(x["ad_id"]) for x in ads]
        act, moneda = str(a.get("cuenta_id") or ""), (a.get("cuenta_moneda") or "USD").upper()
        t, activo = tasa(moneda), any(map(reglas.es_activo, ads))
        sin_tasa = not a.get("cuenta_moneda") or (moneda != "USD" and t == 1.0)
        dias = defaultdict(lambda: {"gasto": 0.0, "impr": 0.0, "conv": 0.0, "ventas": 0, "ingresos": 0.0})
        for i in ids:
            for d, m in medidas.get(i, {}).get("dias", {}).items():
                dias[d]["gasto"] += m["spend"]
                dias[d]["impr"] += m["impressions"]
                if chats is None:
                    dias[d]["conv"] += m["conv"]
            for d, n in (chats or {}).get(i, {}).items():
                dias[d]["conv"] += n
            for d, (n, usd) in ventas.get(i, {}).items():
                dias[d]["ventas"] += n
                dias[d]["ingresos"] += usd / t
        c = {"id": ident, "nombre": a.get("adset_nombre") or a.get("nombre") or ident, "activo": activo,
             "cuenta": a.get("cuenta_nombre") or act, "cuenta_id": act, "moneda": moneda, "tasa": t,
             "campana_id": str(a.get("campaign_id") or ""), "campana": a.get("campaign_nombre") or "",
             "dias": dict(dias), "familia": _raiz(ident, origenes), "ventas_ok": not problema}
        familias[c["familia"]].append(c)
        if act not in actos or not (activo or dias.get(hoy, {}).get("gasto")):
            continue
        numero = next((x["whatsapp"] for x in ads if x.get("whatsapp")), "")
        producto = flujochat_source.producto_de_numero(numero) if numero not in ("", "no") else ""
        motivo = ("Está en «No tocar»" if ident in no_tocar else
                  "No se sabe la moneda de su cuenta o a cómo está el dólar" if sin_tasa else
                  "Facebook no entregó su gasto" if act not in de_hoy else
                  a.get("wa_alerta") or (
                      "No manda a WhatsApp" if numero == "no" else
                      "Su número de WhatsApp no está confirmado" if not numero else
                      "No se pudo preguntar de qué producto es" if producto is None else
                      "Su número no es de un producto de FlujoChat" if not producto else ""))
        if motivo:
            sin_revisar.append({"nombre": c["nombre"], "motivo": motivo})
            continue
        abiertos = [periodos[i] for i in ids if i in periodos]
        creado = min((x for x in (_creado(y.get("fecha_creacion")) for y in ads) if x), default=None)
        cambios = [creado, db.a_fecha(encendidos.get(ident)),
                   *(db.a_fecha(p["hora_inicio"]) for p in abiertos if p["n"] > 1),
                   *(db.a_fecha(tocados[o][-1]) for o in (ident, c["campana_id"]) if tocados.get(o))]
        en_campana = a.get("budget_nivel") == "campaign"
        estado_ads = {x.get("effective_status") or "" for x in ads}
        c.update(
            producto=producto, creado=creado, cambio=max((x for x in cambios if x), default=None),
            presupuesto=float(abiertos[-1]["presupuesto"]) if abiertos else None,
            en_campana=en_campana, objeto=c["campana_id"] if en_campana else ident,
            minimo=max(fb.minimo_diario(act) or 0, MINIMOS.get(moneda, 1.0 / t if moneda != "USD" else 1.0)),
            campana_apagada="CAMPAIGN_PAUSED" in estado_ads, solo_conjunto="ADSET_PAUSED" in estado_ads,
            apagado_por="" if activo else _quien_apago(estados.get(ident)),
            real_presupuesto=None, real_activo=activo, simulado=False)
        c["real_presupuesto"] = c["presupuesto"]
        conjuntos.append(c)
    hoy_de = lambda c: c["dias"].get(hoy) or {"gasto": 0.0, "ventas": 0, "ingresos": 0.0}
    for miembros in familias.values():
        # La mejor copia: la encendida con más ventas hoy; si empatan, la que más gana.
        mejor = max(miembros, key=lambda c: (c["activo"], hoy_de(c)["ventas"], (
            hoy_de(c)["ingresos"] - hoy_de(c)["gasto"]) * c["tasa"], c["id"]))
        total = _familia(miembros, ahora.date())
        for c in miembros:
            c["base"] = {**total, "representante": int(c is mejor)}
    return {"conjuntos": sorted(conjuntos, key=lambda c: -hoy_de(c)["gasto"] * c["tasa"]), "avisos": avisos,
            "sin_revisar": sin_revisar, "conv_de": "Meta" if chats is None else "FlujoChat"}


def _sumar(filas) -> dict:
    return {k: sum(x[k] for x in filas) for k in ("gasto", "impr", "conv", "ventas", "ingresos")}


def _entre(c, hoy, atras_desde, atras_hasta=0) -> dict:
    desde, hasta = ((hoy - timedelta(days=n)).isoformat() for n in (atras_desde, atras_hasta))
    return _sumar([x for d, x in c["dias"].items() if desde <= d <= hasta])


def _entre_dos(a, b):
    return a / b if b > 0 else None


def _familia(miembros, hoy) -> dict:
    """El anuncio original sumado con todas sus copias, en US$ (pueden estar en cuentas distintas)."""
    def roas(desde, hasta):
        partes = [(_entre(c, hoy, desde, hasta), c["tasa"]) for c in miembros]
        return _entre_dos(sum(p["ingresos"] * t for p, t in partes), sum(p["gasto"] * t for p, t in partes))
    return {"roas": roas(0, 0), "roas_prev": roas(DIAS_FAMILIA, 1), "copias": len(miembros),
            "ventas": sum(_entre(c, hoy, 0)["ventas"] for c in miembros)}


def _cambio(r, c) -> float:
    """Por cuánto se multiplica lo de la cuenta para verlo en la moneda de la regla."""
    return 1.0 if c["moneda"] == r["moneda"] else c["tasa"] / (fx.tasa_a_usd(r["moneda"]) or 1.0)


def medir_para(r, c, ahora, previa) -> dict:
    """medir(), con el dinero en la moneda de la regla."""
    m, k = medir(c, r["ventana"], ahora, previa), _cambio(r, c)
    if k == 1.0:
        return m
    m = {d: v * k if v is not None and DATOS[d][1] == "dinero" else v for d, v in m.items()}
    b = m["dailyBudget"]
    if b and round(b) and abs(b - round(b)) <= round(b) * HOLGURA:
        m["dailyBudget"] = float(round(b))        # 20.000 COP son «5 dólares», aunque hoy den 5,02
    return m


def medir(c: dict, ventana: int, ahora: datetime, previa: dict) -> dict:
    """Los 19 datos del conjunto, en la moneda de su cuenta. None = no se puede saber."""
    hoy = ahora.date()
    x, semana, de_hoy = _entre(c, hoy, ventana - 1), _entre(c, hoy, 6), _entre(c, hoy, 0)
    racha = 0
    for n in range(1, 31):
        dia = c["dias"].get((hoy - timedelta(days=n)).isoformat())
        if not dia or dia["gasto"] <= 0 or dia["ingresos"] >= dia["gasto"]:
            break
        racha += 1
    ganancia = de_hoy["ingresos"] - de_hoy["gasto"]
    antes = previa.get(c["id"])
    m = {
        "spend": x["gasto"], "sales": x["ingresos"], "salesCount": x["ventas"],
        "roas": _entre_dos(x["ingresos"], x["gasto"]), "profitLoss": x["ingresos"] - x["gasto"],
        "conversations": x["conv"], "costPerConversation": _entre_dos(x["gasto"], x["conv"]),
        "cpm": _entre_dos(x["gasto"] * 1000, x["impr"]), "dailyBudget": c["presupuesto"],
        "ageDays": (hoy - c["creado"].date()).days if c["creado"] else None,
        "roas7d": _entre_dos(semana["ingresos"], semana["gasto"]),
        "profit7d": semana["ingresos"] - semana["gasto"], "lossStreakDays": racha,
        "hoursSinceChange": max(0.0, (ahora - c["cambio"]).total_seconds() / 3600) if c["cambio"] else None,
        "profitDelta": ganancia - antes["ganancia"] if antes and antes["dia"] == hoy.isoformat() else None,
        "baseRoas": c["base"]["roas"], "baseRoasPrev3d": c["base"]["roas_prev"],
        "baseSalesCount": c["base"]["ventas"], "baseRepresentative": c["base"]["representante"],
    }
    if not c["ventas_ok"]:            # sin ventas leídas, todos parecerían tener 0
        for k in ("sales", "salesCount", "roas", "profitLoss", "roas7d", "profit7d", "lossStreakDays",
                  "profitDelta", "baseRoas", "baseRoasPrev3d", "baseSalesCount", "baseRepresentative"):
            m[k] = None
    return m


# --------------------------------------------------------------------------- #
#  Decidir (sin tocar nada)
# --------------------------------------------------------------------------- #
def _cumple_una(x, m) -> bool:
    v, limite = m[x["dato"]], float(x["valor"])
    if v is None:
        return False
    return {"gt": v > limite + EPS, "gte": v >= limite - EPS, "lt": v < limite - EPS,
            "lte": v <= limite + EPS, "eq": abs(v - limite) < 0.005}[x["op"]]


def cumplidas(r, m) -> list:
    """Por cada condición, si se cumple (ella o alguna de sus «o»)."""
    return [any(_cumple_una(x, m) for x in (c, *(c.get("o") or []))) for c in r["condiciones"]]


def en_horario(r, ahora) -> bool:
    minuto, a, b = ahora.hour * 60 + ahora.minute, _minutos(r["desde"]), _minutos(r["hasta"])
    dia = (ahora.weekday() + 1) % 7                    # 0 = domingo
    if a <= b:
        return dia in r["dias"] and a <= minuto <= b
    # Pasa de medianoche: la madrugada es del día en que empezó.
    return (minuto >= a and dia in r["dias"]) or (minuto <= b and (dia - 1) % 7 in r["dias"])


def _redondo(v, moneda) -> float:
    return float(round(v)) if fb._offset_moneda(moneda) == 1 else round(v, 2)


def efecto(r, c, campanas, aj, ahora):
    """Qué haría la regla con ese conjunto: {"tipo", "antes", "despues", "copias", "que", "freno"}.
    None si no hay nada que cambiar (ya está apagado, ya tiene ese presupuesto…)."""
    a, m, antes, k = r["accion"], c["moneda"], c["presupuesto"], _cambio(r, c)
    de_regla = lambda v: float(v or 0) / k                       # a la moneda de la cuenta

    def ver(v):
        """En la moneda de la regla y, si la cuenta usa otra, lo que va en Facebook."""
        return dinero(v, m) if k == 1.0 else f"{dinero(round(v * k, 2), r['moneda'])} ({dinero(v, m)})"
    sale = {"tipo": "", "antes": None, "despues": None, "copias": None, "freno": ""}
    if a == "activate":
        if c["activo"]:
            return None
        freno = ("Su campaña está apagada" if c["campana_apagada"] else
                 "Está apagado el anuncio, no el conjunto" if not c["solo_conjunto"] else
                 "Lo apagaste a mano" if c["apagado_por"] == "mano" else
                 "No consta que lo apagara una regla" if c["apagado_por"] != "regla" else "")
        return {**sale, "tipo": "encender", "que": "Encender", "freno": freno}
    if not c["activo"]:
        return None
    if a == "pause":
        return {**sale, "tipo": "apagar", "que": "Apagar"}
    usd = lambda v: v * c["tasa"]
    limite = int(aj["hora_limite"])
    tarde = f"Después de las {limite}:00 no se sube ni se duplica" if limite < 24 and ahora.hour >= limite else ""
    de_la_campana = campanas.get(c["campana_id"], 0.0)
    if a == "duplicate":
        cada, n = _redondo(max(de_regla(r["valor"]), c["minimo"]), m), int(r["copias"])
        freno = tarde or ("El presupuesto está en la campaña: las copias no tendrían el suyo" if c["en_campana"]
                          else "")
        if not freno and usd(cada) > aj["tope_conjunto"] + CENTAVO:
            freno = f"Cada copia pasa de tu tope de {dinero(aj['tope_conjunto'], 'USD')} por conjunto"
        elif not freno and de_la_campana + usd(cada) * n > aj["tope_campana"] + CENTAVO:
            freno = (f"La campaña quedaría en {dinero(de_la_campana + usd(cada) * n, 'USD')} al día: tu tope "
                     f"es {dinero(aj['tope_campana'], 'USD')}")
        return {**sale, "tipo": "duplicar", "antes": antes, "despues": cada, "copias": n, "freno": freno,
                "que": f"Crear {n} copias de {ver(cada)}"
                       + (f", sin {', '.join(r['quitar'])}" if r.get("quitar") else "")}
    if antes is None or antes <= 0:
        return None
    v = float(r["valor"])
    nuevo = de_regla(v) if a == "set_budget" else antes * (1 + (v if a == "increase_budget_pct" else -v) / 100)
    if r.get("max"):
        # Si ya pasa del máximo, «subir» no lo baja.
        tope = de_regla(r["max"])
        nuevo = min(nuevo, tope) if a == "set_budget" else min(nuevo, max(tope, antes)) \
            if a == "increase_budget_pct" else nuevo
    nuevo = _redondo(max(nuevo, de_regla(r.get("min")), c["minimo"]), m)
    if abs(nuevo - antes) < (0.005 if k == 1.0 else antes * HOLGURA) or (a == "decrease_budget_pct" and nuevo > antes):
        return None
    sube, freno = nuevo > antes, ""
    if sube:
        freno = tarde
        tope = aj["tope_campana"] if c["en_campana"] else aj["tope_conjunto"]
        if not freno and usd(nuevo) > tope + CENTAVO:
            freno = (f"Pasa de tu tope de {dinero(tope, 'USD')} por "
                     f"{'campaña' if c['en_campana'] else 'conjunto'}")
        elif not freno and not c["en_campana"] and de_la_campana + usd(nuevo - antes) > aj["tope_campana"] + CENTAVO:
            freno = (f"La campaña quedaría en {dinero(de_la_campana + usd(nuevo - antes), 'USD')} al día: tu "
                     f"tope es {dinero(aj['tope_campana'], 'USD')}")
    return {**sale, "tipo": "subir" if sube else "bajar", "antes": antes, "despues": nuevo, "freno": freno,
            "que": f"{'Subir' if sube else 'Bajar'} de {ver(antes)} a {ver(nuevo)}"
                   + (" (en la campaña)" if c["en_campana"] else "")}


def _campanas(conjuntos) -> dict:
    """{campaña: US$ al día} de lo que está encendido."""
    total = defaultdict(float)
    for c in conjuntos:
        if c["activo"] and c["presupuesto"]:
            if c["en_campana"]:
                total[c["campana_id"]] = c["presupuesto"] * c["tasa"]
            else:
                total[c["campana_id"]] += c["presupuesto"] * c["tasa"]
    return total


def _clave(tipo, c) -> str:
    """Sobre qué se cuenta el intervalo."""
    return c["familia"] if tipo == "duplicar" else c["objeto"] if tipo in ("subir", "bajar") else c["id"]


def _valores(r, m) -> dict:
    """Los datos que usa la regla, sin repetir y en su orden."""
    usados = [x["dato"] for c in r["condiciones"] for x in (c, *(c.get("o") or []))]
    return {k: None if m[k] is None else round(float(m[k]), 4) for k in dict.fromkeys(usados)}


def probar(r: dict, ahora=None) -> dict:
    """Simulación de una regla AHORA, sin mirar su horario ni el intervalo y sin anotar nada.
    {"cumplen": [{"c", "efecto", "valores"}], "cerca": [{"c", "falta", "valores"}], "total", "avisos",
    "sin_revisar", "en_horario"}"""
    ahora = ahora or db.ahora()
    suyas = set((grupo(r["grupo"]) or {}).get("cuentas", []))
    d = leer(suyas, ahora) if suyas else {"conjuntos": [], "avisos": [], "sin_revisar": [], "conv_de": ""}
    previa, aj, campanas = _previa(), topes(), _campanas(d["conjuntos"])
    res = {"cumplen": [], "cerca": [], "total": 0, "avisos": d["avisos"], "sin_revisar": d["sin_revisar"],
           "en_horario": en_horario(r, ahora), "sin_cuentas": not suyas, "conv_de": d["conv_de"]}
    for c in d["conjuntos"]:
        e = efecto(r, c, campanas, aj, ahora)
        if c["activo"] == (r["accion"] == "activate"):
            continue
        res["total"] += 1
        m = medir_para(r, c, ahora, previa)
        ok = cumplidas(r, m)
        if all(ok) and e:
            res["cumplen"].append({"c": c, "efecto": e, "valores": _valores(r, m)})
        elif ok.count(False) == 1 and e:
            falla = r["condiciones"][ok.index(False)]
            res["cerca"].append({"c": c, "falta": _cond_txt(falla, r["moneda"]),
                                 "tiene": cantidad(falla["dato"], m[falla["dato"]], r["moneda"])})
    return res


# --------------------------------------------------------------------------- #
#  La revisión de cada 5 minutos
# --------------------------------------------------------------------------- #
def _previa() -> dict:
    return {r["adset_id"]: r for r in db.filas("SELECT * FROM auto_ganancia")}


def acciones(desde: str, hasta: str) -> list:
    return db.filas("SELECT * FROM auto_acciones WHERE dia >= ? AND dia <= ? ORDER BY id DESC", [desde, hasta])


def _poner_lo_simulado(conjuntos, hechas) -> None:
    """Lo que las reglas habrían cambiado hoy, mientras en Facebook siga todo como estaba entonces."""
    por_id = {c["id"]: c for c in conjuntos}
    por_objeto = defaultdict(list)
    for c in conjuntos:
        por_objeto[c["objeto"]].append(c)
    for a in hechas:
        de_dinero = a["tipo"] in ("subir", "bajar")
        for c in por_objeto.get(a["objeto"], []) if de_dinero else [por_id.get(a["adset_id"])]:
            if c is None:
                continue
            if de_dinero:
                if a["real_presupuesto"] is not None and abs(
                        (c["real_presupuesto"] or 0) - a["real_presupuesto"]) > 0.01:
                    continue
                _aplicar(c, a["tipo"], a["despues"], db.a_fecha(a["ts"]))
            elif a["tipo"] in ("apagar", "encender") and bool(a["real_activo"]) == c["real_activo"]:
                _aplicar(c, a["tipo"], None, db.a_fecha(a["ts"]))


def _aplicar(c, tipo, despues, cuando) -> None:
    if tipo == "apagar":
        c.update(activo=False, solo_conjunto=True, apagado_por="regla")
    elif tipo == "encender":
        c.update(activo=True)
    elif tipo in ("subir", "bajar"):
        c.update(presupuesto=despues)
    else:
        return                                  # las copias no cambian el original
    c.update(cambio=max(x for x in (c["cambio"], cuando) if x), simulado=True)


def _anotar(r, c, e, m, ahora, estado) -> dict:
    campos = {"ts": db.a_texto(ahora), "dia": ahora.date().isoformat(), "regla_id": r["id"],
              "regla": r["nombre"], "tipo": e["tipo"], "adset_id": c["id"], "nombre": c["nombre"],
              "campana": c["campana"], "cuenta": c["cuenta"], "cuenta_id": c["cuenta_id"],
              "moneda": r["moneda"], "objeto": c["objeto"], "familia": c["familia"], "antes": e["antes"],
              "despues": e["despues"], "copias": e["copias"],
              "valores": json.dumps(_valores(r, m), ensure_ascii=False), "que": e["que"], "estado": estado,
              "detalle": e["freno"] if estado == "frenada" else "",
              "real_presupuesto": c["real_presupuesto"], "real_activo": int(c["real_activo"])}
    db.ejecutar(f"INSERT INTO auto_acciones ({', '.join(campos)}) VALUES ({', '.join('?' * len(campos))})",
                list(campos.values()))
    return campos


def revisar(tocan: list, ahora: datetime) -> dict:
    """Revisa esas reglas y anota lo que harían. Devuelve el resumen."""
    de_grupo = {g: set((grupo(g) or {}).get("cuentas", [])) for g in {r["grupo"] for r in tocan}}
    actos = set().union(*de_grupo.values())
    d = leer(actos, ahora)
    dia, previa, aj = ahora.date().isoformat(), _previa(), topes()
    # El intervalo puede venir de anoche: se miran dos días. Lo simulado solo vale para hoy.
    recientes = list(reversed(acciones((ahora.date() - timedelta(days=1)).isoformat(), dia)))
    conjuntos = d["conjuntos"]
    _poner_lo_simulado(conjuntos, [a for a in recientes if a["estado"] == "simulada" and a["dia"] == dia])
    campanas = _campanas(conjuntos)
    ultima, frenos = {}, set()
    for a in recientes:
        cuando = db.a_fecha(a["ts"])
        if a["estado"] == "simulada":
            clave = a["familia"] if a["tipo"] == "duplicar" else (
                a["objeto"] if a["tipo"] in ("subir", "bajar") else a["adset_id"])
            ultima[(a["tipo"], clave)] = cuando
        elif a["dia"] == dia:
            frenos.add((a["regla_id"], a["adset_id"], a["detalle"]))
    hace = lambda cuando: (ahora - cuando).total_seconds() / 60 if cuando else 1e9
    hechas, frenadas, usados = 0, 0, set()
    for c in conjuntos:
        opciones = []
        for r in tocan:
            if c["cuenta_id"] not in de_grupo[r["grupo"]]:
                continue
            e = efecto(r, c, campanas, aj, ahora)
            if not e:
                continue
            m = medir_para(r, c, ahora, previa)
            clave = (e["tipo"], _clave(e["tipo"], c))
            # Medio minuto de gracia: dos vueltas seguidas no caen en el mismo segundo.
            if all(cumplidas(r, m)) and clave[1] not in usados and hace(ultima.get(clave)) >= r["cada"] - 0.5:
                opciones.append((PRIORIDAD[e["tipo"]], r["orden"], r, e, m, clave))
        opciones.sort(key=lambda x: x[:2])
        elegida = next((o for o in opciones if not o[3]["freno"]), None)
        if elegida:
            _p, _o, r, e, m, clave = elegida
            _anotar(r, c, e, m, ahora, "simulada")
            ultima[clave] = ahora
            usados.add(clave[1])
            _aplicar(c, e["tipo"], e["despues"], ahora)
            campanas = _campanas(conjuntos)
            hechas += 1
        elif opciones:
            _p, _o, r, e, m, _clave_ = opciones[0]
            if (r["id"], c["id"], e["freno"]) not in frenos:          # una vez al día por cada motivo
                _anotar(r, c, e, m, ahora, "frenada")
                frenadas += 1
    for c in conjuntos:
        if c["ventas_ok"]:
            x = _entre(c, ahora.date(), 0)
            db.ejecutar("INSERT OR REPLACE INTO auto_ganancia VALUES (?, ?, ?, ?)",
                        [c["id"], dia, db.a_texto(ahora), x["ingresos"] - x["gasto"]])
    return {"reglas": len(tocan), "conjuntos": len(conjuntos), "hechas": hechas, "frenadas": frenadas,
            "avisos": d["avisos"], "conv_de": d["conv_de"],
            "sin_revisar": dict(Counter(x["motivo"] for x in d["sin_revisar"]))}


def les_toca(ahora) -> list:
    """Las encendidas que están en su horario y tienen cuentas."""
    con_cuentas = {g["id"] for g in (*grupos(), grupo(TODAS)) if g["cuentas"]}
    return [r for r in lista_reglas() if r["activa"] and r["grupo"] in con_cuentas and en_horario(r, ahora)]


def ultima_corrida():
    return next(iter(db.filas("SELECT * FROM auto_corridas ORDER BY turno DESC LIMIT 1")), None)


def vuelta(ahora=None) -> bool:
    """Hace la revisión de este turno de 5 minutos, una sola vez aunque haya dos procesos."""
    ahora = ahora or db.ahora()
    tocan = les_toca(ahora)
    if not tocan or not _CORRIENDO.acquire(blocking=False):
        return False
    try:
        turno = db.a_texto(ahora.replace(minute=ahora.minute // CADA_MIN * CADA_MIN, second=0, microsecond=0))
        if not db.ejecutar("INSERT OR IGNORE INTO auto_corridas (turno, inicio, estado) VALUES (?, ?, 'corriendo')",
                           [turno, db.a_texto(ahora)])[0]:
            return False
        estado, resumen = "ok", {}
        try:
            if fb._freno_general_reciente():
                estado, resumen = "fallo", {"avisos": ["Facebook pidió ir más despacio: se revisa más tarde"]}
            else:
                resumen = revisar(tocan, ahora)
        except Exception as e:
            estado, resumen = "fallo", {"avisos": [f"La revisión falló ({type(e).__name__})"]}
            print(f"[automaticas] falló ({type(e).__name__})", flush=True)
        db.ejecutar("UPDATE auto_corridas SET fin = ?, estado = ?, resumen = ? WHERE turno = ?",
                    [db.a_texto(db.ahora()), estado, json.dumps(resumen, ensure_ascii=False), turno])
        db.ejecutar("DELETE FROM auto_corridas WHERE turno < ?", [db.a_texto(ahora - timedelta(days=15))])
        return True
    finally:
        _CORRIENDO.release()


def _bucle() -> None:
    while not _PARAR.wait(20):
        try:
            vuelta()
        except Exception as e:                  # un tropiezo no puede dejar las reglas paradas
            print(f"[automaticas] la vuelta falló ({type(e).__name__})", flush=True)


def iniciar() -> None:
    global _HILO
    todas_en_dolares()
    if not (_HILO and _HILO.is_alive()):
        _PARAR.clear()
        _HILO = threading.Thread(target=_bucle, name="automaticas", daemon=True)
        _HILO.start()
