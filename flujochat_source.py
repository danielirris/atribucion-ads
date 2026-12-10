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
(rechazada después) se quita, y una corregida (otro monto o anuncio) se actualiza.
"""
import hashlib
import hmac
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import requests

import config
import db

HOJA = "FlujoChat"
DIAS = 45
MAX_PAGINAS = 20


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


def sincronizar() -> dict:
    """Importa, actualiza y quita ventas de FlujoChat y anota si la lectura fue completa."""
    if not config.flujochat_configurado():
        return {"ok": False, "insertadas": 0, "error": "FlujoChat no configurado "
                "(faltan FLUJOCHAT_API_URL o FLUJOCHAT_SSO_SECRET)."}
    try:
        r = _sincronizar()
    except Exception as e:
        # Los RuntimeError de _traer ya dicen qué revisar y no llevan direcciones ni claves.
        motivo = str(e) if isinstance(e, RuntimeError) else db.motivo_lectura(e)
        db.marcar_lectura_ventas(HOJA, False, motivo)
        return {"ok": False, "insertadas": 0, "error": str(e)}
    if r["completo"]:
        db.marcar_lectura_ventas(HOJA, True)
    else:
        db.marcar_lectura_ventas(HOJA, False, f"solo entregó {r['leidas']} ventas: pueden "
                                              "faltar las nuevas")
    if r["quitadas"] or r["actualizadas"]:
        db.set_config("ventas_cambio", db.a_texto(db.ahora()))
    return r


def _sincronizar() -> dict:
    import supabase_source   # _moneda_de: país → moneda, la misma regla que Supabase
    ventas, completo = _todas()
    ya = db.ventas_por_ext(HOJA)
    insertadas = actualizadas = quitadas = sin_valor = sin_periodo = 0
    for v in ventas:
        ext_id = str(v["id"])
        if not v.get("valida"):
            if ext_id in ya:
                quitadas += db.borrar_venta_ext(HOJA, ext_id)
            continue
        if v.get("monto") is not None and v.get("moneda"):
            valor, moneda_col = float(v["monto"]), v["moneda"]
        elif v.get("montoUsd") is not None:
            valor, moneda_col = float(v["montoUsd"]), "USD"
        else:
            sin_valor += 1
            continue
        pais = (v.get("pais") or "").strip() or None
        moneda = supabase_source._moneda_de(pais, moneda_col)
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
    return {"ok": True, "insertadas": insertadas, "actualizadas": actualizadas,
            "quitadas": quitadas, "sin_valor": sin_valor, "sin_periodo": sin_periodo,
            "leidas": len(ventas), "completo": completo, "error": None}
