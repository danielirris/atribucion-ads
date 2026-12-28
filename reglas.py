"""
reglas.py
Reglas de apagado de conjuntos de anuncios, escritas por el usuario.

Por defecto SOLO AVISA: no cambia nada en Facebook. Si el usuario enciende "Apagar
automáticamente" (ajuste apagar_auto), además pausa los conjuntos que marca como SEGUROS
(los 'apagaria'); los 'dudoso' nunca se apagan, y se respetan los topes (máx. por revisión,
máx. porcentaje, "no tocar", espera y bloqueos por ventas). Cada revisión:
  1. Lee el gasto y las conversaciones de 8 días y comprueba qué datos sirven.
  2. Mira si cada conjunto encendido cumple alguna regla, con sus anuncios activos.
  3. Guarda qué HABRÍA apagado, y sigue 7 días el gasto, las conversaciones y las ventas de
     ese conjunto para saber si habría acertado.

Ante la duda NO se apaga: un anuncio bueno apagado por datos incompletos cuesta más que un
anuncio malo que sigue un rato.

Una regla: {"id", "nombre", "activa", "periodo", "espera_h", "cuentas": [ids], "contiene",
            "condiciones": [{"campo", "op", "valor"}]}   (deben cumplirse TODAS)
"""
import json
import threading
import time
import unicodedata
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timedelta

import db
import desde_cambio
import facebook_api as fb
import foto
import fx

# campo: (nombre, cómo se lee en la frase, tipo). Los montos van en US$.
CAMPOS = {
    "gasto": ("Gasto", "gastó", "usd"),
    "conv": ("Conversaciones (Meta)", "trajo", "conv"),
    "costo_conv": ("Costo por conversación", "pagó por conversación", "usd"),
    "ventas": ("Ventas", "tuvo", "ventas"),
    "roas": ("ROAS", "tuvo un ROAS de", "x"),
    "ganancia": ("Ganancia", "tuvo una ganancia de", "usd"),
    "costo_venta": ("Costo por venta", "pagó por venta", "usd"),
}
ENTEROS = {"conv", "ventas"}
CON_VENTAS = {"ventas", "roas", "ganancia", "costo_venta"}
CON_CONVERSACIONES = {"conv", "costo_conv"}
OPERADORES = {">=": "al menos", ">": "más de", "<=": "como máximo", "<": "menos de",
              "=": "igual a"}
EN_FRASE = {**OPERADORES, "=": "exactamente"}
# período: (nombre, días, ¿incluye hoy?)
PERIODOS = {
    "hoy": ("Hoy", 1, True), "2h": ("Hoy y ayer", 2, True),
    "3h": ("Últimos 3 días, con hoy", 3, True), "7h": ("Últimos 7 días, con hoy", 7, True),
    "1": ("Ayer", 1, False), "3": ("3 días completos, sin hoy", 3, False),
    "7": ("7 días completos, sin hoy", 7, False),
}


def _cond(campo, op, valor):
    return {"campo": campo, "op": op, "valor": valor}


# La primera es el ejemplo del usuario y viene puesta. Las otras solo son puntos de partida.
EJEMPLOS = [
    {"nombre": "Gasta y no trae conversaciones", "periodo": "7h", "espera_h": 0,
     "condiciones": [_cond("gasto", ">=", 0.80), _cond("conv", "=", 0)]},
    {"nombre": "Conversaciones caras", "periodo": "3h", "espera_h": 0,
     "condiciones": [_cond("gasto", ">=", 3.0), _cond("costo_conv", ">", 1.0)]},
    {"nombre": "Gasta y no vende", "periodo": "3h", "espera_h": 24,
     "condiciones": [_cond("gasto", ">=", 10.0), _cond("ventas", "=", 0)]},
    {"nombre": "Pierde dinero", "periodo": "3", "espera_h": 24,
     "condiciones": [_cond("gasto", ">=", 15.0), _cond("roas", "<", 0.8)]},
]
AJUSTES = {
    "activa": True,              # revisiones automáticas
    "apagar_auto": False,        # FASE 2: apagar en Facebook los 'apagaria' seguros (no solo avisar)
    "cada": 30,                  # minutos entre revisiones
    "max_revision": 3,           # conjuntos que apagaría como máximo en cada revisión
    "max_porcentaje": 30,        # si señala más de una vez, pueden estar mal los datos
    "cobertura_min": 90,         # % mínimo de ventas con el ID de un anuncio conocido
}

DIAS_ATRAS = 7             # la descarga trae hoy y 7 días más
DIAS_SEGUIMIENTO = 7       # cuenta el día del aviso
HORAS_VEREDICTO = 72       # antes no se juzga: los pagos llegan después de la entrega
HORAS_RESPETO = 24         # si vuelves a encender un conjunto que una regla señaló
MIN_PARA_PORCENTAJE = 3    # con 1 o 2 señalados, el porcentaje no dice nada
MAX_ATRASO_VENTAS_MIN = 30
MAX_HORAS_SIN_VENTAS = 24
MIN_VENTAS = 10            # con menos, un promedio o un porcentaje no dice nada
MAX_CONDICIONES = 5

_REVISANDO = threading.Lock()
_PARAR = threading.Event()
_HILO = None
_ULTIMOS = {}              # datos de la última revisión, para probar una regla sin guardarla


# --------------------------------------------------------------------------- #
#  Configuración y estado (se guardan en config_kv)
# --------------------------------------------------------------------------- #
def _leer_json(clave, defecto):
    try:
        v = json.loads(db.get_config(clave) or "")
        return v if isinstance(v, type(defecto)) else defecto
    except ValueError:
        return defecto


def ajustes() -> dict:
    g = _leer_json("reglas_ajustes", {})
    return {k: g.get(k, v) for k, v in AJUSTES.items()}


def guardar_ajustes(**cambios) -> None:
    db.set_config("reglas_ajustes", json.dumps({**ajustes(), **cambios}))


def nueva(ejemplo=None) -> dict:
    """Regla nueva (copia de un ejemplo, si se da), todavía sin guardar."""
    base = ejemplo or {"nombre": "", "periodo": "7h", "espera_h": 0,
                       "condiciones": [_cond("gasto", ">=", 1.0)]}
    return {**json.loads(json.dumps(base)), "id": "", "activa": True, "cuentas": [], "contiene": ""}


def lista() -> list:
    """Las reglas guardadas. Si nunca se ha guardado nada, la del ejemplo del usuario."""
    if db.get_config("reglas_lista") is None:
        return [{**nueva(EJEMPLOS[0]), "id": "ejemplo"}]
    return [r for r in _leer_json("reglas_lista", []) if isinstance(r, dict) and not problemas(r)]


def _guardar_lista(reglas) -> None:
    db.set_config("reglas_lista", json.dumps(reglas, ensure_ascii=False))


def guardar(regla: dict) -> None:
    """Crea o reemplaza una regla. Si cambia lo que revisa, recibe otro id: sus aciertos
    empiezan de cero, porque los de antes eran de otra regla."""
    def que_revisa(r):
        return [r[k] for k in ("periodo", "espera_h", "condiciones", "cuentas", "contiene")]
    todas, vieja = lista(), next((r for r in lista() if r["id"] == regla["id"]), None)
    if vieja and que_revisa(vieja) == que_revisa(regla):
        nueva_ = regla
    else:
        nueva_ = {**regla, "id": uuid.uuid4().hex[:12]}
    _guardar_lista([nueva_ if r["id"] == regla["id"] else r for r in todas] if vieja
                   else todas + [nueva_])


def activar(regla_id: str, activa: bool) -> None:
    _guardar_lista([{**r, "activa": activa} if r["id"] == regla_id else r for r in lista()])


def borrar(regla_id: str) -> None:
    _guardar_lista([r for r in lista() if r["id"] != regla_id])


def problemas(r: dict) -> list:
    """Por qué una regla no se puede guardar. [] si está bien."""
    try:
        conds, malos = r["condiciones"], []
        if not str(r["nombre"]).strip():
            malos.append("Ponle un nombre.")
        if r["periodo"] not in PERIODOS or not 0 <= int(r["espera_h"]) <= 720:
            malos.append("Revisa el período y la espera.")
        if not isinstance(r["cuentas"], list) or not isinstance(r["contiene"], str):
            malos.append("Revisa a qué conjuntos se aplica.")
        if not 1 <= len(conds) <= MAX_CONDICIONES:
            malos.append(f"Usa entre 1 y {MAX_CONDICIONES} condiciones.")
        for c in conds:
            if c["campo"] not in CAMPOS or c["op"] not in OPERADORES:
                malos.append("Hay una condición que no se reconoce.")
            elif c["campo"] != "ganancia" and float(c["valor"]) < 0:
                malos.append(f"{CAMPOS[c['campo']][0]} no puede ser menor que 0.")
        # Sin un gasto mínimo, "0 conversaciones" apagaría un conjunto recién encendido.
        if not any(c["campo"] == "gasto" and c["op"] in (">=", ">", "=") and float(c["valor"]) > 0
                   for c in conds):
            malos.append("Agrega un gasto mínimo, por ejemplo «Gasto, al menos, 0,80». Sin él, "
                         "apagaría conjuntos que apenas empiezan.")
        return malos
    except (KeyError, TypeError, ValueError):
        return ["La regla está incompleta."]


def no_tocar() -> set:
    return set(_leer_json("reglas_no_tocar", []))


def guardar_no_tocar(adset_ids) -> None:
    db.set_config("reglas_no_tocar", json.dumps(sorted({str(a) for a in adset_ids})))


def ultima_revision() -> dict:
    return _leer_json("reglas_estado", {})


def es_activo(a: dict) -> bool:
    return (a["effective_status"] == "ACTIVE") if a.get("effective_status") else a.get("activo") == 1


# --------------------------------------------------------------------------- #
#  La regla en palabras
# --------------------------------------------------------------------------- #
def _num(v, dec=2):
    return f"{v:,.{dec}f}".replace(",", "@").replace(".", ",").replace("@", ".")


def _cantidad(campo, v) -> str:
    tipo = CAMPOS[campo][2]
    if tipo == "x":
        return f"{_num(v)}x"
    if tipo == "usd":
        return f"{_num(v)} US$"
    uno, varios = {"conv": ("conversación", "conversaciones"), "ventas": ("venta", "ventas")}[tipo]
    return f"{v:.0f} {uno if round(v) == 1 else varios}"


def _y(partes) -> str:
    return " y ".join([", ".join(partes[:-1]), partes[-1]] if len(partes) > 1 else partes)


def frase(r: dict) -> str:
    """Ej.: «Si un conjunto gastó al menos 0,80 US$ y no trajo conversaciones (últimos 7
    días, con hoy).»"""
    def una(c):
        v = float(c["valor"])
        if c["campo"] in ENTEROS and c["op"] in ("=", "<=") and v == 0:
            return "no trajo conversaciones" if c["campo"] == "conv" else "no tuvo ventas"
        return f"{CAMPOS[c['campo']][1]} {EN_FRASE[c['op']]} {_cantidad(c['campo'], v)}"
    conds = [una(c) for c in r["condiciones"]]
    donde = f" cuyo nombre o campaña contiene «{r['contiene'].strip()}»" if r["contiene"].strip() else ""
    cuentas = (f" de {len(r['cuentas'])} cuenta{'s' if len(r['cuentas']) != 1 else ''}"
               if r["cuentas"] else "")
    espera = (f" Espera {int(r['espera_h'])} h después de crearlo, encenderlo o cambiarle el presupuesto."
              if r["espera_h"] else "")
    return (f"Si un conjunto{cuentas}{donde} {_y(conds)} "
            f"({PERIODOS[r['periodo']][0].lower()}).{espera}")


def usa(r: dict, campos: set) -> bool:
    return any(c["campo"] in campos for c in r["condiciones"])


# --------------------------------------------------------------------------- #
#  ¿Los datos de ventas sirven?
# --------------------------------------------------------------------------- #
def _inicio_dia(ahora):
    return ahora.replace(hour=0, minute=0, second=0, microsecond=0)


def salud_ventas(ventas, ids_conocidos, fuente, ahora, cobertura_min) -> dict:
    """¿Se puede confiar en las ventas para juzgar un anuncio?
    "bloqueos": con esto NO se revisan las reglas que usan ventas. "dudas": se revisan, pero
    nada se daría por seguro. Las reglas de solo gasto y conversaciones no dependen de esto."""
    res = {"bloqueos": [], "dudas": [], "fuentes": [], "productos": [], "cobertura": None,
           "ventas": 0, "ultima_venta": None}
    nombres = {"GoogleSheets": "Google Sheets"}
    quiere = {"gsheets": ["GoogleSheets"], "supabase": ["Supabase"]}.get(fuente)
    if fuente in ("meta", "excel"):
        res["bloqueos"].append("Necesitan tus ventas de Google Sheets o Supabase, y la fuente "
                               "elegida en Configuración es otra.")
        automaticas = []
    else:
        automaticas = [f for f in fb.fuentes_ventas_configuradas() if not quiere or f in quiere]
        if not automaticas:
            res["bloqueos"].append("No hay una fuente de ventas conectada que se lea sola.")

    recientes = [v for v in ventas if v["hora"] >= db.a_texto(_inicio_dia(ahora) - timedelta(days=7))]

    def resumen(nombre, sus_ventas):
        con_id = sum(v["ad_id"] in ids_conocidos for v in sus_ventas)
        return {"nombre": nombre, "ventas": len(sus_ventas), "con_id": con_id,
                "pct": round(con_id / len(sus_ventas) * 100) if sus_ventas else None}

    for f in automaticas:
        lec = db.lectura_ventas(f)
        ok, nombre = db.a_fecha(lec["ultimo_ok"]), nombres.get(f, f)
        res["fuentes"].append({**resumen(nombre, [v for v in recientes if v["fuente"] == f]),
                               "clave": f})
        if ok is None or ahora - ok > timedelta(minutes=MAX_ATRASO_VENTAS_MIN):
            desde = f"desde el {ok:%d/%m a las %H:%M}" if ok else "todavía"
            causa = f" Motivo: {lec['motivo']}." if lec["motivo"] else ""
            res["bloqueos"].append(f"Las ventas de {nombre} no se han podido leer {desde}.{causa}")
    otras = [v for v in recientes if v["fuente"] not in automaticas]
    if otras:
        res["fuentes"].append({**resumen("Otras (manuales o Excel)", otras), "clave": ""})
    por_producto = defaultdict(list)
    for v in recientes:
        por_producto[v["producto"] or "Sin producto"].append(v)
    res["productos"] = sorted((resumen(p, l) for p, l in por_producto.items()),
                              key=lambda x: -x["ventas"])[:12]

    total = resumen("", recientes)
    res["ventas"], res["cobertura"] = total["ventas"], total["pct"]
    # También en los últimos 3 días: si los IDs dejaron de llegar ayer, el promedio de la
    # semana aún se ve bien.
    corte = db.a_texto(_inicio_dia(ahora) - timedelta(days=3))
    ventana = resumen("", [v for v in recientes if v["hora"] >= corte])
    if ventana["ventas"] >= MIN_VENTAS and total["pct"] is not None:
        res["cobertura"] = min(total["pct"], ventana["pct"])
    if total["ventas"] < MIN_VENTAS:
        res["dudas"].append(f"Solo hay {total['ventas']} ventas en 7 días: muy pocas para comprobar los IDs")
    elif res["cobertura"] < cobertura_min:
        res["dudas"].append(f"Solo el {res['cobertura']} % de las ventas trae el ID de un anuncio "
                            f"conocido (mínimo {cobertura_min} %)")
    if ventas:
        ult = max(v["hora"] for v in ventas)
        cuando = db.a_fecha(ult)
        # Si la venta solo trae la fecha, cuenta como hecha al final de ese día.
        if cuando and ult[11:] in ("", "00:00:00"):
            cuando = min(ahora, cuando + timedelta(hours=23, minutes=59))
        res["ultima_venta"] = ult
        if cuando and ahora - cuando > timedelta(hours=MAX_HORAS_SIN_VENTAS):
            res["dudas"].append(f"No entra ninguna venta desde el {cuando:%d/%m a las %H:%M}")
    return res


# --------------------------------------------------------------------------- #
#  Datos de cada conjunto
# --------------------------------------------------------------------------- #
def _normal(txt) -> str:
    t = unicodedata.normalize("NFKD", str(txt or "").lower())
    return "".join(c for c in t if not unicodedata.combining(c))


class _Contexto:
    """Todo lo que necesita una revisión, leído una sola vez."""

    def __init__(self, ahora, descarga):
        self.ahora, self.hoy = ahora, ahora.date()
        conexiones = {str(c["id"]) for c in db.obtener_conexiones()}
        self.anuncios = [a for a in db.obtener_anuncios()
                         if a.get("conexion_id") in (None, 0, "0")
                         or str(a["conexion_id"]) in conexiones]
        self.por_id = {str(a["ad_id"]): a for a in self.anuncios}
        self.gasto = fb.unir_partes(descarga["partes"], dict)
        # Solo sirven las cuentas que RESPONDIERON. Que una no salga en la lista no es "gastó 0".
        self.cuentas_ok = {str(act) for act in descarga["frescas"]}
        # La cuenta y la moneda de cada anuncio con gasto, aunque ya no esté en la lista.
        moneda_cuenta = {str(a.get("cuenta_id")): a.get("cuenta_moneda") for a in self.anuncios
                         if a.get("cuenta_id") and a.get("cuenta_moneda")}
        self.cuenta_gasto = {str(i): str(act) for (_con, act), p in descarga["partes"].items()
                             for i in p["datos"]}
        self.monedas_gasto = {i: moneda_cuenta.get(act) for i, act in self.cuenta_gasto.items()}
        self.fuente = db.get_config("fuente_ventas", "todas")
        manana = _inicio_dia(ahora) + timedelta(days=1)
        self.ventas = db.ventas_detalle(manana - timedelta(days=31), manana, self.fuente)
        self.moneda_ventas = db.get_config("moneda_ventas", "auto")
        monedas = Counter((a.get("cuenta_moneda") or "USD") for a in self.anuncios)
        self.moneda_comun = monedas.most_common(1)[0][0] if monedas else "USD"
        self._tasas = {}
        self.ventas_por_ad, self.campanas_con_venta = defaultdict(list), set()
        for v in self.ventas:
            self.ventas_por_ad[v["ad_id"]].append(v)
            if v["ad_id"] in self.por_id:
                self.campanas_con_venta.add(self.campana(self.por_id[v["ad_id"]]))

    @staticmethod
    def campana(a):
        return str(a.get("campaign_id") or a.get("adset_id") or "")

    def tasa(self, moneda):
        m = (moneda or "USD").upper()
        if m not in self._tasas:
            self._tasas[m] = fx.tasa_a_usd(m)
        return self._tasas[m]

    def usd(self, venta, moneda_cuenta=None):
        """Igual que el Dashboard: cada venta con su moneda; si no se sabe, la configurada,
        la de la cuenta o (si la venta no tiene anuncio) la más común de tus cuentas."""
        moneda_cuenta = moneda_cuenta or self.moneda_comun
        m = venta["moneda"]
        if m == "?":
            m = moneda_cuenta if self.moneda_ventas == "auto" else self.moneda_ventas
        return float(venta["valor"]) * self.tasa(m)


def _armar_conjuntos(ctx) -> list:
    """Los conjuntos encendidos, con las cifras por día de sus anuncios activos (en USD)."""
    activos, todos = defaultdict(list), set()
    for a in ctx.anuncios:
        c = str(a.get("adset_id") or "")
        if c:
            todos.add(c)
            if es_activo(a):
                activos[c].append(a)
    detectado = db.registrar_conjuntos_activos(set(activos), todos)

    conjuntos = []
    for c, ads in activos.items():
        a0, ids = ads[0], [str(a["ad_id"]) for a in ads]
        campana, moneda = a0.get("campaign_id"), a0.get("cuenta_moneda") or "USD"
        tasa = ctx.tasa(moneda)
        dias = {}
        for n in range(DIAS_ATRAS + 1):
            d = (ctx.hoy - timedelta(days=n)).isoformat()
            filas = [ctx.gasto.get(i, {}).get(d, {}) for i in ids]
            dias[d] = {"gasto": sum(f.get("gasto", 0.0) for f in filas) * tasa,
                       "conv": sum(f.get("conv", 0.0) for f in filas), "ventas": 0, "ingresos": 0.0}
        for i in ids:
            for v in ctx.ventas_por_ad.get(i, ()):
                if v["hora"][:10] in dias:
                    dias[v["hora"][:10]]["ventas"] += 1
                    dias[v["hora"][:10]]["ingresos"] += ctx.usd(v, moneda)
        encendido = max((x for x in (
            db.a_fecha(detectado.get(c)),
            db.a_fecha(db.ultimo_encendido([c, *([str(campana)] if campana else [])]))) if x),
            default=None)
        creados = [db.a_fecha(str(a.get("fecha_creacion") or "")[:19]) for a in ads]
        cambio = max((x for x in (*creados, encendido,
                                  db.a_fecha(db.ultimo_cambio_presupuesto(ids))) if x), default=None)
        hoy = ctx.hoy.isoformat()
        conjuntos.append({
            "adset_id": c, "nombre": a0.get("adset_nombre") or a0.get("nombre") or c,
            "campana_nombre": a0.get("campaign_nombre") or "",
            "cuenta": a0.get("cuenta_nombre") or "", "cuenta_id": str(a0.get("cuenta_id") or ""),
            "conexion_id": a0.get("conexion_id"),
            "ad_ids": ids, "tasa": tasa, "dias": dias, "encendido": encendido, "cambio": cambio,
            "vende_con_id": ctx.campana(a0) in ctx.campanas_con_venta,
            "gasto_dia": dias[hoy]["gasto"] / tasa if tasa else 0.0, "conv_dia": dias[hoy]["conv"],
        })
    return conjuntos


def medir(c: dict, periodo: str, hoy) -> dict:
    """Cifras del conjunto en el período. Si se encendió dentro de él, solo cuentan los días
    desde entonces: lo que gastó antes no es motivo para volver a apagarlo. Lo que no se
    puede calcular (dividir por 0) es None."""
    _nombre, n, con_hoy = PERIODOS[periodo]
    desde = hoy - timedelta(days=n - 1 if con_hoy else n)
    if c["encendido"]:
        desde = max(desde, c["encendido"].date())
    hasta = hoy if con_hoy else hoy - timedelta(days=1)
    filas = [v for d, v in c["dias"].items() if desde.isoformat() <= d <= hasta.isoformat()]
    m = {k: sum(f[k] for f in filas) for k in ("gasto", "conv", "ventas", "ingresos")}
    m["ganancia"] = m["ingresos"] - m["gasto"]
    m["roas"] = m["ingresos"] / m["gasto"] if m["gasto"] > 0 else None
    m["costo_conv"] = m["gasto"] / m["conv"] if m["conv"] > 0 else None
    m["costo_venta"] = m["gasto"] / m["ventas"] if m["ventas"] > 0 else None
    return m


def cumple(r: dict, m: dict) -> bool:
    """¿Se cumplen TODAS las condiciones? Si una no se puede calcular, la regla no se cumple."""
    for cond in r["condiciones"]:
        x, v, e = m[cond["campo"]], float(cond["valor"]), 1e-6
        if x is None or not {">=": x >= v - e, ">": x > v + e, "<=": x <= v + e,
                             "<": x < v - e, "=": abs(x - v) < (0.005 + e)}[cond["op"]]:
            return False
    return True


def _le_toca(r: dict, c: dict) -> bool:
    texto = _normal(f"{c['nombre']} {c['campana_nombre']}")
    return ((not r["cuentas"] or c["cuenta_id"] in r["cuentas"])
            and _normal(r["contiene"].strip()) in texto)


def _valores(r: dict, m: dict) -> str:
    partes = []
    for campo in dict.fromkeys(c["campo"] for c in r["condiciones"]):
        partes.append(f"{CAMPOS[campo][1]} {_cantidad(campo, m[campo])}")
    txt = _y(partes)
    return f"{txt[0].upper()}{txt[1:]} ({PERIODOS[r['periodo']][0].lower()})."


# --------------------------------------------------------------------------- #
#  Evaluación
# --------------------------------------------------------------------------- #
def _dudas_conversaciones(ctx) -> dict:
    """{cuenta_id: motivo} de las cuentas donde "0 conversaciones" no es de fiar. Mira TODOS
    sus anuncios, también los apagados: los que pruebas ahora pueden ser todos nuevos."""
    por_cuenta, dudas = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0]), {}
    for ad_id, dias in ctx.gasto.items():
        t = por_cuenta[str((ctx.por_id.get(ad_id) or {}).get("cuenta_id") or "")]
        for d, f in dias.items():
            i = 0 if d == ctx.hoy.isoformat() else 2
            t[i] += f["gasto"]
            t[i + 1] += f["conv"]
    for cuenta, (gasto_hoy, conv_hoy, gasto, conv) in por_cuenta.items():
        if not conv and not conv_hoy:
            dudas[cuenta] = ("Esta cuenta no tiene ninguna conversación en 8 días: puede que sus "
                             "anuncios no sean de mensajes")
        elif conv and not conv_hoy and gasto_hoy >= 5 * gasto / conv:
            dudas[cuenta] = ("Hoy Facebook no reporta ninguna conversación en toda la cuenta: "
                             "puede ser un atraso")
    return dudas


def _en_espera(r, c, ahora) -> bool:
    """True si el conjunto aún está en la espera de esta regla."""
    return bool(c["cambio"] and ahora - c["cambio"] < timedelta(hours=float(r["espera_h"])))


def _excluido(c, ahora, protegidos, ya_apagados, reencendidos):
    if c["adset_id"] in protegidos:
        return "no_tocar"
    # Se apagó después de un aviso y está encendido: lo encendiste tú. Si no se vio cuándo (desde
    # Meta y entre dos revisiones), se cuenta desde que se apagó.
    apagado = reencendidos.get(c["adset_id"])
    if apagado and ahora - max(apagado, c["encendido"] or apagado) < timedelta(hours=HORAS_RESPETO):
        return "reencendidos"
    if c["adset_id"] in ya_apagados:
        return "ya_avisados"                # solo avisa: no repite el aviso
    return None


def evaluar(ctx, reglas, aj, salud, abiertos, anteriores=()) -> dict:
    """Decide qué conjuntos señala cada regla. No guarda nada. `abiertos`: avisos que aún se
    siguen. `anteriores`: los de los últimos 30 días."""
    ahora, cuenta = ctx.ahora, Counter()
    # Con el automático encendido, un conjunto avisado que sigue encendido (se avisó antes de
    # prenderlo, o Facebook no dejó apagarlo) se vuelve a revisar: si no, nunca se apagaría.
    ya_apagados = set() if aj.get("apagar_auto") else {
        a["adset_id"] for a in abiertos if a["tipo"] == "apagaria"}
    reencendidos = {}
    for a in anteriores:
        if a["apagado_en"]:
            reencendidos[a["adset_id"]] = max(db.a_fecha(a["apagado_en"]),
                                              reencendidos.get(a["adset_id"], datetime.min))
    protegidos, medibles, revisables = no_tocar(), [], []
    for c in _armar_conjuntos(ctx):
        if c["cuenta_id"] not in ctx.cuentas_ok:
            cuenta["sin_gasto"] += 1            # no se sabe cuánto gastó: no se juzga
            continue
        c["excluido"] = _excluido(c, ahora, protegidos, ya_apagados, reencendidos)
        medibles.append(c)
        if c["excluido"]:
            cuenta[c["excluido"]] += 1
        else:
            revisables.append(c)

    dudas_conv = _dudas_conversaciones(ctx)
    usadas = [r for r in reglas if r["activa"]
              and not (salud["bloqueos"] and usa(r, CON_VENTAS))]
    senalados = []
    for c in revisables:
        mejor = None
        for r in usadas:
            m = medir(c, r["periodo"], ctx.hoy)
            if not _le_toca(r, c) or _en_espera(r, c, ahora) or not cumple(r, m):
                continue
            dudas = []
            if usa(r, CON_VENTAS):
                dudas += salud["dudas"]
                if not c["vende_con_id"]:
                    dudas.append("En 30 días no llegó ninguna venta con ID de esta campaña: puede "
                                 "que venda sin que se vea")
            if usa(r, CON_CONVERSACIONES) and c["cuenta_id"] in dudas_conv:
                dudas.append(dudas_conv[c["cuenta_id"]])
            # Gana la primera regla segura; si ninguna lo es, la primera que se cumple.
            if mejor is None or (mejor["dudas"] and not dudas):
                mejor = {"c": c, "r": r, "m": m, "dudas": dudas}
            if not dudas:
                break
        if mejor:
            senalados.append(mejor)

    # Primero lo que más pierde.
    senalados.sort(key=lambda x: x["m"]["ganancia"])
    total = sum(not x["dudas"] for x in senalados)
    demasiados = (total >= MIN_PARA_PORCENTAJE
                  and total * 100 > aj["max_porcentaje"] * len(medibles))
    seguros = 0
    for x in senalados:
        if demasiados and not x["dudas"]:
            x["dudas"] = [f"Las reglas señalan {total} de {len(medibles)} conjuntos a la vez, más "
                          f"del {aj['max_porcentaje']} %: puede ser un error en los datos"]
        elif not x["dudas"] and seguros >= aj["max_revision"]:
            x["dudas"] = [f"Ya se llegó al máximo de {aj['max_revision']} por revisión: quedaría "
                          "para la siguiente"]
        seguros += not x["dudas"]
        x["tipo"] = "dudoso" if x["dudas"] else "apagaria"
    cuenta.update(activos=len(medibles) + cuenta["sin_gasto"], revisados=len(revisables))
    return {"senalados": senalados, "cuenta": dict(cuenta), "conjuntos": medibles,
            "dudas_conv": dudas_conv}


def _guardar_avisos(senalados, abiertos, ahora, apagar=False) -> tuple:
    """Guarda los avisos nuevos. Un conjunto no se repite mientras se le hace seguimiento;
    un "dudoso" que después resulta seguro se convierte en "habría apagado". Si `apagar`
    (FASE 2), además pausa en Facebook los 'apagaria' seguros. Los 'dudoso' NUNCA se apagan.
    Devuelve (Counter por tipo, nº apagados en Facebook, [{nombre, motivo}] los que no se dejaron)."""
    previos = {a["adset_id"]: a for a in abiertos}
    nuevos, apagados, fallos = Counter(), 0, []
    for x in senalados:
        c, r, previo = x["c"], x["r"], previos.get(x["c"]["adset_id"])
        campos = {
            "creado": db.a_texto(ahora), "ad_ids": json.dumps(c["ad_ids"]), "regla": r["id"],
            "tipo": x["tipo"], "dudas": "\n".join(x["dudas"]) or None, "tasa": c["tasa"],
            "gasto_dia": c["gasto_dia"], "conv_dia": c["conv_dia"],
        }
        datos = {"regla": r["nombre"], "valores": _valores(r, x["m"]), "frase": frase(r)}
        if previo and x["tipo"] == "dudoso":
            if previo["regla"] == r["id"] and previo["tipo"] == "dudoso":
                db.actualizar_aviso_regla(previo["id"], {"dudas": campos["dudas"]})
            continue
        # FASE 2: apagar de verdad, solo los seguros y solo con el interruptor encendido.
        if apagar and x["tipo"] == "apagaria":
            res = fb.cambiar_estado(c["adset_id"], "adset", False, c.get("conexion_id"))
            if res.get("eliminado"):
                continue                    # se eliminó en Facebook: no hay nada que apagar
            if res["ok"]:
                db.set_estado_ads(c["ad_ids"], False)
                campos["apagado_en"] = db.a_texto(ahora)
                datos["apagado_por"] = "regla"
                apagados += 1
                db.registrar_bitacora("estado", nombre=str(c["nombre"] or "")[:120],
                                      obj_id=c["adset_id"], nivel="adset", cuenta=c["cuenta"],
                                      valor_nuevo=0, detalle=f"Lo apagó la regla «{r['nombre']}»: "
                                      f"{datos['valores']}", usuario="Reglas")
            else:
                datos["fallo"] = str(res["error"] or "sin detalle")[:300]
                fallos.append({"nombre": c["nombre"], "motivo": datos["fallo"]})
        campos["datos"] = json.dumps(datos, ensure_ascii=False)
        if previo and previo["tipo"] == "apagaria" and "fallo" in datos:
            db.actualizar_aviso_regla(previo["id"], {"datos": campos["datos"]})
            continue                        # sigue pendiente: el mismo aviso, no uno nuevo
        if previo:
            db.actualizar_aviso_regla(previo["id"], {
                **campos, "gasto_despues": None, "conv_despues": None, "ventas_despues": None,
                "ingresos_despues": None, "ventas_fiables": 0, "seguido_hasta": None})
        else:
            db.crear_aviso_regla({**campos, **{k: c[k] for k in (
                "adset_id", "nombre", "cuenta", "cuenta_id")}})
        nuevos[x["tipo"]] += 1
    return nuevos, apagados, fallos


def _seguir(ctx, abiertos, ventas_al_dia) -> None:
    """Actualiza qué pasó después de cada aviso. El resultado en dinero solo se da por bueno
    (`ventas_fiables`) si las ventas están al día y su campaña recibe ventas con ID: sin eso,
    parecería que la regla siempre acierta."""
    ahora, hoy = ctx.ahora, ctx.hoy
    for a in abiertos:
        creado, ids = db.a_fecha(a["creado"]), json.loads(a["ad_ids"])
        ultimo_dia = creado.date() + timedelta(days=DIAS_SEGUIMIENTO - 1)
        if hoy > ultimo_dia + timedelta(days=1):
            # La app estuvo apagada: la descarga ya no cubre todos los días.
            db.actualizar_aviso_regla(a["id"], {"estado": "incompleto"})
            continue
        if a["cuenta_id"] not in ctx.cuentas_ok or (a["ventas_fiables"] and not ventas_al_dia):
            continue        # se espera a tener los datos completos para no dañar los que hay
        fin = min(ahora, datetime.combine(ultimo_dia + timedelta(days=1), datetime.min.time()))
        dias = [(creado.date() + timedelta(days=i)).isoformat()
                for i in range((min(hoy, ultimo_dia) - creado.date()).days + 1)]

        def suma(campo):
            return sum(ctx.gasto.get(i, {}).get(d, {}).get(campo, 0.0) for i in ids for d in dias)
        conocidos = [ctx.por_id[i] for i in ids if i in ctx.por_id]
        moneda = (conocidos[0].get("cuenta_moneda") if conocidos else None) or "USD"
        desde, hasta = db.a_texto(creado), db.a_texto(fin)
        ventas = [v for i in ids for v in ctx.ventas_por_ad.get(i, ()) if desde < v["hora"] < hasta]
        fiables = ventas_al_dia and any(ctx.campana(x) in ctx.campanas_con_venta for x in conocidos)
        apagado = not any(map(es_activo, conocidos))
        db.actualizar_aviso_regla(a["id"], {
            "gasto_despues": max(0.0, suma("gasto") - a["gasto_dia"]) * a["tasa"],
            "conv_despues": max(0.0, suma("conv") - a["conv_dia"]),
            "ventas_despues": len(ventas),
            "ingresos_despues": sum(ctx.usd(v, moneda) for v in ventas),
            "ventas_fiables": int(fiables),
            "seguido_hasta": hasta,
            # Se conserva la primera hora: si lo vuelves a encender, se sabe que ya se había apagado.
            "apagado_en": a["apagado_en"] or (hasta if apagado else None),
            "estado": "cerrado" if apagado or hoy > ultimo_dia else "siguiendo"})


def veredicto(a: dict) -> str:
    """'siguiendo' | 'acierto' | 'error' | 'sin_gasto' | 'apagado' | 'sin_ids' | 'incompleto'."""
    if a["estado"] == "incompleto":
        return "incompleto"
    hasta = db.a_fecha(a["seguido_hasta"])
    if not hasta or hasta - db.a_fecha(a["creado"]) < timedelta(hours=HORAS_VEREDICTO):
        return "apagado" if a["apagado_en"] else "siguiendo"
    if not a["gasto_despues"] and not a["ventas_despues"]:
        return "sin_gasto"
    if not a["ventas_fiables"]:
        return "sin_ids"
    return "acierto" if a["ingresos_despues"] < a["gasto_despues"] else "error"


def apagados(avisos: list) -> list:
    """Los avisos cuyo conjunto se apagó, del más nuevo al más viejo, con `hora` y `quien`:
    'regla' | 'tu' | 'sin_dato' (antes de la v190 no siempre se guardaba)."""
    filas, a_mano = [], None
    for a in avisos:
        if a["tipo"] != "apagaria" or not a["apagado_en"]:
            continue
        quien = json.loads(a["datos"]).get("apagado_por")
        if not quien and a["apagado_en"] == a["creado"]:
            quien = "regla"
        if not quien:
            a_mano = db.apagados_a_mano() if a_mano is None else a_mano
            quien = "tu" if any(a["creado"] <= h <= a["apagado_en"]
                                for h in a_mano.get(a["adset_id"], ())) else "sin_dato"
        filas.append({**a, "hora": db.a_fecha(a["apagado_en"]), "quien": quien})
    return sorted(filas, key=lambda x: x["hora"], reverse=True)


def probar(regla: dict) -> dict:
    """Qué señalaría esta regla con los datos de la última revisión, sin guardarla ni
    consultar Facebook. {} si aún no hay datos en memoria."""
    if not _ULTIMOS:
        return {}
    d, res = _ULTIMOS, {"cuando": _ULTIMOS["ahora"], "cumplen": [], "total": 0}
    for c in d["conjuntos"]:
        if not _le_toca(regla, c):
            continue
        res["total"] += 1
        m = medir(c, regla["periodo"], d["ahora"].date())
        if cumple(regla, m):
            motivo = (c["excluido"] if c["excluido"] not in (None, "ya_avisados") else
                      "espera" if _en_espera(regla, c, d["ahora"]) else "")
            res["cumplen"].append({"nombre": c["nombre"], "valores": _valores(regla, m),
                                   "motivo": motivo, "ganancia": m["ganancia"]})
    res["cumplen"].sort(key=lambda x: (bool(x["motivo"]), x["ganancia"]))
    return res


# --------------------------------------------------------------------------- #
#  Revisión completa y tarea automática
# --------------------------------------------------------------------------- #
def revisar() -> dict:
    """Hace una revisión y guarda el resultado. Nunca lanza errores. {"en_curso": True} si
    ya había otra andando."""
    if not _REVISANDO.acquire(blocking=False):
        return {"en_curso": True}
    # Si esta revisión falla, se conservan los datos de la última completa.
    previa = ultima_revision()
    estado = {**{k: previa[k] for k in ("completa", "salud", "cuenta", "promedios", "dudas_conv")
                 if k in previa},
              "cuando": db.a_texto(db.ahora()), "error": "", "cuentas_sin_dato": []}
    try:
        _revisar(estado)
    except Exception as e:
        # Sin str(e): podría traer direcciones o datos privados.
        estado["error"] = f"La revisión falló ({type(e).__name__})."
    try:
        db.set_config("reglas_estado", json.dumps(estado, ensure_ascii=False))
        sin = estado["cuentas_sin_dato"]
        nota = "" if not sin else " · SIN DATO: " + "; ".join(
            f"{x['nombre']}: {x['motivo']}" for x in sin[:5])
        if len(sin) > 5:
            nota += f" y {len(sin) - 5} más"
        print(f"[reglas] {estado['error'] or json.dumps(estado.get('cuenta', {}))}{nota}", flush=True)
    except Exception:
        pass
    finally:
        _REVISANDO.release()
    # El resumen para FlujoChat (reglas, avisos y cifras) sale aparte: no frena la revisión.
    try:
        import flujochat_source
        threading.Thread(target=flujochat_source.enviar_resumen, args=(dict(estado),),
                         name="resumen-flujochat", daemon=True).start()
    except Exception:
        pass
    return estado


def _revisar(estado) -> None:
    import horarias
    ahora, aj, relevadas = db.ahora(), ajustes(), horarias.en_real()
    if not (fb.SDK_DISPONIBLE and fb._conexiones_efectivas()):
        estado["error"] = "No hay una conexión de Facebook activa."
        return
    if fb._freno_general_reciente():      # el límite de una sola cuenta no frena a las demás
        estado["error"] = "Facebook pidió ir más despacio: se revisa en la próxima vuelta."
        return
    f = foto.tomar()                      # una recién tomada: la misma que verán las pantallas
    descarga = _de_la_foto(f, ahora)
    estado["cuentas_sin_dato"] = [{"nombre": f["nombre"], "motivo": f["motivo"]}
                                  for f in descarga["fallos"]]
    if not descarga["frescas"]:
        estado["error"] = "Facebook no entregó el gasto de ninguna cuenta."
        return
    ctx = _Contexto(ahora, descarga)
    salud = salud_ventas(ctx.ventas, set(ctx.por_id), ctx.fuente, ahora, aj["cobertura_min"])
    _seguir(ctx, db.avisos_reglas("siguiendo"), not salud["bloqueos"])
    abiertos = db.avisos_reglas("siguiendo")
    # Con las reglas de cada hora funcionando de verdad, estas ya no señalan ni apagan.
    ev = evaluar(ctx, [] if relevadas else lista(), aj, salud, abiertos,
                 db.avisos_reglas(desde=ahora - timedelta(days=30)))
    nuevos, apagados, fallos = _guardar_avisos(ev["senalados"], abiertos, ahora,
                                               aj.get("apagar_auto") and not relevadas)
    _anotar(ctx, ev, f, con_acumulado=True)
    try:                                  # subir y duplicar los que venden: aparte del apagado
        import crecer
        estado["crecer"] = {} if relevadas else crecer.revisar(
            ctx, ev["conjuntos"], [x["c"]["adset_id"] for x in ev["senalados"]], salud, ahora)
    except Exception as e:
        estado["crecer"] = {"error": type(e).__name__}
        print(f"[crecer] la revisión falló ({type(e).__name__})", flush=True)

    montos = [m for m in (ctx.usd(v, (ctx.por_id.get(v["ad_id"]) or {}).get("cuenta_moneda"))
                          for v in ctx.ventas) if m > 0]
    gasto, conv = (sum(f[k] for c in ev["conjuntos"] for f in c["dias"].values())
                   for k in ("gasto", "conv"))
    cuentas = {c["cuenta_id"]: c["cuenta"] for c in ev["conjuntos"]}
    estado.update(
        completa=db.a_texto(ahora), salud=salud, cuenta=ev["cuenta"], nuevos=dict(nuevos),
        apagados=apagados, no_apagados=fallos,
        promedios={"venta": sum(montos) / len(montos) if len(montos) >= MIN_VENTAS else None,
                   "conversacion": gasto / conv if conv else None},
        dudas_conv=[{"nombre": cuentas.get(k) or k, "motivo": v} for k, v in ev["dudas_conv"].items()])


def _de_la_foto(f, ahora) -> dict:
    return foto.para_reglas(f, (ahora.date() - timedelta(days=DIAS_ATRAS)).isoformat(),
                            ahora.date().isoformat())


def _anotar(ctx, ev, f, con_acumulado=False) -> None:
    """Deja en _ULTIMOS las cifras de la foto `f`: las leen «Probar regla» y FlujoChat. Todo junto,
    para que nadie vea la mitad de una foto y la mitad de otra."""
    import flujochat_source
    try:                                  # solo para mostrarla: si falla, lo demás sigue
        ctx.desde = _desde_ultimo_cambio(ctx, con_acumulado)
    except Exception as e:
        ctx.desde = {}
        print(f"[reglas] no se pudo medir desde el último cambio ({type(e).__name__})", flush=True)
    for c in ev["conjuntos"]:
        c["desde_cambio"] = desde_cambio.sumar(ctx.desde.get(i) for i in c["ad_ids"])
    nuevo = {"ahora": ctx.ahora, "conjuntos": ev["conjuntos"], "totales": totales_por_dia(ctx, f),
             "foto": f, "gasto": None, "lista": None}
    for clave, armar in (("gasto", lambda: flujochat_source._gasto_anuncios(ctx, f)),
                         ("lista", lambda: flujochat_source._lista_anuncios(ctx))):
        try:
            nuevo[clave] = armar()
        except Exception as e:
            print(f"[flujochat] no se pudo armar: {clave} ({type(e).__name__})", flush=True)
    _ULTIMOS.update(nuevo)


def poner_al_dia(f) -> None:
    """Con cada foto nueva: vuelve a sacar las cifras de los conjuntos y las manda a FlujoChat. No
    revisa reglas ni cambia nada en Facebook."""
    import flujochat_source
    ahora, aj = db.ahora(), ajustes()
    ctx = _Contexto(ahora, _de_la_foto(f, ahora))
    salud = salud_ventas(ctx.ventas, set(ctx.por_id), ctx.fuente, ahora, aj["cobertura_min"])
    ev = evaluar(ctx, [], aj, salud, db.avisos_reglas("siguiendo"),
                 db.avisos_reglas(desde=ahora - timedelta(days=30)))
    _anotar(ctx, ev, f)
    flujochat_source.enviar_resumen(ultima_revision())
    try:                                  # cada 3 horas, después de mandar lo importante
        flujochat_source.actualizar_interaccion(ctx)
    except Exception as e:
        print(f"[flujochat] no se pudo leer la interacción ({type(e).__name__})", flush=True)


ACUMULADO_SEG = 50 * 60
_ACUMULADO = {"ts": 0.0, "datos": None}


def _desde_ultimo_cambio(ctx, nuevo=True) -> dict:
    """Ventas y gasto de cada anuncio desde su último cambio de presupuesto (desde_cambio.py). El
    acumulado de Facebook se vuelve a pedir en cada revisión, no con cada foto."""
    if nuevo or not _ACUMULADO["datos"] or time.time() - _ACUMULADO["ts"] > ACUMULADO_SEG:
        _ACUMULADO.update(ts=time.time(), datos=fb.descargar_gasto_lifetime())
    acumulado = _ACUMULADO["datos"]
    cuentas = {str(act) for _con, act in acumulado["partes"]}
    return desde_cambio.calcular(
        ctx.anuncios, fb.unir_partes(acumulado["partes"], dict),
        {i: {d: f.get("gasto") for d, f in dias.items()} for i, dias in ctx.gasto.items()},
        (ctx.hoy - timedelta(days=DIAS_ATRAS)).isoformat(),
        lambda a: str(a.get("cuenta_id") or "") not in cuentas,
        lambda a: str(a.get("cuenta_id") or "") not in ctx.cuentas_ok,
        ctx.tasa, lambda por_moneda, moneda: sum(
            ctx.usd({"moneda": m, "valor": v}, moneda) for m, v in por_moneda.items()),
        ctx.ahora, ctx.fuente, completar=True)


def totales_por_dia(ctx, f) -> dict:
    """{día: {gasto, conv, ventas, ingresos}} en US$ de TODO lo que gastó en la foto `f` y de TODAS
    las ventas, tengan anuncio conocido o no: lo mismo que suma el cuadro del Dashboard."""
    n_dias = (ctx.hoy - datetime.fromisoformat(f["desde"]).date()).days
    dias = {(ctx.hoy - timedelta(days=n)).isoformat():
            {"gasto": 0.0, "conv": 0.0, "ventas": 0, "ingresos": 0.0} for n in range(n_dias + 1)}
    for d, t in foto.totales(f).items():
        if d in dias:
            dias[d].update(t)
    for v in ctx.ventas:
        a = ctx.por_id.get(v["ad_id"])
        if v["hora"][:10] in dias:
            dias[v["hora"][:10]]["ventas"] += 1
            dias[v["hora"][:10]]["ingresos"] += ctx.usd(v, a and (a.get("cuenta_moneda") or "USD"))
    return dias


def _bucle() -> None:
    # Espera para no competir con la primera carga del Dashboard y dar tiempo a que se lean
    # las ventas.
    espera = 180
    while not _PARAR.wait(espera):
        try:
            aj = ajustes()
            if aj["activa"]:
                revisar()
            espera = max(15, int(aj["cada"])) * 60
        except Exception as e:              # un tropiezo no puede dejar las reglas sin revisar
            print(f"[reglas] la vuelta falló ({type(e).__name__})", flush=True)
            espera = 300


def iniciar() -> None:
    global _HILO
    if not (_HILO and _HILO.is_alive()):
        _PARAR.clear()
        _HILO = threading.Thread(target=_bucle, name="reglas", daemon=True)
        _HILO.start()
