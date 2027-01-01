"""Las reglas por conjunto, con reloj, cuentas y reglas inventadas: no usa internet ni la base real, y
falla si algo intenta cambiar Facebook. Correr: python pruebas/prueba_automaticas.py"""
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta

os.environ["STORAGE_ROOT"] = tempfile.mkdtemp()
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import automaticas as au           # noqa: E402
import db                          # noqa: E402
import facebook_api as fb          # noqa: E402
import flujochat_source as fs      # noqa: E402
import foto                        # noqa: E402
import fx                          # noqa: E402
import horarias                    # noqa: E402

HOY = datetime(2026, 12, 28, 9, 0, 5)
RELOJ, MUNDO, PEDIDAS = [HOY], {}, []
db.ahora = lambda: RELOJ[0]
TASA = {"USD": 1.0, "COP": 0.00025, "MXN": 0.05}
fx.tasa_a_usd = lambda m, nueva=False: TASA[m]
fs.producto_de_numero = lambda n: "VELAS" if n == "573000000001" else ""
fs.chats_por_dia = lambda max_seg=0: MUNDO["chats"]
horarias._leer_ventas = lambda ahora: MUNDO["sin_ventas"]
au.MINIMOS = {"COP": 3500.0}


def prohibido(*a, **k):
    raise AssertionError("¡La simulación tocó Facebook!")


for _f in ("cambiar_estado", "actualizar_presupuesto", "copia_exacta", "duplicar_objeto"):
    setattr(fb, _f, prohibido)


def dia(atras=0):
    return (RELOJ[0].date() - timedelta(days=atras)).isoformat()


def filas(act, desde, hasta):
    return [dict(ad_id=f"ad-{c['id']}", adset_id=c["id"], campaign_id=c["campana"], dia=d, spend=g,
                 impressions=MUNDO["impr"], clicks=0, conv=9, compras=0, compras_valor=0)
            for c in MUNDO["conjuntos"] if c["act"] == act for d, g in c["gasto"].items() if desde <= d <= hasta]


def descargar(desde, hasta, solo=None):
    """Meta inventado: una cuenta caída no entrega nada."""
    actos = {c["act"]: c["moneda"] for c in MUNDO["conjuntos"] if solo is None or c["act"] in solo}
    PEDIDAS.append((desde, hasta, tuple(sorted(actos))))
    return {"partes": {(1, a): {"nombre": a, "datos": {"moneda": m, "filas": filas(a, desde, hasta)}}
                       for a, m in actos.items() if a not in MUNDO["caidas"]},
            "fallos": [{"con": 1, "act": a, "nombre": a, "motivo": "no respondió"} for a in MUNDO["caidas"]]}


fb.descargar_filas = descargar


def conj(ident="A", act="act_1", moneda="USD", gasto=(0,), ventas=(), **x):
    """gasto[n] y ventas[n] = (cuántas, US$): los de hace n días."""
    return {"id": ident, "act": act, "moneda": moneda, "campana": "c1", "presupuesto": 5.0, "numero": "573000000001",
            "estado": "ACTIVE", "nivel": "adset", "creado": RELOJ[0] - timedelta(days=10),
            "gasto": {dia(n): g for n, g in enumerate(gasto)}, "ventas": {dia(n): v for n, v in enumerate(ventas)}, **x}


def mundo(*conjuntos, chats=None, caidas=(), sin_ventas="", impr=1000, borrar=True):
    db.init_db()
    for t in ("anuncios", "periodos", "ventas", "conjuntos_origen", "reglas_conjuntos", "bitacora",
              *(("auto_acciones", "auto_ganancia", "auto_corridas") if borrar else ())):
        db.ejecutar(f"DELETE FROM {t}")
    MUNDO.update(conjuntos=conjuntos, chats=chats, caidas=caidas, sin_ventas=sin_ventas, impr=impr)
    au._HOY.clear()
    for c in conjuntos:
        ad = f"ad-{c['id']}"
        db.upsert_anuncio(ad, c["id"], adset_id=c["id"], activo=int(c["estado"] == "ACTIVE"),
                          effective_status=c["estado"], conexion_id=0, cuenta_id=c["act"], cuenta_nombre=c["act"],
                          cuenta_moneda=c["moneda"], campaign_id=c["campana"], campaign_nombre=c["campana"],
                          adset_nombre=f"Conjunto {c['id']}", budget_nivel=c["nivel"], whatsapp=c["numero"],
                          fecha_creacion=c["creado"].strftime("%Y-%m-%dT%H:%M:%S") + "-0500",
                          budget_obj_id=c["campana"] if c["nivel"] == "campaign" else c["id"])
        db.abrir_periodo(ad, c["presupuesto"], c["creado"])
        for d, (n, usd) in c["ventas"].items():
            for k in range(n):
                db.insertar_venta(ad, usd / n, datetime.fromisoformat(f"{d}T00:30:00"), None, "FlujoChat",
                                  ext_id=f"{ad}-{d}-{k}", moneda="USD")
    foto._FOTO = None
    foto.tomar(max_edad=0)
    PEDIDAS.clear()


def regla(accion, *condiciones, **x):
    return {**au.nueva(), "nombre": x.pop("nombre", accion), "grupo": G["USD"], "accion": accion, "cada": 20,
            "condiciones": [dict(dato=d, op=o, valor=v) for d, o, v in condiciones], **x}


def solo(*reglas):
    """Deja encendidas solo estas reglas."""
    db.ejecutar("DELETE FROM auto_reglas")
    for r in reglas:
        au.activar(au.guardar(r), True)


def a_las(hora, minuto=0):
    RELOJ[0] = HOY.replace(hour=hora, minute=minuto)
    au.vuelta()
    return [(a["regla"], a["tipo"], a["adset_id"], a["antes"], a["despues"], a["estado"])
            for a in db.filas("SELECT * FROM auto_acciones WHERE ts = ? ORDER BY id", [db.a_texto(RELOJ[0])])]


malas = []


def caso(nombre, ok, detalle=""):
    print(("OK    " if ok else "FALLA ") + nombre + (f"  -> {detalle}" if not ok else ""))
    if not ok:
        malas.append(nombre)


db.init_db()
G = {"USD": au.guardar_grupo("Cuentas USD", ["act_1", "act_2"]), "COP": au.guardar_grupo("Cuentas COP", ["act_cop"])}
RICO = dict(tope_conjunto=100000, tope_campana=1000000, hora_limite=24)
m_de = lambda ident="A", ventana=1: au.medir(next(c for c in au.leer(
    {"act_1", "act_cop"}, RELOJ[0], 0)["conjuntos"] if c["id"] == ident), ventana, RELOJ[0], au._previa())

# ---- los 19 datos ----
mundo(conj(gasto=(4, 10, 6, 2, 50), ventas=((2, 10), (1, 5), (0, 0), (1, 1), (9, 90)), presupuesto=8),
      chats={"ad-A": {dia(): 5, dia(1): 3}})
m = m_de()
caso("gasto, ventas y ROAS de hoy", (m["spend"], m["sales"], m["salesCount"], m["roas"], m["profitLoss"]) == (4, 10, 2, 2.5, 6), m)
caso("conversaciones de FlujoChat, no de Meta", (m["conversations"], m["costPerConversation"]) == (5, 0.8), m)
caso("CPM y presupuesto", (m["cpm"], m["dailyBudget"]) == (4, 8), m)
caso("días desde que se creó y horas sin cambios", m["ageDays"] == 10 and m["hoursSinceChange"] == 240, m)
caso("racha de pérdida: sin hoy y se corta en el día bueno", m["lossStreakDays"] == 3, m["lossStreakDays"])
caso("semana: hoy más 6 días", abs(m["roas7d"] - 106 / 72) < 1e-6 and m["profit7d"] == 34, m)
caso("ventana de 2 días", (m_de(ventana=2)["spend"], m_de(ventana=2)["salesCount"]) == (14, 3))
caso("sin revisión anterior no hay cambio de ganancia", m["profitDelta"] is None)
mundo(conj(gasto=(4,)), chats=None)
caso("si FlujoChat no las da por día, usa las de Meta y avisa", m_de()["conversations"] == 9
     and any("Meta" in a for a in au.leer({"act_1"}, RELOJ[0])["avisos"]))
mundo(conj(gasto=(0,)), chats={})
m = m_de()
caso("dividir por cero no cumple nada", m["roas"] is None and m["costPerConversation"] is None
     and not au.cumplidas(regla("pause", ("roas", "lt", 1)), m)[0])
mundo(conj(gasto=(4,)), chats={}, sin_ventas="No se pudieron leer las ventas")
solo(regla("pause", ("salesCount", "eq", 0)))
caso("sin ventas leídas no se apaga nada", a_las(9) == [])

# ---- anuncio base ----
mundo(conj("A", gasto=(10, 10), ventas=((1, 20), (1, 30)), campana="c1"),
      conj("B", gasto=(10, 10), ventas=((3, 40), (0, 0)), campana="c1"),
      conj("C", gasto=(5,), ventas=((9, 99),), estado="ADSET_PAUSED"), conj("D", gasto=(5,)))
db.anotar_origenes({"B": "A", "C": "B"})
a, b, d = m_de("A"), m_de("B"), m_de("D")
caso("el anuncio base suma todas sus copias", a["baseSalesCount"] == 13 and abs(a["baseRoas"] - 159 / 25) < 1e-6
     and a["baseRoasPrev3d"] == 1.5, a)
caso("solo la mejor copia encendida representa al anuncio", (a["baseRepresentative"], b["baseRepresentative"],
                                                             d["baseRepresentative"]) == (0, 1, 1))

# ---- condiciones y horario ----
R = {**regla("pause"), "condiciones": [dict(dato="profitDelta", op="gt", valor=0, o=[
    dict(dato="hoursSinceChange", op="gte", valor=6)])]}
caso("«esta o esta otra»", au.cumplidas(R, {"profitDelta": None, "hoursSinceChange": 7}) == [True]
     and au.cumplidas(R, {"profitDelta": -1, "hoursSinceChange": 2}) == [False])
en = lambda h, mi=0, **x: au.en_horario(regla("pause", ("spend", "gte", 1), **x), HOY.replace(hour=h, minute=mi))
caso("horario con sus dos puntas", en(7, desde="07:00", hasta="07:30") and en(7, 30, desde="07:00", hasta="07:30")
     and not en(7, 31, desde="07:00", hasta="07:30"))
caso("días activos (el 28 es lunes = 1)", en(9, dias=[1]) and not en(9, dias=[0, 2]))
caso("horario que pasa de medianoche", en(23, desde="22:00", hasta="02:00", dias=[1])
     and en(1, desde="22:00", hasta="02:00", dias=[0]) and not en(1, desde="22:00", hasta="02:00", dias=[1]))

# ---- acciones ----
au.guardar_topes(**RICO)
mundo(conj(gasto=(4,), ventas=((2, 20),)))
solo(regla("increase_budget_pct", ("roas", "gte", 2), valor=400, max=20))
caso("subir no pasa del máximo de la regla", a_las(9) == [("increase_budget_pct", "subir", "A", 5, 20, "simulada")])
solo(regla("decrease_budget_pct", ("roas", "gte", 2), valor=90, min=3))
mundo(conj(gasto=(4,), ventas=((2, 20),)))
caso("bajar no pasa del mínimo de la regla", a_las(9)[0][3:5] == (5, 3))
solo(regla("set_budget", ("spend", "gte", 1), valor=5))
mundo(conj(gasto=(4,)))
caso("si ya tiene ese presupuesto no hace nada", a_las(9) == [])
mundo(conj(gasto=(4,), nivel="campaign", presupuesto=40), conj("B", gasto=(3,), nivel="campaign", presupuesto=40))
caso("presupuesto en la campaña: se cambia una sola vez", [x[2:5] for x in a_las(9)] == [("A", 40, 5)])
solo(regla("decrease_budget_pct", ("spend", "gte", 1), valor=90, moneda="COP", grupo=G["COP"]))
mundo(conj(act="act_cop", moneda="COP", gasto=(9000,), presupuesto=20000), conj("B", gasto=(9,)))
caso("en pesos nunca baja de 3.500", a_las(9) == [("decrease_budget_pct", "bajar", "A", 20000, 3500, "simulada")])
fb._MINIMOS["act_cop"] = 4200.0
mundo(conj(act="act_cop", moneda="COP", gasto=(9000,), presupuesto=20000))
caso("ni del mínimo que diga Meta", a_las(9)[0][4] == 4200)
solo(regla("pause", ("spend", "gte", 1)))
au.guardar_grupo("Cuentas USD", ["act_1", "act_2", "act_cop"], G["USD"])
mundo(conj(act="act_cop", moneda="COP", gasto=(9000,)))
caso("una regla en dólares sí mira una cuenta en pesos", [x[1:3] for x in a_las(9)] == [("apagar", "A")])
au.guardar_grupo("Cuentas USD", ["act_1", "act_2"], G["USD"])

# ---- reglas en dólares sobre cuentas en otra moneda (1 US$ = 4.000 COP = 20 MXN) ----
PESOS = dict(act="act_cop", moneda="COP")
fb._MINIMOS.pop("act_cop")
T = dict(grupo=au.TODAS)
mundo(conj(gasto=(16000,), ventas=((2, 10),), presupuesto=20000, **PESOS), chats={"ad-A": {dia(): 4}})
c_cop = au.leer({"act_cop"}, RELOJ[0], 0)["conjuntos"][0]
m = au.medir_para(regla("pause"), c_cop, RELOJ[0], {})
caso("todo lo de dinero se ve en dólares", [round(m[k], 6) for k in (
    "spend", "sales", "profitLoss", "costPerConversation", "cpm", "dailyBudget", "profit7d")] == [4, 10, 6, 1, 4, 5, 6], m)
caso("ROAS, ventas y conversaciones no se convierten", (m["roas"], m["salesCount"], m["conversations"]) == (2.5, 2, 4), m)
solo(regla("pause", ("spend", "gte", 5), **T))
caso("16.000 pesos son 4 dólares: «más de 5» no se cumple", a_las(9) == [])
solo(regla("pause", ("spend", "gte", 4), ("spend", "lt", 4.01), **T))
mundo(conj("A", gasto=(16000,), **PESOS), conj("B", gasto=(4,)), conj("C", act="act_mx", moneda="MXN", gasto=(80,)))
caso("la misma regla decide igual en las tres monedas", sorted(x[2] for x in a_las(9)) == ["A", "B", "C"])
solo(regla("set_budget", ("spend", "gte", 1), valor=10, **T))
mundo(conj(gasto=(16000,), presupuesto=20000, **PESOS))
caso("dejar en 10 dólares pone 40.000 pesos", a_las(9)[0][3:5] == (20000, 40000)
     and au.acciones(dia(), dia())[0]["que"] == "Subir de 5 US$ (20.000 COP) a 10 US$ (40.000 COP)",
     au.acciones(dia(), dia()))
solo(regla("increase_budget_pct", ("spend", "gte", 1), valor=400, max=20, **T))
mundo(conj(gasto=(16000,), presupuesto=20000, **PESOS))
caso("el máximo de la regla también va en dólares", a_las(9)[0][4] == 80000)
solo(regla("decrease_budget_pct", ("spend", "gte", 1), valor=90, min=0.5, **T))
mundo(conj(gasto=(16000,), presupuesto=20000, **PESOS))
caso("y nunca baja de 3.500 pesos", a_las(9)[0][4] == 3500)
solo(regla("duplicate", ("spend", "gte", 1), valor=10, copias=2, **T))
mundo(conj(gasto=(16000,), presupuesto=20000, **PESOS))
caso("cada copia de 10 dólares nace con 40.000 pesos", a_las(9)[0][4] == 40000)
BAJA5 = regla("decrease_budget_pct", ("dailyBudget", "gt", 5), valor=50, **T)
solo(BAJA5, regla("set_budget", ("spend", "gte", 1), valor=5, nombre="fija", **T))
TASA["COP"] = 0.000251
mundo(conj(gasto=(16000,), presupuesto=20000, **PESOS))
caso("si el dólar se mueve un poco, 5 dólares siguen siendo 5", a_las(9) == [])
TASA["COP"] = 0.0002517
au.guardar_topes(tope_conjunto=20, tope_campana=100)
solo(regla("set_budget", ("spend", "gte", 1), valor=20, **T))
mundo(conj(gasto=(16000,), presupuesto=20000, **PESOS))
r = a_las(9)
caso("el redondeo a pesos no choca con el tope de 20 dólares", r[0][4:] == (round(20 / 0.0002517), "simulada"), r)
TASA["COP"] = 0.00025
au.guardar_topes(**RICO)
TASA["PKR"] = 1.0                                  # sin cotización, fx devuelve 1
solo(regla("pause", ("spend", "gte", 1), **T))
mundo(conj(act="act_raro", moneda="PKR", gasto=(9000,)), conj("B", act="act_sin", moneda="", gasto=(9000,)))
caso("sin saber la moneda o su cambio, no se juzga", a_las(9) == [] and len(
    au.leer({"act_raro", "act_sin"}, RELOJ[0], 0)["sin_revisar"]) >= 1)
mundo(conj(gasto=(4,)), conj("Q", act="act_quieta", gasto=(0, 5), estado="ADSET_PAUSED"))
a_las(9)
caso("a una cuenta sin nada encendido no se le pregunta", PEDIDAS == [(dia(), dia(), ("act_1",))], PEDIDAS)

# ---- intervalo por conjunto, prioridad y memoria de lo simulado ----
SUBE = lambda n, **x: regla("increase_budget_pct", ("roas", "gte", 1.2), valor=100, max=500, cada=60, nombre=n, **x)
solo(SUBE("una"), SUBE("otra"))
mundo(conj(gasto=(4,), ventas=((2, 20),)), conj("B", gasto=(1,)))
caso("dos reglas no suben el mismo conjunto seguido", [a_las(9), a_las(9, 5), a_las(9, 55)] ==
     [[("una", "subir", "A", 5, 10, "simulada")], [], []])
MUNDO["conjuntos"] = (conj(gasto=(4,), ventas=((2, 20),)), conj("B", gasto=(4,), ventas=((1, 20),)))
caso("el intervalo es de cada conjunto y parte de lo simulado", a_las(10) == [("una", "subir", "A", 10, 20, "simulada")])
db.cambiar_periodo("ad-A", 7)
caso("si cambiaste el presupuesto de verdad, parte del real", a_las(11)[0][3:5] == (7, 14))
solo(SUBE("sube"), regla("set_budget", ("spend", "gte", 1), valor=2, nombre="baja"),
     regla("pause", ("spend", "gte", 1), nombre="apaga"))
mundo(conj(gasto=(4,), ventas=((2, 20),)))
caso("si chocan, gana apagar", [x[0] for x in a_las(9)] == ["apaga"])
caso("lo ya apagado no se vuelve a apagar", a_las(9, 30) == [])
DUP = lambda n: regla("duplicate", ("baseRepresentative", "gte", 1), ("salesCount", "gte", 1), valor=10, copias=3,
                      cada=120, nombre=n, quitar=["CR"])
solo(DUP("dup 1"), DUP("dup 2"))
mundo(conj(gasto=(4,), ventas=((2, 20),)), conj("B", gasto=(4,), ventas=((1, 20),)))
db.anotar_origenes({"B": "A"})
una = a_las(9)
db.insertar_venta("ad-B", 90, HOY.replace(hour=1), None, "FlujoChat", ext_id="nueva", moneda="USD")
db.insertar_venta("ad-B", 90, HOY.replace(hour=1), None, "FlujoChat", ext_id="nueva2", moneda="USD")
caso("se duplica una vez por anuncio, aunque cambie la mejor copia", [x[2] for x in una] == ["A"] and a_las(9, 5) == []
     and m_de("B")["baseRepresentative"] == 1, una)

# ---- cambio de ganancia ----
solo(regla("set_budget", ("profitDelta", "gt", 0), valor=9))
mundo(conj(gasto=(4,)))
primera = a_las(9)
db.insertar_venta("ad-A", 10, HOY.replace(hour=1), None, "FlujoChat", ext_id="x1", moneda="USD")
caso("la ganancia que sube desde la revisión anterior", primera == [] and len(a_las(9, 5)) == 1)

# ---- topes ----
au.guardar_topes(**au.TOPES)
solo(SUBE("sube"))
mundo(conj(gasto=(4,), ventas=((2, 20),), presupuesto=15))
r = a_las(9)
caso("pasa del tope por conjunto: frenada y una sola vez al día", [x[5] for x in r] == ["frenada"]
     and a_las(9, 5) == a_las(11) == [], r)
mundo(conj(gasto=(4,), ventas=((2, 20),)))
caso("después de las 12:00 no se sube", [x[5] for x in a_las(13)] == ["frenada"])
solo(DUP("dup"))
mundo(conj(gasto=(4,), ventas=((2, 20),)), *(conj(f"X{i}", gasto=(0,), presupuesto=18) for i in range(4)))
caso("tope por campaña, sumando sus conjuntos", [x[5] for x in a_las(9)] == ["frenada"])

# ---- encender ----
solo(regla("activate", ("roas", "gte", 1)))


def apagado(quien, estado="ADSET_PAUSED"):
    mundo(conj(gasto=(4,), ventas=((2, 20),), estado=estado))
    if quien:
        db.registrar_bitacora("estado", obj_id="A", nivel="adset", valor_nuevo=0, usuario=quien)
    return [(x[1], x[5]) for x in a_las(9)]


caso("enciende lo que apagó una regla", apagado("Reglas") == [("encender", "simulada")])
caso("respeta lo que apagaste a mano", apagado("Diana inventada") == [("encender", "frenada")])
caso("y lo que no consta quién apagó", apagado(None) == [("encender", "frenada")])
caso("no enciende con la campaña apagada", apagado("Reglas", "CAMPAIGN_PAUSED") == [("encender", "frenada")])

# ---- qué se lee y qué no ----
solo(regla("pause", ("spend", "gte", 1)))
mundo(conj(gasto=(4,)), conj("Z", act="act_9", gasto=(4,)))
a_las(9)
caso("solo pide hoy y solo sus cuentas", PEDIDAS == [(dia(), dia(), ("act_1",))], PEDIDAS)
au.vuelta()
caso("un turno se revisa una sola vez", len(PEDIDAS) == 1)
PEDIDAS.clear()
a_las(23)
caso("fuera de horario no le pide nada a Facebook", PEDIDAS == [])
mundo(conj(gasto=(4,)), caidas=("act_1",))
caso("una cuenta que no respondió no se juzga", a_las(9) == [])
import reglas as _reglas                                     # noqa: E402
mundo(conj(gasto=(4,)), conj("SIN", gasto=(4,), numero=""), conj("OTRO", gasto=(4,), numero="573000000009"),
      conj("NO", gasto=(4,)))
_reglas.guardar_no_tocar(["NO"])
caso("respeta «No tocar» y los números ajenos", [x[2] for x in a_las(9)] == ["A"])
_reglas.guardar_no_tocar([])

# ---- probar ----
mundo(conj(gasto=(4,)), conj("B", gasto=(0.5,)))
n = len(au.acciones(dia(), dia()))
p = au.probar(regla("pause", ("spend", "gte", 1), ("salesCount", "eq", 0), desde="20:00"))
caso("probar dice a cuáles y por qué, y no anota nada", [x["c"]["id"] for x in p["cumplen"]] == ["A"]
     and p["cumplen"][0]["valores"] == {"spend": 4, "salesCount": 0} and [x["c"]["id"] for x in p["cerca"]] == ["B"]
     and not p["en_horario"] and len(au.acciones(dia(), dia())) == n, p)

# ---- importar ----
db.ejecutar("DELETE FROM auto_reglas")
ARCHIVO = {"version": 1, "rules": [{
    "name": "Regla inventada", "description": "x", "isActive": True, "entityType": "campaign", "tenantId": "secreto-x",
    "schedule": {"activeDays": [1, 2], "startTime": "08:00", "endTime": "09:30", "minIntervalMinutes": 15},
    "action": {"type": "duplicate", "value": 7, "duplicateCount": 2, "countries": {"remove": ["cr"]}},
    "safeguards": {"minBudget": 1, "maxBudget": 30}, "evaluationWindowDays": 2, "conditionMatch": "all",
    "conditions": [{"metric": "profitDelta", "operator": "gt", "value": 0,
                    "or": [{"metric": "spend", "operator": "gte", "value": 6}]}]},
    {"name": "Rota", "schedule": {}, "action": {}, "conditions": []}]}
res = au.importar(json.dumps(ARCHIVO).encode(), "USD")
r = au.lista_reglas()[0]
caso("importa apagada, con su moneda en el nombre", (res["nuevas"], len(res["malas"]), r["activa"], r["nombre"]) ==
     (1, 1, False, "Regla inventada [USD]"), res)
caso("conserva horario, acción, seguros y el «o»", (r["dias"], r["desde"], r["hasta"], r["cada"], r["valor"], r["copias"],
     r["quitar"], r["max"], r["ventana"], r["condiciones"][0]["o"][0]["valor"]) ==
     ([1, 2], "08:00", "09:30", 15, 7, 2, ["CR"], 30, 2, 6), r)
caso("no guarda datos de la otra plataforma", "secreto-x" not in json.dumps(db.filas("SELECT * FROM auto_reglas")))
caso("importar dos veces no repite", au.importar(json.dumps(ARCHIVO).encode(), "USD")["ya"] == 1)
caso("el juego en pesos queda aparte", au.importar(json.dumps(ARCHIVO).encode(), "COP")["nuevas"] == 1
     and {x["grupo"] for x in au.lista_reglas()} == {au.TODAS})
try:
    au.importar(b"{}", "USD")
    caso("un archivo que no sirve", False)
except ValueError:
    caso("un archivo que no sirve", True)

# ---- el cambio de una sola vez ----
db.ejecutar("DELETE FROM auto_reglas")
for n, pr in (("uno", True), ("dos", False)):
    au.activar(au.guardar(regla("pause", ("spend", "gte", 1), nombre=n)), pr)
mio = au.guardar_grupo("Mis tres cuentas", ["act_1"])
au.guardar(regla("pause", ("spend", "gte", 1), nombre="tres", grupo=mio))
au.todas_en_dolares()
ya = [(x["nombre"], x["grupo"], x["activa"]) for x in au.lista_reglas()]
caso("las que ya estaban pasan a todas las cuentas, sin encenderse", ya ==
     [("uno", au.TODAS, True), ("dos", au.TODAS, False), ("tres", mio, False)], ya)
caso("se quita el grupo por moneda y queda el propio", [g["id"] for g in au.grupos()] == [mio], au.grupos())
au.guardar({**au.lista_reglas()[0], "grupo": mio})
au.todas_en_dolares()
caso("solo lo hace una vez", au.lista_reglas()[0]["grupo"] == mio)

print(f"\n{len(malas)} fallas" if malas else "\nTodo bien")
sys.exit(bool(malas))
