"""Las reglas de cada hora en SIMULACIÓN, con reloj y datos inventados: no usa internet ni la base
real. Correr: python pruebas/prueba_horarias.py"""
import os
import sys
import tempfile
from datetime import datetime, timedelta

os.environ["STORAGE_ROOT"] = tempfile.mkdtemp()
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import db                          # noqa: E402
import facebook_api as fb          # noqa: E402
import flujochat_source as fs      # noqa: E402
import horarias as h               # noqa: E402

RELOJ = [datetime(2026, 12, 28, 0, 0, 5)]
db.ahora = lambda: RELOJ[0]
fs.enviar_reglas = lambda d: True
fb._dormir = lambda s: None


def prohibido(*a, **k):
    raise AssertionError("¡La simulación tocó Facebook!")


for _f in ("cambiar_estado", "actualizar_presupuesto", "copia_exacta", "leer_conjunto", "duplicar_objeto"):
    setattr(fb, _f, prohibido)

MUNDO = {}


def conj(ident="A", **x):
    c = dict(id=ident, nombre=f"Conjunto {ident}", cuenta="Cuenta 1", cuenta_id="act_1", conexion_id=1,
             moneda="USD", tasa=1.0, producto="VELAS", numero="5213300002222", activo=True, leido=True,
             ads=[f"ad-{ident}"], campana_id="c1", cbo=False, gasto=0.0, conv=0, ventas=0, ingresos=0.0,
             ventas_ayer=0, presupuesto=5.0)
    c.update(x)
    return c


def leer(aj, ahora):
    cs = [dict(c) for c in MUNDO["conjuntos"]]
    act = {}
    for c in cs:
        if c["activo"]:
            act.setdefault(c["producto"], []).append(c["id"])
    return dict(conjuntos=cs, fallos=list(MUNDO.get("fallos", [])), ventas_ok=MUNDO.get("ventas_ok", True),
                sin_revisar=[], gasto_cuentas=MUNDO.get("cuentas", {"Cuenta 1": sum(c["gasto"] for c in cs)}),
                gasto_productos={"VELAS": sum(c["gasto"] for c in cs)}, activos=act, sin_anuncio=0)


LEER_DE_VERDAD, h.leer_datos = h.leer_datos, leer


def nuevo(hora=9, **aj):
    db.init_db()
    for t in ("hr_corridas", "hr_acciones", "hr_copias", "hr_avisos"):
        db.ejecutar(f"DELETE FROM {t}")
    db.ejecutar("DELETE FROM config_kv WHERE clave LIKE 'hr_%'")
    RELOJ[0] = datetime(2026, 12, 28, hora, 0, 5) - timedelta(hours=1)
    MUNDO.clear()
    assert h.guardar(cuentas=["act_1"], productos=["VELAS"], **{"desde_hora": 0, **aj}) == []


def corrida(hora, *conjuntos, seg=5, **mas):
    """Hace la corrida de esa hora. Devuelve [(regla, acción, antes, después)]."""
    RELOJ[0] = datetime(2026, 12, 28, hora, 0, seg)
    MUNDO.clear()
    MUNDO.update(conjuntos=conjuntos, **mas)
    h.vuelta()
    r = db.filas("SELECT * FROM hr_acciones WHERE hora = ? AND estado = 'ok'", [f"2026-12-28T{hora:02d}:00:00"])
    return [(a["regla"], a["accion"], a["antes"], a["despues"]) for a in r]


def avisos(que=""):
    return [a["texto"] for a in db.filas("SELECT * FROM hr_avisos ORDER BY rowid") if que in a["clave"]]


def copias():
    return db.filas("SELECT * FROM hr_copias")


BIEN = []


def caso(n, dato, ok, resultado):
    BIEN.append(bool(ok))
    print(f"{'✅' if ok else '❌'} {n} · {dato} → {resultado}")


APAGA1, APAGA3 = [("1", "apagar", None, None)], [("3", "apagar", None, None)]


def casos_13():
    nuevo(); r = corrida(9, conj(gasto=1.20, conv=1.20 / .95))
    caso(1, "Gastó 1,20 · conversación 0,95 · sin ventas", r == APAGA1, r)
    nuevo(); r = corrida(9, conj(gasto=.90, conv=.90 / 1.10))
    caso(2, "Gastó 0,90 · conversación 1,10", r == [], r)
    nuevo(); r = corrida(14, conj(gasto=1.90, conv=2, ventas=1, ingresos=3.80))
    caso(3, "Conversación 0,95 · ROAS 2,0", r == [], r)
    nuevo(); r = corrida(9, conj(gasto=4.75, conv=5, ventas_ayer=1)); r2 = corrida(10, conj(gasto=5.10, conv=5, ventas_ayer=1))
    caso(4, "Conversación 0,95 · vendió ayer · 4,75 y luego 5,10", r == [] and r2 == APAGA3, (r, r2))
    nuevo(); r = corrida(9, conj(gasto=2.40, conv=4.8))
    caso(5, "Gastó 2,40 · conversación 0,50 · sin ventas", r == APAGA3, r)
    nuevo(); r = [corrida(9, conj(gasto=2.40, conv=2)), corrida(10, conj(gasto=2.40, conv=2)),
                  corrida(11, conj(gasto=2.40, conv=2)),
                  corrida(12, conj(gasto=2.40, conv=2, ventas=1, ingresos=2)),
                  corrida(13, conj(gasto=2.60, conv=2, ventas=1, ingresos=2)),
                  corrida(14, conj(gasto=2.60, conv=2, ventas=2, ingresos=9))]
    caso(6, "Apagado 9:00, vende 11:30, se vuelve a apagar y vende otra vez",
         r == [APAGA1, [], [], [("2", "rescatar", None, None)], APAGA1, []], r)
    nuevo(10); a = conj(gasto=2, conv=4, ventas=1, ingresos=4); r = corrida(10, a)
    cs = copias()
    caso(7, "ROAS 2,0 a las 10:00 con 5", r == [("4", "subir", 5.0, 10.0)] and len(cs) == 4
         and cs[3]["nombre"] == "Conjunto A · copia 4 · 28/12", (r, [c["nombre"] for c in cs]))
    r = corrida(11, a)
    caso(8, "El mismo a las 11:00", r == [("4", "subir", 10.0, 50.0)] and len(copias()) == 4, (r, f"{len(copias())} copias"))
    r = [corrida(12, a), corrida(15, a)]
    nuevo(12); r.append(corrida(12, conj(gasto=2, conv=4, ventas=1, ingresos=4)))
    caso(9, "ROAS 2,0 a las 12:00 o después", r == [[], [], []] and not copias(), r)
    nuevo(); r = [corrida(9, conj(gasto=2, conv=4, ventas=1, ingresos=4)),
                  corrida(10, conj(gasto=3, conv=8, ventas=1, ingresos=4)),
                  corrida(11, conj(gasto=5.20, conv=12, ventas=1, ingresos=4)),
                  corrida(12, conj(gasto=5.4, conv=12, ventas=1, ingresos=4))]
    caso(10, "Subió a las 9:00; a las 11:00 van 3,20 sin ventas", r[1:] == [[], [("4B", "bajar", 10.0, 5.0)], []], r)
    nuevo(); bien, malo = conj("A", gasto=2, conv=4, ventas=1, ingresos=4), conj("B", gasto=2.4, conv=9)
    perdido = conj("C", cuenta_id="act_2", leido=False)
    r = corrida(9, bien, malo, perdido, fallos=["Facebook no entregó el gasto de Cuenta 2: token vencido"])
    r2 = corrida(10, bien); r3 = corrida(11, bien)
    caso(11, "Falla Facebook a las 9; 10:00 sale bien; 11:00", r == APAGA3 and r2 == []
         and r3 == [("4", "subir", 5.0, 10.0)] and len(avisos("falla")) == 1, (r, r2, r3, avisos("falla")[0].split("\n")[1]))
    nuevo(); a = conj()
    corrida(9, a, cuentas={"Cuenta 1": 399}); n0 = len(avisos("gasto"))
    corrida(10, a, cuentas={"Cuenta 1": 300, "Cuenta 2": 101}); corrida(11, a, cuentas={"Cuenta 1": 450})
    n1 = len(avisos("gasto")); corrida(12, a, cuentas={"Cuenta 1": 505})
    caso(12, "Gasto total 399, 401, 450 y 505", (n0, n1, len(avisos("gasto"))) == (0, 1, 2), avisos("gasto")[0].split("\n")[0])
    nuevo(); corrida(9, conj(gasto=.5, conv=2)); corrida(10, conj(gasto=2.4, conv=9)); corrida(11, conj(gasto=2.4, conv=9))
    caso(13, "Un producto queda sin conjuntos encendidos", len(avisos("sin:")) == 1, avisos("sin:")[0].replace("\n", " / "))


def huecos():
    print("\nLos 8 huecos")
    nuevo(); r = corrida(9, conj(gasto=9, conv=1), ventas_ok=False, fallos=["No se pudieron leer las ventas de FlujoChat"])
    caso("H1", "No se leen las ventas", r == [] and "Tampoco se apaga nada" in avisos("falla")[0], r)
    nuevo(); corrida(9, conj(gasto=2.4, conv=2)); r = corrida(10, conj(gasto=2.6, conv=2, ventas=1, ingresos=2)); r2 = corrida(11, conj(gasto=2.6, conv=2, ventas=1, ingresos=2))
    caso("H2", "Rescatado con ROAS bajo", r == [("2", "rescatar", None, None)] and r2 == APAGA1, (r, r2))
    nuevo(6); v = dict(ventas=1, ingresos=20); r = [corrida(6, conj(gasto=2, conv=9, **v)), corrida(7, conj(gasto=3, conv=9, ventas=1, ingresos=4)),
                corrida(8, conj(gasto=5.5, conv=20, **v)), corrida(9, conj(gasto=6, conv=20, **v)), corrida(10, conj(gasto=6, conv=20, ventas=2, ingresos=40))]
    caso("H3", "Frenado no vuelve a subir hasta otra venta", [x[0][:2] if x else None for x in r]
         == [("4", "subir"), None, ("4B", "bajar"), None, ("4", "subir")], r)
    caso("H4", "Freno en la segunda corrida aunque pasen 2 h y segundos", r[2] == [("4B", "bajar", 10.0, 5.0)], r[2])
    nuevo(6); r = [corrida(6, conj(gasto=2, conv=9, **v)), corrida(7, conj(gasto=2, conv=9, **v)), corrida(8, conj(gasto=2.5, conv=9, **v)), corrida(9, conj(gasto=5.9, conv=20, **v))]
    caso("H4b", "Subió 6:00 (5→10) y 7:00 (10→50); la de 7:00 falla", r[3] == [("4B", "bajar", 50.0, 10.0)], r)
    nuevo(); r = corrida(9, conj(gasto=2, conv=4, ventas=1, ingresos=4, cbo=True)); r2 = corrida(10, conj(gasto=2.4, conv=2, cbo=True))
    caso("H7", "Presupuesto en la campaña: no escala, sí se apaga", r == [] and r2 == APAGA1, (r, r2))
    ok = [h.antes_del_limite(datetime(2026, 12, 28, *t)) for t in ((0, 0, 0), (11, 59, 0), (11, 59, 40), (12, 0, 0), (23, 0, 0))]
    caso("H8", "Reloj a las 0:00, 11:59:00, 11:59:40, 12:00 y 23:00", ok == [True, True, False, False, False], ok)


def seguridad():
    print("\nSeguridad y reloj")
    a = conj(gasto=2, conv=4, ventas=1, ingresos=4)
    nuevo(); corrida(9, conj()); r = corrida(11, a); r2 = corrida(12, a)
    caso("S1", "La de las 10:00 no corrió", r == [] and len(avisos("perdida")) == 1 and not h.bloqueo(), avisos("perdida")[0].split("\n")[0])
    nuevo(); RELOJ[0] = datetime(2026, 12, 28, 9, 25); MUNDO.update(conjuntos=[a]); h.vuelta(); r2 = corrida(10, a)
    caso("S2", "Corre a las 9:25 en vez de las 9:00", not db.filas("SELECT 1 FROM hr_acciones WHERE hora LIKE '%T09%'") and len(r2) == 1
         and "(tarde)" in avisos("corrida")[0], avisos("perdida")[0].split("\n")[0])
    nuevo(); corrida(9, a); n = len(copias()); h.correr(datetime(2026, 12, 28, 9)); h.vuelta()
    caso("S3", "Se repite la misma corrida", len(copias()) == n == 4 and len(db.filas("SELECT 1 FROM hr_acciones")) == 1, f"{n} copias, 1 subida")
    nuevo(); corrida(9, a); db.ejecutar("UPDATE hr_corridas SET estado='corriendo', proceso='otro'"); h.vuelta()
    caso("S4", "El servidor se reinicia a mitad de corrida", len(copias()) == 4 and len(db.filas("SELECT 1 FROM hr_acciones")) == 1 and "se cortó" in avisos("perdida")[0], avisos("perdida")[0].split("\n")[0])
    nuevo(); de = h.leer_datos
    def rompe(*_): raise ValueError("token=EAAsecreto")
    h.leer_datos = rompe; r = corrida(9); h.leer_datos = de; r2 = corrida(10, a); r3 = corrida(11, a)
    caso("S5", "La corrida se rompe", r == r2 == [] and len(r3) == 1 and "secreto" not in str(avisos()), avisos("falla")[0].split("\n")[0])
    nuevo(pausadas=True); r = corrida(9, a)
    caso("S6", "Reglas pausadas", r == [] and not avisos() and h.proxima() is None, "no corre ni avisa")
    nuevo(encendidas={**{x: True for x in h.REGLAS}, "4": False}); r = corrida(9, a)
    caso("S7", "Regla 4 apagada", r == [], r)
    nuevo(); nombre = h.nombre_copia("Velas · copia 2 · 27/12", 3, datetime(2026, 12, 28))
    caso("S8", "Copia de una copia", nombre == "Velas · copia 3 · 28/12", nombre)
    e = [h.siguiente_escalon(x, h.ajustes()) for x in (4.95, 5, 7, 10, 49, 50, 80)]
    caso("S9", "Escalones desde 4,95 · 5 · 7 · 10 · 49 · 50 · 80", e == [10, 10, 10, 50, None, None, None], e)
    caso("S10", "Números que no valen", all((h.guardar(margen=0), h.guardar(escalones=[10, 5]), h.guardar(tope=30), h.guardar(copias=99))), "no se guardan")
    caso("S11", "Errores de Facebook sin claves", h.limpio("Falló https://graph/x?access_token=EAAB123 access_token=EAAB12345678901234567890123456789012") == "Falló", "limpio")


def horario():
    print("\nHorario: desde las 7:00 AM")
    malo = conj(gasto=2.4, conv=2)
    caso("T0", "Sin tocar nada, el horario es desde las 7", h.DEFECTO["desde_hora"] == 7, "7:00 AM")
    nuevo(0, desde_hora=7); r = [corrida(x, malo) for x in (0, 3, 6)]
    caso("T1", "A las 0:00, 3:00 y 6:00", r == [[], [], []] and not avisos() and h.proxima().hour == 7
         and not db.filas("SELECT 1 FROM hr_corridas"), "descansa y no avisa")
    vende = conj("B", gasto=2, conv=4, ventas=1, ingresos=4)
    r = corrida(7, malo, vende)
    caso("T2", "A las 7:00", r == [*APAGA1, ("4", "subir", 5.0, 10.0)] and not h.bloqueo() and not avisos("perdida"), r)
    RELOJ[0] = datetime(2026, 12, 28, 23, 5); db.ejecutar("DELETE FROM hr_corridas")
    db.ejecutar("INSERT INTO hr_corridas (hora, estado, resumen) VALUES ('2026-12-28T23:00:00', 'ok', '')")
    p = h.proxima(); RELOJ[0] = datetime(2026, 12, 29, 7, 0, 5); MUNDO.update(conjuntos=[malo]); h.vuelta()
    caso("T3", "De las 11:00 PM a las 7:00 AM del otro día", p == datetime(2026, 12, 29, 7) and not avisos("perdida")
         and h.corrida(datetime(2026, 12, 29, 7))["estado"] == "ok", "no marca horas perdidas")
    RELOJ[0] = datetime(2026, 12, 30, 9, 0, 5); h.vuelta()
    caso("T4", "Si de verdad falla, solo cuenta desde las 7", len(db.filas(
        "SELECT 1 FROM hr_corridas WHERE estado = 'perdida' AND hora LIKE '2026-12-30%'")) == 2, "7:00 y 8:00")
    nuevo(1, desde_hora=7); RELOJ[0] = datetime(2026, 12, 28, 4, 30); h.guardar(desde_hora=0); p = h.proxima()
    r = corrida(5, malo)
    caso("T5", "Pasar a corrido a las 4:30 AM", p.hour == 5 and r == APAGA1 and not avisos("perdida"), r)


if __name__ == "__main__":
    print("Tus 13 casos (en simulación)")
    casos_13(); huecos(); seguridad(); horario()
    nuevo(10); corrida(10, conj("A", gasto=2.4, conv=2), conj("B", gasto=2, conv=4, ventas=1, ingresos=4), conj("C"))
    print("\nEl aviso de Telegram queda así:\n\n" + avisos("corrida")[0])
    print(f"\n{sum(BIEN)} de {len(BIEN)} bien")
    sys.exit(not all(BIEN))
