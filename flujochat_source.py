"""
flujochat_source.py
Tercera fuente de ventas: los comprobantes que verifica FlujoChat, cada uno con el ad_id del
anuncio por el que llegó la persona (el «referral» que manda WhatsApp). Convergen en la misma
tabla `ventas` con hoja_origen = "FlujoChat".

Configuración (variables de entorno):
  FLUJOCHAT_API_URL     dirección pública de la API de FlujoChat (https://api.tu-dominio)
  FLUJOCHAT_SSO_SECRET  la misma clave de la entrada sin contraseña (sso.py)

Cada pedido va firmado (cabecera x-flujochat-firma, ver apps/api/src/ads-sales.ts en FlujoChat)
con una clave derivada aparte: la firma de ventas no sirve como permiso de entrada.

Se leen los últimos 45 días cada vez: así una venta que FlujoChat deja de dar por válida
(rechazada después) se quita, una corregida (otro monto o anuncio) se actualiza, y un comprobante
que allá eliminaron (ya no viene en la lista) también se quita. Lo guardado aquí queda igual a lo
que suma el Resumen de FlujoChat: una venta por comprobante, en un solo anuncio.
"""
import hashlib
import hmac
import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import requests

import config
import db

HOJA = "FlujoChat"
DIAS = 45
MAX_PAGINAS = 20
_CANDADO = threading.Lock()     # el botón y el hilo no leen a la vez


def _clave() -> str:
    return os.getenv("FLUJOCHAT_SSO_SECRET", "").strip()


def firmar(desde: str, secreto: Optional[str] = None, ahora: Optional[float] = None) -> str:
    """`<segundos>.<HMAC-SHA256 hex de "<segundos>.<desde>">` con la clave de ventas."""
    secreto = secreto if secreto is not None else _clave()
    llave = hmac.new(secreto.encode(), b"flujochat-ventas-v1", hashlib.sha256).digest()
    ts = int(ahora if ahora is not None else time.time())
    mac = hmac.new(llave, f"{ts}.{desde}".encode(), hashlib.sha256).hexdigest()
    return f"{ts}.{mac}"


def _hora_local(iso: str) -> Optional[datetime]:
    """Hora UTC de FlujoChat → hora local de la operación, sin zona (como el resto de la app)."""
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        from zoneinfo import ZoneInfo
        return dt.astimezone(ZoneInfo(config.APP_TZ)).replace(tzinfo=None, microsecond=0)
    except Exception:
        return None


def _traer(desde: str) -> dict:
    r = requests.get(f"{config.FLUJOCHAT_API_URL}/ads/ventas", params={"desde": desde},
                     headers={"x-flujochat-firma": firmar(desde)}, timeout=30)
    if r.status_code == 401:
        raise RuntimeError("FlujoChat rechazó la firma: revisa que FLUJOCHAT_SSO_SECRET sea "
                           "igual en los dos servicios y que el reloj del servidor esté bien")
    if r.status_code == 404:
        raise RuntimeError("FlujoChat no tiene la clave FLUJOCHAT_SSO_SECRET (o la dirección "
                           "FLUJOCHAT_API_URL no es la de su API)")
    if r.status_code >= 400:
        raise RuntimeError(f"FlujoChat respondió {r.status_code}")
    return r.json()


def _todas() -> tuple:
    """Las ventas de los últimos DIAS, pidiendo páginas si hay muchas. (ventas, completo)."""
    desde = (datetime.now(timezone.utc) - timedelta(days=DIAS)).isoformat().replace("+00:00", "Z")
    vistas, ventas = set(), []
    for _ in range(MAX_PAGINAS):
        datos = _traer(desde)
        nuevas = [v for v in datos.get("ventas") or [] if v.get("id") not in vistas]
        for v in nuevas:
            vistas.add(v["id"])
        ventas.extend(nuevas)
        if datos.get("completo", True) or not nuevas:
            return ventas, True
        desde = nuevas[-1]["hora"]
    return ventas, False


def _ventana() -> datetime:
    return db.ahora() - timedelta(days=DIAS) + timedelta(hours=1)


def _distintas(ventas: list) -> int:
    """Cuántos comprobantes no quedaron aquí igual que en FlujoChat: el mismo id, monto y anuncio."""
    borde = db.a_texto(_ventana())
    aqui = {i: (ad, round(float(valor), 2)) for i, (ad, valor, _m, hora)
            in db.ventas_por_ext(HOJA).items() if hora >= borde}
    alla = {str(v["id"]): ((v.get("adId") or "").strip() or "(sin anuncio)",
                           round(float(v.get("montoUsd") or 0), 2))
            for v in ventas if v.get("valida")
            and db.a_texto(_hora_local(v.get("hora") or "") or db.ahora()) >= borde}
    return sum(aqui.get(i) != alla.get(i) for i in {*aqui, *alla})


def sincronizar() -> dict:
    """Importa, actualiza y quita ventas de FlujoChat y anota si la lectura fue completa."""
    if not config.flujochat_configurado():
        return {"ok": False, "insertadas": 0, "error": "FlujoChat no configurado "
                "(faltan FLUJOCHAT_API_URL o FLUJOCHAT_SSO_SECRET)."}
    try:
        with _CANDADO:
            r = _sincronizar()
    except Exception as e:
        # Los RuntimeError de _traer ya dicen qué revisar y no llevan direcciones ni claves.
        motivo = str(e) if isinstance(e, RuntimeError) else db.motivo_lectura(e)
        db.marcar_lectura_ventas(HOJA, False, motivo)
        return {"ok": False, "insertadas": 0, "error": str(e)}
    if r["completo"] and r["distintas"]:
        # No debería pasar: si pasa, se dice, y las reglas esperan en vez de decidir con eso.
        db.marcar_lectura_ventas(HOJA, False, f"{r['distintas']} venta(s) no cuadran con FlujoChat")
    elif r["completo"]:
        db.marcar_lectura_ventas(HOJA, True)
    else:
        db.marcar_lectura_ventas(HOJA, False, f"solo entregó {r['leidas']} ventas: pueden "
                                              "faltar las nuevas")
    if r["quitadas"] or r["actualizadas"]:
        db.set_config("ventas_cambio", db.a_texto(db.ahora()))
    return r


def _sincronizar() -> dict:
    # Lo guardado se mira ANTES de preguntar: así nada que llegue mientras tanto parece eliminado.
    ya = db.ventas_por_ext(HOJA)
    ventas, completo = _todas()
    insertadas = actualizadas = quitadas = sin_valor = sin_periodo = 0
    for v in ventas:
        ext_id = str(v["id"])
        if not v.get("valida"):
            if ext_id in ya:
                quitadas += db.borrar_venta_ext(HOJA, ext_id)
            continue
        # Los dólares que FlujoChat guardó con la venta, no los de hoy: así los ingresos son los
        # mismos en todas las pantallas. Sin monto leído, es una venta de 0 (allá también).
        valor, moneda = float(v.get("montoUsd") or 0), "USD"
        sin_valor += v.get("montoUsd") is None
        pais = (v.get("pais") or "").strip() or None
        ad_id = (v.get("adId") or "").strip()
        guardado = ya.get(ext_id)
        if guardado:
            if (guardado[0] == (ad_id or "(sin anuncio)") and guardado[2] == moneda
                    and abs(float(guardado[1]) - valor) < 1e-6):
                continue    # sin cambios
            db.borrar_venta_ext(HOJA, ext_id)
            actualizadas += 1
        hora = _hora_local(v.get("hora") or "") or db.ahora()
        periodo = db.periodo_para_hora(ad_id, hora) if ad_id else None
        if periodo is None:
            sin_periodo += 1
        db.insertar_venta(ad_id or "(sin anuncio)", valor, hora,
                          periodo["id"] if periodo else None, HOJA, ext_id=ext_id,
                          producto=v.get("producto") or v.get("bot"), pais=pais, moneda=moneda)
        if not guardado:
            insertadas += 1
    if completo and ventas:
        # Eliminados en FlujoChat (por ejemplo, una foto repetida). Una lista vacía no se cree: sería
        # borrar todo por un fallo de allá. La primera hora no se mira: es el borde de lo que se pide.
        borde = db.a_texto(_ventana())
        vienen = {str(v["id"]) for v in ventas}
        for ext_id, (_ad, _valor, _moneda, hora) in ya.items():
            if ext_id not in vienen and hora >= borde:
                quitadas += db.borrar_venta_ext(HOJA, ext_id)
    return {"distintas": _distintas(ventas) if completo and ventas else 0,
            "ok": True, "insertadas": insertadas, "actualizadas": actualizadas,
            "quitadas": quitadas, "sin_valor": sin_valor, "sin_periodo": sin_periodo,
            "leidas": len(ventas), "completo": completo, "error": None}


# --------------------------------------------------------------------------- #
#  Los anuncios de un producto (la app abierta desde un producto de FlujoChat)
# --------------------------------------------------------------------------- #
# De qué producto es cada anuncio lo sabe FlujoChat: a cuál le escribe la gente que llega por él.
# Se le pregunta (POST /ads/producto, firmado con otra clave derivada) para usar SU reparto y que
# las cifras coincidan con las de sus pantallas.
PRODUCTO_SEG = 60            # cada cuánto se vuelve a preguntar
PRODUCTO_VIEJO_SEG = 3600    # si FlujoChat no responde, hasta cuándo sirve lo último
_PRODUCTOS = {}              # {id: (cuándo, {"nombre", "ids"})}


def firmar_producto(cuerpo: bytes, secreto: Optional[str] = None,
                    ahora: Optional[float] = None) -> str:
    secreto = secreto if secreto is not None else _clave()
    llave = hmac.new(secreto.encode(), b"flujochat-producto-v1", hashlib.sha256).digest()
    ts = int(ahora if ahora is not None else time.time())
    mac = hmac.new(llave, f"{ts}.{hashlib.sha256(cuerpo).hexdigest()}".encode(),
                   hashlib.sha256).hexdigest()
    return f"{ts}.{mac}"


NUMEROS_SEG = 300
NUMEROS_FALLA_SEG = 60       # si no contesta no se insiste con cada conjunto
_NUMEROS = {"cuando": 0.0, "lista": None, "fallo": 0.0}


def numeros_conectados() -> Optional[list]:
    """Los WhatsApp conectados en FlujoChat: [{"numero", "producto", "id", "nombre", "estado", "error"}],
    o None si no se pudo preguntar (falta redesplegar la API, no contesta…). FlujoChat lee cada uno en
    Meta con la clave de WhatsApp de su canal; aquí solo llega el resultado, nunca una clave."""
    ya = time.time()
    if _NUMEROS["lista"] is not None and ya - _NUMEROS["cuando"] <= NUMEROS_SEG:
        return _NUMEROS["lista"]
    if ya - _NUMEROS["fallo"] < NUMEROS_FALLA_SEG or not config.flujochat_configurado():
        return None
    try:
        cuerpo = json.dumps({"numeros": True}).encode()
        r = requests.post(f"{config.FLUJOCHAT_API_URL}/ads/numeros", data=cuerpo, timeout=20,
                          headers={"content-type": "application/json",
                                   "x-flujochat-firma": firmar_producto(cuerpo)})
        if r.status_code != 200:
            raise ValueError
        lista = [{"numero": str(x["numero"]), "producto": str(x["producto"]),
                  **{k: str(x.get(k) or "") for k in ("id", "nombre", "estado", "error")}}
                 for x in r.json()["numeros"]]
    except (requests.RequestException, ValueError, KeyError, TypeError):
        _NUMEROS["fallo"] = ya  # el error puede traer la dirección: no se muestra
        return None
    _NUMEROS.update(cuando=ya, lista=lista)
    return lista


def producto_de_numero(numero: str) -> Optional[str]:
    """Qué producto de FlujoChat atiende ese WhatsApp: su nombre, "" si ninguno, o None si no se
    pudo preguntar."""
    import facebook_api as fb
    lista = numeros_conectados()
    if lista is None:
        return None
    return next((x["producto"] for x in lista if fb.mismo_numero(x["numero"], numero)), "")


def numero_de_identificador(ident) -> Optional[str]:
    """El número (solo dígitos) de un `phone_number_id` de Meta: "" si no es de ningún producto de
    FlujoChat, None si no se pudo preguntar."""
    lista = numeros_conectados()
    if lista is None:
        return None
    return next(("".join(c for c in x["numero"] if c.isdigit()) for x in lista
                 if x["id"] and x["id"] == str(ident)), "")


_PIXELES = {"cuando": 0.0, "datos": None}


def pixeles_de_productos():
    """{"productos": [{"id", "nombre", "pixel", "anuncios", "numeros"}], "parejas": [...]}: el pixel que cada
    producto tiene en su configuración de FlujoChat. None si no están unidos. Si no se puede saber,
    lanza RuntimeError con el motivo; lo último que dijo sirve una hora."""
    if not config.flujochat_configurado():
        return None
    edad = time.time() - _PIXELES["cuando"]
    if _PIXELES["datos"] and edad < PRODUCTO_SEG:
        return _PIXELES["datos"]
    motivo = "FlujoChat no contestó."
    try:
        cuerpo = json.dumps({"pixeles": True}).encode()
        r = requests.post(f"{config.FLUJOCHAT_API_URL}/ads/pixeles", data=cuerpo, timeout=20,
                          headers={"content-type": "application/json",
                                   "x-flujochat-firma": firmar_producto(cuerpo)})
        if r.status_code == 404:
            motivo = "Falta redesplegar la API de FlujoChat."
        elif r.status_code == 200:
            d = r.json()
            datos = {"productos": [{"id": str(p["id"]), "nombre": str(p["nombre"]), "pixel": str(p["pixel"] or ""),
                                    "anuncios": frozenset(map(str, p["anuncios"])), "numeros": list(map(str, p["numeros"]))}
                                   for p in d["productos"]],
                     "parejas": [{"numero": str(p["numero"]), "pagina_id": str(p["paginaId"]), "pagina": str(p["pagina"] or "")}
                                 for p in d.get("parejas") or []]}
            _PIXELES.update(cuando=time.time(), datos=datos)
            return datos
    except (requests.RequestException, ValueError, KeyError, TypeError):
        pass                 # el error puede traer la dirección: no se muestra
    if _PIXELES["datos"] and edad < PRODUCTO_VIEJO_SEG:
        return _PIXELES["datos"]
    raise RuntimeError(motivo)


_CHATS = {"cuando": 0.0, "datos": None}
CHATS_VIEJOS_SEG = 3600


def chats_por_anuncio(max_seg: int = 300) -> Optional[dict]:
    """{ad_id: {número: chats}} de los últimos 7 días, según FlujoChat. None si no contesta (o falta
    redesplegar su API) y lo último que dijo ya tiene más de una hora. No trae datos de clientes."""
    edad = time.time() - _CHATS["cuando"]
    if _CHATS["datos"] is not None and edad <= max_seg:
        return _CHATS["datos"]
    try:
        if not config.flujochat_configurado():
            return None
        cuerpo = json.dumps({"chats": True}).encode()
        r = requests.post(f"{config.FLUJOCHAT_API_URL}/ads/chats", data=cuerpo, timeout=20,
                          headers={"content-type": "application/json",
                                   "x-flujochat-firma": firmar_producto(cuerpo)})
        if r.status_code != 200:
            raise ValueError
        datos = {}
        for x in r.json()["chats"]:
            datos.setdefault(str(x["anuncio"]), {})[str(x["numero"])] = int(x["chats"])
    except (requests.RequestException, ValueError, KeyError, TypeError):
        return _CHATS["datos"] if edad <= CHATS_VIEJOS_SEG else None    # el error puede traer la dirección
    _CHATS.update(cuando=time.time(), datos=datos)
    return datos


_POR_DIA = {"cuando": 0.0, "datos": None}


def chats_por_dia(max_seg: int = 120) -> Optional[dict]:
    """{ad_id: {día: personas nuevas}} de los últimos 8 días, según FlujoChat. None si no contesta o si su
    API aún no lo sabe decir. Solo totales: nada de clientes."""
    if _POR_DIA["datos"] is not None and time.time() - _POR_DIA["cuando"] <= max_seg:
        return _POR_DIA["datos"]
    if not config.flujochat_configurado():
        return None
    try:
        cuerpo = json.dumps({"porDia": True}).encode()
        r = requests.post(f"{config.FLUJOCHAT_API_URL}/ads/chats", data=cuerpo, timeout=20,
                          headers={"content-type": "application/json",
                                   "x-flujochat-firma": firmar_producto(cuerpo)})
        if r.status_code != 200:
            return None
        datos = {}
        for x in r.json()["porDia"]:
            datos.setdefault(str(x["anuncio"]), {})[str(x["dia"])] = int(x["chats"])
    except (requests.RequestException, ValueError, KeyError, TypeError):
        return None
    _POR_DIA.update(cuando=time.time(), datos=datos)
    return datos


def anuncios_de_producto(producto_id: str) -> dict:
    """{"nombre", "ids", "otros"} de un producto (`otros`: {id: nombre} de los demás del mismo
    dueño; vacío si FlujoChat aún no los manda). Si no se puede saber, lanza RuntimeError con el motivo:
    quien llama NO debe mostrar los anuncios de todos."""
    guardado = _PRODUCTOS.get(producto_id)
    if guardado and time.time() - guardado[0] < PRODUCTO_SEG:
        return guardado[1]
    motivo = "FlujoChat no respondió."
    if not config.flujochat_configurado():
        motivo = "Falta conectar esta plataforma con FlujoChat."
    else:
        try:
            cuerpo = json.dumps({"producto": producto_id}).encode()
            r = requests.post(f"{config.FLUJOCHAT_API_URL}/ads/producto", data=cuerpo, timeout=10,
                              headers={"content-type": "application/json",
                                       "x-flujochat-firma": firmar_producto(cuerpo)})
            if r.status_code == 200:
                d = r.json()
                datos = {"nombre": str(d["nombre"]), "ids": frozenset(map(str, d["anuncios"])),
                         "otros": {str(o["id"]): str(o["nombre"]) for o in d.get("otros") or []}}
                _PRODUCTOS[producto_id] = (time.time(), datos)
                return datos
            if r.status_code == 422:
                raise RuntimeError("Ese producto ya no existe en FlujoChat.")
            if r.status_code == 404:
                motivo = "Falta redesplegar la API de FlujoChat."
            elif r.status_code == 401:
                motivo = "FlujoChat no aceptó la firma de esta plataforma."
        except (requests.RequestException, ValueError, KeyError, TypeError):
            pass      # el error puede traer la dirección: no se muestra
    if guardado and time.time() - guardado[0] < PRODUCTO_VIEJO_SEG:
        return guardado[1]
    raise RuntimeError(motivo)


# --------------------------------------------------------------------------- #
#  Resumen para FlujoChat: reglas, avisos y cifras de los conjuntos encendidos
# --------------------------------------------------------------------------- #
# Se manda al terminar cada revisión de reglas (reglas.revisar) a POST /ads/resumen. Va firmado
# con otra clave derivada ("flujochat-resumen-v1") y la firma cubre el cuerpo. Montos en USD.

def _iso(texto) -> Optional[str]:
    """Texto local de la app ("2026-12-10T14:30:00") → ISO con la zona de la operación."""
    dt = db.a_fecha(texto) if isinstance(texto, str) else texto
    if not dt:
        return None
    try:
        from zoneinfo import ZoneInfo
        return dt.replace(tzinfo=ZoneInfo(config.APP_TZ)).isoformat()
    except Exception:
        return dt.isoformat()


def _corto(txt, n) -> str:
    txt = str(txt or "")
    return txt if len(txt) <= n else txt[: n - 1] + "…"


MAX_ANUNCIOS = 2000


def _gasto_anuncios(ctx, f) -> list:
    """Gasto y conversaciones por día de CADA anuncio de la foto `f`, encendido o apagado: con el
    ad_id FlujoChat sabe a qué producto llegó la gente y le suma lo suyo."""
    import foto
    filas = []
    for act, parte, ad_id, anuncio in foto.anuncios(f):
        dias = {d: m for d, m in anuncio["dias"].items() if m["usd"] or m["conv"]}
        if not dias:
            continue
        a = ctx.por_id.get(str(ad_id)) or {}
        filas.append({
            "adId": str(ad_id), "nombre": _corto(a.get("nombre"), 200),
            "campanaId": str(a.get("campaign_id") or anuncio["campaign_id"]),
            "campana": _corto(a.get("campaign_nombre"), 200),
            "cuentaId": act, "cuenta": _corto(a.get("cuenta_nombre") or parte["nombre"], 200),
            "moneda": parte["moneda"],
            "dias": [{"dia": d, "gasto": round(m["spend"], 2), "usd": m["usd"],
                      "conv": round(m["conv"])} for d, m in sorted(dias.items())]})
    filas.sort(key=lambda f: -sum(d["usd"] for d in f["dias"]))
    return filas[:MAX_ANUNCIOS]


MAX_LISTA = 3000


MAX_OTRAS = 2000


def otras_ventas() -> list:
    """Las ventas de Supabase por anuncio y día, en US$: FlujoChat no las tiene y las suma en su
    Resumen, para que diga lo mismo que esta plataforma."""
    import fx
    filas = {}
    for v in db.ventas_de_supabase():
        ad_id = "" if v["ad_id"] == "(sin anuncio)" else v["ad_id"][:40]
        f = filas.setdefault((v["dia"], ad_id), {"dia": v["dia"], "adId": ad_id, "ventas": 0, "usd": 0.0})
        f["ventas"] += v["num"]
        f["usd"] += v["total"] * (fx.tasa_a_usd("USD" if v["moneda"] == "?" else v["moneda"]) or 0)
    return [{**f, "usd": round(f["usd"], 4)} for _, f in sorted(filas.items())][-MAX_OTRAS:]


def _cambio(p) -> dict:
    """Lo que lleva desde su último cambio de presupuesto, en US$. Sin movimiento no se manda."""
    if not p or not (p["gasto"] or p["ventas"]):
        return {}
    return {"cambio": {"desde": _iso(db.a_texto(p["desde"])), "cambios": p["cambios"],
                       "gasto": None if p["gasto"] is None else round(p["gasto"], 2),
                       "ventas": p["ventas"], "ingresos": round(p["ingresos"], 2),
                       "aprox": p["aprox"]}}


def _lista_anuncios(ctx) -> list:
    """Todos los anuncios que se conocen, encendidos y apagados, hayan gastado o no. FlujoChat
    muestra en cada producto los suyos. Sale de lo ya guardado: no le pide nada a Facebook."""
    import preparacion
    filas, fichas = [], preparacion.sin_fallar(preparacion.por_id) or {}
    for a in ctx.anuncios:
        estado = str(a.get("effective_status") or "").upper()
        if a.get("activo") != 1 and estado in ("", "ACTIVE"):
            estado = "OTRO"     # ya no sale en la lista de Facebook: archivado o en revisión
        ficha = fichas.get(str(a["ad_id"]))
        if ficha and a.get("activo") != 1 and ficha["estado"] in preparacion.PENDIENTES | preparacion.PROBLEMAS:
            estado = ficha["estado"]        # recién copiado: Facebook lo prepara o lo revisa
        filas.append({
            "adId": str(a["ad_id"]), "nombre": _corto(a.get("nombre"), 200),
            "conjuntoId": str(a.get("adset_id") or ""),
            "conjunto": _corto(a.get("adset_nombre"), 200),
            "campanaId": str(a.get("campaign_id") or ""),
            "campana": _corto(a.get("campaign_nombre"), 200),
            "cuenta": _corto(a.get("cuenta_nombre"), 200),
            "pais": _corto(a.get("cuenta_pais"), 200),      # donde está pautado
            "estado": _corto(estado or "ACTIVE", 40),
            "creado": str(a.get("fecha_creacion") or "")[:10],
            **_cambio(getattr(ctx, "desde", {}).get(str(a["ad_id"])))})
    # Si no caben, primero los encendidos y después los más nuevos.
    filas.sort(key=lambda f: f["creado"], reverse=True)
    filas.sort(key=lambda f: f["estado"] != "ACTIVE")
    return filas[:MAX_LISTA]


# Interacción de cada anuncio (7 días). Se lee cada 3 horas para no gastar el cupo de Facebook;
# si una cuenta falla, se deja lo último que entregó, hasta un día.
INTERACCION_HORAS = 3
MAX_INTERACCION = 300
_INTERACCION = {"intento": None, "cuando": None, "partes": {}, "textos": {}, "gasto": {}}


def actualizar_interaccion(ctx) -> None:
    import facebook_api as fb
    m, ahora = _INTERACCION, ctx.ahora
    if not config.flujochat_configurado():
        return
    if m["intento"] and ahora - m["intento"] < timedelta(hours=INTERACCION_HORAS):
        return
    m["intento"] = ahora
    desde = (ctx.hoy - timedelta(days=6)).isoformat()
    for clave, p in fb.descargar_interaccion(desde, ctx.hoy.isoformat())["partes"].items():
        m["partes"][clave] = {"cuando": ahora, "datos": p["datos"]}
        m["cuando"] = ahora
    m["partes"] = {k: p for k, p in m["partes"].items()
                   if ahora - p["cuando"] < timedelta(hours=24)}
    m["gasto"] = {str(i): ctx.tasa((ctx.por_id.get(str(i)) or {}).get("cuenta_moneda")
                                   or ctx.monedas_gasto.get(str(i)) or "USD")
                  * sum(float(f.get("gasto") or 0) for d, f in dias.items() if d >= desde)
                  for i, dias in ctx.gasto.items()}
    faltan = {i for i, _ in _con_interaccion() if i not in m["textos"]}
    if faltan and not fb._freno_general_reciente():
        m["textos"].update(fb.unir_partes(fb.descargar_textos(faltan)["partes"], dict))


def _con_interaccion() -> list:
    """[(ad_id, datos)] de los anuncios que más gastaron en los 7 días."""
    m = _INTERACCION
    todos = [(i, d) for p in m["partes"].values() for i, d in p["datos"].items()
             if d["impresiones"] > 0]
    todos.sort(key=lambda x: -m["gasto"].get(x[0], 0))
    return todos[:MAX_INTERACCION]


def _interaccion() -> dict:
    m = _INTERACCION
    if not m["cuando"]:
        return {}
    filas = []
    for ad_id, d in _con_interaccion():
        t = m["textos"].get(ad_id) or {}
        filas.append({"adId": ad_id, **d, "titulo": _corto(t.get("titulo"), 300),
                      "texto": _corto(t.get("texto"), 1200)})
    return {"interaccion": {"cuando": _iso(m["cuando"]), "anuncios": filas}}


def armar_resumen(estado: dict) -> dict:
    import crecer
    import reglas
    ahora, aj = db.ahora(), reglas.ajustes()
    avisos_txt = []
    sin = estado.get("cuentas_sin_dato") or []
    if sin:
        avisos_txt.append("No se revisaron estas cuentas, porque Facebook no entregó su gasto: "
                          + "; ".join(f"{x['nombre']} ({x['motivo']})" for x in sin[:5])
                          + (f" y {len(sin) - 5} más" if len(sin) > 5 else "") + ".")
    fallos = estado.get("no_apagados") or []
    if fallos:
        avisos_txt.append("Facebook no dejó apagar, y siguen gastando: "
                          + "; ".join(f"{x['nombre']} ({x['motivo']})" for x in fallos[:5])
                          + ". La próxima revisión lo intenta otra vez.")
    activas = [r for r in reglas.lista() if r["activa"]]
    bloqueos = (estado.get("salud") or {}).get("bloqueos") or []
    if bloqueos and any(reglas.usa(r, reglas.CON_VENTAS) for r in activas):
        avisos_txt.append("No se revisaron las reglas que usan ventas. " + " ".join(bloqueos))
    if any(reglas.usa(r, reglas.CON_CONVERSACIONES) for r in activas):
        for x in estado.get("dudas_conv") or []:
            avisos_txt.append(f"{x['nombre']}: {x['motivo']}. Sus avisos por conversaciones "
                              "quedan con dudas.")

    conjuntos = reglas._ULTIMOS.get("conjuntos") or []
    hoy = (reglas._ULTIMOS.get("ahora") or ahora).date()
    # Encendidos y apagados: un conjunto que se apagó hoy también gastó y vendió.
    por_dia = reglas._ULTIMOS.get("totales") or {}
    filas = []
    for c in conjuntos:
        m = reglas.medir(c, "7h", hoy)
        dia = c["dias"].get(hoy.isoformat(), {})
        filas.append({"nombre": _corto(c["nombre"], 200), "campana": _corto(c["campana_nombre"], 200),
                      "cuenta": _corto(c["cuenta"], 200), "gasto": round(m["gasto"], 2),
                      "conv": m["conv"], "ventas": m["ventas"], "ingresos": round(m["ingresos"], 2),
                      "gastoHoy": round(float(dia.get("gasto") or 0), 2),
                      "ventasHoy": float(dia.get("ventas") or 0),
                      **_cambio(c.get("desde_cambio"))})
    filas.sort(key=lambda f: -f["gasto"])

    avisos = []
    lista_avisos = db.avisos_reglas(desde=ahora - timedelta(days=30))
    apagados = {a["id"]: a["quien"] for a in reglas.apagados(lista_avisos)}
    for a in lista_avisos[:300]:
        try:
            datos = json.loads(a["datos"] or "{}")
        except ValueError:
            datos = {}
        avisos.append({
            "creado": _iso(a["creado"]) or "", "conjunto": _corto(a["nombre"] or a["adset_id"], 200),
            "cuenta": _corto(a["cuenta"], 200), "regla": _corto(datos.get("regla") or a["regla"], 120),
            "tipo": a["tipo"] if a["tipo"] in ("apagaria", "dudoso") else "dudoso",
            "dudas": _corto(a["dudas"], 1000) if a["dudas"] else None,
            "valores": _corto(datos.get("valores"), 400), "veredicto": reglas.veredicto(a),
            **({"apagado": {"cuando": _iso(a["apagado_en"]) or "", "quien": apagados[a["id"]]}}
               if a["id"] in apagados else {}),
            "gastoDespues": a["gasto_despues"], "ingresosDespues": a["ingresos_despues"]})

    # Solo lo que se descargó completo: si la última revisión falló, va el de la anterior.
    gasto = reglas._ULTIMOS.get("gasto")
    f = reglas._ULTIMOS.get("foto") or {}
    extra = {"gasto": {
        "cuando": _iso(f["cuando"] or f["intento"]), "intento": _iso(f["intento"]),
        "desde": f["desde"], "hoy": f["hoy"], "anuncios": gasto,
        "tasas": {m: t for m, t in f["tasas"].items() if m != "USD"},
        "faltan": [{"nombre": _corto(x["nombre"], 200), "motivo": _corto(x["motivo"], 300),
                    "cuando": _iso(x["cuando"])} for x in f["faltan"][:50]],
    }} if gasto is not None else {}
    extra.update(_interaccion())
    import parejas
    extra["parejas"] = parejas.para_flujochat()
    extra["otrasVentas"] = otras_ventas()
    lista = reglas._ULTIMOS.get("lista")
    if lista is not None:
        extra["anuncios"] = {"cuando": _iso(reglas._ULTIMOS["ahora"]), "lista": lista}

    return {
        "version": 1, "alcance": "todos", "generado": _iso(ahora), **extra,
        "revision": {"cuando": _iso(estado.get("cuando")), "completa": _iso(estado.get("completa")),
                     "error": _corto(estado.get("error"), 300), "activa": bool(aj["activa"]),
                     "cada": max(1, min(1440, int(aj["cada"]))),
                     "avisos": [_corto(t, 400) for t in avisos_txt[:20]]},
        "dias": [{"dia": d, **{k: round(v, 2) for k, v in t.items()}}
                 for d, t in sorted(por_dia.items())][-31:],
        "conjuntos": filas[:100],
        "reglas": [{"id": _corto(r["id"], 60), "nombre": _corto(r["nombre"], 120),
                    "activa": bool(r["activa"]), "frase": _corto(reglas.frase(r), 500)}
                   for r in reglas.lista()[:40]]
                  + [{"id": f"crecer-{_corto(r['id'], 50)}", "nombre": _corto(r["nombre"], 120),
                      "activa": bool(r["activa"]), "frase": _corto(crecer.frase(r), 500)}
                     for r in crecer.lista()[:10]],
        "avisos": avisos,
    }


def firmar_resumen(cuerpo: bytes, secreto: Optional[str] = None,
                   ahora: Optional[float] = None) -> str:
    secreto = secreto if secreto is not None else _clave()
    llave = hmac.new(secreto.encode(), b"flujochat-resumen-v1", hashlib.sha256).digest()
    ts = int(ahora if ahora is not None else time.time())
    mac = hmac.new(llave, f"{ts}.{hashlib.sha256(cuerpo).hexdigest()}".encode(),
                   hashlib.sha256).hexdigest()
    return f"{ts}.{mac}"


def enviar_resumen(estado: dict) -> bool:
    """Manda el resumen a FlujoChat. Nunca lanza errores: si falla, lo intenta en la próxima
    revisión. Solo anota el código de respuesta (nunca la dirección ni la clave)."""
    if not config.flujochat_configurado():
        return False
    try:
        cuerpo = json.dumps(armar_resumen(estado), ensure_ascii=False).encode("utf-8")
        r = requests.post(f"{config.FLUJOCHAT_API_URL}/ads/resumen", data=cuerpo, timeout=20,
                          headers={"content-type": "application/json",
                                   "x-flujochat-firma": firmar_resumen(cuerpo)})
        if r.status_code >= 400:
            print(f"[flujochat] resumen rechazado: HTTP {r.status_code}", flush=True)
        return r.status_code < 400
    except Exception as e:
        print(f"[flujochat] no se pudo mandar el resumen ({type(e).__name__})", flush=True)
        return False


# --------------------------------------------------------------------------- #
#  Reglas de cada hora: avisos de Telegram y vigilancia (los manda FlujoChat)
# --------------------------------------------------------------------------- #
def productos() -> Optional[list]:
    """Los productos con número en FlujoChat, o None si no se pudo preguntar."""
    if producto_de_numero("0") is None:
        return None
    return sorted({x["producto"] for x in _NUMEROS["lista"]})


def firmar_reglas(cuerpo: bytes, secreto: Optional[str] = None, ahora: Optional[float] = None) -> str:
    secreto = secreto if secreto is not None else _clave()
    llave = hmac.new(secreto.encode(), b"flujochat-reglas-v1", hashlib.sha256).digest()
    ts = int(ahora if ahora is not None else time.time())
    mac = hmac.new(llave, f"{ts}.{hashlib.sha256(cuerpo).hexdigest()}".encode(), hashlib.sha256)
    return f"{ts}.{mac.hexdigest()}"


def enviar_reglas(datos: dict) -> bool:
    """{"version", "proxima", "mensajes": [{"clave", "texto"}]} a POST /ads/reglas."""
    if not config.flujochat_configurado():
        return False
    try:
        cuerpo = json.dumps(datos, ensure_ascii=False).encode("utf-8")
        r = requests.post(f"{config.FLUJOCHAT_API_URL}/ads/reglas", data=cuerpo, timeout=20,
                          headers={"content-type": "application/json",
                                   "x-flujochat-firma": firmar_reglas(cuerpo)})
        if r.status_code >= 400:
            print(f"[horarias] FlujoChat no recibió los avisos: HTTP {r.status_code}", flush=True)
        return r.status_code < 400
    except Exception as e:
        print(f"[horarias] no se pudieron mandar los avisos ({type(e).__name__})", flush=True)
        return False
