"""
desde_cambio.py
Utilidad desde el último cambio de presupuesto de cada anuncio (o desde que se creó, si nunca se
le ha cambiado): ventas menos gasto, en US$. La usan la tabla, los totales y FlujoChat.

El gasto sale, en este orden:
  1. del acumulado de Facebook menos el que se guardó al hacer el cambio (exacto);
  2. si nunca tuvo cambios, de todo el acumulado (exacto);
  3. si no se guardó ese dato y el cambio fue hace pocos días, del gasto por día, contando del
     día del cambio solo la parte que quedaba (aproximado);
  4. si nada de eso se puede, no se sabe (None): nunca se muestra un 0 inventado.
"""
import threading
from datetime import datetime, timedelta

import db
import facebook_api as fb


def _parte_del_dia(inicio: datetime, ahora: datetime) -> float:
    """Qué parte del gasto del día del cambio fue después del cambio."""
    cero = inicio.replace(hour=0, minute=0, second=0, microsecond=0)
    fin = min(ahora, cero + timedelta(days=1))
    total = (fin - cero).total_seconds()
    return min(1.0, max(0.0, (fin - inicio).total_seconds() / total)) if total > 0 else 0.0


def _por_dias(dias: dict, inicio: datetime, ahora: datetime) -> float:
    d0 = inicio.strftime("%Y-%m-%d")
    return (sum(float(g or 0) for d, g in dias.items() if d > d0)
            + float(dias.get(d0) or 0) * _parte_del_dia(inicio, ahora))


def _desde_creado(a: dict, inicio: datetime) -> bool:
    try:
        creado = datetime.fromisoformat(str(a.get("fecha_creacion") or "")[:10])
    except ValueError:
        return False
    return inicio < creado + timedelta(days=2)


def calcular(anuncios, acumulado, diario, primer_dia: str, falta_acumulado, falta_diario,
             tasa, ingresos_usd, ahora, fuente="todas", completar=False) -> dict:
    """{ad_id: {"desde", "cambios", "gasto", "ventas", "ingresos", "aprox"}} en US$.
    `acumulado` {ad_id: total} y `diario` {ad_id: {día: gasto}} van en la moneda de la cuenta;
    `falta_*(anuncio)`: si su cuenta no respondió. `completar`: guarda el dato que faltaba al
    cambiar, para que siga sirviendo cuando pasen los días que se pueden calcular."""
    periodos, ventas = db.periodos_abiertos(), db.ventas_desde_cambio(fuente)
    res = {}
    for a in anuncios:
        i = str(a["ad_id"])
        p = periodos.get(i)
        inicio = db.a_fecha(p["hora_inicio"]) if p else None
        if not inicio:
            continue
        moneda = a.get("cuenta_moneda") or "USD"
        total = None if falta_acumulado(a) else float(acumulado.get(i) or 0.0)
        gasto, aprox = None, False
        if total is not None and p["gasto_snapshot"] is not None:
            gasto = max(0.0, total - float(p["gasto_snapshot"]))
        elif total is not None and p["n"] == 1 and _desde_creado(a, inicio):
            gasto = total
        elif inicio.strftime("%Y-%m-%d") >= primer_dia and not falta_diario(a):
            gasto, aprox = _por_dias(diario.get(i) or {}, inicio, ahora), True
            if completar and total is not None:
                db.completar_snapshot(p["id"], max(0.0, total - gasto))
        v = ventas.get(i) or {"num": 0, "por_moneda": {}}
        res[i] = {"desde": inicio, "cambios": p["n"] - 1,
                  "gasto": None if gasto is None else gasto * tasa(moneda),
                  "ventas": v["num"], "ingresos": ingresos_usd(v["por_moneda"], moneda),
                  "aprox": aprox}
    return res


def sumar(partes) -> dict:
    """Junta varios anuncios (un conjunto, una campaña…). Si a uno le falta el gasto, el total
    no se sabe. None si ninguno tiene datos."""
    partes = [p for p in partes if p]
    if not partes:
        return None
    sin = any(p["gasto"] is None for p in partes)
    return {"desde": max(p["desde"] for p in partes), "cambios": max(p["cambios"] for p in partes),
            "gasto": None if sin else sum(p["gasto"] for p in partes),
            "ventas": sum(p["ventas"] for p in partes),
            "ingresos": sum(p["ingresos"] for p in partes), "aprox": any(p["aprox"] for p in partes)}


def utilidad(p):
    return None if not p or p["gasto"] is None else p["ingresos"] - p["gasto"]


def guardar_acumulado(periodos: dict) -> None:
    """Guarda cuánto llevaba gastado cada anuncio al cambiarlo. `periodos` {ad_id: período nuevo}."""
    try:
        d = fb.descargar_gasto_lifetime()
        life, completo = fb.unir_partes(d["partes"], dict), not d["fallos"]
    except Exception:
        return
    for i, pid in periodos.items():
        # "No aparece" solo significa 0 si respondieron TODAS las cuentas. Si alguna falló, no se
        # guarda nada: un 0 falso contaría todo su gasto de siempre como "desde el cambio".
        if pid and (str(i) in life or (life and completo)):
            db.set_periodo_snapshot(pid, float(life.get(str(i), 0.0) or 0.0))


def guardar_acumulado_aparte(periodos: dict) -> None:
    """Lo mismo, sin hacer esperar a la pantalla."""
    if periodos:
        threading.Thread(target=guardar_acumulado, args=(dict(periodos),), daemon=True).start()
