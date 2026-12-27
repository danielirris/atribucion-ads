"""
crecer.py
Reglas para CRECER: si un conjunto tuvo N ventas nuevas desde su último cambio, subirle el
presupuesto y/o duplicarlo.

Gasta dinero, así que por defecto SOLO PROPONE: cada propuesta queda en Reglas → Crecer con un
botón. Solo si el usuario enciende "Hacerlo automáticamente" (ajuste crecer_auto) la app lo hace
sola, y siempre con estos topes:
  - el presupuesto nunca pasa del tope diario de la regla;
  - un conjunto nunca tiene más copias que las de la regla, y una copia no se vuelve a copiar;
  - entre un cambio y otro del mismo conjunto pasan las horas de la regla;
  - máximo MAX_POR_REVISION conjuntos en cada revisión;
  - nunca toca los de "No tocar" ni los que una regla de apagado está señalando;
  - si las ventas no se están leyendo bien, no propone nada.

Una regla: {"id", "nombre", "activa", "ventas", "roas", "subir", "tope", "copias", "max_copias",
            "encender", "espera_h", "cuentas": [ids], "contiene"}
Los montos (tope) van en US$ por día.
"""
import json
import uuid
from datetime import timedelta

import db
import desde_cambio
import facebook_api as fb

DEFECTO = {"nombre": "Vende: subir y duplicar", "ventas": 2, "roas": 1.5, "subir": 20, "tope": 20.0,
           "copias": 1, "max_copias": 2, "encender": False, "espera_h": 24, "cuentas": [],
           "contiene": ""}
MAX_POR_REVISION = 3
HORAS_TRAS_ERROR = 6       # si Facebook lo rechazó, no insiste en cada revisión
DIAS_VENTAS = 31           # las ventas que trae cada revisión


# --------------------------------------------------------------------------- #
#  Reglas y ajustes
# --------------------------------------------------------------------------- #
def automatico() -> bool:
    return db.get_config("crecer_auto") == "1"


def guardar_automatico(si: bool) -> None:
    db.set_config("crecer_auto", "1" if si else "0")


def nueva() -> dict:
    return {**json.loads(json.dumps(DEFECTO)), "id": "", "activa": True}


def lista() -> list:
    try:
        v = json.loads(db.get_config("crecer_lista") or "[]")
    except ValueError:
        return []
    return [r for r in v if isinstance(r, dict) and not problemas(r)] if isinstance(v, list) else []


def _guardar_lista(reglas) -> None:
    db.set_config("crecer_lista", json.dumps(reglas, ensure_ascii=False))


def guardar(regla: dict) -> None:
    todas = lista()
    if any(r["id"] == regla["id"] for r in todas):
        _guardar_lista([regla if r["id"] == regla["id"] else r for r in todas])
        # Lo propuesto con la versión anterior ya no vale: la próxima revisión lo vuelve a mirar.
        for a in db.acciones_crecer(estado="pendiente"):
            if a["regla"] == regla["id"]:
                db.actualizar_accion_crecer(a["id"], {"estado": "vencido"})
    else:
        _guardar_lista(todas + [{**regla, "id": uuid.uuid4().hex[:12]}])


def activar(regla_id: str, activa: bool) -> None:
    _guardar_lista([{**r, "activa": activa} if r["id"] == regla_id else r for r in lista()])


def borrar(regla_id: str) -> None:
    _guardar_lista([r for r in lista() if r["id"] != regla_id])
    for a in db.acciones_crecer(estado="pendiente"):
        if a["regla"] == regla_id:
            db.actualizar_accion_crecer(a["id"], {"estado": "vencido"})


def problemas(r: dict) -> list:
    """Por qué una regla no se puede guardar. [] si está bien."""
    try:
        malos = []
        if not str(r["nombre"]).strip():
            malos.append("Ponle un nombre.")
        if not 1 <= int(r["ventas"]) <= 100:
            malos.append("Las ventas nuevas van de 1 a 100.")
        if not 0 <= float(r["roas"]) <= 100 or not 0 <= int(r["espera_h"]) <= 720:
            malos.append("Revisa el ROAS y la espera.")
        if not 0 <= int(r["subir"]) <= 100:
            malos.append("Subir el presupuesto va de 0 a 100 %.")
        if not 0 <= int(r["copias"]) <= 3 or not 0 <= int(r["max_copias"]) <= 10:
            malos.append("Revisa el número de copias.")
        if int(r["subir"]) > 0 and not float(r["tope"]) > 0:
            malos.append("Pon el tope de presupuesto por día.")
        if int(r["copias"]) > 0 and int(r["max_copias"]) < int(r["copias"]):
            malos.append("El máximo de copias por conjunto no puede ser menor que las de cada vez.")
        if not int(r["subir"]) and not int(r["copias"]):
            malos.append("Elige qué hacer: subir el presupuesto, duplicar o las dos.")
        if not isinstance(r["cuentas"], list) or not isinstance(r["contiene"], str):
            malos.append("Revisa a qué conjuntos se aplica.")
        r["id"], bool(r["activa"]), bool(r["encender"])
        return malos
    except (KeyError, TypeError, ValueError):
        return ["La regla está incompleta."]


def _num(v, dec=2) -> str:
    return f"{v:,.{dec}f}".replace(",", "@").replace(".", ",").replace("@", ".")


def _ventas(n) -> str:
    return f"{n} venta{'s' if n != 1 else ''} nueva{'s' if n != 1 else ''}"


def _copias(n, encender) -> str:
    return (f"duplicarlo {n} {'vez' if n == 1 else 'veces'} "
            f"({'con la copia encendida' if encender else 'con la copia apagada'})")


def frase(r: dict) -> str:
    """Ej.: «Si un conjunto tuvo 2 ventas nuevas o más desde su último cambio y un ROAS de al
    menos 1,50x en 7 días: subirle el presupuesto 20 % (máximo 20,00 US$ al día) y duplicarlo…»"""
    donde = f" cuyo nombre o campaña contiene «{r['contiene'].strip()}»" if r["contiene"].strip() else ""
    cuentas = (f" de {len(r['cuentas'])} cuenta{'s' if len(r['cuentas']) != 1 else ''}"
               if r["cuentas"] else "")
    roas = f" y un ROAS de al menos {_num(float(r['roas']))}x en 7 días" if float(r["roas"]) else ""
    hacer = []
    if int(r["subir"]):
        hacer.append(f"subirle el presupuesto {int(r['subir'])} % "
                     f"(máximo {_num(float(r['tope']))} US$ al día)")
    if int(r["copias"]):
        hacer.append(f"{_copias(int(r['copias']), r['encender'])}, máximo {int(r['max_copias'])} "
                     "por conjunto")
    espera = (f" Entre un cambio y otro pasan al menos {int(r['espera_h'])} h."
              if int(r["espera_h"]) else "")
    return (f"Si un conjunto{cuentas}{donde} tuvo {_ventas(int(r['ventas']))} o más desde su último "
            f"cambio{roas}: {' y '.join(hacer)}.{espera}")


# --------------------------------------------------------------------------- #
#  Qué conjuntos cumplen
# --------------------------------------------------------------------------- #
def _objeto(ctx, c) -> tuple:
    """(id, nivel) de donde vive el presupuesto: el conjunto o su campaña."""
    a = ctx.por_id.get(c["ad_ids"][0]) or {}
    if a.get("budget_nivel") == "campaign" and a.get("budget_obj_id"):
        return str(a["budget_obj_id"]), "campaign"
    return c["adset_id"], "adset"


def _ids_copias(a) -> list:
    try:
        return [str(x) for x in json.loads(a["copias_ids"] or "[]")]
    except ValueError:
        return []


def evaluar(ctx, conjuntos, senalados, ahora, anteriores) -> list:
    """Las propuestas de esta revisión. No guarda ni cambia nada. `anteriores`: todas las
    acciones guardadas; `senalados`: conjuntos que una regla de apagado está señalando."""
    import reglas
    activas = [r for r in lista() if r["activa"]]
    ultima, fallo, copias, son_copia = {}, {}, {}, set()
    for a in anteriores:
        ids = _ids_copias(a)
        son_copia.update(ids)
        copias[a["adset_id"]] = copias.get(a["adset_id"], 0) + len(ids)
        cuando = db.a_fecha(a["hecho_en"] or a["creado"])
        # "haciendo": se cortó a la mitad; no se repite, porque pudo alcanzar a hacerse.
        if a["estado"] in ("hecho", "haciendo", "descartado"):
            for clave in {a["adset_id"], a["objeto"]}:
                ultima[clave] = max(cuando, ultima.get(clave, cuando))
        elif a["estado"] == "error":
            fallo[a["adset_id"]] = max(cuando, fallo.get(a["adset_id"], cuando))

    propuestas = []
    for c in conjuntos:
        if c["excluido"] or c["adset_id"] in senalados:
            continue
        if c["adset_id"] in fallo and ahora - fallo[c["adset_id"]] < timedelta(hours=HORAS_TRAS_ERROR):
            continue
        objeto, nivel = _objeto(ctx, c)
        desde = max((x for x in (c["cambio"], ultima.get(c["adset_id"]),
                                 ultima.get(objeto) if nivel == "campaign" else None) if x),
                    default=ahora - timedelta(days=DIAS_VENTAS))
        corte = db.a_texto(desde)
        ventas = sum(v["hora"] > corte for i in c["ad_ids"] for v in ctx.ventas_por_ad.get(i, ()))
        m = reglas.medir(c, "7h", ahora.date())
        util = desde_cambio.utilidad(c.get("desde_cambio"))
        for r in activas:
            if (not reglas._le_toca(r, c) or ventas < int(r["ventas"])
                    or ahora - desde < timedelta(hours=int(r["espera_h"]))
                    or (float(r["roas"]) and (m["roas"] is None or m["roas"] < float(r["roas"]) - 1e-6))):
                continue
            libres = max(0, int(r["max_copias"]) - copias.get(c["adset_id"], 0))
            n = 0 if c["adset_id"] in son_copia else min(int(r["copias"]), libres)
            if not int(r["subir"]) and not n:
                continue
            a0 = ctx.por_id.get(c["ad_ids"][0]) or {}
            propuestas.append({
                "adset_id": c["adset_id"], "nombre": c["nombre"], "cuenta": c["cuenta"],
                "cuenta_id": c["cuenta_id"], "conexion_id": c["conexion_id"],
                "objeto": objeto, "nivel": nivel, "moneda": a0.get("cuenta_moneda") or "USD",
                "tasa": c["tasa"], "regla": r["id"], "ventas": ventas, "subir": int(r["subir"]),
                "tope": float(r["tope"]), "copias": n, "encender": int(bool(r["encender"])),
                "datos": json.dumps({
                    "regla": r["nombre"], "desde": corte, "gasto": round(m["gasto"], 2),
                    "ingresos": round(m["ingresos"], 2),
                    "utilidad": None if util is None else round(util, 2),
                    "roas": round(m["roas"], 2) if m["roas"] is not None else None},
                    ensure_ascii=False)})
            break
    # Primero los que más ganan.
    propuestas.sort(key=lambda p: -(json.loads(p["datos"])["ingresos"] - json.loads(p["datos"])["gasto"]))
    return propuestas


def revisar(ctx, conjuntos, senalados, salud, ahora) -> dict:
    """Guarda las propuestas y, con el automático encendido, las hace. La llama reglas._revisar."""
    pendientes = {a["adset_id"]: a for a in db.acciones_crecer(estado="pendiente")}
    if salud["bloqueos"]:
        return {"propuestas": len(pendientes), "hechas": 0}
    nuevas = evaluar(ctx, conjuntos, set(senalados), ahora, db.acciones_crecer())
    listas, vigentes = [], {p["adset_id"] for p in nuevas}
    for c, a in pendientes.items():
        if c not in vigentes:                    # ya se cambió, se apagó o dejó de cumplir
            db.actualizar_accion_crecer(a["id"], {"estado": "vencido"})
    for p in nuevas:
        previa = pendientes.get(p["adset_id"])
        if previa:
            db.actualizar_accion_crecer(previa["id"], {**p, "creado": db.a_texto(ahora)})
            listas.append(previa["id"])
        else:
            listas.append(db.crear_accion_crecer({**p, "creado": db.a_texto(ahora),
                                                  "estado": "pendiente"}))
    hechas = 0
    if automatico():
        objetos = set()
        for i, p in list(zip(listas, nuevas))[:MAX_POR_REVISION]:
            # Dos conjuntos con el presupuesto en la misma campaña: se sube una sola vez.
            if p["objeto"] in objetos:
                continue
            objetos.add(p["objeto"])
            hechas += hacer(i, usuario="Regla automática")["ok"]
    return {"propuestas": len(nuevas) - hechas, "hechas": hechas}


# --------------------------------------------------------------------------- #
#  Hacerlo en Facebook
# --------------------------------------------------------------------------- #
def nuevo_presupuesto(actual: float, subir: int, tope_usd: float, tasa: float, moneda: str) -> float:
    """El presupuesto después de subirlo, sin pasar del tope. Nunca devuelve menos que el actual."""
    dec = 0 if fb._offset_moneda(moneda) == 1 else 2
    tope = tope_usd / tasa if tasa else actual
    paso = 10 ** dec
    # El tope se redondea hacia abajo: nunca se pasa ni por un centavo.
    return max(actual, min(round(actual * (1 + subir / 100), dec), int(tope * paso + 1e-6) / paso))


def _anuncios_del_objeto(a) -> list:
    campo = "campaign_id" if a["nivel"] == "campaign" else "adset_id"
    return [x for x in db.obtener_anuncios(solo_activos=False)
            if str(x.get(campo) or "") == a["objeto"]]


def hacer(accion_id: int, usuario: str = "") -> dict:
    """Sube el presupuesto y duplica. Devuelve {"ok", "texto"}. Una propuesta se hace una sola
    vez, aunque dos personas toquen el botón al tiempo."""
    a = db.accion_crecer(accion_id)
    if not a or not db.reclamar_accion_crecer(accion_id):
        return {"ok": False, "texto": "Esa propuesta ya no está pendiente."}

    def fin(estado, texto, **mas):
        db.actualizar_accion_crecer(accion_id, {"estado": estado, "resultado": texto,
                                                "hecho_en": db.a_texto(db.ahora()), **mas})
        return {"ok": estado == "hecho", "texto": texto}

    subio, partes = False, []
    try:
        anuncios = _anuncios_del_objeto(a)
        cambio = db.ultimo_cambio_presupuesto([x["ad_id"] for x in anuncios]) if anuncios else None
        if cambio and cambio > a["creado"]:
            return fin("vencido", "Su presupuesto ya se cambió después de esta propuesta.")
        leido = fb.leer_presupuesto(a["objeto"], a["nivel"], a["conexion_id"], a["moneda"])
        actual, nuevo = leido, None
        if a["subir"]:
            if not leido:
                return fin("error", "No se pudo leer su presupuesto diario en Facebook. No se cambió nada.")
            nuevo = nuevo_presupuesto(leido, a["subir"], a["tope"], a["tasa"], a["moneda"])
            if nuevo > leido:
                r = fb.actualizar_presupuesto(a["objeto"], a["nivel"], nuevo, a["conexion_id"],
                                              a["moneda"])
                if not r["ok"]:
                    return fin("error", f"Facebook no aceptó el presupuesto: {r['error']} "
                                        "No se cambió nada.")
                subio = True
                partes.append(f"Presupuesto de {_num(leido)} a {_num(nuevo)} {a['moneda']} al día.")
                db.actualizar_accion_crecer(accion_id, {"antes": leido, "despues": nuevo})
                desde_cambio.guardar_acumulado_aparte(
                    {x["ad_id"]: db.cambiar_periodo(x["ad_id"], nuevo) for x in anuncios})
                db.registrar_bitacora(
                    "presupuesto", nombre=str(a["nombre"] or "")[:120], obj_id=a["objeto"],
                    nivel=a["nivel"], cuenta=a["cuenta"], valor_anterior=leido, valor_nuevo=nuevo,
                    detalle=json.dumps({"accion": "subió", "ventas_nuevas": a["ventas"],
                                        **json.loads(a["datos"])}, ensure_ascii=False),
                    usuario=usuario or None)
            else:
                partes.append("El presupuesto ya está en el tope de la regla.")
        ids = []
        if a["copias"]:
            # La copia empieza con el presupuesto que tenía el original antes de subirlo, y
            # tampoco pasa del tope.
            base = actual or 0.0          # 0: Facebook copia el que tenga el original
            if a["subir"] and a["tasa"]:
                base = min(base, a["tope"] / a["tasa"])
            r = fb.duplicar_objeto("adset", a["adset_id"], a["copias"], base,
                                   activar=bool(a["encender"]), conexion_id=a["conexion_id"],
                                   cuenta_id=a["cuenta_id"], cuenta_nombre=a["cuenta"],
                                   moneda=a["moneda"])
            ids = [str(x["id"]) for x in r["exitosas"] if x.get("id")]
            db.actualizar_accion_crecer(accion_id, {"copias_ids": json.dumps(ids)})
            # Solo se encienden las que se comprobó que quedaron con el WhatsApp del original.
            for encendidas, que in ((True, "encendida"), (False, "apagada")):
                n = sum(bool(x.get("encendida")) is encendidas for x in r["exitosas"] if x.get("id"))
                if n:
                    partes.append(f"{n} copia{'s' if n != 1 else ''} {que}{'s' if n != 1 else ''}.")
            partes += list(dict.fromkeys(m for x in r["exitosas"] for m in x.get("avisos") or []))
            motivos = [r["error_global"]] if r["error_global"] else [f["error"] for f in r["fallidas"]]
            motivos += [e for x in r["exitosas"] for e in x.get("anuncios_fallidos") or []]
            if motivos:
                partes.append(f"Algo no se pudo copiar: {motivos[0]}")
        # Sin subir ni copiar por estar en los topes también es "hecho": no hay que repetirlo.
        fallo_todo = a["copias"] and not ids and not subio
        return fin("error" if fallo_todo else "hecho", " ".join(partes) or "No había nada que cambiar.")
    except Exception as e:
        # Sin str(e): podría traer direcciones o la clave. Si alcanzó a subir, queda como hecho.
        texto = " ".join([*partes, f"Se cortó por un error ({type(e).__name__}). Revísalo en Facebook."])
        return fin("hecho" if subio else "error", texto)


def descartar(accion_id: int) -> None:
    """No hacerlo: el conteo de ventas nuevas empieza otra vez desde ahora."""
    if db.reclamar_accion_crecer(accion_id):
        db.actualizar_accion_crecer(accion_id, {"estado": "descartado",
                                                "hecho_en": db.a_texto(db.ahora())})
