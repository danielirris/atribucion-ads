"""
servicios.py
Los trabajos en segundo plano (Facebook, ventas, reglas y órdenes de FlujoChat). Se arrancan una
sola vez por proceso, los llame arranque.py al desplegar o app.py al abrir la página.
"""
import threading

import automaticas
import db
import facebook_api as fb
import foto
import horarias
import ordenes
import preparacion
import reglas

_LOCK = threading.Lock()


def iniciar() -> None:
    with _LOCK:
        db.init_db()
        fb.inicializar_api()
        fb.iniciar_polling()      # hilo de polling de Facebook + sync de ventas (Sheets/Supabase)
        foto.iniciar()            # la única lectura del gasto de Meta, cada 15 minutos
        reglas.iniciar()          # revisa las reglas; solo cambia algo en Facebook si se encendió su automático
        horarias.iniciar()        # las reglas de cada hora en punto (empiezan en simulación)
        automaticas.iniciar()     # las reglas por conjunto, cada 5 minutos (solo simulan)
        preparacion.iniciar()     # cada minuto, lo que Meta aún prepara o revisa (solo lee)
        ordenes.iniciar()         # encender y apagar lo que una persona pidió desde FlujoChat
