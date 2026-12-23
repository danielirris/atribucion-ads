"""
servicios.py
Los trabajos en segundo plano (Facebook, ventas, reglas y órdenes de FlujoChat). Se arrancan una
sola vez por proceso, los llame arranque.py al desplegar o app.py al abrir la página.
"""
import threading

import db
import facebook_api as fb
import ordenes
import reglas

_LOCK = threading.Lock()


def iniciar() -> None:
    with _LOCK:
        db.init_db()
        fb.inicializar_api()
        fb.iniciar_polling()      # hilo de polling de Facebook + sync de ventas (Sheets/Supabase)
        reglas.iniciar()          # reglas de apagado: SOLO AVISAN, no cambian nada en Facebook
        ordenes.iniciar()         # encender y apagar lo que una persona pidió desde FlujoChat
