"""
perfiles.py
Las claves de Meta que se comparten con FlujoChat (en FlujoChat: docs/10 «Ajustes → Meta»).

FlujoChat guarda la clave de cada perfil; aquí queda una copia para que el gasto y las reglas no
dependan de él. Las claves van cifradas (AES-256-GCM) dentro de un pedido firmado, y nunca se
escriben en pantalla ni en los registros. Solo se mandan cuando una persona las pide allá.
"""
import base64
import hashlib
import hmac
import json
import os
import threading
import time
from typing import Optional

import requests

import config
import db
import facebook_api as fb
import flujochat_source as fc
import foto

RESPUESTAS = []         # cómo le fue a cada clave nueva; las manda ordenes.py


def _llave(secreto: str) -> bytes:
    return hmac.new(secreto.encode(), b"flujochat-claves-cifrado-v1", hashlib.sha256).digest()


def cerrar(datos: dict, para: str = "flujochat", secreto: Optional[str] = None) -> str:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    iv = os.urandom(12)
    sobre = iv + AESGCM(_llave(secreto or fc._clave())).encrypt(
        iv, json.dumps(datos, ensure_ascii=False).encode("utf-8"), para.encode())
    return base64.urlsafe_b64encode(sobre).decode().rstrip("=")


def abrir(sobre: str, para: str = "plataforma", secreto: Optional[str] = None) -> dict:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    crudo = base64.urlsafe_b64decode(sobre + "=" * (-len(sobre) % 4))
    return json.loads(AESGCM(_llave(secreto or fc._clave())).decrypt(crudo[:12], crudo[12:], para.encode()))


def firmar(cuerpo: bytes, secreto: Optional[str] = None, ahora: Optional[float] = None) -> str:
    llave = hmac.new((secreto or fc._clave()).encode(), b"flujochat-perfiles-v1", hashlib.sha256).digest()
    ts = int(ahora if ahora is not None else time.time())
    mac = hmac.new(llave, f"{ts}.{hashlib.sha256(cuerpo).hexdigest()}".encode(), hashlib.sha256)
    return f"{ts}.{mac.hexdigest()}"


def mandar() -> bool:
    """Manda a FlujoChat las conexiones guardadas. Aquí no cambia nada."""
    try:
        conexiones = [{"id": c["id"], "nombre": (c.get("alias") or f"Conexión {c['id']}").strip()[:100],
                       "appId": c.get("app_id") or None, "appSecret": c.get("app_secret") or None,
                       "token": c["token"].strip()}
                      for c in db.obtener_conexiones(solo_activas=True) if (c.get("token") or "").strip()]
        cuerpo = json.dumps({"sobre": cerrar({"conexiones": conexiones})}).encode()
        r = requests.post(f"{config.FLUJOCHAT_API_URL}/ads/perfiles", data=cuerpo, timeout=20,
                          headers={"content-type": "application/json",
                                   "x-flujochat-firma": firmar(cuerpo)})
        print(f"[perfiles] {len(conexiones)} perfiles para FlujoChat: respondió {r.status_code}", flush=True)
        return r.ok
    except Exception as e:
        print(f"[perfiles] no se pudieron mandar ({type(e).__name__})", flush=True)
        return False


def _guardar(clave: dict) -> dict:
    """Prueba una clave nueva y, si Facebook la acepta, la deja en su conexión (o crea una)."""
    r = {"perfil": str(clave["perfil"]), "version": clave["version"], "conexion": None, "error": None}
    try:
        app_id, secreto = clave.get("appId"), clave.get("appSecret")
        prueba = fb.probar_conexion(clave["token"], app_id, secreto)
        if not prueba["ok"]:
            texto = str(prueba["error"] or "")
            limpio = clave["token"] not in texto and "access_token" not in texto and "://" not in texto
            return {**r, "error": fc._corto(texto, 300) if texto and limpio
                    else "Facebook no aceptó la clave en la plataforma de anuncios"}
        con = db.conexion_de_perfil(r["perfil"], clave.get("conexion"))
        if con:
            # El número de la conexión no cambia: los anuncios y las reglas lo usan.
            db.actualizar_conexion(con["id"], token=clave["token"], app_id=app_id, app_secret=secreto,
                                   perfil_id=r["perfil"], ultimo_error=None)
            r["conexion"] = con["id"]
        else:
            r["conexion"] = db.agregar_conexion(clave["nombre"], clave["token"], app_id, secreto)
            db.actualizar_conexion(r["conexion"], perfil_id=r["perfil"])
        return r
    except Exception as e:
        print(f"[perfiles] falló una clave ({type(e).__name__})", flush=True)
        return {**r, "error": "La plataforma tuvo un problema y no pudo guardar la clave"}


def recibir(sobre: str) -> None:
    """Las claves nuevas que mandó FlujoChat. La respuesta sale en la próxima pregunta por órdenes."""
    try:
        claves = abrir(sobre)["claves"]
    except Exception as e:
        print(f"[perfiles] no se pudo abrir el sobre ({type(e).__name__})", flush=True)
        return
    hechas = [_guardar(c) for c in claves]
    RESPUESTAS.extend(hechas)
    if any(not h["error"] for h in hechas):
        threading.Thread(target=foto.tomar, kwargs={"a_fondo": True, "max_edad": 0},
                         name="foto-clave", daemon=True).start()
