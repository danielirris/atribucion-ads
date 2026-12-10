"""Entrada desde FlujoChat sin volver a escribir la contraseña.

FlujoChat firma un permiso corto para sus dueños y abre la app con ``?sso=<permiso>``.
El permiso es ``v1.<datos>.<firma>``: ``datos`` es JSON en base64url con ``exp`` (segundos
Unix) y ``n`` (un valor al azar); ``firma`` es HMAC-SHA256 de ``v1.<datos>`` con la clave
compartida ``FLUJOCHAT_SSO_SECRET`` (la misma en los dos servidores).

- Vence en minutos y sirve UNA sola vez (se recuerdan los ``n`` usados hasta que vencen).
- Sin la clave configurada no se acepta ningún permiso: solo usuario y contraseña.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import threading
import time

#: Un permiso que dice durar más que esto se rechaza (aunque la firma sea buena).
MAX_VIDA_SEG = 300
_MIN_CLAVE = 32

_usados: dict[str, float] = {}
_lock = threading.Lock()


def clave() -> str:
    return os.getenv("FLUJOCHAT_SSO_SECRET", "").strip()


def _b64(datos: str) -> bytes:
    return base64.urlsafe_b64decode(datos + "=" * (-len(datos) % 4))


def firmar(secreto: str, exp: int, nonce: str) -> str:
    """Solo para pruebas: FlujoChat firma igual en su lado."""
    datos = base64.urlsafe_b64encode(
        json.dumps({"exp": exp, "n": nonce}, separators=(",", ":")).encode()
    ).decode().rstrip("=")
    firma = hmac.new(secreto.encode(), f"v1.{datos}".encode(), hashlib.sha256).digest()
    return f"v1.{datos}.{base64.urlsafe_b64encode(firma).decode().rstrip('=')}"


def verificar(permiso: str, secreto: str | None = None, ahora: float | None = None) -> bool:
    """¿El permiso es válido, vigente y nunca usado? Si sí, queda gastado."""
    secreto = clave() if secreto is None else secreto
    ahora = time.time() if ahora is None else ahora
    if len(secreto) < _MIN_CLAVE or not permiso or len(permiso) > 600:
        return False
    partes = permiso.split(".")
    if len(partes) != 3 or partes[0] != "v1":
        return False
    try:
        esperada = hmac.new(
            secreto.encode(), f"v1.{partes[1]}".encode(), hashlib.sha256
        ).digest()
        if not hmac.compare_digest(esperada, _b64(partes[2])):
            return False
        datos = json.loads(_b64(partes[1]))
        exp = float(datos["exp"])
        nonce = str(datos["n"])
    except (ValueError, KeyError, TypeError):
        return False
    if not (ahora < exp <= ahora + MAX_VIDA_SEG) or not 16 <= len(nonce) <= 64:
        return False
    with _lock:
        for viejo, vence in list(_usados.items()):
            if vence <= ahora:
                del _usados[viejo]
        if nonce in _usados:
            return False
        _usados[nonce] = exp
    return True
