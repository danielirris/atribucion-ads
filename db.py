"""
db.py
Todas las funciones de acceso a SQLite.

Se abre una conexión nueva por operación (con check_same_thread=False y un
lock global) para que sea seguro escribir desde varios hilos:
el hilo de Streamlit, el hilo de polling de Facebook y el hilo del watchdog.

Todos los timestamps se guardan como texto ISO 8601 con fecha + hora completa
(YYYY-MM-DDTHH:MM:SS) para soportar análisis de varios días.
"""
import json
import re
import sqlite3
import threading
from datetime import datetime, timedelta
from typing import Optional

import config

# Lock global para serializar escrituras entre hilos.
_LOCK = threading.Lock()

# Formato canónico de timestamp usado en toda la app.
FMT = "%Y-%m-%dT%H:%M:%S"


def ahora() -> datetime:
    """Timestamp actual en la zona horaria de la operación (Bogotá por defecto).

    Se devuelve *naive* (sin tzinfo) porque toda la app compara datetimes naive,
    pero anclado a la hora local de config.APP_TZ para que "hoy" empiece a la
    medianoche de Bogotá y no a la del reloj del servidor (que suele ser UTC).
    """
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(config.APP_TZ)).replace(microsecond=0, tzinfo=None)
    except Exception:
        return datetime.now().replace(microsecond=0)


def a_texto(dt: datetime) -> str:
    """Convierte un datetime a texto ISO para guardar en la DB."""
    return dt.strftime(FMT)


def a_fecha(texto: Optional[str]) -> Optional[datetime]:
    """Convierte texto de la DB a datetime. Tolera None y microsegundos."""
    if not texto:
        return None
    txt = str(texto).strip()
    for fmt in (FMT, "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%d %H:%M:%S.%f"):
        try:
            return datetime.strptime(txt, fmt)
        except ValueError:
            continue
    return None


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(config.DB_PATH, check_same_thread=False, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


# --------------------------------------------------------------------------- #
#  Inicialización del esquema
# --------------------------------------------------------------------------- #
def init_db() -> None:
    """Crea las tablas si no existen. Idempotente."""
    with _LOCK, _conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS conexiones (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                alias       TEXT,
                app_id      TEXT,
                app_secret  TEXT,
                token       TEXT NOT NULL,
                activo      INTEGER DEFAULT 1,
                ultimo_error TEXT,
                creado      TEXT
            );

            CREATE TABLE IF NOT EXISTS anuncios (
                ad_id                TEXT PRIMARY KEY,
                nombre               TEXT,
                adset_id             TEXT,
                activo               INTEGER DEFAULT 1,
                conexion_id          INTEGER,
                cuenta_id            TEXT,
                cuenta_nombre        TEXT,
                ultima_actualizacion TEXT
            );

            CREATE TABLE IF NOT EXISTS periodos (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                ad_id             TEXT NOT NULL,
                presupuesto       REAL NOT NULL,
                hora_inicio       TEXT NOT NULL,
                hora_fin          TEXT,
                duracion_minutos  REAL
            );

            CREATE TABLE IF NOT EXISTS ventas (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                ad_id         TEXT NOT NULL,
                valor_venta   REAL NOT NULL,
                hora_venta    TEXT NOT NULL,
                periodo_id    INTEGER,
                hoja_origen   TEXT,
                ext_id        TEXT,
                producto      TEXT
            );

            CREATE TABLE IF NOT EXISTS config_kv (
                clave TEXT PRIMARY KEY,
                valor TEXT
            );

            CREATE TABLE IF NOT EXISTS bitacora (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                accion TEXT NOT NULL,        -- 'presupuesto' | 'estado' | 'duplicar' | ...
                nivel TEXT,                  -- ad | adset | campaign
                obj_id TEXT,
                nombre TEXT,
                cuenta TEXT,
                valor_anterior REAL,
                valor_nuevo REAL,
                detalle TEXT,                -- texto o JSON con contexto (ROAS, gasto...)
                usuario TEXT
            );

            -- Avisos de las reglas (ver reglas.py) y qué pasó después con cada conjunto.
            CREATE TABLE IF NOT EXISTS reglas_avisos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                creado TEXT NOT NULL,
                adset_id TEXT NOT NULL,
                nombre TEXT,
                cuenta TEXT,
                cuenta_id TEXT,
                ad_ids TEXT NOT NULL,        -- JSON: sus anuncios activos al avisar
                regla TEXT NOT NULL,         -- id de la regla (su nombre va en `datos`)
                tipo TEXT NOT NULL,          -- apagaria | dudoso
                dudas TEXT,                  -- por qué no es seguro (solo 'dudoso')
                datos TEXT NOT NULL,         -- JSON: cifras con las que se decidió (USD)
                tasa REAL NOT NULL,          -- USD por 1 unidad de la moneda de la cuenta
                gasto_dia REAL NOT NULL,     -- gasto de ESE día hasta el aviso (moneda de la cuenta)
                conv_dia REAL NOT NULL DEFAULT 0,           -- y sus conversaciones
                estado TEXT NOT NULL DEFAULT 'siguiendo',   -- siguiendo | cerrado | incompleto
                gasto_despues REAL, conv_despues REAL,
                ventas_despues INTEGER, ingresos_despues REAL,
                ventas_fiables INTEGER NOT NULL DEFAULT 0,  -- 1: se puede saber si ganó o perdió
                seguido_hasta TEXT, apagado_en TEXT
            );
            -- Desde cuándo está encendido cada conjunto (para la espera antes de juzgarlo).
            CREATE TABLE IF NOT EXISTS reglas_conjuntos (
                adset_id TEXT PRIMARY KEY,
                activo INTEGER NOT NULL,
                activo_desde TEXT            -- NULL: ya estaba encendido la primera vez
            );
            -- Lo que proponen y hacen las reglas para crecer (ver crecer.py).
            CREATE TABLE IF NOT EXISTS crecer_acciones (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                creado TEXT NOT NULL,
                estado TEXT NOT NULL,        -- pendiente | haciendo | hecho | error | descartado | vencido
                adset_id TEXT NOT NULL,
                nombre TEXT, cuenta TEXT, cuenta_id TEXT, conexion_id INTEGER,
                objeto TEXT NOT NULL,        -- donde vive el presupuesto: conjunto o campaña
                nivel TEXT NOT NULL,         -- adset | campaign
                moneda TEXT NOT NULL,
                tasa REAL NOT NULL,          -- USD por 1 unidad de la moneda de la cuenta
                regla TEXT NOT NULL,
                ventas INTEGER NOT NULL,     -- nuevas desde el último cambio
                subir INTEGER NOT NULL,      -- %
                tope REAL NOT NULL,          -- US$ al día
                copias INTEGER NOT NULL, encender INTEGER NOT NULL,
                datos TEXT NOT NULL,         -- JSON: cifras con las que se decidió (USD)
                antes REAL, despues REAL,    -- presupuesto, en la moneda de la cuenta
                copias_ids TEXT, resultado TEXT, hecho_en TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_avisos_adset ON reglas_avisos(adset_id, estado);
            -- Reglas de cada hora (ver horarias.py). Montos en US$.
            CREATE TABLE IF NOT EXISTS hr_corridas (
                hora TEXT PRIMARY KEY,       -- la hora en punto que le tocaba
                inicio TEXT, fin TEXT,
                estado TEXT NOT NULL,        -- corriendo | ok | errores | fallo | cortada | perdida
                proceso TEXT, simulacion INTEGER, tarde INTEGER, resumen TEXT
            );
            CREATE TABLE IF NOT EXISTS hr_acciones (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                hora TEXT NOT NULL, creado TEXT NOT NULL, dia TEXT NOT NULL,
                simulacion INTEGER NOT NULL,
                regla TEXT NOT NULL,         -- 1 | 2 | 3 | 4 | 4B | '' (lo cambió una persona)
                accion TEXT NOT NULL,        -- apagar | rescatar | subir | bajar | a_mano
                adset_id TEXT NOT NULL, nombre TEXT, cuenta TEXT, cuenta_id TEXT,
                conexion_id INTEGER, producto TEXT, numero TEXT,
                gasto REAL, conv REAL, ventas INTEGER, ingresos REAL,
                antes REAL, despues REAL, motivo TEXT,
                estado TEXT NOT NULL,        -- haciendo | ok | error
                detalle TEXT, revisada INTEGER NOT NULL DEFAULT 0,
                UNIQUE (hora, adset_id, accion, simulacion)
            );
            CREATE INDEX IF NOT EXISTS idx_hr_dia ON hr_acciones(dia);
            CREATE TABLE IF NOT EXISTS hr_copias (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                dia TEXT NOT NULL, simulacion INTEGER NOT NULL, origen TEXT NOT NULL,
                n INTEGER NOT NULL, nombre TEXT NOT NULL, adset_id TEXT,
                estado TEXT NOT NULL,        -- pendiente | lista | mala | error | cancelada | vencida
                detalle TEXT, hora TEXT NOT NULL,
                UNIQUE (dia, origen, n, simulacion)
            );
            CREATE TABLE IF NOT EXISTS hr_avisos (
                clave TEXT PRIMARY KEY, texto TEXT NOT NULL, creado TEXT NOT NULL, enviado TEXT
            );
            -- Lo que Meta prepara, revisa o rechazó, y las copias pedidas (preparacion.py)
            CREATE TABLE IF NOT EXISTS preparacion (
                id TEXT PRIMARY KEY,             -- el de Meta, o 'pend:…' mientras no lo da
                nivel TEXT NOT NULL, nombre TEXT, estado TEXT NOT NULL, motivo TEXT, fallo TEXT,
                origen_id TEXT, origen TEXT, conexion_id INTEGER, cuenta_id TEXT, cuenta TEXT,
                campaign_id TEXT, adset_id TEXT, por TEXT,
                creado TEXT NOT NULL, visto TEXT, listo TEXT
            );
            -- Reglas por conjunto (automaticas.py). Dinero en la moneda de la cuenta.
            CREATE TABLE IF NOT EXISTS auto_reglas (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                orden INTEGER NOT NULL, activa INTEGER NOT NULL DEFAULT 0,
                datos TEXT NOT NULL, creado TEXT NOT NULL, cambiado TEXT
            );
            CREATE TABLE IF NOT EXISTS auto_corridas (
                turno TEXT PRIMARY KEY, inicio TEXT, fin TEXT, estado TEXT NOT NULL, resumen TEXT
            );
            CREATE TABLE IF NOT EXISTS auto_acciones (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL, dia TEXT NOT NULL,
                regla_id INTEGER, regla TEXT NOT NULL,
                tipo TEXT NOT NULL,          -- apagar | encender | bajar | subir | duplicar
                adset_id TEXT NOT NULL, nombre TEXT, campana TEXT, cuenta TEXT, cuenta_id TEXT, moneda TEXT,
                objeto TEXT NOT NULL,        -- donde vive el presupuesto: conjunto o campaña
                familia TEXT NOT NULL,       -- el anuncio original del que salieron las copias
                antes REAL, despues REAL, copias INTEGER,
                valores TEXT NOT NULL,       -- JSON: las cifras con las que se decidió
                que TEXT, estado TEXT NOT NULL,      -- simulada | frenada
                detalle TEXT,
                real_presupuesto REAL, real_activo INTEGER   -- cómo estaba de verdad en Facebook
            );
            CREATE INDEX IF NOT EXISTS idx_auto_dia ON auto_acciones(dia);
            -- La ganancia de hoy en la revisión anterior, para saber si sube o baja.
            CREATE TABLE IF NOT EXISTS auto_ganancia (
                adset_id TEXT PRIMARY KEY, dia TEXT NOT NULL, ts TEXT NOT NULL, ganancia REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS conjuntos_origen (
                adset_id TEXT PRIMARY KEY, origen TEXT NOT NULL, creado TEXT NOT NULL, por TEXT
            );

            -- A qué WhatsApp llega cada conjunto y de dónde se supo (numeros.py)
            CREATE TABLE IF NOT EXISTS wa_conjuntos (
                adset_id TEXT PRIMARY KEY, numero TEXT, fuente TEXT, motivo TEXT, alerta TEXT,
                hechos TEXT NOT NULL DEFAULT '{}', cuando TEXT
            );

            -- Cuántas solicitudes se le hicieron a Facebook cada día, por tipo (ver facebook_api._Api).
            CREATE TABLE IF NOT EXISTS solicitudes_fb (
                dia TEXT NOT NULL, tipo TEXT NOT NULL,
                n INTEGER NOT NULL DEFAULT 0,        -- hechas
                frenos INTEGER NOT NULL DEFAULT 0,   -- las que Facebook rechazó por ir muy rápido
                uso_max INTEGER NOT NULL DEFAULT 0,  -- el % de uso más alto que dijo Facebook
                PRIMARY KEY (dia, tipo)
            );

            CREATE INDEX IF NOT EXISTS idx_periodos_ad   ON periodos(ad_id);
            CREATE INDEX IF NOT EXISTS idx_ventas_ad     ON ventas(ad_id);
            CREATE INDEX IF NOT EXISTS idx_ventas_periodo ON ventas(periodo_id);
            CREATE INDEX IF NOT EXISTS idx_bitacora_ts   ON bitacora(ts);
            """
        )
        conn.commit()

    # Migración defensiva: agrega columnas nuevas si la DB viene de versión previa.
    _asegurar_columna("anuncios", "adset_id", "TEXT")
    _asegurar_columna("anuncios", "fecha_creacion", "TEXT")
    _asegurar_columna("anuncios", "effective_status", "TEXT")
    _asegurar_columna("anuncios", "conexion_id", "INTEGER")
    _asegurar_columna("anuncios", "cuenta_id", "TEXT")
    _asegurar_columna("anuncios", "cuenta_nombre", "TEXT")
    _asegurar_columna("anuncios", "cuenta_pais", "TEXT")
    _asegurar_columna("anuncios", "cuenta_moneda", "TEXT")
    _asegurar_columna("anuncios", "campaign_id", "TEXT")
    _asegurar_columna("anuncios", "campaign_nombre", "TEXT")
    _asegurar_columna("anuncios", "adset_nombre", "TEXT")
    _asegurar_columna("anuncios", "budget_nivel", "TEXT")
    _asegurar_columna("anuncios", "budget_obj_id", "TEXT")
    # WhatsApp del conjunto (solo dígitos; "no" = no manda a WhatsApp; vacío = no se pudo leer)
    # y si el conjunto es copia de otro (1), según Facebook o porque se copió desde aquí.
    _asegurar_columna("anuncios", "whatsapp", "TEXT")
    _asegurar_columna("anuncios", "es_copia", "INTEGER")
    _asegurar_columna("ventas", "ext_id", "TEXT")
    # El perfil de FlujoChat (Ajustes → Meta) que mandó esta conexión.
    _asegurar_columna("conexiones", "perfil_id", "TEXT")
    _asegurar_columna("ventas", "producto", "TEXT")
    _asegurar_columna("ventas", "pais", "TEXT")
    # Moneda de CADA venta (VES, PEN, COP, CLP…). Permite convertir a USD con la tasa
    # correcta por venta (no una sola tasa para todas).
    _asegurar_columna("ventas", "moneda", "TEXT")
    _preparar_ventas()
    # Gasto acumulado (lifetime) de Facebook al momento en que se abrió el período.
    # Sirve para calcular el gasto REAL desde el cambio: gasto_actual - gasto_snapshot.
    _asegurar_columna("periodos", "gasto_snapshot", "REAL")


def _asegurar_columna(tabla: str, columna: str, tipo: str) -> None:
    with _LOCK, _conn() as conn:
        cols = [r["name"] for r in conn.execute(f"PRAGMA table_info({tabla})")]
        if columna not in cols:
            conn.execute(f"ALTER TABLE {tabla} ADD COLUMN {columna} {tipo}")
            conn.commit()


# --------------------------------------------------------------------------- #
#  ANUNCIOS
# --------------------------------------------------------------------------- #
def upsert_anuncio(ad_id: str, nombre: str, adset_id: Optional[str] = None,
                   activo: int = 1, fecha_creacion: Optional[str] = None,
                   effective_status: Optional[str] = None,
                   conexion_id: Optional[int] = None, cuenta_id: Optional[str] = None,
                   cuenta_nombre: Optional[str] = None, cuenta_pais: Optional[str] = None,
                   campaign_id: Optional[str] = None, campaign_nombre: Optional[str] = None,
                   adset_nombre: Optional[str] = None, cuenta_moneda: Optional[str] = None,
                   budget_nivel: Optional[str] = None, budget_obj_id: Optional[str] = None,
                   whatsapp: Optional[str] = None, es_copia: Optional[int] = None) -> None:
    """Inserta o actualiza un anuncio."""
    with _LOCK, _conn() as conn:
        conn.execute(
            """
            INSERT INTO anuncios
                (ad_id, nombre, adset_id, activo, fecha_creacion, effective_status,
                 conexion_id, cuenta_id, cuenta_nombre, cuenta_pais, cuenta_moneda,
                 campaign_id, campaign_nombre, adset_nombre, budget_nivel, budget_obj_id,
                 whatsapp, es_copia, ultima_actualizacion)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(ad_id) DO UPDATE SET
                nombre               = excluded.nombre,
                adset_id             = COALESCE(excluded.adset_id, anuncios.adset_id),
                activo               = excluded.activo,
                fecha_creacion       = COALESCE(excluded.fecha_creacion, anuncios.fecha_creacion),
                effective_status     = excluded.effective_status,
                conexion_id          = COALESCE(excluded.conexion_id, anuncios.conexion_id),
                cuenta_id            = COALESCE(excluded.cuenta_id, anuncios.cuenta_id),
                cuenta_nombre        = COALESCE(excluded.cuenta_nombre, anuncios.cuenta_nombre),
                cuenta_pais          = excluded.cuenta_pais,
                cuenta_moneda        = COALESCE(excluded.cuenta_moneda, anuncios.cuenta_moneda),
                campaign_id          = COALESCE(excluded.campaign_id, anuncios.campaign_id),
                campaign_nombre      = COALESCE(excluded.campaign_nombre, anuncios.campaign_nombre),
                adset_nombre         = COALESCE(excluded.adset_nombre, anuncios.adset_nombre),
                budget_nivel         = COALESCE(excluded.budget_nivel, anuncios.budget_nivel),
                budget_obj_id        = COALESCE(excluded.budget_obj_id, anuncios.budget_obj_id),
                whatsapp             = COALESCE(excluded.whatsapp, anuncios.whatsapp),
                es_copia             = COALESCE(excluded.es_copia, anuncios.es_copia),
                ultima_actualizacion = excluded.ultima_actualizacion
            """,
            (str(ad_id), nombre, adset_id, activo, fecha_creacion, effective_status,
             conexion_id, cuenta_id, cuenta_nombre, cuenta_pais, cuenta_moneda,
             campaign_id, campaign_nombre, adset_nombre, budget_nivel, budget_obj_id, whatsapp, es_copia,
             a_texto(ahora())),
        )
        conn.commit()


# --------------------------------------------------------------------------- #
#  CONEXIONES (multi-Business / multi-token)
# --------------------------------------------------------------------------- #
def agregar_conexion(alias: str, token: str, app_id: Optional[str] = None,
                     app_secret: Optional[str] = None) -> int:
    with _LOCK, _conn() as conn:
        cur = conn.execute(
            """INSERT INTO conexiones (alias, app_id, app_secret, token, activo, creado)
               VALUES (?, ?, ?, ?, 1, ?)""",
            (alias, app_id, app_secret, token, a_texto(ahora())),
        )
        conn.commit()
        return cur.lastrowid


def conexion_de_perfil(perfil: str, conexion_id: Optional[int] = None) -> Optional[dict]:
    """La conexión de un perfil de FlujoChat: por su número o, si se creó desde allá, por el perfil."""
    with _conn() as conn:
        r = conn.execute("SELECT * FROM conexiones WHERE id = ? OR perfil_id = ? ORDER BY id = ? DESC",
                         (conexion_id, perfil, conexion_id)).fetchone()
        return dict(r) if r else None


def obtener_conexiones(solo_activas: bool = False) -> list:
    with _conn() as conn:
        q = "SELECT * FROM conexiones"
        if solo_activas:
            q += " WHERE activo = 1"
        q += " ORDER BY id"
        return [dict(r) for r in conn.execute(q)]


def obtener_conexion(conexion_id: int) -> Optional[dict]:
    with _conn() as conn:
        r = conn.execute("SELECT * FROM conexiones WHERE id = ?", (conexion_id,)).fetchone()
        return dict(r) if r else None


def actualizar_conexion(conexion_id: int, **campos) -> None:
    if not campos:
        return
    cols = ", ".join(f"{k} = ?" for k in campos)
    with _LOCK, _conn() as conn:
        conn.execute(f"UPDATE conexiones SET {cols} WHERE id = ?",
                     (*campos.values(), conexion_id))
        conn.commit()


def eliminar_conexion(conexion_id: int) -> None:
    with _LOCK, _conn() as conn:
        conn.execute("DELETE FROM conexiones WHERE id = ?", (conexion_id,))
        conn.commit()


def marcar_inactivos(ids_activos: list, cuentas_sin_leer=(), conexiones_sin_leer=()) -> None:
    """Marca como inactivos los anuncios que ya no están en la lista. No toca los de cuentas
    o conexiones que no se pudieron leer: no se sabe si siguen activos."""
    if ids_activos is None:
        return
    condiciones, valores = [], []
    for columna, omitir in (("ad_id", [str(i) for i in ids_activos]),
                            ("COALESCE(cuenta_id, '')", [str(c) for c in cuentas_sin_leer]),
                            ("COALESCE(conexion_id, 0)", list(conexiones_sin_leer))):
        if omitir:
            condiciones.append(f"{columna} NOT IN ({','.join('?' for _ in omitir)})")
            valores += omitir
    with _LOCK, _conn() as conn:
        # Sin borrar el estado seguían saliendo encendidos después de eliminarlos en Facebook.
        conn.execute("UPDATE anuncios SET activo = 0, effective_status = ''"
                     + (f" WHERE {' AND '.join(condiciones)}" if condiciones else ""), valores)
        conn.commit()


def set_estado_ads(ad_ids: list, activar: bool) -> None:
    """Marca varios anuncios como ACTIVE/PAUSED localmente (tras cambiarlos en FB)."""
    if not ad_ids:
        return
    estado = "ACTIVE" if activar else "PAUSED"
    activo = 1 if activar else 0
    with _LOCK, _conn() as conn:
        ph = ",".join("?" for _ in ad_ids)
        conn.execute(
            f"UPDATE anuncios SET activo = ?, effective_status = ? WHERE ad_id IN ({ph})",
            [activo, estado, *[str(a) for a in ad_ids]])
        conn.commit()


def marcar_eliminado(nivel: str, obj_id: str) -> None:
    """Se eliminó en Facebook: sus anuncios quedan apagados. Sus cifras se conservan."""
    columna = {"campaign": "campaign_id", "adset": "adset_id"}.get(nivel, "ad_id")
    with _LOCK, _conn() as conn:
        conn.execute(f"UPDATE anuncios SET activo = 0, effective_status = '' WHERE {columna} = ?",
                     (str(obj_id),))
        conn.commit()


def set_estados(estados: dict) -> None:
    """Guarda cómo quedó cada anuncio {ad_id: estado}. «OTRO» = archivado o en revisión."""
    with _LOCK, _conn() as conn:
        conn.executemany(
            "UPDATE anuncios SET activo = ?, effective_status = ? WHERE ad_id = ?",
            [(1 if e == "ACTIVE" else 0, "" if e == "OTRO" else e, str(i))
             for i, e in estados.items()])
        conn.commit()


def obtener_anuncios(solo_activos: bool = False) -> list:
    """`whatsapp` es el número que encontró numeros.py ("" si ninguno); `wa_crudo`, lo que dijo la lista
    de Facebook. `wa_fuente`, `wa_motivo` y `wa_alerta` explican de dónde salió."""
    with _conn() as conn:
        q = ("SELECT a.*, a.whatsapp AS wa_crudo, w.adset_id AS wa_visto, w.numero AS wa_numero, "
             "w.fuente AS wa_fuente, w.motivo AS wa_motivo, w.alerta AS wa_alerta "
             "FROM anuncios a LEFT JOIN wa_conjuntos w ON w.adset_id = a.adset_id")
        if solo_activos:
            q += " WHERE a.activo = 1"
        q += " ORDER BY a.nombre"
        salida = [dict(r) for r in conn.execute(q)]
    for a in salida:
        if a.pop("wa_visto"):
            a["whatsapp"] = a["wa_numero"] or None
        a.pop("wa_numero")
    return salida


def obtener_anuncio(ad_id: str) -> Optional[dict]:
    with _conn() as conn:
        r = conn.execute("SELECT * FROM anuncios WHERE ad_id = ?", (str(ad_id),)).fetchone()
        return dict(r) if r else None


# --------------------------------------------------------------------------- #
#  PERIODOS
# --------------------------------------------------------------------------- #
def periodo_abierto(ad_id: str) -> Optional[dict]:
    """Devuelve el período activo (hora_fin IS NULL) más reciente de un anuncio."""
    with _conn() as conn:
        r = conn.execute(
            """
            SELECT * FROM periodos
            WHERE ad_id = ? AND hora_fin IS NULL
            ORDER BY hora_inicio DESC, id DESC LIMIT 1
            """,
            (str(ad_id),),
        ).fetchone()
        return dict(r) if r else None


def abrir_periodo(ad_id: str, presupuesto: float,
                  hora_inicio: Optional[datetime] = None) -> int:
    """Abre un período nuevo (hora_fin = NULL). Devuelve el id del período."""
    hi = hora_inicio or ahora()
    with _LOCK, _conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO periodos (ad_id, presupuesto, hora_inicio, hora_fin, duracion_minutos)
            VALUES (?, ?, ?, NULL, NULL)
            """,
            (str(ad_id), float(presupuesto), a_texto(hi)),
        )
        conn.commit()
        return cur.lastrowid


def cerrar_periodo(ad_id: str, hora_fin: Optional[datetime] = None) -> Optional[int]:
    """
    Cierra el período abierto de un anuncio: guarda hora_fin y calcula
    duracion_minutos. Devuelve el id cerrado o None si no había período abierto.
    """
    hf = hora_fin or ahora()
    abierto = periodo_abierto(ad_id)
    if not abierto:
        return None
    inicio = a_fecha(abierto["hora_inicio"]) or hf
    duracion = max(0.0, (hf - inicio).total_seconds() / 60.0)
    with _LOCK, _conn() as conn:
        conn.execute(
            "UPDATE periodos SET hora_fin = ?, duracion_minutos = ? WHERE id = ?",
            (a_texto(hf), round(duracion, 4), abierto["id"]),
        )
        conn.commit()
    return abierto["id"]


def cambiar_periodo(ad_id: str, presupuesto_nuevo: float,
                    hora: Optional[datetime] = None) -> int:
    """
    Lógica central de cambio de presupuesto:
      1. Cierra el período anterior (si existe) a la hora indicada.
      2. Abre un período nuevo con el presupuesto nuevo a la misma hora.
    Devuelve el id del período nuevo.
    """
    h = hora or ahora()
    cerrar_periodo(ad_id, h)
    return abrir_periodo(ad_id, presupuesto_nuevo, h)


def asegurar_periodo_inicial(ad_id: str, presupuesto: float,
                             hora_inicio: Optional[datetime] = None) -> dict:
    """
    Garantiza que un anuncio tenga un período abierto. Si no lo tiene, abre uno
    anclado a `hora_inicio` (la fecha de creación del anuncio), NO a "ahora", para
    que un anuncio nunca modificado no aparezca como "modificado hoy".

    Además CORRIGE los períodos que quedaron mal: si el anuncio tiene un solo
    período (nunca hubo un cambio real de presupuesto) y `hora_inicio` es anterior
    a lo guardado, lo retrocede a esa fecha. Nunca lo adelanta ni toca historiales
    con cambios reales (varios períodos).
    """
    periodos = obtener_periodos(ad_id)
    if not periodos:
        abrir_periodo(ad_id, presupuesto, hora_inicio)
        return periodo_abierto(ad_id)
    if (hora_inicio and len(periodos) == 1 and periodos[0]["hora_fin"] is None
            and a_texto(hora_inicio) < str(periodos[0]["hora_inicio"])):
        with _LOCK, _conn() as conn:
            conn.execute("UPDATE periodos SET hora_inicio = ? WHERE id = ?",
                         (a_texto(hora_inicio), periodos[0]["id"]))
            conn.commit()
    return periodo_abierto(ad_id)


def set_periodo_snapshot(periodo_id: int, gasto_lifetime: float) -> None:
    """Guarda el gasto acumulado (lifetime) de FB al abrir un período (para el gasto
    real desde el cambio: gasto_actual - snapshot)."""
    with _LOCK, _conn() as conn:
        conn.execute("UPDATE periodos SET gasto_snapshot = ? WHERE id = ?",
                     (float(gasto_lifetime), int(periodo_id)))
        conn.commit()


def completar_snapshot(periodo_id: int, gasto_lifetime: float) -> None:
    """Como set_periodo_snapshot, pero nunca reemplaza el que ya se guardó."""
    with _LOCK, _conn() as conn:
        conn.execute("UPDATE periodos SET gasto_snapshot = ? WHERE id = ? AND gasto_snapshot IS NULL",
                     (float(gasto_lifetime), int(periodo_id)))
        conn.commit()


def periodos_abiertos() -> dict:
    """{ad_id: {id, hora_inicio, gasto_snapshot, n}} del período abierto de cada anuncio;
    `n` = cuántos períodos lleva (1 = nunca se le ha cambiado el presupuesto)."""
    with _conn() as conn:
        n = dict(conn.execute("SELECT ad_id, COUNT(*) FROM periodos GROUP BY ad_id").fetchall())
        return {r["ad_id"]: {**dict(r), "n": n[r["ad_id"]]} for r in conn.execute(
            """SELECT ad_id, id, hora_inicio, gasto_snapshot FROM periodos
               WHERE hora_fin IS NULL ORDER BY hora_inicio, id""")}


def _preparar_ventas() -> None:
    """Un comprobante de FlujoChat es UNA fila, aunque dos procesos lo lean a la vez (al desplegar
    conviven el viejo y el nuevo). Y `ventas_que_cuentan` es lo único que suman las pantallas: con
    FlujoChat conectado, sus comprobantes y las ventas de Supabase (las de antes de FlujoChat), que
    se le mandan para que su Resumen sume lo mismo (flujochat_source.otras_ventas)."""
    solo = " WHERE hoja_origen IN ('FlujoChat','Supabase')" if config.flujochat_configurado() else ""
    vista = f"CREATE VIEW ventas_que_cuentan AS SELECT * FROM ventas{solo}"
    with _LOCK, _conn() as conn:
        conn.execute("""DELETE FROM ventas WHERE hoja_origen = 'FlujoChat' AND ext_id IS NOT NULL
                        AND id NOT IN (SELECT MIN(id) FROM ventas WHERE hoja_origen = 'FlujoChat'
                                       GROUP BY ext_id)""")
        conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS uq_ventas_flujochat ON ventas(ext_id)
                        WHERE hoja_origen = 'FlujoChat' AND ext_id IS NOT NULL""")
        ya = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'ventas_que_cuentan'").fetchone()
        if not ya or ya["sql"] != vista:
            conn.execute("DROP VIEW IF EXISTS ventas_que_cuentan")
            conn.execute(vista)
        conn.commit()


def _tabla_ventas(fuente: Optional[str]) -> str:
    """Con una fuente elegida a mano, esa; con «todas», las que cuentan."""
    return "ventas" if _fuente_cond(fuente)[0] else "ventas_que_cuentan"


def ventas_de_supabase() -> list:
    """[{ad_id, dia, moneda, num, total}] de las ventas de Supabase, por anuncio y día."""
    with _conn() as conn:
        return [dict(r) for r in conn.execute(
            """SELECT TRIM(COALESCE(ad_id,'')) AS ad_id, substr(hora_venta,1,10) AS dia,
                      COALESCE(NULLIF(TRIM(moneda),''),'?') AS moneda, COUNT(*) AS num,
                      COALESCE(SUM(valor_venta),0) AS total
               FROM ventas_que_cuentan WHERE hoja_origen = 'Supabase' GROUP BY 1, 2, 3 ORDER BY 2, 1""")]


def ventas_que_no_suman(desde: Optional[datetime] = None, hasta: Optional[datetime] = None) -> dict:
    """{fuente: {num, por_moneda}} de lo guardado que las pantallas no suman."""
    cond, args = ["id NOT IN (SELECT id FROM ventas_que_cuentan)"], []
    if desde is not None:
        cond.append("hora_venta >= ?"); args.append(a_texto(desde))
    if hasta is not None:
        cond.append("hora_venta < ?"); args.append(a_texto(hasta))
    out = {}
    with _conn() as conn:
        for r in conn.execute(
                f"""SELECT COALESCE(hoja_origen,'—') AS f, COALESCE(NULLIF(TRIM(moneda),''),'?') AS mon,
                           COUNT(*) AS num, COALESCE(SUM(valor_venta),0) AS total
                    FROM ventas WHERE {' AND '.join(cond)} GROUP BY f, mon""", args):
            x = out.setdefault(r["f"], {"num": 0, "por_moneda": {}})
            x["num"] += r["num"]
            x["por_moneda"][r["mon"]] = float(r["total"])
    return out


def ventas_desde_cambio(fuente: Optional[str] = "todas") -> dict:
    """{ad_id: {num, por_moneda}} de las ventas de cada anuncio desde que empezó su período
    abierto."""
    fsql, fargs = _fuente_cond(fuente)
    res = {}
    with _conn() as conn:
        for r in conn.execute(
                f"""SELECT v.ad_id, COALESCE(NULLIF(TRIM(v.moneda),''),'?') AS mon, COUNT(*) AS num,
                           COALESCE(SUM(v.valor_venta),0) AS total
                    FROM {_tabla_ventas(fuente)} v JOIN (SELECT ad_id, MAX(hora_inicio) AS h FROM periodos
                                        WHERE hora_fin IS NULL GROUP BY ad_id) p ON p.ad_id = v.ad_id
                    WHERE v.hora_venta >= p.h{' AND ' + fsql if fsql else ''}
                    GROUP BY v.ad_id, mon""", fargs):
            x = res.setdefault(r["ad_id"], {"num": 0, "por_moneda": {}})
            x["num"] += r["num"]
            x["por_moneda"][r["mon"]] = float(r["total"])
    return res


def snapshots_periodo_abierto(ad_ids: list) -> dict:
    """{ad_id: gasto_snapshot} del período ABIERTO de cada anuncio (NULL si no tiene)."""
    if not ad_ids:
        return {}
    ph = ",".join("?" for _ in ad_ids)
    with _conn() as conn:
        rows = conn.execute(
            f"""SELECT ad_id, gasto_snapshot FROM periodos
                WHERE hora_fin IS NULL AND ad_id IN ({ph})""",
            [str(a) for a in ad_ids])
        return {r["ad_id"]: r["gasto_snapshot"] for r in rows}


def obtener_periodos(ad_id: str) -> list:
    with _conn() as conn:
        return [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM periodos WHERE ad_id = ? ORDER BY hora_inicio ASC, id ASC",
                (str(ad_id),),
            )
        ]


def periodo_para_hora(ad_id: str, hora: datetime) -> Optional[dict]:
    """
    Encuentra el período de presupuesto activo para un anuncio en una hora dada.
    Un período cubre [hora_inicio, hora_fin]; si hora_fin es NULL cubre hasta hoy.
    Se elige el período cuyo hora_inicio sea el mayor <= hora.
    """
    h = a_texto(hora)
    with _conn() as conn:
        r = conn.execute(
            """
            SELECT * FROM periodos
            WHERE ad_id = ?
              AND hora_inicio <= ?
              AND (hora_fin IS NULL OR hora_fin >= ?)
            ORDER BY hora_inicio DESC, id DESC
            LIMIT 1
            """,
            (str(ad_id), h, h),
        ).fetchone()
        return dict(r) if r else None


# --------------------------------------------------------------------------- #
#  VENTAS
# --------------------------------------------------------------------------- #
def insertar_venta(ad_id: str, valor_venta: float, hora_venta: datetime,
                   periodo_id: Optional[int], hoja_origen: str,
                   ext_id: Optional[str] = None, producto: Optional[str] = None,
                   pais: Optional[str] = None, moneda: Optional[str] = None) -> int:
    with _LOCK, _conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO ventas
                (ad_id, valor_venta, hora_venta, periodo_id, hoja_origen, ext_id,
                 producto, pais, moneda)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT DO NOTHING
            """,
            (str(ad_id), float(valor_venta), a_texto(hora_venta), periodo_id,
             hoja_origen, ext_id, producto, pais, moneda),
        )
        conn.commit()
        return cur.lastrowid


def ventas_por_pais(cutoff: Optional[datetime] = None,
                    hasta: Optional[datetime] = None) -> dict:
    """Ingresos y # de ventas por país (solo ventas que traen país)."""
    cond = ["pais IS NOT NULL", "pais <> ''"]
    args = []
    if cutoff is not None:
        cond.append("hora_venta >= ?"); args.append(a_texto(cutoff))
    if hasta is not None:
        cond.append("hora_venta < ?"); args.append(a_texto(hasta))
    where = " WHERE " + " AND ".join(cond)
    with _conn() as conn:
        rows = conn.execute(
            f"""SELECT pais, COALESCE(NULLIF(TRIM(moneda),''),'?') AS mon,
                       COUNT(*) AS num, COALESCE(SUM(valor_venta),0) AS total
                FROM ventas_que_cuentan{where} GROUP BY pais, mon""", args)
        out = {}
        for r in rows:
            d = out.setdefault(r["pais"], {"num": 0, "ingreso_nat": 0.0, "por_moneda": {}})
            d["num"] += r["num"]
            d["ingreso_nat"] += float(r["total"])
            d["por_moneda"][r["mon"]] = d["por_moneda"].get(r["mon"], 0.0) + float(r["total"])
        return out


def ext_ids_de_fuente(hoja_origen: str) -> set:
    """Todos los ext_id ya importados de una fuente (para dedup en memoria, rápido)."""
    with _conn() as conn:
        return {r["ext_id"] for r in conn.execute(
            "SELECT ext_id FROM ventas WHERE hoja_origen = ? AND ext_id IS NOT NULL",
            (hoja_origen,))}


def insertar_ventas_bulk(filas: list) -> int:
    """
    Inserta muchas ventas de una vez. filas = lista de tuplas
    (ad_id, valor, hora_texto, periodo_id, hoja_origen, ext_id, producto, pais).
    """
    if not filas:
        return 0
    # Acepta tuplas de 8 (sin moneda) o 9 (con moneda). Se rellena a 9.
    norm = [tuple(f) + (None,) * (9 - len(f)) if len(f) < 9 else tuple(f) for f in filas]
    with _LOCK, _conn() as conn:
        conn.executemany(
            """INSERT INTO ventas
               (ad_id, valor_venta, hora_venta, periodo_id, hoja_origen, ext_id,
                producto, pais, moneda)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""", norm)
        conn.commit()
        return len(filas)


def venta_existe(hoja_origen: str, ext_id: str) -> bool:
    """True si ya se importó una venta con ese ext_id desde esa fuente (dedup)."""
    if not ext_id:
        return False
    with _conn() as conn:
        r = conn.execute(
            "SELECT 1 FROM ventas WHERE hoja_origen = ? AND ext_id = ? LIMIT 1",
            (hoja_origen, str(ext_id)),
        ).fetchone()
        return r is not None


# --------------------------------------------------------------------------- #
#  Configuración clave-valor (mapeos de Supabase/Excel, etc.)
# --------------------------------------------------------------------------- #
def get_config(clave: str, defecto: Optional[str] = None) -> Optional[str]:
    with _conn() as conn:
        r = conn.execute("SELECT valor FROM config_kv WHERE clave = ?", (clave,)).fetchone()
        return r["valor"] if r else defecto


def set_config(clave: str, valor: str) -> None:
    with _LOCK, _conn() as conn:
        conn.execute(
            """INSERT INTO config_kv (clave, valor) VALUES (?, ?)
               ON CONFLICT(clave) DO UPDATE SET valor = excluded.valor""",
            (clave, valor),
        )
        conn.commit()


def ventas_detalle(desde: datetime, hasta: datetime, fuente: Optional[str] = "todas") -> list:
    """Ventas una por una en [desde, hasta), para las reglas. `fuente` como en
    ventas_agg_por_ad."""
    fsql, fargs = _fuente_cond(fuente)
    with _conn() as conn:
        rows = conn.execute(
            f"""SELECT TRIM(COALESCE(ad_id,'')) AS ad_id, valor_venta AS valor, hora_venta AS hora,
                       COALESCE(NULLIF(TRIM(moneda),''),'?') AS moneda,
                       TRIM(COALESCE(producto,'')) AS producto, TRIM(COALESCE(pais,'')) AS pais,
                       COALESCE(hoja_origen,'') AS fuente
                FROM ventas WHERE hora_venta >= ? AND hora_venta < ?{' AND ' + fsql if fsql else ''}""",
            [a_texto(desde), a_texto(hasta), *fargs])
        return [dict(r) for r in rows]


def ultimo_cambio_presupuesto(ad_ids: list) -> Optional[str]:
    """Hora del último cambio de presupuesto (desde el 2.º período de cada anuncio; el 1.º
    solo dice cuándo lo vio la app)."""
    with _conn() as conn:
        rows = conn.execute(
            f"""SELECT MAX(hora_inicio) AS h FROM periodos
                WHERE ad_id IN ({','.join('?' * len(ad_ids))})
                GROUP BY ad_id HAVING COUNT(*) > 1""", list(ad_ids)).fetchall()
        return max((r["h"] for r in rows if r["h"]), default=None)


def ultimo_encendido(obj_ids: list) -> Optional[str]:
    """Hora en que alguien encendió, desde la app, alguno de estos conjuntos o campañas."""
    with _conn() as conn:
        return conn.execute(
            f"""SELECT MAX(ts) AS h FROM bitacora WHERE accion = 'estado' AND valor_nuevo = 1
                AND obj_id IN ({','.join('?' * len(obj_ids))})""", list(obj_ids)).fetchone()["h"]


def apagados_a_mano() -> dict:
    """{id del objeto: [horas]} de lo que una persona apagó desde la app."""
    horas = {}
    with _conn() as conn:
        for r in conn.execute("""SELECT obj_id, ts FROM bitacora WHERE accion = 'estado'
                                 AND valor_nuevo = 0 AND COALESCE(usuario, '') <> 'Reglas'"""):
            horas.setdefault(r["obj_id"], []).append(r["ts"])
    return horas


# --- Reglas: avisos y estado de los conjuntos -------------------------------- #
def avisos_reglas(estado: Optional[str] = None, desde: Optional[datetime] = None) -> list:
    cond, args = ["1=1"], []
    if estado:
        cond.append("estado = ?"); args.append(estado)
    if desde:
        cond.append("creado >= ?"); args.append(a_texto(desde))
    with _conn() as conn:
        return [dict(r) for r in conn.execute(
            f"SELECT * FROM reglas_avisos WHERE {' AND '.join(cond)} ORDER BY creado DESC, id DESC",
            args)]


def crear_aviso_regla(campos: dict) -> int:
    with _LOCK, _conn() as conn:
        cur = conn.execute(
            f"INSERT INTO reglas_avisos ({', '.join(campos)}) VALUES ({', '.join('?' * len(campos))})",
            list(campos.values()))
        conn.commit()
        return cur.lastrowid


def actualizar_aviso_regla(aviso_id: int, campos: dict) -> None:
    with _LOCK, _conn() as conn:
        conn.execute(f"UPDATE reglas_avisos SET {', '.join(f'{c} = ?' for c in campos)} WHERE id = ?",
                     [*campos.values(), aviso_id])
        conn.commit()


# --- Reglas de cada hora (horarias.py) --------------------------------------- #
def filas(sql: str, args=()) -> list:
    with _conn() as conn:
        return [dict(r) for r in conn.execute(sql, list(args))]


def ejecutar(sql: str, args=()) -> tuple:
    """(filas cambiadas, id de la fila creada)."""
    with _LOCK, _conn() as conn:
        cur = conn.execute(sql, list(args))
        conn.commit()
        return cur.rowcount, cur.lastrowid


def anotar_origen(adset_id, origen, por: str) -> None:
    """De qué conjunto salió una copia creada desde aquí."""
    ejecutar("INSERT OR IGNORE INTO conjuntos_origen VALUES (?, ?, ?, ?)",
             [str(adset_id), str(origen), a_texto(ahora()), por])


def anotar_origenes(origenes: dict) -> None:
    """Lo mismo para las copias hechas en Facebook: {conjunto: de cuál salió}. Solo escribe las nuevas."""
    ya = {r["adset_id"] for r in filas("SELECT adset_id FROM conjuntos_origen")} if origenes else set()
    for adset_id, origen in origenes.items():
        if adset_id not in ya:
            anotar_origen(adset_id, origen, "Facebook")


# --- Reglas para crecer (crecer.py) ------------------------------------------ #
def acciones_crecer(estado: Optional[str] = None) -> list:
    with _conn() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM crecer_acciones" + (" WHERE estado = ?" if estado else "")
            + " ORDER BY id DESC", [estado] if estado else [])]


def accion_crecer(accion_id: int) -> Optional[dict]:
    with _conn() as conn:
        r = conn.execute("SELECT * FROM crecer_acciones WHERE id = ?", (int(accion_id),)).fetchone()
        return dict(r) if r else None


def crear_accion_crecer(campos: dict) -> int:
    with _LOCK, _conn() as conn:
        cur = conn.execute(
            f"INSERT INTO crecer_acciones ({', '.join(campos)}) VALUES ({', '.join('?' * len(campos))})",
            list(campos.values()))
        conn.commit()
        return cur.lastrowid


def actualizar_accion_crecer(accion_id: int, campos: dict) -> None:
    with _LOCK, _conn() as conn:
        conn.execute(f"UPDATE crecer_acciones SET {', '.join(f'{c} = ?' for c in campos)} WHERE id = ?",
                     [*campos.values(), int(accion_id)])
        conn.commit()


def reclamar_accion_crecer(accion_id: int) -> bool:
    """Pasa de 'pendiente' a 'haciendo'. False si otro ya la tomó: así no se hace dos veces."""
    with _LOCK, _conn() as conn:
        cur = conn.execute("UPDATE crecer_acciones SET estado = 'haciendo' "
                           "WHERE id = ? AND estado = 'pendiente'", (int(accion_id),))
        conn.commit()
        return cur.rowcount == 1


def registrar_conjuntos_activos(activos: set, todos: set) -> dict:
    """Anota qué conjuntos están encendidos y devuelve {adset_id: desde cuándo (o None)}.
    Detecta los que se encendieron entre dos revisiones, aunque fuera desde Meta."""
    ahora_txt = a_texto(ahora())
    with _LOCK, _conn() as conn:
        previos = {r["adset_id"]: dict(r) for r in conn.execute("SELECT * FROM reglas_conjuntos")}
        for c in todos:
            p, activo = previos.get(c), int(c in activos)
            if p is None:
                # Primera vez de todas: no se sabe desde cuándo. Después: es uno nuevo.
                desde = ahora_txt if (previos and activo) else None
            else:
                desde = ahora_txt if (activo and not p["activo"]) else p["activo_desde"]
            conn.execute("INSERT OR REPLACE INTO reglas_conjuntos VALUES (?, ?, ?)", (c, activo, desde))
        conn.commit()
        return {r["adset_id"]: r["activo_desde"]
                for r in conn.execute("SELECT adset_id, activo_desde FROM reglas_conjuntos")}


# --- ¿Las ventas están al día? ---------------------------------------------- #
# Por cada fuente se guarda la última lectura CORRECTA, aparte del último intento. Así un
# fallo no se confunde con "no hubo ventas": de eso dependen las reglas de apagado.
def marcar_lectura_ventas(fuente: str, ok: bool, motivo: str = "", **extra) -> None:
    previo = lectura_ventas(fuente)
    ahora_txt = a_texto(ahora())
    datos = {"ultimo_ok": ahora_txt if ok else previo["ultimo_ok"], "ultimo_intento": ahora_txt,
             "motivo": "" if ok else (motivo or "no se pudo leer"),
             "extra": extra if ok else previo["extra"]}
    set_config(f"lectura_ventas_{fuente}", json.dumps(datos, ensure_ascii=False))


def lectura_ventas(fuente: str) -> dict:
    """{"ultimo_ok", "ultimo_intento"} (texto o None), "motivo" del fallo y "extra"."""
    try:
        d = json.loads(get_config(f"lectura_ventas_{fuente}") or "{}")
    except ValueError:
        d = {}
    return {"ultimo_ok": d.get("ultimo_ok"), "ultimo_intento": d.get("ultimo_intento"),
            "motivo": d.get("motivo") or "", "extra": d.get("extra") or {}}


def motivo_lectura(error) -> str:
    """Motivo corto de un fallo al leer ventas. NUNCA copia el texto original: los errores
    de red traen la dirección completa del Sheet o de la base de datos."""
    txt = str(error or "")
    cod = re.search(r"HTTP (\d{3})", txt)
    if "acceso" in txt.lower():
        return "la app no tiene acceso a ese archivo"
    if "extraer el ID" in txt:
        return "la dirección del Sheet no es válida"
    return f"respondió con el error HTTP {cod.group(1)}" if cod else "no respondió o no se pudo leer"


def resumen_ventas_periodo(periodo_id: int) -> dict:
    """Devuelve {num_ventas, ingreso_total} de un período."""
    with _conn() as conn:
        r = conn.execute(
            """
            SELECT COUNT(*) AS num, COALESCE(SUM(valor_venta), 0) AS total
            FROM ventas_que_cuentan WHERE periodo_id = ?
            """,
            (periodo_id,),
        ).fetchone()
        return {"num_ventas": r["num"], "ingreso_total": r["total"]}


def _fuente_cond(fuente: Optional[str]):
    """Condición SQL para filtrar ventas por fuente. Devuelve (sql, args)."""
    f = (fuente or "todas").lower()
    if f == "excel":
        return "hoja_origen NOT IN ('GoogleSheets','Supabase','FlujoChat','Manual')", []
    if f in ("gsheets", "googlesheets"):
        return "hoja_origen = ?", ["GoogleSheets"]
    if f == "supabase":
        return "hoja_origen = ?", ["Supabase"]
    if f == "flujochat":
        return "hoja_origen = ?", ["FlujoChat"]
    return "", []


def ventas_agg_por_ad(cutoff: Optional[datetime] = None,
                      hasta: Optional[datetime] = None,
                      fuente: Optional[str] = "todas") -> dict:
    """
    Agrega ventas por anuncio: {ad_id: {"num_ventas": n, "ingreso_total": x}}.
    `cutoff` = fecha inicial (hora_venta >= cutoff); `hasta` = fecha final (< hasta).
    `fuente` limita a una fuente: 'excel' | 'gsheets' | 'supabase' | 'todas'.
    """
    cond, args = [], []
    if cutoff is not None:
        cond.append("hora_venta >= ?")
        args.append(a_texto(cutoff))
    if hasta is not None:
        cond.append("hora_venta < ?")
        args.append(a_texto(hasta))
    fsql, fargs = _fuente_cond(fuente)
    if fsql:
        cond.append(fsql)
        args += fargs
    where = (" WHERE " + " AND ".join(cond)) if cond else ""
    with _conn() as conn:
        rows = conn.execute(
            f"""SELECT ad_id, COALESCE(NULLIF(TRIM(moneda),''),'?') AS mon,
                       COUNT(*) AS num, COALESCE(SUM(valor_venta),0) AS total
                FROM {_tabla_ventas(fuente)}{where} GROUP BY ad_id, mon""", args)
        out = {}
        for r in rows:
            d = out.setdefault(r["ad_id"], {"num_ventas": 0, "ingreso_total": 0.0,
                                            "por_moneda": {}})
            d["num_ventas"] += r["num"]
            d["ingreso_total"] += float(r["total"])
            d["por_moneda"][r["mon"]] = d["por_moneda"].get(r["mon"], 0.0) + float(r["total"])
        return out


def borrar_ventas(hoja_origen: str) -> int:
    """Borra todas las ventas de una fuente (ej. 'GoogleSheets'). Devuelve cuántas borró."""
    with _LOCK, _conn() as conn:
        cur = conn.execute("DELETE FROM ventas WHERE hoja_origen = ?", (hoja_origen,))
        conn.commit()
        return cur.rowcount


def borrar_venta_ext(hoja_origen: str, ext_id: str) -> int:
    """Quita una venta de una fuente por su id (por ejemplo, un comprobante que dejó de valer)."""
    with _LOCK, _conn() as conn:
        cur = conn.execute("DELETE FROM ventas WHERE hoja_origen = ? AND ext_id = ?",
                           (hoja_origen, ext_id))
        conn.commit()
        return cur.rowcount


def ventas_por_ext(hoja_origen: str) -> dict:
    """{ext_id: (ad_id, valor_venta, moneda, hora_venta)} de lo ya importado de una fuente."""
    with _conn() as conn:
        return {r["ext_id"]: (r["ad_id"], r["valor_venta"], r["moneda"], r["hora_venta"])
                for r in conn.execute(
                    "SELECT ext_id, ad_id, valor_venta, moneda, hora_venta FROM ventas "
                    "WHERE hoja_origen = ? AND ext_id IS NOT NULL", (hoja_origen,))}


_EXCEL_COND = "hoja_origen NOT IN ('GoogleSheets','Supabase','FlujoChat','Manual')"


def deduplicar_ventas_excel() -> int:
    """
    Elimina ventas de Excel DUPLICADAS (idénticas en ad_id, valor, hora, producto y
    país), dejando una sola de cada grupo. Arregla los duplicados que dejaron los
    imports antiguos (que reinsertaban todo al re-subir el archivo). Devuelve cuántas
    filas borró. No toca Google Sheets / Supabase / ventas manuales.
    """
    with _LOCK, _conn() as conn:
        cur = conn.execute(
            f"""DELETE FROM ventas
                WHERE {_EXCEL_COND}
                  AND id NOT IN (
                    SELECT MIN(id) FROM ventas
                    WHERE {_EXCEL_COND}
                    GROUP BY ad_id, valor_venta, hora_venta,
                             COALESCE(producto,''), COALESCE(pais,''))""")
        conn.commit()
        return cur.rowcount


def borrar_ventas_excel() -> int:
    """Borra TODAS las ventas provenientes de Excel (para re-importar limpio)."""
    with _LOCK, _conn() as conn:
        cur = conn.execute(f"DELETE FROM ventas WHERE {_EXCEL_COND}")
        conn.commit()
        return cur.rowcount


def deduplicar_ventas_todas() -> int:
    """Quita ventas duplicadas (idénticas en ad_id, valor, hora, producto y país) de
    TODAS las fuentes, dejando una de cada grupo. Devuelve cuántas borró."""
    with _LOCK, _conn() as conn:
        cur = conn.execute(
            """DELETE FROM ventas WHERE id NOT IN (
                 SELECT MIN(id) FROM ventas
                 GROUP BY ad_id, valor_venta, hora_venta,
                          COALESCE(producto,''), COALESCE(pais,''))""")
        conn.commit()
        return cur.rowcount


def deduplicar_ventas_entre_fuentes() -> int:
    """Dedup FUERTE: colapsa ventas iguales en (ad_id, valor, hora) aunque vengan de
    fuentes distintas o con producto/país distinto. Sirve cuando la MISMA venta se
    importó desde dos lados (p. ej. un Excel subido y un Google Sheet en vivo).
    Solo actúa sobre ventas CON ad_id (las sin ad_id no se tocan aquí). Devuelve
    cuántas filas borró."""
    with _LOCK, _conn() as conn:
        cur = conn.execute(
            """DELETE FROM ventas
               WHERE ad_id IS NOT NULL AND TRIM(ad_id) <> ''
                 AND id NOT IN (
                   SELECT MIN(id) FROM ventas
                   WHERE ad_id IS NOT NULL AND TRIM(ad_id) <> ''
                   GROUP BY ad_id, valor_venta, hora_venta)""")
        conn.commit()
        return cur.rowcount


def borrar_ventas_sin_adid() -> int:
    """Borra las ventas SIN ad_id (fila vacía). Útil para limpiar las que se colaron
    por importaciones antiguas con fecha/ID mal leídos."""
    with _LOCK, _conn() as conn:
        cur = conn.execute("DELETE FROM ventas WHERE ad_id IS NULL OR TRIM(ad_id)=''")
        conn.commit()
        return cur.rowcount


def borrar_anuncios_huerfanos() -> int:
    """Borra anuncios cuya conexion_id ya no existe (conexión eliminada). No toca los
    de ENV (.env) (conexion_id NULL o 0)."""
    with _LOCK, _conn() as conn:
        cur = conn.execute(
            """DELETE FROM anuncios
               WHERE conexion_id IS NOT NULL AND conexion_id <> 0
                 AND conexion_id NOT IN (SELECT id FROM conexiones)""")
        conn.commit()
        return cur.rowcount


def borrar_todas_ventas() -> int:
    """Borra TODAS las ventas (reset total). Después hay que re-importar/re-sincronizar."""
    with _LOCK, _conn() as conn:
        cur = conn.execute("DELETE FROM ventas")
        conn.commit()
        return cur.rowcount


def sumar_solicitud_fb(tipo: str, freno: bool = False, uso: Optional[int] = None) -> None:
    """Suma una solicitud a Facebook en el día de hoy."""
    with _LOCK, _conn() as conn:
        conn.execute(
            """INSERT INTO solicitudes_fb (dia, tipo, n, frenos, uso_max) VALUES (?, ?, 1, ?, ?)
               ON CONFLICT(dia, tipo) DO UPDATE SET n = n + 1, frenos = frenos + excluded.frenos,
                                                    uso_max = MAX(uso_max, excluded.uso_max)""",
            (ahora().date().isoformat(), tipo, int(freno), int(uso or 0)))
        conn.commit()


def solicitudes_fb(dias: int = 14) -> list:
    """[{"dia", "tipo", "n", "frenos", "uso_max"}] de los últimos `dias`, del más nuevo al más viejo."""
    desde = (ahora().date() - timedelta(days=dias - 1)).isoformat()
    with _LOCK, _conn() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT dia, tipo, n, frenos, uso_max FROM solicitudes_fb WHERE dia >= ? "
            "ORDER BY dia DESC, tipo", (desde,))]


def registrar_bitacora(accion: str, nombre: Optional[str] = None,
                       obj_id: Optional[str] = None, nivel: Optional[str] = None,
                       cuenta: Optional[str] = None,
                       valor_anterior: Optional[float] = None,
                       valor_nuevo: Optional[float] = None,
                       detalle: Optional[str] = None,
                       usuario: Optional[str] = None) -> int:
    """Registra una acción en la bitácora de actividad (para historial y, luego, IA)."""
    with _LOCK, _conn() as conn:
        cur = conn.execute(
            """INSERT INTO bitacora
               (ts, accion, nivel, obj_id, nombre, cuenta, valor_anterior, valor_nuevo,
                detalle, usuario)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (a_texto(ahora()), accion, nivel, obj_id, nombre, cuenta,
             valor_anterior, valor_nuevo, detalle, usuario))
        conn.commit()
        return cur.lastrowid


def leer_bitacora(limite: int = 500, accion: Optional[str] = None) -> list:
    """Últimas entradas de la bitácora (más recientes primero)."""
    cond, args = [], []
    if accion:
        cond.append("accion = ?"); args.append(accion)
    where = (" WHERE " + " AND ".join(cond)) if cond else ""
    args.append(int(limite))
    with _conn() as conn:
        rows = conn.execute(
            f"SELECT * FROM bitacora{where} ORDER BY id DESC LIMIT ?", args)
        return [dict(r) for r in rows]


def contar_bitacora() -> int:
    with _conn() as conn:
        return conn.execute("SELECT COUNT(*) c FROM bitacora").fetchone()["c"]


def borrar_bitacora() -> int:
    with _LOCK, _conn() as conn:
        cur = conn.execute("DELETE FROM bitacora")
        conn.commit()
        return cur.rowcount


def fuentes_ventas_distintas() -> list:
    """Lista de fuentes (hoja_origen) que existen en la tabla de ventas."""
    with _conn() as conn:
        return [r["f"] for r in conn.execute(
            "SELECT DISTINCT COALESCE(hoja_origen,'—') f FROM ventas ORDER BY f")]


def ventas_sin_adid_por_fuente(cutoff: Optional[datetime] = None,
                               hasta: Optional[datetime] = None) -> dict:
    """Ventas SIN ad_id agrupadas por fuente: {fuente: {'num': n, 'ingreso_nat': x}}."""
    cond = ["(ad_id IS NULL OR TRIM(ad_id)='')"]
    args = []
    if cutoff is not None:
        cond.append("hora_venta >= ?"); args.append(a_texto(cutoff))
    if hasta is not None:
        cond.append("hora_venta < ?"); args.append(a_texto(hasta))
    where = " WHERE " + " AND ".join(cond)
    with _conn() as conn:
        rows = conn.execute(
            f"""SELECT COALESCE(hoja_origen,'—') fuente,
                       COALESCE(NULLIF(TRIM(moneda),''),'?') AS mon,
                       COUNT(*) num, COALESCE(SUM(valor_venta),0) total
                FROM ventas_que_cuentan{where} GROUP BY fuente, mon""", args)
        out = {}
        for r in rows:
            d = out.setdefault(r["fuente"], {"num": 0, "ingreso_nat": 0.0, "por_moneda": {}})
            d["num"] += r["num"]
            d["ingreso_nat"] += float(r["total"])
            d["por_moneda"][r["mon"]] = d["por_moneda"].get(r["mon"], 0.0) + float(r["total"])
        return out


def auditoria_ventas(cutoff_hoy: Optional[datetime] = None,
                     manana: Optional[datetime] = None) -> dict:
    """Radiografía completa de la tabla de ventas para diagnosticar descuadres:
    total, desglose por fuente (con rango de fechas y # sin ad_id), duplicados por
    contenido, y cuántas caen 'hoy'."""
    with _conn() as conn:
        total = conn.execute("SELECT COUNT(*) c FROM ventas").fetchone()["c"]
        fuentes = [dict(r) for r in conn.execute(
            """SELECT COALESCE(hoja_origen,'—') fuente, COUNT(*) n,
                      SUM(CASE WHEN ad_id IS NULL OR TRIM(ad_id)='' THEN 1 ELSE 0 END) sin_id,
                      MIN(substr(hora_venta,1,10)) desde, MAX(substr(hora_venta,1,10)) hasta
               FROM ventas GROUP BY fuente ORDER BY n DESC""")]
        # Duplicados por contenido (misma ad_id+valor+hora) que aparecen en >1 fila.
        dup = conn.execute(
            """SELECT COUNT(*) grupos, COALESCE(SUM(c-1),0) sobrantes FROM (
                 SELECT COUNT(*) c FROM ventas
                 GROUP BY ad_id, valor_venta, hora_venta HAVING COUNT(*)>1)""").fetchone()
        hoy = 0
        if cutoff_hoy is not None and manana is not None:
            hoy = conn.execute(
                "SELECT COUNT(*) c FROM ventas WHERE hora_venta>=? AND hora_venta<?",
                (a_texto(cutoff_hoy), a_texto(manana))).fetchone()["c"]
    return {"total": total, "fuentes": fuentes,
            "dup_grupos": dup["grupos"], "dup_sobrantes": dup["sobrantes"], "hoy": hoy}


def ventas_por_fuente_rango(cutoff: Optional[datetime] = None,
                            hasta: Optional[datetime] = None) -> list:
    """Desglose de ventas por fuente (hoja_origen) dentro de un rango, separando las
    que tienen ad_id de las que no. Para diagnóstico del conteo."""
    cond, args = [], []
    if cutoff is not None:
        cond.append("hora_venta >= ?"); args.append(a_texto(cutoff))
    if hasta is not None:
        cond.append("hora_venta < ?"); args.append(a_texto(hasta))
    where = (" WHERE " + " AND ".join(cond)) if cond else ""
    with _conn() as conn:
        rows = conn.execute(
            f"""SELECT COALESCE(hoja_origen,'—') AS fuente,
                       SUM(CASE WHEN ad_id IS NULL OR TRIM(ad_id)='' THEN 1 ELSE 0 END) AS sin_id,
                       SUM(CASE WHEN ad_id IS NOT NULL AND TRIM(ad_id)<>'' THEN 1 ELSE 0 END) AS con_id,
                       COUNT(*) AS total
                FROM ventas{where} GROUP BY fuente ORDER BY total DESC""", args)
        return [{"fuente": r["fuente"], "sin_id": r["sin_id"],
                 "con_id": r["con_id"], "total": r["total"]} for r in rows]


def resumen_ventas_fuente(hoja_origen: str) -> dict:
    """Total de ventas e ingresos de una fuente + desglose por día."""
    with _conn() as conn:
        tot = conn.execute(
            "SELECT COUNT(*) n, COALESCE(SUM(valor_venta),0) t FROM ventas WHERE hoja_origen=?",
            (hoja_origen,)).fetchone()
        dias = conn.execute(
            """SELECT substr(hora_venta,1,10) dia, COUNT(*) n, COALESCE(SUM(valor_venta),0) t
               FROM ventas WHERE hoja_origen=? GROUP BY dia ORDER BY dia DESC LIMIT 14""",
            (hoja_origen,))
        return {"num": tot["n"], "ingreso": float(tot["t"]),
                "por_dia": [{"dia": r["dia"], "num": r["n"], "ingreso": float(r["t"])} for r in dias]}


def valores_venta_distintos() -> dict:
    """Devuelve {'origenes': [...], 'productos': [...]} para filtros de producto."""
    with _conn() as conn:
        orig = [r["hoja_origen"] for r in conn.execute(
            "SELECT DISTINCT hoja_origen FROM ventas WHERE hoja_origen IS NOT NULL")]
        prod = [r["producto"] for r in conn.execute(
            "SELECT DISTINCT producto FROM ventas WHERE producto IS NOT NULL AND producto <> ''")]
    genericos = {"Manual", "GoogleSheets", "Supabase", "FlujoChat", "Seed"}
    origenes = sorted({o for o in orig if o and o not in genericos})
    productos = sorted({p for p in prod if p})
    return {"origenes": origenes, "productos": productos}


def ventas_suma(ad_ids: list, desde: Optional[datetime] = None) -> dict:
    """Suma de ventas (num, ingreso nativo, desglose por moneda) de varios anuncios."""
    if not ad_ids:
        return {"num": 0, "ingreso_nat": 0.0, "por_moneda": {}}
    ph = ",".join("?" for _ in ad_ids)
    args = [str(a) for a in ad_ids]
    cond = ""
    if desde is not None:
        cond = " AND hora_venta >= ?"
        args.append(a_texto(desde))
    with _conn() as conn:
        rows = conn.execute(
            f"""SELECT COALESCE(NULLIF(TRIM(moneda),''),'?') AS mon,
                       COUNT(*) num, COALESCE(SUM(valor_venta),0) total
                FROM ventas_que_cuentan WHERE ad_id IN ({ph}){cond} GROUP BY mon""", args)
        out = {"num": 0, "ingreso_nat": 0.0, "por_moneda": {}}
        for r in rows:
            out["num"] += r["num"]
            out["ingreso_nat"] += float(r["total"])
            out["por_moneda"][r["mon"]] = out["por_moneda"].get(r["mon"], 0.0) + float(r["total"])
        return out


def ventas_diarias(ad_ids: list, desde: datetime) -> dict:
    """{'YYYY-MM-DD': {'num': n, 'ingreso_nat': x}} por día, desde 'desde'."""
    if not ad_ids:
        return {}
    ph = ",".join("?" for _ in ad_ids)
    with _conn() as conn:
        rows = conn.execute(
            f"""SELECT substr(hora_venta,1,10) AS dia,
                       COALESCE(NULLIF(TRIM(moneda),''),'?') AS mon, COUNT(*) num,
                       COALESCE(SUM(valor_venta),0) total
                FROM ventas_que_cuentan WHERE ad_id IN ({ph}) AND hora_venta >= ?
                GROUP BY dia, mon ORDER BY dia""",
            [*[str(a) for a in ad_ids], a_texto(desde)])
        out = {}
        for r in rows:
            d = out.setdefault(r["dia"], {"num": 0, "ingreso_nat": 0.0, "por_moneda": {}})
            d["num"] += r["num"]
            d["ingreso_nat"] += float(r["total"])
            d["por_moneda"][r["mon"]] = d["por_moneda"].get(r["mon"], 0.0) + float(r["total"])
        return out


def ingresos_diarios_por_ad(desde: datetime,
                            hasta: Optional[datetime] = None) -> dict:
    """Facturación (ingreso nativo) por anuncio y por día, en UNA sola consulta.

    Devuelve {ad_id: {'YYYY-MM-DD': ingreso_nat}} para todas las ventas con
    hora_venta >= `desde` (y < `hasta` si se da). Sirve para dibujar el mini
    gráfico de "facturación de los últimos 7 días" de cada fila sin lanzar una
    consulta por anuncio.
    """
    cond = ["hora_venta >= ?"]
    args = [a_texto(desde)]
    if hasta is not None:
        cond.append("hora_venta < ?"); args.append(a_texto(hasta))
    where = " WHERE " + " AND ".join(cond)
    out: dict = {}
    with _conn() as conn:
        rows = conn.execute(
            f"""SELECT ad_id, substr(hora_venta,1,10) AS dia,
                       COALESCE(NULLIF(TRIM(moneda),''),'?') AS mon,
                       COALESCE(SUM(valor_venta),0) AS total
                FROM ventas_que_cuentan{where}
                GROUP BY ad_id, dia, mon""", args)
        for r in rows:
            out.setdefault(r["ad_id"], {}).setdefault(r["dia"], {})[r["mon"]] = float(r["total"])
    return out


def ventas_por_producto(cutoff: Optional[datetime] = None,
                        hasta: Optional[datetime] = None) -> dict:
    """Ventas agrupadas por la columna 'producto': {producto: {'num', 'ingreso_nat'}}.
    Solo ventas que traen producto (las demás no se pueden clasificar aquí)."""
    cond = ["producto IS NOT NULL", "TRIM(producto) <> ''"]
    args = []
    if cutoff is not None:
        cond.append("hora_venta >= ?"); args.append(a_texto(cutoff))
    if hasta is not None:
        cond.append("hora_venta < ?"); args.append(a_texto(hasta))
    where = " WHERE " + " AND ".join(cond)
    with _conn() as conn:
        rows = conn.execute(
            f"""SELECT TRIM(producto) AS p, COALESCE(NULLIF(TRIM(moneda),''),'?') AS mon,
                       COUNT(*) num, COALESCE(SUM(valor_venta),0) total
                FROM ventas_que_cuentan{where} GROUP BY p, mon""", args)
        out = {}
        for r in rows:
            d = out.setdefault(r["p"], {"num": 0, "ingreso_nat": 0.0, "por_moneda": {}})
            d["num"] += r["num"]
            d["ingreso_nat"] += float(r["total"])
            d["por_moneda"][r["mon"]] = d["por_moneda"].get(r["mon"], 0.0) + float(r["total"])
        return out


def productos_distintos() -> list:
    """Lista de productos REALES (columna `producto` de las ventas), sin vacíos,
    ordenada alfabéticamente. Es la fuente limpia para el filtro de producto."""
    with _conn() as conn:
        rows = conn.execute(
            """SELECT DISTINCT TRIM(producto) AS p FROM ventas
               WHERE producto IS NOT NULL AND TRIM(producto) <> '' ORDER BY p""")
        return [r["p"] for r in rows]


def ad_ids_por_producto() -> dict:
    """{producto: set(ad_ids)} — anuncios que han vendido cada producto (cruce por
    ad_id). Es la forma correcta de saber a qué producto pertenece un anuncio:
    lo dicen sus propias ventas, no el nombre de la campaña."""
    with _conn() as conn:
        rows = conn.execute(
            """SELECT DISTINCT TRIM(producto) AS p, ad_id FROM ventas
               WHERE producto IS NOT NULL AND TRIM(producto) <> ''
                 AND ad_id IS NOT NULL AND TRIM(ad_id) <> ''""")
        out: dict = {}
        for r in rows:
            out.setdefault(r["p"], set()).add(str(r["ad_id"]))
        return out


def ventas_por_hora(cutoff: datetime, hasta: Optional[datetime] = None,
                    productos: Optional[list] = None, ad_ids=None) -> dict:
    """Ventas agrupadas por HORA del día (00-23): {'HH': {'num', 'ingreso_nat'}}."""
    cond = ["hora_venta >= ?"]
    args = [a_texto(cutoff)]
    if hasta is not None:
        cond.append("hora_venta < ?"); args.append(a_texto(hasta))
    if productos:
        cond.append("producto IN (%s)" % ",".join("?" for _ in productos))
        args.extend(productos)
    if ad_ids is not None:      # vacío = ninguna venta, no todas
        cond.append("ad_id IN (SELECT value FROM json_each(?))")
        args.append(json.dumps(sorted(ad_ids)))
    where = " WHERE " + " AND ".join(cond)
    with _conn() as conn:
        rows = conn.execute(
            f"""SELECT substr(hora_venta,12,2) AS h, COALESCE(NULLIF(TRIM(moneda),''),'?') AS mon,
                       COUNT(*) num, COALESCE(SUM(valor_venta),0) total
                FROM ventas_que_cuentan{where} GROUP BY h, mon""", args)
        out = {}
        for r in rows:
            d = out.setdefault(r["h"], {"num": 0, "ingreso_nat": 0.0, "por_moneda": {}})
            d["num"] += r["num"]
            d["ingreso_nat"] += float(r["total"])
            d["por_moneda"][r["mon"]] = d["por_moneda"].get(r["mon"], 0.0) + float(r["total"])
        return out


def ventas_diarias_totales(desde: datetime, hasta: Optional[datetime] = None,
                    productos: Optional[list] = None, ad_ids=None) -> dict:
    """Ventas por DÍA de TODA la base: {'YYYY-MM-DD': {'num', 'ingreso_nat'}}."""
    cond = ["hora_venta >= ?"]
    args = [a_texto(desde)]
    if hasta is not None:
        cond.append("hora_venta < ?"); args.append(a_texto(hasta))
    if productos:
        cond.append("producto IN (%s)" % ",".join("?" for _ in productos))
        args.extend(productos)
    if ad_ids is not None:      # vacío = ninguna venta, no todas
        cond.append("ad_id IN (SELECT value FROM json_each(?))")
        args.append(json.dumps(sorted(ad_ids)))
    where = " WHERE " + " AND ".join(cond)
    with _conn() as conn:
        rows = conn.execute(
            f"""SELECT substr(hora_venta,1,10) AS dia, COALESCE(NULLIF(TRIM(moneda),''),'?') AS mon,
                       COUNT(*) num, COALESCE(SUM(valor_venta),0) total
                FROM ventas_que_cuentan{where} GROUP BY dia, mon ORDER BY dia""", args)
        out = {}
        for r in rows:
            d = out.setdefault(r["dia"], {"num": 0, "ingreso_nat": 0.0, "por_moneda": {}})
            d["num"] += r["num"]
            d["ingreso_nat"] += float(r["total"])
            d["por_moneda"][r["mon"]] = d["por_moneda"].get(r["mon"], 0.0) + float(r["total"])
        return out


def ventas_en_rango(cutoff: datetime, hasta: Optional[datetime] = None) -> list:
    """Todas las ventas con hora_venta >= cutoff (y < hasta si se da), recientes primero."""
    cond = ["hora_venta >= ?"]
    args = [a_texto(cutoff)]
    if hasta is not None:
        cond.append("hora_venta < ?"); args.append(a_texto(hasta))
    where = " WHERE " + " AND ".join(cond)
    with _conn() as conn:
        rows = conn.execute(
            f"SELECT * FROM ventas_que_cuentan{where} ORDER BY hora_venta DESC, id DESC", args)
        return [dict(r) for r in rows]


def ventas_recientes(limite: int = 40) -> list:
    """Últimas ventas insertadas (más recientes primero), para corregir errores."""
    with _conn() as conn:
        rows = conn.execute(
            "SELECT * FROM ventas ORDER BY id DESC LIMIT ?", (int(limite),))
        return [dict(r) for r in rows]


def borrar_venta(venta_id: int) -> int:
    """Borra UNA venta por su id. Devuelve 1 si borró, 0 si no existía."""
    with _LOCK, _conn() as conn:
        cur = conn.execute("DELETE FROM ventas WHERE id = ?", (int(venta_id),))
        conn.commit()
        return cur.rowcount


def actualizar_valor_venta(venta_id: int, nuevo_valor: float) -> int:
    """Corrige el valor de UNA venta por su id. Devuelve 1 si actualizó."""
    with _LOCK, _conn() as conn:
        cur = conn.execute("UPDATE ventas SET valor_venta = ? WHERE id = ?",
                           (float(nuevo_valor), int(venta_id)))
        conn.commit()
        return cur.rowcount


def obtener_ventas(ad_id: Optional[str] = None) -> list:
    with _conn() as conn:
        if ad_id:
            q = "SELECT * FROM ventas WHERE ad_id = ? ORDER BY hora_venta DESC"
            rows = conn.execute(q, (str(ad_id),))
        else:
            rows = conn.execute("SELECT * FROM ventas ORDER BY hora_venta DESC")
        return [dict(r) for r in rows]
