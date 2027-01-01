"""
facebook_api.py
Conexión con la Facebook Marketing API — MULTI-BUSINESS / MULTI-TOKEN.

Cada "conexión" (fila en la tabla `conexiones`) representa un Business con su
token de Usuario del Sistema. Una app central (APP_ID/APP_SECRET del .env) se usa
por defecto, pero cada conexión puede traer su propio app_id/app_secret.

La app:
  - Descubre automáticamente TODAS las cuentas publicitarias accesibles por cada
    token (no hay que listar los act_ a mano).
  - Carga los anuncios (activos y pausados) de todas las cuentas de todas las
    conexiones y los guarda con su conexion_id / cuenta_id / cuenta_nombre.
  - Trae Insights (gasto, CPM, CTR, conversaciones) por anuncio, agregando todo.
  - Cambia presupuesto y duplica usando el token correcto de cada anuncio.

Compatibilidad: si NO hay conexiones en la BD pero el .env tiene credenciales de
una sola cuenta, se usa esa como conexión implícita (conexion_id = 0).

Nada tumba la app: los errores por conexión/cuenta se acumulan y se muestran.
"""
import json
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor
import traceback
import time
from datetime import date, datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

import config
import db
import flujochat_source
import identidad
import parejas
import preparacion
import pixeles
import numeros

# --- Import defensivo del SDK ---
SDK_DISPONIBLE = True
SDK_ERROR_IMPORT = None
try:
    from facebook_business.api import FacebookAdsApi
    from facebook_business.session import FacebookSession
    from facebook_business.adobjects.adaccount import AdAccount
    from facebook_business.adobjects.user import User
    from facebook_business.adobjects.ad import Ad
    from facebook_business.adobjects.adset import AdSet
    from facebook_business.adobjects.campaign import Campaign
    from facebook_business.adobjects.adcreative import AdCreative
    from facebook_business.adobjects.page import Page
    from facebook_business.exceptions import FacebookRequestError
except Exception as e:  # pragma: no cover
    SDK_DISPONIBLE = False
    SDK_ERROR_IMPORT = str(e)
    FacebookRequestError = Exception

# ID de la conexión implícita basada en el .env (una sola cuenta).
ENV_CONEXION_ID = 0

# Tipos de acción que cuentan como "conversación iniciada" (mensajería).
_MSG_DEFAULT = [
    "onsite_conversion.messaging_conversation_started_7d",
    "onsite_conversion.total_messaging_connection",
    "messaging_conversation_started_7d",
]
MSG_ACTION_TYPES = [t.strip() for t in
                    os.getenv("MSG_ACTION_TYPES", ",".join(_MSG_DEFAULT)).split(",")
                    if t.strip()]

# Tipos de acción que cuentan como COMPRA (para las ventas/ingresos de Meta).
PURCHASE_ACTION_TYPES = {
    "purchase", "omni_purchase", "offsite_conversion.fb_pixel_purchase",
    "onsite_web_purchase", "onsite_conversion.purchase",
    "web_in_store_purchase", "onsite_web_app_purchase",
}

# Estado compartido con la UI.
_ESTADO_LOCK = threading.Lock()
ESTADO = {
    "api_ok": False,
    "ultimo_polling": None,
    "ultimo_error": None,
    "num_anuncios": 0,
    "num_cuentas": 0,
    "num_conexiones": 0,
    "polling_activo": False,
    "uso_api": None,        # % de uso máx. reportado por Facebook (0-100)
    "throttled": False,     # True si Facebook nos frenó en el último ciclo
    "throttled_ts": None,   # cuándo fue el último freno (para que el aviso se limpie solo)
    "freno_general_ts": None,  # último freno de TODA una conexión (no de una sola cuenta)
    "llamados_ciclo": 0,    # llamados a Facebook en el último ciclo
    "pendientes_presupuesto": 0,  # cambios de presupuesto en cola por el límite
    "mensajes": [],
}

# --- Control de ritmo / límite de la API (rate limiting) ------------------- #
# Pausa breve entre cuentas para no golpearlas todas a la vez.
STAGGER_SEG = float(os.getenv("FB_STAGGER_SEG", "0.7"))
# Si el uso reportado supera este %, saltamos la cuenta y la reintentamos luego.
UMBRAL_USO = int(os.getenv("FB_UMBRAL_USO", "80"))
# Códigos de error de Facebook que significan "vas muy rápido / límite".
_RATE_LIMIT_CODES = {4, 17, 32, 613, 80000, 80001, 80002, 80003, 80004,
                     80005, 80006, 80008, 80009, 80014}
# Estos límites son de UNA cuenta publicitaria: las demás se pueden seguir consultando.
# https://developers.facebook.com/docs/graph-api/overview/rate-limiting/
_LIMITES_DE_CUENTA = {80000, 80003, 80004, 80014}
ESPERA_LIMITE_MIN = 12      # cuánto se espera si Facebook no dice cuánto


def _es_limite_de_cuenta(e) -> bool:
    try:
        return int(e.api_error_code()) in _LIMITES_DE_CUENTA
    except Exception:
        return False


def _es_rate_limit(e) -> bool:
    """True si el error es por límite de frecuencia de Facebook."""
    try:
        if int(e.api_error_code()) in _RATE_LIMIT_CODES:
            return True
    except Exception:
        pass
    txt = str(e).lower()
    return ("call to this ad-account" in txt or "rate limit" in txt
            or "too many calls" in txt or "#80004" in txt or "user request limit" in txt)


def _uso_de_headers(headers, campos=("call_count", "total_cputime", "total_time",
                                     "acc_id_util_pct")) -> Optional[int]:
    """El valor más alto de `campos` en el header de uso de Facebook. Por defecto, el % de
    uso (0-100)."""
    import json
    try:
        raw = None
        for k in ("x-business-use-case-usage", "X-Business-Use-Case-Usage",
                  "x-ad-account-usage", "X-Ad-Account-Usage"):
            if headers and headers.get(k):
                raw = headers.get(k)
                break
        if not raw:
            return None
        data = json.loads(raw)
        maxp = 0
        # x-business-use-case-usage trae listas por cuenta; x-ad-account-usage, los datos directos.
        vals = [data, *data.values()] if isinstance(data, dict) else [data]
        for lst in vals:
            for item in (lst if isinstance(lst, list) else [lst]):
                if isinstance(item, dict):
                    for kk in campos:
                        try:
                            maxp = max(maxp, int(item.get(kk, 0) or 0))
                        except Exception:
                            pass
        return maxp
    except Exception:
        return None


def _uso_de_error(e) -> Optional[int]:
    try:
        return _uso_de_headers(e.http_headers())
    except Exception:
        return None


def _espera_de_error(e) -> Optional[int]:
    """Minutos que Facebook pide esperar, o None si no lo dice."""
    try:
        minutos = _uso_de_headers(e.http_headers(), ("estimated_time_to_regain_access",))
    except Exception:
        return None
    return min(minutos, 24 * 60) if minutos and minutos > 0 else None


def _dormir(seg: float) -> None:
    """Pausa que respeta la señal de parada del hilo (no bloquea el apagado)."""
    if seg > 0:
        _POLLING_STOP.wait(seg)


RITMO_MAX = 65              # dos esperas de medio minuto
SIN_RITMO = ("Facebook solo acepta un cambio cada pocos segundos en esta cuenta y no recibió este. "
             "Espera un minuto e inténtalo otra vez.")


def _espera_de_ritmo(e) -> Optional[int]:
    """Segundos que hay que esperar si Facebook dice «1 cambio cada N segundos». Los demás límites
    duran minutos: esperar aquí no sirve, y devuelve None."""
    try:
        if int(e.api_error_code()) != 613:
            return None
        cada = re.search(r"per (\d+) seconds?", str(e.api_error_message() or ""))
    except Exception:
        return None
    seg = int(cada[1]) + 1 if cada else 0
    return seg if 0 < seg <= RITMO_MAX else None


def _con_ritmo(fn, espera_max: float = RITMO_MAX):
    """Hace el cambio y, si Facebook pide ir más despacio, espera lo que diga y lo repite."""
    while True:
        try:
            return fn()
        except FacebookRequestError as e:
            seg = _espera_de_ritmo(e)
            if not seg or seg > espera_max or _POLLING_STOP.is_set():
                raise
            espera_max -= seg
            _dormir(seg)


def _contar_llamado() -> None:
    with _ESTADO_LOCK:
        ESTADO["llamados_ciclo"] = ESTADO.get("llamados_ciclo", 0) + 1


def _reiniciar_ciclo() -> None:
    with _ESTADO_LOCK:
        ESTADO["llamados_ciclo"] = 0
        ESTADO["throttled"] = False


# Cuentas que llegaron a su límite y hasta cuándo no se consultan:
# {(conexión, cuenta, consulta): {"nombre", "motivo", "hasta"}}. Si Facebook dice cuánto
# esperar, la pausa vale para toda la cuenta (consulta=None). Si no lo dice, solo para la
# consulta que falló, porque las demás pueden tener otro cupo. Nunca frena los cambios que
# hace el usuario (presupuesto, encender, duplicar). Está en memoria: se borra al reiniciar.
_PAUSAS: dict = {}
_PAUSAS_LOCK = threading.Lock()


def _hora_pausa(hasta) -> str:
    return hasta.strftime("%H:%M" if hasta.date() == db.ahora().date() else "%d/%m %H:%M")


def _pausa(con, cta, consulta: str) -> Optional[str]:
    """Por qué no se debe consultar esta cuenta ahora, o None si se puede."""
    ahora = db.ahora()
    with _PAUSAS_LOCK:
        for clave in ((con["id"], cta["act_id"], None), (con["id"], cta["act_id"], consulta)):
            p = _PAUSAS.get(clave)
            if p and p["hasta"] > ahora:
                return f"{p['motivo']}, en espera hasta las {_hora_pausa(p['hasta'])}"
            _PAUSAS.pop(clave, None)
    return None


def cuentas_en_espera() -> list:
    """Pausas vigentes, para el diagnóstico: [{"nombre", "consulta", "motivo", "hasta"}]."""
    ahora = db.ahora()
    with _PAUSAS_LOCK:
        return sorted(({"nombre": p["nombre"], "consulta": consulta or "todas",
                        "motivo": p["motivo"], "hasta": _hora_pausa(p["hasta"])}
                       for (_con, _act, consulta), p in _PAUSAS.items() if p["hasta"] > ahora),
                      key=lambda x: (x["nombre"], x["consulta"]))


def _marcar_throttle(e, con, cta, consulta: str) -> bool:
    """Anota un límite de Facebook. Si es de UNA cuenta, la pone en espera y devuelve True:
    se puede seguir con las demás. Si no (o si falló la conexión: cta=None), devuelve False:
    hay que dejar de consultar esa conexión."""
    uso, minutos, ahora = _uso_de_error(e), _espera_de_error(e), db.ahora()
    de_cuenta = bool(cta) and _es_limite_de_cuenta(e)
    nombre, motivo = (cta["name"] if cta else con["alias"]), motivo_seguro(e)
    if de_cuenta:
        hasta = ahora + timedelta(minutes=minutos or ESPERA_LIMITE_MIN)
        clave = (con["id"], cta["act_id"], None if minutos else consulta)
        with _PAUSAS_LOCK:
            previa = _PAUSAS.get(clave)
            if not previa or previa["hasta"] < hasta:
                _PAUSAS[clave] = {"nombre": nombre, "motivo": motivo, "hasta": hasta}
        sigue = f"En espera hasta las {_hora_pausa(hasta)}; sigo con las demás cuentas."
    else:
        _set_estado(freno_general_ts=ahora)
        sigue = "Salto el resto de esta conexión."
    _set_estado(throttled=True, throttled_ts=ahora,
                uso_api=(uso if uso is not None else ESTADO.get("uso_api")),
                ultimo_error=f"Facebook aplicó su límite de uso en {nombre}.")
    texto = (f"Límite de Facebook en {nombre} (consulta: {consulta}; {motivo}; "
             f"uso {uso if uso is not None else '?'}%; "
             f"espera pedida: {f'{minutos} min' if minutos else 'no la dice'}). {sigue}")
    _log(texto)
    print(f"[facebook] {texto}", flush=True)      # para verlo en los registros del servidor
    return de_cuenta


def _hace_poco(ts, minutos: int) -> bool:
    try:
        return bool(ts) and (db.ahora() - ts).total_seconds() < minutos * 60
    except Exception:
        return True


def _throttled_reciente(minutos: int = 12) -> bool:
    """True solo si hubo un freno de Facebook en los últimos `minutos`.
    Así el aviso de la UI se limpia solo cuando ya se recuperó."""
    with _ESTADO_LOCK:
        ts = ESTADO.get("throttled_ts") if ESTADO.get("throttled") else None
    return _hace_poco(ts, minutos)


def _freno_general_reciente(minutos: int = 12) -> bool:
    """Como `_throttled_reciente`, pero sin contar los límites de una sola cuenta."""
    with _ESTADO_LOCK:
        ts = ESTADO.get("freno_general_ts")
    return _hace_poco(ts, minutos)

_POLLING_THREAD = None
_POLLING_STOP = threading.Event()


def _log(msg: str) -> None:
    with _ESTADO_LOCK:
        ts = db.a_texto(db.ahora())
        ESTADO["mensajes"].insert(0, f"[{ts}] {msg}")
        del ESTADO["mensajes"][30:]


def _set_estado(**kwargs) -> None:
    with _ESTADO_LOCK:
        ESTADO.update(kwargs)


def obtener_estado() -> dict:
    with _ESTADO_LOCK:
        return dict(ESTADO)


# --------------------------------------------------------------------------- #
#  Construcción de sesiones/API por conexión
# --------------------------------------------------------------------------- #
# Todas las solicitudes a Facebook pasan por `_Api.call`: también cada página de una lista larga.
TIPOS_SOLICITUD = ("Gasto y resultados", "Lista de anuncios", "Presupuestos y datos sueltos", "Cambios")


def tipo_solicitud(metodo: str, ruta) -> str:
    if metodo != "GET":
        return TIPOS_SOLICITUD[3]
    partes = ruta if isinstance(ruta, (tuple, list)) else str(ruta).split("?")[0].strip("/").split("/")
    fin, padre = str(partes[-1]), str(partes[-2]) if len(partes) > 1 else ""
    if fin == "insights":
        return TIPOS_SOLICITUD[0]
    return TIPOS_SOLICITUD[1] if fin == "ads" and padre.startswith("act_") else TIPOS_SOLICITUD[2]


def _anotar_solicitud(tipo: str, freno: bool = False, uso: Optional[int] = None) -> None:
    try:
        db.sumar_solicitud_fb(tipo, freno, uso)
    except Exception:          # contar nunca puede dañar la solicitud
        pass


if SDK_DISPONIBLE:
    class _Api(FacebookAdsApi):
        def call(self, method, path, *args, **kwargs):
            tipo = tipo_solicitud(method, path)
            try:
                r = super().call(method, path, *args, **kwargs)
            except FacebookRequestError as e:
                _anotar_solicitud(tipo, _es_rate_limit(e), _uso_de_error(e))
                raise
            except Exception:
                _anotar_solicitud(tipo)
                raise
            _anotar_solicitud(tipo, uso=_uso_de_headers(r.headers()))
            return r


def _api_desde(token: str, app_id: Optional[str], app_secret: Optional[str]):
    """Crea una instancia FacebookAdsApi aislada (no toca el default global)."""
    session = FacebookSession(
        app_id=app_id or config.APP_ID or None,
        # El App Secret del entorno solo sirve para su propia app: con otra, Facebook rechaza la clave.
        app_secret=app_secret or (config.APP_SECRET if app_id in (None, "", config.APP_ID) else "") or None,
        access_token=token,
    )
    return _Api(session)


def _conexiones_efectivas() -> list:
    """
    Lista de conexiones a usar: las activas de la BD y, si no hay ninguna pero el
    .env tiene credenciales, una conexión implícita basada en el .env.
    Cada item: {"id","alias","token","app_id","app_secret","env_account"}.
    """
    cons = [c for c in db.obtener_conexiones(solo_activas=True) if c.get("token")]
    if cons:
        return [{
            "id": c["id"], "alias": c.get("alias") or f"Conexión {c['id']}",
            "token": c["token"], "app_id": c.get("app_id"),
            "app_secret": c.get("app_secret"), "env_account": None,
        } for c in cons]
    # Fallback al .env (una sola cuenta).
    if config.facebook_configurado():
        return [{
            "id": ENV_CONEXION_ID, "alias": "ENV (.env)",
            "token": config.ACCESS_TOKEN, "app_id": config.APP_ID,
            "app_secret": config.APP_SECRET, "env_account": config.AD_ACCOUNT_ID,
        }]
    return []


def _api_para_conexion(conexion_id: Optional[int]):
    """Devuelve un FacebookAdsApi para la conexión indicada (o None)."""
    if not SDK_DISPONIBLE:
        return None
    if conexion_id in (None, ENV_CONEXION_ID):
        if config.facebook_configurado():
            return _api_desde(config.ACCESS_TOKEN, config.APP_ID, config.APP_SECRET)
        return None
    c = db.obtener_conexion(conexion_id)
    if not c or not c.get("token"):
        return None
    return _api_desde(c["token"], c.get("app_id"), c.get("app_secret"))


def inicializar_api() -> bool:
    """Compat: True si hay al menos una conexión utilizable."""
    if not SDK_DISPONIBLE:
        _set_estado(api_ok=False, ultimo_error=f"SDK no disponible: {SDK_ERROR_IMPORT}")
        return False
    cons = _conexiones_efectivas()
    if not cons:
        _set_estado(api_ok=False,
                    ultimo_error="No hay conexiones. Agrega un token en 'Conexiones' "
                                 "o define credenciales en .env.")
        return False
    _set_estado(num_conexiones=len(cons))
    return True


# --------------------------------------------------------------------------- #
#  Descubrimiento de cuentas
# --------------------------------------------------------------------------- #
# Monedas SIN centavos (zero-decimal) en la API de Facebook: los montos vienen y se
# envían en UNIDADES ENTERAS, no en centavos (offset 1). Las demás usan centavos (100).
# Ej.: 16.000 COP se envía/recibe como 16000, no como 1.600.000.
_MONEDAS_SIN_CENTAVOS = {"COP", "CLP", "PYG", "JPY", "KRW", "VND", "ISK", "CRC", "UGX",
                         "XAF", "XOF", "XPF", "GNF", "RWF", "KMF", "DJF", "BIF", "VUV", "MGA"}


def _offset_moneda(moneda) -> int:
    """100 para monedas con centavos; 1 para las zero-decimal (COP, CLP, JPY, …)."""
    return 1 if str(moneda or "").upper() in _MONEDAS_SIN_CENTAVOS else 100


def _minimo_de(cuenta) -> Optional[float]:
    """El presupuesto diario más bajo que Facebook acepta en esa cuenta, en su moneda."""
    try:
        return float(cuenta.get("min_daily_budget")) / _offset_moneda(cuenta.get("currency")) or None
    except (TypeError, ValueError):
        return None


_MINIMOS: dict = {}            # {"act_…": presupuesto diario mínimo}, de la última lista de cuentas


def minimo_diario(act_id) -> Optional[float]:
    return _MINIMOS.get(str(act_id))


def _descubrir_cuentas(api, env_account: Optional[str] = None) -> list:
    """
    Devuelve [{"act_id","account_id","name"}] accesibles por el token.
    Si env_account está dado (conexión .env), usa solo esa cuenta.
    """
    campos = ["account_id", "name", "business_country_code", "currency", "timezone_name",
              "min_daily_budget"]
    if env_account:
        try:
            acc = AdAccount(env_account, api=api).api_get(fields=campos)
            return [{"act_id": env_account,
                     "account_id": acc.get("account_id"),
                     "name": acc.get("name") or env_account,
                     "pais": acc.get("business_country_code"),
                     "moneda": acc.get("currency"), "zona": acc.get("timezone_name"),
                     "minimo": _minimo_de(acc)}]
        except Exception:
            return [{"act_id": env_account, "account_id": env_account.replace("act_", ""),
                     "name": env_account, "pais": None, "moneda": None}]
    cuentas = []
    accts = User(fbid="me", api=api).get_ad_accounts(fields=campos, params={"limit": 200})
    for a in accts:
        acc_id = a.get("account_id")
        act_id = a.get("id") or (f"act_{acc_id}" if acc_id else None)
        if not act_id:
            continue
        cuentas.append({"act_id": act_id, "account_id": acc_id,
                        "name": a.get("name") or act_id,
                        "pais": a.get("business_country_code"),
                        "moneda": a.get("currency"), "zona": a.get("timezone_name"),
                        "minimo": _minimo_de(a)})
    return cuentas


# Las cuentas de cada conexión casi no cambian: preguntarlas antes de CADA descarga gastaba
# tiempo y cupo de Facebook. cargar_todo (cada 30 min o "Recargar Facebook") las renueva.
_CUENTAS: dict = {}
_CUENTAS_LOCKS: dict = {}
_CUENTAS_LOCK = threading.Lock()
CUENTAS_SEG = 1800


def _cuentas_de(con, api, renovar: bool = False) -> list:
    """Las cuentas de una conexión, guardadas media hora. Un fallo o una lista vacía no se guarda."""
    clave = (con["id"], con["token"], con.get("env_account"))
    with _CUENTAS_LOCK:
        lock = _CUENTAS_LOCKS.setdefault(clave, threading.Lock())
    with lock:                # varias descargas a la vez: pregunta una y las demás la esperan
        e = _CUENTAS.get(clave)
        if renovar or not e or time.time() - e[0] >= CUENTAS_SEG:
            cuentas = _descubrir_cuentas(api, con.get("env_account"))
            _MINIMOS.update({str(c["act_id"]): c["minimo"] for c in cuentas if c.get("minimo")})
            e = (time.time(), cuentas)
            if cuentas:
                _CUENTAS[clave] = e
            else:
                _CUENTAS.pop(clave, None)
        return [dict(c) for c in e[1]]


def probar_conexion(token: str, app_id: Optional[str] = None,
                    app_secret: Optional[str] = None) -> dict:
    """
    Prueba un token y descubre sus cuentas (para la UI 'Conexiones').
    Devuelve {"ok","cuentas":[...],"error"}.
    """
    if not SDK_DISPONIBLE:
        return {"ok": False, "cuentas": [], "error": f"SDK no disponible: {SDK_ERROR_IMPORT}"}
    try:
        api = _api_desde(token, app_id, app_secret)
        cuentas = _descubrir_cuentas(api)
        return {"ok": True, "cuentas": cuentas, "error": None}
    except FacebookRequestError as e:
        return {"ok": False, "cuentas": [], "error": _fmt_fb_error(e)}
    except Exception as e:
        return {"ok": False, "cuentas": [], "error": str(e)}


def paginas_de_la_clave(conexion_id) -> Optional[list]:
    """[{"id", "name"}] de las páginas asignadas a la clave; None si Facebook no contestó."""
    api = _api_para_conexion(conexion_id) if SDK_DISPONIBLE else None
    if api is None:
        return None
    try:
        filas, despues = [], {}
        for _ in range(20):
            r = api.call("GET", ("me", "accounts"), params={"fields": "id,name", "limit": 100, **despues}).json()
            filas += r.get("data") or []
            sigue = (r.get("paging") or {}).get("next") and r["paging"].get("cursors", {}).get("after")
            if not sigue:
                break
            despues = {"after": sigue}
        return filas
    except Exception as e:
        _log(f"No pude leer las páginas de la clave: {type(e).__name__}")
        return None


# --------------------------------------------------------------------------- #
#  Carga de anuncios de TODAS las conexiones/cuentas
# --------------------------------------------------------------------------- #
def cargar_todo(abrir_periodos: bool = True) -> dict:
    """
    Recorre todas las conexiones → cuentas → anuncios (activos y pausados) y los
    guarda. Devuelve {"ok","num_anuncios","num_cuentas","errores":[...]}.
    """
    if not SDK_DISPONIBLE:
        _set_estado(api_ok=False, ultimo_error=f"SDK no disponible: {SDK_ERROR_IMPORT}")
        return {"ok": False, "num_anuncios": 0, "num_cuentas": 0,
                "errores": [SDK_ERROR_IMPORT]}

    cons = _conexiones_efectivas()
    if not cons:
        msg = "No hay conexiones configuradas."
        _set_estado(api_ok=False, ultimo_error=msg)
        return {"ok": False, "num_anuncios": 0, "num_cuentas": 0, "errores": [msg]}

    _reiniciar_ciclo()
    total_ads = 0
    total_activos = 0
    total_cuentas = 0
    ids_vistos = []
    errores = []
    # Lo que no se pudo leer no se marca como apagado: no saber no es lo mismo que apagado.
    cuentas_leidas, cuentas_sin_leer, conexiones_sin_leer = set(), set(), set()
    conocidos = {str(a["ad_id"]): a.get("activo") for a in db.obtener_anuncios()}

    for con in cons:
        try:
            api = _api_desde(con["token"], con["app_id"], con["app_secret"])
        except Exception as e:
            errores.append(f"{con['alias']}: {e}")
            conexiones_sin_leer.add(con["id"])
            continue

        try:
            cuentas = _cuentas_de(con, api, renovar=True)
        except FacebookRequestError as e:
            err = _fmt_fb_error(e)
            if _es_rate_limit(e):
                _marcar_throttle(e, con, None, "cuentas")
            errores.append(f"{con['alias']}: {err}")
            conexiones_sin_leer.add(con["id"])
            if con["id"] != ENV_CONEXION_ID:
                db.actualizar_conexion(con["id"], ultimo_error=err)
            continue
        except Exception as e:
            errores.append(f"{con['alias']}: {e}")
            conexiones_sin_leer.add(con["id"])
            continue

        total_cuentas += len(cuentas)
        cache_budget = {}
        cache_camp = {}

        for idx, cta in enumerate(cuentas):
            en_espera = _pausa(con, cta, "anuncios")
            if en_espera:
                errores.append(f"{con['alias']}/{cta['name']}: {en_espera}")
                cuentas_sin_leer.add(cta["act_id"])
                continue
            if idx:
                _dormir(STAGGER_SEG)  # espaciar cuentas (control de ritmo)
            try:
                _contar_llamado()
                # list(): lee aquí TODAS las páginas. Si una falla, se salta la cuenta entera.
                ads = _leer_anuncios(api, cta["act_id"])
            except FacebookRequestError as e:
                cuentas_sin_leer.add(cta["act_id"])
                if _es_rate_limit(e):
                    errores.append(f"{con['alias']}/{cta['name']}: límite de Facebook (reintento luego)")
                    if _marcar_throttle(e, con, cta, "anuncios"):
                        continue
                    # El límite es de toda la conexión: salto el resto este ciclo.
                    cuentas_sin_leer.update(c["act_id"] for c in cuentas[idx:])
                    break
                errores.append(f"{con['alias']}/{cta['name']}: {_fmt_fb_error(e)}")
                continue
            except Exception as e:
                cuentas_sin_leer.add(cta["act_id"])
                errores.append(f"{con['alias']}/{cta['name']}: {e}")
                continue

            cuentas_leidas.add(cta["act_id"])
            db.anotar_origenes({str(ad.get("adset_id")): str(_a_dict(ad.get("adset")).get("source_adset_id"))
                                for ad in ads
                                if str(_a_dict(ad.get("adset")).get("source_adset_id") or "0") != "0"})
            # Lecturas extra de presupuesto (una por campaña CBO): al primer límite se dejan
            # de hacer en esta cuenta. Sin ese dato, se conserva el presupuesto guardado.
            limites = []
            sin_extras = bool(_pausa(con, cta, "presupuestos"))
            preparacion.sin_fallar(preparacion.del_listado, con, cta,
                                   [ad for ad in ads if not _borrado(ad)], conocidos)
            for ad in ads:
                ad_id = ad.get(Ad.Field.id)
                if _borrado(ad):
                    continue        # su campaña o su conjunto se eliminó: queda apagado abajo
                if ad.get(Ad.Field.effective_status) in _EN_REVISION and ad_id in conocidos:
                    ids_vistos.append(ad_id)    # sigue existiendo: se deja como estaba
                    continue
                nombre = ad.get(Ad.Field.name) or f"Anuncio {ad_id}"
                adset_id = ad.get(Ad.Field.adset_id)
                campaign_id = ad.get("campaign_id")
                camp = _a_dict(ad.get("campaign"))
                aset = _a_dict(ad.get("adset"))
                campaign_nombre = camp.get("name")
                adset_nombre = aset.get("name")
                estado = ad.get(Ad.Field.effective_status) or ""
                creado = ad.get(Ad.Field.created_time)
                es_activo = 1 if estado == "ACTIVE" else 0
                total_ads += 1
                if es_activo:
                    total_activos += 1

                presupuesto = None
                pais_pauta = None
                budget_nivel = None
                budget_obj_id = None
                if adset_id:
                    if adset_id in cache_budget:
                        info = cache_budget[adset_id]
                    else:
                        # Presupuesto + país SALEN del propio adset (ya vino en get_ads),
                        # así NO hacemos un llamado extra por conjunto.
                        raw_b = aset.get("daily_budget")
                        _off = _offset_moneda(cta.get("moneda"))
                        if raw_b is not None or aset.get("targeting") is not None:
                            codigos = _paises_de_targeting(aset.get("targeting"))
                            info = {
                                "presupuesto": (float(raw_b) / _off) if raw_b not in (None, "") else None,
                                "pais": (", ".join(pais_nombre(c) for c in codigos[:3]) if codigos else None),
                            }
                        elif sin_extras or limites:
                            info = {"presupuesto": None, "pais": None}
                        else:  # respaldo (rara vez): llamado extra
                            info = _leer_adset_info(adset_id, api, cta.get("moneda"), limites)
                        cache_budget[adset_id] = info
                    presupuesto = info.get("presupuesto")
                    pais_pauta = info.get("pais")
                    if presupuesto is not None:
                        budget_nivel = "adset"
                        budget_obj_id = adset_id

                # Si el conjunto no tiene presupuesto propio, es CBO (a nivel de campaña).
                if presupuesto is None and campaign_id:
                    if campaign_id in cache_camp:
                        presupuesto = cache_camp[campaign_id]
                    elif not (sin_extras or limites):
                        presupuesto = _leer_campaign_budget(campaign_id, api, cta.get("moneda"),
                                                            limites)
                        cache_camp[campaign_id] = presupuesto
                    if presupuesto is not None:
                        budget_nivel = "campaign"
                        budget_obj_id = campaign_id

                # País donde está PAUTADO (targeting). NO se usa el país de la
                # cuenta como respaldo porque suele ser el del negocio, no el de la pauta.
                pais = pais_pauta

                db.upsert_anuncio(
                    ad_id, nombre, adset_id=adset_id, activo=es_activo,
                    fecha_creacion=creado, effective_status=estado,
                    conexion_id=con["id"], cuenta_id=cta["act_id"],
                    cuenta_nombre=cta["name"], cuenta_pais=pais,
                    cuenta_moneda=cta.get("moneda"),
                    campaign_id=campaign_id, campaign_nombre=campaign_nombre,
                    adset_nombre=adset_nombre,
                    budget_nivel=budget_nivel, budget_obj_id=budget_obj_id,
                    whatsapp=_whatsapp_del_listado(aset),
                    es_copia=1 if str(aset.get("source_adset_id") or "0") != "0" else None,
                )
                ids_vistos.append(ad_id)

                if abrir_periodos and es_activo and presupuesto is not None:
                    # Ancla el período inicial a la fecha de CREACIÓN del anuncio
                    # (no a la hora de carga). Y detecta el cambio de presupuesto AQUÍ
                    # mismo (con el valor ya traído), sin llamadas extra por conjunto.
                    creado_dt = db.a_fecha(str(creado)[:19].replace("T", " ")) if creado else None
                    ab = db.periodo_abierto(ad_id)
                    if ab is None:
                        db.asegurar_periodo_inicial(ad_id, presupuesto, creado_dt)
                    elif abs(float(ab["presupuesto"]) - float(presupuesto)) > 0.01:
                        db.cambiar_periodo(ad_id, presupuesto)
                        _log(f"Cambio de presupuesto en '{nombre}': "
                             f"{float(ab['presupuesto']):.2f} → {float(presupuesto):.2f}.")

            if limites:
                errores.append(f"{con['alias']}/{cta['name']}: límite de Facebook al leer "
                               "presupuestos de campaña")
                if not _marcar_throttle(limites[0], con, cta, "presupuestos"):
                    cuentas_sin_leer.update(c["act_id"] for c in cuentas[idx + 1:])
                    break

        if con["id"] != ENV_CONEXION_ID:
            db.actualizar_conexion(con["id"], ultimo_error=None)

    if cuentas_leidas:      # también si ya no queda ni un anuncio
        # Una cuenta puede llegar por dos conexiones: si una sí la leyó, basta.
        db.marcar_inactivos(ids_vistos, cuentas_sin_leer - cuentas_leidas, conexiones_sin_leer)
        numeros.actualizar_seguro()

    _set_estado(api_ok=(total_ads > 0 or not errores),
                num_anuncios=total_activos, num_cuentas=total_cuentas,
                num_conexiones=len(cons),
                ultimo_error=("; ".join(errores)[:400] if errores else None),
                ultimo_polling=db.ahora())
    # Marca de tiempo persistente del último "arrastre" completo de anuncios
    # (la lee la UI para el timer "última actualización hace X min").
    try:
        db.set_config("ultima_actualizacion", db.a_texto(db.ahora()))
    except Exception:
        pass
    _log(f"Cargados {total_ads} anuncios ({total_activos} activos) de "
         f"{total_cuentas} cuentas en {len(cons)} conexión(es). "
         f"{len(errores)} error(es).")
    return {"ok": not errores or total_ads > 0, "num_anuncios": total_ads,
            "num_cuentas": total_cuentas, "errores": errores}


# Alias de compatibilidad (app y polling llaman a este nombre).
def cargar_anuncios_activos(abrir_periodos: bool = True) -> dict:
    r = cargar_todo(abrir_periodos=abrir_periodos)
    return {"ok": r["ok"], "anuncios": [], "error": "; ".join(r["errores"]) or None}


# Códigos ISO de país -> nombre en español (los más usados en LatAm/mercados).
PAISES = {
    "MX": "México", "CO": "Colombia", "US": "Estados Unidos", "AR": "Argentina",
    "CL": "Chile", "PE": "Perú", "EC": "Ecuador", "GT": "Guatemala", "ES": "España",
    "BR": "Brasil", "VE": "Venezuela", "BO": "Bolivia", "PY": "Paraguay", "UY": "Uruguay",
    "CR": "Costa Rica", "PA": "Panamá", "DO": "República Dominicana", "HN": "Honduras",
    "SV": "El Salvador", "NI": "Nicaragua", "PR": "Puerto Rico", "CA": "Canadá",
    "GB": "Reino Unido", "FR": "Francia", "DE": "Alemania", "IT": "Italia",
}


def pais_nombre(codigo: str) -> str:
    if not codigo:
        return codigo
    return PAISES.get(str(codigo).upper(), str(codigo).upper())


def _a_dict(obj):
    """Convierte objetos del SDK a dict de forma tolerante."""
    if isinstance(obj, dict):
        return obj
    for m in ("export_all_data", "export_data"):
        if hasattr(obj, m):
            try:
                d = getattr(obj, m)()
                if isinstance(d, dict):
                    return d
            except Exception:
                pass
    try:
        return dict(obj)
    except Exception:
        return {}


def _paises_de_targeting(tg) -> list:
    """Extrae códigos de país del targeting: countries, y country de regions/cities."""
    tg = _a_dict(tg)
    geo = _a_dict(tg.get("geo_locations"))
    codigos = []
    for c in (geo.get("countries") or []):
        if c:
            codigos.append(str(c).upper())
    for clave in ("regions", "cities", "zips", "places"):
        for item in (geo.get(clave) or []):
            item = _a_dict(item)
            c = item.get("country") or item.get("country_code")
            if c:
                codigos.append(str(c).upper())
    for cg in (geo.get("country_groups") or []):
        if cg:
            codigos.append(str(cg).upper())
    # únicos, en orden
    vistos, out = set(), []
    for c in codigos:
        if c not in vistos:
            vistos.add(c)
            out.append(c)
    return out


def _leer_adset_info(adset_id: str, api=None, moneda=None, limites=None) -> dict:
    """
    Lee del conjunto: presupuesto diario (según la moneda: /100 o /1 en zero-decimal)
    y el país donde está PAUTADO (targeting.geo_locations), con nombre completo.
    Devuelve {"presupuesto": float|None, "pais": str|None}. Si Facebook responde con un
    límite de uso, agrega el error a la lista `limites`.
    """
    _contar_llamado()
    try:
        adset = AdSet(adset_id, api=api).api_get(
            fields=[AdSet.Field.daily_budget, "targeting"])
        raw = adset.get(AdSet.Field.daily_budget)
        presupuesto = (float(raw) / _offset_moneda(moneda)) if raw is not None else None
        codigos = _paises_de_targeting(adset.get("targeting"))
        pais = ", ".join(pais_nombre(c) for c in codigos[:3]) if codigos else None
        return {"presupuesto": presupuesto, "pais": pais}
    except Exception as e:
        if limites is not None and _es_rate_limit(e):
            limites.append(e)
        return {"presupuesto": None, "pais": None}


def _leer_daily_budget_adset(adset_id: str, api=None, moneda=None) -> Optional[float]:
    """Solo el presupuesto (para el polling)."""
    return _leer_adset_info(adset_id, api, moneda).get("presupuesto")


def _leer_campaign_budget(campaign_id: str, api=None, moneda=None,
                          limites=None) -> Optional[float]:
    """Presupuesto diario de la campaña (CBO), según la moneda (centavos o unidades). Si
    Facebook responde con un límite de uso, agrega el error a la lista `limites`."""
    _contar_llamado()
    try:
        camp = Campaign(campaign_id, api=api).api_get(fields=[Campaign.Field.daily_budget])
        raw = camp.get(Campaign.Field.daily_budget)
        return (float(raw) / _offset_moneda(moneda)) if raw is not None else None
    except Exception as e:
        if limites is not None and _es_rate_limit(e):
            limites.append(e)
        return None


# --------------------------------------------------------------------------- #
#  Insights agregados de todas las conexiones/cuentas
# --------------------------------------------------------------------------- #
def motivo_seguro(e) -> str:
    """Motivo corto de un error de Facebook, apto para pantalla y registros. NUNCA incluye
    el texto original: los errores de red traen la URL completa, con el token."""
    try:
        cod = int(e.api_error_code())
    except Exception:
        cod = None
    if _es_rate_limit(e):
        return "límite de uso de Facebook" + (f" (código {cod})" if cod else "")
    if cod == 190:
        return "token vencido o revocado (código 190)"
    if cod is not None and (cod in (3, 10) or 200 <= cod <= 299):
        return f"falta un permiso (código {cod})"
    if cod in (1, 2):
        return f"error temporal de Facebook (código {cod})"
    if cod is not None:
        return f"error de Facebook (código {cod})"
    return f"no se pudo completar la consulta ({type(e).__name__})"


CUENTAS_A_LA_VEZ = max(1, int(os.getenv("FB_CUENTAS_A_LA_VEZ", "6")))
_TURNOS = threading.BoundedSemaphore(CUENTAS_A_LA_VEZ * 2)    # entre TODAS las descargas a la vez


def _descargar_por_cuenta(leer, consulta: str, solo=None) -> dict:
    """Recorre todas las conexiones y cuentas, y devuelve cada cuenta POR SEPARADO junto
    con lo que falló. Así, si una cuenta falla, se sabe cuál es y no se confunde con
    "no gastó nada". `leer(cuenta_api, cta)` hace la consulta y lee TODAS sus páginas.
    `consulta`: su nombre, para las pausas por límite de uso (ver _PAUSAS). `solo`: los act_id que se
    piden; sin eso, todas.

    {"partes": {(conexion_id, act_id): {"nombre", "datos"}},
     "fallos": [{"con", "act", "nombre", "motivo"}]}      (act=None: falló la conexión)"""
    res = {"partes": {}, "fallos": []}
    if not SDK_DISPONIBLE:
        return res

    def _fallo(con, cta, motivo):
        res["fallos"].append({"con": con["id"], "act": cta["act_id"] if cta else None,
                              "nombre": cta["name"] if cta else con["alias"], "motivo": motivo})

    def _conexion(con):
        """(conexión, api, cuentas, error)"""
        try:
            api = _api_desde(con["token"], con["app_id"], con["app_secret"])
            return con, api, _cuentas_de(con, api), None
        except Exception as e:
            if _es_rate_limit(e):
                _marcar_throttle(e, con, None, consulta)
            return con, None, [], e

    def _cuenta(con, api, cta, frenada):
        """(datos, motivo del fallo). `frenada`: la conexión llegó a su límite general."""
        with _TURNOS:
            if frenada:
                return None, frenada[0]
            en_espera = _pausa(con, cta, consulta)
            if en_espera:
                return None, en_espera
            try:
                _contar_llamado()
                return leer(AdAccount(cta["act_id"], api=api), cta), None
            except Exception as e:
                limite = _es_rate_limit(e)
                if limite and not _marcar_throttle(e, con, cta, consulta):
                    frenada.append(f"no se consultó por el {motivo_seguro(e)} en {cta['name']}")
                return None, (limite and _pausa(con, cta, consulta)) or motivo_seguro(e)

    conexiones = _conexiones_efectivas()
    if conexiones:
        # Varias cuentas a la vez. Antes iban de a una y con una pausa entre cada dos: con
        # muchas cuentas, cambiar las fechas tardaba lo que sumaban todas.
        with ThreadPoolExecutor(max_workers=CUENTAS_A_LA_VEZ) as ex:
            tareas = []
            for con, api, cuentas, error in list(ex.map(_conexion, conexiones)):
                if error is not None:
                    _fallo(con, None, motivo_seguro(error))
                    continue
                # Sin error pero sin cuentas: solo es normal si esta conexión nunca trajo anuncios.
                if not cuentas and any(str(a.get("conexion_id")) == str(con["id"])
                                       for a in db.obtener_anuncios()):
                    _fallo(con, None, "Facebook no devolvió sus cuentas")
                _ZONAS.update({str(c.get("account_id")): c.get("zona") for c in cuentas})
                frenada = []
                tareas += [(con, cta, ex.submit(_cuenta, con, api, cta, frenada))
                           for cta in cuentas if solo is None or cta["act_id"] in solo]
            for con, cta, tarea in tareas:
                datos, motivo = tarea.result()
                if motivo:
                    _fallo(con, cta, motivo)
                else:
                    res["partes"][(con["id"], cta["act_id"])] = {"nombre": cta["name"],
                                                                 "datos": datos}
    for f in res["fallos"]:
        _log(f"Facebook no entregó datos de {f['nombre']}: {f['motivo']}")
    return res


def unir_partes(partes: dict, vacio):
    """Junta los datos de todas las cuentas en un solo dict (por anuncio) o una sola lista."""
    total = vacio()
    for p in partes.values():
        (total.extend if isinstance(total, list) else total.update)(p["datos"])
    return total


def _fechas(date_preset: str, time_range: Optional[dict] = None):
    """(desde, hasta) con el calendario de la OPERACIÓN (Bogotá), incluidas las dos; None si es
    "todo". Los nombres de Facebook ("today", "last_7d") usan el calendario de cada cuenta: en
    una cuenta 10 horas adelante, su "hoy" empieza a las 2 p. m. y borraba el gasto de la
    mañana, mientras las ventas sí eran de todo el día. Los "últimos N días" incluyen hoy."""
    if time_range and time_range.get("since") and time_range.get("until"):
        return time_range["since"], time_range["until"]
    hoy = db.ahora().date()
    if date_preset == "today":
        d = h = hoy
    elif date_preset == "yesterday":
        d = h = hoy - timedelta(days=1)
    elif date_preset == "this_month":
        d, h = hoy.replace(day=1), hoy
    else:
        m = re.fullmatch(r"last_(\d+)d", date_preset or "")
        if not m:
            return None
        d, h = hoy - timedelta(days=int(m.group(1)) - 1), hoy
    return d.isoformat(), h.isoformat()


def _params_rango(date_preset: str, time_range: Optional[dict]) -> dict:
    f = _fechas(date_preset, time_range)
    return {"time_range": {"since": f[0], "until": f[1]}} if f else {"date_preset": date_preset}


# --------------------------------------------------------------------------- #
#  Cuentas con otra zona horaria: el gasto se lee por HORA y se pasa a la hora local
# --------------------------------------------------------------------------- #
_HORA = "hourly_stats_aggregated_by_advertiser_time_zone"
_CAMPOS_HORA = ["ad_id", "adset_id", "campaign_id", "spend", "impressions", "clicks",
                "actions", "action_values"]
_HORAS = {}                    # act_id → {día de la cuenta: {"ts", "filas"}}
_HORAS_LOCKS = {}
_HORAS_LOCK = threading.Lock()
HORAS_RECIENTE_SEG = 240       # ayer y hoy cambian (la foto los pide siempre)
HORAS_SEMANA_SEG = 2 * 3600    # la última semana aún puede recibir conversaciones atrasadas
HORAS_VIEJO_SEG = 12 * 3600
DIAS_SUELTOS = 8               # si faltan más días que estos, es más rápido pedir el total
HORAS_TROZO_DIAS = 7
ZONAS_SIN_HORA = {}            # {act_id: nombre}: Facebook no quiso dar sus horas
_ZONAS = {}                    # {account_id sin "act_": zona}, para la gráfica de un anuncio


def _zona_distinta(zona, desde: str, hasta: str) -> bool:
    """¿El día de la cuenta empieza a otra hora que el de la operación en esas fechas?"""
    if not zona or zona == config.APP_TZ:
        return False
    try:
        a, b = ZoneInfo(zona), ZoneInfo(config.APP_TZ)
        return any(datetime.fromisoformat(f"{d}T{h}:30:00").replace(tzinfo=a).utcoffset()
                   != datetime.fromisoformat(f"{d}T{h}:30:00").replace(tzinfo=b).utcoffset()
                   for d in (desde, hasta) for h in ("00", "23"))
    except Exception:
        return False


def _acciones(row, campo="actions") -> dict:
    return {a.get("action_type"): _to_float(a.get("value")) for a in (row.get(campo) or [])}


def _conversaciones(row) -> float:
    """Los tipos de conversación cuentan a la MISMA gente: vale el mayor. Sumarlos la duplicaba."""
    acc = _acciones(row)
    return max((acc.get(t, 0.0) for t in MSG_ACTION_TYPES), default=0.0)


def _medidas(row) -> dict:
    acc, val = _acciones(row), _acciones(row, "action_values")
    return {"spend": _to_float(row.get("spend")),
            "impressions": _to_float(row.get("impressions")),
            "clicks": _to_float(row.get("clicks")), "conv": _conversaciones(row),
            "compras": sum(v for t, v in acc.items() if t in PURCHASE_ACTION_TYPES),
            "compras_valor": sum(v for t, v in val.items() if t in PURCHASE_ACTION_TYPES)}


def _repartir(horas: list, campo: str, total: float, entero: bool) -> None:
    """Deja `campo` de esas horas sumando `total` (el del día completo). Facebook puede no dar
    algunas acciones por hora: se reparten según los clics o, si no hubo, según el gasto."""
    peso = next((k for k in (campo, "clicks", "spend") if sum(h[k] for h in horas) > 0), None)
    if not horas:
        return
    suma = sum(h[peso] for h in horas) if peso else len(horas)
    pesos = [h[peso] if peso else 1.0 for h in horas]
    va, puesto = 0.0, 0.0
    for h, p in zip(horas, pesos):
        va += total * p / suma
        hasta = float(int(va + 0.5 + 1e-9)) if entero else va
        h[campo], puesto = hasta - puesto, hasta


def _leer_horas(cuenta, desde: str, hasta: str, zona: str) -> dict:
    """{día de la cuenta: [filas por hora]} con su día en hora local. Dos consultas: la del día
    completo (la cifra exacta) y la de sus horas (cómo se reparte)."""
    base = {"level": "ad", "limit": 500, "time_increment": 1,
            "time_range": {"since": desde, "until": hasta}}
    dias = {}
    for row in cuenta.get_insights(params=base, fields=_CAMPOS_HORA):
        if row.get("ad_id") and row.get("date_start"):
            dias[(str(row["ad_id"]), row["date_start"])] = (row, _medidas(row))
    grupos = {}
    tz, local = ZoneInfo(zona), ZoneInfo(config.APP_TZ)
    if dias:
        _contar_llamado()
        for row in cuenta.get_insights(params={**base, "breakdowns": [_HORA]},
                                       fields=_CAMPOS_HORA):
            ad_id, dia, hora = row.get("ad_id"), row.get("date_start"), str(row.get(_HORA) or "")
            if not (ad_id and dia and hora[:2].isdigit()):
                continue
            # La mitad de la hora: sirve también para zonas de media hora.
            momento = datetime.fromisoformat(f"{dia}T{hora[:2]}:30:00").replace(tzinfo=tz)
            grupos.setdefault((str(ad_id), dia), []).append(
                {**_medidas(row), "hora": hora[:2],
                 "dia": momento.astimezone(local).date().isoformat()})
    salida = {}
    for (ad_id, dia), (row, total) in dias.items():
        horas = sorted(grupos.get((ad_id, dia), []), key=lambda h: h["hora"])
        if not horas:
            if total["spend"] > 0 and not grupos:
                raise ValueError("Facebook no entregó el gasto por hora")
            # Un anuncio suelto sin horas (acaba de empezar): si es de hoy, cuenta en este momento.
            es_hoy = dia == datetime.now(tz).date().isoformat()
            horas = [{**total, "hora": "12",
                      "dia": db.ahora().date().isoformat() if es_hoy else dia}]
        for campo in ("spend", "impressions", "clicks", "conv", "compras", "compras_valor"):
            _repartir(horas, campo, total[campo], campo in ("conv", "compras"))
        for h in horas:
            h.update(ad_id=ad_id, adset_id=str(row.get("adset_id") or ""),
                     campaign_id=str(row.get("campaign_id") or ""))
        salida.setdefault(dia, []).extend(horas)
    return salida


def _leer_dias(cuenta, desde: str, hasta: str) -> dict:
    """{día: [una fila por anuncio]} de una cuenta que va a la misma hora que la operación."""
    dias = {}
    for row in cuenta.get_insights(
            params={"level": "ad", "limit": 500, "time_increment": 1,
                    "time_range": {"since": desde, "until": hasta}}, fields=_CAMPOS_HORA):
        if row.get("ad_id") and row.get("date_start"):
            dias.setdefault(row["date_start"], []).append(
                {**_medidas(row), "dia": row["date_start"], "ad_id": str(row["ad_id"]),
                 "adset_id": str(row.get("adset_id") or ""),
                 "campaign_id": str(row.get("campaign_id") or "")})
    return dias


def olvidar_recientes() -> None:
    """La próxima lectura vuelve a pedir a Facebook la última semana ("Actualizar ahora")."""
    desde = (db.ahora().date() - timedelta(days=DIAS_SUELTOS)).isoformat()
    with _HORAS_LOCK:
        guardados = list(_HORAS.values())
    for g in guardados:
        for d, e in list(g.items()):
            if d >= desde:
                e["ts"] = 0


def _filas_locales(cuenta, cta, desde: str, hasta: str, por_dia="",
                   reciente: Optional[int] = None) -> Optional[list]:
    """Las filas por hora de una cuenta con OTRA zona, entre dos días LOCALES (incluidos). None
    si la cuenta va a la misma hora, o si Facebook no da sus horas (queda en ZONAS_SIN_HORA).

    Cada día se guarda: al cambiar de fechas solo se piden los que falten. `por_dia`: hacer lo
    mismo, con una fila por día, si la cuenta va a la misma hora; "si" devuelve None cuando
    faltan muchos días (conviene pedir el total) y "todos" los pide todos. `reciente`: segundos
    que valen ayer y hoy."""
    act, zona = cta["act_id"], cta.get("zona")
    distinta = _zona_distinta(zona, desde, hasta)
    if not distinta and not por_dia:
        return None
    reciente = HORAS_RECIENTE_SEG if reciente is None else reciente
    tz, local = ZoneInfo(zona if distinta else config.APP_TZ), ZoneInfo(config.APP_TZ)
    ini = datetime.fromisoformat(f"{desde}T00:00:00").replace(tzinfo=local).astimezone(tz).date()
    fin = datetime.fromisoformat(f"{hasta}T23:59:59").replace(tzinfo=local).astimezone(tz).date()
    hoy = datetime.now(tz).date()
    fin = min(fin, hoy)            # Facebook no acepta fechas futuras
    with _HORAS_LOCK:
        lock = _HORAS_LOCKS.setdefault((act, distinta), threading.Lock())
        guardado = _HORAS.setdefault((act, distinta), {})
    with lock:
        ahora = time.time()

        def vence(d):
            e = guardado.get(d.isoformat())
            edad = (hoy - d).days
            limite = (reciente if edad <= 2 else HORAS_SEMANA_SEG if edad <= DIAS_SUELTOS
                      else HORAS_VIEJO_SEG)
            return e is None or ahora - e["ts"] >= limite
        todos = [ini + timedelta(days=i) for i in range((fin - ini).days + 1)]
        faltan = [d for d in todos if vence(d)]
        if not distinta and por_dia != "todos" and len(faltan) > DIAS_SUELTOS:
            return None
        trozo = HORAS_TROZO_DIAS if distinta else 31
        try:
            while faltan:
                d0 = faltan[0]
                d1 = [d for d in faltan if (d - d0).days < trozo][-1]
                nuevas = (_leer_horas(cuenta, d0.isoformat(), d1.isoformat(), zona) if distinta
                          else _leer_dias(cuenta, d0.isoformat(), d1.isoformat()))
                for i in range((d1 - d0).days + 1):
                    d = (d0 + timedelta(days=i)).isoformat()
                    guardado[d] = {"ts": ahora, "filas": nuevas.get(d, [])}
                faltan = [d for d in faltan if d > d1]
        except Exception as e:
            if _es_rate_limit(e) or not distinta:
                raise
            ZONAS_SIN_HORA[act] = cta.get("name") or act
            _log(f"Facebook no entregó las horas de {cta.get('name')}: {motivo_seguro(e)}")
            return None
        ZONAS_SIN_HORA.pop(act, None)
        return [f for d in todos for f in guardado[d.isoformat()]["filas"]
                if desde <= f["dia"] <= hasta]


def descargar_insights(date_preset: str = "today", nivel: str = "ad",
                       time_range: Optional[dict] = None) -> dict:
    """
    Métricas por cuenta (ver _descargar_por_cuenta), al nivel indicado:
      nivel='ad'       → clave = ad_id
      nivel='adset'    → clave = adset_id
      nivel='campaign' → clave = campaign_id
    Cada valor: {spend, cpm, ctr, impressions, clicks, conversaciones, costo_conversacion}.
    """
    nivel = nivel if nivel in ("ad", "adset", "campaign") else "ad"
    id_field = {"ad": "ad_id", "adset": "adset_id", "campaign": "campaign_id"}[nivel]

    def _fila(m):
        return {
            "spend": m["spend"],
            "cpm": m["spend"] / m["impressions"] * 1000 if m["impressions"] else 0.0,
            "ctr": m["clicks"] / m["impressions"] * 100 if m["impressions"] else 0.0,
            "impressions": m["impressions"], "clicks": m["clicks"], "conversaciones": m["conv"],
            "costo_conversacion": (m["spend"] / m["conv"]) if m["conv"] > 0 else None,
            "compras": m["compras"], "compras_valor": m["compras_valor"]}

    def leer(cuenta, cta):
        fechas = _fechas(date_preset, time_range)
        horas = _filas_locales(cuenta, cta, *fechas, por_dia="si") if fechas else None
        if horas is not None:
            sumas = {}
            for f in horas:
                m = sumas.setdefault(f[id_field], dict.fromkeys(
                    ("spend", "impressions", "clicks", "conv", "compras", "compras_valor"), 0.0))
                for k in m:
                    m[k] += f[k]
            return {i: _fila(m) for i, m in sumas.items() if i}
        resultado = {}
        for row in cuenta.get_insights(
                params={"level": nivel, "limit": 500, **_params_rango(date_preset, time_range)},
                fields=[id_field, "spend", "cpm", "ctr", "impressions",
                        "clicks", "actions", "action_values"]):
            ad_id = row.get(id_field)
            if not ad_id:
                continue
            resultado[str(ad_id)] = _fila(_medidas(row))
        return resultado
    return _descargar_por_cuenta(leer, "cifras")


def _to_float(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def serie_diaria(obj_id: str, nivel: str, conexion_id: Optional[int] = None,
                 date_preset: str = "last_7d") -> list:
    """
    Gasto por día (últimos 7 días) de un anuncio/conjunto/campaña.
    Devuelve [{"date": "YYYY-MM-DD", "spend": nativo}], o None si Facebook falló.
    Nunca lanza.
    """
    if not SDK_DISPONIBLE or not obj_id:
        return []
    api = _api_para_conexion(conexion_id)
    if api is None:
        return []
    try:
        if nivel == "campaign":
            obj = Campaign(obj_id, api=api)
        elif nivel == "adset":
            obj = AdSet(obj_id, api=api)
        else:
            obj = Ad(obj_id, api=api)
        params = {"time_increment": 1, "limit": 500, **_params_rango(date_preset, None)}
        rows = list(obj.get_insights(params=params, fields=["spend", "account_id"]))
        fechas = _fechas(date_preset)
        act = next((str(r.get("account_id")) for r in rows if r.get("account_id")), None)
        zona = _ZONAS.get(act)
        if fechas and _zona_distinta(zona, *fechas):
            return _serie_por_hora(obj, zona, *fechas)
        return [{"date": r.get("date_start"), "spend": _to_float(r.get("spend"))}
                for r in rows]
    except Exception as e:
        _log(f"Facebook no entregó la gráfica de {obj_id}: {motivo_seguro(e)}")
        return None


def _serie_por_hora(obj, zona: str, desde: str, hasta: str) -> list:
    """serie_diaria de una cuenta con otra zona: suma sus horas en el día local."""
    tz, local = ZoneInfo(zona), ZoneInfo(config.APP_TZ)
    ini = date.fromisoformat(desde) - timedelta(days=1)
    fin = min(date.fromisoformat(hasta) + timedelta(days=1), datetime.now(tz).date())
    dias = {}
    for r in obj.get_insights(
            params={"time_increment": 1, "limit": 500, "breakdowns": [_HORA],
                    "time_range": {"since": ini.isoformat(), "until": fin.isoformat()}},
            fields=["spend"]):
        hora = str(r.get(_HORA) or "")
        if not (r.get("date_start") and hora[:2].isdigit()):
            continue
        dia = datetime.fromisoformat(f"{r['date_start']}T{hora[:2]}:30:00").replace(
            tzinfo=tz).astimezone(local).date().isoformat()
        if desde <= dia <= hasta:
            dias[dia] = dias.get(dia, 0.0) + _to_float(r.get("spend"))
    return [{"date": d, "spend": g} for d, g in sorted(dias.items())]


def descargar_filas(desde: str, hasta: str, solo=None) -> dict:
    """La materia prima de la foto (foto.py): una fila por anuncio y día (o por hora, en cuentas de
    otra zona) entre dos días LOCALES. SOLO LECTURA. Los datos de cada cuenta son
    {"moneda", "filas": [{"dia", "ad_id", "adset_id", "campaign_id", "spend", "conv", …}]}. `solo`:
    los act_id que se piden; sin eso, todas."""
    def leer(cuenta, cta):
        filas = _filas_locales(cuenta, cta, desde, hasta, por_dia="todos", reciente=0)
        if filas is None:            # Facebook no dio sus horas: quedan los días de la cuenta
            filas = [f for dia in _leer_dias(cuenta, desde, hasta).values() for f in dia]
        return {"moneda": cta.get("moneda"), "filas": filas}
    return _descargar_por_cuenta(leer, "foto", solo)


def descargar_interaccion(desde: str, hasta: str) -> dict:
    """Cómo reacciona la gente a cada anuncio entre dos fechas (incluidas), separado por cuenta:
    cuántos lo vieron, se quedaron 3 segundos, llegaron a la mitad, tocaron el botón, etc.
    SOLO LECTURA: una consulta de insights por cuenta. Datos: {ad_id: {...}}."""
    def leer(cuenta, _cta):
        resultado: dict = {}
        for row in cuenta.get_insights(
                params={"level": "ad", "limit": 500,
                        "time_range": {"since": desde, "until": hasta}},
                fields=["ad_id", "impressions", "reach", "inline_link_clicks", "actions",
                        "video_p50_watched_actions"]):
            ad_id = row.get("ad_id")
            if not ad_id:
                continue
            acc = {a.get("action_type"): _to_float(a.get("value"))
                   for a in (row.get("actions") or [])}
            resultado[str(ad_id)] = {
                "impresiones": _to_float(row.get("impressions")),
                "alcance": _to_float(row.get("reach")),
                "clics": _to_float(row.get("inline_link_clicks")),
                "vistas3s": acc.get("video_view", 0.0),
                "mitad": sum(_to_float(a.get("value"))
                             for a in (row.get("video_p50_watched_actions") or [])),
                "reacciones": acc.get("post_reaction", 0.0),
                "comentarios": acc.get("comment", 0.0),
                "compartidos": acc.get("post", 0.0),
                "guardados": acc.get("onsite_conversion.post_save", 0.0),
                # Los tipos de conversación cuentan a la misma gente: el mayor, no la suma.
                "conv": max((acc.get(t, 0.0) for t in MSG_ACTION_TYPES), default=0.0),
            }
        return resultado
    return _descargar_por_cuenta(leer, "interacción")


def descargar_textos(ids: set) -> dict:
    """Título y texto de estos anuncios, separado por cuenta: {ad_id: {"titulo", "texto"}}.
    SOLO LECTURA. Como mucho 100 por cuenta en cada llamado."""
    cuenta_de = {str(a["ad_id"]): str(a.get("cuenta_id") or "").replace("act_", "")
                 for a in db.obtener_anuncios()}

    def leer(cuenta, cta):
        act = str(cta["act_id"]).replace("act_", "")
        propios = [i for i in ids if cuenta_de.get(i) == act][:100]
        if not propios:
            return {}
        resultado = {}
        for ad in cuenta.get_ads(
                fields=["id", "creative{title,body}"],
                params={"limit": 100, "filtering": [
                    {"field": "id", "operator": "IN", "value": propios}]}):
            creativo = _a_dict(ad.get("creative") or {})
            resultado[str(ad["id"])] = {"titulo": str(creativo.get("title") or ""),
                                        "texto": str(creativo.get("body") or "")}
        return resultado
    return _descargar_por_cuenta(leer, "textos")


def descargar_gasto_lifetime(date_preset: str = "maximum") -> dict:
    """Gasto ACUMULADO (lifetime) por anuncio, separado por cuenta: {ad_id: spend_nativo}.
    Una llamada de insights por cuenta (sin time_increment -> total del rango 'maximum').
    Se usa para el snapshot al cambiar presupuesto y para calcular el gasto real desde
    el cambio."""
    def leer(cuenta, _cta):
        return {str(row["ad_id"]): _to_float(row.get("spend"))
                for row in cuenta.get_insights(
                    params={"level": "ad", "limit": 500, "date_preset": date_preset},
                    fields=["ad_id", "spend"])
                if row.get("ad_id")}
    return _descargar_por_cuenta(leer, "gasto acumulado")


def descargar_gasto_por_pais(date_preset: str = "today", time_range: Optional[dict] = None) -> dict:
    """
    Gasto REAL por país usando el desglose (breakdown) de Facebook, separado por cuenta.
    Los datos de cada cuenta son [{"country": code, "spend": nativo, "moneda": cur}, ...].
    """
    def leer(cuenta, cta):
        moneda = cta.get("moneda") or "USD"
        fechas = _fechas(date_preset, time_range)
        horas = _filas_locales(cuenta, cta, *fechas) if fechas else None
        rango = _params_rango(date_preset, time_range)
        if horas is not None:
            # Facebook no da país y hora a la vez: el total es el exacto en hora local y se
            # reparte según los países de los días de la cuenta que cubren ese rango.
            tz, local = ZoneInfo(cta["zona"]), ZoneInfo(config.APP_TZ)
            ini, fin = (datetime.fromisoformat(f"{d}T{h}").replace(tzinfo=local).astimezone(tz)
                        .date() for d, h in ((fechas[0], "00:00:00"), (fechas[1], "23:59:59")))
            rango = {"time_range": {"since": ini.isoformat(),
                                    "until": min(fin, datetime.now(tz).date()).isoformat()}}
        filas = [{"country": str(r["country"]).upper(),
                  "spend": _to_float(r.get("spend")), "moneda": moneda}
                 for r in cuenta.get_insights(
                     params={"level": "account", "breakdowns": ["country"], "limit": 500, **rango},
                     fields=["spend"])
                 if r.get("country")]
        if horas is not None:
            suma, total = sum(f["spend"] for f in filas), sum(f["spend"] for f in horas)
            for f in filas:
                f["spend"] *= total / suma if suma else 0.0
        return filas
    return _descargar_por_cuenta(leer, "gasto por país")


# --------------------------------------------------------------------------- #
#  Modificación de presupuesto (usa el token de la conexión del anuncio)
# --------------------------------------------------------------------------- #
def actualizar_presupuesto(obj_id: str, nivel: str, nuevo_monto: float,
                           conexion_id: Optional[int] = None, moneda=None) -> dict:
    """
    Cambia el daily_budget en Facebook del objeto correcto:
      nivel='campaign' → la campaña (CBO); si no → el conjunto (adset).
    Monto convertido según la moneda (×100 con centavos; ×1 en zero-decimal como COP).
    NO toca SQLite.
    """
    if not SDK_DISPONIBLE:
        return {"ok": False, "error": f"SDK no disponible: {SDK_ERROR_IMPORT}"}
    if not obj_id:
        return {"ok": False, "error": "Este anuncio no tiene dónde aplicar el presupuesto. "
                                       "Recarga los anuncios."}
    api = _api_para_conexion(conexion_id)
    if api is None:
        return {"ok": False, "error": "No hay token para la conexión de este anuncio."}
    try:
        centavos = int(round(float(nuevo_monto) * _offset_moneda(moneda)))
        if nivel == "campaign":
            Campaign(obj_id, api=api).api_update(params={Campaign.Field.daily_budget: centavos})
            _log(f"Presupuesto de campaña {obj_id} → {nuevo_monto:.2f}.")
        else:
            AdSet(obj_id, api=api).api_update(params={AdSet.Field.daily_budget: centavos})
            _log(f"Presupuesto de conjunto {obj_id} → {nuevo_monto:.2f}.")
        return {"ok": True, "error": None}
    except FacebookRequestError as e:
        return {"ok": False, "error": _fmt_fb_error(e)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def leer_presupuesto(obj_id: str, nivel: str, conexion_id: Optional[int] = None,
                     moneda=None) -> Optional[float]:
    """El presupuesto diario que tiene AHORA en Facebook. None si no se pudo leer o no usa uno
    diario (presupuesto total)."""
    api = _api_para_conexion(conexion_id) if SDK_DISPONIBLE and obj_id else None
    if api is None:
        return None
    leer = _leer_campaign_budget if nivel == "campaign" else _leer_daily_budget_adset
    return leer(obj_id, api, moneda) or None


def actualizar_presupuesto_facebook(adset_id: str, nuevo_monto: float,
                                    conexion_id: Optional[int] = None, moneda=None) -> dict:
    """Compat: actualiza el presupuesto del conjunto."""
    return actualizar_presupuesto(adset_id, "adset", nuevo_monto, conexion_id, moneda)


def leer_conjunto(adset_id: str, conexion_id: Optional[int] = None, moneda=None) -> dict:
    """Cómo está AHORA el conjunto: {"ok", "error", "activo", "presupuesto"}. `activo` es su propio
    interruptor. `presupuesto` es el diario, en la moneda de la cuenta; None si no usa uno propio."""
    api = _api_para_conexion(conexion_id) if SDK_DISPONIBLE and adset_id else None
    if api is None:
        return {"ok": False, "error": "No hay token para la conexión de este conjunto."}
    _contar_llamado()
    try:
        x = AdSet(adset_id, api=api).api_get(fields=["status", "effective_status", "daily_budget"])
        diario = x.get("daily_budget")
        return {"ok": True, "error": None, "activo": x.get("status") == "ACTIVE" and not _borrado(x),
                "presupuesto": float(diario) / _offset_moneda(moneda) if diario else None}
    except Exception as e:
        return {"ok": False, "error": motivo_seguro(e)}


# --- Cola de cambios de presupuesto PENDIENTES (reintento ante rate limit) --- #
_PEND_KEY = "pendientes_presupuesto"
_PEND_LOCK = threading.Lock()


def _pendientes_leer() -> list:
    import json
    try:
        return json.loads(db.get_config(_PEND_KEY, "") or "[]")
    except Exception:
        return []


def _pendientes_guardar(lst: list) -> None:
    import json
    db.set_config(_PEND_KEY, json.dumps(lst, ensure_ascii=False))


def pendientes_presupuesto() -> list:
    with _PEND_LOCK:
        return _pendientes_leer()


def _encolar_pendiente(obj_id, nivel, monto, conexion_id, etiqueta, moneda=None) -> None:
    """Guarda un cambio de presupuesto que Facebook no aceptó (por límite) para
    reintentarlo solo. Si ya había uno para el mismo objeto, se reemplaza (gana el
    último valor)."""
    with _PEND_LOCK:
        lst = [p for p in _pendientes_leer() if p.get("obj_id") != obj_id]
        lst.append({"obj_id": obj_id, "nivel": nivel, "monto": float(monto),
                    "conexion_id": conexion_id, "etiqueta": etiqueta, "moneda": moneda,
                    "ts": db.a_texto(db.ahora())})
        _pendientes_guardar(lst)
    _set_estado(pendientes_presupuesto=len(lst))


def procesar_pendientes_presupuesto() -> int:
    """Reintenta los cambios de presupuesto pendientes. Devuelve cuántos se aplicaron.
    Se llama periódicamente desde el hilo de ventas (cada pocos minutos)."""
    with _PEND_LOCK:
        lst = _pendientes_leer()
    if not lst:
        return 0
    quedan, aplicados = [], 0
    for p in lst:
        r = actualizar_presupuesto(p["obj_id"], p.get("nivel", "adset"),
                                   p["monto"], p.get("conexion_id"), p.get("moneda"))
        if r.get("ok"):
            aplicados += 1
            _log(f"✔ Presupuesto pendiente aplicado: {p.get('etiqueta') or p['obj_id']} "
                 f"→ {p['monto']:.2f}.")
        elif _es_error_rate_limit_txt(r.get("error")):
            quedan.append(p)   # sigue frenado: reintentar luego
        else:
            _log(f"⚠ Cambio de presupuesto descartado (Facebook lo rechazó): "
                 f"{p.get('etiqueta') or p['obj_id']} — {r.get('error')}")
    with _PEND_LOCK:
        _pendientes_guardar(quedan)
    _set_estado(pendientes_presupuesto=len(quedan))
    return aplicados


def _es_error_rate_limit_txt(txt: Optional[str]) -> bool:
    if not txt:
        return False
    t = str(txt).lower()
    return ("límite" in t or "limit" in t or "too many" in t or "#80004" in t
            or "rate" in t or "frecuencia" in t)


def actualizar_presupuesto_async(obj_id: str, nivel: str, nuevo_monto: float,
                                 conexion_id: Optional[int] = None,
                                 etiqueta: str = "", moneda=None) -> None:
    """Empuja el cambio de presupuesto a Facebook en SEGUNDO PLANO (no bloquea la
    UI). Si Facebook está frenado (rate limit), NO se pierde: se encola y se
    reintenta solo cada pocos minutos hasta aplicarse."""
    def _worker():
        r = actualizar_presupuesto(obj_id, nivel, nuevo_monto, conexion_id, moneda)
        if r.get("ok"):
            _log(f"✔ Presupuesto aplicado en Facebook: {etiqueta or obj_id} → {nuevo_monto:.2f}.")
        elif _es_error_rate_limit_txt(r.get("error")):
            _encolar_pendiente(obj_id, nivel, nuevo_monto, conexion_id, etiqueta, moneda)
            _log(f"⏳ Facebook está frenado; el presupuesto de {etiqueta or obj_id} "
                 f"→ {nuevo_monto:.2f} quedó EN COLA y se aplicará solo en unos minutos.")
        else:
            _log(f"⚠ Facebook rechazó el presupuesto de {etiqueta or obj_id}: {r.get('error')}")
    threading.Thread(target=_worker, name="pres-async", daemon=True).start()


def cambiar_estado(obj_id: str, nivel: str, activar: bool,
                   conexion_id: Optional[int] = None, espera_max: float = RITMO_MAX) -> dict:
    """
    Prende (ACTIVE) o apaga (PAUSED) un anuncio / conjunto / campaña en Facebook.
    Si Facebook pide ir más despacio, espera hasta `espera_max` segundos en total.
    Devuelve {"ok": bool, "error": str|None}. "final": ya se esperó; no repetir enseguida.
    """
    if not SDK_DISPONIBLE:
        return {"ok": False, "error": f"SDK no disponible: {SDK_ERROR_IMPORT}"}
    if not obj_id:
        return {"ok": False, "error": "Falta el identificador del objeto."}
    api = _api_para_conexion(conexion_id)
    if api is None:
        return {"ok": False, "error": "No hay token para la conexión de este anuncio."}
    estado = "ACTIVE" if activar else "PAUSED"
    clase = {"campaign": Campaign, "adset": AdSet}.get(nivel, Ad)
    try:
        _con_ritmo(lambda: clase(obj_id, api=api).api_update(params={"status": estado}), espera_max)
        _log(f"{nivel} {obj_id} → {estado}.")
        return {"ok": True, "error": None}
    except FacebookRequestError as e:
        if not _es_rate_limit(e) and _ya_no_existe(obj_id, nivel, api):
            db.marcar_eliminado(nivel, obj_id)
            _log(f"{nivel} {obj_id} ya no existe en Facebook.")
            return {"ok": False, "eliminado": True, "error": YA_NO_EXISTE}
        if _espera_de_ritmo(e):
            return {"ok": False, "final": True, "error": SIN_RITMO}
        return {"ok": False, "error": _fmt_fb_error(e)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


YA_NO_EXISTE = "Ya no existe en Facebook: allá se eliminó o se archivó. No está gastando."
_BORRADOS = {"DELETED", "ARCHIVED"}
# Recién creados o editados: Facebook todavía no dice si quedan encendidos.
_EN_REVISION = {"PENDING_REVIEW", "IN_PROCESS", "PREAPPROVED"}
# Facebook los tiene parados por un problema: salen apagados, con su motivo.
_CON_PROBLEMA = {"DISAPPROVED", "WITH_ISSUES", "PENDING_BILLING_INFO"}


def _borrado(obj) -> bool:
    """Si se eliminó él, su conjunto o su campaña (Facebook puede tardar en pasarlo a los hijos)."""
    return any(x.get("effective_status") in _BORRADOS or x.get("status") in _BORRADOS
               for x in (obj, _a_dict(obj.get("adset") or {}), _a_dict(obj.get("campaign") or {})))


def _ya_no_existe(obj_id: str, nivel: str, api) -> bool:
    """Se le pregunta a Facebook. Si no contesta, no se supone nada."""
    clase = {"campaign": Campaign, "adset": AdSet}.get(nivel, Ad)
    campos = ["effective_status"]
    if nivel != "campaign":
        campos.append("campaign{effective_status}")
    if nivel not in ("campaign", "adset"):
        campos.append("adset{effective_status}")
    try:
        return _borrado(clase(obj_id, api=api).api_get(fields=campos))
    except Exception:
        return False


# Facebook no lo muestra aunque esté encendido.
_NO_SALE = {"DISAPPROVED", "PENDING_REVIEW", "PENDING_BILLING_INFO", "WITH_ISSUES",
            "ARCHIVED", "DELETED"}


def leer_estados(obj_id: str, nivel: str, conexion_id: Optional[int] = None) -> dict:
    """{ad_id: estado} del anuncio, o de todos los del conjunto o la campaña. Se calcula con lo
    que está apagado en cada nivel, porque el estado final tarda en llegar después de un cambio.
    {} si no se pudo leer."""
    campos = ["id", "status", "effective_status", "adset{status,effective_status}",
              "campaign{status,effective_status}"]
    try:
        api = _api_para_conexion(conexion_id)
        if nivel == "ad":
            ads = [Ad(obj_id, api=api).api_get(fields=campos)]
        else:
            clase = Campaign if nivel == "campaign" else AdSet
            ads = list(clase(obj_id, api=api).get_ads(fields=campos, params={"limit": 500}))
        estados = {}
        for ad in ads:
            if ad.get("status") == "PAUSED" and not _borrado(ad):
                estado = "PAUSED"
            elif ad.get("effective_status") in _NO_SALE or _borrado(ad):
                estado = "OTRO"
            elif _a_dict(ad.get("campaign")).get("status") == "PAUSED":
                estado = "CAMPAIGN_PAUSED"
            elif _a_dict(ad.get("adset")).get("status") == "PAUSED":
                estado = "ADSET_PAUSED"
            else:
                estado = "ACTIVE"
            estados[str(ad["id"])] = estado
        return estados
    except Exception as e:
        _log(f"El cambio de {nivel} {obj_id} se hizo, pero no se pudo volver a leer "
             f"({type(e).__name__})")
        return {}


# --------------------------------------------------------------------------- #
#  Duplicación de anuncios
# --------------------------------------------------------------------------- #
def _post_id_del_anuncio(ad_id: str, api) -> Optional[str]:
    """Devuelve el ID de la PUBLICACIÓN real del anuncio (effective_object_story_id),
    que es lo que comparte likes/comentarios/compartidos. None si no se puede leer."""
    try:
        ad = Ad(ad_id, api=api).api_get(fields=["creative"])
        creative_id = _a_dict(ad.get("creative")).get("id")
        if not creative_id:
            return None
        cr = AdCreative(creative_id, api=api).api_get(
            fields=["effective_object_story_id", "object_story_id"])
        return cr.get("effective_object_story_id") or cr.get("object_story_id")
    except Exception as e:
        _log(f"No pude leer la publicación del anuncio {ad_id}: {e}")
        return None


def _forzar_post_existente(nuevo_ad_id: str, post_id: str, cuenta_id: Optional[str],
                           nombre: str, api) -> bool:
    """Hace que la copia use la MISMA publicación (post_id) para conservar las
    interacciones: crea un creativo con object_story_id = post_id y apunta el ad a él."""
    if not (nuevo_ad_id and post_id and cuenta_id):
        return False
    act = str(cuenta_id) if str(cuenta_id).startswith("act_") else f"act_{cuenta_id}"
    creativo = AdAccount(act, api=api).create_ad_creative(params={
        "name": f"Post existente {post_id} · {nombre}"[:100],
        "object_story_id": post_id})
    nuevo_creative_id = creativo.get("id")
    if not nuevo_creative_id:
        return False
    Ad(nuevo_ad_id, api=api).api_update(params={"creative": {"creative_id": nuevo_creative_id}})
    return True


# --- Duplicación MANUAL (sin /copies): reconstruye los objetos reutilizando el
#     creative_id para conservar la prueba social. Funciona en Development Tier. ---
_RATE_CODES = {17, 613, 80000, 80004}   # rate limiting -> reintento con backoff
_ADSET_FIELDS = ["name", "campaign_id", "daily_budget", "lifetime_budget", "billing_event",
                 "optimization_goal", "bid_amount", "bid_strategy", "targeting",
                 "promoted_object", "start_time", "end_time", "attribution_spec",
                 "destination_type"]


# Con esto Facebook revisa el pedido y responde si lo aceptaría, pero NO crea nada.
_SOLO_VALIDAR = ("validate_only",)


def _act_id(cuenta_id) -> str:
    s = str(cuenta_id or "")
    return s if s.startswith("act_") else f"act_{s}"


class _Tarde(Exception):
    """Mientras se esperaba a Facebook se pasó la hora de hacer el cambio."""


def _con_backoff(fn, intentos: int = 3, espera_ini: float = 2.0, puede=None):
    """Reintenta fn() con backoff exponencial SOLO en códigos de rate limit. Si Facebook dice cada
    cuántos segundos acepta un cambio, espera eso. `puede()`: si todavía es hora de repetirlo."""
    espera = espera_ini
    ultimo = None
    for i in range(intentos):
        try:
            return fn()
        except FacebookRequestError as e:
            ultimo = e
            try:
                code = e.api_error_code()
            except Exception:
                code = None
            if code in _RATE_CODES and i < intentos - 1:
                _dormir(_espera_de_ritmo(e) or espera)
                espera *= 2
                if puede and not puede():
                    raise _Tarde() from e
                continue
            raise
    if ultimo:
        raise ultimo


def _leer_ad_src(api, ad_id: str) -> dict:
    """PASO 1 — lee el anuncio origen (nombre, adset, status, creative id + post)."""
    ad = _a_dict(Ad(ad_id, api=api).api_get(
        fields=["name", "adset_id", "status", f"creative{{{identidad.CAMPOS}}}"]))
    cr = _creativo_de(ad)
    return {"name": ad.get("name"), "adset_id": ad.get("adset_id"),
            "status": ad.get("status"), "creative_id": cr.get("id"), "creativo": cr,
            "post_id": cr.get("effective_object_story_id")}


class SinIdentidad(Exception):
    """No se pudo usar la identidad de Instagram de la página: la copia no se crea."""


_IDENTIDADES: dict = {}     # {página: id de su identidad de Instagram}


def _creativo_de(ad: dict) -> dict:
    """El creativo del anuncio, en diccionarios sueltos (el SDK devuelve objetos por dentro)."""
    cr = _a_dict(_a_dict(ad).get("creative") or {})
    return {k: _suelto(v) for k, v in cr.items()}


def _suelto(x):
    if hasattr(x, "export_all_data"):
        x = x.export_all_data()
    if isinstance(x, dict):
        return {k: _suelto(v) for k, v in x.items()}
    return [_suelto(v) for v in x] if isinstance(x, (list, tuple)) else x


def _identidad_de(api, pagina: str, crear: bool) -> str:
    """El id de Instagram que Meta le da a la página (page-backed). Si no tiene y `crear`, se crea.
    Vacío si no tiene. Se pide con la clave de la página; si Meta no la entrega, con la de anuncios."""
    if _IDENTIDADES.get(pagina):
        return _IDENTIDADES[pagina]
    ruta = (pagina, "page_backed_instagram_accounts")
    try:
        clave = _a_dict(Page(pagina, api=api).api_get(fields=["access_token"])).get("access_token")
        s = api._session
        api_pagina = _api_desde(clave, s.app_id, s.app_secret) if clave else api
    except FacebookRequestError:
        api_pagina = api
    try:
        _contar_llamado()
        filas = _con_backoff(lambda: api_pagina.call("GET", ruta, params={"fields": "id"}).json()).get("data") or []
        ident = str(filas[0].get("id") or "") if filas else ""
        if not ident and crear:
            ident = str(_con_backoff(lambda: api_pagina.call("POST", ruta).json()).get("id") or "")
            if not ident:
                raise SinIdentidad(f"Facebook no creó la identidad de Instagram de la página {pagina}.")
    except FacebookRequestError as e:
        if _es_rate_limit(e):
            raise
        raise SinIdentidad(f"No se pudo usar la página {pagina} como identidad de Instagram: "
                           f"{_fmt_fb_error(e)}") from None
    if ident:
        _IDENTIDADES[pagina] = ident
    return ident


def _con_identidad(api, cr: dict, crear: bool = True, oficial: str = "") -> dict:
    """Lo que se envía en `creative`: la página del original (o la `oficial` de su número, si el perfil
    tiene parejas) y la identidad de Instagram de esa página."""
    suya = identidad.pagina(cr)
    pagina = oficial or suya
    if not suya:
        raise SinIdentidad("No pude leer la página del anuncio original.")
    ident = _identidad_de(api, pagina, crear)
    if not ident:                        # solo al revisar: todavía no existe y no se crea nada
        if pagina != suya:
            raise SinIdentidad(f"La página {pagina} todavía no tiene identidad de Instagram: se crea al duplicar.")
        return {"creative_id": cr.get("id")}
    listo = identidad.creativo(cr, ident, pagina)
    if not listo and pagina != suya:
        raise SinIdentidad("El anuncio usa una publicación ya hecha de otra página y no se puede pasar a la "
                           "página oficial de su número. Créalo de nuevo en esa página.")
    if not listo:
        raise SinIdentidad("No pude leer el contenido del anuncio original.")
    return listo


def _crear_ad_manual(api, act: str, name: str, adset_id: str, creativo: dict,
                     status: str = "PAUSED", dry_run: bool = False, validar: bool = False):
    """PASO 2 — crea el anuncio duplicado. `creativo` sale de `_con_identidad`: la misma
    publicación (conserva los «me gusta») con la identidad de Instagram de la página."""
    params = {"name": str(name)[:390], "adset_id": adset_id,
              "creative": creativo, "status": status}
    if dry_run:
        return {"dry_run": True, "endpoint": f"{act}/ads", "params": params}
    if validar:
        params["execution_options"] = list(_SOLO_VALIDAR)
    return _con_backoff(lambda: AdAccount(act, api=api).create_ad(params=params))


POST_NUEVO = ("«{}» quedó con una publicación nueva, sin los «me gusta» del original: tiene mensaje de "
              "bienvenida o varias versiones, y así no se pierden.")
POST_MUDADO = ("«{}» quedó con una publicación nueva, sin los «me gusta» del original: estaba en otra página y "
               "se pasó a la página oficial de su número.")


def _avisos_de_post(ads: list) -> list:
    return [(POST_MUDADO if a["listo"]["object_story_spec"].get("page_id") != identidad.pagina(a.get("creativo") or {})
             else POST_NUEVO).format(a["name"]) for a in ads if "object_story_spec" in (a.get("listo") or {})]


def _campaign_es_cbo(api, campaign_id) -> bool:
    try:
        c = _a_dict(Campaign(campaign_id, api=api).api_get(
            fields=["daily_budget", "lifetime_budget"]))
        return bool(c.get("daily_budget") or c.get("lifetime_budget"))
    except Exception:
        return False


_RE_NUM_COPIA = re.compile(r"\s*\[(\d+)\]\s*$")


def _nombre_base_y_siguiente(api, campaign_id, nombre) -> tuple:
    """Para nombrar copias "Nombre [n]": devuelve el nombre sin su "[n]" final y el
    siguiente número libre entre los conjuntos de la MISMA campaña. Así, si ya existen
    "Nombre [1]" y "Nombre [2]", la próxima copia es "Nombre [3]" (y copiar
    "Nombre [2]" da "Nombre [3]", no "Nombre [2] [1]")."""
    base = _RE_NUM_COPIA.sub("", nombre or "Conjunto").strip() or "Conjunto"
    mayor = 0
    try:
        for a in Campaign(campaign_id, api=api).get_ad_sets(fields=["name"], params={"limit": 500}):
            n = _a_dict(a).get("name") or ""
            m = _RE_NUM_COPIA.search(n)
            if m and _RE_NUM_COPIA.sub("", n).strip() == base:
                mayor = max(mayor, int(m.group(1)))
    except Exception as e:
        _log(f"No pude leer los conjuntos de la campaña {campaign_id} para numerar: {e}")
    return base, mayor + 1


# --- El número de WhatsApp de las copias (v195) ---
# Si un conjunto se crea sin número, Facebook pone el predeterminado de la página y la gente
# le escribe a otro bot. Por eso el número va escrito al crear la copia (después Facebook ya no
# deja cambiarlo) y se vuelve a leer. Siempre es el del conjunto ORIGEN o el que elija la
# persona: nunca el del producto de FlujoChat.
SIN_NUMERO = ("No se sabe qué número de WhatsApp usa «{}». Elige con cuál deben quedar "
              "las copias.")


class SinNumero(Exception):
    """No se sabe con qué número debe quedar la copia: no se crea."""


class NumeroDistinto(Exception):
    """La copia se creó, pero con otro número."""


def solo_digitos(numero) -> str:
    return re.sub(r"\D", "", str(numero or ""))


def mismo_numero(a, b) -> bool:
    """México y Argentina se escriben con o sin el 1 / 9 de celular: es el mismo número."""
    def llave(n):
        n = solo_digitos(n)
        return re.sub(r"^(52)1(?=\d{10}$)|^(54)9(?=\d{10}$)", lambda m: m[1] or m[2], n)
    return bool(llave(a)) and llave(a) == llave(b)


# Lo que se pide de cada conjunto junto con sus anuncios. Presupuesto, país y WhatsApp vienen aquí
# mismo, para no hacer un llamado extra por cada conjunto (evita el límite de Facebook).
_CONJUNTO_BASE = "name,daily_budget,targeting,effective_status"
_CONJUNTO_SIN_NUMERO = _CONJUNTO_BASE + ",destination_type,optimization_goal,{},source_adset_id"
# Del más completo al más simple: si Facebook no acepta un campo se prueba con el siguiente.
_CONJUNTO_PEDIDOS = (_CONJUNTO_SIN_NUMERO.format(numeros.CAMPOS_PROMO),
                     _CONJUNTO_SIN_NUMERO.format("promoted_object"), _CONJUNTO_BASE)


def _leer_anuncios(api, act_id: str) -> list:
    """Todos los anuncios de la cuenta (list(): lee aquí todas las páginas)."""
    def pedir(conjunto):
        return list(AdAccount(act_id, api=api).get_ads(
            params={"effective_status": ["ACTIVE", "PAUSED", "ADSET_PAUSED",
                                         "CAMPAIGN_PAUSED", *sorted(_EN_REVISION | _CON_PROBLEMA)],
                    "limit": 500},
            fields=["id", "name", "adset_id", "campaign_id", "effective_status", "created_time",
                    "campaign{name,effective_status}", f"adset{{{conjunto}}}"]))
    for i, campos in enumerate(_CONJUNTO_PEDIDOS):
        try:
            return pedir(campos)
        except FacebookRequestError as e:
            if e.api_error_code() != 100 or i == len(_CONJUNTO_PEDIDOS) - 1:
                raise
            # La lista carga igual: numeros.py busca el WhatsApp conjunto por conjunto.
            _log(f"Facebook no aceptó un campo de los conjuntos (forma {i + 1}): "
                 f"{numeros.limpio(_fmt_fb_error(e))}")
            _contar_llamado()
    return []


def _whatsapp_del_listado(aset: dict) -> Optional[str]:
    """Solo dígitos; "no" si el conjunto no manda a WhatsApp; None si Facebook no lo dijo."""
    if _usa_whatsapp(aset):
        return _numero_de(aset) or None
    return "no" if aset.get("destination_type") or aset.get("promoted_object") else None


def _usa_whatsapp(src: dict) -> bool:
    """Si el conjunto manda a WhatsApp. Los viejos no dicen el destino: con página y objetivo de
    conversaciones se toman como de WhatsApp, para no copiar uno sin saber su número."""
    destino = str(src.get("destination_type") or "").upper()
    promo = _a_dict(src.get("promoted_object") or {})
    if "WHATSAPP" in destino or promo.get("whatsapp_phone_number"):
        return True
    return (destino in ("", "UNDEFINED") and bool(promo.get("page_id"))
            and src.get("optimization_goal") == "CONVERSATIONS")


def _numero_de(src: dict) -> str:
    """El número del conjunto, solo dígitos. Vacío si Facebook no lo entrega. Algunos conjuntos solo
    traen el identificador: se busca entre los números que FlujoChat lee con la clave de WhatsApp de
    cada canal. La clave de anuncios no sirve: su app no tiene `whatsapp_business_management`."""
    promo = _a_dict(src.get("promoted_object") or {})
    numero = solo_digitos(promo.get("whatsapp_phone_number"))
    ident = promo.get("whats_app_business_phone_number_id")
    if not numero and ident:
        numero = flujochat_source.numero_de_identificador(ident) or ""
    return numero


def _con_numero(src: dict, numero: str, leido: str) -> dict:
    """El origen con el número escrito. Todo lo demás de promoted_object queda igual."""
    promo = dict(_a_dict(src.get("promoted_object") or {}))
    if not mismo_numero(numero, leido):          # eligió otro: el identificador es del anterior
        promo.pop("whats_app_business_phone_number_id", None)
    promo["whatsapp_phone_number"] = numero
    return {**src, "promoted_object": promo}


def _preparar_origen(api, src: dict, elegidos: dict, conexion_id=None) -> tuple:
    """(origen listo para copiar, número esperado). El número es "" si no usa WhatsApp. Si el perfil
    tiene parejas, el origen sale con la página oficial de ese número, sin importar la que tuviera.
    El pixel es siempre el del producto de la campaña, no el del original ni el del número."""
    ident, leido = str(src.get("id") or ""), _numero_de(src)
    numero = solo_digitos(elegidos.get(ident)) or leido
    r = None if numero and elegidos.get(ident) else numeros.de_conjunto(api, ident, NUMERO_FRESCO_SEG)
    if r:
        if not _usa_whatsapp(src) and not r["usa"]:
            return src, ""
        if not r["seguro"]:
            raise SinNumero(_por_que_sin_numero(src.get("name") or "el conjunto", r))
        numero = r["numero"]
    listo = _con_numero(src, numero, leido)
    oficial = parejas.pagina_de(parejas.de(conexion_id), numero)
    if oficial:
        listo["promoted_object"]["page_id"] = oficial["pagina_id"]
    producto = pixeles.usa_pixel(src) and pixeles.de_conjunto(ident, src.get("campaign_id"))
    if producto:
        listo["promoted_object"]["pixel_id"] = producto["pixel"]
    return listo, numero


def _pagina_oficial(src: dict, numero: str, conexion_id) -> str:
    """La página en la que deben quedar los anuncios de la copia. Vacío: la de cada anuncio."""
    return str(src["promoted_object"]["page_id"]) if numero and parejas.de(conexion_id) else ""


def _oficial_del_conjunto(api, adset_id: str, conexion_id) -> str:
    """Para copiar un anuncio suelto: se queda en su conjunto, y a ese no se le puede cambiar la página.
    Si no es la oficial de su número, lanza SinPareja; si su pixel no es el del producto, SinPixel."""
    regla, unido = parejas.de(conexion_id), pixeles.productos() is not None
    if not regla and not unido:
        return ""
    antes = _origenes(api, "adset", adset_id)[0]
    producto = unido and _usa_whatsapp(antes) and pixeles.usa_pixel(antes) and pixeles.de_conjunto(
        adset_id, antes.get("campaign_id"))
    if producto and str(_a_dict(antes.get("promoted_object") or {}).get("pixel_id") or "") != producto["pixel"]:
        raise pixeles.SinPixel(OTRO_PIXEL.format(producto["nombre"]))
    if not regla:
        return ""
    src, numero = _preparar_origen(api, antes, {}, conexion_id)
    oficial = _pagina_oficial(src, numero, conexion_id)
    if oficial and oficial != _pagina_de(antes):
        raise parejas.SinPareja(
            f"El conjunto usa otra página y su número va con «{parejas.nombre_de(parejas.de(conexion_id), oficial)}». "
            "No se creó nada. Duplica el conjunto completo: la copia sale en la página correcta.")
    return oficial


OTRO_PIXEL = ("El conjunto usa otro pixel, no el de «{}», y a un conjunto hecho no se le puede cambiar. No se creó "
              "nada. Duplica el conjunto completo: la copia lleva el pixel de su producto.")


def pixeles_de_copias(nivel: str, conjuntos: list, numeros_: dict) -> tuple:
    """Lo que la ventana debe avisar del pixel, antes de crear: ([(tipo, texto)], se puede)."""
    avisos, puede = [], True
    for c in conjuntos:
        if not c.get("usa_pixel"):
            continue
        try:
            p = pixeles.de_conjunto(c["id"], c.get("campaign_id"))
        except pixeles.SinPixel as e:
            avisos.append(("error", str(e)))
            puede = False
            continue
        if not p:
            continue
        if c["pixel_id"] == p["pixel"]:
            avisos.append(("caption", f"Pixel: el de «{p['nombre']}», el producto de esta campaña."))
        elif nivel == "ad":
            avisos.append(("error", OTRO_PIXEL.format(p["nombre"])))
            puede = False
        else:
            avisos.append(("warning", f"El original usa otro pixel. La copia lleva el de «{p['nombre']}», el producto de "
                                      "esta campaña."))
        numero = numeros_.get(c["id"])
        if numero and p["numeros"] and not any(mismo_numero(numero, n) for n in p["numeros"]):
            avisos.append(("warning", f"Ese número no es de «{p['nombre']}»: si la gente compra por otro producto, "
                                      "esas compras no llegan a este pixel."))
    return list(dict.fromkeys(avisos)), puede


def paginas_de_copias(conjuntos: list, numeros_: dict, conexion_id) -> tuple:
    """Lo que la ventana debe avisar de la página, antes de crear: ([(tipo, texto)], se puede)."""
    regla, avisos, puede = parejas.de(conexion_id), [], True
    for c in conjuntos if regla else []:
        if not numeros_.get(c["id"]):
            continue
        try:
            p = parejas.pagina_de(regla, numeros_[c["id"]])
        except parejas.SinPareja as e:
            avisos.append(("error", str(e)))
            puede = False
            continue
        if c["page_id"] and c["page_id"] != p["pagina_id"]:
            avisos.append(("warning", f"El original usa la página «{parejas.nombre_de(regla, c['page_id'])}». Esa no es la de "
                                      f"este número: la copia sale en «{parejas.nombre_de(regla, p['pagina_id'])}» y sus anuncios empiezan sin «me gusta»."))
        else:
            avisos.append(("caption", f"Página: «{parejas.nombre_de(regla, p['pagina_id'])}», la oficial de este número."))
    return list(dict.fromkeys(avisos)), puede


NUMERO_FRESCO_SEG = 300      # lo que se acaba de leer para la ventana sirve para crear las copias


def _por_que_sin_numero(nombre: str, r: dict) -> str:
    if r["alerta"]:
        return f"{r['alerta']} en «{nombre}». Elige con cuál deben quedar las copias."
    if r["numero"]:
        return (f"El número de «{nombre}» ({r['numero'][-4:]}) sale "
                + ("de la página" if r["fuente"] == "pagina" else "de lo que se pidió al copiarlo")
                + " y no está comprobado. Duplícalo a mano y elige el número.")
    return SIN_NUMERO.format(nombre) + f" Motivo: {r['motivo']}."


def _numero_de_copia(api, adset_id: str, esperado: str = "", pagina_id="") -> str:
    """Con qué número quedó la copia. Vacío si no se puede saber. Una copia recién creada no tiene
    anuncios ni chats: se mira el conjunto y, si calla, si la página usa ese mismo número."""
    for campos in (numeros.CAMPOS_PROMO, "promoted_object"):
        try:
            quedo = _numero_de(_a_dict(_con_backoff(
                lambda: AdSet(adset_id, api=api).api_get(fields=[campos]))))
            if quedo:
                return quedo
        except Exception as e:
            _log(f"No pude leer el número de la copia {adset_id}: {type(e).__name__}")
    return esperado if numeros.copia_confirmada_por_pagina(api, pagina_id, esperado) else ""


def _pagina_de(src: dict) -> str:
    """La página del conjunto. Si Facebook no la dice, la que se encontró en sus anuncios."""
    f = db.filas("SELECT hechos FROM wa_conjuntos WHERE adset_id = ?", [str(src.get("id") or "")])
    return str(_a_dict(src.get("promoted_object") or {}).get("page_id")
               or (json.loads(f[0]["hechos"]).get("pagina_id") if f else "") or "")


def _comprobar_copia(api, adset_id: str, esperado: str, src: dict) -> bool:
    """True si quedó con el número esperado, False si Facebook no deja comprobarlo. Con otro
    número lanza el error: la copia queda en pausa y sin anuncios."""
    if not esperado:
        return True
    quedo = _numero_de_copia(api, adset_id, esperado, _pagina_de(src))
    if not quedo:
        numeros.anotar_pedido(adset_id, esperado, _pagina_de(src))
    if quedo and not mismo_numero(quedo, esperado):
        raise NumeroDistinto(f"La copia quedó con el número +{quedo} en vez de +{esperado}. "
                             f"Está en pausa y sin anuncios (ID {adset_id}). No se crearon más copias.")
    return bool(quedo)


def _origenes(api, nivel: str, obj_id: str) -> list:
    """Los conjuntos que se van a copiar, con todos sus ajustes."""
    campos = _ADSET_FIELDS + ["id"]
    if nivel == "campaign":
        return [_a_dict(x) for x in Campaign(obj_id, api=api).get_ad_sets(
            fields=campos, params={"limit": 200})]
    if nivel == "ad":
        obj_id = _leer_ad_src(api, obj_id).get("adset_id")
    src = _a_dict(AdSet(obj_id, api=api).api_get(fields=campos))
    return [{**src, "id": str(src.get("id") or obj_id)}]


def leer_numeros(nivel: str, obj_id: str, conexion_id: Optional[int] = None) -> dict:
    """Con qué número quedarían las copias, sin crear nada: {"error", "conjuntos": [{"id",
    "nombre", "page_id", "campaign_id", "usa_pixel", "pixel_id", "numero", "fuente", "motivo", "alerta", "candidatos"}]}. Solo trae los
    conjuntos que mandan a WhatsApp. `numero` queda vacío si no es seguro: la persona elige."""
    api = _api_para_conexion(conexion_id) if SDK_DISPONIBLE else None
    if api is None or not obj_id:
        return {"error": "No hay token para la conexión.", "conjuntos": []}
    try:
        salida = []
        for s in _origenes(api, nivel, obj_id):
            r = numeros.de_conjunto(api, s.get("id"))
            if _usa_whatsapp(s) or r["usa"]:
                salida.append({
                    "id": str(s.get("id") or ""), "nombre": s.get("name") or "Conjunto",
                    "page_id": str(_a_dict(s.get("promoted_object") or {}).get("page_id")
                                   or r["pagina_id"]),
                    "campaign_id": str(s.get("campaign_id") or ""), "usa_pixel": pixeles.usa_pixel(s),
                    "pixel_id": str(_a_dict(s.get("promoted_object") or {}).get("pixel_id") or ""),
                    "numero": r["numero"] if r["seguro"] else "",
                    **{k: r[k] for k in ("fuente", "motivo", "alerta", "candidatos")}})
        return {"error": None, "conjuntos": salida}
    except FacebookRequestError as e:
        return {"error": _fmt_fb_error(e), "conjuntos": []}
    except Exception as e:
        return {"error": f"No se pudo leer el original ({type(e).__name__}).", "conjuntos": []}


def numeros_de_paginas(paginas, cuenta_id, conexion_id: Optional[int] = None) -> list:
    """Números para elegir: el de cada página y los que ya usan otros conjuntos de la cuenta con
    esas mismas páginas."""
    api = _api_para_conexion(conexion_id) if SDK_DISPONIBLE else None
    paginas, salida = {p for p in paginas if p}, []
    if api is None or not paginas:
        return []

    def sumar(n):
        n = solo_digitos(n)
        if n and not any(mismo_numero(n, x) for x in salida):
            salida.append(n)
    try:
        for x in AdAccount(_act_id(cuenta_id), api=api).get_ad_sets(
                fields=["promoted_object"], params={"limit": 200}):
            promo = _a_dict(_a_dict(x).get("promoted_object") or {})
            if str(promo.get("page_id") or "") in paginas:
                sumar(promo.get("whatsapp_phone_number"))
    except Exception as e:
        _log(f"No pude leer los números de otros conjuntos: {type(e).__name__}")
    for p in paginas:
        try:
            sumar(api.call("GET", (p,), params={"fields": "whatsapp_number"}).json()
                  .get("whatsapp_number"))
        except Exception:
            pass                        # el token puede no tener permiso sobre la página
    return salida


def _encender(clase, obj_id: str, api) -> Optional[str]:
    """Enciende lo recién creado. Devuelve el motivo si Facebook no lo aceptó."""
    try:
        _con_backoff(lambda: clase(obj_id, api=api).api_update(params={"status": "ACTIVE"}))
        return None
    except FacebookRequestError as e:
        return f"Quedó en pausa porque Facebook no la encendió: {_fmt_fb_error(e)}"


SIN_COMPROBAR = ("Se pidió el número +{}, pero Facebook no deja comprobar con cuál quedó. "
                 "Queda en pausa: revísalo en Facebook antes de encenderla.")


def _crear_adset_manual(api, act: str, src: dict, presupuesto_nat=None,
                        status: str = "PAUSED", sufijo: str = "— copia",
                        dry_run: bool = False, moneda=None, nombre: Optional[str] = None,
                        validar: bool = False):
    """PASO 3 — reconstruye un conjunto con los mismos ajustes del origen.
    Reglas: nunca daily+lifetime a la vez; si la campaña es CBO no se manda
    presupuesto; start_time en el pasado se omite; targeting/promoted_object
    completos. Si Meta rechaza el optimization_goal (2490408 — objetivo de
    rendimiento incompatible), reintenta dejando que Meta elija el compatible."""
    es_cbo = _campaign_es_cbo(api, src.get("campaign_id"))

    def _params(omit=()):
        p = {"name": (nombre or f"{src.get('name') or 'Conjunto'} {sufijo}")[:390],
             "campaign_id": src.get("campaign_id"), "status": status}
        for k in ("billing_event", "optimization_goal", "bid_amount", "bid_strategy",
                  "targeting", "promoted_object", "attribution_spec", "destination_type"):
            if k in omit:
                continue
            v = src.get(k)
            if v not in (None, "", [], {}):
                p[k] = v
        if src.get("end_time"):
            p["end_time"] = src.get("end_time")   # start_time se omite (empieza ya)
        if not es_cbo:   # presupuesto solo si la campaña NO es CBO/Advantage
            if presupuesto_nat and float(presupuesto_nat) > 0:
                p["daily_budget"] = int(round(float(presupuesto_nat) * _offset_moneda(moneda)))
            elif src.get("daily_budget"):
                p["daily_budget"] = src.get("daily_budget")
            elif src.get("lifetime_budget"):
                p["lifetime_budget"] = src.get("lifetime_budget")
        if validar:
            p["execution_options"] = list(_SOLO_VALIDAR)
        return p

    if dry_run:
        return {"dry_run": True, "endpoint": f"{act}/adsets", "params": _params()}
    # Meta acepta en conjuntos VIEJOS ajustes que ya no permite en conjuntos NUEVOS. Si
    # rechaza la copia por uno de ellos, se reintenta sin ese campo para que Meta ponga
    # el que sí admite. Se quita SOLO el campo culpable (uno por reintento).
    omitir = set()
    while True:
        try:
            return _con_backoff(lambda: AdAccount(act, api=api).create_ad_set(
                params=_params(omit=tuple(omitir))))
        except FacebookRequestError as e:
            try:
                sub = e.api_error_subcode()
            except Exception:
                sub = None
            msg = (getattr(e, "api_error_message", lambda: "")() or "").lower()
            # 1885423 — intervalo de atribución no válido para el objetivo (p. ej. 7 días
            # después del clic en un conjunto viejo; los nuevos de mensajes solo admiten
            # 1 día). Va PRIMERO: su mensaje dice "objetivo de rendimiento" y antes se
            # confundía con el 2490408 y se quitaba el optimization_goal sin motivo.
            if "attribution_spec" not in omitir and (
                    sub == 1885423 or "atribución" in msg or "attribution" in msg):
                _log("Adset: intervalo de atribución no admitido; reintento sin él "
                     "(Meta pone el permitido).")
                omitir.add("attribution_spec")
                continue
            # 2490408 — objetivo de rendimiento incompatible.
            if "optimization_goal" not in omitir and (
                    sub == 2490408 or "performance goal" in msg or "objetivo de rendimiento" in msg):
                _log("Adset: optimization_goal incompatible; reintento sin ese campo.")
                omitir.update(("optimization_goal", "bid_amount"))
                continue
            raise


def _ads_de_adset(api, adset_id: str, estricto: bool = False) -> list:
    """Lista de {name, creativo} de los anuncios de un conjunto."""
    out = []
    try:
        for a in AdSet(adset_id, api=api).get_ads(
                fields=["name", f"creative{{{identidad.CAMPOS}}}"], params={"limit": 50}):
            ad = _a_dict(a)
            cr = _creativo_de(ad)
            if cr.get("id"):
                out.append({"name": ad.get("name") or "Anuncio", "creativo": cr})
    except Exception as e:
        if estricto:                     # si no se leen, la copia quedaría vacía
            raise
        _log(f"No pude listar anuncios del conjunto {adset_id}: {e}")
    return out


def _ads_listos(api, adset_id: str, oficial: str = "") -> list:
    """Los anuncios del conjunto con lo que se va a enviar. Se arma ANTES de crear la copia: si una
    página no deja usar su identidad, no queda un conjunto vacío."""
    return [{**a, "listo": _con_identidad(api, a["creativo"], oficial=oficial)}
            for a in _ads_de_adset(api, adset_id, estricto=True)]


def duplicar_anuncio(ad_id: str, num_copias: int, presupuesto: float,
                     activar: bool = False, conexion_id: Optional[int] = None,
                     cuenta_id: Optional[str] = None,
                     cuenta_nombre: Optional[str] = None,
                     reutilizar_post: bool = True, dry_run: bool = False, fichas=()) -> dict:
    """Duplica un ANUNCIO N veces de forma MANUAL (sin /copies): crea cada copia con la
    MISMA publicación, así conserva su prueba social (likes, comentarios, compartidos), y con
    la identidad de Instagram de su página. Las copias van al MISMO conjunto y
    quedan PAUSADAS (salvo activar=True). Misma cuenta publicitaria."""
    resultado = {"exitosas": [], "fallidas": [], "error_global": None,
                 "post_id": None, "post_reutilizado": 0}
    if not SDK_DISPONIBLE:
        resultado["error_global"] = f"SDK no disponible: {SDK_ERROR_IMPORT}"
        return resultado
    api = _api_para_conexion(conexion_id)
    if api is None:
        resultado["error_global"] = "No hay token para la conexión de este anuncio."
        return resultado
    if not cuenta_id:
        resultado["error_global"] = "Falta la cuenta publicitaria del anuncio."
        return resultado

    try:
        src = _leer_ad_src(api, ad_id)
    except FacebookRequestError as e:
        resultado["error_global"] = _fmt_fb_error(e)
        return resultado
    creative_id = src.get("creative_id")
    adset_id = src.get("adset_id")
    resultado["post_id"] = src.get("post_id")
    if not creative_id or not adset_id:
        resultado["error_global"] = "No pude leer el creativo/conjunto del anuncio origen."
        return resultado

    try:
        listo = _con_identidad(api, src["creativo"], crear=not dry_run,
                               oficial=_oficial_del_conjunto(api, adset_id, conexion_id))
    except (SinIdentidad, SinNumero, parejas.SinPareja, pixeles.SinPixel) as e:
        resultado["error_global"] = str(e)
        return resultado
    except FacebookRequestError as e:
        resultado["error_global"] = _fmt_fb_error(e)
        return resultado
    post_nuevo = _avisos_de_post([{"name": src.get("name") or ad_id, "listo": listo, "creativo": src["creativo"]}])

    act = _act_id(cuenta_id)
    num_copias = max(1, min(int(num_copias), 10))
    original = db.obtener_anuncio(ad_id)
    nombre_base = src.get("name") or (original or {}).get("nombre") or f"Anuncio {ad_id}"
    status = "ACTIVE" if activar else "PAUSED"   # por defecto PAUSED

    for i in range(1, num_copias + 1):
        nombre_copia = f"{nombre_base} - Copia {i}"
        try:
            nad = _crear_ad_manual(api, act, nombre_copia, adset_id, listo, status, dry_run)
            if dry_run:
                resultado["exitosas"].append({"nombre": nombre_copia, "dry_run": nad})
                continue
            nuevo_ad_id = _a_dict(nad).get("id")
            if not nuevo_ad_id:
                raise RuntimeError("Facebook no devolvió el ad_id de la copia.")
            resultado["post_reutilizado"] += 0 if post_nuevo else 1
            preparacion.sin_fallar(preparacion.creada, fichas, i, nuevo_ad_id, nombre_copia)
            db.upsert_anuncio(nuevo_ad_id, nombre_copia, adset_id=adset_id,
                              activo=1 if activar else 0, effective_status=status,
                              conexion_id=conexion_id, cuenta_id=cuenta_id,
                              cuenta_nombre=cuenta_nombre)
            db.abrir_periodo(nuevo_ad_id, float(presupuesto))
            resultado["exitosas"].append({
                "ad_id": nuevo_ad_id, "nombre": nombre_copia, "adset_id": adset_id,
                "creative_id": creative_id, "post_id": src.get("post_id"), "avisos": post_nuevo})
            _log(f"Copia manual creada: {nombre_copia} ({nuevo_ad_id}).")
        except FacebookRequestError as e:
            resultado["fallidas"].append({"nombre": nombre_copia, "error": _fmt_fb_error(e)})
        except Exception as e:
            resultado["fallidas"].append({"nombre": nombre_copia, "error": str(e)})
    return resultado


def _lo_que_segmenta(tg) -> dict:
    """Lo principal del público. Facebook agrega y ordena campos al guardar: comparar todo el
    texto daría diferencias que no existen."""
    tg = _a_dict(tg or {})
    geo = _a_dict(tg.get("geo_locations") or {})

    def ids(lista):
        return sorted(str(_a_dict(x).get("id") or _a_dict(x).get("key") or x) if isinstance(x, dict)
                      else str(x) for x in lista or [])
    return {"edad": (tg.get("age_min") or 18, tg.get("age_max") or 65), "genero": ids(tg.get("genders")),
            "geo": {k: ids(geo.get(k)) for k in ("countries", "regions", "cities", "zips") if geo.get(k)},
            "publicos": (ids(tg.get("custom_audiences")), ids(tg.get("excluded_custom_audiences"))),
            "idiomas": ids(tg.get("locales")), "donde": ids(tg.get("publisher_platforms"))}


def _diferencias(src: dict, copia: dict) -> list:
    """En qué no quedó igual la copia (sin contar el número, que se mira aparte)."""
    a, b = (_a_dict(x.get("promoted_object") or {}) for x in (src, copia))
    pares = [("la página", a.get("page_id"), b.get("page_id")),
             ("el pixel", a.get("pixel_id"), b.get("pixel_id")),
             ("el evento de optimización", (a.get("custom_event_type"), src.get("optimization_goal")),
              (b.get("custom_event_type"), copia.get("optimization_goal"))),
             ("el destino", src.get("destination_type"), copia.get("destination_type")),
             ("la segmentación", _lo_que_segmenta(src.get("targeting")),
              _lo_que_segmenta(copia.get("targeting")))]
    return [que for que, x, y in pares if (x or None) != (y or None)]


def copia_exacta(origen_id: str, nombre: str, presupuesto: float, conexion_id, cuenta_id, cuenta_nombre,
                 moneda, ya_id: Optional[str], puede, al_crear) -> dict:
    """Una copia ENCENDIDA del conjunto y sus anuncios, para las reglas de cada hora. Nace en pausa
    y solo se enciende si quedó igual (número, página, pixel, evento, público y anuncios).
    Se puede repetir sin crear otra: sigue con `ya_id` o con la que ya tenga ese nombre.
    `puede()`: si todavía es hora de crear. `al_crear(id)`: apenas existe.
    {"estado": lista | mala | limite | tarde | error, "id", "motivo", "esperado"?, "quedo"?}"""
    api = _api_para_conexion(conexion_id) if SDK_DISPONIBLE else None
    if api is None:
        return {"estado": "error", "motivo": "No hay token para la conexión."}
    nuevo, encendiendo = ya_id, False

    def anuncios(ident):
        _contar_llamado()
        return [_a_dict(a) for a in AdSet(ident, api=api).get_ads(
            fields=["name", "status", f"creative{{{identidad.CAMPOS}}}"], params={"limit": 50})]

    def mala(motivo, **mas):
        cambiar_estado(nuevo, "adset", False, conexion_id)
        return {"estado": "mala", "id": nuevo, "motivo": motivo, **mas}
    try:
        origen = _origenes(api, "adset", origen_id)[0]
        src, numero = _preparar_origen(api, origen, {}, conexion_id)
        oficial = _pagina_oficial(src, numero, conexion_id)
        if _campaign_es_cbo(api, src.get("campaign_id")):
            return {"estado": "mala", "motivo": "El presupuesto está en la campaña, no en el conjunto."}
        propios = anuncios(origen_id)
        listos = [_con_identidad(api, _creativo_de(a), oficial=oficial) for a in propios]
        if not nuevo:
            nuevo = next((str(x["id"]) for x in map(_a_dict, Campaign(src["campaign_id"], api=api).get_ad_sets(
                fields=["id", "name"], params={"limit": 500})) if x.get("name") == nombre), None)
            if not nuevo:
                if not puede():
                    return {"estado": "tarde", "motivo": "Llegaron las 12:00."}
                nuevo = str(_a_dict(_crear_adset_manual(api, _act_id(cuenta_id), src, presupuesto, "PAUSED",
                                                        moneda=moneda, nombre=nombre))["id"])
                preparacion.sin_fallar(
                    preparacion.adentro, "adset", nuevo, nombre, conexion_id=conexion_id, cuenta_id=cuenta_id,
                    cuenta=cuenta_nombre, campaign_id=src.get("campaign_id"), origen_id=str(origen_id),
                    origen=origen.get("name"), por="Reglas")
            al_crear(nuevo)
        copia = _a_dict(_con_backoff(lambda: AdSet(nuevo, api=api).api_get(fields=_ADSET_FIELDS)))
        if numero:
            quedo = _numero_de(copia) or _numero_de_copia(api, nuevo, numero, oficial or _pagina_de(origen))
            if not quedo:
                numeros.anotar_pedido(nuevo, numero, oficial or _pagina_de(origen))
                return mala("Facebook no deja comprobar con qué número quedó.")
            if not mismo_numero(quedo, numero):
                return mala("Quedó con otro número de WhatsApp.", esperado=numero, quedo=quedo)
        distinto = _diferencias(src, copia)
        if distinto:
            return mala(f"No quedó igual al original en {', '.join(distinto)}.")

        def llave(a):
            cr = _creativo_de(a)
            nueva = identidad.se_rearma(cr) or (oficial and oficial != identidad.pagina(cr))
            return a.get("name"), "" if nueva else identidad.publicacion(cr)

        def hecho(a):
            """¿Ya está en la copia? Meta puede tardar en decir la publicación: ahí basta el nombre."""
            nombre_ad, post = llave(a)
            return next((x for x in ya if x[0] == nombre_ad and (x[1] == post or not x[1] or not post)), None)
        ya = [llave(a) for a in anuncios(nuevo)]
        if not any(a.get("status") == "ACTIVE" for a in propios):
            return mala("El original no tiene anuncios encendidos.")
        for a, listo in zip(propios, listos):
            if (igual := hecho(a)) is not None:
                ya.remove(igual)
                continue
            # El que tengas apagado dentro del original también queda apagado en la copia.
            _crear_ad_manual(api, _act_id(cuenta_id), a.get("name") or "Anuncio", nuevo, listo,
                             "ACTIVE" if a.get("status") == "ACTIVE" else "PAUSED")
        hechos = anuncios(nuevo)
        if len(hechos) < len(propios):
            return mala(f"Solo quedaron {len(hechos)} de {len(propios)} anuncios.")
        if not puede():
            return {"estado": "tarde", "id": nuevo, "motivo": "Llegaron las 12:00: quedó apagada."}
        encendiendo = True
        _con_backoff(lambda: AdSet(nuevo, api=api).api_update(params={"status": "ACTIVE"}), puede=puede)
        encendiendo = False
    except _Tarde:                          # Facebook nunca la encendió
        return {"estado": "tarde", "id": nuevo, "motivo": "Llegaron las 12:00: quedó apagada."}
    except pixeles.SinRespuesta as e:       # se vuelve a intentar
        return {"estado": "error", "id": nuevo, "motivo": str(e)}
    except (SinNumero, SinIdentidad, parejas.SinPareja, pixeles.SinPixel) as e:
        return {"estado": "mala", "id": nuevo, "motivo": str(e)}
    except Exception as e:
        if encendiendo:                     # pudo quedar encendida sin que lo sepamos
            cambiar_estado(nuevo, "adset", False, conexion_id)
        return {"estado": "limite" if _es_rate_limit(e) else "error", "id": nuevo,
                "motivo": _fmt_fb_error(e) if isinstance(e, FacebookRequestError) else motivo_seguro(e)}
    try:
        orig = next((a for a in db.obtener_anuncios() if str(a.get("adset_id") or "") == str(origen_id)), {})
        for a in hechos:
            activo = a.get("status") == "ACTIVE"
            db.upsert_anuncio(a["id"], a.get("name"), adset_id=nuevo, activo=int(activo),
                              effective_status="ACTIVE" if activo else "PAUSED", conexion_id=conexion_id,
                              cuenta_id=cuenta_id, cuenta_nombre=cuenta_nombre, adset_nombre=nombre,
                              campaign_id=src.get("campaign_id"), campaign_nombre=orig.get("campaign_nombre"),
                              budget_nivel="adset", budget_obj_id=nuevo, whatsapp=numero or None, es_copia=1,
                              cuenta_moneda=moneda, cuenta_pais=orig.get("cuenta_pais"),
                              fecha_creacion=db.a_texto(db.ahora()))
            db.abrir_periodo(a["id"], float(presupuesto))
        db.registrar_bitacora("duplicar", nombre=nombre[:120], obj_id=str(origen_id), nivel="adset",
                              cuenta=cuenta_nombre, valor_nuevo=1, detalle="Copia encendida por la regla 4",
                              usuario="Reglas")
    except Exception as e:                  # en Facebook ya está completa y encendida
        _log(f"Copia {nuevo} lista, pero no se pudo anotar: {type(e).__name__}")
    return {"estado": "lista", "id": nuevo, "motivo": ""}


def _resolver_adset_de_copia(copia: dict, nuevo_ad_id: Optional[str], api) -> Optional[str]:
    try:
        obj = copia.get("ad_object_ids") or {}
        adsets = obj.get("adsets")
        if isinstance(adsets, list) and adsets:
            primero = adsets[0]
            if isinstance(primero, dict):
                return primero.get("copied_id") or primero.get("id")
            return str(primero)
    except Exception:
        pass
    if nuevo_ad_id:
        try:
            ad = Ad(nuevo_ad_id, api=api).api_get(fields=[Ad.Field.adset_id])
            return ad.get(Ad.Field.adset_id)
        except Exception:
            return None
    return None


def _params_campana(c: dict, nombre: str, status: str) -> dict:
    """Lo que se manda para crear la copia de una campaña."""
    cp = {"name": nombre[:390], "objective": c.get("objective"), "status": status,
          "special_ad_categories": c.get("special_ad_categories") or []}
    if c.get("buying_type"):
        cp["buying_type"] = c["buying_type"]
    if c.get("daily_budget") or c.get("lifetime_budget"):
        if c.get("daily_budget"):
            cp["daily_budget"] = c["daily_budget"]
        else:
            cp["lifetime_budget"] = c["lifetime_budget"]
        if c.get("bid_strategy"):
            cp["bid_strategy"] = c["bid_strategy"]
    else:
        # Desde la versión 24, Facebook rechaza (4834011) toda campaña con el presupuesto en
        # los conjuntos si no se le dice si lo comparten. Se copia lo que tenga la original.
        cp["is_adset_budget_sharing_enabled"] = bool(c.get("is_adset_budget_sharing_enabled"))
    return cp


_CAMPAIGN_FIELDS = ["name", "objective", "status", "special_ad_categories", "buying_type",
                    "daily_budget", "lifetime_budget", "bid_strategy",
                    "is_adset_budget_sharing_enabled"]


def revisar_duplicado(nivel: str, obj_id: str, presupuesto: float,
                      conexion_id: Optional[int] = None, cuenta_id: Optional[str] = None,
                      moneda=None, numeros: Optional[dict] = None) -> list:
    """Le pregunta a Facebook si aceptaría la copia, SIN crear nada. Devuelve
    [{"que", "ok", "error"}]. Los conjuntos y anuncios se revisan contra la campaña y el
    conjunto originales, porque los nuevos todavía no existen."""
    api = _api_para_conexion(conexion_id) if SDK_DISPONIBLE else None
    if api is None or not obj_id or not cuenta_id:
        return []
    act, salida = _act_id(cuenta_id), []

    def probar(que, fn):
        try:
            fn()
            salida.append({"que": que, "ok": True, "error": None})
        except FacebookRequestError as e:
            salida.append({"que": que, "ok": False, "error": _fmt_fb_error(e)})
        except Exception as e:
            salida.append({"que": que, "ok": False, "error": str(e)})

    def anuncio(nombre, adset_id, cr, oficial=""):
        if oficial and oficial != identidad.pagina(cr):
            # Meta lo compararía con el conjunto original, que tiene la otra página: daría un error falso.
            salida.append({"que": f"Anuncio {nombre}", "ok": True, "error": None})
            return
        probar(f"Anuncio {nombre}", lambda: _crear_ad_manual(
            api, act, nombre, adset_id, _con_identidad(api, cr, crear=False, oficial=oficial), validar=True))

    def conjunto(src, adset_id, monto):
        try:
            src, numero = _preparar_origen(api, {**src, "id": adset_id}, numeros or {}, conexion_id)
        except (SinNumero, parejas.SinPareja, pixeles.SinPixel) as e:
            salida.append({"que": "Pixel" if isinstance(e, pixeles.SinPixel) else "Número", "ok": False, "error": str(e)})
            return
        probar(f"Conjunto {src.get('name') or adset_id}", lambda: _crear_adset_manual(
            api, act, src, monto, moneda=moneda, nombre=src.get("name"), validar=True))
        for a in _ads_de_adset(api, adset_id):
            anuncio(a["name"], adset_id, a["creativo"], _pagina_oficial(src, numero, conexion_id))

    try:
        if nivel == "ad":
            s = _leer_ad_src(api, obj_id)
            try:
                anuncio(s.get("name") or obj_id, s.get("adset_id"), s.get("creativo") or {},
                        _oficial_del_conjunto(api, s.get("adset_id"), conexion_id))
            except (SinNumero, parejas.SinPareja, pixeles.SinPixel) as e:
                salida.append({"que": "Pixel" if isinstance(e, pixeles.SinPixel) else "Página", "ok": False, "error": str(e)})
        elif nivel == "adset":
            conjunto(_a_dict(AdSet(obj_id, api=api).api_get(fields=_ADSET_FIELDS)), obj_id,
                     presupuesto)
        else:
            c = _a_dict(Campaign(obj_id, api=api).api_get(fields=_CAMPAIGN_FIELDS))
            cp = _params_campana(c, c.get("name") or "Campaña", "PAUSED")
            probar("Campaña", lambda: _con_backoff(lambda: AdAccount(act, api=api).create_campaign(
                params={**cp, "execution_options": list(_SOLO_VALIDAR)})))
            es_cbo = bool(c.get("daily_budget") or c.get("lifetime_budget"))
            for x in Campaign(obj_id, api=api).get_ad_sets(fields=_ADSET_FIELDS + ["id"]):
                src = _a_dict(x)
                conjunto(src, str(src.get("id") or ""), None if es_cbo else presupuesto)
    except FacebookRequestError as e:
        salida.append({"que": "Leer el original", "ok": False, "error": _fmt_fb_error(e)})
    return salida


def _anotar_duplicado(nivel, obj_id, cuenta_nombre, pedidas, res) -> None:
    """Deja en la bitácora qué pasó y, si algo falló, el motivo que dio Facebook: antes solo se
    veía en la ventana y al cerrarla ya no había cómo saberlo."""
    ok = len(res.get("exitosas") or [])
    motivos = [res["error_global"]] if res.get("error_global") else []
    motivos += [x.get("error") for x in res.get("fallidas") or []]
    for x in res.get("exitosas") or []:
        motivos += [f"anuncio sin copiar: {m}" for m in x.get("anuncios_fallidos") or []]
        motivos += x.get("avisos") or []
    motivos = list(dict.fromkeys(str(m) for m in motivos if m))
    texto = f"{ok} de {pedidas} copias creadas"
    numeros = list(dict.fromkeys(n for x in res.get("exitosas") or [] for n in x.get("numeros") or []))
    if numeros:
        texto += ". WhatsApp: " + ", ".join(f"+{n}" for n in numeros)
    if motivos:
        texto += ". Motivo: " + " | ".join(motivos)
        _log(f"⚠ Duplicar {nivel} {obj_id}: {texto}")
    try:
        campo = {"ad": "ad_id", "adset": "adset_id"}.get(nivel, "campaign_id")
        nombre_de = {"ad": "nombre", "adset": "adset_nombre"}.get(nivel, "campaign_nombre")
        orig = next((a for a in db.obtener_anuncios(solo_activos=False)
                     if str(a.get(campo) or "") == str(obj_id)), {})
        db.registrar_bitacora("duplicar", nombre=str(orig.get(nombre_de) or obj_id or "")[:120],
                              obj_id=str(obj_id or ""), nivel=nivel, cuenta=cuenta_nombre,
                              valor_nuevo=ok, detalle=texto[:1500], usuario=config.APP_USER)
    except Exception as e:
        _log(f"No pude anotar el duplicado en la bitácora: {e}")


def duplicar_objeto(nivel: str, obj_id: str, num_copias: int, presupuesto: float,
                    activar: bool = False, conexion_id: Optional[int] = None,
                    cuenta_id: Optional[str] = None, cuenta_nombre: Optional[str] = None,
                    reutilizar_post: bool = True, dry_run: bool = False, moneda=None,
                    numeros: Optional[dict] = None) -> dict:
    """Duplica (`_duplicar`) y anota el resultado en la bitácora. `numeros`: el WhatsApp elegido
    para cada conjunto origen {adset_id: número}; sin él se usa el que tenga el original."""
    fichas = [] if dry_run else preparacion.sin_fallar(
        preparacion.pedir_copias, nivel, obj_id, num_copias, conexion_id, cuenta_id, cuenta_nombre) or []
    try:
        res = _duplicar(nivel, obj_id, num_copias, presupuesto, activar, conexion_id, cuenta_id,
                        cuenta_nombre, reutilizar_post, dry_run, moneda, numeros or {}, fichas)
    except Exception as e:
        preparacion.sin_fallar(preparacion.cerrar, fichas, {"fallidas": [{"error": str(e)}]})
        raise
    preparacion.sin_fallar(preparacion.cerrar, fichas, res)
    if not dry_run:
        _anotar_duplicado(nivel, obj_id, cuenta_nombre, max(1, min(int(num_copias), 10)), res)
    return res


def _duplicar(nivel: str, obj_id: str, num_copias: int, presupuesto: float,
              activar: bool = False, conexion_id: Optional[int] = None,
              cuenta_id: Optional[str] = None, cuenta_nombre: Optional[str] = None,
              reutilizar_post: bool = True, dry_run: bool = False, moneda=None,
              numeros: Optional[dict] = None, fichas=()) -> dict:
    """Duplica de forma MANUAL (sin /copies) según el NIVEL de la vista:
      - 'ad'       → duplica el ANUNCIO con la misma publicación (prueba social).
      - 'adset'    → reconstruye el CONJUNTO + recrea sus anuncios (mismas publicaciones).
      - 'campaign' → reconstruye la CAMPAÑA + sus conjuntos + sus anuncios.
    Todo en la MISMA cuenta publicitaria y PAUSADO. Con activar=True se enciende al final,
    solo si se comprobó que cada conjunto quedó con el número de WhatsApp del original.
    """
    if nivel == "ad":
        return duplicar_anuncio(obj_id, num_copias, presupuesto, activar, conexion_id,
                                cuenta_id, cuenta_nombre, reutilizar_post, dry_run, fichas)

    resultado = {"exitosas": [], "fallidas": [], "error_global": None, "nivel": nivel}
    if not SDK_DISPONIBLE:
        resultado["error_global"] = f"SDK no disponible: {SDK_ERROR_IMPORT}"
        return resultado
    api = _api_para_conexion(conexion_id)
    if api is None:
        resultado["error_global"] = "No hay token para la conexión."
        return resultado
    if not obj_id or not cuenta_id:
        resultado["error_global"] = ("Falta el objeto o la cuenta publicitaria. "
                                     "Pulsa Recargar y reintenta.")
        return resultado

    act = _act_id(cuenta_id)
    num_copias = max(1, min(int(num_copias), 10))
    etiqueta = "conjunto" if nivel == "adset" else "campaña"

    # Conjuntos: las copias se llaman "Nombre [n]" siguiendo la numeración que ya haya.
    base_nombre, siguiente = None, 1
    if nivel == "adset":
        try:
            s0 = _a_dict(AdSet(obj_id, api=api).api_get(fields=["name", "campaign_id"]))
            base_nombre, siguiente = _nombre_base_y_siguiente(api, s0.get("campaign_id"),
                                                              s0.get("name"))
        except Exception as e:
            _log(f"No pude preparar la numeración de las copias: {e}")

    # Datos que la app ya tiene del original (campaña, moneda, país). Se guardan en los
    # anuncios nuevos para que la tabla los muestre bien de inmediato: sin ellos el
    # conjunto salía con su ID en vez del nombre hasta el siguiente "Recargar Facebook".
    campo_orig = "adset_id" if nivel == "adset" else "campaign_id"
    orig = next((a for a in db.obtener_anuncios(solo_activos=False)
                 if str(a.get(campo_orig) or "") == str(obj_id)), {})
    extra_orig = {"cuenta_moneda": orig.get("cuenta_moneda") or moneda,
                  "cuenta_pais": orig.get("cuenta_pais"),
                  "fecha_creacion": db.a_texto(db.ahora())}

    listos: dict = {}

    def preparar(src_adset_id, src, numero):
        if src_adset_id not in listos:
            listos[src_adset_id] = _ads_listos(api, src_adset_id, _pagina_oficial(src, numero, conexion_id))
        return _avisos_de_post(listos[src_adset_id])

    def copiar_anuncios(src_adset_id, nuevo_id, nombre, camp_id, camp_nombre, es_cbo, encendido, numero=""):
        """Recrea los anuncios del origen dentro del conjunto nuevo: (creados, motivos)."""
        creados, fallos = 0, []
        st = "ACTIVE" if encendido else "PAUSED"
        for a in listos[src_adset_id]:
            try:
                nid = _a_dict(_crear_ad_manual(api, act, a["name"], nuevo_id, a["listo"],
                                               st)).get("id")
                creados += 1
                preparacion.sin_fallar(preparacion.adentro, "ad", nid, a["name"], conexion_id=conexion_id,
                                       cuenta_id=cuenta_id, cuenta=cuenta_nombre, campaign_id=camp_id,
                                       adset_id=nuevo_id)
                db.upsert_anuncio(nid, a["name"], adset_id=nuevo_id, activo=1 if encendido else 0,
                                  effective_status=st, conexion_id=conexion_id,
                                  cuenta_id=cuenta_id, cuenta_nombre=cuenta_nombre,
                                  adset_nombre=nombre, campaign_id=camp_id,
                                  campaign_nombre=camp_nombre,
                                  budget_nivel="campaign" if es_cbo else "adset",
                                  budget_obj_id=camp_id if es_cbo else nuevo_id,
                                  whatsapp=numero or None, es_copia=1, **extra_orig)
                db.abrir_periodo(nid, float(presupuesto))
            except FacebookRequestError as e:
                fallos.append(_fmt_fb_error(e))
        return creados, fallos

    for i in range(1, num_copias + 1):
        try:
            if nivel == "adset":
                src, numero = _preparar_origen(api, _origenes(api, nivel, obj_id)[0], numeros or {}, conexion_id)
                nombre_conj = (f"{base_nombre} [{siguiente + i - 1}]" if base_nombre
                               else f"{src.get('name') or 'Conjunto'} — copia {i}")[:390]
                posts_nuevos = [] if dry_run else preparar(obj_id, src, numero)
                # Siempre en pausa: se enciende después de comprobar el número.
                nuevo_adset = _crear_adset_manual(
                    api, act, src, presupuesto, "PAUSED", dry_run=dry_run,
                    moneda=moneda, nombre=nombre_conj)
                if dry_run:
                    resultado["exitosas"].append({"nivel": "adset", "dry_run": nuevo_adset,
                                                  "anuncios_a_recrear": len(_ads_de_adset(api, obj_id))})
                    continue
                nuevo_adset_id = _a_dict(nuevo_adset).get("id")
                if not nuevo_adset_id:
                    raise RuntimeError("No se pudo crear el conjunto nuevo.")
                db.anotar_origen(nuevo_adset_id, obj_id, "Duplicar")
                preparacion.sin_fallar(preparacion.creada, fichas, i, nuevo_adset_id, nombre_conj)
                comprobado = _comprobar_copia(api, nuevo_adset_id, numero, src)
                avisos = [] if comprobado else [SIN_COMPROBAR.format(numero)]
                encendido = bool(activar and comprobado)
                if encendido:
                    motivo = _encender(AdSet, nuevo_adset_id, api)
                    if motivo:
                        encendido, avisos = False, [motivo]
                camp_id = src.get("campaign_id")
                creados, fallos_ad = copiar_anuncios(
                    obj_id, nuevo_adset_id, nombre_conj, camp_id, orig.get("campaign_nombre"),
                    _campaign_es_cbo(api, camp_id), encendido, numero if comprobado else "")
                resultado["exitosas"].append({"id": nuevo_adset_id, "nivel": "adset",
                                              "anuncios_creados": creados,
                                              "anuncios_fallidos": fallos_ad, "avisos": avisos + posts_nuevos,
                                              "encendida": encendido,
                                              "numeros": [numero] if numero else []})
                _log(f"Conjunto duplicado (manual): {nuevo_adset_id} · {creados} anuncios.")
            else:  # campaign
                c = _a_dict(Campaign(obj_id, api=api).api_get(fields=_CAMPAIGN_FIELDS))
                cp = _params_campana(c, f"{c.get('name') or 'Campaña'} — copia {i}", "PAUSED")
                es_cbo = bool(c.get("daily_budget") or c.get("lifetime_budget"))
                # Los números se leen ANTES: si falta uno, no se alcanza a crear la campaña.
                fuentes = [_preparar_origen(api, x, numeros or {}, conexion_id)
                           for x in _origenes(api, nivel, obj_id)]
                if dry_run:
                    resultado["exitosas"].append({"nivel": "campaign", "dry_run": cp})
                    continue
                posts_nuevos = [m for x, n in fuentes for m in preparar(str(x.get("id") or ""), x, n)]
                nueva_camp = _con_backoff(lambda: AdAccount(act, api=api).create_campaign(params=cp))
                nueva_camp_id = _a_dict(nueva_camp).get("id")
                if not nueva_camp_id:
                    raise RuntimeError("No se pudo crear la campaña nueva.")
                preparacion.sin_fallar(preparacion.creada, fichas, i, nueva_camp_id, cp["name"])
                nuevos, avisos, fallos_ad = [], [], []
                for asrc, numero in fuentes:
                    nombre_as = f"{asrc.get('name') or 'Conjunto'} — copia"[:390]
                    nuevo_as_id = _a_dict(_crear_adset_manual(
                        api, act, {**asrc, "campaign_id": nueva_camp_id},
                        None if es_cbo else presupuesto, "PAUSED",
                        moneda=moneda, nombre=nombre_as)).get("id")
                    if not nuevo_as_id:
                        avisos.append(f"Facebook no creó el conjunto «{nombre_as}».")
                        continue
                    preparacion.sin_fallar(
                        preparacion.adentro, "adset", nuevo_as_id, nombre_as, conexion_id=conexion_id,
                        cuenta_id=cuenta_id, cuenta=cuenta_nombre, campaign_id=nueva_camp_id,
                        origen_id=str(asrc.get("id") or "") or None, origen=asrc.get("name"))
                    comprobado = _comprobar_copia(api, nuevo_as_id, numero, asrc)
                    if not comprobado:
                        avisos.append(SIN_COMPROBAR.format(numero))
                    nuevos.append((str(asrc.get("id") or ""), nuevo_as_id, nombre_as,
                                   numero if comprobado else ""))
                # Todavía no hay anuncios: encender aquí no gasta nada.
                encendido = bool(activar and nuevos and not avisos)
                if encendido:
                    pendientes = [(AdSet, x[1]) for x in nuevos] + [(Campaign, nueva_camp_id)]
                    for clase, ident in pendientes:
                        motivo = _encender(clase, ident, api)
                        if motivo:
                            encendido, avisos = False, avisos + [motivo]
                            break
                for src_id, nuevo_as_id, nombre_as, numero in nuevos:
                    fallos_ad += copiar_anuncios(src_id, nuevo_as_id, nombre_as, nueva_camp_id,
                                                 cp["name"], es_cbo, encendido, numero)[1]
                resultado["exitosas"].append({
                    "id": nueva_camp_id, "nivel": "campaign", "conjuntos_creados": len(nuevos),
                    "anuncios_fallidos": fallos_ad, "avisos": list(dict.fromkeys(avisos + posts_nuevos)),
                    "encendida": encendido,
                    "numeros": list(dict.fromkeys(n for _, n in fuentes if n))})
                _log(f"Campaña duplicada (manual): {nueva_camp_id} · {len(nuevos)} conjuntos.")
        except (SinNumero, NumeroDistinto, SinIdentidad, parejas.SinPareja, pixeles.SinPixel) as e:
            # Sin número o con otro: repetirlo daría lo mismo. No se crean más copias.
            resultado["error_global"] = str(e) + (
                " La campaña nueva también quedó en pausa."
                if nivel == "campaign" and isinstance(e, NumeroDistinto) else "")
            break
        except FacebookRequestError as e:
            resultado["fallidas"].append({"nombre": f"{etiqueta} {i}", "error": _fmt_fb_error(e)})
            if _es_rate_limit(e):       # seguir intentando solo alarga el freno
                resultado["limite"] = True
                break
        except Exception as e:
            resultado["fallidas"].append({"nombre": f"{etiqueta} {i}", "error": str(e)})
    return resultado


# --------------------------------------------------------------------------- #
#  Polling en segundo plano
# --------------------------------------------------------------------------- #
def _revisar_cambios_presupuesto() -> None:
    """Detecta cambios de daily_budget y cierra/abre período."""
    anuncios = db.obtener_anuncios(solo_activos=True)
    apis = {}
    cache_budget = {}
    cambios = 0
    for anuncio in anuncios:
        adset_id = anuncio.get("adset_id")
        if not adset_id:
            continue
        cid = anuncio.get("conexion_id")
        if cid not in apis:
            apis[cid] = _api_para_conexion(cid)
        api = apis[cid]
        if api is None:
            continue
        clave = (cid, adset_id)
        if clave in cache_budget:
            actual = cache_budget[clave]
        else:
            actual = _leer_daily_budget_adset(adset_id, api, anuncio.get("cuenta_moneda"))
            cache_budget[clave] = actual
        if actual is None:
            continue
        abierto = db.periodo_abierto(anuncio["ad_id"])
        if abierto is None:
            db.abrir_periodo(anuncio["ad_id"], actual)
            continue
        if abs(float(abierto["presupuesto"]) - float(actual)) > 0.01:
            db.cambiar_periodo(anuncio["ad_id"], actual)
            cambios += 1
            _log(f"Cambio en '{anuncio['nombre']}': "
                 f"{abierto['presupuesto']:.2f} → {actual:.2f}. Nuevo período.")
    if cambios:
        _log(f"Polling: {cambios} cambio(s) de presupuesto aplicados.")


# Cadencia de actualización automática (hora de Bogotá vía db.ahora()):
#   Día  (06:00–23:00): cada 30 minutos.
#   Noche(23:00–06:00): cada 60 minutos (menos presión sobre la API mientras duermes).
INTERVALO_DIA_SEG = int(os.getenv("FB_INTERVAL_DIA", str(30 * 60)))
INTERVALO_NOCHE_SEG = int(os.getenv("FB_INTERVAL_NOCHE", str(60 * 60)))
HORA_INICIO_NOCHE = 23   # 11 PM
HORA_FIN_NOCHE = 6       # 6 AM


def _intervalo_polling() -> int:
    """Segundos hasta la próxima actualización según la hora local."""
    h = db.ahora().hour
    de_noche = h >= HORA_INICIO_NOCHE or h < HORA_FIN_NOCHE
    return INTERVALO_NOCHE_SEG if de_noche else INTERVALO_DIA_SEG


def _loop_polling() -> None:
    _set_estado(polling_activo=True)
    try:
        cargar_todo()
    except Exception as e:
        _log(f"Fallo en carga inicial: {e}")
    # El intervalo se recalcula en cada vuelta para respetar el horario día/noche.
    # Nota: la sincronización de ventas (Sheets/Supabase) va en su PROPIO hilo
    # rápido (_loop_ventas), no aquí, para que las ventas se actualicen seguido
    # sin esperar a la carga pesada de Facebook.
    while not _POLLING_STOP.wait(_intervalo_polling()):
        try:
            # cargar_todo ya trae el presupuesto en el mismo llamado y detecta los
            # cambios ahí, así que ya NO llamamos _revisar_cambios_presupuesto
            # (que hacía un llamado extra por cada conjunto y disparaba el límite).
            cargar_todo(abrir_periodos=True)
            _set_estado(ultimo_polling=db.ahora())
        except Exception as e:
            _set_estado(ultimo_error=str(e))
            _log(f"Error en polling: {e}\n{traceback.format_exc(limit=1)}")


_VENTAS_SYNC_LOCK = threading.Lock()
_VENTAS_SYNC_RUNNING = False


def _sincronizar_fuentes_ventas() -> int:
    """Auto-sincroniza Google Sheets y Supabase (si están configurados).
    Devuelve cuántas ventas nuevas insertó y actualiza marcas de tiempo.
    Guard: solo una sincronización a la vez (evita solapar manual + periódica)."""
    global _VENTAS_SYNC_RUNNING
    with _VENTAS_SYNC_LOCK:
        if _VENTAS_SYNC_RUNNING:
            return 0
        _VENTAS_SYNC_RUNNING = True
    try:
        return _sincronizar_fuentes_ventas_impl()
    finally:
        with _VENTAS_SYNC_LOCK:
            _VENTAS_SYNC_RUNNING = False


def sync_ventas_en_curso() -> bool:
    with _VENTAS_SYNC_LOCK:
        return _VENTAS_SYNC_RUNNING


def sincronizar_ventas_async() -> bool:
    """Lanza la sincronización de ventas en segundo plano (NO bloquea la UI).
    Devuelve True si la inició, False si ya había una en curso."""
    if sync_ventas_en_curso():
        return False
    threading.Thread(target=_sincronizar_fuentes_ventas,
                     name="ventas-sync-manual", daemon=True).start()
    return True


def fuentes_ventas_configuradas() -> dict:
    """{fuente: módulo} de las fuentes que se leen solas. `fuente` = su nombre en `ventas`."""
    import gsheets
    import supabase_source
    fuentes = {}
    if gsheets.get_url():
        fuentes[gsheets.HOJA] = gsheets
    if config.supabase_configurado():
        fuentes[supabase_source.HOJA] = supabase_source
    if config.flujochat_configurado():
        import flujochat_source
        fuentes[flujochat_source.HOJA] = flujochat_source
    return fuentes


def _sincronizar_fuentes_ventas_impl() -> int:
    total, bien = 0, []
    for fuente, modulo in fuentes_ventas_configuradas().items():
        try:
            n = modulo.sincronizar().get("insertadas") or 0
            total += n
            if n:
                _log(f"{fuente}: {n} venta(s) nueva(s).")
        except Exception as e:
            _log(f"{fuente}: falló la lectura de ventas ({type(e).__name__}).")
        # Estas funciones no lanzan error si falla la descarga: se mira lo que anotaron.
        motivo = db.lectura_ventas(fuente)["motivo"]
        bien.append(not motivo)
        if motivo:
            _log(f"{fuente}: ventas SIN actualizar: {motivo}.")
    # "Ventas: hace X" solo avanza si se leyeron bien TODAS las fuentes (antes avanzaba
    # aunque fallaran); y "hubo cambio" solo si entraron ventas nuevas (para que la vista
    # se refresque sola).
    try:
        if bien and all(bien):
            db.set_config("ultima_sync_ventas", db.a_texto(db.ahora()))
        if total:
            db.set_config("ventas_cambio", db.a_texto(db.ahora()))
    except Exception:
        pass
    return total


# --- Hilo dedicado y rápido para las ventas (Sheets / Supabase) ------------ #
# Cada pocos minutos revisa el Sheet, independiente de la carga de Facebook.
VENTAS_INTERVAL_DIA = int(os.getenv("FB_VENTAS_INTERVAL", "120"))    # 2 min de día
VENTAS_INTERVAL_NOCHE = int(os.getenv("FB_VENTAS_INTERVAL_NOCHE", "600"))  # 10 min de noche
_VENTAS_THREAD = None
_VENTAS_STOP = threading.Event()


def _intervalo_ventas() -> int:
    h = db.ahora().hour
    de_noche = h >= HORA_INICIO_NOCHE or h < HORA_FIN_NOCHE
    return VENTAS_INTERVAL_NOCHE if de_noche else VENTAS_INTERVAL_DIA


def _loop_ventas() -> None:
    # Primera revisión enseguida al arrancar (para que las ventas aparezcan pronto).
    while True:
        try:
            _sincronizar_fuentes_ventas()
        except Exception as e:
            _log(f"Sync de ventas: {e}")
        try:
            # Reintenta los cambios de presupuesto que quedaron en cola por el límite
            # de Facebook. Así un cambio nunca se pierde: se aplica en cuanto se libera.
            procesar_pendientes_presupuesto()
        except Exception as e:
            _log(f"Reintento de presupuestos pendientes: {e}")
        if _VENTAS_STOP.wait(_intervalo_ventas()):
            break


def iniciar_polling() -> None:
    global _POLLING_THREAD, _VENTAS_THREAD
    if not (_POLLING_THREAD and _POLLING_THREAD.is_alive()):
        _POLLING_STOP.clear()
        _POLLING_THREAD = threading.Thread(target=_loop_polling, name="fb-polling", daemon=True)
        _POLLING_THREAD.start()
        _log("Hilo de polling de Facebook iniciado.")
    if not (_VENTAS_THREAD and _VENTAS_THREAD.is_alive()):
        _VENTAS_STOP.clear()
        _VENTAS_THREAD = threading.Thread(target=_loop_ventas, name="ventas-sync", daemon=True)
        _VENTAS_THREAD.start()
        _log("Hilo de sincronización de ventas iniciado.")


def detener_polling() -> None:
    _POLLING_STOP.set()
    _VENTAS_STOP.set()


def sincronizar_ventas_ahora() -> int:
    """Fuerza una sincronización de ventas (Sheets/Supabase) en primer plano.
    Devuelve cuántas ventas nuevas insertó."""
    return _sincronizar_fuentes_ventas()


def estado_hilos() -> dict:
    """Estado de los hilos de segundo plano (para el diagnóstico en la UI)."""
    return {
        "fb_vivo": bool(_POLLING_THREAD and _POLLING_THREAD.is_alive()),
        "ventas_vivo": bool(_VENTAS_THREAD and _VENTAS_THREAD.is_alive()),
    }


# --------------------------------------------------------------------------- #
#  Utilidades
# --------------------------------------------------------------------------- #
def _fmt_fb_error(e) -> str:
    try:
        msg = e.api_error_message() or ""
        code = e.api_error_code()
        sub = e.api_error_subcode()
        # Mensaje HUMANO de Facebook (error_user_title/msg): explica la causa real,
        # mucho más útil que el genérico "Invalid parameter".
        user_title = user_msg = ""
        try:
            body = e.body() if callable(getattr(e, "body", None)) else getattr(e, "_body", None)
            err = (body or {}).get("error", {}) if isinstance(body, dict) else {}
            user_title = (err.get("error_user_title") or "").strip()
            user_msg = (err.get("error_user_msg") or "").strip()
        except Exception:
            pass
        humano = " — ".join([p for p in (user_title, user_msg) if p])
        base = humano or msg
        extra = f"(code {code}" + (f"/{sub}" if sub else "") + ")"
        return " ".join([p for p in [base, extra] if p]).strip() or str(e)
    except Exception:
        return str(e)
