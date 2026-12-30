"""
preparacion.py
Lo que Meta todavía está preparando, revisando o rechazó: campañas, conjuntos y anuncios.

La tabla del Dashboard sale de los anuncios que Meta ya terminó. Aquí se anota lo demás desde el
primer momento: una copia se guarda ANTES de pedírsela a Meta, y con ella sus conjuntos y anuncios.
Cada minuto se le pregunta a Meta solo por lo que sigue pendiente, 50 por solicitud, y cada 5
minutos se buscan campañas y conjuntos nuevos hechos directamente en Facebook.

Solo lee de Meta. No enciende, no apaga, no borra y no cambia presupuestos.
"""
import json
import re
import threading
import time
import uuid
from datetime import datetime, timedelta
from typing import Optional

import db

NIVELES = ("campaign", "adset", "ad")
CREANDO, FALLO = "CREANDO", "FALLO"
_ALISTANDO = {CREANDO, "IN_PROCESS"}
_REVISION = {"PENDING_REVIEW", "PREAPPROVED"}
_PROBLEMA = {FALLO, "WITH_ISSUES", "DISAPPROVED", "PENDING_BILLING_INFO"}
PENDIENTES = _ALISTANDO | _REVISION
PROBLEMAS = _PROBLEMA - {FALLO}
_BORRADOS = {"DELETED", "ARCHIVED"}

CADA = 60               # segundos entre revisiones de lo pendiente
CALMA_MIN, CALMA_CADA = 60, 5      # pasada la primera hora, cada 5 minutos: una revisión puede durar un día
PROBLEMA_CADA = 30      # minutos: lo rechazado cambia poco
BUSCAR_CADA, BUSCAR_NOCHE = 5, 15  # minutos entre búsquedas de lo hecho en Facebook
PERDIDA_MIN = 15        # una copia sin id más vieja que esto se quedó a medias
VISIBLE_HORAS = 24      # cuánto se sigue viendo arriba lo que ya terminó
PROBLEMA_DIAS = 7
LOTE = 50

FORMAS = 3              # maneras de pedir «lo creado hace poco» (ver _campos_recientes)
_FORMA = [0]            # la primera que Meta aceptó
_ESPERA: dict = {}      # {conexión: hasta cuándo no se le pregunta, porque llegó a su límite}

_LOCK = threading.Lock()
_BUSCADO = {"ts": 0.0}
_PARAR = threading.Event()
_HILO = None


def sin_fallar(fn, *args, **datos):
    """Anotar nunca puede dañar lo que se está haciendo en Meta."""
    try:
        return fn(*args, **datos)
    except Exception as e:
        print(f"[preparacion] no se pudo anotar ({type(e).__name__})", flush=True)
        return None


# --------------------------------------------------------------------------- #
#  En palabras
# --------------------------------------------------------------------------- #
def etiqueta(estado: Optional[str]) -> tuple:
    """(clase, texto). La clase da el color: "morado", "azul", "rojo", "ok" o "off"."""
    e = str(estado or "").upper()
    if e in _ALISTANDO:
        return "morado", "En alistamiento"
    if e in _REVISION:
        return "azul", "En revisión"
    if e in _PROBLEMA:
        return "rojo", {FALLO: "No se pudo duplicar", "DISAPPROVED": "Rechazada por Meta",
                        "PENDING_BILLING_INFO": "Falta el medio de pago"}.get(e, "Con problemas")
    return ("ok", "Activa") if e == "ACTIVE" else ("off", "En pausa")


_POR_DEFECTO = {
    "DISAPPROVED": "Meta la rechazó y no dijo por qué. Ábrela en Facebook para ver el detalle.",
    "PENDING_BILLING_INFO": "La cuenta publicitaria no tiene un medio de pago válido.",
    "WITH_ISSUES": "Meta encontró un problema y no dijo cuál. Ábrela en Facebook para ver el detalle.",
}


def _textos(valor) -> list:
    """Los textos de `ad_review_feedback`, vengan como vengan."""
    if isinstance(valor, str):
        return [valor]
    if isinstance(valor, list):
        return [t for v in valor for t in _textos(v)]
    if isinstance(valor, dict):
        return [t for k, v in valor.items()
                for t in ([f"{k}: {v}"] if isinstance(v, str) and not str(k).isdigit() else _textos(v))]
    return []


def motivo_de(obj: dict) -> str:
    """Lo que dice Meta del problema; si no lo dice, una explicación sencilla del estado."""
    estado = str(obj.get("effective_status") or "")
    partes = []
    for p in obj.get("issues_info") or []:
        p = dict(p)
        partes.append(": ".join(dict.fromkeys(
            str(x) for x in (p.get("error_summary"), p.get("error_message")) if x)))
    partes += _textos(obj.get("ad_review_feedback"))
    texto = " · ".join(dict.fromkeys(x for x in partes if x))
    return limpio(texto) if texto else _POR_DEFECTO.get(estado, "")


def limpio(texto) -> str:
    """Un error de conexión puede traer la dirección con la clave: no se guarda ni se muestra."""
    texto = str(texto or "")
    if "access_token" in texto or "://" in texto or "HTTPSConnection" in texto:
        return "No hubo conexión con Facebook. Revisa allá si quedó creada."
    return texto[:400]


# --------------------------------------------------------------------------- #
#  Anotar
# --------------------------------------------------------------------------- #
def _hoy() -> str:
    return db.a_texto(db.ahora())


def filas(donde: str = "1 = 1", valores=()) -> list:
    return db.filas(f"SELECT * FROM preparacion WHERE {donde} ORDER BY creado DESC", valores)


def anotar(id_: str, nivel: str, nombre, estado: str, **datos) -> None:
    """Guarda o actualiza. Lo que no se sabe (None) no borra lo que ya había. `creado` y `fallo` se
    conservan; `listo` es cuándo dejó de estar pendiente."""
    ahora = _hoy()
    campos = ("origen_id", "origen", "conexion_id", "cuenta_id", "cuenta", "campaign_id", "adset_id", "por")
    listo = None if estado in PENDIENTES else ahora
    motivo = datos.get("motivo") or None
    db.ejecutar(
        f"""INSERT INTO preparacion (id, nivel, nombre, estado, motivo, {', '.join(campos)}, creado, visto, listo)
            VALUES (?, ?, ?, ?, ?, {', '.join('?' * len(campos))}, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET nombre = COALESCE(excluded.nombre, nombre),
                estado = excluded.estado, motivo = excluded.motivo, visto = excluded.visto,
                {', '.join(f'{c} = COALESCE(excluded.{c}, {c})' for c in campos)},
                listo = CASE WHEN excluded.listo IS NULL THEN NULL ELSE COALESCE(listo, excluded.listo) END""",
        [str(id_), nivel, nombre, estado, motivo, *(datos.get(c) for c in campos), ahora,
         datos.get("visto"), listo])


def pedir_copias(nivel: str, obj_id, cuantas, conexion_id, cuenta_id, cuenta) -> list:
    """Una ficha por copia, antes de llamar a Meta. Devuelve sus ids provisionales, en orden."""
    campo, de = {"ad": ("ad_id", "nombre"), "adset": ("adset_id", "adset_nombre")}.get(
        nivel, ("campaign_id", "campaign_nombre"))
    orig = next((a for a in db.obtener_anuncios(solo_activos=False)
                 if str(a.get(campo) or "") == str(obj_id)), {})
    origen, ids = orig.get(de) or str(obj_id), []
    for n in range(1, max(1, min(int(cuantas), 10)) + 1):
        ids.append(f"pend:{uuid.uuid4().hex[:12]}")
        anotar(ids[-1], nivel, f"{origen} — copia {n}", CREANDO, origen_id=str(obj_id), origen=origen,
               conexion_id=conexion_id, cuenta_id=cuenta_id, cuenta=cuenta,
               campaign_id=orig.get("campaign_id") if nivel != "campaign" else None,
               adset_id=orig.get("adset_id") if nivel == "ad" else None)
    return ids


def creada(fichas, n: int, meta_id, nombre=None) -> None:
    """Meta ya dio el id de la copia número `n`: su ficha pasa a ser esa campaña, conjunto o anuncio."""
    if n > len(fichas):
        return
    ficha, fichas[n - 1] = fichas[n - 1], str(meta_id)
    # REPLACE: la búsqueda pudo encontrarla un instante antes; gana la ficha, que sabe de dónde salió.
    db.ejecutar("UPDATE OR REPLACE preparacion SET id = ?, nombre = COALESCE(?, nombre), "
                "estado = 'IN_PROCESS', fallo = NULL, listo = NULL WHERE id = ?", [str(meta_id), nombre, ficha])


def adentro(nivel: str, meta_id, nombre, **datos) -> None:
    """Un conjunto o un anuncio que se acaba de crear."""
    if meta_id:
        anotar(str(meta_id), nivel, nombre, "IN_PROCESS", **datos)


def fallo(id_, motivo) -> None:
    """No se pudo crear, o quedó a medias."""
    db.ejecutar("UPDATE preparacion SET fallo = ?, listo = COALESCE(listo, ?), estado = "
                "CASE WHEN id LIKE 'pend:%' THEN 'FALLO' ELSE estado END WHERE id = ?",
                [limpio(motivo) or "Meta no dijo por qué.", _hoy(), str(id_)])


def cerrar(fichas, res: dict) -> None:
    """Terminó de duplicar: lo que no quedó, o quedó incompleto, se marca con su motivo."""
    razones = [x.get("error") for x in res.get("fallidas") or []]
    if res.get("error_global"):
        razones.append(res["error_global"])
    hechas = {str(x.get("id") or x.get("ad_id")): x for x in res.get("exitosas") or []}
    for id_ in fichas:
        x = hechas.get(id_)
        if x:
            if x.get("anuncios_fallidos"):
                fallo(id_, "No se copiaron todos los anuncios. "
                      + " · ".join(dict.fromkeys(x["anuncios_fallidos"])))
        elif razones:
            fallo(id_, razones.pop(0))
        else:                       # se detuvo antes de pedirla: a Meta nunca le llegó
            olvidar(id_)


def olvidar(id_) -> None:
    db.ejecutar("DELETE FROM preparacion WHERE id = ?", [str(id_)])


def copias_recientes(origen_id, horas: int = 24) -> list:
    """Las copias de ese original pedidas hace poco y que no fallaron, la última primero."""
    desde = db.a_texto(db.ahora() - timedelta(hours=horas))
    return filas("origen_id = ? AND creado >= ? AND estado <> 'FALLO'", [str(origen_id or ""), desde])


def _nombres() -> dict:
    """{id: nombre} de todo lo conocido, para decir de cuál es copia."""
    n = {}
    for a in db.obtener_anuncios(solo_activos=False):
        for i, k in (("ad_id", "nombre"), ("adset_id", "adset_nombre"), ("campaign_id", "campaign_nombre")):
            if a.get(i) and a.get(k):
                n[str(a[i])] = a[k]
    return n


_FUENTE = {"campaign": "source_campaign_id", "adset": "source_adset_id", "ad": "source_ad_id"}


def _guardar(nivel: str, o: dict, con=None, cta=None, nombres=None, completo=True) -> bool:
    """Lo que Meta dijo de un objeto. True si cambió de estado. `completo=False`: faltan el motivo y de
    dónde se copió, así que la próxima revisión lo vuelve a preguntar."""
    i, estado = str(o.get("id") or ""), str(o.get("effective_status") or "")
    if not i or not estado:
        return False
    antes = next(iter(filas("id = ?", [i])), None)
    if estado in _BORRADOS or o.get("status") in _BORRADOS:
        olvidar(i)
        return bool(antes)
    origen = str(o.get(_FUENTE[nivel]) or "0")
    origen = origen if origen != "0" else None
    if origen and nombres is None:
        nombres = _nombres()
    anotar(i, nivel, o.get("name"), estado, motivo=motivo_de(o) if estado in _PROBLEMA else None,
           visto=_hoy() if completo else None, conexion_id=(con or {}).get("id"), cuenta_id=(cta or {}).get("act_id"),
           cuenta=(cta or {}).get("name"), campaign_id=o.get("campaign_id"), adset_id=o.get("adset_id"),
           origen_id=origen, origen=(nombres or {}).get(origen))
    return not antes or antes["estado"] != estado


def _reciente(o: dict, desde: float) -> bool:
    try:
        return datetime.fromisoformat(re.sub(r"([+-]\d\d)(\d\d)$", r"\1:\2", str(o.get("created_time")))
                                      ).timestamp() >= desde
    except ValueError:
        return False


def del_listado(con: dict, cta: dict, ads: list, conocidos: dict) -> None:
    """La lista completa de anuncios de una cuenta (cada 30 min): anota los que Meta prepara o revisa
    y los que tienen problemas, y pone al día los que ya se seguían. Un rechazo viejo no se anuncia
    arriba: solo si el anuncio es de esta semana o estaba encendido. `conocidos`: {id: encendido}."""
    seguidos, semana = por_id(), time.time() - PROBLEMA_DIAS * 86400
    for ad in ads:
        i, estado = str(ad.get("id")), str(ad.get("effective_status") or "")
        nuevo = estado in PENDIENTES or estado in PROBLEMAS and (_reciente(ad, semana) or conocidos.get(i))
        if i in seguidos:
            if seguidos[i]["estado"] != estado:
                _guardar("ad", ad, con, cta, nombres={}, completo=False)
        elif nuevo:
            _guardar("ad", ad, con, cta, nombres={}, completo=False)


# --------------------------------------------------------------------------- #
#  Preguntarle a Meta
# --------------------------------------------------------------------------- #
_CAMPOS = {
    "campaign": "id,name,status,effective_status,issues_info,source_campaign_id",
    "adset": "id,name,status,effective_status,issues_info,source_adset_id,campaign_id",
    "ad": "id,name,status,effective_status,issues_info,ad_review_feedback,source_ad_id,adset_id,campaign_id",
}


def _codigo(e) -> Optional[int]:
    try:
        return int(e.api_error_code())
    except Exception:
        return None


def _leer(api, nivel: str, ids: list) -> dict:
    """{id: datos}. Si uno ya no existe Meta rechaza el lote entero: se parte hasta dar con él, y ese
    sale con None."""
    try:
        r = api.call("GET", ("",), params={"ids": ",".join(ids), "fields": _CAMPOS[nivel]}).json()
        return {i: r.get(i) for i in ids}
    except Exception as e:
        if _codigo(e) != 100:
            raise
        if len(ids) == 1:
            return {ids[0]: None}
        mitad = len(ids) // 2
        return {**_leer(api, nivel, ids[:mitad]), **_leer(api, nivel, ids[mitad:])}


def _toca(f: dict, ahora) -> bool:
    """¿Ya hay que volver a preguntar por esta?"""
    if f["id"].startswith("pend:"):
        return False
    visto, creado = db.a_fecha(f["visto"]), db.a_fecha(f["creado"])
    if not visto:
        return True
    if f["estado"] in PENDIENTES:
        nueva = ahora - creado < timedelta(minutes=CALMA_MIN)
        cada = timedelta(seconds=CADA - 15) if nueva else timedelta(minutes=CALMA_CADA, seconds=-15)
    elif f["estado"] in PROBLEMAS:
        cada = timedelta(minutes=PROBLEMA_CADA)
    else:
        return False
    return ahora - visto >= cada


def _frenar(e, con: dict) -> None:
    """Meta pidió ir más despacio: esta conexión descansa. Si el límite es de toda la conexión, lo
    saben también las demás lecturas."""
    import facebook_api as fb
    _ESPERA[con["id"]] = time.time() + 60 * (fb._espera_de_error(e) or fb.ESPERA_LIMITE_MIN)
    if not fb._es_limite_de_cuenta(e):
        fb._marcar_throttle(e, con, None, "pendientes")


def revisar() -> int:
    """Pregunta por lo que sigue pendiente. Devuelve cuántas cambiaron. Nunca lanza errores."""
    import facebook_api as fb
    with _LOCK:
        ahora = db.ahora()
        vieja = db.a_texto(ahora - timedelta(minutes=PERDIDA_MIN))
        for f in filas("id LIKE 'pend:%' AND estado = 'CREANDO' AND creado < ?", [vieja]):
            fallo(f["id"], "Se interrumpió mientras se creaba. Mira en Facebook si alcanzó a quedar "
                           "antes de duplicarla otra vez.")
        grupos: dict = {}
        for f in filas():
            if _toca(f, ahora):
                grupos.setdefault((f["conexion_id"], f["nivel"]), []).append(f["id"])
        cambios, apis, nombres = 0, {}, None
        for (con, nivel), ids in grupos.items():
            if _ESPERA.get(con, 0) > time.time():
                continue
            if con not in apis:
                apis[con] = fb._api_para_conexion(con)
            if apis[con] is None:
                continue
            nombres = nombres or _nombres()
            for n in range(0, len(ids), LOTE):
                try:
                    datos = _leer(apis[con], nivel, ids[n:n + LOTE])
                except Exception as e:
                    if fb._es_rate_limit(e):
                        _frenar(e, {"id": con, "alias": "Facebook"})
                        break
                    print(f"[preparacion] Facebook no contestó ({type(e).__name__})", flush=True)
                    continue
                for i, o in datos.items():
                    if o is None:              # se borró en Facebook
                        olvidar(i)
                        cambios += 1
                    elif _guardar(nivel, o, nombres=nombres):
                        cambios += 1
                        if nivel == "ad":
                            _pasar_a_la_tabla(o, con)
        _limpiar(ahora)
        return cambios


def _pasar_a_la_tabla(o: dict, con) -> None:
    """El anuncio quedó en un estado final: la tabla, las reglas y FlujoChat lo leen de `anuncios`.
    Mientras Meta lo revisa no se toca, igual que en la carga completa."""
    if o["effective_status"] not in PENDIENTES and db.obtener_anuncio(str(o["id"])):
        db.set_estados({str(o["id"]): o["effective_status"]})


def _limpiar(ahora) -> None:
    """Lo que terminó hace más de un mes ya no hace falta. Lo de menos se guarda: de ahí sale «Duplicada de»."""
    db.ejecutar("DELETE FROM preparacion WHERE listo < ?", [db.a_texto(ahora - timedelta(days=30))])


def _campos_recientes(forma: int, desde: int) -> str:
    """Campañas y conjuntos nuevos de una cuenta, con lo que tienen adentro, en una sola solicitud."""
    def lista(ruta, nivel, extra):
        if forma < 2:
            campo = f"{nivel}.created_time" if forma == 0 else "created_time"
            filtro = "filtering(" + json.dumps([{"field": campo, "operator": "GREATER_THAN", "value": desde}]) + ")"
        else:       # sin filtrar por fecha: al menos lo que Meta prepara o tiene con problemas
            filtro = 'effective_status(["IN_PROCESS","WITH_ISSUES"])'
        return f"{ruta}.limit(25).{filtro}{{{_CAMPOS[nivel]},created_time,{extra}}}"
    ads = f"ads.limit(50){{{_CAMPOS['ad']}}}"
    return ",".join((lista("campaigns", "campaign", f"adsets.limit(50){{{_CAMPOS['adset']},{ads}}}"),
                     lista("adsets", "adset", ads)))


def _leer_recientes(api, cuentas: list, desde: int, forma: int) -> dict:
    """{cuenta: datos}. Si Meta no acepta una forma de pedirlo se prueba la siguiente; si con ninguna,
    se parte el grupo para que una cuenta con problemas no tape a las demás."""
    try:
        r = api.call("GET", ("",), params={"ids": ",".join(cuentas),
                                           "fields": _campos_recientes(forma, desde)}).json()
        _FORMA[0] = max(_FORMA[0], forma)
        return r
    except Exception as e:
        import facebook_api as fb
        if fb._es_rate_limit(e):
            raise
        if _codigo(e) == 100 and forma < FORMAS - 1:
            return _leer_recientes(api, cuentas, desde, forma + 1)
        if len(cuentas) == 1:
            print(f"[preparacion] una cuenta no contestó ({type(e).__name__})", flush=True)
            return {}
        mitad = len(cuentas) // 2
        return {**_leer_recientes(api, cuentas[:mitad], desde, _FORMA[0]),
                **_leer_recientes(api, cuentas[mitad:], desde, _FORMA[0])}


def buscar() -> int:
    """Campañas y conjuntos creados hace poco en Facebook, con lo que tienen adentro. Encuentra lo que
    no se hizo desde aquí. Una solicitud por conexión. Devuelve cuántos no se conocían."""
    import facebook_api as fb
    nuevos, desde, vistas = 0, int(time.time()) - 2 * 3600, set()
    for con in fb._conexiones_efectivas():
        if _ESPERA.get(con["id"], 0) > time.time():
            continue
        try:
            api = fb._api_desde(con["token"], con["app_id"], con["app_secret"])
            # Una cuenta puede llegar por dos conexiones: basta preguntarla una vez.
            cuentas = {c["act_id"]: c for c in fb._cuentas_de(con, api)
                       if c["act_id"] not in vistas and not fb._pausa(con, c, "nuevas")}
            vistas |= set(cuentas)
            ids = list(cuentas)
            for n in range(0, len(ids), LOTE):
                for act, r in _leer_recientes(api, ids[n:n + LOTE], desde, _FORMA[0]).items():
                    for ruta, nivel in (("campaigns", "campaign"), ("adsets", "adset")):
                        for o in ((r or {}).get(ruta) or {}).get("data") or []:
                            if act in cuentas and _reciente(o, desde):
                                nuevos += _con_hijos(nivel, o, con, cuentas[act])
        except Exception as e:
            if fb._es_rate_limit(e):
                _frenar(e, con)
            else:
                print(f"[preparacion] no se pudo buscar lo nuevo ({type(e).__name__})", flush=True)
    return nuevos


def _con_hijos(nivel: str, o: dict, con: dict, cta: dict) -> int:
    """Anota un objeto y lo que tiene adentro. Cuántos no se conocían."""
    antes = {f["id"] for f in filas()}
    hijos = {"campaign": "adset", "adset": "ad"}.get(nivel)
    n = int(str(o.get("id")) not in antes)
    _guardar(nivel, o, con, cta)
    for h in (o.get(f"{hijos}s") or {}).get("data") or [] if hijos else []:
        n += _con_hijos(hijos, h, con, cta)
    return n


# --------------------------------------------------------------------------- #
#  Para las pantallas
# --------------------------------------------------------------------------- #
_GRAVEDAD = {"rojo": 3, "morado": 2, "azul": 1, "ok": 0, "off": 0}
_NOMBRE = {"campaign": "Campaña", "adset": "Conjunto", "ad": "Anuncio"}
_HIJOS = {"adset": ("conjunto", "conjuntos"), "ad": ("anuncio", "anuncios")}


def resumen(de_producto=None) -> list:
    """Una línea por copia o campaña nueva: la más alta de lo que se creó, con el estado de lo peor que
    tenga adentro. Primero los problemas y lo pendiente. `de_producto(fila)`: solo las que diga."""
    ahora = db.ahora()
    todas = {f["id"]: f for f in filas()}
    grupos: dict = {}
    for f in todas.values():
        raiz = f
        for padre in (f["adset_id"], f["campaign_id"]):
            if padre and padre != f["id"] and padre in todas:
                raiz = todas[padre]
        grupos.setdefault(raiz["id"], []).append(f)
    salida = []
    for i, miembros in grupos.items():
        raiz = todas[i]
        # Con su campaña o su conjunto en pausa, lo que importa es lo que le falta adentro.
        peor = max(miembros, key=lambda f: (_GRAVEDAD["rojo" if f["fallo"] else etiqueta(f["estado"])[0]],
                                            f["id"] == i))
        clase, texto = etiqueta(peor["estado"])
        motivo = peor["motivo"] or ""
        if peor["fallo"]:
            clase, motivo = "rojo", peor["fallo"]
            texto = "No se pudo duplicar" if i.startswith("pend:") else "Quedó incompleta"
        creada_, listos = db.a_fecha(raiz["creado"]), [db.a_fecha(f["listo"]) for f in miembros if f["listo"]]
        if clase in ("ok", "off") or i.startswith("pend:") and clase == "rojo":
            if not listos or ahora - max(listos) > timedelta(hours=VISIBLE_HORAS):
                continue
        elif clase == "rojo" and ahora - creada_ > timedelta(days=PROBLEMA_DIAS):
            continue
        if de_producto and not any(map(de_producto, miembros)):
            continue
        cuantos = [(n, *_HIJOS[k]) for k in ("adset", "ad") if k != raiz["nivel"]
                   for n in [sum(f["nivel"] == k for f in miembros)] if n]
        salida.append({
            "id": i, "nivel": raiz["nivel"], "que": _NOMBRE[raiz["nivel"]], "nombre": raiz["nombre"] or i,
            "clase": clase, "texto": texto, "motivo": motivo, "origen": raiz["origen"],
            "es_copia": bool(raiz["origen_id"]), "cuenta": raiz["cuenta"] or "", "creado": creada_,
            "adentro": ", ".join(f"{n} {uno if n == 1 else varios}" for n, uno, varios in cuantos)})
    salida.sort(key=lambda x: x["creado"], reverse=True)
    salida.sort(key=lambda x: -_GRAVEDAD[x["clase"]])
    return salida


def por_id() -> dict:
    """{id: ficha} de todo lo que se sigue, para marcar las filas de la tabla."""
    return {f["id"]: f for f in filas()}


def marca(fila: dict, fichas: dict) -> Optional[dict]:
    """La etiqueta de una fila de la tabla. `fila`: {"id", "ads": [ids], "estados", "activos"}. Lo de
    adentro solo cuenta si nada está encendido: un anuncio rechazado no pinta de rojo la campaña que
    sigue trabajando."""
    ids, estados = [fila["id"]], []
    if not fila["activos"]:
        ids += fila["ads"]
        estados = [e for i, e in zip(fila["ads"], fila["estados"]) if str(i) not in fichas]
        if not all(e in PENDIENTES | PROBLEMAS for e in estados):
            estados = []
    opciones = [(*etiqueta(e), _POR_DEFECTO.get(e, "")) for e in estados]
    for i in ids:
        f = fichas.get(str(i))
        if f:
            opciones.append(("rojo", "Quedó incompleta", f["fallo"]) if f["fallo"]
                            else (*etiqueta(f["estado"]), f["motivo"] or ""))
    opciones = [o for o in opciones if _GRAVEDAD[o[0]]]
    if not opciones:
        return None
    clase, texto, motivo = max(opciones, key=lambda o: (_GRAVEDAD[o[0]], bool(o[2])))
    return {"clase": clase, "texto": texto, "motivo": motivo}


# --------------------------------------------------------------------------- #
#  Copias que hizo Claude por FlujoChat (llegan con las órdenes)
# --------------------------------------------------------------------------- #
_RECIBIDO = [None]


def recibir(copias: list) -> None:
    """Lo duplicado con `duplicar_conjunto`. Llega varias veces: solo se mira si cambió."""
    if copias == _RECIBIDO[0]:
        return
    _RECIBIDO[0] = copias
    conocidas, cuentas = por_id(), {}
    for a in db.obtener_anuncios(solo_activos=False):
        cuentas.setdefault(str(a.get("cuenta_id") or ""), a)
    for c in copias[:50]:
        try:
            cta = cuentas.get(str(c.get("cuentaId") or "")) or {}
            comun = {"conexion_id": cta.get("conexion_id"), "cuenta_id": c.get("cuentaId"),
                     "cuenta": cta.get("cuenta_nombre"), "campaign_id": c.get("campanaId"), "por": "Claude"}
            pend = f"pend:{c['clave']}"
            if c.get("conjuntoId"):
                if pend in conocidas:
                    creada([pend], 1, c["conjuntoId"], c.get("nombre"))
                elif c["conjuntoId"] not in conocidas:
                    anotar(c["conjuntoId"], "adset", c.get("nombre"), "IN_PROCESS",
                           origen_id=c.get("origenId"), origen=c.get("origen"), **comun)
                for ad in c.get("anuncios") or []:
                    if ad not in conocidas:
                        anotar(ad, "ad", None, "IN_PROCESS", adset_id=c["conjuntoId"], **comun)
                if c.get("estado") == "failed" and not (conocidas.get(c["conjuntoId"]) or {}).get("fallo"):
                    fallo(c["conjuntoId"], "Claude no alcanzó a copiar todos los anuncios.")
            elif pend not in conocidas:
                anotar(pend, "adset", c.get("nombre"), CREANDO, origen_id=c.get("origenId"),
                       origen=c.get("origen"), **comun)
            if c.get("estado") == "failed" and not c.get("conjuntoId"):
                fallo(pend, "Meta no aceptó la copia que pidió Claude.")
        except Exception as e:
            print(f"[preparacion] una copia no se pudo anotar ({type(e).__name__})", flush=True)


# --------------------------------------------------------------------------- #
#  Tarea automática
# --------------------------------------------------------------------------- #
def vuelta() -> int:
    """Una revisión. Si algo cambió, se le manda a FlujoChat sin esperar la próxima foto."""
    import facebook_api as fb
    import foto
    if fb._freno_general_reciente():          # Facebook pidió ir más despacio
        return 0
    cambios, h = 0, db.ahora().hour
    cada = BUSCAR_NOCHE if h >= fb.HORA_INICIO_NOCHE or h < fb.HORA_FIN_NOCHE else BUSCAR_CADA
    if time.time() - _BUSCADO["ts"] >= cada * 60 - 5:
        _BUSCADO["ts"] = time.time()
        cambios += buscar()
    cambios += revisar()
    if cambios and foto.hay():
        foto._NUEVA.set()
    return cambios


def _bucle() -> None:
    _PARAR.wait(40)                  # que la lista completa y la foto vayan delante
    while not _PARAR.is_set():
        try:
            vuelta()
        except Exception as e:
            print(f"[preparacion] la vuelta falló ({type(e).__name__})", flush=True)
        _PARAR.wait(CADA)


def iniciar() -> None:
    global _HILO
    if not (_HILO and _HILO.is_alive()):
        _PARAR.clear()
        _HILO = threading.Thread(target=_bucle, name="preparacion", daemon=True)
        _HILO.start()
