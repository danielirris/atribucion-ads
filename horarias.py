"""
horarias.py
Reglas automáticas de Facebook: corren CADA HORA EN PUNTO (hora de config.APP_TZ, Bogotá) sobre
los conjuntos de las cuentas y los productos elegidos en la página Reglas.

Orden de cada corrida: leer → 2 (rescate) → 4B (freno) → 1 → 3 → 4 (escalar) → avisos.
Si un conjunto cumple para apagarse y para escalar, gana apagar.

Seguridad:
  - Empieza en SIMULACIÓN: decide y anota lo que habría hecho, sin tocar Facebook.
  - REGLA DE ORO: desde las 12:00 no se sube ningún presupuesto ni se crean copias. Se mira el
    reloj justo antes de cada subida y de cada copia (también dentro de `_Facebook`).
  - Si una corrida falla, no corre a su hora o no puede leer Facebook o FlujoChat, se bloquea el
    escalado hasta que una corrida completa salga bien.
  - Ninguna regla actúa sin los datos que usa: sin ventas leídas, todos parecerían tener 0.
  - Cada acción se anota ANTES de hacerla: si el proceso se corta, no se repite.
Los montos van en US$; `tasa` los pasa a la moneda de la cuenta. Los avisos de Telegram los
manda FlujoChat (flujochat_source.enviar_reglas).
"""
import json
import re
import threading
import uuid
from collections import defaultdict
from datetime import datetime, timedelta

import db
import facebook_api as fb
import flujochat_source
import foto
import numeros
import reglas

REGLAS = ("1", "2", "3", "4", "4B")
DEFECTO = {
    "pausadas": False, "simulacion": True, "cuentas": [], "productos": [],
    "desde_hora": 7,               # primera corrida de cada día; 0 = las 24 horas
    "encendidas": {r: True for r in REGLAS},
    "margen": 1.0, "costo": 0.90, "roas_vivir": 1.5,                   # regla 1
    "sin_venta": 2.30, "sin_venta_ayer": 5.0,                          # regla 3
    "roas_escalar": 1.5, "escalones": [5, 10, 50, 100], "tope": 50,    # regla 4
    "copias": 4, "presupuesto_copia": 10.0,
    "freno": 3.0,                                                      # regla 4B
    "alerta": 400.0,                                                   # aviso de gasto total
}
NOMBRES = {"1": "Filtro por costo de conversación", "2": "Rescate", "3": "Tope de gasto sin venta",
           "4": "Escalar lo que vende", "4B": "Freno del escalado"}
HORA_LIMITE = 12               # Regla de oro. No es un ajuste: no se puede cambiar en pantalla
MIN_TARDE = 10                 # minutos después de la hora que aún cuentan como "a su hora"
VENTAS_FRESCAS_MIN = 12
LISTA_FRESCA_MIN = 10
CADA_ALERTA = 100              # US$ entre un aviso de gasto y el siguiente
TOLERANCIA = 0.03              # 5 US$ en pesos pueden ser 4,95
EPS = 1e-6

_PROCESO = uuid.uuid4().hex    # para reconocer una corrida que quedó cortada al reiniciar
_CORRIENDO = threading.Lock()
_HILO, _PARAR = None, threading.Event()


# --------------------------------------------------------------------------- #
#  Ajustes
# --------------------------------------------------------------------------- #
def ajustes() -> dict:
    try:
        v = json.loads(db.get_config("hr_ajustes") or "{}")
    except ValueError:
        v = {}
    aj = {**json.loads(json.dumps(DEFECTO)), **{k: x for k, x in v.items() if k in DEFECTO}}
    aj["encendidas"] = {r: bool(aj["encendidas"].get(r, True)) for r in REGLAS}
    return aj


def problemas(aj: dict) -> list:
    """Por qué unos ajustes no se pueden guardar. [] si están bien."""
    try:
        malos = [n for k, n in (("margen", "el margen"), ("costo", "el costo por conversación"),
                                ("roas_vivir", "el ROAS mínimo de la regla 1"),
                                ("sin_venta", "el tope sin venta"),
                                ("sin_venta_ayer", "el tope si vendió ayer"),
                                ("roas_escalar", "el ROAS mínimo de la regla 4"),
                                ("presupuesto_copia", "el presupuesto de cada copia"),
                                ("freno", "el gasto del freno"), ("alerta", "la alerta de gasto"))
                 if not 0 < float(aj[k]) <= 100000]
        malos = [f"Revisa {n}: debe ser mayor que 0." for n in malos]
        esc = [float(x) for x in aj["escalones"]]
        if len(esc) < 2 or esc != sorted(set(esc)) or esc[0] <= 0:
            malos.append("Los escalones van de menor a mayor, sin repetir. Por ejemplo: 5, 10, 50, 100.")
        elif float(aj["tope"]) not in esc:
            malos.append("El tope debe ser uno de los escalones.")
        if not 0 <= int(aj["copias"]) <= 10:
            malos.append("La cantidad de copias va de 0 a 10.")
        if int(aj["desde_hora"]) not in range(24):
            malos.append("La hora de empezar va de 0 a 23.")
        return malos
    except (KeyError, TypeError, ValueError):
        return ["Hay un número que no se entiende."]


def corre(aj: dict) -> bool:
    return not aj["pausadas"] and bool(aj["cuentas"]) and bool(aj["productos"])


def en_real(aj=None) -> bool:
    """Si estas reglas ya mandan de verdad: las anteriores dejan de actuar."""
    aj = aj or ajustes()
    return corre(aj) and not aj["simulacion"]


def guardar(**cambios) -> list:
    """Guarda ajustes. Devuelve los problemas; si hay alguno, no guarda nada."""
    antes = ajustes()
    nuevo = {**antes, **{k: v for k, v in cambios.items() if k in DEFECTO}}
    malos = problemas(nuevo)
    if malos:
        return malos
    if corre(nuevo) and not corre(antes):          # las horas en que no debían correr no son fallas
        db.set_config("hr_desde", db.a_texto(db.ahora()))
        quitar_bloqueo()
    elif nuevo["desde_hora"] != antes["desde_hora"]:
        db.set_config("hr_desde", db.a_texto(db.ahora()))
    db.set_config("hr_ajustes", json.dumps(nuevo, ensure_ascii=False))
    if en_real(nuevo) and not en_real(antes):
        import crecer
        reglas.guardar_ajustes(apagar_auto=False)
        crecer.guardar_automatico(False)
    return []


# --------------------------------------------------------------------------- #
#  Palabras
# --------------------------------------------------------------------------- #
def _n(v, dec=2) -> str:
    return reglas._num(float(v), dec)


def usd(v) -> str:
    v = float(v)
    return f"{_n(v, 0) if abs(v - round(v)) < 0.005 else _n(v)} USD"


def hora_txt(h: datetime) -> str:
    return f"{h.hour % 12 or 12}:{h.minute:02d} {'AM' if h.hour < 12 else 'PM'}"


def _plural(n, uno, varios) -> str:
    return f"{n} {uno if n == 1 else varios}"


def fin_numero(numero) -> str:
    n = fb.solo_digitos(numero)
    return f"****{n[-4:]}" if n else "sin número"


def limpio(texto) -> str:
    """Un error de Facebook, sin claves ni direcciones."""
    t = re.sub(r"https?://\S+", "", str(texto or ""))
    t = re.sub(r"(?i)(access_token|appsecret_proof|token)\s*[=:]\s*\S+", "", t)
    return re.sub(r"\b[A-Za-z0-9_\-|]{30,}\b", "", t).strip()[:300]


def roas(c) -> float:
    return c["ingresos"] / c["gasto"] if c["gasto"] > 0 else 0.0


def costo_conv(c) -> float:
    return c["gasto"] / c["conv"] if c["conv"] > 0 else c["gasto"]


def cifras(c) -> str:
    return " · ".join([
        f"gastó {_n(c['gasto'])}", f"{_n(costo_conv(c))} por conversación",
        _plural(c["ventas"], "venta", "ventas"), *([f"ROAS {_n(roas(c), 1)}"] if c["ventas"] else []),
        "vendió ayer" if c["ventas_ayer"] else "no vendió ayer"])


# --------------------------------------------------------------------------- #
#  Las reglas (sin tocar nada)
# --------------------------------------------------------------------------- #
def cumple_1(c, aj) -> bool:
    return (c["gasto"] >= aj["margen"] - EPS and costo_conv(c) >= aj["costo"] - EPS
            and (c["ventas"] == 0 or roas(c) <= aj["roas_vivir"] + EPS) and not c["ventas_ayer"])


def cumple_3(c, aj) -> bool:
    tope = aj["sin_venta_ayer"] if c["ventas_ayer"] else aj["sin_venta"]
    return c["ventas"] == 0 and c["gasto"] > tope + EPS


def cumple_4(c, aj) -> bool:
    return c["ventas"] >= 1 and roas(c) > aj["roas_escalar"] + EPS


def siguiente_escalon(actual, aj):
    """El escalón que sigue, o None si ya está en el tope."""
    return next((float(e) for e in aj["escalones"]
                 if e <= aj["tope"] and e > actual * (1 + TOLERANCIA)), None)


def antes_del_limite(ahora=None) -> bool:
    """Regla de oro. Medio minuto de margen: el cambio tarda en llegar a Facebook."""
    ahora = ahora or db.ahora()
    return ahora < ahora.replace(hour=HORA_LIMITE, minute=0, second=0, microsecond=0) - timedelta(seconds=30)


# --------------------------------------------------------------------------- #
#  Registro
# --------------------------------------------------------------------------- #
def acciones(dia_desde: str, dia_hasta: str, simulacion=None) -> list:
    cond, args = "", [dia_desde, dia_hasta]
    if simulacion is not None:
        cond, args = " AND simulacion = ?", args + [int(simulacion)]
    return db.filas(f"SELECT * FROM hr_acciones WHERE dia >= ? AND dia <= ?{cond} ORDER BY id", args)


def corrida(hora: datetime):
    return next(iter(db.filas("SELECT * FROM hr_corridas WHERE hora = ?", [db.a_texto(hora)])), None)


def ultima_corrida():
    """La última que se ejecutó (no las perdidas)."""
    return next(iter(db.filas("SELECT * FROM hr_corridas WHERE estado <> 'perdida' "
                              "ORDER BY hora DESC LIMIT 1")), None)


def copias_del_dia(dia: str, simulacion) -> list:
    return db.filas("SELECT * FROM hr_copias WHERE dia = ? AND simulacion = ? ORDER BY id",
                    [dia, int(simulacion)])


def _memoria(dia: str, sim: bool) -> dict:
    """Lo que las reglas ya hicieron hoy con cada conjunto."""
    m = defaultdict(lambda: {"estado": "", "ventas_apagado": 0, "rescates": 0, "a_mano": False,
                             "subidas": [], "ventas_freno": None, "presupuesto": None})
    for a in acciones(dia, dia, sim):
        x = m[a["adset_id"]]
        if a["estado"] != "ok":
            continue
        if a["accion"] in ("apagar", "rescatar", "a_mano"):
            x["estado"] = a["accion"]
        if a["accion"] == "apagar":
            x["ventas_apagado"], x["regla"], x["apagado_en"] = a["ventas"], a["regla"], a["creado"]
        elif a["accion"] == "rescatar":
            x["rescates"] += 1
        elif a["accion"] == "a_mano":
            x["a_mano"] = True
        elif a["accion"] == "subir":
            x["subidas"].append(a)
            x["presupuesto"] = a["despues"]
        elif a["accion"] == "bajar":
            x["subidas"] = []
            x["ventas_freno"], x["presupuesto"] = a["ventas"], a["despues"]
    return m


def _anotar(c, hora, sim, regla, accion, motivo, antes=None, despues=None):
    """Reserva la acción antes de hacerla. None si ya se hizo en esta corrida."""
    campos = {"hora": db.a_texto(hora), "creado": db.a_texto(db.ahora()), "dia": hora.date().isoformat(),
              "simulacion": int(sim), "regla": regla, "accion": accion, "adset_id": c["id"],
              "nombre": c["nombre"], "cuenta": c["cuenta"], "cuenta_id": c["cuenta_id"],
              "conexion_id": c["conexion_id"], "producto": c["producto"],
              "numero": fb.solo_digitos(c["numero"])[-4:], "gasto": round(c["gasto"], 4), "conv": c["conv"],
              "ventas": c["ventas"], "ingresos": round(c["ingresos"], 4), "antes": antes,
              "despues": despues, "motivo": motivo, "estado": "haciendo", "detalle": ""}
    clave = [campos["hora"], c["id"], accion, int(sim)]
    ya = db.filas("SELECT id, estado FROM hr_acciones WHERE hora = ? AND adset_id = ? AND accion = ? "
                  "AND simulacion = ?", clave)
    if ya and ya[0]["estado"] == "ok":
        return None
    if ya:
        db.ejecutar(f"UPDATE hr_acciones SET {', '.join(f'{k} = ?' for k in campos)} WHERE id = ?",
                    [*campos.values(), ya[0]["id"]])
        return ya[0]["id"]
    return db.ejecutar(f"INSERT INTO hr_acciones ({', '.join(campos)}) VALUES "
                       f"({', '.join('?' * len(campos))})", list(campos.values()))[1]


def _cerrar(accion_id, estado, detalle="") -> None:
    db.ejecutar("UPDATE hr_acciones SET estado = ?, detalle = ? WHERE id = ?",
                [estado, detalle, accion_id])


# --------------------------------------------------------------------------- #
#  Bloqueo del escalado y avisos
# --------------------------------------------------------------------------- #
def bloqueo() -> dict:
    """{"motivo", "desde"} si el escalado está bloqueado; {} si no."""
    try:
        return json.loads(db.get_config("hr_bloqueo") or "{}")
    except ValueError:
        return {}


def poner_bloqueo(motivo: str) -> bool:
    """True si acaba de bloquearse."""
    antes = bloqueo()
    db.set_config("hr_bloqueo", json.dumps(
        {"motivo": motivo, "desde": antes.get("desde") or db.a_texto(db.ahora())}, ensure_ascii=False))
    return not antes


def quitar_bloqueo() -> None:
    db.set_config("hr_bloqueo", "")


def avisar(clave: str, texto: str) -> None:
    """Deja un aviso para Telegram. La misma `clave` no se avisa dos veces."""
    db.ejecutar("INSERT OR IGNORE INTO hr_avisos (clave, texto, creado) VALUES (?, ?, ?)",
                [clave, texto[:3900], db.a_texto(db.ahora())])


def proxima(aj=None, ahora=None):
    """Cuándo le toca a la próxima corrida; None si las reglas no corren."""
    aj, ahora = aj or ajustes(), ahora or db.ahora()
    if not corre(aj):
        return None
    en_punto = ahora.replace(minute=0, second=0, microsecond=0)
    desde = db.a_fecha(db.get_config("hr_desde")) or ahora
    if en_punto > desde and en_punto.hour >= aj["desde_hora"] and not corrida(en_punto):
        return en_punto
    sigue = en_punto + timedelta(hours=1)
    return sigue.replace(hour=max(sigue.hour, aj["desde_hora"]))


def enviar() -> None:
    """Manda a FlujoChat los avisos pendientes y la hora de la próxima corrida (con ella vigila
    que las reglas sigan corriendo). Lo que no se entregue se intenta en la siguiente vuelta."""
    pendientes = db.filas("SELECT clave, texto, creado FROM hr_avisos WHERE enviado IS NULL AND creado > ? "
                          "ORDER BY creado, rowid LIMIT 20",
                          [db.a_texto(db.ahora() - timedelta(hours=6))])
    cuando = flujochat_source._iso(proxima())
    if not pendientes and db.get_config("hr_proxima_enviada", "") == (cuando or "no"):
        return
    if flujochat_source.enviar_reglas({"version": 1, "proxima": cuando, "mensajes": [
            {"clave": p["clave"][:120], "texto": p["texto"]} for p in pendientes]}):
        for p in pendientes:
            db.ejecutar("UPDATE hr_avisos SET enviado = ? WHERE clave = ?",
                        [db.a_texto(db.ahora()), p["clave"]])
        db.set_config("hr_proxima_enviada", cuando or "no")


# --------------------------------------------------------------------------- #
#  Leer los datos
# --------------------------------------------------------------------------- #
def _leer_ventas(ahora) -> str:
    """Trae las ventas de FlujoChat. Devuelve el problema, o ""."""
    fb.sincronizar_ventas_ahora()
    for _ in range(30):                      # ya había otra lectura andando
        if not fb.sync_ventas_en_curso():
            break
        fb._dormir(1)
    lec = db.lectura_ventas(flujochat_source.HOJA)
    ok = db.a_fecha(lec["ultimo_ok"])
    if ok and ahora - ok <= timedelta(minutes=VENTAS_FRESCAS_MIN) and not lec["motivo"]:
        return ""
    return "No se pudieron leer las ventas de FlujoChat" + (
        f" ({limpio(lec['motivo'])})" if lec["motivo"] else "")


# De dónde salió el número: con estos no se crean copias solas (numeros.py).
SIN_COPIA = {"pagina": "Su número sale de la página y no está comprobado: duplícalo a mano.",
             "pedido": "Facebook no deja comprobar su número: duplícalo a mano."}


def leer_datos(aj: dict, ahora: datetime) -> dict:
    """{"conjuntos", "fallos": [texto], "ventas_ok", "sin_revisar": [{"nombre", "motivo"}],
    "gasto_cuentas", "gasto_productos", "activos": {producto: [adset_id]}, "sin_anuncio"}"""
    fallos, sin_revisar = [], []
    ultima = db.a_fecha(db.get_config("ultima_actualizacion"))
    if not ultima or ahora - ultima > timedelta(minutes=LISTA_FRESCA_MIN):
        fb.cargar_todo()
        ultima = db.a_fecha(db.get_config("ultima_actualizacion"))
        if not ultima or ahora - ultima > timedelta(minutes=90):
            fallos.append("Facebook no entregó la lista de anuncios")
    problema = _leer_ventas(ahora)
    if problema:
        fallos.append(problema)

    numeros.actualizar_seguro()              # con los chats de ahora; Facebook, solo si venció
    hoy, ayer = ahora.date().isoformat(), (ahora.date() - timedelta(days=1)).isoformat()
    elegidas = set(map(str, aj["cuentas"]))
    # Una foto recién tomada: con estos mismos números quedan todas las pantallas. Una cuenta que no
    # respondió trae los de antes, y con esos no se decide.
    descarga = foto.para_reglas(foto.tomar(), ayer, hoy)
    if elegidas - descarga["frescas"]:       # un tropiezo se intenta otra vez
        fb._dormir(5)
        descarga = foto.para_reglas(foto.tomar(max_edad=0), ayer, hoy)
    leidas = descarga["frescas"]
    ctx = reglas._Contexto(ahora, descarga)
    nombres = {str(a.get("cuenta_id")): a.get("cuenta_nombre") for a in ctx.anuncios}
    motivos = {str(f["act"]): f["motivo"] for f in descarga["fallos"] if f["act"]}
    general = next((f["motivo"] for f in descarga["fallos"] if not f["act"]), "")
    for act in sorted(elegidas - leidas):
        causa = motivos.get(act) or general or "no respondió"
        fallos.append(f"Facebook no entregó el gasto de {nombres.get(act) or act}: {causa}")

    # Solo las que FlujoChat aprobó. Las demás fuentes no cuentan para estas reglas.
    manana = datetime.combine(ahora.date() + timedelta(days=1), datetime.min.time())
    ventas = defaultdict(lambda: {hoy: [], ayer: []})
    sin_anuncio = 0
    for v in db.ventas_detalle(manana - timedelta(days=2), manana, "todas"):
        if v["fuente"] != flujochat_source.HOJA or v["hora"][:10] not in (hoy, ayer):
            continue
        if v["ad_id"] in ctx.por_id:
            ventas[v["ad_id"]][v["hora"][:10]].append(v)
        elif v["hora"][:10] == hoy:
            sin_anuncio += 1

    def dato(i, dia, campo):
        return float((ctx.gasto.get(i, {}).get(dia) or {}).get(campo) or 0)
    por_conjunto = defaultdict(list)
    for a in ctx.anuncios:
        if a.get("adset_id"):
            por_conjunto[str(a["adset_id"])].append(a)
    productos, no_tocar = set(aj["productos"]), reglas.no_tocar()
    conjuntos, activos = [], defaultdict(list)
    gasto_cuentas, gasto_productos, preguntar = defaultdict(float), defaultdict(float), False
    for ident, ads in por_conjunto.items():
        a, ids = ads[0], [str(x["ad_id"]) for x in ads]
        cuenta, moneda = str(a.get("cuenta_id") or ""), a.get("cuenta_moneda") or "USD"
        activo = any(map(reglas.es_activo, ads))
        nativo = sum(dato(i, hoy, "gasto") for i in ids)
        del_dia = {d: [v for i in ids if i in ventas for v in ventas[i][d]] for d in (hoy, ayer)}
        if not (activo or nativo or del_dia[hoy]):
            continue
        numero = next((x["whatsapp"] for x in ads if x.get("whatsapp")), "")
        alerta = a.get("wa_alerta") or ""
        producto = flujochat_source.producto_de_numero(numero) if numero not in ("", "no") else ""
        preguntar = preguntar or producto is None
        tasa = ctx.tasa(moneda)
        gasto_cuentas[a.get("cuenta_nombre") or cuenta] += nativo * tasa
        gasto_productos[producto or "Sin producto"] += nativo * tasa
        if activo and producto:
            activos[producto].append(ident)
        if cuenta not in elegidas or (producto and producto not in productos):
            continue
        nombre = a.get("adset_nombre") or a.get("nombre") or ident
        motivo = ("Excluido de las reglas" if ident in no_tocar else
                  alerta if alerta else
                  "No manda a WhatsApp" if numero == "no" else
                  f"Número sin confirmar: {a.get('wa_motivo') or 'Facebook no lo entrega'}" if not numero else
                  "Facebook no entregó su gasto" if cuenta not in leidas else
                  "No se pudo preguntar de qué producto es" if producto is None else
                  "Su número no es de un producto de FlujoChat" if not producto else "")
        # Sin gasto leído el rescate sí puede funcionar: solo necesita la venta.
        if motivo and not (cuenta not in leidas and producto and ident not in no_tocar and not alerta):
            if activo:
                sin_revisar.append({"id": ident, "nombre": nombre, "motivo": motivo})
            continue
        if motivo and activo:
            sin_revisar.append({"id": ident, "nombre": nombre, "motivo": motivo})
        abierto = db.periodo_abierto(ids[0])
        conjuntos.append({
            "id": ident, "nombre": nombre, "cuenta": a.get("cuenta_nombre") or "", "cuenta_id": cuenta,
            "conexion_id": a.get("conexion_id"), "moneda": moneda, "tasa": tasa or 1.0,
            "producto": producto, "numero": numero, "activo": activo,
            "sin_copia": SIN_COPIA.get(a.get("wa_fuente") or "", ""), "leido": cuenta in leidas,
            "ads": ids, "campana_id": a.get("campaign_id"), "cbo": a.get("budget_nivel") == "campaign",
            "gasto": nativo * tasa, "conv": sum(dato(i, hoy, "conv") for i in ids),
            "ventas": len(del_dia[hoy]), "ingresos": sum(ctx.usd(v, moneda) for v in del_dia[hoy]),
            "ventas_ayer": len(del_dia[ayer]),
            "presupuesto": float(abierto["presupuesto"]) * tasa if abierto else 0.0})
    if preguntar:
        fallos.append("FlujoChat no dijo de qué producto es cada número")
    return {"conjuntos": conjuntos, "fallos": fallos, "ventas_ok": not problema,
            "sin_revisar": sin_revisar, "gasto_cuentas": dict(gasto_cuentas),
            "gasto_productos": dict(gasto_productos), "activos": dict(activos),
            "sin_anuncio": sin_anuncio}


# --------------------------------------------------------------------------- #
#  Las manos: Facebook de verdad o simulación
# --------------------------------------------------------------------------- #
def _otra_vez(fn) -> dict:
    """Si Facebook falla, se intenta una vez más. {"ok", "error", ...}"""
    r = {"ok": False, "error": ""}
    for i in range(2):
        try:
            r = fn()
        except Exception as e:
            r = {"ok": False, "error": f"error inesperado ({type(e).__name__})"}
        if r.get("ok") or r.get("eliminado") or r.get("final"):
            break
        if not i:
            fb._dormir(2)
    return r


class _Simulado:
    """Contesta que todo salió bien, con el presupuesto que tendría."""
    def leer(self, c):
        return {"ok": True, "activo": c["activo"], "presupuesto": c["presupuesto"]}

    def estado(self, c, encender):
        return {"ok": True}

    def presupuesto(self, c, antes, despues):
        return {"ok": True}

    def copia(self, fila, c, aj):
        return {"estado": "lista", "id": None}


class _Facebook:
    def leer(self, c):
        r = _otra_vez(lambda: fb.leer_conjunto(c["id"], c["conexion_id"], c["moneda"]))
        if r["ok"] and r["presupuesto"] is not None:
            r["presupuesto"] *= c["tasa"]
        return r

    def estado(self, c, encender):
        r = _otra_vez(lambda: fb.cambiar_estado(c["id"], "adset", encender, c["conexion_id"]))
        if r["ok"]:
            try:
                estados = fb.leer_estados(c["id"], "adset", c["conexion_id"])
                db.set_estados(estados) if estados else db.set_estado_ads(c["ads"], encender)
                db.registrar_bitacora("estado", nombre=c["nombre"][:120], obj_id=c["id"], nivel="adset",
                                      cuenta=c["cuenta"], valor_nuevo=int(encender),
                                      detalle="activado" if encender else "pausado", usuario="Reglas")
            except Exception as e:               # en Facebook ya quedó hecho
                print(f"[horarias] hecho, pero no se pudo anotar ({type(e).__name__})", flush=True)
        return r

    def presupuesto(self, c, antes, despues):
        if despues > antes and not antes_del_limite():
            return {"ok": False, "final": True, "error": "Ya son las 12:00: no se sube."}
        nativo = despues / c["tasa"]
        r = _otra_vez(lambda: fb.actualizar_presupuesto(c["id"], "adset", nativo, c["conexion_id"],
                                                        c["moneda"]))
        if r["ok"]:
            try:
                import desde_cambio
                desde_cambio.guardar_acumulado_aparte(
                    {i: db.cambiar_periodo(i, nativo) for i in c["ads"]})
                db.registrar_bitacora("presupuesto", nombre=c["nombre"][:120], obj_id=c["id"],
                                      nivel="adset", cuenta=c["cuenta"], valor_anterior=antes / c["tasa"],
                                      valor_nuevo=nativo, usuario="Reglas",
                                      detalle="Regla 4" if despues > antes else "Regla 4B")
            except Exception as e:
                print(f"[horarias] hecho, pero no se pudo anotar ({type(e).__name__})", flush=True)
        return r

    def copia(self, fila, c, aj):
        def anotar_id(nuevo):
            db.ejecutar("UPDATE hr_copias SET adset_id = ? WHERE id = ?", [str(nuevo), fila["id"]])
            db.anotar_origen(nuevo, c["id"], "Regla 4")
            fila["adset_id"] = str(nuevo)

        def una():
            r = fb.copia_exacta(c["id"], fila["nombre"], aj["presupuesto_copia"] / c["tasa"],
                                c["conexion_id"], c["cuenta_id"], c["cuenta"], c["moneda"],
                                fila["adset_id"], antes_del_limite, anotar_id)
            return {**r, "ok": r["estado"] == "lista", "final": r["estado"] in ("mala", "limite", "tarde")}
        r = _otra_vez(una)
        return r if "estado" in r else {"estado": "error", "motivo": r["error"]}


# --------------------------------------------------------------------------- #
#  Una corrida
# --------------------------------------------------------------------------- #
def nombre_copia(nombre: str, n: int, dia) -> str:
    """"[nombre original] · copia N · dd/mm". Copiar una copia no acumula sufijos."""
    base = re.sub(r"\s*(·\s*copia\s*\d+\s*·\s*\d\d/\d\d|\[\d+\])\s*$", "", nombre or "").strip()
    return f"{(base or 'Conjunto')[:360]} · copia {n} · {dia:%d/%m}"


class _Corrida:
    def __init__(self, hora, aj, tarde):
        self.hora, self.aj, self.tarde, self.sim = hora, aj, tarde, bool(aj["simulacion"])
        self.dia = hora.date().isoformat()
        self.manos = _Simulado() if self.sim else _Facebook()
        self.hechos = defaultdict(list)          # accion → [texto]
        self.errores, self.tocados = [], set()
        self.datos, self.escalar, self.motivo_bloqueo = None, False, ""
        self.copias_pendientes = 0

    # ---- ayudas ----
    def quien(self, c):
        return f"{c['nombre']} · {c['producto']} · {fin_numero(c['numero'])}"

    def hacer(self, c, regla, accion, motivo, fn, antes=None, despues=None):
        """Anota, hace y cierra. True si quedó hecho."""
        fila = _anotar(c, self.hora, self.sim, regla, accion, motivo, antes, despues)
        if fila is None:
            self.tocados.add(c["id"])
            return False
        r = fn()
        if r["ok"]:
            _cerrar(fila, "ok")
            self.tocados.add(c["id"])
            return True
        detalle = limpio(r.get("error")) or "Facebook no lo aceptó"
        _cerrar(fila, "error", detalle)
        c["fallo"] = True
        que = {"apagar": "apagar", "rescatar": "encender", "subir": "subir", "bajar": "bajar"}[accion]
        self.errores.append(f"No se pudo {que} {self.quien(c)}: {detalle}")
        return False

    def activos(self):
        return [c for c in self.datos["conjuntos"] if c["activo"]]

    def prendida(self, regla):
        return self.aj["encendidas"][regla]

    # ---- pasos ----
    def preparar(self):
        """Aplica lo que ya pasó hoy a los conjuntos leídos."""
        self.reconciliar()
        self.memoria = _memoria(self.dia, self.sim)
        a_mano = {} if self.sim else db.apagados_a_mano()
        for c in self.datos["conjuntos"]:
            m = self.memoria[c["id"]]
            if self.sim:                       # en Facebook sigue encendido: se recuerda aparte
                c["activo"] = c["activo"] and m["estado"] != "apagar"
                c["presupuesto"] = m["presupuesto"] or c["presupuesto"]
                continue
            if m["estado"] == "apagar" and c["activo"]:      # el estado final tarda en llegar a la lista
                r = self.manos.leer(c)
                c["activo"] = r["activo"] if r["ok"] else c["activo"]
            if m["estado"] == "apagar" and (
                    c["activo"] or any(h >= m["apagado_en"] for h in a_mano.get(c["id"], ()))):
                # Lo encendiste tú (o lo volviste a apagar): desde aquí mandas tú.
                fila = _anotar(c, self.hora, False, "", "a_mano", "Lo cambiaste a mano después de la regla")
                if fila:
                    _cerrar(fila, "ok")
                m["estado"], m["a_mano"] = "a_mano", True

    def reconciliar(self):
        """Acciones que quedaron a la mitad por un corte: se mira en Facebook si se hicieron."""
        for a in acciones(self.dia, self.dia, self.sim):
            if a["estado"] != "haciendo":
                continue
            c = next((x for x in self.datos["conjuntos"] if x["id"] == a["adset_id"]), None)
            r = self.manos.leer(c) if c else {"ok": False}
            hecho = r["ok"] and {
                "apagar": lambda: not r["activo"], "rescatar": lambda: r["activo"]}.get(
                a["accion"], lambda: r["presupuesto"] is not None
                and abs(r["presupuesto"] - a["despues"]) <= a["despues"] * TOLERANCIA)()
            _cerrar(a["id"], "ok" if hecho else "error", "Se cortó a la mitad"
                    + ("; en Facebook sí quedó hecho" if hecho else ""))

    def rescatar(self):                                                        # Regla 2
        if not (self.prendida("2") and self.datos["ventas_ok"]):
            return
        for c in self.datos["conjuntos"]:
            m = self.memoria[c["id"]]
            if m["estado"] != "apagar" or m["rescates"] or c["ventas"] <= m["ventas_apagado"]:
                continue
            if not self.sim:
                r = self.manos.leer(c)
                if r["ok"] and r["activo"]:
                    continue
            if self.hacer(c, "2", "rescatar", f"Vendió después de apagarse (regla {m['regla']}) · {cifras(c)}",
                          lambda: self.manos.estado(c, True)):
                c["activo"] = c["rescatado"] = True
                m["estado"] = "rescatar"
                self.hechos["rescatar"].append(f"{self.quien(c)} · {_plural(c['ventas'], 'venta', 'ventas')} hoy")

    def frenar(self):                                                          # Regla 4B
        if not (self.prendida("4B") and self.datos["ventas_ok"]):
            return
        for c in self.activos():
            m = self.memoria[c["id"]]
            # La segunda corrida después de subir. Si esa no pudo leer, la siguiente que pueda.
            vistas = [s for s in m["subidas"] if not s["revisada"] and c["leido"]
                      and self.hora - db.a_fecha(s["hora"]) >= timedelta(hours=2)]
            for s in vistas:
                db.ejecutar("UPDATE hr_acciones SET revisada = 1 WHERE id = ?", [s["id"]])
                desde = c["gasto"] - s["gasto"]
                if desde < self.aj["freno"] - EPS or c["ventas"] > s["ventas"]:
                    continue
                r = self.manos.leer(c)
                actual = r.get("presupuesto") if r["ok"] else None
                ultimo = m["subidas"][-1]["despues"]
                if actual is not None and abs(actual - ultimo) > ultimo * TOLERANCIA:
                    break                       # lo cambiaste tú después: manda tu presupuesto
                if self.hacer(c, "4B", "bajar", f"Gastó {_n(desde)} desde que subió a las "
                              f"{hora_txt(db.a_fecha(s['hora']))}, sin ventas",
                              lambda: self.manos.presupuesto(c, ultimo, s["antes"]), ultimo, s["antes"]):
                    m["subidas"], m["ventas_freno"] = [], c["ventas"]
                    c["presupuesto"], c["frenado"] = s["antes"], True
                    self.hechos["bajar"].append(
                        f"{self.quien(c)} · vuelve de {usd(ultimo)} a {usd(s['antes'])} · "
                        f"gastó {_n(desde)} sin ventas")
                break

    def apagar(self, regla, cumple):                                           # Reglas 1 y 3
        if not (self.prendida(regla) and self.datos["ventas_ok"]):
            return
        for c in self.activos():
            if (not c["leido"] or c.get("rescatado") or c.get("fallo") or self.memoria[c["id"]]["a_mano"]
                    or not cumple(c, self.aj)):
                continue
            if not self.sim:
                r = self.manos.leer(c)
                if r["ok"] and not r["activo"]:       # lo apagaste tú hace un momento
                    c["activo"] = False
                    continue
            if self.hacer(c, regla, "apagar", cifras(c), lambda: self.manos.estado(c, False)):
                c["activo"] = False
                self.memoria[c["id"]].update(estado="apagar", regla=regla)
                self.hechos["apagar"].append(f"{self.quien(c)} · regla {regla}: {cifras(c)}")

    def se_puede_escalar(self):
        return self.escalar and antes_del_limite() and db.ahora().date() == self.hora.date()

    def subir(self):                                                           # Regla 4
        if not (self.prendida("4") and self.datos["ventas_ok"]):
            return
        for c in self.activos():
            m = self.memoria[c["id"]]
            if (not c["leido"] or c["cbo"] or c.get("frenado") or not cumple_4(c, self.aj)
                    or (m["ventas_freno"] is not None and c["ventas"] <= m["ventas_freno"])):
                continue
            if not self.se_puede_escalar():
                return
            r = self.manos.leer(c)
            if not r["ok"] or r["presupuesto"] is None:
                self.errores.append(f"No se pudo leer el presupuesto de {self.quien(c)}: no se subió")
                continue
            nuevo = siguiente_escalon(r["presupuesto"], self.aj)
            if nuevo is None or not r["activo"]:
                continue
            antes = round(r["presupuesto"], 2)
            if self.hacer(c, "4", "subir", cifras(c),
                          lambda: self.manos.presupuesto(c, antes, nuevo), antes, nuevo):
                c["presupuesto"], c["subio"] = nuevo, (antes, nuevo)

    def copiar(self):
        """4 copias la primera vez que el conjunto sube en el día. Las que falten (Facebook pidió
        ir más despacio, se cortó…) se completan en la siguiente corrida, siempre antes de las 12."""
        filas = copias_del_dia(self.dia, self.sim)
        con_copias = {f["origen"] for f in filas}
        por_id = {c["id"]: c for c in self.datos["conjuntos"]}
        if self.prendida("4") and self.aj["copias"] and self.se_puede_escalar():
            usados = defaultdict(int)
            for f in filas:
                usados[f["nombre"].rsplit(" · copia ", 1)[0]] += 1
            for ident, m in _memoria(self.dia, self.sim).items():
                c = por_id.get(ident)
                if not (c and c["activo"] and m["subidas"]) or ident in con_copias:
                    continue
                for n in range(1, int(self.aj["copias"]) + 1):
                    base = nombre_copia(c["nombre"], 0, self.hora).rsplit(" · copia ", 1)[0]
                    usados[base] += 1
                    db.ejecutar("INSERT OR IGNORE INTO hr_copias (dia, simulacion, origen, n, nombre, estado, "
                                "hora) VALUES (?, ?, ?, ?, ?, 'pendiente', ?)",
                                [self.dia, int(self.sim), ident, n,
                                 nombre_copia(c["nombre"], usados[base], self.hora), db.a_texto(self.hora)])
            filas = copias_del_dia(self.dia, self.sim)
        nuevas, lentas = defaultdict(int), set()
        for f in filas:
            if f["estado"] != "pendiente":
                continue
            c = por_id.get(f["origen"])
            if not antes_del_limite() or db.ahora().date() != self.hora.date():
                self.cerrar_copia(f, "vencida", "Llegaron las 12:00")
                self.errores.append(f"«{f['nombre']}» no se alcanzó a crear antes de las 12:00"
                                    + (". Quedó apagada" if f["adset_id"] else ""))
                continue
            if not self.se_puede_escalar() or not self.prendida("4"):
                self.copias_pendientes += 1
                continue
            if not c or not c["activo"]:
                self.cerrar_copia(f, "cancelada", "El original ya no está encendido")
                continue
            if c["cuenta_id"] in lentas:
                self.copias_pendientes += 1
                continue
            if next(x for x in copias_del_dia(self.dia, self.sim) if x["id"] == f["id"])["estado"] != "pendiente":
                continue                        # la canceló otra copia con el número equivocado
            r = ({"estado": "mala", "motivo": c["sin_copia"]} if c.get("sin_copia")
                 else self.manos.copia(f, c, self.aj))
            motivo = limpio(r.get("motivo"))
            if r["estado"] == "lista":
                self.cerrar_copia(f, "lista", "")
                nuevas[f["origen"]] += 1
            elif r["estado"] == "limite":
                lentas.add(c["cuenta_id"])
                self.copias_pendientes += 1
            elif r["estado"] == "mala":
                self.cerrar_copia(f, "mala", motivo)
                db.ejecutar("UPDATE hr_copias SET estado = 'cancelada', detalle = ? WHERE dia = ? AND "
                            "origen = ? AND simulacion = ? AND estado = 'pendiente'",
                            ["Una copia anterior quedó mal", self.dia, f["origen"], int(self.sim)])
                self.errores.append(f"«{f['nombre']}» {'quedó apagada' if f['adset_id'] else 'no se creó'}: {motivo}")
                texto = f"⚠️ {'Copia apagada' if f['adset_id'] else 'No se copió'}: {f['nombre']}\n{motivo}"
                if "esperado" in r:
                    texto = (f"⚠️ Copia con número equivocado: {f['nombre']}\nEsperado: "
                             f"{fin_numero(r['esperado'])}\nQuedó: {fin_numero(r['quedo'])}\n"
                             "La dejé apagada y no creé más copias de ese conjunto.")
                avisar(f"copia:{f['id']}", texto)
            else:
                self.cerrar_copia(f, "error", motivo)
                self.errores.append(f"No se pudo crear «{f['nombre']}»"
                                    + (" completa: quedó apagada" if f["adset_id"] else "") + f". {motivo}")
                avisar(f"copia:{f['id']}", f"⚠️ {self.errores[-1]}")
        for c in self.datos["conjuntos"]:
            if c.get("subio"):
                n = nuevas.pop(c["id"], 0)
                self.hechos["subir"].append(
                    f"{self.quien(c)} · de {_n(c['subio'][0], 0)} a {usd(c['subio'][1])}"
                    + (f" · {_plural(n, 'copia creada', 'copias creadas')}" if n else ""))
        for ident, n in nuevas.items():
            self.hechos["subir"].append(f"{self.quien(por_id[ident])} · "
                                        f"{_plural(n, 'copia que faltaba', 'copias que faltaban')}")

    def cerrar_copia(self, f, estado, detalle):
        f["estado"] = estado
        db.ejecutar("UPDATE hr_copias SET estado = ?, detalle = ? WHERE id = ?", [estado, detalle, f["id"]])

    def productos_sin_anuncios(self):
        clave = f"hr_productos_{int(self.sim)}"
        antes = json.loads(db.get_config(clave) or "{}")
        if self.datos["fallos"]:
            return                              # con datos a medias podría ser una falsa alarma
        apagados = {c["id"] for c in self.datos["conjuntos"] if not c["activo"]}
        prendidos = {c["id"]: c["producto"] for c in self.activos()}
        ahora = {p: len((set(self.datos["activos"].get(p, ())) - apagados)
                        | {i for i, q in prendidos.items() if q == p}) for p in self.aj["productos"]}
        for p, n in ahora.items():
            if n or not antes.get(p):
                continue
            ult = next((a for a in reversed(acciones(self.dia, self.dia, self.sim))
                        if a["producto"] == p and a["accion"] == "apagar" and a["estado"] == "ok"), None)
            quien = (f"El último lo apagó la regla {ult['regla']} ({NOMBRES[ult['regla']].lower()}) a las "
                     f"{hora_txt(db.a_fecha(ult['hora']))}." if ult else "No lo apagó una regla.")
            avisar(f"sin:{int(self.sim)}:{p}:{db.a_texto(self.hora)}",
                   ("🧪 SIMULACIÓN — no se tocó nada\n" if self.sim else "")
                   + f"🔴 {p} se {'habría quedado' if self.sim else 'quedó'} sin anuncios activos\n"
                   f"{hora_txt(self.hora)}. {quien}")
        db.set_config(clave, json.dumps(ahora, ensure_ascii=False))

    def alerta_gasto(self):
        total, base = sum(self.datos["gasto_cuentas"].values()), float(self.aj["alerta"])
        if total <= base:
            return
        nivel = base + CADA_ALERTA * int((total - base) // CADA_ALERTA)

        def lista(d):
            return "\n".join(f"• {k}: {usd(v)}" for k, v in
                             sorted(d.items(), key=lambda x: -x[1])[:15] if v >= 0.005)
        avisar(f"gasto:{self.dia}:{nivel:g}",
               f"⚠️ Gasto de hoy: {usd(total)} — revisar\n\nPor cuenta:\n{lista(self.datos['gasto_cuentas'])}"
               f"\n\nPor producto:\n{lista(self.datos['gasto_productos'])}")

    def resumen(self):
        cs = self.datos["conjuntos"]
        gasto, ingresos = (sum(c[k] for c in cs) for k in ("gasto", "ingresos"))
        fallas = self.datos["fallos"] + self.errores
        lineas = ["🧪 SIMULACIÓN — no se tocó nada"] if self.sim else []
        lineas += [f"🕐 Corrida {hora_txt(self.hora)} — "
                   + (f"CON ERRORES ({len(fallas)})" if fallas else "OK")
                   + (" (tarde)" if self.tarde else ""),
                   f"Gasto hoy: {usd(gasto)} | Ventas hoy: {sum(c['ventas'] for c in cs)} | "
                   f"Ingresos: {usd(ingresos)} | ROAS hoy: {_n(ingresos / gasto, 1) if gasto else '—'}"]
        for accion, titulo in (("apagar", "🔴 Apagados"), ("rescatar", "🟢 Rescatados"),
                               ("subir", "📈 Escalados"),
                               ("bajar", "↩️ Frenados (vuelven a su presupuesto)")):
            filas = self.hechos[accion]
            if filas:
                lineas += ["", f"{titulo}:", *(f"• {x}" for x in filas[:8])]
                if len(filas) > 8:
                    lineas.append(f"• y {len(filas) - 8} más: están en Reglas → Historial")
        lineas += ["", f"Sin cambios: {_plural(sum(c['id'] not in self.tocados for c in self.activos()), 'conjunto', 'conjuntos')}"]
        if self.datos["sin_revisar"]:
            lineas.append(f"Sin revisar: {len(self.datos['sin_revisar'])} (el motivo está en Reglas)")
        if self.datos["sin_anuncio"]:
            lineas.append(f"Ventas de hoy sin anuncio: {self.datos['sin_anuncio']}")
        if self.copias_pendientes:
            lineas.append(f"Copias por completar: {self.copias_pendientes}")
        if self.motivo_bloqueo and antes_del_limite():
            lineas.append(f"⛔ No se escaló: {self.motivo_bloqueo}")
        if fallas:
            lineas += ["", "Errores:", *(f"• {x}" for x in fallas[:6])]
        return "\n".join(lineas)

    def todo(self):
        previo = bloqueo()
        self.datos = leer_datos(self.aj, db.ahora())
        fallos = self.datos["fallos"]
        if fallos:
            self.motivo_bloqueo = fallos[0]
            poner_bloqueo(fallos[0])
            avisar(f"falla:{db.a_texto(self.hora)}",
                   f"🚨 La corrida de las {hora_txt(self.hora)} tuvo fallas\n" + "\n".join(f"• {x}" for x in fallos[:6])
                   + "\n\nNo se sube ningún presupuesto ni se crean copias hasta que una corrida salga completa."
                   + ("" if self.datos["ventas_ok"] else "\nTampoco se apaga nada: sin las ventas, todos "
                      "parecerían tener 0."))
        elif previo:
            self.motivo_bloqueo = previo["motivo"]
        self.escalar = not fallos and not previo and not self.tarde
        self.preparar()
        self.rescatar()
        self.frenar()
        self.apagar("1", cumple_1)
        self.apagar("3", cumple_3)
        self.subir()
        self.copiar()
        self.productos_sin_anuncios()
        self.alerta_gasto()
        avisar(f"corrida:{db.a_texto(self.hora)}", self.resumen())
        if not fallos:
            quitar_bloqueo()
        return "errores" if fallos or self.errores else "ok"


def correr(hora: datetime, tarde: bool = False) -> dict:
    """Hace la corrida de esa hora una sola vez. Nunca lanza errores."""
    if not _CORRIENDO.acquire(blocking=False):
        return {}
    try:
        aj, clave = ajustes(), db.a_texto(hora)
        db.ejecutar("INSERT OR REPLACE INTO hr_corridas (hora, inicio, estado, proceso, simulacion, tarde, "
                    "resumen) VALUES (?, ?, 'corriendo', ?, ?, ?, '')",
                    [clave, db.a_texto(db.ahora()), _PROCESO, int(aj["simulacion"]), int(tarde)])
        enviar()                            # avisa que ya empezó: FlujoChat vigila que no falte ninguna
        c, estado, extra = _Corrida(hora, aj, tarde), "fallo", {}
        try:
            estado = c.todo()
            extra = {"sin_revisar": c.datos["sin_revisar"], "errores": c.datos["fallos"] + c.errores,
                     "conjuntos": len(c.activos())}
        except Exception as e:
            # Sin str(e): podría traer direcciones o la clave.
            motivo = f"La corrida de las {hora_txt(hora)} falló ({type(e).__name__})"
            extra = {"errores": [motivo]}
            poner_bloqueo(motivo)
            avisar(f"falla:{clave}", f"🚨 {motivo}\nNo se sube ningún presupuesto ni se crean copias hasta "
                                     "que una corrida salga completa.")
            print(f"[horarias] {motivo}", flush=True)
        db.ejecutar("UPDATE hr_corridas SET fin = ?, estado = ?, resumen = ? WHERE hora = ?",
                    [db.a_texto(db.ahora()), estado, json.dumps(extra, ensure_ascii=False), clave])
        print(f"[horarias] {hora:%H:%M} {estado}{' (simulación)' if aj['simulacion'] else ''}", flush=True)
        return corrida(hora)
    finally:
        _CORRIENDO.release()


def _revisar_perdidas(en_punto: datetime, desde: datetime, desde_hora: int = 0) -> None:
    """Las horas en que debía correr y no corrió, y las que quedaron cortadas."""
    malas = []
    for r in db.filas("SELECT hora FROM hr_corridas WHERE estado = 'corriendo' AND proceso <> ?", [_PROCESO]):
        db.ejecutar("UPDATE hr_corridas SET estado = 'cortada' WHERE hora = ?", [r["hora"]])
        malas.append((db.a_fecha(r["hora"]), "se cortó a la mitad"))
    ultima = next(iter(db.filas("SELECT MAX(hora) AS h FROM hr_corridas")), {}).get("h")
    h = max(desde, db.a_fecha(ultima) or desde, en_punto - timedelta(hours=48))
    h = h.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    while h < en_punto:
        if h.hour >= desde_hora:               # antes de esa hora no tenía que correr
            db.ejecutar("INSERT OR IGNORE INTO hr_corridas (hora, estado, resumen) "
                        "VALUES (?, 'perdida', '')", [db.a_texto(h)])
            malas.append((h, "no se ejecutó"))
        h += timedelta(hours=1)
    if malas:
        texto = "; ".join(f"la de las {hora_txt(x)} {que}" for x, que in malas[-6:])
        poner_bloqueo(f"No corrió a su hora: {texto}")
        avisar(f"perdida:{db.a_texto(malas[-1][0])}",
               f"🚨 Las reglas no corrieron a su hora: {texto}.\nNo se sube ningún presupuesto ni se "
               "crean copias hasta que una corrida salga completa.")


def vuelta() -> None:
    aj, ahora = ajustes(), db.ahora()
    if corre(aj):
        desde = db.a_fecha(db.get_config("hr_desde")) or ahora
        en_punto = ahora.replace(minute=0, second=0, microsecond=0)
        _revisar_perdidas(en_punto, desde, aj["desde_hora"])
        previa = corrida(en_punto)
        toca = en_punto > desde and en_punto.hour >= aj["desde_hora"]
        if toca and (not previa or previa["estado"] == "cortada"):
            tarde = bool(previa) or ahora - en_punto > timedelta(minutes=MIN_TARDE)
            if tarde and not previa:
                texto = f"La corrida de las {hora_txt(en_punto)} no se ejecutó a su hora"
                poner_bloqueo(texto)
                avisar(f"perdida:{db.a_texto(en_punto)}", f"🚨 {texto}. La hago ahora, sin subir "
                                                          "presupuestos ni crear copias.")
            correr(en_punto, tarde)
    enviar()


def _bucle() -> None:
    while not _PARAR.wait(15):
        try:
            vuelta()
        except Exception as e:                  # un tropiezo no puede dejar las reglas paradas
            print(f"[horarias] la vuelta falló ({type(e).__name__})", flush=True)


def iniciar() -> None:
    global _HILO
    if not (_HILO and _HILO.is_alive()):
        _PARAR.clear()
        _HILO = threading.Thread(target=_bucle, name="horarias", daemon=True)
        _HILO.start()
