"""
ordenes.py
Encender y apagar anuncios desde FlujoChat (en FlujoChat: docs/10 «Encender y apagar»).

FlujoChat no tiene la llave de Facebook. Cada pocos segundos se le pregunta qué órdenes hay
(POST /ads/ordenes, firmado), se cumplen y en el pedido siguiente se le dice cómo quedaron.
FlujoChat entrega cada orden una sola vez y solo si es reciente: nunca se enciende algo por una
orden vieja. Solo cambia lo que pidió una persona; las reglas siguen sin tocar nada.
"""
import hashlib
import hmac
import json
import threading
import time
from typing import Optional

import requests

import config
import db
import facebook_api as fb
import flujochat_source as fc
import foto
import perfiles
import preparacion

CADA = 8                # segundos entre preguntas
SIN_RUTA = 300          # FlujoChat viejo o sin clave: se pregunta menos
CON_ERROR = 30
ESPERA_TANDA = 120      # lo más que se espera a Facebook por todas las órdenes de una tanda

_HILO = None
_PARAR = threading.Event()
_RESPUESTAS = []        # las que FlujoChat todavía no recibió


def firmar(cuerpo: bytes, secreto: Optional[str] = None, ahora: Optional[float] = None) -> str:
    secreto = secreto if secreto is not None else fc._clave()
    llave = hmac.new(secreto.encode(), b"flujochat-ordenes-v1", hashlib.sha256).digest()
    ts = int(ahora if ahora is not None else time.time())
    mac = hmac.new(llave, f"{ts}.{hashlib.sha256(cuerpo).hexdigest()}".encode(),
                   hashlib.sha256).hexdigest()
    return f"{ts}.{mac}"


def _motivo(error) -> str:
    """El motivo para mostrar. Un error de conexión trae la dirección con el token: no sale de aquí."""
    texto = str(error or "Facebook no aceptó el cambio")
    if "access_token" in texto or "://" in texto or "HTTPSConnection" in texto:
        return "No hubo conexión con Facebook. Revisa allá si el cambio quedó."
    return fc._corto(texto, 300)


def _estados_locales(anuncio: dict, nivel: str, encender: bool) -> dict:
    """Cómo quedó, si Facebook aceptó el cambio pero no se pudo volver a leer."""
    nuevo = "ACTIVE" if encender else "PAUSED"
    if nivel == "ad":
        return {anuncio["ad_id"]: nuevo}
    columna, esperaba = (("adset_id", "ADSET_PAUSED") if nivel == "adset"
                         else ("campaign_id", "CAMPAIGN_PAUSED"))
    return {a["ad_id"]: nuevo for a in db.obtener_anuncios()
            if a.get(columna) == anuncio[columna] and a.get("effective_status") == esperaba}


def cumplir(orden: dict, espera_max: float = fb.RITMO_MAX) -> dict:
    """Hace una orden en Facebook. Devuelve la respuesta para FlujoChat y nunca lanza errores."""
    r = {"id": str(orden.get("id")), "ok": False, "error": None, "estados": []}
    try:
        nivel, encender = orden["nivel"], orden["encender"]
        # Apagar es solo del anuncio: nunca una campaña entera.
        if nivel not in ("ad", "adset", "campaign") or not isinstance(encender, bool) \
                or (nivel != "ad" and not encender):
            return {**r, "error": "La plataforma no entendió la orden."}
        anuncio = db.obtener_anuncio(str(orden["adId"]))
        if not anuncio:
            return {**r, "error": "La plataforma no conoce este anuncio."}
        obj_id = {"ad": anuncio["ad_id"], "adset": anuncio.get("adset_id"),
                  "campaign": anuncio.get("campaign_id")}[nivel]
        conexion = anuncio.get("conexion_id")
        hecho = fb.cambiar_estado(obj_id, nivel, encender, conexion, espera_max)
        if hecho.get("eliminado") and not encender:
            # Ya estaba apagado del todo: es lo que se pidió.
            return {**r, "ok": True, "estados": [{"adId": str(anuncio["ad_id"]), "estado": "OTRO"}]}
        if not hecho["ok"]:
            return {**r, "error": _motivo(hecho["error"])}
    except Exception as e:
        print(f"[ordenes] falló una orden ({type(e).__name__})", flush=True)
        return {**r, "error": "La plataforma tuvo un problema y no pudo hacer el cambio."}

    # Desde aquí ya está hecho en Facebook: nada de lo que sigue puede decir que falló.
    r["ok"] = True
    try:
        estados = (fb.leer_estados(obj_id, nivel, conexion)
                   or _estados_locales(anuncio, nivel, encender))
        db.set_estados(estados)
        r["estados"] = [{"adId": str(i), "estado": e} for i, e in list(estados.items())[:500]]
        nombre = {"ad": anuncio.get("nombre"), "adset": anuncio.get("adset_nombre"),
                  "campaign": anuncio.get("campaign_nombre")}[nivel]
        db.registrar_bitacora("estado", nombre=str(nombre or "")[:120], obj_id=str(obj_id),
                              nivel=nivel, cuenta=anuncio.get("cuenta_nombre"),
                              valor_nuevo=1 if encender else 0,
                              detalle="activado" if encender else "pausado", usuario="FlujoChat")
    except Exception as e:
        print(f"[ordenes] hecho, pero no se pudo anotar ({type(e).__name__})", flush=True)
        r["estados"] = r["estados"] or [{"adId": str(anuncio["ad_id"]),
                                         "estado": "ACTIVE" if encender else "PAUSED"}]
    return r


def vuelta() -> float:
    """Pregunta, cumple y deja listas las respuestas. Devuelve cuántos segundos esperar."""
    if not config.flujochat_configurado():
        return SIN_RUTA
    enviadas = _RESPUESTAS[:50]
    claves = perfiles.RESPUESTAS[:50]
    cuerpo = json.dumps({"resultados": enviadas, "claves": claves}, ensure_ascii=False).encode("utf-8")
    try:
        r = requests.post(f"{config.FLUJOCHAT_API_URL}/ads/ordenes", data=cuerpo, timeout=20,
                          headers={"content-type": "application/json",
                                   "x-flujochat-firma": firmar(cuerpo)})
    except Exception as e:
        print(f"[ordenes] FlujoChat no respondió ({type(e).__name__})", flush=True)
        return CON_ERROR
    if r.status_code == 404:
        return SIN_RUTA
    if r.status_code == 400:
        # No las entendió: repetirlas no sirve. FlujoChat dirá que no se confirmó el cambio.
        del _RESPUESTAS[:len(enviadas)]
        del perfiles.RESPUESTAS[:len(claves)]
    if r.status_code >= 400:
        print(f"[ordenes] FlujoChat respondió {r.status_code}", flush=True)
        return CON_ERROR
    del _RESPUESTAS[:len(enviadas)]
    del perfiles.RESPUESTAS[:len(claves)]
    respuesta = r.json()
    if respuesta.get("perfiles"):         # alguien pulsó «Traer las claves» en Ajustes → Meta
        perfiles.mandar()
    if respuesta.get("claves"):           # y pegó allá una clave nueva
        perfiles.recibir(respuesta["claves"])
    if respuesta.get("copias"):           # Claude duplicó un conjunto
        preparacion.sin_fallar(preparacion.recibir, respuesta["copias"])
    if respuesta.get("foto"):             # alguien pulsó «Actualizar ahora» en FlujoChat
        threading.Thread(target=foto.tomar, kwargs={"a_fondo": True}, name="foto-pedida",
                         daemon=True).start()
    ordenes = respuesta.get("ordenes") or []
    limite = time.monotonic() + ESPERA_TANDA
    for orden in ordenes:
        queda = max(0, limite - time.monotonic())
        _RESPUESTAS.append(cumplir(orden, min(fb.RITMO_MAX, queda)))
    return 0 if ordenes else CADA


def _bucle() -> None:
    espera = 5
    while not _PARAR.wait(espera):
        try:
            espera = vuelta()
        except Exception as e:
            print(f"[ordenes] error ({type(e).__name__})", flush=True)
            espera = CON_ERROR


def iniciar() -> None:
    global _HILO
    if not (_HILO and _HILO.is_alive()):
        _PARAR.clear()
        _HILO = threading.Thread(target=_bucle, name="ordenes", daemon=True)
        _HILO.start()
