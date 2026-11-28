"""
app.py
Dashboard de atribución de ventas a Facebook Ads con seguimiento por período
de presupuesto.

Ejecutar con:
    streamlit run app.py
"""
import base64
import os
import copy
import threading
import time
import json
import html as _html
import urllib.parse as _urlparse
from datetime import datetime, timedelta

# Frescura del gasto/insights de Facebook (segundos). Configurable por entorno.
# Más bajo = gasto más al día, pero más llamadas (ojo con el rate limit).
INSIGHTS_TTL = int(os.getenv("FB_INSIGHTS_TTL", "600"))  # 10 min por defecto

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

import config
import db
import calculos
import facebook_api as fb
import excel_watcher as watcher
import supabase_source as supa
import gsheets as gs
import fx
import ia

# Favicon: hexágono lima con la línea de crecimiento (static/favicon_gen.py lo regenera).
# Va incrustado como data: URI porque Streamlit 1.57 responde 500 al servir archivos binarios
# (/media, /app/static/*.png y su propio /favicon.png), y la pestaña quedaba sin ícono.
def _favicon():
    ruta = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "favicon.png")
    try:
        with open(ruta, "rb") as f:
            return "data:image/png;base64," + base64.b64encode(f.read()).decode()
    except OSError:
        return None


st.set_page_config(page_title="Ads Command Center", layout="wide", page_icon=_favicon())

# Marcador de versión: sirve para confirmar que el redeploy tomó el código nuevo.
APP_VERSION = "v161 · 2026-11-27"

# --------------------------------------------------------------------------- #
#  Paleta editorial (tema "papel"). Estos colores se usan en los estilos inline
#  generados desde Python. Los estilos globales viven en _inject_css().
# --------------------------------------------------------------------------- #
C_PAPER = "var(--bg)"     # fondo papel
C_INK = "var(--txt)"    # texto principal (tinta) — variable de tema (negro en claro, claro en oscuro)
C_MUTED = "var(--sub)"  # texto secundario — variable de tema
C_LINE = "var(--card-brd)"      # bordes/hairlines sobre papel
C_SIGNAL = "var(--signal)"    # acento neón (lima)
C_OK = "var(--c-green)"        # verde legible sobre papel

# HEX por tema para Plotly y SVGs inline. Plotly pinta a canvas/SVG y NO resuelve
# variables CSS (var(--txt) le sale negro/transparente), así que necesita hex reales.
# Los fija _inject_theme_vars() según ?theme; aquí van los valores por defecto (tema
# oscuro, que es el que se sirve por defecto en el iframe).
TXT_HEX = "#ece9df"     # texto/marcas de gráfica (equivale a --txt)
GRID_HEX = "#2f3427"    # rejilla/ejes de gráfica (equivale a --card-brd)
TER_HEX = "#a3a396"     # gris terciario para SVGs (roas None, etc.; equivale a --sub)

# --------------------------------------------------------------------------- #
#  Patrón de ondas SVG (marca de agua tecnológica en la parte superior).
#  Líneas Bézier finas en neón a baja opacidad, con máscara que las desvanece
#  hacia abajo. Se codifica como data-URI para usarlo como capa de background.
# --------------------------------------------------------------------------- #
_WAVES_SVG = (
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 1440 400' preserveAspectRatio='none'>"
    "<defs><linearGradient id='f' x1='0' y1='0' x2='0' y2='1'>"
    "<stop offset='0.35' stop-color='white'/><stop offset='1' stop-color='black'/>"
    "</linearGradient><mask id='m'><rect width='1440' height='400' fill='url(#f)'/></mask></defs>"
    "<g fill='none' stroke='#B6E400' stroke-width='0.8' mask='url(#m)'>"
    "<path d='M0 80 C 240 20 480 150 720 85 S 1200 20 1440 95' opacity='0.55'/>"
    "<path d='M0 120 C 260 60 520 190 760 115 S 1220 60 1440 135' opacity='0.50'/>"
    "<path d='M0 160 C 300 100 560 230 820 155 S 1240 100 1440 175' opacity='0.45'/>"
    "<path d='M0 200 C 220 140 500 270 760 195 S 1180 140 1440 215' opacity='0.42'/>"
    "<path d='M0 245 C 320 185 600 315 880 235 S 1260 185 1440 260' opacity='0.38'/>"
    "<path d='M0 295 C 260 235 540 365 800 285 S 1220 235 1440 310' opacity='0.34'/>"
    "<path d='M0 345 C 300 290 580 410 840 335 S 1250 285 1440 360' opacity='0.30'/>"
    "</g></svg>"
)
_WAVES_URI = "data:image/svg+xml," + _urlparse.quote(_WAVES_SVG)
# Colores semánticos (verde/rojo/ámbar/azul/púrpura/cian). Los fija _inject_theme_vars()
# según el tema: en oscuro se usan tintes más claros para que contrasten (>= 4.5:1).
C_GREEN, C_RED, C_AMBER, C_BLUE, C_PURPLE, C_CYAN = "#1F8A4C", "#E11D48", "#B45309", "#1D4ED8", "#6D28D9", "#0E7490"
SUB_HEX = "#71717A"
C_WARN, C_BAD = C_AMBER, C_RED   # alias históricos


# --------------------------------------------------------------------------- #
#  Arranque único de servicios en segundo plano (una vez por proceso)
# --------------------------------------------------------------------------- #
@st.cache_resource(show_spinner=False)
def arrancar_servicios():
    """
    Inicializa la DB y lanza los hilos de background UNA sola vez por proceso.
    st.cache_resource garantiza que no se reinicien en cada rerun de Streamlit.
    """
    db.init_db()
    fb.inicializar_api()
    fb.iniciar_polling()      # hilo de polling de Facebook + sync de ventas (Sheets/Supabase)
    # El watcher de Excel local queda DESACTIVADO: la fuente es Google Sheets (el Excel
    # era una descarga del mismo Sheet y solo duplicaba). Se puede reactivar con env
    # EXCEL_WATCHER=1 si algún día se necesita un Excel local.
    import os as _os
    if _os.getenv("EXCEL_WATCHER", "") == "1":
        watcher.iniciar_watcher()
    return {"iniciado_en": db.a_texto(db.ahora())}


servicios = arrancar_servicios()


# --------------------------------------------------------------------------- #
#  Helpers de UI
# --------------------------------------------------------------------------- #
def _fmt_money(v):
    try:
        return f"${v:,.2f}"
    except Exception:
        return str(v)


def _usd(v):
    """Formato tipo '1.234,56 US$' (coma decimal), como la herramienta de referencia."""
    if v is None:
        return "—"
    try:
        s = f"{float(v):,.2f}"            # 1,234.56
        s = s.replace(",", "@").replace(".", ",").replace("@", ".")
        return f"{s} US$"
    except Exception:
        return str(v)


def _norm_txt(s) -> str:
    """minúsculas y sin acentos (para búsquedas tolerantes)."""
    import unicodedata
    s = unicodedata.normalize("NFKD", str(s)).encode("ascii", "ignore").decode()
    return s.lower().strip()


def _roas_color(r):
    if r is None:
        return SUB_HEX
    if r >= 2:
        return C_GREEN      # bueno → verde normal
    if r >= 1:
        return C_WARN         # medio → ámbar
    return C_BAD              # malo → crimson


def _roas_pill(r):
    """Badge tipo pill para el ROAS sobre papel: verde / ámbar / rojo (tinta legible)."""
    r = r or 0.0
    if r > 2:
        bg, c = "rgba(31,138,76,.15)", C_GREEN     # bueno → verde normal
    elif r >= 1:
        bg, c = "rgba(245,158,11,.16)", C_WARN
    else:
        bg, c = "rgba(225,29,72,.14)", C_BAD
    return (f'<span style="display:inline-block;padding:3px 9px;border-radius:8px;'
            f'background:{bg};color:{c};font-weight:700;font-size:15px">{r:.2f}x</span>')


def _spark_svg(serie, color="#22c55e", w=78, h=26):
    """Mini-gráfica (polyline SVG) a partir de una lista de valores."""
    pts = [x for x in (serie or []) if x is not None]
    if len(pts) < 2:
        return f'<svg width="{w}" height="{h}"></svg>'
    lo, hi = min(pts), max(pts)
    rng = (hi - lo) or 1.0
    n = len(pts)
    coords = []
    for i, v in enumerate(pts):
        x = (i / (n - 1)) * (w - 4) + 2
        y = h - 2 - ((v - lo) / rng) * (h - 4)
        coords.append(f"{x:.1f},{y:.1f}")
    path = " ".join(coords)
    return (f'<svg width="{w}" height="{h}" viewBox="0 0 {w} {h}">'
            f'<polyline points="{path}" fill="none" stroke="{color}" '
            f'stroke-width="1.6" stroke-linejoin="round" stroke-linecap="round"/></svg>')


def _salud_color_vivo(r):
    """Color de las barras del mini-gráfico según salud."""
    if r is None:
        return SUB_HEX
    if r >= 2:
        return C_GREEN      # bueno → verde normal
    if r >= 1:
        return C_WARN         # ámbar
    return C_BAD              # rojo


def _spark_bars(serie, color=C_OK, w=82, h=28, linea=None, linea_color=None):
    """Mini-gráfica de BARRAS (una barra por día) para la facturación diaria, con
    una LÍNEA opcional encima (p. ej. el gasto). Barras y línea comparten la misma
    escala (el máximo de ambas series), así se ven a la par: si la línea de gasto
    queda por DEBAJO de las barras, el anuncio va en ganancia ese día. Los días en
    0 de facturación se dibujan como una barra mínima gris."""
    # La línea de gasto sigue el tema (TXT_HEX): en claro es tinta, en oscuro es claro.
    # (No puede ir como default del argumento: Python lo fijaría al DEFINIR la función,
    # antes de que _inject_theme_vars ajuste TXT_HEX al tema real.)
    if linea_color is None:
        linea_color = TXT_HEX
    vals = [max(0.0, float(x or 0)) for x in (serie or [])]
    lvals = [max(0.0, float(x or 0)) for x in (linea or [])] if linea is not None else []
    n = max(len(vals), len(lvals))
    if n == 0:
        return f'<svg width="{w}" height="{h}"></svg>'
    hi = max((vals + lvals) or [0.0])
    gap = 2.0
    bw = (w - gap * (n - 1)) / n
    # Fondo redondeado (sutil) para enmarcar el mini-gráfico. Gris neutro con alfa:
    # se ve tanto sobre papel claro como sobre tarjeta oscura (no asume fondo blanco).
    partes = [f'<rect x="0" y="0" width="{w}" height="{h}" rx="4" '
              f'fill="rgba(128,128,128,.07)"/>']
    # Track tenue detrás de cada barra (altura completa) para dar cuerpo visual.
    for i, v in enumerate(vals):
        x = i * (bw + gap)
        partes.append(f'<rect x="{x:.1f}" y="1" width="{bw:.1f}" height="{h - 2:.1f}" '
                      f'rx="1.5" fill="rgba(128,128,128,.09)"/>')
    # Barras: facturación por día (color según salud).
    for i, v in enumerate(vals):
        x = i * (bw + gap)
        if hi > 0 and v > 0:
            bh = max(3.0, (v / hi) * (h - 3))
            fill = color
        else:
            bh = 2.0                      # día sin ventas: barrita gris al piso
            fill = "rgba(128,128,128,.34)"
        partes.append(f'<rect x="{x:.1f}" y="{h - 1 - bh:.1f}" width="{bw:.1f}" '
                      f'height="{bh:.1f}" rx="1.5" fill="{fill}"/>')
    # Línea: gasto por día (por el centro de cada barra).
    if lvals and hi > 0:
        pts = []
        for i, v in enumerate(lvals):
            cx = i * (bw + gap) + bw / 2
            cy = h - 1 - (v / hi) * (h - 3)
            pts.append(f"{cx:.1f},{cy:.1f}")
        partes.append(f'<polyline points="{" ".join(pts)}" fill="none" '
                      f'stroke="{linea_color}" stroke-width="1.5" '
                      f'stroke-linejoin="round" stroke-linecap="round"/>')
    return (f'<svg width="{w}" height="{h}" viewBox="0 0 {w} {h}">'
            f'{"".join(partes)}</svg>')


def _fecha_corta(iso):
    """'2026-08-04T10:00:00-0700' -> '04 ago 2026'."""
    if not iso:
        return "—"
    meses = ["ene", "feb", "mar", "abr", "may", "jun",
             "jul", "ago", "sep", "oct", "nov", "dic"]
    d = db.a_fecha(str(iso)[:19].replace("T", " ")) if "T" in str(iso) else db.a_fecha(iso)
    if not d:
        return str(iso)[:10]
    return f"{d.day:02d} {meses[d.month - 1]} {d.year}"


@st.cache_resource
def _swr_almacen():
    """Almacén compartido (sobrevive a los reruns) de los datos de Facebook."""
    return {"datos": {}, "en_curso": {}, "lock": threading.Lock()}


class _CacheFB:
    """Caché "sirve lo último y refresca por detrás" para las lecturas de Facebook.

    Antes eran @st.cache_data(ttl=10 min): al vencer, el SIGUIENTE clic (Info,
    Presupuesto, Duplicar, el interruptor…) se quedaba esperando a que se descargara
    otra vez el gasto de TODAS las cuentas de todos los Business, y la pantalla
    quedaba gris (parecía que los botones no funcionaban). Ahora, si el dato está
    vencido se devuelve el último al instante y se refresca en un hilo aparte; solo
    la primera carga (o tras "Actualizar cifras"/"Recargar") espera a Facebook.
    """

    def __init__(self, nombre, fn, ttl):
        self.nombre, self.fn, self.ttl = nombre, fn, ttl

    def _traer(self, args):
        t = time.time()
        val = self.fn(*args)
        print(f"[perf] Facebook {self.nombre}{args}: {time.time() - t:.1f}s", flush=True)
        return val

    def _refrescar(self, clave, args):
        alm = _swr_almacen()
        try:
            val = self._traer(args)
            with alm["lock"]:
                alm["datos"][clave] = {"ts": time.time(), "val": val, "refrescando": False}
        except Exception as e:
            print(f"[perf] Facebook {self.nombre}{args}: falló el refresco ({e})", flush=True)
            with alm["lock"]:
                if clave in alm["datos"]:
                    alm["datos"][clave]["refrescando"] = False

    def _cargar(self, args):
        """Descarga y guarda. Si otra descarga de la MISMA clave ya está en curso (p. ej. el
        precalentado en paralelo), la espera en vez de repetir la llamada a Facebook."""
        alm = _swr_almacen()
        clave = (self.nombre,) + tuple(args)
        with alm["lock"]:
            e = alm["datos"].get(clave)
            if e is not None:
                return e["val"]
            ev = alm["en_curso"].get(clave)
            dueno = ev is None
            if dueno:
                ev = alm["en_curso"][clave] = threading.Event()
        if not dueno:
            ev.wait(timeout=180)
            with alm["lock"]:
                e = alm["datos"].get(clave)
            if e is not None:
                return e["val"]
            return self._cargar(args)          # la otra descarga falló: intentar de nuevo
        try:
            val = self._traer(args)
            with alm["lock"]:
                alm["datos"][clave] = {"ts": time.time(), "val": val, "refrescando": False}
            return val
        finally:
            with alm["lock"]:
                alm["en_curso"].pop(clave, None)
            ev.set()

    def __call__(self, *args):
        alm = _swr_almacen()
        clave = (self.nombre,) + tuple(args)
        with alm["lock"]:
            e = alm["datos"].get(clave)
            lanzar = bool(e) and time.time() - e["ts"] >= self.ttl and not e["refrescando"]
            if lanzar:
                e["refrescando"] = True
        if e is not None:
            if lanzar:
                threading.Thread(target=self._refrescar, args=(clave, args), daemon=True).start()
            return copy.deepcopy(e["val"])
        return copy.deepcopy(self._cargar(args))

    def clear(self):
        alm = _swr_almacen()
        with alm["lock"]:
            for k in [k for k in alm["datos"] if k[0] == self.nombre]:
                del alm["datos"][k]


def _insights_fb(date_preset: str, nivel: str = "ad", since: str = "", until: str = ""):
    """Insights de Facebook (gasto/CPM/conversaciones) por rango y nivel. Registra la
    hora del último llamado real para mostrar qué tan fresco está el gasto."""
    tr = {"since": since, "until": until} if (since and until) else None
    res = fb.obtener_insights(date_preset, nivel, time_range=tr)
    try:
        db.set_config("ultima_insights_ts", db.a_texto(db.ahora()))
    except Exception:
        pass
    return res


# Gasto diario por anuncio (mini gráfico de cada fila) y gasto acumulado (lifetime,
# para "gasto desde el último cambio"). Misma frescura que los insights.
_insights_cache = _CacheFB("insights", _insights_fb, INSIGHTS_TTL)
_gasto_diario_cache = _CacheFB("gasto_diario", lambda date_preset="last_7d": fb.gasto_diario_todos(date_preset),
                               INSIGHTS_TTL)
_gasto_lifetime_cache = _CacheFB("gasto_lifetime", lambda: fb.gasto_lifetime_todos(), INSIGHTS_TTL)


def _cambiar_periodo_snapshot(ad_ids, nativo):
    """Cambia el período (presupuesto) de cada anuncio Y guarda el SNAPSHOT del gasto
    acumulado (lifetime) en ese instante. Así el 'gasto desde el cambio' luego es
    exacto: gasto_lifetime_actual - snapshot. Una sola llamada a FB para el snapshot."""
    try:
        life = fb.gasto_lifetime_todos()   # snapshot fresco del gasto acumulado
    except Exception:
        life = {}
    for aid in ad_ids:
        pid = db.cambiar_periodo(aid, nativo)
        if life:
            db.set_periodo_snapshot(pid, float(life.get(str(aid), 0.0) or 0.0))


def cambio_presupuesto_completo(ad_id: str, nuevo_monto: float) -> dict:
    """
    Flujo Parte 8: envía el cambio a Facebook y SOLO si Facebook confirma,
    cierra el período anterior y abre uno nuevo en SQLite.
    Devuelve {"ok": bool, "error": str|None, "solo_local": bool}.
    """
    anuncio = db.obtener_anuncio(ad_id)
    if not anuncio:
        return {"ok": False, "error": "Anuncio no encontrado.", "solo_local": False}

    conexion_id = anuncio.get("conexion_id")
    # El presupuesto puede vivir en el conjunto (adset) o en la campaña (CBO).
    obj_id = anuncio.get("budget_obj_id") or anuncio.get("adset_id")
    nivel = anuncio.get("budget_nivel") or "adset"
    hay_conexion = bool(fb._conexiones_efectivas()) if fb.SDK_DISPONIBLE else False

    # Si hay API/conexión disponible, intentamos el cambio en Facebook.
    if fb.SDK_DISPONIBLE and hay_conexion and obj_id:
        r = fb.actualizar_presupuesto(obj_id, nivel, nuevo_monto, conexion_id,
                                      anuncio.get("cuenta_moneda"))
        if not r["ok"]:
            # NO cerramos el período en SQLite.
            return {"ok": False, "error": r["error"], "solo_local": False}
        _cambiar_periodo_snapshot([ad_id], nuevo_monto)
        return {"ok": True, "error": None, "solo_local": False}

    # Sin API disponible: registro local solamente (advertencia).
    db.cambiar_periodo(ad_id, nuevo_monto)
    motivo = "sin conjunto/campaña" if not obj_id else "Facebook no disponible"
    return {"ok": True, "error": None, "solo_local": True, "motivo": motivo}


# --------------------------------------------------------------------------- #
#  Barra lateral: estado de servicios
# --------------------------------------------------------------------------- #
def _recargar_facebook():
    """Trae datos nuevos de Facebook (se usa desde el botón del top-right)."""
    with st.spinner("Consultando Facebook (todas las conexiones)..."):
        r = fb.cargar_todo()
        # Limpia anuncios de conexiones (business) ya eliminadas (cuentas fantasma).
        try:
            _huerf = db.borrar_anuncios_huerfanos()
        except Exception:
            _huerf = 0
        try:
            _insights_cache.clear()
            _gasto_diario_cache.clear()
            _gasto_lifetime_cache.clear()
        except Exception:
            pass
    if r["num_anuncios"]:
        st.toast(f"{r['num_anuncios']} anuncios de {r['num_cuentas']} cuenta(s).", icon="✅")
    if _huerf:
        st.toast(f"Limpiadas {_huerf} cuenta(s)/anuncio(s) de conexiones eliminadas.", icon="🧹")
    if r["errores"]:
        st.error("Errores: " + "; ".join(r["errores"])[:300])
    st.rerun()


def _leer_ventas_sheet():
    """Lee las filas de Google Sheets e importa las ventas NUEVAS (dedup por id).
    Útil cuando registras o editas una venta a mano en el Sheet y quieres verla ya."""
    with st.spinner("Leyendo ventas de Google Sheets..."):
        try:
            r = gs.sincronizar()
        except Exception as e:
            st.error(f"No pude leer el Sheet: {e}")
            return
    if not r.get("ok"):
        st.error(r.get("error") or "No se pudo leer Google Sheets. "
                 "Revisa la URL en Configuración → Fuentes de ventas.")
        return
    n = r.get("insertadas", 0)
    if n:
        st.toast(f"{n} venta(s) nueva(s) importada(s) del Sheet.", icon="🧾")
    else:
        st.toast("El Sheet ya estaba al día (sin ventas nuevas).", icon="✅")
    st.rerun()


_BRAND_HTML = """
<div class="acc-brand">
  <div class="acc-logo">
    <svg viewBox="0 0 24 24" fill="none" xmlns="http://www.w3.org/2000/svg">
      <path d="M12 2 3 7v10l9 5 9-5V7l-9-5Z" fill="currentColor" opacity=".12"/>
      <path d="M12 2 3 7v10l9 5 9-5V7l-9-5Z" stroke="currentColor" stroke-width="1.3"/>
      <path d="M7 14l3-4 2 2.4L15 8l2 3" stroke="currentColor" stroke-width="1.7"
            stroke-linecap="round" stroke-linejoin="round" fill="none"/>
    </svg>
  </div>
  <div class="acc-name">Ads Command Center<small>ACC · FACEBOOK ADS</small></div>
</div>
"""


def sidebar_estado(pagina: str = "dashboard"):
    # Marca arriba a la izquierda (en todas las páginas).
    st.sidebar.markdown(_BRAND_HTML, unsafe_allow_html=True)
    # Los filtros solo aplican al Dashboard (los botones de datos van arriba a la derecha).
    if pagina == "dashboard":
        sidebar_filtros()


# Páginas de la app (para la navegación propia en el pie de la barra lateral).
_PAGINAS = {
    "dashboard": ("Dashboard", ":material/dashboard:"),
    "graficos": ("Gráficos", ":material/insights:"),
    "actividad": ("Bitácora", ":material/history:"),
    "configuracion": ("Configuración", ":material/settings:"),
}


def _top_tabs(active: str):
    """Pestañas grandes arriba: DASHBOARD | GRÁFICOS (misma tipografía de título).
    La activa se ve en tinta; las otras en gris y clicables para cambiar de vista."""
    st.markdown('<span class="toptabs-anchor"></span>', unsafe_allow_html=True)
    cols = st.columns([1.35, 1.35, 4], vertical_alignment="bottom")
    for i, (key, label) in enumerate([("dashboard", "Dashboard"), ("graficos", "Gráficos")]):
        with cols[i]:
            if key == active:
                st.markdown(f'<div class="toptab active">{label}</div>', unsafe_allow_html=True)
            elif st.button(label, key=f"toptab_{key}", use_container_width=True):
                st.session_state["_pagina"] = key
                st.rerun()


def _sidebar_nav(pagina: str):
    """Navegación al PIE de la barra lateral (Configuración abajo, como se pidió)."""
    st.sidebar.divider()
    for key, (label, icon) in _PAGINAS.items():
        if st.sidebar.button(label, icon=icon, use_container_width=True,
                             type="primary" if key == pagina else "secondary",
                             key=f"nav_{key}"):
            st.session_state["_pagina"] = key
            st.rerun()
    # Cerrar sesión (solo si hay contraseña configurada).
    if config.APP_PASSWORD:
        if st.sidebar.button("Cerrar sesión", icon=":material/logout:",
                             use_container_width=True, key="logout_btn"):
            st.session_state["_auth_ok"] = False
            try:
                del st.query_params["s"]      # olvida la sesión recordada en la URL
            except Exception:
                try:
                    st.query_params.clear()
                except Exception:
                    pass
            st.rerun()
    st.sidebar.caption(f"Versión: {APP_VERSION}")


_SIN_BIZ = "— (sin asignar)"


def _business_por_fuente() -> dict:
    """Mapa {fuente_de_ventas: [business, ...]}. Una fuente puede alimentar a VARIOS
    Business. Sirve para atribuir las ventas SIN ad_id a los Business de su fuente."""
    try:
        m = json.loads(db.get_config("business_por_fuente", "") or "{}")
    except Exception:
        return {}
    # Compatibilidad: si un valor viejo era texto, lo volvemos lista.
    return {k: (v if isinstance(v, list) else [v]) for k, v in m.items() if v}


def _set_business_por_fuente(mapa: dict) -> None:
    db.set_config("business_por_fuente", json.dumps(mapa, ensure_ascii=False))


def _bitacora_presupuesto(f, anterior, nuevo):
    """Registra un cambio de presupuesto con el contexto de métricas del momento
    (útil para el historial y para entrenar la IA más adelante)."""
    try:
        ctx = {"roas": round(float(f.get("roas") or 0), 2),
               "gasto_usd": round(float(f.get("gasto") or 0), 2),
               "ventas": int(f.get("num") or 0),
               "ingresos_usd": round(float(f.get("ingresos") or 0), 2),
               "roas_desde_cambio": round(float(f.get("roas_mod") or 0), 2)}
        subio = (nuevo or 0) >= (anterior or 0)
        db.registrar_bitacora(
            "presupuesto", nombre=str(f.get("nombre") or "")[:120],
            obj_id=str(f.get("budget_obj_id") or f.get("sub") or ""),
            nivel=f.get("budget_nivel") or f.get("status_nivel"),
            cuenta=f.get("cuenta"), valor_anterior=float(anterior or 0),
            valor_nuevo=float(nuevo or 0),
            detalle=json.dumps({"accion": "subió" if subio else "bajó", **ctx},
                               ensure_ascii=False),
            usuario=config.APP_USER)
    except Exception:
        pass


def _bitacora_estado(f, activar):
    try:
        db.registrar_bitacora(
            "estado", nombre=str(f.get("nombre") or "")[:120],
            obj_id=str(f.get("status_obj_id") or f.get("sub") or ""),
            nivel=f.get("status_nivel"), cuenta=f.get("cuenta"),
            valor_nuevo=1 if activar else 0,
            detalle="activado" if activar else "pausado", usuario=config.APP_USER)
    except Exception:
        pass


def _alias_conexion(conexion_id, conexiones):
    if conexion_id in (None, 0, "0"):
        return "ENV (.env)"
    for c in conexiones:
        if str(c["id"]) == str(conexion_id):
            return c.get("alias") or f"Conexión {conexion_id}"
    return f"Conexión {conexion_id}"


# Palabras que NO son producto (estructura de la campaña, formatos, países...).
_PROD_STOP = {
    "CP", "CONJUNTO", "CONJUNTOS", "AD", "ADS", "ADSET", "CAMPANA", "CAMPAÑA", "CBO",
    "ABO", "RETARGETING", "COMPRADORES", "COMPRADOR", "VIDEO", "VIDEOS", "UGC",
    "TESTIMONIO", "LARGO", "CORTO", "INTERESES", "INTERES", "LOOKALIKE", "LAL",
    "ABIERTO", "ADVANTAGE", "COPY", "NUEVO", "NUEVA", "TEST", "PRUEBA", "IMAGEN",
    "CARRUSEL", "ANUNCIO", "ANUNCIOS", "FRIO", "FRÍO", "CALIENTE", "REMARKETING",
    "DIA", "DÍA", "DIAS", "DÍAS", "NUEVOS", "NUEVAS", "PROSPECTING",
}
_PROD_PAISES = {"BR", "MX", "CO", "AR", "CL", "PE", "US", "USA", "EC", "VE", "BO",
                "PY", "UY", "GT", "DO", "PA", "CR", "HN", "SV", "NI", "ES"}


def _extraer_productos(campanas) -> list:
    """Saca nombres de PRODUCTO de los nombres de campaña.
    Separa por | - / y descarta números, países y palabras de estructura."""
    import re
    cand = {}
    for nombre in campanas:
        for parte in re.split(r"[|/\-–—]", str(nombre)):
            parte = re.sub(r"#\s*[\d.]+", " ", parte)   # quita "#2", "AD6.1"
            parte = re.sub(r"[\d.]+", " ", parte)         # quita números sueltos
            palabras = [w for w in parte.strip().split()
                        if len(w) >= 3 and w.upper() not in _PROD_STOP
                        and w.upper() not in _PROD_PAISES]
            if palabras:
                clave = " ".join(palabras).strip().title()
                cand[clave] = cand.get(clave, 0) + 1
    # ordenados por frecuencia (los productos más usados primero)
    return [k for k, _ in sorted(cand.items(), key=lambda x: (-x[1], x[0]))]


def sidebar_filtros():
    """Filtros globales que afectan al Dashboard (se guardan en session_state).
    En el sidebar: Buscar, Rango de fechas y un expander 'Filtros' con el resto.
    (Ver por / Estado están arriba en el Dashboard.)"""
    st.sidebar.divider()
    st.sidebar.text_input("🔎 Buscar", key="f_buscar", placeholder="nombre o ID…",
                          help="Busca por fragmento en el nombre del anuncio, conjunto, "
                               "campaña o el ID. Ej: 'BOLIS' encuentra '[18/8] p6 BOLIS'.")
    st.sidebar.selectbox("📅 Rango de fechas",
                         ["Hoy", "Ayer", "Últimos 7 días", "Últimos 30 días", "Este mes",
                          "Máximo", "Personalizado (calendario)"], key="f_rango")
    if st.session_state.get("f_rango") == "Personalizado (calendario)":
        _hoy = db.ahora().date()
        _defv = st.session_state.get("f_rango_pers") or (_hoy, _hoy)
        st.sidebar.date_input(
            "Elige el día (o un rango: clic en inicio y luego en fin)",
            value=_defv, format="DD/MM/YYYY", key="f_rango_pers",
            help="Para UN solo día: haz clic dos veces en el mismo día. "
                 "Para un rango: clic en el día inicial y luego en el final.")
        _rp = st.session_state.get("f_rango_pers")
        if isinstance(_rp, (list, tuple)) and len(_rp) == 1:
            st.sidebar.caption("Elige también el día final (o repite el mismo para un solo día).")

    todos = db.obtener_anuncios(solo_activos=False)
    conexiones = db.obtener_conexiones()
    # Solo listamos Business REALES: ENV o una conexión que exista de verdad. Así no
    # aparecen "Conexión N" fantasma de anuncios de una conexión ya eliminada.
    _cx_ids = {str(c["id"]) for c in conexiones}

    def _biz_real(a):
        cid = a.get("conexion_id")
        return cid in (None, 0, "0") or str(cid) in _cx_ids
    # Excluir de TODO el sidebar los anuncios de conexiones eliminadas (huérfanos).
    todos = [a for a in todos if _biz_real(a)]
    # Business a listar: los que ya tienen anuncios + TODAS las conexiones activas
    # (para que un Business recién agregado aparezca aunque aún no hayas Recargado).
    business = sorted(
        {_alias_conexion(a.get("conexion_id"), conexiones) for a in todos}
        | {_alias_conexion(c["id"], conexiones) for c in conexiones if c.get("activo")})
    cuentas = sorted({(a.get("cuenta_nombre") or "—") for a in todos})
    paises = sorted({(a.get("cuenta_pais") or "—") for a in todos})
    campanas = sorted({a.get("campaign_nombre") for a in todos if a.get("campaign_nombre")})
    # Productos: la columna `producto` de las ventas (Supabase) — nombres REALES.
    # Cada anuncio se cruza por ad_id (sus ventas dicen qué producto es). Si aún no
    # hay ventas con producto, caemos al viejo extractor por nombre de campaña.
    productos = db.productos_distintos()
    if not productos:
        productos = _extraer_productos(campanas)

    # Cuenta cuántos filtros hay activos, para mostrarlo en el título del expander.
    n_act = sum(bool(st.session_state.get(k)) for k in
                ("f_business", "f_cuenta", "f_campana", "f_producto")) \
        + (1 if st.session_state.get("f_pais", "Todos") not in ("Todos", None) else 0)
    # Filtro rápido: mostrar solo los anuncios en vigilancia.
    n_vig = len(_get_vigilados())
    st.sidebar.toggle(f"👁️ Solo en vigilancia ({n_vig})", key="f_solo_vig",
                      help="Muestra únicamente los anuncios que tienes marcados en vigilancia.")
    titulo = f"🎚️ Filtros ({n_act})" if n_act else "🎚️ Filtros"
    with st.sidebar.expander(titulo, expanded=False):
        st.multiselect("Business", business, key="f_business",
                       placeholder="Todos los Business",
                       help="Puedes elegir VARIOS: haz clic en cada Business (queda como chip).")
        st.multiselect("Cuentas publicitarias", cuentas, key="f_cuenta",
                       placeholder="Todas las cuentas",
                       help="Puedes elegir VARIAS: haz clic en cada cuenta, una por una "
                            "(cada una queda como chip). Deja vacío para ver todas.")
        st.multiselect("Campaña", campanas, key="f_campana",
                       placeholder="Todas las campañas",
                       help="Elige una campaña y pon 'Ver por: Conjunto de anuncios' "
                            "para ver sus conjuntos.")
        st.multiselect("Producto", productos, key="f_producto",
                       placeholder=("Todos los productos" if productos
                                    else "Sin productos aún — sincroniza ventas"),
                       help="Son los productos REALES de tu columna 'producto' en Supabase. "
                            "Cada anuncio se cruza por su ad_id (sus ventas dicen qué producto "
                            "es). Puedes elegir varios.")
        st.selectbox("País", ["Todos"] + paises, key="f_pais")
        _resumen_pais(todos)


def _resumen_pais(todos):
    """Gasto por país en el sidebar. REUSA el mismo caché de 'Rendimiento por país'
    (mismos argumentos) para no hacer ni un llamado extra a Facebook."""
    ahora = db.ahora()
    date_preset, since, until, _c, _h = _rango_actual(ahora)
    filas = _gasto_pais_cache(date_preset, since, until)
    if not filas:
        return
    gasto_pais = {}
    for r in filas:
        nombre = fb.pais_nombre(r["country"])
        gasto_pais[nombre] = gasto_pais.get(nombre, 0.0) + r["spend"] * fx.tasa_a_usd(r["moneda"])
    if not gasto_pais:
        return
    # Usa el contenedor actual (va dentro del expander de Filtros), no la raíz del sidebar.
    st.markdown("**Gasto por país (USD)**")
    for pais, g in sorted(gasto_pais.items(), key=lambda x: -x[1]):
        st.caption(f"{pais}: {_usd(g)}")


# --------------------------------------------------------------------------- #
#  Sección 1 — Vista general de anuncios activos
# --------------------------------------------------------------------------- #
def _es_activo(a: dict) -> bool:
    est = a.get("effective_status")
    if est:
        return est == "ACTIVE"
    return a.get("activo") == 1


_NIVELES = {"Anuncio": "ad", "Conjunto de anuncios": "adset", "Campaña": "campaign"}


def _presupuesto_ad(ad_id: str):
    abierto = db.periodo_abierto(ad_id)
    if abierto:
        return float(abierto["presupuesto"])
    ps = db.obtener_periodos(ad_id)
    return float(ps[-1]["presupuesto"]) if ps else None


def _agregar_insights(ad_ids, insights):
    """Suma los insights (a nivel anuncio) de un grupo de anuncios; recalcula CPM,
    CTR y costo por conversación. Devuelve un dict como el de un anuncio."""
    spend = imp = clk = conv = compras = compras_val = 0.0
    hay = False
    for aid in ad_ids:
        m = insights.get(str(aid))
        if not m:
            continue
        hay = True
        spend += m.get("spend") or 0.0
        imp += m.get("impressions") or 0.0
        clk += m.get("clicks") or 0.0
        conv += m.get("conversaciones") or 0.0
        compras += m.get("compras") or 0.0
        compras_val += m.get("compras_valor") or 0.0
    if not hay:
        return {}
    return {
        "spend": spend, "impressions": imp, "clicks": clk,
        "cpm": (spend / imp * 1000) if imp else None,
        "ctr": (clk / imp * 100) if imp else None,
        "conversaciones": conv,
        "costo_conversacion": (spend / conv) if conv else None,
        "compras": compras, "compras_valor": compras_val,
    }


def _construir_filas(anuncios, nivel, insights, ventas_agg, ahora):
    # Tipo de cambio a USD (todo se muestra en dólares).
    _rate_cache = {}

    def _rate(moneda):
        moneda = (moneda or "USD").upper()
        if moneda not in _rate_cache:
            _rate_cache[moneda] = fx.tasa_a_usd(moneda)
        return _rate_cache[moneda]

    def _ing_usd(por_moneda, fallback):
        """Convierte un desglose {moneda: total_nativo} a USD usando la tasa de CADA
        moneda. Las ventas cuya moneda quedó desconocida ('?') usan `fallback` (la
        moneda de la cuenta o la configurada). Cada venta se convierte con SU moneda."""
        tot = 0.0
        for mon, val in (por_moneda or {}).items():
            tot += val * _rate(fallback if mon == "?" else mon)
        return tot

    # Moneda en la que vienen las ventas (Excel/Supabase): 'auto' = la de la cuenta.
    moneda_ventas_cfg = db.get_config("moneda_ventas", "auto")
    # Fuente de ventas del dashboard: excel / gsheets / supabase / todas / meta.
    fuente_ventas = db.get_config("fuente_ventas", "todas")
    # ¿Hay conexión activa a Facebook? Si la hay, el gasto es el REAL de Meta y un
    # anuncio sin entrega en el período gasta 0 (no se estima, para no inflarlo).
    try:
        hay_conexion = bool(fb.SDK_DISPONIBLE and fb._conexiones_efectivas())
    except Exception:
        hay_conexion = False

    # Facturación diaria por anuncio de los últimos 7 días (una sola consulta),
    # para el mini gráfico de barras "salud/facturación 7d" de cada fila.
    _dias7 = [(ahora - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(6, -1, -1)]
    _diario7 = db.ingresos_diarios_por_ad(ahora - timedelta(days=7))
    # Gasto diario por anuncio (Facebook) para dibujar la LÍNEA de gasto sobre las
    # barras. Vacío si no hay conexión; se cachea aparte (una llamada por cuenta).
    _gastodia7 = _gasto_diario_cache("last_7d") if hay_conexion else {}
    # Gasto acumulado (lifetime) por anuncio, para el gasto REAL desde el cambio
    # con el método snapshot (gasto_actual - snapshot guardado al cambiar).
    _gastolife = _gasto_lifetime_cache() if hay_conexion else {}

    grupos = {}
    for a in anuncios:
        if nivel == "adset":
            gkey = a.get("adset_id") or a["ad_id"]
            nombre = a.get("adset_nombre") or gkey
            ins_key = str(a.get("adset_id") or "")
        elif nivel == "campaign":
            gkey = a.get("campaign_id") or a["ad_id"]
            nombre = a.get("campaign_nombre") or gkey
            ins_key = str(a.get("campaign_id") or "")
        else:
            gkey = a["ad_id"]
            nombre = a["nombre"]
            ins_key = str(a["ad_id"])
        g = grupos.setdefault(gkey, {"nombre": nombre, "sub": gkey,
                                     "cuenta": a.get("cuenta_nombre") or "—",
                                     "ins_key": ins_key, "ads": []})
        g["ads"].append(a)

    filas = []
    for gkey, g in grupos.items():
        ads = g["ads"]
        # Moneda de la cuenta del grupo y tipo de cambio a USD.
        moneda_cuenta = ads[0].get("cuenta_moneda") or "USD"
        rate_c = _rate(moneda_cuenta)
        moneda_v = moneda_cuenta if moneda_ventas_cfg == "auto" else moneda_ventas_cfg
        rate_v = _rate(moneda_v)

        # Insights vienen SIEMPRE a nivel anuncio (una sola llamada) y se SUMAN por
        # grupo (conjunto/campaña) aquí en Python -> cambiar de vista es instantáneo
        # y no dispara llamados nuevos a Facebook.
        ins = _agregar_insights([x["ad_id"] for x in ads], insights)

        # Fuente de ventas: tus fuentes (ya filtradas en ventas_agg) o Meta (pixel).
        if fuente_ventas == "meta":
            num = int(ins.get("compras") or 0)
            ingresos_nat = float(ins.get("compras_valor") or 0.0)
            ingresos = ingresos_nat * rate_c  # compras de Meta vienen en moneda de la cuenta
        else:
            num = sum(ventas_agg.get(x["ad_id"], {}).get("num_ventas", 0) for x in ads)
            ingresos_nat = sum(ventas_agg.get(x["ad_id"], {}).get("ingreso_total", 0.0) for x in ads)
            # Cada venta se convierte con SU moneda (país). moneda_v es el respaldo
            # para las ventas cuya moneda no se pudo determinar ('?').
            _pm = {}
            for x in ads:
                for mon, val in (ventas_agg.get(x["ad_id"], {}).get("por_moneda") or {}).items():
                    _pm[mon] = _pm.get(mon, 0.0) + val
            ingresos = _ing_usd(_pm, moneda_v) if _pm else ingresos_nat * rate_v  # -> USD

        # Equivalente en pesos colombianos (COP) del ingreso, como referencia bajo el
        # valor en USD. Solo para ventas propias (Supabase/Sheets), no para Meta.
        _rcop = _rate("COP") or 0.0
        ingresos_cop = (ingresos / _rcop) if (fuente_ventas != "meta" and _rcop and ingresos) else None

        if nivel == "campaign":
            # ¿CBO? (presupuesto a nivel CAMPAÑA). Si lo es, el presupuesto es UNO
            # solo (el pote de la campaña), NO se suma por conjunto.
            es_cbo = any((x.get("budget_nivel") == "campaign") for x in ads)
            if es_cbo:
                presup_nat = _presupuesto_ad(ads[0]["ad_id"])  # todos comparten el mismo
            else:
                # Presupuesto por conjunto: sumar el de cada conjunto (adset) único.
                vistos, presup_nat, hay = set(), 0.0, False
                for x in ads:
                    asid = x.get("adset_id")
                    if asid in vistos:
                        continue
                    vistos.add(asid)
                    p = _presupuesto_ad(x["ad_id"])
                    if p is not None:
                        presup_nat += p
                        hay = True
                presup_nat = presup_nat if hay else None
        else:
            presup_nat = _presupuesto_ad(ads[0]["ad_id"])
        presupuesto = (presup_nat * rate_c) if presup_nat is not None else None

        spend_nat = ins.get("spend")
        spend = (spend_nat * rate_c) if spend_nat is not None else None
        if spend_nat is not None:
            gasto_nat = spend_nat
        elif hay_conexion:
            # Con conexión activa: sin fila de insights = sin entrega = gasto 0.
            # (Antes se estimaba desde el presupuesto e inflaba el total.)
            gasto_nat = 0.0
        else:
            # Sin conexión a Facebook: mostramos un gasto estimado desde el presupuesto.
            gasto_nat = sum((calculos.metricas_periodo_actual(x["ad_id"], ahora) or {}).get(
                "gasto_estimado", 0.0) for x in ads)
        gasto = gasto_nat * rate_c

        cpm = (ins.get("cpm") * rate_c) if ins.get("cpm") is not None else None
        costo_conv_nat = ins.get("costo_conversacion")
        costo_conv = (costo_conv_nat * rate_c) if costo_conv_nat is not None else None

        roas = (ingresos / gasto) if gasto and gasto > 0 else 0.0
        costo_venta = (gasto / num) if num else 0.0
        activos = sum(1 for x in ads if _es_activo(x))
        rep = ads[0]
        # Objeto a prender/apagar según el nivel de la vista.
        if nivel == "campaign":
            status_obj = rep.get("campaign_id")
        elif nivel == "adset":
            status_obj = rep.get("adset_id")
        else:
            status_obj = rep["ad_id"]

        # Datos "desde la última modificación de presupuesto" (período abierto del rep).
        ab = db.periodo_abierto(rep["ad_id"])
        ad_ids_grupo = [x["ad_id"] for x in ads]
        if ab:
            inicio_mod = db.a_fecha(ab["hora_inicio"])
            mins = max(0.0, (ahora - inicio_mod).total_seconds() / 60.0) if inicio_mod else 0.0
            # Gasto REAL desde el cambio. Preferencia:
            #  1) SNAPSHOT (exacto): gasto_lifetime_actual - snapshot guardado al cambiar.
            #  2) Suma del gasto diario real desde la fecha del cambio (aprox. por día).
            #  3) Estimado por presupuesto (solo sin conexión a Facebook).
            _snaps = db.snapshots_periodo_abierto(ad_ids_grupo)
            _todos_snap = bool(_gastolife) and all(
                _snaps.get(aid) is not None for aid in ad_ids_grupo)
            if _todos_snap:
                gmod_nat = sum(max(0.0, (_gastolife.get(str(aid), 0.0) or 0.0) - _snaps[aid])
                               for aid in ad_ids_grupo)
                gmod_es_real = True
            elif _gastodia7:
                _desde_dia = inicio_mod.strftime("%Y-%m-%d") if inicio_mod else "9999"
                gmod_nat = sum(
                    sp for aid in ad_ids_grupo
                    for d, sp in _gastodia7.get(aid, {}).items()
                    if d >= _desde_dia and sp)
                gmod_es_real = True
            else:
                gmod_nat = (float(ab["presupuesto"]) / config.MINUTOS_POR_DIA) * mins
                gmod_es_real = False
            vs_mod = db.ventas_suma(ad_ids_grupo, inicio_mod)
            imod_nat = vs_mod["ingreso_nat"]
            imod_usd = _ing_usd(vs_mod.get("por_moneda"), moneda_v)
            ventas_mod = int(vs_mod.get("num", 0))
            # ROAS "desde el cambio" en USD (gasto e ingreso convertidos, cada uno con
            # su moneda) para que sea correcto aunque cuenta y ventas usen monedas distintas.
            gmod_usd = gmod_nat * rate_c
            roas_mod = (imod_usd / gmod_usd) if gmod_usd > 0 else 0.0
        else:
            inicio_mod, gmod_nat, imod_nat, imod_usd, roas_mod, ventas_mod = \
                None, 0.0, 0.0, 0.0, 0.0, 0
            gmod_es_real = False
        # Presupuesto ANTERIOR (período previo al último cambio), en USD.
        _periodos = db.obtener_periodos(rep["ad_id"])
        presup_anterior = ((float(_periodos[-2]["presupuesto"]) * rate_c)
                           if len(_periodos) >= 2 else None)
        _ncambios = max(0, len(_periodos) - 1)
        # Clave de orden para "Últ. cambio": ISO del último cambio (vacío = sin cambios,
        # queda al fondo). Ordena de más reciente a más antiguo.
        _ultmod_ts = inicio_mod.isoformat() if (inicio_mod and _ncambios > 0) else ""

        # Serie de facturación de los últimos 7 días (en USD) para el mini gráfico.
        # Suma, por día, lo facturado por todos los anuncios del grupo.
        serie7 = []
        # Solo dibujamos la línea de gasto si hay datos de Facebook (si no, quedaría
        # una línea plana en 0 que confunde).
        gasto7 = [] if not _gastodia7 else None
        _g_tmp = []
        for _d in _dias7:
            _pm_d = {}
            for aid in ad_ids_grupo:
                for mon, val in (_diario7.get(aid, {}).get(_d) or {}).items():
                    _pm_d[mon] = _pm_d.get(mon, 0.0) + val
            serie7.append(round(_ing_usd(_pm_d, moneda_v), 2))
            _gas = sum(_gastodia7.get(aid, {}).get(_d, 0.0) for aid in ad_ids_grupo)
            _g_tmp.append(round(_gas * rate_c, 2))
        if gasto7 is None:
            gasto7 = _g_tmp

        filas.append({
            "serie7": serie7, "gasto7": gasto7, "dias7": _dias7,
            "nombre": g["nombre"], "sub": g["sub"], "cuenta": g["cuenta"],
            "moneda": moneda_cuenta, "rate_c": rate_c,
            "activos": activos, "total": len(ads),
            "presupuesto": presupuesto, "presup_nat": presup_nat,
            "presup_anterior": presup_anterior,
            "spend": spend, "gasto": gasto, "gasto_nat": gasto_nat,
            "pct": (spend / presupuesto * 100) if (spend is not None and presupuesto) else None,
            "cpm": cpm, "ctr": ins.get("ctr"), "costo_venta": costo_venta,
            "num": num, "ingresos": ingresos, "ingresos_nat": ingresos_nat,
            "ingresos_cop": ingresos_cop,
            "ganancia": ingresos - (gasto or 0.0), "roas": roas,
            "creado": rep.get("fecha_creacion"), "ult_mod": inicio_mod,
            "num_cambios": _ncambios, "ult_mod_ts": _ultmod_ts,
            "roas_mod": roas_mod, "ingresos_mod": imod_usd,
            "gasto_mod": gmod_nat * rate_c, "ventas_mod": ventas_mod,
            "gmod_es_real": gmod_es_real,
            "conv": ins.get("conversaciones"),
            "impresiones": ins.get("impressions"), "clics": ins.get("clicks"),
            "spend_nat": spend_nat, "compras_meta": ins.get("compras"),
            "compras_valor_meta": ins.get("compras_valor"),
            "costo_conv": costo_conv, "costo_conv_nat": costo_conv_nat,
            # datos para acciones (modificar presupuesto / duplicar / prender-apagar)
            "ad_rep": rep["ad_id"], "ad_ids": [x["ad_id"] for x in ads],
            "adset_rep": rep.get("adset_id"),
            "conexion_id": rep.get("conexion_id"),
            "budget_obj_id": rep.get("budget_obj_id") or rep.get("adset_id"),
            "budget_nivel": rep.get("budget_nivel") or "adset",
            "cuenta_id": rep.get("cuenta_id"), "cuenta_nombre": rep.get("cuenta_nombre"),
            "status_obj_id": status_obj, "status_nivel": nivel,
        })
    filas.sort(key=lambda f: f["roas"], reverse=True)
    return filas


def _num(v):
    """Número con coma decimal, sin símbolo (para la moneda original)."""
    try:
        return f"{float(v):,.2f}".replace(",", "@").replace(".", ",").replace("@", ".")
    except Exception:
        return "—"


def _money_html(usd, cls="", sub=None):
    """Valor en USD (grande). Todo el dashboard va en dólares. `sub` = línea pequeña
    opcional ya formateada (p. ej. el equivalente en pesos de las ventas)."""
    big = f'<div class="big {cls}">{_usd(usd)}</div>'
    if sub:
        big += f'<div class="sub">{sub}</div>'
    return big


def _pesos(cop):
    """Formatea un monto en pesos colombianos, sin centavos (COP no usa decimales).
    Ej.: 16000 -> '16.000 pesos'."""
    try:
        return f"{int(round(float(cop))):,}".replace(",", ".") + " pesos"
    except Exception:
        return None


def _cop_html(cop):
    """Subtítulo con el equivalente en pesos colombianos (para las ventas)."""
    if not cop:
        return None
    return _pesos(cop)


# --- Subtítulo del dashboard: el valor GRANDE siempre va en USD (moneda oficial);
#     debajo se muestra el equivalente en la moneda que el usuario elija (de estas 5).
#     soles = PEN · chi = CLP · ven = VES ---
_MONEDAS_SUBTITULO = ["MXN", "COP", "VES", "CLP", "PEN"]
_DEC_MONEDA = {"MXN": 2, "COP": 0, "VES": 2, "CLP": 0, "PEN": 2}


def _moneda_subtitulo():
    m = db.get_config("moneda_subtitulo", "COP")
    return m if m in _MONEDAS_SUBTITULO else "COP"


def _fmt_local(monto, dec):
    """Formato latino: miles con punto y decimales con coma. Ej. 1.234,56 / 45.000."""
    if dec <= 0:
        return f"{int(round(monto)):,}".replace(",", ".")
    ent, _, fr = f"{monto:,.{dec}f}".partition(".")
    return ent.replace(",", ".") + "," + fr


def _sub_local(usd, cod=None):
    """Subtítulo con el equivalente del valor en USD en la moneda elegida (5 opciones).
    Devuelve None si no hay valor o no hay tipo de cambio."""
    if usd in (None, ""):
        return None
    cod = cod or _moneda_subtitulo()
    tasa = fx.tasa_a_usd(cod)          # USD por 1 unidad de `cod`
    if not tasa:
        return None
    return f"{_fmt_local(float(usd) / tasa, _DEC_MONEDA.get(cod, 2))} {cod}"


def _aplicar_presupuesto_grupo(fila, nuevo_usd):
    """Cambia el presupuesto (en USD, se convierte a la moneda de la cuenta)."""
    rate = fila.get("rate_c") or 1.0
    nativo = (nuevo_usd / rate) if rate else nuevo_usd
    hay = bool(fb._conexiones_efectivas()) if fb.SDK_DISPONIBLE else False
    if fb.SDK_DISPONIBLE and hay and fila.get("budget_obj_id"):
        r = fb.actualizar_presupuesto(fila["budget_obj_id"], fila.get("budget_nivel", "adset"),
                                      nativo, fila.get("conexion_id"), fila.get("moneda"))
        if not r["ok"]:
            return {"ok": False, "error": r["error"]}
        _cambiar_periodo_snapshot(fila["ad_ids"], nativo)
        return {"ok": True, "solo_local": False, "nativo": nativo}
    for aid in fila["ad_ids"]:
        db.cambiar_periodo(aid, nativo)
    return {"ok": True, "solo_local": True, "nativo": nativo}


def _rango_actual(ahora):
    """Devuelve (date_preset, since, until, cutoff, hasta) según el filtro de rango."""
    rango_lbl = st.session_state.get("f_rango", "Hoy")
    if rango_lbl == "Personalizado (calendario)":
        rp = st.session_state.get("f_rango_pers")
        d = h = None
        if isinstance(rp, (list, tuple)):
            if len(rp) == 2 and rp[0] and rp[1]:
                d, h = rp[0], rp[1]
            elif len(rp) == 1 and rp[0]:      # un solo día elegido
                d = h = rp[0]
        elif rp:                               # date_input devolvió una sola fecha
            d = h = rp
        if d and h:
            return ("today", d.strftime("%Y-%m-%d"), h.strftime("%Y-%m-%d"),
                    datetime.combine(d, datetime.min.time()),
                    datetime.combine(h, datetime.min.time()) + timedelta(days=1))
    medianoche = ahora.replace(hour=0, minute=0, second=0, microsecond=0)
    manana = medianoche + timedelta(days=1)
    if rango_lbl == "Hoy":
        # ACOTADO a un solo día: [hoy 00:00, mañana 00:00). Antes quedaba abierto
        # (hasta=None) y cualquier venta con fecha futura mal leída caía en "Hoy".
        return "today", "", "", medianoche, manana
    if rango_lbl == "Ayer":
        # cutoff = ayer 00:00, hasta = hoy 00:00; date_preset 'yesterday' usa la zona
        # horaria de la cuenta en Facebook (gasto más exacto).
        return "yesterday", "", "", medianoche - timedelta(days=1), medianoche
    if rango_lbl == "Este mes":
        return "this_month", "", "", medianoche.replace(day=1), manana
    RANGO = {
        "Últimos 7 días": ("last_7d", ahora - timedelta(days=7)),
        "Últimos 30 días": ("last_30d", ahora - timedelta(days=30)),
        "Máximo": ("maximum", None),
    }
    dp, cut = RANGO.get(rango_lbl, ("today", medianoche))
    # Tope superior = mañana 00:00 (excepto Máximo): descarta ventas con fecha futura.
    tope = None if rango_lbl == "Máximo" else manana
    return dp, "", "", cut, tope


_gasto_pais_cache = _CacheFB(
    "gasto_pais",
    lambda date_preset, since="", until="": fb.gasto_por_pais(
        date_preset, {"since": since, "until": until} if (since and until) else None),
    900)


def _llamadas_dashboard(date_preset, since, until):
    """Las 4 descargas de Facebook que necesita el Dashboard para un rango."""
    return [(_gasto_pais_cache, (date_preset, since, until)),
            (_insights_cache, (date_preset, "ad", since, until)),
            (_gasto_diario_cache, ("last_7d",)),
            (_gasto_lifetime_cache, ())]


def _precalentar_fb(llamadas, esperar=True):
    """Descarga EN PARALELO las que aún no estén guardadas. Antes iban una tras otra
    (país 4,9 s + insights 6,4 s + 7 días 4,6 s + acumulado 8,2 s ≈ 24 s); en paralelo
    tarda lo que la más lenta."""
    from concurrent.futures import ThreadPoolExecutor
    alm = _swr_almacen()
    with alm["lock"]:
        faltan = [(c, a) for c, a in llamadas if (c.nombre,) + tuple(a) not in alm["datos"]]
    if len(faltan) < 2:
        return                                   # 0 o 1: no vale la pena paralelizar
    ex = ThreadPoolExecutor(max_workers=len(faltan))
    futs = [ex.submit(c._cargar, a) for c, a in faltan]
    ex.shutdown(wait=False)
    if esperar:
        for f in futs:
            try:
                f.result()
            except Exception:
                pass                             # el llamado normal reintenta y muestra el error


def _hay_conexion_fb():
    try:
        return bool(fb.SDK_DISPONIBLE and fb._conexiones_efectivas())
    except Exception:
        return False


@st.cache_resource(show_spinner=False)
def _precalentar_al_arrancar(date_preset, since, until):
    """Una vez por proceso, en cuanto alguien abre la app (aunque sea el login), empieza a
    descargar por detrás los datos del Dashboard. Así, al entrar, ya están listos."""
    if _hay_conexion_fb():
        threading.Thread(target=_precalentar_fb,
                         args=(_llamadas_dashboard(date_preset, since, until),),
                         daemon=True).start()
    return True


def seccion_por_pais():
    """Gasto (de Facebook) y facturación (si las ventas traen país) por país."""
    ahora = db.ahora()
    date_preset, since, until, cutoff, hasta = _rango_actual(ahora)

    # Gasto por país (breakdown de Facebook) -> USD
    gasto = {}
    for r in _gasto_pais_cache(date_preset, since, until):
        nombre = fb.pais_nombre(r["country"])
        gasto[nombre] = gasto.get(nombre, 0.0) + r["spend"] * fx.tasa_a_usd(r["moneda"])

    # Facturación por país (solo ventas que traen país) -> USD
    mv = db.get_config("moneda_ventas", "auto")
    if mv == "auto":
        monedas = [a.get("cuenta_moneda") for a in db.obtener_anuncios() if a.get("cuenta_moneda")]
        mv = max(set(monedas), key=monedas.count) if monedas else "USD"
    _rc = {}

    def _r(m):
        m = (m or "USD").upper()
        if m not in _rc:
            _rc[m] = fx.tasa_a_usd(m)
        return _rc[m]

    ingresos, ventas_n = {}, {}
    for pais_raw, d in db.ventas_por_pais(cutoff, hasta).items():
        nombre = fb.pais_nombre(pais_raw) if len(str(pais_raw)) <= 3 else str(pais_raw).strip().title()
        # Cada venta se convierte con SU moneda (la del país); '?' usa el respaldo mv.
        ing_usd = sum(val * _r(mv if mon == "?" else mon)
                      for mon, val in (d.get("por_moneda") or {}).items())
        ingresos[nombre] = ingresos.get(nombre, 0.0) + ing_usd
        ventas_n[nombre] = ventas_n.get(nombre, 0) + d["num"]

    st.subheader("Rendimiento por país")
    paises = sorted(set(gasto) | set(ingresos))
    if not paises:
        st.caption("El **gasto por país** aparece al conectar Facebook y pulsar Recargar. "
                   "La **facturación por país** aparece si tus ventas traen una columna de país "
                   "(configúrala en Configuración → Supabase, o agrega una columna 'Pais' al Excel).")
        return
    filas = []
    for p in paises:
        g = gasto.get(p, 0.0)
        ing = ingresos.get(p, 0.0)
        filas.append({"País": p, "Gasto (USD)": round(g, 2),
                      "Facturación (USD)": round(ing, 2),
                      "Ventas": ventas_n.get(p, 0),
                      "ROAS": round((ing / g), 2) if g > 0 else 0.0,
                      "Ganancia (USD)": round(ing - g, 2)})
    df = pd.DataFrame(filas).sort_values("Gasto (USD)", ascending=False)
    st.dataframe(df, use_container_width=True, hide_index=True, column_config={
        "Gasto (USD)": st.column_config.NumberColumn(format="$%.2f"),
        "Facturación (USD)": st.column_config.NumberColumn(format="$%.2f"),
        "Ganancia (USD)": st.column_config.NumberColumn(format="$%.2f"),
        "ROAS": st.column_config.NumberColumn(format="%.2f x"),
    })
    if not ingresos:
        st.caption("Solo se ve el gasto por país. Para ver la **facturación por país**, agrega el "
                   "país a tus ventas (columna 'Pais' en el Excel o mapea la columna en Supabase).")


def _seccion_ia(filas, contexto):
    """Asistente de IA tipo chat, al final del Dashboard."""
    with st.expander("🤖 Asistente IA — pregúntale sobre tus anuncios", expanded=False):
        if not ia.disponible():
            st.info("Actívalo en **Configuración → IA**: elige el proveedor "
                    "(OpenAI o Anthropic) y pega tu API key. (También sirve poner "
                    "OPENAI_API_KEY / ANTHROPIC_API_KEY como variable de entorno.)")
            return
        st.caption(f"Proveedor: **{ia.proveedor()}** · modelo `{ia.modelo()}`. Analiza los "
                   "anuncios del rango/filtros actuales. Ej.: «¿Cuáles activos tienen ROAS por "
                   "debajo del promedio?» · «¿Qué anuncios no tienen ni una venta?» · «Top 5 por "
                   "utilidad» · «¿Cuáles conviene pausar y por qué?».")
        hist = st.session_state.setdefault("ia_hist", [])
        for m in hist:
            with st.chat_message("user" if m["role"] == "user" else "assistant"):
                st.markdown(m["texto"])
        preg = st.text_input("Escribe tu pregunta", key="ia_preg",
                             placeholder="¿Cuáles anuncios no tienen ni una venta?",
                             label_visibility="collapsed")
        c1, c2 = st.columns([2, 1])
        if c1.button("Preguntar a la IA", type="primary", key="ia_btn", use_container_width=True):
            if not preg.strip():
                st.warning("Escribe una pregunta.")
            else:
                with st.spinner("Analizando tus anuncios con IA…"):
                    try:
                        hmodel = [{"role": m["role"], "content": m["texto"]} for m in hist]
                        resp = ia.preguntar(preg, filas, contexto, historial=hmodel)
                        hist.append({"role": "user", "texto": preg})
                        hist.append({"role": "assistant", "texto": resp})
                        st.rerun()
                    except Exception as e:
                        st.error(f"No pude responder: {e}")
        if c2.button("Limpiar chat", key="ia_clear", use_container_width=True):
            st.session_state["ia_hist"] = []
            st.rerun()


def seccion_vista_general():
    ahora = db.ahora()

    # Ver por + Estado ARRIBA (Buscar, Rango y demás filtros están en el sidebar).
    ct1, ct2 = st.columns([2.2, 2.0])
    with ct1:
        nivel_lbl = st.segmented_control(
            "Ver por", ["Campaña", "Conjunto de anuncios", "Anuncio"],
            default=st.session_state.get("f_nivel", "Conjunto de anuncios"),
            key="f_nivel") or "Conjunto de anuncios"
    with ct2:
        # "Estado" usa el MISMO estilo neón que "Ver por" (unificado con toda la app).
        st.segmented_control(
            "Estado", ["Activos", "Apagados", "Todos"],
            default=st.session_state.get("f_estado", "Activos"), key="f_estado")
    nivel = _NIVELES.get(nivel_lbl, "adset")

    filtro = st.session_state.get("f_estado") or "Activos"
    rango_lbl = st.session_state.get("f_rango", "Hoy")
    cuentas_sel = st.session_state.get("f_cuenta", []) or []
    business_sel = st.session_state.get("f_business", []) or []
    pais_sel = st.session_state.get("f_pais", "Todos")

    date_preset, since, until, cutoff, hasta_dt = _rango_actual(ahora)

    todos = db.obtener_anuncios(solo_activos=False)
    # Excluir anuncios HUÉRFANOS: los de una conexión (business) que ya se eliminó.
    # (ENV = conexion_id NULL/0 siempre válido.) Así no aparecen cuentas fantasma.
    _cx_ids = {str(c["id"]) for c in db.obtener_conexiones()}
    todos = [a for a in todos
             if a.get("conexion_id") in (None, 0, "0") or str(a.get("conexion_id")) in _cx_ids]
    if filtro == "Activos":
        anuncios = [a for a in todos if _es_activo(a)]
    elif filtro == "Apagados":
        anuncios = [a for a in todos if not _es_activo(a)]
    else:
        anuncios = todos
    if business_sel:
        conexiones = db.obtener_conexiones()
        anuncios = [a for a in anuncios
                    if _alias_conexion(a.get("conexion_id"), conexiones) in business_sel]
    if cuentas_sel:
        anuncios = [a for a in anuncios if (a.get("cuenta_nombre") or "—") in cuentas_sel]
    campanas_sel = st.session_state.get("f_campana", []) or []
    if campanas_sel:
        anuncios = [a for a in anuncios if a.get("campaign_nombre") in campanas_sel]
    productos_sel = st.session_state.get("f_producto", []) or []
    if productos_sel:
        sel_norm = {_norm_txt(p) for p in productos_sel}
        # 1) Cruce por ad_id: anuncios cuyas ventas son de un producto seleccionado.
        mapa = db.ad_ids_por_producto()
        ids_ok = set()
        for prod, ids in mapa.items():
            if _norm_txt(prod) in sel_norm:
                ids_ok |= ids

        # 2) Respaldo por nombre: anuncios sin ventas aún cuyo nombre contiene el
        #    producto (así un anuncio nuevo que aún no vende también aparece).
        def _tiene_producto(a):
            if str(a.get("ad_id")) in ids_ok:
                return True
            blob = _norm_txt((a.get("campaign_nombre") or "") + " "
                             + (a.get("adset_nombre") or "") + " " + (a.get("nombre") or ""))
            return any(pn and pn in blob for pn in sel_norm)
        anuncios = [a for a in anuncios if _tiene_producto(a)]
    if pais_sel != "Todos":
        anuncios = [a for a in anuncios if (a.get("cuenta_pais") or "—") == pais_sel]
    # Solo en vigilancia: deja únicamente los anuncios marcados.
    if st.session_state.get("f_solo_vig"):
        _vig = _get_vigilados()
        anuncios = [a for a in anuncios if str(a.get("ad_id")) in _vig]

    # Búsqueda: sobre los anuncios crudos, en TODOS los nombres (anuncio, conjunto,
    # campaña, cuenta) y el ID; insensible a acentos y por palabras (todas deben estar).
    q = (st.session_state.get("f_buscar") or "").strip()
    if q:
        palabras = [_norm_txt(w) for w in q.split() if w]

        def _match_busqueda(a):
            blob = _norm_txt(" ".join(str(a.get(k) or "") for k in
                             ("nombre", "adset_nombre", "campaign_nombre",
                              "cuenta_nombre", "ad_id", "adset_id", "campaign_id")))
            return all(w in blob for w in palabras)
        anuncios = [a for a in anuncios if _match_busqueda(a)]

    fuente = db.get_config("fuente_ventas", "todas")

    if not anuncios:
        st.info("No hay datos para este filtro. En la barra lateral (o arriba) pulsa **Recargar** "
                "para traer los anuncios de Facebook.")
        return

    # Insights SIEMPRE a nivel anuncio (una sola llamada, reutilizable en todas las
    # vistas); se agregan por conjunto/campaña en Python.
    insights = _insights_cache(date_preset, "ad", since, until)
    fuente = db.get_config("fuente_ventas", "todas")
    ventas_agg = db.ventas_agg_por_ad(cutoff, hasta_dt,
                                      fuente if fuente != "meta" else "todas")
    filas = _construir_filas(anuncios, nivel, insights, ventas_agg, ahora)

    # Ventas realmente SIN ad_id (POST ID vacío), SIEMPRE dentro del rango de fechas
    # (ventas_agg ya viene filtrado por cutoff/hasta). Se suman al total. Las ventas
    # con un ID que no coincide con ningún anuncio (huérfanas) NO se cuentan aquí:
    # esas se explican en el "Cuadre de ventas" para no inflar el número.
    sin_adid = None
    # Las ventas "sin ad id" NO se pueden atribuir a una campaña/anuncio/cuenta concreta.
    # Si hay un filtro que acota por debajo del Business (campaña, producto, cuenta, país,
    # búsqueda o vigilancia), NO se suman al total (si no, inflan la ganancia como si
    # fueran de ese filtro). Con solo Business (o sin filtro) sí se incluyen.
    _filtro_acota = bool(cuentas_sel or campanas_sel or productos_sel
                         or (pais_sel != "Todos") or q or st.session_state.get("f_solo_vig"))
    if fuente != "meta" and not _filtro_acota:
        moneda_v = db.get_config("moneda_ventas", "auto")
        if moneda_v and moneda_v != "auto":
            rate_sa = fx.tasa_a_usd(moneda_v)
        else:
            from collections import Counter
            monc = Counter((a.get("cuenta_moneda") or "USD") for a in todos)
            rate_sa = fx.tasa_a_usd(monc.most_common(1)[0][0] if monc else "USD")
        # Ventas SIN ad_id por fuente -> se atribuyen al Business de su fuente. Si hay
        # filtro de Business activo, solo cuentan las fuentes de ESE Business.
        sin_por_fuente = db.ventas_sin_adid_por_fuente(cutoff, hasta_dt)
        mapa_biz = _business_por_fuente()
        _fb_moneda = (moneda_v if (moneda_v and moneda_v != "auto")
                      else (monc.most_common(1)[0][0] if monc else "USD"))
        sa_num, sa_ing_usd = 0, 0.0
        for fnt, d in sin_por_fuente.items():
            if business_sel:
                bizs = mapa_biz.get(fnt) or []
                if not (set(bizs) & set(business_sel)):
                    continue   # ninguna de sus Business está en el filtro
            sa_num += int(d.get("num") or 0)
            # Cada venta sin ad_id se convierte con SU moneda (por país); las de moneda
            # desconocida ('?') usan el respaldo _fb_moneda.
            for mon, val in (d.get("por_moneda") or {}).items():
                sa_ing_usd += val * fx.tasa_a_usd(_fb_moneda if mon == "?" else mon)
        if sa_num:
            sin_adid = {"num": sa_num, "ingreso_usd": sa_ing_usd}

    _render_totales(filas, sin_adid)

    # Solo mostramos aviso si Facebook frenó (el gasto puede quedar corto). La frescura
    # rutinaria del gasto ya no se muestra (ruido); el botón ↻ Actualizar la refresca.
    if fb._throttled_reciente():
        st.caption("⚠️ Facebook frenó hace poco: puede que el gasto de algunas cuentas "
                   "esté **incompleto**. Al liberarse se corrige solo.")

    _cuadre_ventas(todos, ventas_agg, filas, rango_lbl, cutoff, hasta_dt)

    # La IA se renderiza al FINAL del dashboard (pagina_dashboard); aquí solo guardamos
    # los datos ya calculados para que los use.
    st.session_state["_ia_filas"] = filas
    st.session_state["_ia_contexto"] = (
        f"Vista por: {nivel_lbl} · estado: {filtro} · rango: {rango_lbl} · "
        f"{len(filas)} elementos · montos en USD")

    if not insights:
        st.info("El **gasto**, CPM y conversaciones vienen de Facebook. Aún no se ven porque no "
                "hay conexión activa: agrega un token en **Configuración → Conexiones** y pulsa "
                "**Recargar**. Mientras tanto el gasto es estimado.")

    filas = _ordenar_filas(filas)
    st.markdown(_TABLA_CSS, unsafe_allow_html=True)
    _barra_acciones_conjunto(filas)
    # Contenedor con key -> clase .st-key-tabla_ads: en celular la tabla se desliza
    # de lado en vez de apilar cada celda (ver _inject_responsive_css).
    filas_pag, pag, paginas, total, tam = _paginar(filas, nivel)
    if paginas > 1:
        ini = (pag - 1) * tam
        st.caption(f"Mostrando {ini + 1}–{ini + len(filas_pag)} de {total} · página {pag} de {paginas}")
    with st.container(key="tabla_ads"):
        _render_lista_nativa(filas_pag, nivel)
    _controles_pagina(pag, paginas, total)


# Paginación de la tabla. Sin ella, "Apagados" (o "Todos") dibujaba TODOS los anuncios
# de la historia: cientos de filas con casilla, interruptor, 3 botones y mini gráfico.
# El navegador tardaba más de un minuto en pintarlas y, mientras tanto, ningún botón
# respondía (Info, Presupuesto, Duplicar, el interruptor). Los totales de arriba siguen
# calculándose con TODAS las filas; solo se dibujan las de la página actual.
_TAMANOS_PAGINA = [25, 50, 100]


def _paginar(filas, nivel):
    total = len(filas)
    tam = st.session_state.get("tabla_tam", _TAMANOS_PAGINA[0])
    firma = (nivel, st.session_state.get("f_estado"), total, tam)
    if st.session_state.get("_tabla_firma") != firma:   # cambió el filtro → página 1
        st.session_state["_tabla_firma"] = firma
        st.session_state["tabla_pag"] = 1
    paginas = max(1, -(-total // tam))
    pag = min(max(1, int(st.session_state.get("tabla_pag", 1))), paginas)
    st.session_state["tabla_pag"] = pag
    return filas[(pag - 1) * tam: pag * tam], pag, paginas, total, tam


def _controles_pagina(pag, paginas, total):
    if total <= _TAMANOS_PAGINA[0]:
        return
    c = st.columns([1.1, 1.1, 2.4, 1.4], vertical_alignment="bottom")
    if c[0].button("◀ Anterior", key="pag_ant", disabled=pag <= 1, use_container_width=True):
        st.session_state["tabla_pag"] = pag - 1
        st.rerun()
    if c[1].button("Siguiente ▶", key="pag_sig", disabled=pag >= paginas, use_container_width=True):
        st.session_state["tabla_pag"] = pag + 1
        st.rerun()
    c[2].markdown(f"<div style='padding-bottom:8px;color:var(--sub)'>Página <b>{pag}</b> de "
                  f"<b>{paginas}</b> · {total} filas</div>", unsafe_allow_html=True)
    c[3].selectbox("Filas por página", _TAMANOS_PAGINA, key="tabla_tam")


# Columnas ordenables: etiqueta -> (clave del dato, es_texto)
_COLS_SORT = {
    "nombre": ("nombre", True), "presupuesto": ("presupuesto", False),
    "gasto": ("gasto", False), "cpm": ("cpm", False), "num": ("num", False),
    "ingresos": ("ingresos", False), "ganancia": ("ganancia", False),
    "roas": ("roas", False), "conv": ("conv", False), "costo_conv": ("costo_conv", False),
    "costo_venta": ("costo_venta", False), "cuenta": ("cuenta", True),
    "ult_mod": ("ult_mod_ts", True),
}


def _ordenar_filas(filas):
    sort = st.query_params.get("sort", "roas")
    direc = st.query_params.get("dir", "desc")
    if sort not in _COLS_SORT:
        sort = "roas"
    clave, es_texto = _COLS_SORT[sort]

    def keyf(f):
        v = f.get(clave)
        if es_texto:
            return str(v or "").lower()
        return (v is None, v if v is not None else 0)
    filas.sort(key=keyf, reverse=(direc == "desc"))
    return filas


def _cuadre_ventas(todos, ventas_agg, filas, rango_lbl, cutoff=None, hasta=None):
    """Desglose de las ventas de ESTA FECHA (ventas_agg ya viene filtrado por el rango):
    total en la base = mostradas + ocultas por filtro + sin ad id + huérfanas.
    Todo se cuenta SOLO dentro de la fecha del filtro."""
    ids_conocidos = {str(a.get("ad_id")) for a in todos}
    total_rango = sum(int(v.get("num_ventas") or 0) for v in ventas_agg.values())
    mostradas = sum(int(f["num"] or 0) for f in filas)
    sin_id, huerfanas, huerf_detalle = 0, 0, []
    for ad_id, v in ventas_agg.items():
        n = int(v.get("num_ventas") or 0)
        aid = str(ad_id).strip()
        if aid.lower() in ("", "nan", "none"):
            sin_id += n
        elif aid not in ids_conocidos:
            huerfanas += n
            huerf_detalle.append((aid, n))
    ocultas = max(0, total_rango - mostradas - sin_id - huerfanas)
    huerf_detalle.sort(key=lambda x: -x[1])
    titulo = f"🧮 Cuadre de ventas — {total_rango} en «{rango_lbl}»"
    with st.sidebar.expander(titulo, expanded=False):
        st.markdown(
            f"**{total_rango}** venta(s) registradas en la base para **«{rango_lbl}»** "
            "(solo esta fecha). Se reparten así:\n\n"
            f"- ✅ **{mostradas}** se muestran en la tabla (anuncios visibles).\n"
            f"- 🏷️ **{sin_id}** sin AD ID (fila vacía) — sí van en el total.\n"
            f"- 🔁 **{ocultas}** ocultas por filtros (Estado/País/Cuenta/Buscar): existen "
            "pero no pasan el filtro. Pon **Estado = Todos** y **País = Todos**.\n"
            f"- ❓ **{huerfanas}** huérfanas: su ID no coincide con ningún anuncio cargado "
            "(el anuncio es de una cuenta/token que no está conectado, o fue borrado). "
            "Conecta/recarga esa cuenta para atribuirlas.")
        if huerf_detalle:
            st.caption("IDs huérfanos (más ventas primero):")
            st.dataframe(
                pd.DataFrame([{"ad_id": a, "ventas": n} for a, n in huerf_detalle[:25]]),
                hide_index=True, use_container_width=True)
        # Desglose por fuente (para ver de dónde salen las 'sin ad id').
        try:
            por_fuente = db.ventas_por_fuente_rango(cutoff, hasta)
        except Exception:
            por_fuente = []
        if por_fuente:
            st.caption("Por fuente (en esta fecha):")
            st.dataframe(
                pd.DataFrame([{"Fuente": r["fuente"], "Con ad_id": r["con_id"],
                               "Sin ad_id": r["sin_id"], "Total": r["total"]}
                              for r in por_fuente]),
                hide_index=True, use_container_width=True)
        st.caption("Si ves MUCHAS 'sin ad id' o un total mayor al de tu Excel/Sheet, casi "
                   "seguro son de importaciones viejas mal fechadas. Límpialas en "
                   "**Configuración → Fuentes de ventas → Excel → Limpieza de ventas**.")


def _render_totales(filas, sin_adid=None):
    gasto = sum(f["gasto"] or 0 for f in filas)
    ingresos = sum(f["ingresos"] or 0 for f in filas)
    num = sum(f["num"] or 0 for f in filas)
    conv = sum((f["conv"] or 0) for f in filas)
    # Ventas sin ad_id (o no atribuibles): se SUMAN al conteo/ingresos totales.
    sa_num = int((sin_adid or {}).get("num", 0) or 0)
    sa_ing = float((sin_adid or {}).get("ingreso_usd", 0.0) or 0.0)
    num += sa_num
    ingresos += sa_ing
    roas = (ingresos / gasto) if gasto > 0 else 0.0
    ganancia = ingresos - gasto
    costo_venta = (gasto / num) if num > 0 else 0.0
    costo_conv = (gasto / conv) if conv > 0 else 0.0

    # Todo el dashboard va en dólares. Como única referencia en moneda local, bajo
    # "Ingresos" mostramos su equivalente en PESOS COLOMBIANOS (COP), y solo cuando las
    # ventas son propias (Supabase/Sheets) — no para las compras que vienen de Meta.
    # Selector de la moneda del subtítulo, ARRIBA de las tarjetas KPI. El valor
    # grande siempre es USD (oficial); debajo, el equivalente en la moneda elegida.
    _c1, _ = st.columns([1, 4])
    csel = _c1.selectbox(
        "Ver equivalente en", _MONEDAS_SUBTITULO,
        index=_MONEDAS_SUBTITULO.index(_moneda_subtitulo()),
        key="sel_moneda_subtitulo",
        help="El valor principal siempre está en dólares (moneda oficial). "
             "Debajo verás su equivalente en la moneda que elijas.")
    if csel != _moneda_subtitulo():
        db.set_config("moneda_subtitulo", csel)

    ingresos_cop = sum(f.get("ingresos_cop") or 0.0 for f in filas)
    # Subtítulo (equivalente en la moneda elegida) bajo cada valor en dinero.
    # Ingresos solo cuando son propios (Supabase/Sheets), como antes.
    nat = {
        "Gasto total": _sub_local(gasto, csel),
        "Ingresos": (_sub_local(ingresos, csel) if ingresos_cop else None),
        "Costo/venta": _sub_local(costo_venta, csel),
        "Costo/conv": _sub_local(costo_conv, csel),
        "Ganancia": _sub_local(ganancia, csel),
    }

    # Paleta uniforme: tinta para números de venta, cobalto para inversión (Gasto),
    # semáforo (ámbar/crimson) solo para señalar. Sin neón como texto, sin efectos.
    tarjetas = [
        ("Gasto total", _usd(gasto), C_BLUE),          # cobalto = inversión
        ("Ventas", f"{num:,}".replace(",", "."), C_PURPLE),  # púrpura
        ("Ingresos", _usd(ingresos), C_GREEN),          # verde
        ("ROAS", f"{roas:.2f}x", _roas_color(roas)),      # semáforo (verde bueno)
        ("Costo/venta", _usd(costo_venta), C_AMBER),    # ámbar
        ("Costo/conv", _usd(costo_conv), C_CYAN),      # cian
        ("Ganancia", ("+" if ganancia >= 0 else "") + _usd(ganancia),
         C_GREEN if ganancia >= 0 else C_RED),      # verde / crimson
    ]
    # Tasa de conversión: % de conversaciones que terminan en compra (ventas/conv * 100).
    # Va como línea pequeña bajo la tarjeta de Ganancia (UTIL.).
    conv_pct = (num / conv * 100.0) if conv > 0 else 0.0
    extras = {
        "Ganancia": (f'<div class="tnat" style="color:var(--c-purple)" '
                     f'title="Conversaciones que terminan en compra (ventas ÷ conversaciones)">'
                     f'Conv→compra {conv_pct:.1f}%</div>'),
    }
    cards = "".join(
        f'<div class="tcard" style="--acc:{c}"><div class="tlbl">{t}</div>'
        f'<div class="tval" style="color:{c}">{v}</div>'
        + (f'<div class="tnat">{nat.get(t)}</div>' if nat.get(t) else '')
        + extras.get(t, '')
        + '</div>'
        for t, v, c in tarjetas)
    st.markdown(
        '<style>.trow{display:flex;gap:12px;flex-wrap:wrap;margin:2px 0 10px;}'
        '.tcard{flex:1;min-width:120px;background:var(--card);'
        'border:1px solid var(--card-brd);border-radius:16px;padding:16px 16px 14px;}'
        ".tlbl{font-family:'Archivo',sans-serif;font-size:10.5px;text-transform:uppercase;"
        'letter-spacing:.1em;color:var(--sub);font-weight:400;}'
        ".tval{font-family:'Archivo',sans-serif;font-weight:400;font-size:39px;margin-top:8px;line-height:1;}"
        ".tnat{font-family:'Archivo',sans-serif;font-size:11px;font-weight:400;"
        'color:var(--sub);margin-top:6px;}</style>'
        f'<div class="trow">{cards}</div>', unsafe_allow_html=True)

    # Nota chica de ventas sin ad_id (van incluidas en el total de arriba).
    if sa_num:
        st.markdown(
            f'<div style="font-size:11px;color:var(--sub);margin:-4px 0 10px;'
            f"font-family:'Archivo',sans-serif;\" "
            f'title="Sí están incluidas en el total; no se pudieron atribuir a un anuncio '
            f'(fila sin POST ID o ID que no coincide).">'
            f'🏷️ Sin ad id: <b style="color:{C_WARN};">{sa_num}</b> venta(s) · {_usd(sa_ing)}'
            f'</div>', unsafe_allow_html=True)


_GRID_TMPL = ("3.2fr .9fr .8fr .9fr .55fr .85fr .8fr .55fr .85fr .95fr .85fr .6fr")


def _estado_cell(f, nivel):
    if f["activos"] and (nivel == "ad" or f["activos"] == f["total"]):
        return '<span class="pill pill-run">Corriendo</span>'
    if f["activos"]:
        return f'<span class="pill pill-run">{f["activos"]}/{f["total"]}</span>'
    return '<span class="pill pill-off">Pausado</span>'


def _hace_amigable(dt, ahora) -> str:
    """Tiempo transcurrido en formato humano: minutos → horas → días → fecha.
    (Evita cosas como 'hace 191 horas'.)"""
    if not dt:
        return "—"
    seg = int((ahora - dt).total_seconds())
    if seg < 60:
        return "hace un momento"
    mins = seg // 60
    if mins < 60:
        return f"hace {mins} min"
    horas = mins // 60
    if horas < 24:
        return f"hace {horas} h"
    dias = horas // 24
    if dias <= 13:
        return f"hace {dias} día" + ("s" if dias != 1 else "")
    return _fecha_corta(dt.isoformat())


def _perf_help_text(f, ahora) -> str:
    """Texto (markdown) del tooltip del botón ⓘ: rendimiento desde el último cambio."""
    umod = f.get("ult_mod")
    if not umod:
        return ("Sin cambios de presupuesto registrados.\n\n"
                "Haz clic para ver el detalle y la gráfica de 7 días.")
    roas = f.get("roas_mod") or 0.0
    ventas = int(f.get("ventas_mod") or 0)
    ingreso = f.get("ingresos_mod") or 0.0
    gasto_mod = f.get("gasto_mod") or 0.0
    # ROAS: con gasto 0 no se puede dividir. Si hay ventas, es "excelente" (no 0.00x rojo);
    # normalmente es porque Facebook aún no reporta el gasto de la última hora.
    if gasto_mod <= 0:
        if ingreso > 0:
            roas_txt, emoji = "— · aún sin gasto reportado desde el cambio", "⏳"
        else:
            roas_txt, emoji = "—", ""
    else:
        roas_txt = f"{roas:.2f}x"
        emoji = "🟢" if roas > 2 else "🟡" if roas >= 1 else "🔴"
    # El "$" activa el modo fórmula (LaTeX) del tooltip -> hay que escaparlo.
    def _d(v):
        return _usd(v).replace("$", "\\$")
    # Presupuesto: anterior → actual.
    p_act = f.get("presupuesto")
    p_ant = f.get("presup_anterior")
    if p_ant is not None and p_act is not None:
        presup_line = f"Presupuesto: **{_d(p_ant)}** → **{_d(p_act)}**  \n"
    elif p_act is not None:
        presup_line = f"Presupuesto: **{_d(p_act)}** (sin cambios previos)  \n"
    else:
        presup_line = ""
    _glbl = "Gasto publicitario" if f.get("gmod_es_real") else "Gasto (estimado)"
    return (
        f"**Rendimiento desde el último cambio** · {_hace_amigable(umod, ahora)}\n\n"
        f"{presup_line}"
        f"Ventas: **{ventas}**  \n"
        f"{_glbl}: **{_d(gasto_mod)}**  \n"
        f"Ingreso: **{_d(ingreso)}**  \n"
        f"ROAS: **{roas_txt}** {emoji}\n\n"
        f"Haz clic para ver el detalle y la gráfica de 7 días.")


def _perf_block_html(f, ahora) -> str:
    """Bloque 'Rendimiento desde el último cambio de presupuesto' (usado en la
    card de detalle). Datos en tiempo real desde SQLite."""
    umod = f.get("ult_mod")
    if not umod:
        return ('<div class="perf-block"><div class="perf-line">'
                '<span class="perf-time">Sin cambios de presupuesto registrados</span>'
                '</div></div>')
    mins = max(0, int((ahora - umod).total_seconds() // 60))
    hace = _hace_amigable(umod, ahora)
    roas = f.get("roas_mod") or 0.0
    ventas = int(f.get("ventas_mod") or 0)
    ingreso = f.get("ingresos_mod") or 0.0
    if roas > 2:
        col, emoji = "#5ee7a0", "🟢"
    elif roas >= 1:
        col, emoji = "#f5c451", "🟡"
    else:
        col, emoji = "#ff8b84", "🔴"
    pct = max(0.0, min(roas / 3.0, 1.0)) * 100.0
    alerta = mins > 30 and roas < 1.5
    cls = "perf-block perf-alert" if alerta else "perf-block"
    warn = '<span class="perf-warn">⚠️</span>' if alerta else ''
    return (
        f'<div class="{cls}">'
        f'<div class="perf-line">{warn}'
        f'<span class="perf-time">{hace}</span> <span class="perf-sep">|</span> '
        f'<b>{ventas}</b> vtas <span class="perf-sep">|</span> '
        f'<b>{_usd(ingreso)}</b> <span class="perf-sep">|</span> '
        f'ROAS <b style="color:{col}">{roas:.2f}x {emoji}</b></div>'
        f'<div class="perf-bar">'
        f'<div class="perf-fill" style="width:{pct:.0f}%"></div>'
        f'<div class="perf-marker"></div></div></div>')


def _limpiar_seleccion(filas):
    for f in filas:
        st.session_state.pop(f"sel_{f['sub']}", None)


def _bulk_estado(sel, activar):
    ok, err = 0, []
    for f in sel:
        r = fb.cambiar_estado(f["status_obj_id"], f.get("status_nivel", "ad"),
                              activar, f.get("conexion_id"))
        if r.get("ok"):
            db.set_estado_ads(f["ad_ids"], activar)
            _bitacora_estado(f, activar)
            ok += 1
        else:
            err.append(r.get("error", ""))
    verbo = "activado(s)" if activar else "pausado(s)"
    st.session_state["_estado_msg"] = ("ok" if ok else "err",
        f"{ok} {verbo}." + (f" {len(err)} con error." if err else ""))


def _barra_acciones_conjunto(filas):
    """Barra de acciones para modificar VARIOS anuncios a la vez (los seleccionados)."""
    sel = [f for f in filas if st.session_state.get(f"sel_{f['sub']}")]
    if not sel:
        return
    with st.container(border=True):
        st.markdown(f"**{len(sel)} seleccionado(s)** — acción en conjunto")
        modo = st.radio("Presupuesto:", ["Porcentaje % (sobre el de cada uno)",
                                         "Monto fijo (USD, igual para todos)"],
                        horizontal=True, key="bulk_modo")
        c1, c2, c3, c4, c5 = st.columns([1.4, 1.1, 0.9, 0.9, 1])
        if modo.startswith("Porcentaje"):
            accion = c1.radio("Acción", ["Reducir", "Aumentar"], horizontal=True,
                              key="bulk_acc")
            pct = c1.number_input("% de cambio", min_value=0.0, max_value=100.0,
                                  value=35.0, step=5.0, key="bulk_pct")
            factor = (1 - pct / 100.0) if accion == "Reducir" else (1 + pct / 100.0)
            btn_lbl = f"{accion} {pct:g}%"
        else:
            nuevo = c1.number_input("Nuevo presupuesto c/u (USD)", min_value=0.0,
                                    value=4.0, step=1.0, key="bulk_presup")
            factor = None
            btn_lbl = "Aplicar presupuesto"
        if c2.button(btn_lbl, type="primary", key="bulk_pres_btn",
                     use_container_width=True):
            hay = bool(fb._conexiones_efectivas()) if fb.SDK_DISPONIBLE else False
            for f in sel:
                rate = f.get("rate_c") or 1.0
                # % -> se aplica al presupuesto propio de cada anuncio; fijo -> mismo monto.
                monto_usd = round(float(f["presupuesto"] or 0.0) * factor, 2) \
                    if factor is not None else nuevo
                nativo = (monto_usd / rate) if rate else monto_usd
                for aid in f["ad_ids"]:
                    db.cambiar_periodo(aid, nativo)
                _bitacora_presupuesto(f, f.get("presupuesto"), monto_usd)  # bitácora
                if fb.SDK_DISPONIBLE and hay and f.get("budget_obj_id"):
                    fb.actualizar_presupuesto_async(
                        f["budget_obj_id"], f.get("budget_nivel", "adset"), nativo,
                        f.get("conexion_id"), etiqueta=str(f.get("nombre", ""))[:40],
                        moneda=f.get("moneda"))
            resumen = btn_lbl if factor is not None else f"→ {_usd(nuevo)}"
            st.session_state["_estado_msg"] = ("ok",
                f"Presupuesto de {len(sel)} anuncio(s): {resumen}. "
                "Aplicándose en Facebook.")
            _limpiar_seleccion(filas)
            st.rerun()
        if c3.button("⏸ Pausar", key="bulk_pause", use_container_width=True):
            _bulk_estado(sel, activar=False)
            _limpiar_seleccion(filas)
            st.rerun()
        if c4.button("▶ Activar", key="bulk_act", use_container_width=True):
            _bulk_estado(sel, activar=True)
            _limpiar_seleccion(filas)
            st.rerun()
        if c5.button("Limpiar selección", key="bulk_clear", use_container_width=True):
            _limpiar_seleccion(filas)
            st.rerun()


def _get_vigilados() -> set:
    """Conjunto de ad_ids marcados en VIGILANCIA (persistido en config_kv)."""
    try:
        return set(json.loads(db.get_config("vigilados", "") or "[]"))
    except Exception:
        return set()


def _set_vigilancia(ad_ids, activar: bool) -> None:
    """Marca/desmarca en vigilancia todos los ad_ids de un anuncio/grupo."""
    v = _get_vigilados()
    for a in (ad_ids or []):
        if activar:
            v.add(str(a))
        else:
            v.discard(str(a))
    db.set_config("vigilados", json.dumps(sorted(v), ensure_ascii=False))


def _render_lista_nativa(filas, nivel):
    esc = _html.escape
    ahora = db.ahora()
    _msg = st.session_state.pop("_estado_msg", None)
    if _msg:
        (st.success if _msg[0] == "ok" else st.error)(_msg[1])
    primera = {"ad": "Anuncio", "adset": "Conjunto", "campaign": "Campaña"}[nivel]
    # Encabezado y datos usan la MISMA rejilla de columnas nativas -> alineación exacta.
    labels = [primera, "Cuenta", "Presup.", "Gastado", "Conv.", "C/conv",
              "CPM", "Ventas", "C/venta", "Ingr.", "Util.", "ROAS", "Últ. cambio", "Fact. 7d"]
    keys = ["nombre", "cuenta", "presupuesto", "gasto", "conv", "costo_conv",
            "cpm", "num", "costo_venta", "ingresos", "ganancia", "roas", "ult_mod", "serie7"]
    # Ancho de la columna del conjunto/anuncio (ampliable con el toggle).
    name_w = 5.2 if st.session_state.get("f_ancho_nombre") else 2.6
    GRID_W = [name_w, 0.85, 0.8, 0.85, 0.5, 0.8, 0.72, 0.5, 0.8, 0.9, 0.85, 0.6, 1.05, 1.1]
    ayudas = {"Presup.": "Presupuesto diario", "Gastado": "Importe gastado",
              "C/conv": "Costo por conversación", "CPM": "CPM / CTR",
              "C/venta": "Costo por venta", "Ingr.": "Ingresos",
              "Util.": "Utilidad (ganancia)", "Conv.": "Conversaciones",
              "ROAS": "Retorno sobre la inversión",
              "Últ. cambio": ("Fecha del último cambio de presupuesto y cuántos cambios lleva. "
                              "Ordena por esta columna para ver los que más has modificado (más recientes primero)."),
              "Fact. 7d": ("Últimos 7 días: barras = facturación, línea = gasto. "
                           "Si la línea va por debajo de las barras, ese día hubo ganancia.")}
    st.markdown(
        "<style>.meta-mini{font-size:11px;color:var(--sub);line-height:1.25;margin-top:1px;"
        "font-family:'Archivo',sans-serif;}"
        '.meta-mini b{color:var(--txt);font-weight:600;}'
        # Datos centrados en cada columna (igual que sus títulos).
        '.gcell,.gcell .big,.gcell .sub,.gcell .meta-mini{text-align:center !important;}'
        # Botones de encabezado (ordenar) CENTRADOS, igual que los valores, sin recuadro.
        '.stButton button[kind="tertiary"]{padding:0 !important;min-height:0 !important;'
        'color:var(--sub) !important;letter-spacing:0;line-height:1.1;'
        'justify-content:center !important;text-align:center !important;'
        'border:none !important;box-shadow:none !important;background:transparent !important;}'
        '.stButton button[kind="tertiary"]:focus,.stButton button[kind="tertiary"]:active,'
        '.stButton button[kind="tertiary"]:focus-visible{box-shadow:none !important;'
        'outline:none !important;border:none !important;color:var(--sub) !important;}'
        '.stButton button[kind="tertiary"] div[data-testid="stMarkdownContainer"]'
        '{width:100% !important;text-align:center !important;}'
        ".stButton button[kind=\"tertiary\"] p{font-size:10px !important;font-weight:700 !important;"
        "font-family:'Archivo',sans-serif;"
        'text-transform:uppercase;margin:0 !important;white-space:nowrap;text-align:center !important;'
        'color:var(--sub) !important;}'  # <- sin esto el <p> hereda var(--on-signal) del rule global y en oscuro es invisible
        '.stButton button[kind="tertiary"]:hover p{color:var(--txt) !important;}</style>',
        unsafe_allow_html=True)

    # Encabezados clicables (botones nativos): reordenan SIN recargar la página.
    sort_c = st.query_params.get("sort", "roas")
    dir_c = st.query_params.get("dir", "desc")

    ACC = [0.5, 10.5, 0.55, 0.55, 0.55]
    vigilados = _get_vigilados()
    # Marcador para fijar (sticky) la fila de títulos al hacer scroll.
    st.markdown('<span class="tbl-hdr-anchor"></span>', unsafe_allow_html=True)
    hc = st.columns(ACC, vertical_alignment="center")
    hc[0].markdown('<div class="h2" style="text-align:center">On/Off</div>', unsafe_allow_html=True)
    with hc[1]:
        bcols = st.columns(GRID_W, gap="small", vertical_alignment="center")
        for col, label, key in zip(bcols, labels, keys):
            # La columna del mini gráfico no se ordena: título simple (sin botón).
            if key == "serie7":
                col.markdown(
                    f'<div style="text-align:center;font-size:10px;font-weight:700;'
                    f'font-family:\'Archivo\',sans-serif;'
                    f'color:var(--sub);text-transform:uppercase;letter-spacing:.06em" '
                    f'title="{esc(ayudas.get(label, ""))}">{esc(label)}</div>',
                    unsafe_allow_html=True)
                continue
            arrow = (" ▼" if dir_c == "desc" else " ▲") if sort_c == key else ""
            if col.button(f"{label}{arrow}", key=f"sort_{key}", type="tertiary",
                          help=ayudas.get(label), use_container_width=True):
                nd = "asc" if (sort_c == key and dir_c == "desc") else "desc"
                st.query_params["sort"] = key
                st.query_params["dir"] = nd
                st.rerun()
    hc[2].markdown('<div class="h2" style="text-align:center">Info</div>', unsafe_allow_html=True)
    hc[3].markdown('<div class="h2" style="text-align:center">Pres.</div>', unsafe_allow_html=True)
    hc[4].markdown('<div class="h2" style="text-align:center">Dup.</div>', unsafe_allow_html=True)
    st.markdown('<hr class="rowline">', unsafe_allow_html=True)

    for f in filas:
        g = f["ganancia"]
        gcls = "up" if g >= 0 else "down"
        cpm = _usd(f["cpm"]) if f["cpm"] is not None else "—"
        ctr = f'{f["ctr"]:.2f}%' if f["ctr"] is not None else "—"
        conv = int(f["conv"]) if f["conv"] is not None else "—"
        costoc = (_money_html(f["costo_conv"])
                  if f.get("costo_conv") is not None else '<div class="big">—</div>')
        costov = (_money_html(f["costo_venta"])
                  if f.get("costo_venta") else '<div class="big">—</div>')
        # Color del nombre según estado: verde=activo, rojo=apagado, amarillo=mixto.
        a_n, t_n = f["activos"], f["total"]
        if t_n and a_n == t_n:
            est_col = C_OK
        elif a_n == 0:
            est_col = C_BAD
        else:
            est_col = C_WARN
        est_txt = ("Activo" if est_col == C_OK
                   else "Apagado" if est_col == C_BAD else "Mixto (unos activos)")
        # El nombre siempre en tinta (legible); el estado lo comunica el punto de color.
        nombre_col = C_INK
        # Cuenta + fecha de creación en UNA sola línea compacta (sin guión, "CRE.").
        creado = _fecha_corta(f.get("creado"))
        _cta = esc(str(f["cuenta"]))[:16]
        if _cta and _cta != "—":
            cuenta_cell = (f'<div class="sub" style="white-space:nowrap;overflow:hidden;'
                           f'text-overflow:ellipsis;font-size:12px">{_cta}'
                           f'<span style="color:var(--sub);margin-left:7px">CRE. {creado}</span></div>')
        else:
            cuenta_cell = (f'<div class="sub" style="white-space:nowrap;font-size:12px;'
                           f'color:var(--sub)">CRE. {creado}</div>')
        # El rendimiento "desde el último cambio" ya NO va fijo en la fila (ruido
        # visual); sale en el tooltip del botón ⓘ (abajo) y en la card de detalle.
        # Degradado rojo SOLO para los que van muy mal: gastan y su ROAS < 1 (pierden).
        muy_mal = bool(f["gasto"] and f["gasto"] > 0 and (f["roas"] or 0) < 1.0)
        roas_alto = bool(f["roas"] and f["roas"] > 5)
        # Nombre coloreado por ESTADO (verde activo / rojo apagado / amarillo mixto);
        # acento verde a la izquierda si ROAS > 5.
        borde = f"border-left:3px solid {C_OK};padding-left:8px;" if roas_alto else ""
        # ¿Este anuncio está EN VIGILANCIA? (cualquiera de sus ad_ids marcado).
        es_vig = any(str(a) in vigilados for a in f.get("ad_ids", []))
        # Subrayado de atención + ojo cuando está vigilado.
        vig_style = ("text-decoration:underline;text-decoration-color:var(--c-purple);"
                     "text-decoration-thickness:2px;text-underline-offset:3px;") if es_vig else ""
        ojo_html = ('<span title="En vigilancia" style="color:var(--c-purple);margin-right:5px;'
                    'font-size:14px;vertical-align:middle">👁️</span>') if es_vig else ""
        # Punto de estado JUNTO al nombre (verde activo / rojo apagado / ámbar mixto).
        dot_html = (f'<span title="{est_txt}" style="color:{est_col};font-size:12px;'
                    f'margin-right:7px;vertical-align:middle;line-height:1">●</span>')
        # Identificador del anuncio/conjunto/campaña, en chico (mono), debajo del nombre.
        id_html = (f'<div class="sub" style="font-size:12px;color:var(--sub);'
                   f"font-family:'Archivo',sans-serif;"
                   f'margin-top:2px;letter-spacing:.02em">{esc(str(f["sub"]))}</div>')
        nombre_html = (f'<div class="ad-name" style="{borde}color:{nombre_col};font-weight:600;'
                       f'font-size:17px;line-height:1.18;white-space:normal;word-break:break-word">'
                       f'{dot_html}{ojo_html}<span style="{vig_style}">'
                       f'{esc(str(f["nombre"]))[:120]}</span></div>{id_html}')
        if muy_mal:
            nombre_html = (f'<div class="name-alert" title="Rinde muy mal: ROAS por '
                           f'debajo de 1x con gasto. Considera pausar o ajustar.">'
                           f'{nombre_html}</div>')
        gastado_cell = (_money_html(f["gasto"])
                        + ('<div class="sub">est.</div>' if f["spend"] is None else ''))
        # Mini gráfico de barras: facturación de los últimos 7 días (una barra/día).
        # El color sigue la salud del anuncio (verde ROAS>2, amarillo 1-2, rojo <1).
        serie7 = f.get("serie7") or []
        gasto7 = f.get("gasto7") or []
        dias7 = f.get("dias7") or []
        tot7 = sum(serie7)
        totg7 = sum(gasto7)
        spark7 = _spark_bars(serie7, color=_salud_color_vivo(f["roas"]),
                             linea=(gasto7 or None))
        # Tooltip día por día: facturación (barra) vs gasto (línea).
        _tip = " · ".join(
            f'{d[5:]}: fact {_usd(i)} / gasto {_usd(g)}'
            for d, i, g in zip(dias7, serie7, (gasto7 or [0] * len(serie7))))
        # Total facturado y, si hay línea, total gastado (tinta tenue) debajo.
        _gasto_lbl = (f'<span style="color:var(--sub)"> · {_usd(totg7)}</span>'
                      if gasto7 else '')
        spark_cell = (
            f'<div title="Últimos 7 días — {esc(_tip)}">{spark7}'
            f'<div class="sub" style="font-size:10.5px;margin-top:1px">'
            f'{_usd(tot7)}{_gasto_lbl}</div></div>')
        # Celda "Últ. cambio": fecha del último cambio de presupuesto + nº de cambios.
        _ult = f.get("ult_mod")
        _nc = int(f.get("num_cambios") or 0)
        if _ult is not None and _nc > 0:
            _cambios_txt = f'{_nc} cambio{"s" if _nc != 1 else ""}'
            ultmod_cell = (
                f'<div class="big" style="font-size:13.5px">{_fecha_corta(_ult.isoformat())}</div>'
                f'<div class="sub" style="font-size:11px">{_hace_amigable(_ult, ahora)} · {_cambios_txt}</div>')
        else:
            ultmod_cell = '<div class="sub" style="font-size:12px">Sin cambios</div>'
        cells = [
            nombre_html,
            cuenta_cell,
            _money_html(f["presupuesto"], "m-peri"),
            gastado_cell,
            f'<div class="big">{conv}</div>',
            costoc,
            f'<div class="big">{cpm}</div><div class="sub">{ctr} CTR</div>',
            f'<div class="big">{f["num"]}</div>',
            costov,
            _money_html(f["ingresos"], "m-mint",
                        sub=(_sub_local(f["ingresos"]) if f.get("ingresos_cop") else None)),
            f'<div class="big" style="color:{C_GREEN if g>=0 else C_RED};font-weight:700">'
            f'{"+" if g>=0 else ""}{_usd(g)}</div>',
            _roas_pill(f["roas"] or 0.0)
            + (f'<div class="sub" style="font-size:11px;margin-top:3px" '
               f'title="Anuncios activos ahora mismo (de {f["total"]} en total)">'
               f'{f["activos"]}/{f["total"]} activos</div>'),
            ultmod_cell,
            spark_cell,
        ]
        rc = st.columns(ACC, vertical_alignment="center")
        rc[0].checkbox(" ", key=f"sel_{f['sub']}", label_visibility="collapsed",
                       help="Seleccionar para modificar en conjunto (varios a la vez)")
        rc[0].toggle(" ", value=(f["activos"] > 0), key=f"tg_{f['sub']}",
                     on_change=_toggle_estado_cb, args=(f,),
                     label_visibility="collapsed",
                     help="Prender / Apagar en Facebook")
        with rc[1]:
            dcols = st.columns(GRID_W, gap="small", vertical_alignment="top")
            for col, cell in zip(dcols, cells):
                col.markdown(f'<div class="gcell">{cell}</div>', unsafe_allow_html=True)
        rc[2].markdown('<span class="iconbtn-anchor"></span>', unsafe_allow_html=True)
        if rc[2].button("", icon=":material/info:", key=f"info_{f['sub']}",
                        help=_perf_help_text(f, ahora)):
            st.session_state["info_row"] = f
            _dialog_info()
        # Presupuesto y Duplicar: botones (no popovers) que abren un diálogo —
        # los popovers no se renderizaban en columnas angostas.
        rc[3].markdown('<span class="iconbtn-anchor"></span>', unsafe_allow_html=True)
        if rc[3].button("", icon=":material/edit:", key=f"presb_{f['sub']}",
                        help="Modificar presupuesto"):
            st.session_state["pres_row"] = f
            _dialog_presupuesto()
        # Duplicar el anuncio/conjunto/campaña (según la vista actual).
        rc[4].markdown('<span class="iconbtn-anchor"></span>', unsafe_allow_html=True)
        if rc[4].button("", icon=":material/content_copy:", key=f"dupb_{f['sub']}",
                        help="Duplicar"):
            st.session_state["dup_row"] = f
            _dialog_duplicar()
        st.markdown('<hr class="rowline">', unsafe_allow_html=True)


@st.dialog("Detalle del anuncio", width="large")
def _dialog_info():
    f = st.session_state.get("info_row")
    if not f:
        return
    st.markdown(f"#### {f['nombre']}")
    st.caption(f"{f.get('cuenta','')} · ID del anuncio: {f.get('sub','')}")

    # Bloque "Rendimiento desde el último cambio" (mismo de la fila), en tiempo real.
    st.markdown(_TABLA_CSS, unsafe_allow_html=True)
    st.markdown("**Rendimiento desde el último cambio**", unsafe_allow_html=True)
    st.markdown(_perf_block_html(f, db.ahora()), unsafe_allow_html=True)

    rate = f.get("rate_c") or 1.0
    a = db.obtener_anuncio(f["ad_rep"]) or {}
    creado = _fecha_corta(a.get("fecha_creacion"))
    periodos = db.obtener_periodos(f["ad_rep"])
    ab = db.periodo_abierto(f["ad_rep"])
    if ab and db.a_fecha(ab["hora_inicio"]):
        ult_mod = _fecha_corta(db.a_fecha(ab["hora_inicio"]).isoformat())
    else:
        ult_mod = "—"
    # Presupuesto actual y el ANTERIOR (el período previo al cambio), en USD.
    presup_actual = f.get("presupuesto")
    presup_ant = (float(periodos[-2]["presupuesto"]) * rate) if len(periodos) >= 2 else None
    delta_presup = None
    if presup_ant is not None and presup_actual is not None:
        d = presup_actual - presup_ant
        delta_presup = f"{'+' if d >= 0 else ''}{_usd(d)} vs. anterior"

    st.markdown("&nbsp;", unsafe_allow_html=True)
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Creado", creado)
    c2.metric("Presupuesto actual",
              _usd(presup_actual) if presup_actual is not None else "—", delta=delta_presup)
    c3.metric("Presupuesto anterior",
              _usd(presup_ant) if presup_ant is not None else "Sin cambios")
    c4.metric("Último cambio", ult_mod)

    # Métricas para verificar contra Facebook Ads (en un desplegable para no saturar)
    with st.expander("Métricas del rango (para verificar con Facebook Ads)"):
        ver = {
            "Gasto (USD)": _usd(f["gasto"]),
            "Gasto (moneda cuenta)": (f"{_num(f.get('spend_nat'))} {f['moneda']}"
                                      if f.get("spend_nat") is not None else "—"),
            "Impresiones": (f"{int(f['impresiones']):,}".replace(",", ".")
                            if f.get("impresiones") is not None else "—"),
            "Clics": (f"{int(f['clics']):,}".replace(",", ".")
                      if f.get("clics") is not None else "—"),
            "CPM (USD)": _usd(f["cpm"]) if f["cpm"] is not None else "—",
            "CTR": f'{f["ctr"]:.2f}%' if f["ctr"] is not None else "—",
            "Compras (Meta)": (int(f["compras_meta"]) if f.get("compras_meta") is not None else "—"),
            "Valor compras (Meta, USD)": (_usd((f.get("compras_valor_meta") or 0) * rate)
                                          if f.get("compras_valor_meta") is not None else "—"),
            "Conversaciones": int(f["conv"]) if f["conv"] is not None else "—",
            "Ventas (tus fuentes)": f["num"],
            "Ingresos (tus fuentes, USD)": _usd(f["ingresos"]),
        }
        st.table(pd.DataFrame(list(ver.items()), columns=["Métrica", "Valor"]))

    # Gráfica: gasto (Facebook) e ingresos (tus ventas). Rango de días configurable.
    ahora = db.ahora()
    _rangos = {"7 días": (7, "last_7d"), "14 días": (14, "last_14d"),
               "30 días": (30, "last_30d"), "90 días": (90, "last_90d")}
    _sel = st.segmented_control("Días de la gráfica", list(_rangos.keys()),
                                default="7 días", key=f"chart_dias_{f.get('sub')}") or "7 días"
    ndias, preset = _rangos[_sel]
    dias = [(ahora - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(ndias - 1, -1, -1)]
    serie = fb.serie_diaria(f.get("status_obj_id"), f.get("status_nivel", "ad"),
                            f.get("conexion_id"), date_preset=preset)
    gasto_por_dia = {s["date"]: s["spend"] * rate for s in serie if s.get("date")}
    vd = db.ventas_diarias(f["ad_ids"], ahora - timedelta(days=ndias))
    # Cada venta se convierte con SU moneda (país); '?' usa la moneda de la cuenta.
    _mv_fb = f.get("moneda") or "USD"
    ing_por_dia = {d: sum(val * fx.tasa_a_usd(_mv_fb if mon == "?" else mon)
                          for mon, val in (v.get("por_moneda") or {}).items())
                   for d, v in vd.items()}

    gastos = [round(gasto_por_dia.get(d, 0.0), 2) for d in dias]
    ingresos = [round(ing_por_dia.get(d, 0.0), 2) for d in dias]
    etiquetas = [d[5:] for d in dias]  # MM-DD

    fig = go.Figure()
    fig.add_trace(go.Bar(x=etiquetas, y=gastos, name="Gasto (USD)", marker_color=TXT_HEX))
    fig.add_trace(go.Scatter(x=etiquetas, y=ingresos, name="Ingresos (USD)", mode="lines+markers",
                             line=dict(color=C_GREEN, width=3)))
    fig.update_layout(height=280, margin=dict(t=10, b=10, l=10, r=10),
                      legend=dict(orientation="h", y=1.15),
                      paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
                      font=dict(color=TXT_HEX),
                      xaxis=dict(gridcolor=GRID_HEX), yaxis=dict(gridcolor=GRID_HEX))
    st.plotly_chart(fig, use_container_width=True, config={"displayModeBar": False})
    if not serie:
        st.caption("El gasto por día se llena cuando hay conexión de Facebook. Los ingresos "
                   "salen de tus ventas importadas.")


@st.dialog("Modificar presupuesto")
def _dialog_presupuesto():
    f = st.session_state.get("pres_row")
    if f:
        _pop_presupuesto(f)


@st.dialog("Duplicar")
def _dialog_duplicar():
    f = st.session_state.get("dup_row")
    if f:
        _pop_duplicar(f)


def _toggle_estado_cb(f):
    """Prende/apaga en Facebook al mover el toggle."""
    key = f"tg_{f['sub']}"
    activar = bool(st.session_state.get(key))
    r = fb.cambiar_estado(f["status_obj_id"], f.get("status_nivel", "ad"),
                          activar, f.get("conexion_id"))
    if r["ok"]:
        db.set_estado_ads(f["ad_ids"], activar)
        _bitacora_estado(f, activar)
        st.session_state["_estado_msg"] = ("ok",
            f"{f['nombre']}: {'activado' if activar else 'pausado'} en Facebook.")
    else:
        st.session_state[key] = not activar  # revertir el toggle
        st.session_state["_estado_msg"] = ("err", f"No se pudo cambiar el estado: {r['error']}")


def _pop_presupuesto(f):
    st.markdown(f"**{esc_nombre(f)}**")
    actual = float(f["presupuesto"] or 0.0)
    st.caption(f"Presupuesto actual: {_usd(actual)}"
               + (f" ({_num(f['presup_nat'])} {f['moneda']})" if (f['moneda'] or 'USD').upper() != 'USD' else ""))
    modo = st.radio("¿Cómo lo cambias?", ["Monto fijo (USD)", "Porcentaje %"],
                    horizontal=True, key=f"presmodo_{f['sub']}")
    if modo == "Porcentaje %":
        cpa, cpb = st.columns([1, 1])
        accion = cpa.radio("Acción", ["Reducir", "Aumentar"], horizontal=True,
                           key=f"presacc_{f['sub']}")
        pct = cpb.number_input("% de cambio", min_value=0.0, max_value=100.0,
                               value=35.0, step=5.0, key=f"prespct_{f['sub']}")
        factor = (1 - pct / 100.0) if accion == "Reducir" else (1 + pct / 100.0)
        nuevo = round(actual * factor, 2)
        signo = "−" if accion == "Reducir" else "+"
        st.info(f"{accion} {pct:g}%:  {_usd(actual)}  →  **{_usd(nuevo)}**  ({signo}{_usd(abs(nuevo-actual))})")
    else:
        nuevo = st.number_input("Nuevo presupuesto diario (USD)", min_value=0.0,
                                value=actual, step=1.0, key=f"pres_{f['sub']}")
    if (f["moneda"] or "USD").upper() != "USD":
        st.caption(f"Se enviará a Facebook ≈ {_num(nuevo / (f['rate_c'] or 1))} {f['moneda']}")
    _vig_now = any(str(a) in _get_vigilados() for a in f.get("ad_ids", []))
    if _vig_now:
        st.caption("👁️ Este anuncio está **en vigilancia** ahora mismo.")

    def _aplicar_cambio(vigilar: bool):
        # Rápido: aplica local al instante y empuja a Facebook en SEGUNDO PLANO.
        rate = f.get("rate_c") or 1.0
        nativo = (nuevo / rate) if rate else nuevo
        _cambiar_periodo_snapshot(f["ad_ids"], nativo)  # guarda snapshot del gasto
        _set_vigilancia(f["ad_ids"], vigilar)     # vigila o quita según el botón
        _bitacora_presupuesto(f, actual, nuevo)   # registra en la bitácora
        _ojo = " · 👁️ en vigilancia" if vigilar else ""
        hay = bool(fb._conexiones_efectivas()) if fb.SDK_DISPONIBLE else False
        if fb.SDK_DISPONIBLE and hay and f.get("budget_obj_id"):
            fb.actualizar_presupuesto_async(
                f["budget_obj_id"], f.get("budget_nivel", "adset"), nativo,
                f.get("conexion_id"), etiqueta=str(f.get("nombre", ""))[:40],
                moneda=f.get("moneda"))
            st.session_state["_estado_msg"] = (
                "ok", f"Presupuesto de '{str(f['nombre'])[:35]}' → {_usd(nuevo)}.{_ojo} "
                "Aplicándose en Facebook en segundo plano.")
        else:
            st.session_state["_estado_msg"] = (
                "ok", f"Presupuesto guardado localmente (sin conexión de Facebook).{_ojo}")
        st.rerun()

    # DOS botones: cambiar sin más, o vigilar (subrayar) + cambiar.
    cbt1, cbt2 = st.columns([1, 1.25])
    if cbt1.button("Cambiar presupuesto", type="primary", key=f"presbtn_{f['sub']}",
                   use_container_width=True):
        _aplicar_cambio(False)
    if cbt2.button("👁️ Vigilar y cambiar presupuesto", key=f"presbtnvig_{f['sub']}",
                   use_container_width=True,
                   help="Cambia el presupuesto Y deja el anuncio subrayado en vigilancia."):
        _aplicar_cambio(True)


def _pop_duplicar(f):
    # Duplica según el NIVEL de la vista actual (anuncio / conjunto / campaña).
    nivel = f.get("status_nivel", "ad")
    obj_id = f.get("status_obj_id")
    lbl = {"ad": "anuncio", "adset": "conjunto", "campaign": "campaña"}.get(nivel, "anuncio")
    st.markdown(f"**Duplicar {lbl}: {esc_nombre(f)}**")
    st.caption(f"Estás en la vista **{lbl}**. Se duplica el {lbl} de forma **manual** "
               "(sin `/copies`), reutilizando el mismo creativo → **conserva la publicación "
               "y su prueba social** (likes, comentarios, compartidos). Las copias quedan "
               "**pausadas** por defecto.")
    hay = bool(fb._conexiones_efectivas()) if fb.SDK_DISPONIBLE else False
    if not hay:
        st.info("Necesitas una conexión de Facebook activa para duplicar.")
        return
    n = st.number_input("Número de copias", min_value=1, max_value=10, value=4, step=1,
                        key=f"dupn_{f['sub']}")
    presu = st.number_input(f"Presupuesto por copia (USD)", min_value=0.0,
                            value=4.0, step=1.0, key=f"dupp_{f['sub']}",
                            help="Se aplica al conjunto nuevo (si la campaña no es CBO).")
    activar = st.toggle("Activar copias de inmediato", value=False, key=f"dupa_{f['sub']}")
    reutilizar = True
    dry = st.toggle("🔎 Solo ver el payload (dry-run, no crea nada)", value=False,
                    key=f"dupdry_{f['sub']}",
                    help="Muestra exactamente lo que se enviaría a Facebook, sin ejecutar.")
    if st.button("Duplicar ahora" if not dry else "Ver payload (dry-run)", type="primary",
                 key=f"dupbtn_{f['sub']}", use_container_width=True):
        nativo = presu / (f["rate_c"] or 1)
        with st.spinner(f"{'Calculando payload' if dry else 'Duplicando'} ({lbl})..."):
            res = fb.duplicar_objeto(nivel, obj_id, int(n), float(nativo),
                                     activar=bool(activar), conexion_id=f.get("conexion_id"),
                                     cuenta_id=f.get("cuenta_id"),
                                     cuenta_nombre=f.get("cuenta_nombre"),
                                     reutilizar_post=bool(reutilizar), dry_run=bool(dry),
                                     moneda=f.get("moneda"))
        ok = res.get("exitosas", [])
        fail = res.get("fallidas", [])
        if res.get("error_global"):
            st.error(res["error_global"])
        if dry:
            st.info("Dry-run: esto es lo que se enviaría a Facebook (no se creó nada).")
            st.json(ok if ok else res)
            for x in fail:
                st.error(f"{x['nombre']}: {x['error']}")
            return
        if ok:
            st.success(f"{len(ok)} copia(s) de {lbl} creada(s).")
            if nivel == "ad" and reutilizar:
                nrp = res.get("post_reutilizado", 0)
                if res.get("post_id") and nrp:
                    st.info(f"✅ {nrp} copia(s) usan la misma publicación "
                            f"({res['post_id']}) → conservan interacciones.")
                elif not res.get("post_id"):
                    st.warning("No pude leer la publicación del original (creativo especial); "
                               "las copias quedaron con su propio post.")
            if nivel != "ad":
                st.info("Pulsa **🔄 Recargar** (arriba a la derecha) para ver las copias "
                        "con sus anuncios en la tabla.")
        for x in fail:
            st.error(f"{x['nombre']}: {x['error']}")


def esc_nombre(f):
    return _html.escape(str(f.get("nombre", "")))[:52]


# --------------------------------------------------------------------------- #
#  Render de la tabla rica (HTML)
# --------------------------------------------------------------------------- #
_TABLA_CSS = """
<style>
.tbl-wrap { overflow-x:auto; border:1px solid var(--card-brd); border-radius:18px;
    background:var(--card); box-shadow:none; }
table.ads { width:100%; border-collapse:collapse; font-size:12px; color:var(--txt);
    background:transparent; min-width:1080px; }
table.ads thead th { text-align:left; font-weight:700; color:var(--sub); font-size:10px;
    text-transform:uppercase; letter-spacing:.08em; padding:12px 12px; white-space:nowrap;
    font-family:'Archivo',sans-serif;
    background:transparent; border-bottom:1px solid var(--card-brd); }
table.ads td { padding:11px 12px; border-bottom:1px solid var(--card-brd); vertical-align:middle; }
table.ads tbody tr:hover td { background:rgba(128,128,128,.08); }
.big { font-size:17px; font-weight:600; color:var(--txt); line-height:1.15; }
.sub { font-size:13.5px; color:var(--sub); }
.m-mint{ color:var(--c-green); } .m-lav{ color:var(--txt); } .m-peri{ color:var(--txt); }
/* Alerta: solo el nombre, con difuminado rojo hacia la derecha */
.name-alert{ background:linear-gradient(90deg, rgba(192,57,43,.16), rgba(192,57,43,0) 88%);
    border-radius:8px; padding:3px 10px; margin:-3px -10px; }
.alert-badge{ display:inline-flex; align-items:center; justify-content:center;
    width:20px; height:20px; border-radius:50%; background:var(--c-red); color:#fff;
    font-weight:800; font-size:12px; cursor:help; }
.ok-dot{ display:inline-block; width:8px; height:8px; border-radius:50%;
    background:rgba(94,140,0,.6); }
.pill { display:inline-flex; align-items:center; gap:6px; padding:3px 10px;
    border-radius:999px; font-size:10.5px; font-weight:600; }
.pill-run { background:var(--signal-soft); color:var(--txt); }
.pill-off { background:var(--surf2); color:var(--sub); }
.dot { width:7px; height:7px; border-radius:50%; display:inline-block; }
.badge { display:inline-block; padding:2px 8px; border-radius:6px; font-size:10px;
    font-weight:700; color:var(--on-signal); }
.bar { height:5px; background:rgba(128,128,128,.16); border-radius:4px; margin-top:5px; overflow:hidden; }
.bar > span { display:block; height:100%; background:var(--txt); }
.chip { display:inline-block; background:var(--signal-soft); color:var(--txt); border-radius:6px;
    padding:2px 8px; font-size:10px; font-weight:600; }
.up { color:var(--txt); } .down { color:var(--c-red); } .flat { color:var(--sub); }
.hcol { color:var(--sub); font-size:10px; font-weight:700; text-transform:uppercase;
    letter-spacing:.06em; padding:4px 0 2px; }
hr.rowline { margin:2px 0; border:none; border-top:1px solid var(--card-brd); }
/* Fija (sticky) la fila de títulos de la tabla al hacer scroll hacia abajo.
   El hermano siguiente al marcador puede ser stLayoutWrapper o stHorizontalBlock. */
[data-testid="stElementContainer"]:has(.tbl-hdr-anchor) + *{
    position:sticky; top:0; z-index:30; background:var(--bg);
    box-shadow:0 6px 10px -10px rgba(17,17,17,.3); padding:6px 0 4px;
    border-bottom:1px solid var(--card-brd);
}
/* Bloque "Rendimiento desde el último cambio" (fila + card) */
.perf-block{ background:var(--surf2); border-radius:8px; padding:6px 10px;
    margin-top:5px; border:1px solid transparent; }
.perf-block.perf-alert{ border:1px solid rgba(192,57,43,.45); }
.perf-line{ font-size:10.5px; color:var(--sub); line-height:1.35; }
.perf-line b{ color:var(--txt); font-weight:600; }
.perf-time{ color:var(--sub); }
.perf-sep{ color:var(--ter); margin:0 1px; }
.perf-warn{ margin-right:5px; animation:perfBlink 1s steps(1) infinite; }
@keyframes perfBlink{ 50%{ opacity:.15; } }
.perf-bar{ position:relative; height:5px; border-radius:3px;
    background:rgba(128,128,128,.16); margin-top:5px; }
.perf-fill{ height:100%; border-radius:3px;
    background:var(--txt); transition:width .4s ease; }
.perf-marker{ position:absolute; top:-1px; left:66.6%; width:2px; height:7px;
    background:var(--txt); opacity:.8; border-radius:1px; }
</style>
"""


def _c_estado(f):
    if f["activo"]:
        return ('<span class="pill pill-run"><span class="dot" style="background:#4ade80"></span>'
                'Corriendo</span>')
    return ('<span class="pill pill-off"><span class="dot" style="background:#9ca3af"></span>'
            'Pausado</span>')


def _c_presupuesto(f):
    return (f'<div class="big">{_usd(f["presupuesto"])}</div>'
            f'<div class="sub">ABO</div>')


def _c_gasto(f):
    if f["spend"] is None:
        return (f'<div class="big">{_usd(f["gasto"])}</div>'
                f'<div class="sub">estimado</div>')
    pct = f["pct"]
    pct_txt = f"{pct:.0f}%" if pct is not None else "—"
    ancho = min(100, max(0, pct)) if pct is not None else 0
    return (f'<div class="big">{_usd(f["spend"])}</div>'
            f'<div class="sub">{pct_txt}</div>'
            f'<div class="bar"><span style="width:{ancho:.0f}%"></span></div>')


def _c_cpm_ctr(f):
    cpm = _usd(f["cpm"]) if f["cpm"] is not None else "—"
    ctr = f'{f["ctr"]:.2f}% CTR' if f["ctr"] is not None else "— CTR"
    return f'<div class="big">{cpm} <span class="sub">CPM</span></div><div class="sub">{ctr}</div>'


def _c_ventas(f):
    return (f'<div class="big">{_usd(f["val_venta"])} <span class="sub">/ venta</span></div>'
            f'<div class="sub">{_usd(f["ingresos"])} ingresos</div>'
            f'<div class="chip">{f["num"]} venta{"s" if f["num"]!=1 else ""}</div>')


def _c_ganancia(f):
    g = f["ganancia"]
    cls = "up" if g >= 0 else "down"
    signo = "+" if g >= 0 else ""
    return f'<div class="big {cls}">{signo}{_usd(g)}</div>'


def _c_roas(f):
    col = _roas_color(f["roas"])
    return f'<div class="big" style="color:{col};font-size:14px">{f["roas"]:.2f}x</div>'


def _c_salud(f):
    b = f["badge"]
    spark = _spark_svg(f["serie"], color=b["color"])
    return (f'{spark}'
            f'<div><span class="badge" style="background:{b["color"]}">{b["texto"]}</span></div>')


def _c_conv(f):
    if f["conv"] is None:
        return '<div class="big">—</div>'
    cc = _usd(f["costo_conv"]) if f["costo_conv"] is not None else "—"
    return (f'<div class="big">{int(f["conv"])}</div>'
            f'<div class="sub">{cc} / conv.</div>')


def _c_costo_conv(f):
    if f.get("costo_conv") is None:
        return '<div class="big">—</div>'
    return f'<div class="big">{_usd(f["costo_conv"])}</div><div class="sub">por conversación</div>'


def _c_accion(f):
    ac = f["accion"]
    cls = {"up": "up", "down": "down"}.get(ac["direccion"], "flat")
    hace = f'<div class="sub">{_html.escape(ac["hace"])}</div>' if ac["hace"] else ""
    return f'<div class="{cls}" style="font-weight:600">{_html.escape(ac["texto"])}</div>{hace}'


def _celda_gasto(f):
    base = f'<div class="big">{_usd(f["gasto"])}</div>'
    if f["spend"] is None:
        return base + '<div class="sub">estimado</div>'
    pct = f["pct"]
    pct_txt = f"{pct:.0f}% del presup." if pct is not None else ""
    ancho = min(100, max(0, pct)) if pct is not None else 0
    return base + f'<div class="sub">{pct_txt}</div><div class="bar"><span style="width:{ancho:.0f}%"></span></div>'


def _celda_estado(f, nivel):
    if nivel == "ad":
        if f["activos"]:
            return '<span class="pill pill-run"><span class="dot" style="background:#4ade80"></span>Corriendo</span>'
        return '<span class="pill pill-off"><span class="dot" style="background:#9ca3af"></span>Pausado</span>'
    return f'<div class="big">{f["activos"]}/{f["total"]}</div><div class="sub">activos</div>'


def _render_tabla(filas, nivel):
    primera = {"ad": "Anuncio", "adset": "Conjunto de anuncios", "campaign": "Campaña"}[nivel]
    cols = [primera, "Estado", "Cuenta", "Presupuesto", "Gasto", "CPM / CTR",
            "Ventas", "Ingresos", "Ganancia", "ROAS", "Conversaciones", "Costo/conv."]
    ths = "".join(f"<th>{c}</th>" for c in cols)
    trs = []
    for f in filas:
        nombre = _html.escape(str(f["nombre"]))[:60]
        sub = _html.escape(str(f["sub"]))
        cuenta = _html.escape(str(f["cuenta"]))[:34]
        g = f["ganancia"]
        gcls = "up" if g >= 0 else "down"
        cpm = _usd(f["cpm"]) if f["cpm"] is not None else "—"
        ctr = f'{f["ctr"]:.2f}% CTR' if f["ctr"] is not None else "— CTR"
        val_venta = (f["ingresos"] / f["num"]) if f["num"] else 0.0
        conv = f'{int(f["conv"])}' if f["conv"] is not None else "—"
        costoc = _usd(f["costo_conv"]) if f.get("costo_conv") is not None else "—"
        celdas = [
            f'<div class="big">{nombre}</div><div class="sub">{sub}</div>',
            _celda_estado(f, nivel),
            f'<div class="sub">{cuenta}</div>',
            f'<div class="big m-peri">{_usd(f["presupuesto"])}</div><div class="sub">diario</div>',
            _celda_gasto(f),
            f'<div class="big">{cpm}</div><div class="sub">{ctr}</div>',
            f'<div class="big">{f["num"]}</div><div class="sub">{_usd(val_venta)}/venta</div>',
            f'<div class="big m-mint">{_usd(f["ingresos"])}</div>',
            f'<div class="big {gcls}">{"+" if g>=0 else ""}{_usd(g)}</div>',
            f'<div class="big" style="color:{_roas_color(f["roas"])};font-size:14px">{f["roas"]:.2f}x</div>',
            f'<div class="big">{conv}</div>',
            f'<div class="big">{costoc}</div>',
        ]
        tds = "".join(f"<td>{c}</td>" for c in celdas)
        trs.append(f"<tr>{tds}</tr>")
    return (f'<div class="tbl-wrap"><table class="ads"><thead><tr>{ths}</tr></thead>'
            f'<tbody>{"".join(trs)}</tbody></table></div>')


# --------------------------------------------------------------------------- #
#  Sección: Cambios rápidos de presupuesto en lote
# --------------------------------------------------------------------------- #
def seccion_lote():
    st.header("Cambios rápidos de presupuesto en lote")
    ahora = db.ahora()
    anuncios = db.obtener_anuncios(solo_activos=True)
    if not anuncios:
        st.info("No hay anuncios activos.")
        return

    filas = []
    for a in anuncios:
        m = calculos.metricas_periodo_actual(a["ad_id"], ahora)
        actual = m["presupuesto"] if m else 0.0
        filas.append({
            "ad_id": a["ad_id"],
            "Anuncio": a["nombre"],
            "Presupuesto actual": float(actual or 0.0),
            "Nuevo presupuesto": float(actual or 0.0),
        })
    df = pd.DataFrame(filas)

    editado = st.data_editor(
        df,
        use_container_width=True, hide_index=True, key="editor_lote",
        column_config={
            "ad_id": None,  # oculto
            "Anuncio": st.column_config.TextColumn(disabled=True),
            "Presupuesto actual": st.column_config.NumberColumn(format="$%.2f", disabled=True),
            "Nuevo presupuesto": st.column_config.NumberColumn(format="$%.2f", min_value=0.0),
        },
    )

    if st.button("Aplicar todos los cambios", type="primary"):
        cambios = editado[abs(editado["Nuevo presupuesto"] - editado["Presupuesto actual"]) > 0.01]
        if cambios.empty:
            st.info("No hay cambios que aplicar.")
        else:
            resultados = []
            for _, fila in cambios.iterrows():
                r = cambio_presupuesto_completo(fila["ad_id"], float(fila["Nuevo presupuesto"]))
                resultados.append({
                    "Anuncio": fila["Anuncio"],
                    "Nuevo": _fmt_money(fila["Nuevo presupuesto"]),
                    "Resultado": ("OK" if r["ok"] and not r.get("solo_local")
                                  else ("Solo local" if r.get("solo_local") else f"{r['error']}")),
                })
            st.dataframe(pd.DataFrame(resultados), use_container_width=True, hide_index=True)
            time.sleep(1.0)


# --------------------------------------------------------------------------- #
#  Registro rápido de venta manual (útil en despliegue online)
# --------------------------------------------------------------------------- #
def seccion_venta_manual():
    """Registrar venta manual, en la barra lateral izquierda."""
    with st.sidebar.expander("➕ Registrar venta", expanded=False):
        st.caption("Registra una venta al instante (se atribuye al período de presupuesto "
                   "activo del anuncio).")
        anuncios = db.obtener_anuncios(solo_activos=False)
        opciones = {f"{a['nombre']}  ·  {a['ad_id']}": a["ad_id"] for a in anuncios}

        with st.form("form_venta_manual"):
            if opciones:
                modo_libre = st.checkbox("Escribir ID manualmente", value=False)
                if modo_libre:
                    ad_id = st.text_input("ID_Anuncio")
                else:
                    sel = st.selectbox("Anuncio", list(opciones.keys()))
                    ad_id = opciones[sel]
            else:
                ad_id = st.text_input("ID_Anuncio (aún no hay anuncios cargados)")
            valor = st.number_input("Valor de la venta", min_value=0.0, value=0.0, step=1.0)
            usar_ahora = st.toggle("Usar hora actual", value=True)
            hora = None
            if not usar_ahora:
                f = st.date_input("Fecha")
                h = st.time_input("Hora")
                hora = datetime.combine(f, h)
            enviado = st.form_submit_button("Registrar venta", type="primary",
                                            use_container_width=True)

        if enviado:
            r = watcher.registrar_venta_manual(ad_id, valor, hora=hora)
            if r["ok"]:
                destino = (f"período {r['periodo_id']}" if r["periodo_id"]
                           else "sin período (no había presupuesto activo a esa hora)")
                st.success(f"Venta registrada y atribuida a {destino}.")
            else:
                st.error(f"{r['error']}")
            time.sleep(0.8)
            st.rerun()


def seccion_corregir_ventas():
    """Corregir/borrar una venta puntual mal importada (p. ej. 9000 en vez de 90)."""
    with st.sidebar.expander("🩹 Corregir venta", expanded=False):
        st.caption("¿Se subió una venta con el valor equivocado (ej. 9000 en vez de 90)? "
                   "Corrige el valor aquí mismo, o bórrala y vuelve a leer el Excel/Sheet "
                   "ya corregido.")
        recientes = db.ventas_recientes(25)
        if not recientes:
            st.caption("Aún no hay ventas registradas.")
            return
        etiquetas = {}
        for v in recientes:
            fch = str(v.get("hora_venta") or "")[:16].replace("T", " ")
            aid = (str(v.get("ad_id") or "").strip() or "(sin ad_id)")[:14]
            etq = (f"#{v['id']} · {_num(v['valor_venta'])} · {aid} · {fch} · "
                   f"{v.get('hoja_origen') or '—'}")
            etiquetas[etq] = v
        sel = st.selectbox("Venta a corregir (más recientes primero)", list(etiquetas.keys()),
                           key="corr_sel")
        v = etiquetas[sel]
        nuevo = st.number_input("Valor correcto (en la moneda de la venta)", min_value=0.0,
                                value=float(v.get("valor_venta") or 0.0), step=1.0,
                                key=f"corr_val_{v['id']}")
        c1, c2 = st.columns(2)
        if c1.button("Guardar valor", type="primary", use_container_width=True, key="corr_save"):
            db.actualizar_valor_venta(v["id"], nuevo)
            db.set_config("ventas_cambio", db.a_texto(db.ahora()))  # refresca el dashboard
            st.success(f"Venta #{v['id']} corregida a {_num(nuevo)}.")
            time.sleep(0.6)
            st.rerun()
        if c2.button("Borrar venta", use_container_width=True, key="corr_del"):
            db.borrar_venta(v["id"])
            db.set_config("ventas_cambio", db.a_texto(db.ahora()))
            st.warning(f"Venta #{v['id']} borrada. Si la corriges en el Excel/Sheet y "
                       "vuelves a **Leer ventas del Sheet**, entrará ya corregida.")
            time.sleep(0.9)
            st.rerun()


# --------------------------------------------------------------------------- #
#  Sección 2 — Detalle por anuncio
# --------------------------------------------------------------------------- #
def seccion_detalle():
    st.header("2 · Detalle por anuncio")
    anuncios = db.obtener_anuncios(solo_activos=False)
    if not anuncios:
        st.info("Aún no hay anuncios en la base de datos.")
        return

    opciones = {f"{a['nombre']}  ·  {a['ad_id']}": a["ad_id"] for a in anuncios}
    sel = st.selectbox("Selecciona un anuncio", list(opciones.keys()), key="detalle_sel")
    ad_id = opciones[sel]
    anuncio = db.obtener_anuncio(ad_id)
    ahora = db.ahora()

    metricas = calculos.metricas_todos_los_periodos(ad_id, ahora)
    if not metricas:
        st.warning("Este anuncio no tiene períodos registrados todavía.")
    else:
        # Tabla de todos los períodos
        df = pd.DataFrame([{
            "Período": m["periodo_id"],
            "Estado": m["estado"],
            "Presupuesto": m["presupuesto"],
            "Inicio": db.a_texto(m["hora_inicio"]) if m["hora_inicio"] else "—",
            "Fin": db.a_texto(m["hora_fin"]) if m["hora_fin"] else "— (abierto)",
            "Duración (min)": m["duracion_minutos"],
            "Ventas": m["num_ventas"],
            "Ingreso": m["ingreso_total"],
            "Gasto estimado": m["gasto_estimado"],
            "ROAS": m["roas"],
            "Costo/venta": m["costo_por_venta"],
        } for m in metricas])

        st.subheader("Períodos del día")
        st.dataframe(
            df, use_container_width=True, hide_index=True,
            column_config={
                "Presupuesto": st.column_config.NumberColumn(format="$%.2f"),
                "Ingreso": st.column_config.NumberColumn(format="$%.2f"),
                "Gasto estimado": st.column_config.NumberColumn(format="$%.2f"),
                "ROAS": st.column_config.NumberColumn(format="%.2f x"),
                "Costo/venta": st.column_config.NumberColumn(format="$%.2f"),
            },
        )

        c1, c2 = st.columns(2)

        # Gráfica de barras ROAS por período (Plotly)
        with c1:
            st.subheader("ROAS por período")
            df_bar = df.copy()
            df_bar["Etiqueta"] = df_bar["Período"].astype(str) + " ($" + df_bar["Presupuesto"].round(0).astype(int).astype(str) + ")"
            colores = [C_GREEN if r > 2 else C_AMBER if r >= 1 else C_RED for r in df_bar["ROAS"]]
            fig = go.Figure(go.Bar(x=df_bar["Etiqueta"], y=df_bar["ROAS"],
                                   marker_color=colores, text=df_bar["ROAS"].round(2)))
            fig.add_hline(y=1, line_dash="dot", line_color="gray")
            fig.add_hline(y=2, line_dash="dot", line_color="green")
            fig.update_layout(xaxis_title="Período (presupuesto)", yaxis_title="ROAS",
                              height=380, margin=dict(t=20, b=20))
            st.plotly_chart(fig, use_container_width=True, config={"displayModeBar": False})

        # Línea de tiempo de cambios de presupuesto
        with c2:
            st.subheader("Línea de tiempo de presupuesto")
            fig2 = go.Figure()
            xs, ys, textos = [], [], []
            for m in metricas:
                if not m["hora_inicio"]:
                    continue
                fin = m["hora_fin"] or ahora
                xs += [m["hora_inicio"], fin, None]
                ys += [m["presupuesto"], m["presupuesto"], None]
            fig2.add_trace(go.Scatter(x=xs, y=ys, mode="lines", line=dict(width=3, color=C_BLUE),
                                      name="Presupuesto"))
            # Marcadores en cada cambio (inicio de período)
            mx = [m["hora_inicio"] for m in metricas if m["hora_inicio"]]
            my = [m["presupuesto"] for m in metricas if m["hora_inicio"]]
            mt = [f"${m['presupuesto']:.0f}" for m in metricas if m["hora_inicio"]]
            fig2.add_trace(go.Scatter(x=mx, y=my, mode="markers+text", text=mt,
                                      textposition="top center",
                                      marker=dict(size=12, color=C_AMBER), name="Cambio"))
            fig2.update_layout(xaxis_title="Hora", yaxis_title="Presupuesto diario ($)",
                               height=380, margin=dict(t=20, b=20), showlegend=False)
            st.plotly_chart(fig2, use_container_width=True, config={"displayModeBar": False})


# --------------------------------------------------------------------------- #
#  Parte 7 — Duplicación de anuncios
# --------------------------------------------------------------------------- #
def _bloque_duplicar(ad_id, anuncio, ahora):
    st.subheader("Duplicar anuncio")
    m = calculos.metricas_periodo_actual(ad_id, ahora)
    presup_def = m["presupuesto"] if m else 0.0

    with st.expander("Abrir formulario de duplicación"):
        with st.form(f"form_dup_{ad_id}"):
            c1, c2, c3 = st.columns(3)
            with c1:
                n = st.number_input("Número de copias", min_value=1, max_value=10, value=4, step=1)
            with c2:
                presup = st.number_input("Presupuesto por copia", min_value=0.0,
                                         value=float(presup_def or 0.0), step=1.0)
            with c3:
                activar = st.toggle("Activar copias inmediatamente", value=False)
                st.caption("Si está apagado, las copias se crean en PAUSED.")

            enviado = st.form_submit_button("Duplicar ahora", type="primary")

        if enviado:
            hay_conexion = bool(fb._conexiones_efectivas()) if fb.SDK_DISPONIBLE else False
            if not hay_conexion:
                st.error("No hay conexión de Facebook disponible. Agrega un token en "
                         "**Conexiones** o revisa el .env. No se puede duplicar.")
                return
            with st.spinner(f"Duplicando {n} veces en Facebook..."):
                res = fb.duplicar_anuncio(
                    ad_id, int(n), float(presup), activar=bool(activar),
                    conexion_id=anuncio.get("conexion_id") if anuncio else None,
                    cuenta_id=anuncio.get("cuenta_id") if anuncio else None,
                    cuenta_nombre=anuncio.get("cuenta_nombre") if anuncio else None)

            if res.get("error_global"):
                st.error(f"{res['error_global']}")

            exitosas = res.get("exitosas", [])
            fallidas = res.get("fallidas", [])

            if exitosas:
                st.success(f"{len(exitosas)} copia(s) creada(s) correctamente.")
                st.dataframe(
                    pd.DataFrame([{"Nombre": e["nombre"], "Nuevo ad_id": e["ad_id"],
                                   "adset_id": e.get("adset_id"), "Presupuesto": _fmt_money(e["presupuesto"])}
                                  for e in exitosas]),
                    use_container_width=True, hide_index=True,
                )
            if fallidas:
                st.error(f"{len(fallidas)} copia(s) fallaron:")
                for f in fallidas:
                    st.write(f"- **{f['nombre']}**: {f['error']}")
            if not exitosas and not fallidas and not res.get("error_global"):
                st.info("No se creó ninguna copia.")


# --------------------------------------------------------------------------- #
#  Sección 3 — Alertas
# --------------------------------------------------------------------------- #
def seccion_alertas():
    st.header("3 · Alertas")
    alertas = calculos.evaluar_alertas(db.ahora(), umbral_minutos=30, umbral_roas=1.5)
    if not alertas:
        st.success("Sin alertas. Ningún anuncio lleva +30 min con ROAS < 1.5x.")
        return
    for a in alertas:
        st.error(
            f"**{a['nombre']}** — presupuesto {_fmt_money(a['presupuesto'])}, "
            f"lleva **{a['antiguedad']}** en este presupuesto y su ROAS actual es "
            f"**{a['roas']:.2f}x** ({a['num_ventas']} ventas). Considera ajustar."
        )


# --------------------------------------------------------------------------- #
#  Sección 4 — Registro manual de cambio de presupuesto
# --------------------------------------------------------------------------- #
def seccion_manual():
    st.header("4 · Registro manual de cambio de presupuesto")
    st.caption("Envía el cambio a Facebook (si hay API) y abre un período nuevo. "
               "Si Facebook rechaza el cambio, el período NO se cierra.")
    anuncios = db.obtener_anuncios(solo_activos=False)
    if not anuncios:
        st.info("No hay anuncios registrados.")
        return

    opciones = {f"{a['nombre']}  ·  {a['ad_id']}": a["ad_id"] for a in anuncios}
    with st.form("form_manual"):
        sel = st.selectbox("Anuncio", list(opciones.keys()))
        monto = st.number_input("Nuevo monto (presupuesto diario)", min_value=0.0, value=0.0, step=1.0)
        enviado = st.form_submit_button("Registrar cambio", type="primary")

    if enviado:
        ad_id = opciones[sel]
        r = cambio_presupuesto_completo(ad_id, float(monto))
        if r["ok"] and r.get("solo_local"):
            st.warning(f"Registrado solo localmente ({r.get('motivo')}). Nuevo período iniciado.")
        elif r["ok"]:
            st.success("Presupuesto actualizado en Facebook Ads — nuevo período iniciado")
        else:
            st.error(f"Facebook rechazó el cambio: {r['error']}\n\nEl período NO se cerró.")
        time.sleep(1.0)
        st.rerun()


# --------------------------------------------------------------------------- #
#  Candado de contraseña
# --------------------------------------------------------------------------- #
_LOGIN_CSS = """
<style>
@import url('https://fonts.googleapis.com/css2?family=Archivo:wdth,wght@62..125,400..800&family=Inter:wght@400;500;600&display=swap');
[data-testid="stSidebar"], [data-testid="stSidebarCollapsedControl"],
[data-testid="collapsedControl"], header[data-testid="stHeader"], [data-testid="stToolbar"]{ display:none !important; }
[data-testid="stAppViewContainer"], .stApp{ background:var(--bg) !important; overflow:hidden; }
/* Centrado perfecto: una sola columna en el centro exacto */
[data-testid="stMain"]{ display:flex !important; align-items:center !important; justify-content:center !important; min-height:100vh; }
[data-testid="stMainBlockContainer"], .block-container{ max-width:420px !important; width:100%;
    padding:2.5vh 1.1rem !important; position:relative; z-index:2; }

/* ---------- Fondo papel con verde MUY difuminado (patrón suave) ---------- */
.login-bg{ position:fixed; inset:0; z-index:0; overflow:hidden; pointer-events:none; background:var(--bg); }
.login-bg .aurora{ position:absolute; inset:-40%;
    background:
      radial-gradient(45% 45% at 26% 26%, var(--glow1) 0%, transparent 60%),
      radial-gradient(40% 40% at 74% 52%, var(--glow3) 0%, transparent 60%),
      radial-gradient(52% 52% at 50% 82%, var(--glow2) 0%, transparent 62%),
      radial-gradient(35% 35% at 82% 20%, var(--glow1) 0%, transparent 60%);
    filter:blur(70px); animation:aurora 22s ease-in-out infinite alternate; }
.login-bg .grid{ position:absolute; inset:0;
    background-image:linear-gradient(rgba(128,128,128,.10) 1px, transparent 1px),
        linear-gradient(90deg, rgba(128,128,128,.10) 1px, transparent 1px);
    background-size:46px 46px;
    -webkit-mask:radial-gradient(circle at 50% 42%, #000 0%, transparent 78%);
    mask:radial-gradient(circle at 50% 42%, #000 0%, transparent 78%); }
.login-bg .blob{ position:absolute; width:460px; height:460px; border-radius:50%;
    filter:blur(90px); opacity:.22; }
.login-bg .blob-1{ background:var(--signal); top:-140px; left:-120px; animation:blob1 20s ease-in-out infinite alternate; }
.login-bg .blob-2{ background:var(--c-cyan); bottom:-150px; right:-120px; animation:blob2 26s ease-in-out infinite alternate; }
.login-bg .particles span{ position:absolute; width:3px; height:3px; border-radius:50%;
    background:var(--signal); opacity:.22; animation:floaty linear infinite; }
@keyframes aurora{
    0%{ transform:translate(-4%,-3%) rotate(0deg) scale(1.1); }
    50%{ transform:translate(4%,3%) rotate(7deg) scale(1.28); }
    100%{ transform:translate(-2%,5%) rotate(-5deg) scale(1.16); } }
@keyframes blob1{ 0%{transform:translate(0,0) scale(1)} 100%{transform:translate(60px,50px) scale(1.15)} }
@keyframes blob2{ 0%{transform:translate(0,0) scale(1)} 100%{transform:translate(-50px,-40px) scale(1.1)} }
@keyframes floaty{ 0%{transform:translate(0,0); opacity:0}
    10%{opacity:.3} 90%{opacity:.3} 100%{transform:translate(14px,-120px); opacity:0} }

/* ---------- Logo + título ---------- */
.login-brand{ text-align:center; margin:0 0 22px; animation:fadeInDown .6s cubic-bezier(.2,.7,.3,1) both; }
.login-logo{ width:76px; height:76px; margin:0 auto 20px; border-radius:22px; color:var(--on-signal);
    background:var(--signal); display:flex; align-items:center; justify-content:center; }
.login-logo svg{ width:40px; height:40px; }
.login-title, .login-title *{ font-family:'Archivo',sans-serif !important; font-stretch:75% !important; font-weight:800 !important;
    font-size:40px !important; line-height:1 !important; margin:0; letter-spacing:-.01em;
    color:var(--txt) !important; -webkit-text-fill-color:var(--txt) !important; }
/* Botón del ojo (mostrar contraseña): misma superficie que el campo */
.stTextInput button{ background:var(--card) !important; color:var(--sub) !important;
    border:1px solid var(--brd2) !important; border-left:none !important; }
.stTextInput button svg{ fill:var(--sub) !important; }
.login-sub{ font-family:'Inter',sans-serif; color:var(--sub); font-size:14px; margin:10px 0 0; }

/* ---------- Tarjeta blanca ---------- */
div[data-testid="stVerticalBlockBorderWrapper"], .st-key-login_card{
    position:relative; overflow:hidden; padding:18px 18px 8px;
    background:var(--card) !important; backdrop-filter:none;
    border:1px solid var(--card-brd) !important; border-radius:20px !important;
    box-shadow:0 24px 60px -30px rgba(17,17,17,.25);
    animation:fadeInUp .5s cubic-bezier(.2,.7,.3,1) both; }
div[data-testid="stVerticalBlockBorderWrapper"]::before, .st-key-login_card::before{
    content:""; position:absolute; top:0; left:0; right:0; height:3px;
    background:var(--signal); }
.login-cardtitle{ font-family:'Archivo',sans-serif; font-stretch:75%; font-weight:800; font-size:24px; color:var(--txt);
    margin:4px 0 14px; }

/* Campos */
.stTextInput label p, .stTextInput label{ color:var(--sub) !important; font-family:'Inter',sans-serif;
    font-size:13px !important; font-weight:500 !important; }
.stTextInput div[data-baseweb="input"], .stTextInput input{ background:var(--card) !important;
    border-radius:10px !important; }
.stTextInput input{ border:1px solid var(--brd2) !important; color:var(--txt) !important;
    padding:13px 14px !important; font-family:'Inter',sans-serif; }
.stTextInput input:focus{ border-color:var(--txt) !important;
    box-shadow:0 0 0 3px rgba(215,255,58,.55) !important; }
.stTextInput div[data-baseweb="input"]{ border:none !important; }

/* Botón: PÍLDORA neón lima (mismo look que el resto de la app) */
.stButton>button{ position:relative; overflow:hidden; width:100%;
    border:1px solid var(--on-signal) !important; border-radius:9999px !important;
    background:var(--signal) !important; color:var(--on-signal) !important;
    font-family:'Inter',sans-serif; font-weight:600 !important; font-size:15px;
    padding:12px 0 !important;
    box-shadow:none !important; transition:transform .3s ease-out, box-shadow .3s ease-out; }
.stButton>button:hover{ transform:translateY(-2px); box-shadow:0 10px 22px -10px rgba(17,17,17,.4) !important; }
.stButton>button p{ color:var(--on-signal) !important; }

/* Features abajo */
.login-feats2{ display:flex; align-items:center; justify-content:center; gap:14px; flex-wrap:wrap;
    margin:20px auto 0; animation:fadeInUp .5s ease both; }
.login-feats2 .feat{ display:flex; align-items:center; gap:7px; color:var(--sub);
    font-family:'Inter',sans-serif; font-size:12px; }
.login-feats2 .feat svg{ width:15px; height:15px; stroke:var(--c-green); opacity:.9; }
.login-feats2 .sep{ width:1px; height:14px; background:var(--card-brd); }
.login-foot{ position:fixed; left:0; right:0; bottom:14px; text-align:center;
    font-family:'Inter',sans-serif; color:var(--sub); font-size:11px; z-index:3; line-height:1.7; }
.login-foot .ver{ color:var(--sub); font-size:10.5px; }
.login-foot .hp{ color:var(--c-green); }

@media (prefers-reduced-motion: reduce){ .login-brand, .login-feats2, .st-key-login_card, .login-bg *{ animation:none !important; } }
/* Celular: el pie deja de ser fijo para no montarse sobre la lista de abajo */
@media (max-width:768px){ .login-foot{ position:static; margin-top:18px; } .login-title, .login-title *{ font-size:34px !important; } }
@keyframes fadeInDown{ 0%{opacity:0; transform:translateY(-18px)} 100%{opacity:1; transform:translateY(0)} }
@keyframes fadeInUp{ 0%{opacity:0; transform:translateY(18px)} 100%{opacity:1; transform:translateY(0)} }
</style>
"""

_LOGIN_HEADER = """
<div class="login-brand">
  <div class="login-logo">
    <svg viewBox="0 0 24 24" fill="none" xmlns="http://www.w3.org/2000/svg">
      <path d="M12 2 3 7v10l9 5 9-5V7l-9-5Z" fill="currentColor" opacity=".10"/>
      <path d="M12 2 3 7v10l9 5 9-5V7l-9-5Z" stroke="currentColor" stroke-width="1.3"/>
      <path d="M7 14l3-4 2 2.4L15 8l2 3" stroke="currentColor" stroke-width="1.7"
            stroke-linecap="round" stroke-linejoin="round" fill="none"/>
    </svg>
  </div>
  <h1 class="login-title">Ads Command Center</h1>
  <p class="login-sub">Control total de tus campañas de Facebook Ads</p>
</div>
"""

_LOGIN_FEATS = """
<div class="login-feats2">
  <div class="feat">
    <svg viewBox="0 0 24 24" fill="none" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
      <rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/>
      <rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/></svg>
    <span>Campañas, conjuntos y anuncios</span>
  </div>
  <div class="sep"></div>
  <div class="feat">
    <svg viewBox="0 0 24 24" fill="none" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
      <path d="M3 3v18h18"/><path d="M7 15l4-5 3 3 5-7"/></svg>
    <span>ROAS, gasto y presupuesto de hoy</span>
  </div>
  <div class="sep"></div>
  <div class="feat">
    <svg viewBox="0 0 24 24" fill="none" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
      <path d="M10 13a5 5 0 0 0 7 0l3-3a5 5 0 0 0-7-7l-1 1"/>
      <path d="M14 11a5 5 0 0 0-7 0l-3 3a5 5 0 0 0 7 7l1-1"/></svg>
    <span>Excel + Supabase unidos</span>
  </div>
</div>
"""

# Partículas flotantes (posiciones y duraciones fijas, deterministas).
_LOGIN_PARTICULAS = [(8, 78, 15, 0), (18, 40, 18, 3), (27, 88, 13, 6), (36, 20, 20, 1),
                     (45, 65, 16, 4), (54, 35, 19, 7), (63, 82, 14, 2), (72, 15, 21, 5),
                     (80, 58, 17, 8), (88, 30, 15, 3), (94, 72, 19, 6), (13, 55, 16, 9)]


def _login_bg_html() -> str:
    parts = "".join(
        f'<span style="left:{x}%;top:{y}%;animation-duration:{d}s;animation-delay:{dl}s"></span>'
        for (x, y, d, dl) in _LOGIN_PARTICULAS)
    return ('<div class="login-bg"><div class="aurora"></div><div class="grid"></div>'
            '<div class="blob blob-1"></div><div class="blob blob-2"></div>'
            f'<div class="particles">{parts}</div></div>')


def _auth_token() -> str:
    """Token de sesión (hash del usuario+contraseña). NO es la contraseña; sirve para
    recordar la sesión en la URL y no cerrarla al recargar el navegador."""
    import hashlib
    return hashlib.sha256(f"{config.APP_USER}:{config.APP_PASSWORD}".encode()).hexdigest()[:24]


def _gate_password():
    if not config.APP_PASSWORD:
        return
    if st.session_state.get("_auth_ok"):
        return
    # Sesión recordada en la URL (sobrevive el F5/recarga del navegador).
    if st.query_params.get("s") == _auth_token():
        st.session_state["_auth_ok"] = True
        return

    st.markdown(_LOGIN_CSS, unsafe_allow_html=True)
    st.markdown(_login_bg_html(), unsafe_allow_html=True)
    st.markdown(_LOGIN_HEADER, unsafe_allow_html=True)
    with st.container(border=True, key="login_card"):
        st.markdown('<div class="login-cardtitle">Iniciar sesión</div>', unsafe_allow_html=True)
        usuario = st.text_input("Usuario", key="_user", placeholder="usuario")
        pwd = st.text_input("Contraseña", type="password", key="_pwd", placeholder="••••••••")
        entrar = st.button("Entrar", use_container_width=True, type="primary")
        if entrar:
            if usuario.strip() == config.APP_USER and pwd == config.APP_PASSWORD:
                st.session_state["_auth_ok"] = True
                st.query_params["s"] = _auth_token()  # recuerda la sesión al recargar
                st.rerun()
            else:
                st.error("Usuario o contraseña incorrectos.")
    st.markdown(_LOGIN_FEATS, unsafe_allow_html=True)
    st.markdown(
        f'<div class="login-foot"><span class="ver">{_html.escape(APP_VERSION)}</span><br>'
        f'Hecho con <span class="hp">&#10084;</span> por Daniel M</div>',
        unsafe_allow_html=True)
    st.stop()


# --------------------------------------------------------------------------- #
#  Sección — Conexiones (multi-Business / tokens)
# --------------------------------------------------------------------------- #
def _limpiar_cache_insights():
    try:
        _insights_cache.clear()
    except Exception:
        pass


def _guardar_conexion_probada(alias: str, token: str, app_id: str, app_secret: str,
                              conexion_id: "int | None" = None) -> bool:
    """Prueba token + App ID + App Secret contra Facebook y, si funcionan, guarda.
    Devuelve True si guardó. Así nunca queda guardada una conexión rota (p. ej. un
    token de un Business con el App Secret de otra app → 'Invalid appsecret_proof')."""
    r = fb.probar_conexion(token, app_id, app_secret)
    if not r["ok"]:
        st.error(f"Facebook rechazó los datos: {r['error']}\n\n"
                 "Revisa que el **token**, el **App ID** y el **App Secret** sean de la "
                 "**misma app** y del **mismo Business**.")
        return False
    if conexion_id is None:
        conexion_id = db.agregar_conexion(alias, token, app_id, app_secret)
    else:
        db.actualizar_conexion(conexion_id, alias=alias, token=token, app_id=app_id,
                               app_secret=app_secret, ultimo_error=None)
    _limpiar_cache_insights()
    nombres = ", ".join(x["name"] for x in r["cuentas"][:12])
    st.success(f"Business **{alias}** guardado (#{conexion_id}) · "
               f"{len(r['cuentas'])} cuenta(s): {nombres}. Pulsa **Recargar anuncios de "
               "Facebook** (barra lateral) para traer sus anuncios.")
    return True


def seccion_conexiones():
    st.header("Business conectados")
    st.caption("Un registro por cada **Business Manager**, con la **app de Meta que creaste "
               "para ese Business**: su **token** de Usuario del Sistema, su **App ID** y su "
               "**App Secret**. Los tres deben ser de la misma app. Se guardan solo en este "
               "servidor (volumen /data), nunca en el repositorio.")

    cons = db.obtener_conexiones()
    if not cons:
        st.info("Aún no hay ningún Business conectado. Agrega el primero abajo.")
    for c in cons:
        with st.container(border=True):
            col = st.columns([5, 2, 2, 2])
            tok = c.get("token") or ""
            col[0].markdown(f"**{_html.escape(c.get('alias') or 'Business')}**  ·  #{c['id']}")
            col[0].caption(f"App ID {c.get('app_id') or '— (sin App ID)'}  ·  token …{tok[-6:]}")
            if c.get("ultimo_error"):
                col[0].caption(f"⚠️ {c['ultimo_error']}")
            activa = bool(c["activo"])
            if col[1].button("Desactivar" if activa else "Activar", key=f"act_{c['id']}"):
                db.actualizar_conexion(c["id"], activo=0 if activa else 1)
                _limpiar_cache_insights()
                st.rerun()
            if col[2].button("Probar", key=f"probar_{c['id']}"):
                r = fb.probar_conexion(tok, c.get("app_id"), c.get("app_secret"))
                if r["ok"]:
                    nombres = ", ".join(x["name"] for x in r["cuentas"][:12])
                    st.success(f"OK · {len(r['cuentas'])} cuenta(s): {nombres}")
                else:
                    st.error(r["error"])
            if col[3].button("Eliminar", key=f"del_{c['id']}"):
                st.session_state[f"_confirm_del_{c['id']}"] = True
            if st.session_state.get(f"_confirm_del_{c['id']}"):
                st.warning(f"¿Eliminar **{c.get('alias') or 'Business'}**? Sus anuncios dejarán "
                           "de actualizarse.")
                k1, k2 = st.columns(2)
                if k1.button("Sí, eliminar", key=f"del_ok_{c['id']}", type="primary"):
                    db.eliminar_conexion(c["id"])
                    st.session_state.pop(f"_confirm_del_{c['id']}", None)
                    _limpiar_cache_insights()
                    st.rerun()
                if k2.button("Cancelar", key=f"del_no_{c['id']}"):
                    st.session_state.pop(f"_confirm_del_{c['id']}", None)
                    st.rerun()
            with st.expander("Editar (cambiar token, App ID o App Secret)"):
                with st.form(f"form_edit_{c['id']}"):
                    e_alias = st.text_input("Nombre del Business", value=c.get("alias") or "")
                    e_app_id = st.text_input("App ID", value=c.get("app_id") or "")
                    e_secret = st.text_input("App Secret", type="password",
                                             placeholder="(déjalo vacío para conservar el actual)")
                    e_token = st.text_area("Token", height=80,
                                           placeholder="(déjalo vacío para conservar el actual)")
                    if st.form_submit_button("Probar y guardar cambios", type="primary"):
                        n_token = e_token.strip() or tok
                        n_secret = e_secret.strip() or (c.get("app_secret") or "")
                        if not (e_app_id.strip() and n_secret and n_token):
                            st.error("Faltan datos: App ID, App Secret y token son obligatorios.")
                        elif _guardar_conexion_probada(e_alias.strip() or "Business", n_token,
                                                       e_app_id.strip(), n_secret, c["id"]):
                            time.sleep(1.0)
                            st.rerun()

    st.subheader("➕ Conectar un Business")
    with st.form("form_conexion", clear_on_submit=False):
        alias = st.text_input("Nombre del Business *", placeholder="ej. BM Amigurumis")
        app_id = st.text_input("App ID *", help="developers.facebook.com → tu app → "
                               "Configuración → Básica → Identificador de la app")
        app_secret = st.text_input("App Secret *", type="password",
                                   help="Misma pantalla → Clave secreta de la app → Mostrar")
        token = st.text_area("Token de Usuario del Sistema *", height=90,
                             help="business.facebook.com → Configuración del negocio → Usuarios "
                                  "del sistema → Generar token (elige ESTA app; permisos "
                                  "ads_management, ads_read, business_management)")
        guardar = st.form_submit_button("Probar y guardar", type="primary")

    if guardar:
        faltan = [n for n, v in (("Nombre", alias), ("App ID", app_id),
                                 ("App Secret", app_secret), ("Token", token)) if not v.strip()]
        if faltan:
            st.error("Faltan: " + ", ".join(faltan))
        elif _guardar_conexion_probada(alias.strip(), token.strip(), app_id.strip(),
                                       app_secret.strip()):
            time.sleep(1.0)
            st.rerun()


# --------------------------------------------------------------------------- #
#  Layout principal
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
#  Tema visual (modo oscuro pulido)
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
#  Paletas: cada una con versión oscura y clara. Se elige en Configuración →
#  Apariencia (db: ui_paleta, ui_modo). Todos los colores de la app salen de aquí.
# --------------------------------------------------------------------------- #
def _tema(bg, card, surf2, sbar, brd, brd2, txt, sub, ter, signal, on_signal, soft, link,
          green, red, amber, blue, purple, cyan, glow1, glow2, glow3):
    return dict(bg=bg, card=card, surf2=surf2, sbar=sbar, brd=brd, brd2=brd2, txt=txt, sub=sub,
                ter=ter, signal=signal, on_signal=on_signal, soft=soft, link=link, green=green,
                red=red, amber=amber, blue=blue, purple=purple, cyan=cyan,
                glow1=glow1, glow2=glow2, glow3=glow3)


PALETAS = {
    "selva": {
        "nombre": "Selva", "desc": "Oliva y lima, con verde-azulado y azul para dar vida",
        "dark": _tema("#131710", "#1B2017", "#222A1E", "#161A13", "#2E3628", "#3A4432", "#EEF0E4",
                      "#A9B09C", "#6F7866", "#D7FF3A", "#18181B", "rgba(215,255,58,.28)", "#6EE7D2",
                      "#5BD48A", "#FF7A95", "#F5B942", "#7FA6FF", "#B79CFF", "#5FD3E8",
                      "rgba(215,255,58,.16)", "rgba(110,231,210,.14)", "rgba(127,166,255,.14)"),
        "light": _tema("#F3F3EB", "#FFFFFF", "#E9EBDD", "#EEF0E3", "#DADFCC", "#C4CCB3", "#17191A",
                       "#5B6256", "#8A9183", "#D7FF3A", "#18181B", "rgba(170,205,20,.30)", "#0F766E",
                       "#166534", "#9F1239", "#92400E", "#1D4ED8", "#6D28D9", "#0E7490",
                       "rgba(215,255,58,.45)", "rgba(20,184,166,.18)", "rgba(37,99,235,.12)"),
    },
    "tinta": {
        "nombre": "Tinta", "desc": "Papel y tinta, acento cobalto",
        "dark": _tema("#121316", "#1A1C21", "#202329", "#15171B", "#2B2E35", "#3A3E47", "#ECEAE3",
                      "#9A9CA4", "#6B6E76", "#7B95FF", "#0E1024", "rgba(123,149,255,.26)", "#9DB0FF",
                      "#5DD49A", "#FF7A8A", "#F5B84C", "#7B95FF", "#C3A6FF", "#5FD3E8",
                      "rgba(123,149,255,.16)", "rgba(93,212,154,.10)", "rgba(195,166,255,.12)"),
        "light": _tema("#F5F3EE", "#FFFFFF", "#ECE9E1", "#F0EEE7", "#DFDCD4", "#CBC7BD", "#15161A",
                       "#5B5E66", "#8A8D95", "#2448D6", "#FFFFFF", "rgba(36,72,214,.14)", "#1F3FBF",
                       "#1A7F4B", "#C8283D", "#A35B00", "#2448D6", "#6D28D9", "#0E7490",
                       "rgba(36,72,214,.12)", "rgba(26,127,75,.10)", "rgba(109,40,217,.10)"),
    },
    "terminal": {
        "nombre": "Terminal", "desc": "Azul marino y ámbar de tablero de bolsa",
        "dark": _tema("#0B1220", "#121B2E", "#182440", "#0E1627", "#22304B", "#2F4064", "#E6ECF8",
                      "#8E9AB5", "#5F6B86", "#FFB020", "#15130A", "rgba(255,176,32,.26)", "#7CB4FF",
                      "#3DDC97", "#FF5C7A", "#FFB020", "#7CB4FF", "#C3A6FF", "#5FD3E8",
                      "rgba(255,176,32,.14)", "rgba(124,180,255,.14)", "rgba(61,220,151,.12)"),
        "light": _tema("#F2F5FA", "#FFFFFF", "#E6EBF4", "#EDF1F8", "#D6DEEB", "#BFCBDD", "#0E1626",
                       "#5A6680", "#8792A8", "#FFB020", "#15130A", "rgba(255,176,32,.32)", "#1D5FD1",
                       "#117A4C", "#C21F3E", "#9A5A00", "#1D5FD1", "#6D28D9", "#0E7490",
                       "rgba(255,176,32,.22)", "rgba(29,95,209,.12)", "rgba(17,122,76,.10)"),
    },
    "pizarra": {
        "nombre": "Pizarra", "desc": "Gris azulado y violeta, con cian y rosa",
        "dark": _tema("#15141D", "#1D1C27", "#242333", "#18171F", "#2E2C3D", "#3D3A50", "#ECEAF4",
                      "#9C9AAD", "#6C6A7D", "#9F8CFF", "#15131F", "rgba(159,140,255,.26)", "#B9ABFF",
                      "#58D597", "#FF7792", "#F4B54A", "#7FA6FF", "#B9ABFF", "#5FD3E8",
                      "rgba(159,140,255,.18)", "rgba(95,211,232,.12)", "rgba(255,119,146,.10)"),
        "light": _tema("#F4F3F8", "#FFFFFF", "#EAE8F2", "#EFEDF6", "#DEDCE8", "#C9C6D8", "#17161F",
                       "#5E5C6E", "#8B899B", "#6D4AFF", "#FFFFFF", "rgba(109,74,255,.14)", "#5B3DE0",
                       "#1A7F4B", "#C8283D", "#A35B00", "#4C3BCF", "#6D4AFF", "#0E7490",
                       "rgba(109,74,255,.12)", "rgba(14,116,144,.10)", "rgba(200,40,61,.08)"),
    },
}
PALETA_DEFECTO, MODO_DEFECTO = "selva", "auto"


def _preferencias_ui() -> tuple[str, str]:
    """(paleta, modo) guardados en Configuración → Apariencia. modo: auto|dark|light."""
    try:
        pal = (db.get_config("ui_paleta", PALETA_DEFECTO) or PALETA_DEFECTO).lower()
        modo = (db.get_config("ui_modo", MODO_DEFECTO) or MODO_DEFECTO).lower()
    except Exception:
        pal, modo = PALETA_DEFECTO, MODO_DEFECTO
    if pal not in PALETAS:
        pal = PALETA_DEFECTO
    if modo not in ("auto", "dark", "light"):
        modo = MODO_DEFECTO
    return pal, modo


def _inject_theme_vars():
    """Inyecta la paleta elegida como variables CSS (:root) y fija los HEX que usan
    Plotly/SVG (esas capas NO resuelven var(--…)). Se llama ANTES que cualquier otro CSS.
    El modo "auto" sigue el ?theme=light|dark que manda Datibot (oscuro por defecto)."""
    pal, modo = _preferencias_ui()
    qp = (st.query_params.get("theme") or "").strip().lower()
    if modo == "auto":
        theme = qp if qp in ("light", "dark") else "dark"
    else:
        theme = modo
    T = PALETAS[pal][theme]
    global TXT_HEX, GRID_HEX, TER_HEX, SUB_HEX, C_OK, C_SIGNAL
    global C_GREEN, C_RED, C_AMBER, C_BLUE, C_PURPLE, C_CYAN, C_WARN, C_BAD
    TXT_HEX, GRID_HEX, TER_HEX, SUB_HEX = T["txt"], T["brd"], T["ter"], T["sub"]
    C_GREEN, C_RED, C_AMBER = T["green"], T["red"], T["amber"]
    C_BLUE, C_PURPLE, C_CYAN = T["blue"], T["purple"], T["cyan"]
    C_WARN, C_BAD, C_OK, C_SIGNAL = C_AMBER, C_RED, C_GREEN, T["signal"]
    css = (f"--bg:{T['bg']};--card:{T['card']};--surf2:{T['surf2']};--sbar:{T['sbar']};"
           f"--card-brd:{T['brd']};--brd2:{T['brd2']};--txt:{T['txt']};--sub:{T['sub']};--ter:{T['ter']};"
           f"--signal:{T['signal']};--on-signal:{T['on_signal']};--signal-soft:{T['soft']};--link:{T['link']};"
           f"--c-green:{T['green']};--c-red:{T['red']};--c-amber:{T['amber']};--c-blue:{T['blue']};"
           f"--c-purple:{T['purple']};--c-cyan:{T['cyan']};"
           f"--glow1:{T['glow1']};--glow2:{T['glow2']};--glow3:{T['glow3']};"
           f"--ok:{T['green']};--warn:{T['red']};--p1:{T['txt']};--p2:{T['txt']};--plight:{T['txt']};")
    st.markdown(f"<style>:root{{{css}}} html{{color-scheme:{theme};}}</style>", unsafe_allow_html=True)
    st.session_state["_ui_theme"] = theme
    st.session_state["_ui_paleta"] = pal


def _inject_responsive_css():
    """Capa final de estilo (v146): tipografía Archivo, botones secundarios en contorno
    y diseño RESPONSIVE para celular. Va DESPUÉS de _inject_css para ganarle sin tocar
    las reglas previas; si algo se ve mal, basta con no llamar a esta función."""
    st.markdown("""
    <style>
    /* ---- Tipografía: Archivo condensada para cifras y títulos, números tabulares ---- */
    h1, .stMarkdown h1, h2, .stMarkdown h2, .toptab.active, .tval, .acc-name,
    [data-testid="stMetricValue"], .login-title, .login-cardtitle,
    [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stHorizontalBlock"] button p,
    [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stLayoutWrapper"] button p{
        font-family:'Archivo',sans-serif !important; font-stretch:75% !important;
        font-weight:800 !important; letter-spacing:-.01em !important;
        font-variant-numeric:tabular-nums lining-nums; }
    .toptab.active,
    [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stHorizontalBlock"] button p,
    [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stLayoutWrapper"] button p{
        text-transform:none !important; font-size:clamp(28px,3.4vw,46px) !important;
        line-height:1 !important; white-space:nowrap !important; }
    h1, .stMarkdown h1{ text-transform:none !important; font-size:clamp(28px,3.6vw,48px) !important;
        line-height:1 !important; }
    /* Etiquetas: sin MAYÚSCULAS forzadas ni tracking ancho (se leen mejor). */
    .tlbl, .hcol, table.ads thead th, [data-testid="stMetricLabel"],
    .stButton button[kind="tertiary"] p, .acc-name small, .meta-mini{
        text-transform:none !important; letter-spacing:0 !important; }
    .tlbl{ font-size:12.5px !important; font-weight:600 !important; }
    .stButton button[kind="tertiary"] p{ font-size:11px !important; font-weight:600 !important; }
    .big, .sub, .meta-mini, .gcell{ font-variant-numeric:tabular-nums; }

    /* ---- Tarjetas de cifras: el número nunca se parte en dos líneas ---- */
    .tcard{ container-type:inline-size; min-width:0 !important; }
    .tval{ white-space:normal !important; word-break:keep-all; overflow-wrap:normal;
        font-size:clamp(17px,12.5cqi,38px) !important; line-height:1.05 !important; }
    /* Cifras de la tabla: solo se parten en el espacio ("80,00 / US$"), nunca a mitad. */
    .big, .sub, .gcell{ word-break:keep-all !important; overflow-wrap:normal !important; }
    /* Barra lateral y marca sin MAYÚSCULAS forzadas */
    [data-testid="stSidebar"] *, .acc-name{ text-transform:none !important; }
    [data-testid="stSidebar"] label, [data-testid="stSidebar"] .stButton p{ letter-spacing:0 !important; }

    /* ---- Botones: lima solo para la acción principal; secundarios en contorno ---- */
    html body .stApp .stButton button[kind="secondary"],
    html body .stApp [data-testid="stBaseButton-secondary"]{
        background:transparent !important; background-color:transparent !important;
        border:1px solid var(--brd2) !important; box-shadow:none !important; }
    html body .stApp .stButton button[kind="secondary"] p,
    html body .stApp [data-testid="stBaseButton-secondary"] p{ color:var(--txt) !important; }
    html body .stApp .stButton button[kind="secondary"]:hover,
    html body .stApp [data-testid="stBaseButton-secondary"]:hover{
        border-color:var(--txt) !important; background:var(--surf2) !important; }
    /* Las pestañas Dashboard/Gráficos son botones-título: sin contorno ni fondo. */
    html body .stApp [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stHorizontalBlock"] button,
    html body .stApp [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stLayoutWrapper"] button{
        border:none !important; background:transparent !important; background-color:transparent !important; }
    /* Streamlit pone margin-bottom:-16px al markdown: desalineaba "Dashboard" de "Gráficos". */
    [data-testid="stMarkdownContainer"]:has(> .toptab.active){ margin-bottom:0 !important; }
    /* Controles segmentados (Ver por / Estado) en minúsculas normales */
    button[kind="segmented_control"], button[kind="segmented_controlActive"],
    button[data-variant="segmented_control"],
    button[kind="segmented_control"] *, button[kind="segmented_controlActive"] *,
    button[data-variant="segmented_control"] *{ text-transform:none !important; letter-spacing:0 !important; }
    /* Iconos Material: en botones secundarios/terciarios, expanders y el control de la barra
       lateral heredan tinta oscura (var(--on-signal)) -> invisibles en oscuro. Tinta del tema. */
    .stApp button[kind="secondary"] [data-testid="stIconMaterial"],
    .stApp button[kind="tertiary"] [data-testid="stIconMaterial"],
    .stApp [data-testid="stBaseButton-secondary"] [data-testid="stIconMaterial"],
    [data-testid="stExpander"] [data-testid="stIconMaterial"],
    [data-testid="stSidebarCollapseButton"] [data-testid="stIconMaterial"],
    [data-testid="stSidebarCollapsedControl"] [data-testid="stIconMaterial"],
    [data-testid="stSidebarCollapsedControl"] svg, [data-testid="stSidebarCollapseButton"] svg{
        color:var(--txt) !important; fill:var(--txt) !important; opacity:1 !important; }
    /* Placeholder de los filtros (multiselect): "Todos los Business" era tinta oscura al 60 %. */
    [data-testid="stMultiSelect"] [data-baseweb="select"] > div > div > div:not([data-baseweb="tag"]),
    [data-testid="stSelectbox"] [data-baseweb="select"] > div > div > div{ color:var(--sub) !important; }
    [data-testid="stSelectbox"] [data-baseweb="select"] [aria-selected], [data-baseweb="select"] input{ color:var(--txt) !important; }
    /* Botón de un popover ABIERTO (Filtros, Registrar venta…): Streamlit le pone fondo
       claro y el texto del tema queda invisible en oscuro. Misma superficie que cerrado. */
    [data-testid="stPopover"] > button, [data-testid="stPopover"] > div > button,
    [data-testid="stPopoverButton"], [data-testid="stPopoverButton"][aria-expanded="true"],
    [data-testid="stPopover"] button[aria-expanded="true"]{
        background:var(--card) !important; background-color:var(--card) !important;
        border:1px solid var(--brd2) !important; color:var(--txt) !important; }
    [data-testid="stPopover"] button[aria-expanded="true"] *,
    [data-testid="stPopoverButton"][aria-expanded="true"] *{ color:var(--txt) !important; }
    /* Tarjetas KPI: tinte suave del color de cada cifra (más vida sin perder contraste) */
    .tcard{ background:linear-gradient(180deg, color-mix(in srgb, var(--acc, var(--signal)) 13%, var(--card)),
        var(--card) 62%) !important; }
    /* Campo de fecha (Gráficos): misma superficie que los demás campos */
    [data-testid="stDateInput"] input, [data-testid="stDateInput"] div[data-baseweb="input"],
    [data-testid="stDateInput"] div[data-baseweb="base-input"]{
        background:var(--card) !important; color:var(--txt) !important; border-color:var(--brd2) !important; }
    [data-testid="stDateInput"] svg{ fill:var(--sub) !important; }
    /* Enlaces con el color de enlace de la paleta */
    .stMarkdown a, [data-testid="stCaptionContainer"] a{ color:var(--link) !important; }
    /* Foco visible con teclado */
    .stApp button:focus-visible, .stApp input:focus-visible, .stApp textarea:focus-visible{
        outline:2px solid var(--signal) !important; outline-offset:2px !important; }
    @media (prefers-reduced-motion: reduce){
        *, *::before, *::after{ animation:none !important; transition:none !important; } }

    /* ===================== CELULAR / TABLET (≤ 768 px) ===================== */
    @media (max-width: 768px){
        [data-testid="stMainBlockContainer"], .block-container{
            padding-left:14px !important; padding-right:14px !important; padding-top:.6rem !important; }
        /* Cifras clave en cuadrícula de 2 columnas */
        .trow{ display:grid !important; grid-template-columns:1fr 1fr; gap:10px !important; }
        .trow .tcard{ padding:12px 12px 11px !important; border-radius:14px !important; }
        .trow .tcard:last-child:nth-child(odd){ grid-column:1 / -1; }
        .tval{ font-size:clamp(20px,12cqi,30px) !important; }
        /* Tabla de anuncios: se desliza de lado; las celdas NO se apilan */
        .st-key-tabla_ads{ overflow-x:auto !important; -webkit-overflow-scrolling:touch;
            overscroll-behavior-x:contain; padding-bottom:8px; }
        .st-key-tabla_ads [data-testid="stHorizontalBlock"]{ flex-wrap:nowrap !important; }
        .st-key-tabla_ads [data-testid="stColumn"]{ min-width:0 !important; }
        .st-key-tabla_ads > div > [data-testid="stHorizontalBlock"],
        .st-key-tabla_ads > [data-testid="stHorizontalBlock"],
        .st-key-tabla_ads > div > [data-testid="stLayoutWrapper"],
        .st-key-tabla_ads > [data-testid="stLayoutWrapper"],
        .st-key-tabla_ads hr.rowline{ min-width:1500px !important; }
        .st-key-tabla_ads .big, .st-key-tabla_ads .sub{ white-space:nowrap !important; }
        .st-key-tabla_ads .big{ font-size:14px !important; }
        /* Títulos/pestañas y controles más compactos */
        .toptab.active,
        [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stHorizontalBlock"] button p,
        [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stLayoutWrapper"] button p{
            font-size:30px !important; }
        button[kind="segmented_control"] p, button[kind="segmented_controlActive"] p{
            font-size:13px !important; }
        .stButton button{ min-height:44px; }
        /* Menú lateral en celular: capa opaca por encima del contenido, con sombra */
        [data-testid="stSidebar"]{ z-index:999 !important; background:var(--sbar) !important;
            box-shadow:14px 0 40px rgba(0,0,0,.35); }
        [data-testid="stSidebar"] > div, [data-testid="stSidebarContent"]{ background:var(--sbar) !important; }
        /* Dashboard | Gráficos en una sola línea */
        [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stLayoutWrapper"] [data-testid="stHorizontalBlock"],
        [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stHorizontalBlock"]{
            flex-wrap:nowrap !important; gap:18px !important; align-items:baseline !important; }
        [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stLayoutWrapper"] [data-testid="stColumn"],
        [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stHorizontalBlock"] [data-testid="stColumn"]{
            min-width:0 !important; width:auto !important; flex:0 0 auto !important; }
    }
    </style>
    """, unsafe_allow_html=True)


def _inject_css():
    st.markdown("""
    <style>
    @import url('https://fonts.googleapis.com/css2?family=Archivo:wdth,wght@62..125,400..800&family=Inter:wght@400;500;600;700&display=swap');
    /* La paleta (:root con --bg/--card/--txt/… por tema) se inyecta ANTES en
       _inject_theme_vars() según ?theme=light|dark que manda Datibot. */
    /* Contenedores TRANSPARENTES para que se vea el fondo (glow + ::before). */
    html, body{ background:var(--bg); }
    .stApp{ background:var(--bg) !important; color:var(--txt) !important; }
    [data-testid="stAppViewContainer"], [data-testid="stMain"],
    [data-testid="stMainBlockContainer"], .block-container,
    [data-testid="stHeader"]{ background:transparent !important; }
    [data-testid="stMainBlockContainer"], .block-container{ position:relative; z-index:1;
        padding-top:1.2rem !important; }
    [data-testid="stSidebar"]{ z-index:2; }  /* sin tocar position: en celular Streamlit la pone fija como capa */

    /* Scrollbar delgado neutro */
    ::-webkit-scrollbar{ width:9px; height:9px; }
    ::-webkit-scrollbar-thumb{ background:rgba(128,128,128,.35); border-radius:8px; }
    ::-webkit-scrollbar-thumb:hover{ background:rgba(128,128,128,.55); }
    ::-webkit-scrollbar-track{ background:transparent; }

    body, .stMarkdown, p, label, input, textarea, button, li, td, th{ font-family:'Inter',sans-serif; color:var(--txt); }
    /* Títulos masivos estilo editorial (Anton condensada) */
    h1,.stMarkdown h1{ font-family:'Archivo',sans-serif !important; font-weight:400 !important;
        text-transform:uppercase; letter-spacing:-.02em; line-height:.92;
        color:var(--txt) !important; -webkit-text-fill-color:var(--txt) !important;
        background:none !important; font-size:clamp(34px,4.4vw,60px); }
    h2,.stMarkdown h2{ font-family:'Archivo',sans-serif !important; font-weight:400 !important;
        text-transform:uppercase; letter-spacing:-.01em; color:var(--txt) !important;
        -webkit-text-fill-color:var(--txt) !important; background:none !important; }
    h3,h4,.stMarkdown h3,.stMarkdown h4{ font-family:'Inter',sans-serif !important; font-weight:600;
        color:var(--txt) !important; -webkit-text-fill-color:var(--txt) !important; background:none !important; }
    /* Etiquetas / captions en mono, tono editorial */
    [data-testid="stCaptionContainer"], .stCaption, small{ color:var(--sub) !important; }
    /* Restaurar la fuente de iconos de Material */
    [class*="material-symbols"], [class*="material-icons"], .material-icons,
    span[data-testid="stIconMaterial"], [data-testid="stIconMaterial"]{
        font-family:'Material Symbols Outlined','Material Symbols Rounded','Material Icons' !important;
        -webkit-text-fill-color:initial;
    }
    /* Sidebar: papel un punto más cálido, con línea a la derecha */
    [data-testid="stSidebar"]{ background:var(--sbar) !important; border-right:1px solid var(--card-brd); }
    /* Marca ACC arriba a la izquierda */
    .acc-brand{ display:flex; align-items:center; gap:11px; padding:2px 2px 8px; }
    .acc-logo{ width:42px; height:42px; border-radius:12px; flex:none; color:var(--on-signal);
        background:var(--signal); display:flex; align-items:center; justify-content:center; }
    .acc-logo svg{ width:23px; height:23px; }
    .acc-name{ font-family:'Archivo',sans-serif; font-weight:400; font-size:18px; line-height:1;
        text-transform:uppercase; letter-spacing:-.01em; color:var(--txt); }
    .acc-name small{ display:block; font-family:'Archivo',sans-serif; font-size:8.5px; font-weight:400;
        letter-spacing:.16em; color:var(--sub); -webkit-text-fill-color:var(--sub); margin-top:4px; }
    [data-testid="stSidebar"] h3{ color:var(--sub); text-transform:uppercase; font-size:12px;
        letter-spacing:.12em; font-weight:600; font-family:'Archivo',sans-serif; }
    /* "Letras" de la columna izquierda: etiquetas de filtros/inputs en mono editorial */
    [data-testid="stSidebar"] label, [data-testid="stSidebar"] label p{
        font-family:'Archivo',sans-serif !important; text-transform:uppercase;
        letter-spacing:.08em; font-size:11px !important; font-weight:400 !important; color:var(--sub) !important; }
    [data-testid="stSidebar"] [data-testid="stCaptionContainer"], [data-testid="stSidebar"] small{
        font-family:'Archivo',sans-serif; color:var(--sub) !important; }
    /* Encabezados de expanders del sidebar (Filtros, Cuadre…): mono uppercase */
    [data-testid="stSidebar"] [data-testid="stExpander"] summary p{
        font-family:'Archivo',sans-serif !important; text-transform:uppercase;
        letter-spacing:.06em; font-size:12px !important; font-weight:700 !important; }
    /* Navegación del pie (Dashboard/Config/Bitácora): mono uppercase */
    [data-testid="stSidebar"] .stButton>button p{ font-family:'Archivo',sans-serif !important;
        text-transform:uppercase; letter-spacing:.05em; font-size:12px !important; }
    [data-testid="stStatusWidget"]{ display:none !important; }

    /* TODOS los botones: PÍLDORA neón lima con borde y texto negro
       (mismo look que el segmentado activo "CONJUNTO DE ANUNCIOS"). Se eleva al hover.
       Selectores amplios + color hardcodeado para ganarle al tema primario negro. */
    .stButton button, .stDownloadButton button, .stFormSubmitButton button,
    [data-testid="stBaseButton-primary"], [data-testid="stBaseButton-secondary"],
    [data-testid="baseButton-primary"], [data-testid="baseButton-secondary"],
    button[kind="primary"], button[kind="secondary"]{
        border-radius:9999px !important; font-weight:600 !important; color:var(--on-signal) !important;
        transition:all .2s ease-out; background:var(--signal) !important; background-color:var(--signal) !important;
        border:1px solid transparent !important; box-shadow:none !important;
        font-family:'Inter',sans-serif !important; text-transform:none !important; letter-spacing:0 !important;
    }
    .stButton button:hover, .stDownloadButton button:hover, .stFormSubmitButton button:hover,
    [data-testid="stBaseButton-primary"]:hover, [data-testid="stBaseButton-secondary"]:hover,
    button[kind="primary"]:hover, button[kind="secondary"]:hover{
        transform:translateY(-1px);
        box-shadow:0 8px 18px -10px rgba(17,17,17,.30) !important; filter:brightness(1.02);
    }
    .stButton button p, .stDownloadButton button p, .stFormSubmitButton button p,
    button[kind="primary"] p, button[kind="secondary"] p{ color:var(--on-signal) !important; }

    /* Inputs y selects: fondo blanco, borde línea, foco tinta con anillo neón sutil */
    .stTextInput input, .stNumberInput input, [data-baseweb="textarea"] textarea{
        background:var(--card) !important; border:1px solid var(--brd2) !important;
        border-radius:10px !important; color:var(--txt) !important;
    }
    .stTextInput input:focus, .stNumberInput input:focus{
        border-color:var(--txt) !important;
        box-shadow:0 0 0 3px rgba(215,255,58,.55) !important;
    }
    input::placeholder{ color:var(--ter) !important; }
    [data-baseweb="select"]>div{ background:var(--card) !important;
        border:1px solid var(--brd2) !important; border-radius:10px !important; color:var(--txt) !important; }
    [data-baseweb="popover"] li:hover, [role="option"]:hover{ background:rgba(128,128,128,.16) !important; }

    /* Cards / contenedores / expanders: superficie blanca, borde línea, bien redondeado */
    [data-testid="stExpander"], div[data-testid="stVerticalBlockBorderWrapper"]{
        background:var(--card) !important; backdrop-filter:none;
        border:1px solid var(--card-brd) !important; border-radius:16px;
        box-shadow:none; transition:border-color .2s ease;
    }
    [data-testid="stExpander"]:hover, div[data-testid="stVerticalBlockBorderWrapper"]:hover{
        border-color:var(--txt) !important;
    }

    /* Controles segmentados (Ver por / Estado): SIN recuadro, activo tinta + neón.
       OJO 1.57: NO usa data-variant/data-selected. La opción NO seleccionada es
       kind="segmented_control" (venía con fondo Y texto CLAROS del tema base = invisible)
       y la seleccionada es kind="segmented_controlActive". Se targetean ambos (más los
       data-variant como respaldo). */
    [data-testid="stButtonGroup"]{ background:transparent !important;
        border:none !important; border-radius:0 !important; padding:0 !important; }
    button[kind="segmented_control"], button[data-variant="segmented_control"]{ color:var(--sub) !important;
        background:transparent !important; background-color:transparent !important;
        border:1px solid transparent !important; border-radius:9999px !important;
        font-family:'Archivo',sans-serif; text-transform:uppercase; letter-spacing:.06em; font-size:12px; }
    button[kind="segmented_control"] *{ color:var(--sub) !important; -webkit-text-fill-color:var(--sub) !important; }
    button[kind="segmented_control"]:hover, button[data-variant="segmented_control"]:hover{
        color:var(--txt) !important; background-color:rgba(255,255,255,.06) !important; }
    button[kind="segmented_control"]:hover *{ color:var(--txt) !important; -webkit-text-fill-color:var(--txt) !important; }
    button[kind="segmented_controlActive"], button[data-variant="segmented_control"][data-selected="true"]{
        background:var(--signal) !important; background-color:var(--signal) !important; border:1px solid var(--signal) !important;
        color:var(--on-signal) !important; font-weight:700 !important; border-radius:9999px !important;
        font-family:'Archivo',sans-serif; text-transform:uppercase; letter-spacing:.06em; font-size:12px; }
    /* El texto interno (Streamlit lo pinta con el primaryColor lima -> ilegible sobre
       la píldora lima). Lo forzamos a negro. */
    button[kind="segmented_controlActive"] *,
    button[data-variant="segmented_control"][data-selected="true"] *{
        color:var(--on-signal) !important; -webkit-text-fill-color:var(--on-signal) !important; }

    /* KPI cards: acento superior neón (clase .tcard de _render_totales) */
    .tcard{ position:relative; overflow:hidden; transition:border-color .2s ease, box-shadow .2s ease; }
    .tcard::before{ content:""; position:absolute; top:0; left:0; right:0; height:3px;
        background:var(--acc, var(--signal)); }
    .tcard:hover{ border-color:var(--txt) !important; box-shadow:0 12px 26px -14px rgba(17,17,17,.22); }

    /* Botones de acción de la tabla (Info/Editar presupuesto): blancos, cuadrados
       redondeados, NO píldora neón. Se identifican por un ANCLA (.iconbtn-anchor)
       que se emite justo antes de cada botón -> selector de hermano, 100% fiable. */
    [data-testid="stElementContainer"]:has(.iconbtn-anchor) + [data-testid="stElementContainer"] button,
    [data-testid="stPopoverButton"]{
        background:var(--card) !important; background-color:var(--card) !important;
        border:1px solid var(--brd2) !important; border-radius:9px !important;
        color:var(--txt) !important; min-height:0 !important;
        padding:6px 8px !important; transition:all .15s ease;
    }
    [data-testid="stElementContainer"]:has(.iconbtn-anchor) + [data-testid="stElementContainer"] button:hover,
    [data-testid="stPopoverButton"]:hover{
        background:var(--signal) !important; background-color:var(--signal) !important; border-color:var(--on-signal) !important;
    }
    [data-testid="stElementContainer"]:has(.iconbtn-anchor) + [data-testid="stElementContainer"] button [data-testid="stIconMaterial"]{
        color:var(--txt) !important;
    }
    /* Al hover el fondo de estos botones pasa a lima -> el icono vuelve a tinta oscura. */
    [data-testid="stElementContainer"]:has(.iconbtn-anchor) + [data-testid="stElementContainer"] button:hover [data-testid="stIconMaterial"]{
        color:var(--on-signal) !important;
    }
    /* El popover de "Rango de fechas": dropdown claro y visible (con su "📅 Hoy"). */
    [data-testid="stElementContainer"]:has(.rango-anchor) ~ * [data-testid="stPopoverButton"]{
        padding:9px 12px !important; min-height:38px !important; width:100% !important;
        justify-content:space-between !important; font-size:14px !important;
        background:var(--card) !important; border:1px solid var(--brd2) !important;
        color:var(--txt) !important; border-radius:10px !important;
    }
    [data-testid="stElementContainer"]:has(.rango-anchor) ~ * [data-testid="stPopoverButton"]:hover{
        border-color:var(--txt) !important;
    }
    /* Toggle On/Off: OFF gris claro, ON neón lima (mismo verde de los botones);
       perilla oscura para que se vea sobre el neón. */
    [data-testid="stCheckbox"] label > div:first-of-type:not(:has(p)){
        background:#C7C2B8 !important; transition:background .2s ease, box-shadow .2s ease;
    }
    [data-testid="stCheckbox"] label:has(input:checked) > div:first-of-type{
        background:var(--signal) !important; border:none !important; box-shadow:none !important;
    }
    [data-testid="stCheckbox"] label:has(input:checked) > div:first-of-type > div{
        background:var(--on-signal) !important;
    }

    /* Tabs (Configuración): dos niveles.
       Nivel 1 (grupos) = segmentos dentro de una banda; nivel 2 (dentro de un grupo) =
       texto con subrayado. Así se ve a simple vista qué pestañas son "hermanas". */
    .stTabs [data-baseweb="tab-list"]{ gap:6px; flex-wrap:wrap; padding:5px;
        background:var(--surf2); border:1px solid var(--card-brd); border-radius:14px; }
    .stTabs [data-baseweb="tab"]{ border-radius:10px; color:var(--sub); padding:9px 16px;
        margin:0 !important; background:transparent; }
    .stTabs [data-baseweb="tab"] p{ font-size:14px !important; font-weight:500; }
    .stTabs [data-baseweb="tab"]:hover{ color:var(--txt); background:rgba(128,128,128,.10); }
    .stTabs [aria-selected="true"]{ color:var(--txt) !important; background:var(--card) !important;
        box-shadow:0 0 0 1px var(--brd2), 0 1px 2px rgba(0,0,0,.18); }
    .stTabs [aria-selected="true"] p{ font-weight:600 !important; }
    .stTabs [data-baseweb="tab-highlight"], .stTabs [data-baseweb="tab-border"]{ display:none !important; }
    .stTabs [data-baseweb="tab-panel"]{ padding-top:18px; }
    /* Nivel 2 */
    .stTabs .stTabs [data-baseweb="tab-list"]{ gap:22px; padding:0; background:transparent;
        border:none; border-bottom:1px solid var(--card-brd); border-radius:0; }
    .stTabs .stTabs [data-baseweb="tab"]{ padding:10px 2px 12px; border-radius:0; background:transparent !important;
        box-shadow:none !important; position:relative; }
    .stTabs .stTabs [data-baseweb="tab"] p{ font-size:14px !important; }
    .stTabs .stTabs [data-baseweb="tab"]:hover{ background:transparent; }
    .stTabs .stTabs [aria-selected="true"]::after{ content:""; position:absolute; left:0; right:0; bottom:-1px;
        height:2px; background:var(--txt); }
    .stTabs .stTabs [data-baseweb="tab-panel"]{ padding-top:16px; }
    @media (max-width:768px){
        .stTabs [data-baseweb="tab"]{ padding:8px 12px; }
        .stTabs .stTabs [data-baseweb="tab-list"]{ gap:16px; }
    }

    [data-testid="stAlert"]{ border-radius:14px; }
    [data-testid="stMetricValue"]{ font-family:'Archivo',sans-serif; color:var(--txt); }
    [data-testid="stMetricLabel"]{ font-family:'Archivo',sans-serif; text-transform:uppercase;
        letter-spacing:.08em; color:var(--sub); }
    /* Pestañas grandes arriba (DASHBOARD | GRÁFICOS) con tipografía de título Anton.
       La activa es un <div>; las inactivas son <button> estilizados como título gris. */
    .toptab.active{ font-family:'Archivo',sans-serif; text-transform:uppercase; letter-spacing:-.02em;
        font-size:clamp(30px,4.2vw,56px); line-height:.92; color:var(--txt); }
    /* Streamlit 1.57 envuelve st.columns en stLayoutWrapper (antes stHorizontalBlock
       directo). Targeteamos AMBOS para que el toptab GRÁFICOS no caiga al estilo de
       píldora lima global. */
    [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stHorizontalBlock"] button,
    [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stLayoutWrapper"] button{
        background:transparent !important; background-color:transparent !important;
        border:none !important; box-shadow:none !important; padding:0 !important;
        justify-content:flex-start !important; transform:none !important; min-height:0 !important; }
    [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stHorizontalBlock"] button p,
    [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stLayoutWrapper"] button p{
        font-family:'Archivo',sans-serif !important; text-transform:uppercase; letter-spacing:-.02em;
        font-size:clamp(30px,4.2vw,56px) !important; line-height:.92 !important; font-weight:400 !important;
        color:var(--sub) !important; }
    [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stHorizontalBlock"] button:hover p,
    [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stLayoutWrapper"] button:hover p{
        color:var(--txt) !important; }
    hr{ border-color:var(--card-brd) !important; }

    /* ===================================================================== *
     *  PORTALES de Streamlit (diálogos, popovers, calendario, tooltips,     *
     *  menús, toasts). Se montan a nivel <body>, FUERA de .stApp, así que    *
     *  .stApp{background:var(--bg)} NO los alcanza y reciben la superficie   *
     *  CLARA del tema base (config.toml base=light). Encima, el texto        *
     *  hereda var(--txt) del tema activo (claro en oscuro) -> ilegible.      *
     *  Solución: forzar la superficie de cada portal a var(--card)/surf2.    *
     *  Así en oscuro el texto claro queda legible, y en claro var(--card)=   *
     *  #FFFFFF con texto var(--on-signal) sigue correcto.                            */

    /* Diálogos: Info / Presupuesto / Duplicar (@st.dialog) */
    [data-testid="stDialog"] div[role="dialog"]{
        background:var(--card) !important; color:var(--txt) !important;
        border:1px solid var(--card-brd) !important; }
    [data-testid="stDialog"] div[role="dialog"] h1,
    [data-testid="stDialog"] div[role="dialog"] h2,
    [data-testid="stDialog"] div[role="dialog"] h3,
    [data-testid="stDialog"] div[role="dialog"] h4,
    [data-testid="stDialog"] div[role="dialog"] p,
    [data-testid="stDialog"] div[role="dialog"] label,
    [data-testid="stDialog"] div[role="dialog"] li,
    [data-testid="stDialog"] div[role="dialog"] [data-testid="stMarkdownContainer"]{ color:var(--txt) !important; }
    [data-testid="stDialog"] [aria-label="Close"] svg,
    [data-testid="stDialog"] button[kind="header"] svg{ color:var(--txt) !important; fill:var(--txt) !important; }

    /* st.table dentro del diálogo Info (métricas del rango) */
    [data-testid="stTable"] table, [data-testid="stTable"] th, [data-testid="stTable"] td{
        background:var(--card) !important; color:var(--txt) !important;
        border-color:var(--card-brd) !important; }

    /* Tooltips de ayuda (help= de botones/columnas) */
    [data-baseweb="tooltip"]{
        background:var(--surf2) !important; color:var(--txt) !important;
        border:1px solid var(--card-brd) !important; border-radius:10px !important; }
    [data-testid="stTooltipContent"]{ background:var(--surf2) !important; border-radius:10px !important; }
    [data-testid="stTooltipContent"], [data-testid="stTooltipContent"] *{ color:var(--txt) !important; }

    /* Contenido de popovers (Rango de fechas y cualquier st.popover) */
    [data-testid="stPopoverBody"]{
        background:var(--card) !important; color:var(--txt) !important;
        border:1px solid var(--card-brd) !important; }
    [data-testid="stPopoverBody"] p, [data-testid="stPopoverBody"] label,
    [data-testid="stPopoverBody"] li, [data-testid="stPopoverBody"] span{ color:var(--txt) !important; }

    /* Calendario de st.date_input (BaseWeb). OJO: en Streamlit 1.57 el
       [data-baseweb="calendar-header"] NO existe, y el header (mes/año), la fila de días,
       las celdas de relleno y el label "Choose a date range" vienen con fondo/tinta CLAROS
       del tema base — con clases emotion inestables. En vez de perseguirlas: oscurecemos el
       contenedor y ponemos TODO lo interno transparente (que se vea el oscuro), incluido el
       ::after de las celdas (que salía BLANCO en las celdas vacías/de rango). El día
       seleccionado conserva su aro lima (viene del ::after border del propio BaseWeb). */
    [data-baseweb="calendar"], [data-baseweb="datepicker"]{
        background:var(--card) !important; color:var(--txt) !important;
        border:1px solid var(--card-brd) !important; border-radius:12px !important; }
    [data-baseweb="calendar"] *{ background-color:transparent !important; color:var(--txt) !important; }
    [data-baseweb="calendar"] [role="gridcell"]::after{ background-color:transparent !important; }
    [data-baseweb="calendar"] [role="gridcell"] > div:hover{ background-color:rgba(128,128,128,.18) !important; }
    [data-baseweb="calendar"] [aria-selected="true"] > div{ background-color:var(--signal) !important; color:var(--on-signal) !important; }

    /* Menú desplegable de selectbox/multiselect. En Streamlit 1.57 la lista es
       ul[data-testid="stSelectboxVirtualDropdown"] dentro de un [data-baseweb="popover"]
       de fondo BLANCO (no usa [data-baseweb="menu"] ni [role="listbox"]). Oscurecemos el
       popover, sus divs contenedores y la lista virtual; las opciones (li) quedan con
       texto claro sobre fondo oscuro. */
    [data-baseweb="popover"],
    [data-baseweb="popover"] > div,
    [data-baseweb="popover"] [data-testid="stSelectboxVirtualDropdown"],
    [data-baseweb="menu"], [data-baseweb="popover"] ul[role="listbox"]{
        background:var(--card) !important; border-color:var(--card-brd) !important; }
    [data-testid="stSelectboxVirtualDropdown"] li,
    [data-baseweb="popover"] li[role="option"],
    [data-baseweb="menu"] li, [role="option"]{ color:var(--txt) !important; background:transparent !important; }
    [data-testid="stSelectboxVirtualDropdown"] li:hover,
    [data-baseweb="popover"] li[role="option"]:hover,
    [data-baseweb="popover"] li[aria-selected="true"],
    [role="option"][aria-selected="true"]{ background:rgba(128,128,128,.16) !important; color:var(--txt) !important; }

    /* Steppers de number_input (+ / -) */
    [data-testid="stNumberInputStepUp"], [data-testid="stNumberInputStepDown"]{
        background:var(--surf2) !important; color:var(--sub) !important; border-color:var(--brd2) !important; }
    [data-testid="stNumberInputStepUp"]:hover, [data-testid="stNumberInputStepDown"]:hover{
        background:rgba(128,128,128,.18) !important; color:var(--txt) !important; }

    /* Avisos st.toast */
    [data-testid="stToast"]{ background:var(--card) !important; color:var(--txt) !important;
        border:1px solid var(--card-brd) !important; }
    [data-testid="stToast"] *{ color:var(--txt) !important; }

    /* Chips de multiselect (BaseWeb tag): lima de marca con tinta */
    [data-baseweb="tag"]{ background:var(--signal) !important; }
    [data-baseweb="tag"] span, [data-baseweb="tag"] svg{ color:var(--on-signal) !important; fill:var(--on-signal) !important; }
    </style>
    """, unsafe_allow_html=True)

    # Fondo definitivo con pseudo-elementos FIJOS de .stApp (siempre visibles detrás
    # del contenido): ::before = verde muy difuminado; ::after = ONDAS SVG arriba.
    st.markdown(
        "<style>"
        ".stApp::before{content:'';position:fixed;inset:0;z-index:0;pointer-events:none;"
        "background:"
        "radial-gradient(60% 55% at 14% 8%, var(--glow1) 0%, transparent 62%),"
        "radial-gradient(55% 50% at 88% 20%, var(--glow2) 0%, transparent 62%),"
        "radial-gradient(60% 55% at 80% 96%, var(--glow3) 0%, transparent 66%);}"
        "</style>",
        unsafe_allow_html=True)


# --------------------------------------------------------------------------- #
#  Página: Configuración (Excel + Cuentas + Conexiones + Supabase)
# --------------------------------------------------------------------------- #
def _panel_gsheets():
    st.subheader("Google Sheets")
    st.caption("Lee TODAS las pestañas de un Google Sheets. Comparte el Sheet como "
               "**'Cualquiera con el enlace: Lector'** y pega la URL. Detecta la columna del "
               "ID del anuncio, valor, fecha y país aunque se llamen distinto.")
    url = st.text_input("URL del Google Sheets", value=gs.get_url(),
                        placeholder="https://docs.google.com/spreadsheets/d/...")
    c1, c2, c3 = st.columns(3)
    if c1.button("Guardar URL", use_container_width=True):
        gs.set_url(url)
        st.success("URL guardada.")
    if c2.button("Probar y ver pestañas", use_container_width=True):
        gs.set_url(url)
        r = gs.probar()
        if r["ok"]:
            st.success(f"Conectado. {len(r['hojas'])} pestaña(s):")
            ejemplos_ad = [a["ad_id"] for a in db.obtener_anuncios()][:3]
            for h in r["hojas"]:
                det = h["detectado"]
                sin = "" if det["id"] else "  ← NO detecté columna de ID"
                st.caption(f"• **{h['nombre']}** ({h['filas']} filas) — ID: {det['id'] or '—'} "
                           f"· valor: {det['valor'] or '—'} · fecha: {det['hora'] or '—'} "
                           f"· país: {det['pais'] or '—'}{sin}")
                if h.get("muestra_id"):
                    st.caption(f"   ▸ Ejemplo de ID en tu Sheet: `{h['muestra_id']}`")
            if ejemplos_ad:
                st.info("Compara: un **ad_id real** de tus anuncios se ve así: "
                        + ", ".join(f"`{x}`" for x in ejemplos_ad) +
                        ". El valor de tu columna debe ser **igual a estos** (el ID del "
                        "ANUNCIO). Si tu 'post id' es distinto, es el ID del post/creativo y "
                        "no va a coincidir.")
            else:
                st.info("Aún no hay anuncios cargados para comparar. Pulsa **Recargar** primero.")
        else:
            st.error(r["error"])
    if c3.button("Sincronizar ahora", type="primary", use_container_width=True):
        gs.set_url(url)
        r = gs.sincronizar()
        if r["ok"]:
            msg = f"{r['insertadas']} venta(s) importada(s) de Google Sheets."
            if r["sin_periodo"]:
                msg += f" ({r['sin_periodo']} sin período/anuncio a esa hora)."
            st.success(msg)
            for d in r.get("detalle", []):
                st.caption(f"• **{d['hoja']}**: {d['motivo']}")
        else:
            st.error(r["error"])

    st.divider()
    st.markdown("**🚫 Excluir pestañas (que NO son de ventas)**")
    st.caption("El Sheet se sigue sincronizando solo cada pocos minutos, pero las pestañas "
               "que marques aquí **NO se importan** (p. ej. *Data_Unificada*, *Anuncios*, "
               "resúmenes). Data_Unificada, Anuncios y RETIROS ya se excluyen de fábrica.")
    if st.button("Ver pestañas del Sheet para excluir"):
        gs.set_url(url)
        r = gs.probar()
        if r["ok"]:
            st.session_state["_gs_hojas"] = [h["nombre"] for h in r["hojas"]]
        else:
            st.error(r["error"])
    nombres = st.session_state.get("_gs_hojas", [])
    if nombres:
        actuales = [n for n in nombres if watcher._hoja_ignorada(n)]
        excluir = st.multiselect("Pestañas a EXCLUIR (no se importan)", nombres,
                                 default=actuales, key="_gs_excl")
        incluir = [n for n in nombres if n not in excluir]
        st.caption(f"Se importarán **{len(incluir)}** pestaña(s): "
                   + (", ".join(incluir) if incluir else "ninguna"))
        if st.button("Guardar exclusiones del Sheet", type="primary"):
            # Conserva exclusiones de otras fuentes (Excel) que no están en este Sheet.
            previas = [x.strip() for x in (db.get_config("hojas_ignorar", "") or "").split(",")
                       if x.strip()]
            otras = [p for p in previas if p not in nombres]
            db.set_config("hojas_ignorar", ",".join(otras + excluir))
            st.success(f"Guardado. Se excluirán {len(excluir)} pestaña(s) en cada "
                       "sincronización automática.")

    with st.expander("Columnas (opcional — si el auto-detector se equivoca)"):
        st.caption("Deja en blanco para detección automática. Si el valor sale en 0 o toma la "
                   "columna equivocada, escribe aquí el nombre EXACTO de la columna de tu Sheet.")
        ov = gs.get_overrides()
        o1, o2 = st.columns(2)
        ov_id = o1.text_input("Columna del ID del anuncio", value=ov["id"], key="gs_ov_id")
        ov_val = o2.text_input("Columna del valor/ingreso", value=ov["valor"], key="gs_ov_val")
        o3, o4 = st.columns(2)
        ov_hora = o3.text_input("Columna de fecha/hora", value=ov["hora"], key="gs_ov_hora")
        ov_pais = o4.text_input("Columna de país", value=ov["pais"], key="gs_ov_pais")
        st.caption("**Antiduplicados:** DÉJALO EN BLANCO y la app usará una **huella por "
                   "contenido** (anuncio + valor + fecha + país) con contador de repetidos. "
                   "No necesitas ningún ID único: aguanta que tu software agregue filas al final, "
                   "que reordenes y hasta ventas idénticas. Solo escribe una columna aquí si de "
                   "verdad tienes un ID único por venta y prefieres usarlo.")
        ov_dedup = st.text_input("Columna de ID único (dedup) — opcional, mejor en blanco",
                                 value=gs.get_dedup(), key="gs_dedup")
        ig_cero = st.checkbox("Ignorar ventas con valor 0", value=gs.get_ignora_cero(),
                              key="gs_ig_cero")
        if st.button("Guardar columnas manuales"):
            gs.set_overrides(ov_id, ov_val, ov_hora, ov_pais)
            gs.set_dedup(ov_dedup)
            gs.set_ignora_cero(ig_cero)
            st.success("Guardado. Usa 'Borrar e importar de nuevo' para aplicar limpio.")
        st.divider()
        st.caption("Si ya tienes duplicados, borra las ventas de Google Sheets y vuelve a "
                   "importarlas limpio con la configuración actual:")
        if st.button("Borrar ventas de Google Sheets y re-importar", type="primary"):
            n = db.borrar_ventas(gs.HOJA)
            r = gs.sincronizar()
            if r["ok"]:
                st.success(f"Borradas {n}. Re-importadas {r['insertadas']} venta(s) limpias.")
            else:
                st.error(r["error"])

    # Reconciliación: cuadra con tu Sheet
    with st.expander("Reconciliación (cuadrar con tu Sheet)"):
        res = db.resumen_ventas_fuente(gs.HOJA)
        hoy = db.a_texto(db.ahora())[:10]
        hoy_row = next((d for d in res["por_dia"] if d["dia"] == hoy), None)
        cc1, cc2, cc3 = st.columns(3)
        cc1.metric("Ventas importadas (total)", f"{res['num']:,}".replace(",", "."))
        cc2.metric("Ingreso total importado", _num(res["ingreso"]))
        cc3.metric(f"Ventas de HOY ({hoy})", hoy_row["num"] if hoy_row else 0)
        if not hoy_row:
            st.warning("No hay ventas de hoy importadas. Causas comunes: (1) Google todavía "
                       "servía una copia en caché — vuelve a **Sincronizar**; (2) las filas de "
                       "hoy en tu Sheet aún no tienen **valor** o **ID del anuncio**; (3) la "
                       "columna de **fecha** de esas filas está vacía o en otro formato.")
        st.caption("Ingreso en la MONEDA de tu Sheet (sin convertir), para comparar directo con tu cálculo.")
        if res["por_dia"]:
            st.markdown("**Por día (últimos 14):**")
            st.dataframe(pd.DataFrame([{"Día": d["dia"], "Ventas": d["num"],
                                        "Ingreso": round(d["ingreso"], 2)} for d in res["por_dia"]]),
                         use_container_width=True, hide_index=True)

    # Diagnóstico: ¿las ventas importadas coinciden con tus anuncios?
    with st.expander("Diagnóstico de ventas importadas (por qué no aparecen)"):
        ventas = [v for v in db.obtener_ventas() if v.get("hoja_origen") == gs.HOJA][:20]
        total_gs = len([v for v in db.obtener_ventas() if v.get("hoja_origen") == gs.HOJA])
        st.caption(f"Ventas importadas de Google Sheets en la base: **{total_gs}**")
        if not ventas:
            st.info("No hay ventas importadas de Google Sheets todavía. Pulsa **Sincronizar "
                    "ahora**. Si sigue en 0, revisa que el Sheet esté compartido como "
                    "'Cualquiera con el enlace: Lector' y que haya una columna con el ID del anuncio.")
        else:
            ids_anuncios = {a["ad_id"] for a in db.obtener_anuncios()}
            filas = [{"ad_id": v["ad_id"],
                      "coincide con anuncio": "Sí" if str(v["ad_id"]) in ids_anuncios else "NO",
                      "valor": v["valor_venta"], "hora": v["hora_venta"],
                      "período": v.get("periodo_id") or "—"} for v in ventas]
            st.dataframe(pd.DataFrame(filas), use_container_width=True, hide_index=True)
            n_no = sum(1 for f in filas if f["coincide con anuncio"] == "NO")
            if n_no:
                st.warning(f"{n_no} de las últimas {len(filas)} ventas tienen un **ID que NO "
                           "coincide** con ningún anuncio cargado. Por eso no aparecen en la tabla. "
                           "Revisa que la columna del Sheet tenga el **ID del anuncio (ad_id)** de "
                           "Facebook, no el ID de campaña/conjunto ni otro código. Y pulsa "
                           "**Recargar** para traer los anuncios primero.")


def _panel_limpieza_ventas():
    st.subheader("🧹 Limpieza de ventas")
    st.caption("Herramientas para arreglar descuadres: duplicados (misma venta en dos "
               "fuentes), ventas sin ad_id, o un reset total para reconstruir desde cero.")
    d1, d2 = st.columns(2)
    if d1.button("① Quitar duplicados EXACTOS", use_container_width=True,
                 type="primary", help="Deja una sola de cada venta idéntica (mismo ad_id, "
                 "valor, hora, producto y país)."):
        borradas = db.deduplicar_ventas_todas()
        st.success(f"Listo: {borradas} venta(s) duplicada(s) eliminada(s).")
    if d2.button("② Quitar duplicados ENTRE FUENTES", use_container_width=True, type="primary",
                 help="Si la MISMA venta está en dos fuentes (ej. Excel + Sheet), deja una. "
                      "Colapsa por ad_id + valor + hora. Úsalo si ves ~el doble de ventas."):
        borradas = db.deduplicar_ventas_entre_fuentes()
        st.success(f"Listo: {borradas} venta(s) duplicada(s) entre fuentes eliminada(s).")
    d3, _ = st.columns(2)
    if d3.button("③ Borrar ventas SIN ad_id", use_container_width=True,
                 help="Quita las ventas con ID de anuncio vacío (las que inflan 'sin ad id')."):
        borradas = db.borrar_ventas_sin_adid()
        st.success(f"Listo: {borradas} venta(s) sin ad_id eliminada(s).")
    st.caption("¿Sigue descuadrado? Reset total y vuelve a sincronizar tu Google Sheet:")
    if st.button("④ Borrar TODAS las ventas (reset)", use_container_width=True,
                 help="Borra TODO el historial de ventas. Luego sincroniza el Google Sheet "
                      "para reconstruirlo limpio."):
        if st.session_state.get("_confirm_reset_ventas"):
            borradas = db.borrar_todas_ventas()
            st.session_state["_confirm_reset_ventas"] = False
            st.warning(f"Borradas TODAS las ventas ({borradas}). Ve a **Google Sheets → "
                       "Sincronizar ahora** para reconstruir.")
        else:
            st.session_state["_confirm_reset_ventas"] = True
            st.error("⚠️ Esto borra TODO el historial de ventas. Pulsa otra vez para confirmar.")


def _panel_supabase():
    st.subheader("Supabase (tus ventas)")
    st.caption("Fuente alternativa: una tabla de Supabase con tus ventas. Se une con "
               "Google Sheets en la misma tabla de ventas. Las credenciales van en "
               "variables de entorno (SUPABASE_URL / SUPABASE_KEY).")
    if not config.supabase_configurado():
        st.warning("Faltan **SUPABASE_URL** y **SUPABASE_KEY** en las variables de entorno "
                   "de EasyPanel. Agrégalas y redespliega.")
    else:
        st.success("Credenciales de Supabase detectadas ")

    m = supa.get_mapeo()
    with st.form("form_supabase"):
        tabla = st.text_input("Nombre de la tabla", value=m[supa.K_TABLA])
        c1, c2, c3 = st.columns(3)
        col_ad = c1.text_input("Columna ID del anuncio", value=m[supa.K_ADID])
        col_val = c2.text_input("Columna valor de venta", value=m[supa.K_VALOR])
        col_hora = c3.text_input("Columna fecha/hora", value=m[supa.K_HORA])
        c4, c5, c6 = st.columns(3)
        col_prod = c4.text_input("Columna producto (opcional)", value=m[supa.K_PRODUCTO])
        col_id = c5.text_input("Columna id único (dedup)", value=m[supa.K_ID])
        col_pais = c6.text_input("Columna país (opcional)", value=m.get(supa.K_PAIS, ""),
                                 help="Para ver la facturación por país. La moneda de "
                                      "cada venta se deriva del país (Perú→PEN, Chile→CLP, "
                                      "Venezuela→VES, Ecuador→USD, Colombia→COP…).")
        col_moneda = st.text_input(
            "Columna moneda (opcional)", value=m.get(supa.K_MONEDA, ""),
            help="Solo si tu tabla tiene una columna con el código de moneda (PEN, COP, "
                 "VES…). Si se llena, tiene prioridad sobre el país. Si la dejas vacía, la "
                 "moneda se deriva del país de cada venta.")
        gcol1, gcol2 = st.columns(2)
        probar = gcol1.form_submit_button("Probar y ver columnas")
        guardar = gcol2.form_submit_button("Guardar mapeo", type="primary")

    if guardar:
        supa.guardar_mapeo(tabla, col_ad, col_val, col_hora, col_prod, col_id, col_pais, col_moneda)
        st.success("Mapeo guardado.")
    if probar:
        supa.guardar_mapeo(tabla, col_ad, col_val, col_hora, col_prod, col_id, col_pais, col_moneda)
        r = supa.probar_conexion()
        if r["ok"]:
            if r.get("vacia"):
                st.warning("Conectado ✅, pero la tabla **devolvió 0 filas**. Causas más comunes:\n\n"
                           "1. **RLS (Row Level Security):** la key `anon` no tiene permiso de "
                           "lectura. → Usa la key **`service_role`** en `SUPABASE_KEY` (Supabase → "
                           "Settings → API), o crea una política de lectura.\n"
                           "2. **Nombre de tabla incorrecto** (revisa mayúsculas/espacios).\n"
                           "3. La **tabla está vacía** (no tiene registros aún).")
                if r["columnas"]:
                    st.caption("Columnas del esquema: " + ", ".join(f"`{c}`" for c in r["columnas"]))
                else:
                    st.caption("No pude leer ni el esquema (probable RLS bloqueando también el "
                               "esquema con la key `anon`). Usa `service_role`.")
            else:
                st.success(f"Conectado. Columnas de tu tabla: {', '.join(r['columnas'])}")
                if r["muestra"]:
                    st.dataframe(pd.DataFrame(r["muestra"]), use_container_width=True, hide_index=True)
        else:
            st.error(f"{r['error']}")

    if st.button("Sincronizar ventas de Supabase ahora", type="primary"):
        r = supa.sincronizar()
        if r["ok"]:
            st.success(f"{r['insertadas']} venta(s) importada(s) de Supabase.")
            # Desglose: por qué se saltaron filas (para entender el '3 de 6').
            st.caption(
                f"📋 Leídas: **{r.get('leidas', 0)}** · "
                f"Importadas: **{r['insertadas']}** · "
                f"Ya existían / id repetido: **{r.get('ya_existian', 0)}** · "
                f"Sin valor legible: **{r.get('sin_valor', 0)}** · "
                f"Sin período: {r.get('sin_periodo', 0)}")
            if r.get("ya_existian"):
                st.info("**Ya existían / id repetido:** son ventas cuyo *id único* ya estaba "
                        "importado, o que **comparten el mismo id** en tu tabla. Revisa que la "
                        "**'Columna id único (dedup)'** apunte a una columna REALMENTE única (la "
                        "clave primaria). Si varias ventas tienen el mismo id, solo entra una.")
            if r.get("sin_valor"):
                st.info("**Sin valor legible:** el valor de la venta viene vacío o con un formato "
                        "que no se pudo leer. Revisa la **'Columna valor de venta'**.")
        else:
            st.error(f"{r['error']}")

    st.divider()
    st.caption("Usa esto para borrar las ventas ya importadas de Supabase y volver a traerlas. "
               "Corrige la **fecha** (zona horaria) y ahora también guarda la **moneda de cada "
               "venta** según su país (Perú→PEN, Chile→CLP, Venezuela→VES, Ecuador→USD, "
               "Colombia→COP…), para convertir cada una a USD con su tasa correcta. "
               "**Hazlo una vez** después de esta actualización para que las ventas viejas "
               "tomen su moneda.")
    if st.button("🔁 Borrar ventas de Supabase y re-importar (corrige fechas y moneda)"):
        n = db.borrar_ventas(supa.HOJA)
        with st.spinner("Re-importando desde Supabase..."):
            r2 = supa.sincronizar()
        db.set_config("ventas_cambio", db.a_texto(db.ahora()))
        if r2.get("ok"):
            st.success(f"Borradas {n} · Re-importadas {r2['insertadas']} venta(s) con la "
                       f"fecha corregida (de {r2.get('leidas', 0)} leídas).")
        else:
            st.error(r2.get("error"))


def _panel_business_fuente():
    st.subheader("Business por fuente de ventas")
    st.caption("Cuando una venta trae **ad_id**, se atribuye a su anuncio (y a su Business) "
               "automáticamente. Cuando **NO** trae ad_id, se atribuye al Business de la "
               "**fuente** de donde salió. Aquí dices qué Business corresponde a cada fuente. "
               "Recomendado: que cada Business saque sus ventas de UNA sola fuente.")
    conexiones = db.obtener_conexiones()
    business = sorted({(c.get("alias") or f"Conexión {c['id']}") for c in conexiones})
    business = ["ENV (.env)"] + business
    opciones = [_SIN_BIZ] + business
    # Fuentes conocidas: las que ya existen en la base + las genéricas.
    fuentes = list(dict.fromkeys(
        (db.fuentes_ventas_distintas() or []) + ["GoogleSheets", "Supabase"]))
    fuentes = [f for f in fuentes if f and f != "—"]
    if not fuentes:
        st.info("Aún no hay fuentes de ventas. Sube un Excel o sincroniza un Sheet/Supabase "
                "y vuelve aquí para asignarles su Business.")
        return
    mapa = _business_por_fuente()
    nuevo = {}
    st.markdown("**Asigna cada fuente a uno o VARIOS Business:**")
    for f in fuentes:
        actual = [b for b in mapa.get(f, []) if b in business]
        sel = st.multiselect(f"Fuente: {f}", business, default=actual, key=f"bizf_{f}",
                             placeholder="Elige uno o varios Business")
        if sel:
            nuevo[f] = sel
    if st.button("Guardar asignación", type="primary"):
        _set_business_por_fuente(nuevo)
        st.success("Guardado. Las ventas sin ad_id se atribuirán a los Business de su fuente.")
    st.caption("Con esto, al filtrar por un Business en el Dashboard, sus ventas sin ad_id "
               "(las de su fuente asignada) sí se cuentan; las de otras fuentes no.")


def _panel_ia():
    st.subheader("Asistente de IA")
    st.caption("Elige qué IA conectar. La clave se guarda en este servidor (volumen /data), "
               "no en el repositorio. También puedes usar variables de entorno "
               "(OPENAI_API_KEY / ANTHROPIC_API_KEY).")
    prov_actual = db.get_config(ia.K_PROV, "") or ""
    opciones = {"": "Automático (según la key disponible)",
                "openai": "OpenAI (ChatGPT)", "anthropic": "Anthropic (Claude)"}
    prov = st.selectbox("Proveedor de IA", list(opciones.keys()),
                        index=list(opciones.keys()).index(prov_actual) if prov_actual in opciones else 0,
                        format_func=lambda k: opciones[k])
    key_actual = db.get_config(ia.K_KEY, "") or ""
    nueva_key = st.text_input("API key", type="password",
                              placeholder=("•••• (ya guardada, deja vacío para no cambiarla)"
                                           if key_actual else "sk-..."),
                              help="OpenAI: platform.openai.com/api-keys · "
                                   "Anthropic: console.anthropic.com")
    modelo_def = "gpt-4o-mini" if prov == "openai" else ("claude-opus-5" if prov == "anthropic" else "")
    modelo = st.text_input("Modelo (opcional)", value=db.get_config(ia.K_MODELO, "") or "",
                           placeholder=modelo_def or "gpt-4o-mini / claude-sonnet-5 …",
                           help="OpenAI: gpt-4o-mini (barato), gpt-4o. "
                                "Anthropic: claude-opus-5, claude-sonnet-5, claude-haiku-4-5.")
    if st.button("Guardar configuración de IA", type="primary"):
        db.set_config(ia.K_PROV, prov)
        if nueva_key.strip():
            db.set_config(ia.K_KEY, nueva_key.strip())
        db.set_config(ia.K_MODELO, modelo.strip())
        st.success("Guardado. El asistente aparece en el Dashboard.")
        st.rerun()
    st.divider()
    if ia.disponible():
        st.success(f"IA activa · proveedor: **{ia.proveedor()}** · modelo: `{ia.modelo()}`")
    else:
        st.warning("Aún no hay IA configurada: elige proveedor y pega tu API key arriba.")
    if key_actual and st.button("Borrar API key guardada"):
        db.set_config(ia.K_KEY, "")
        st.rerun()


# Paleta oscura para colorear filas por Business (legible sobre tema oscuro).
_BIZ_COLORS = ["#1e3a5f", "#3b2f5f", "#5f1e3a", "#1e5f4f", "#5f4a1e", "#2f5f1e",
               "#5f1e1e", "#1e2f5f", "#4a1e5f", "#5f5f1e", "#1e5f5f", "#5f2f1e"]


@st.cache_data(ttl=600, show_spinner=False)
def _cuentas_de_conexion(conexion_id, token, app_id, app_secret):
    """Cuentas publicitarias que Facebook dice que tiene un Business (cache 10 min)."""
    return fb.probar_conexion(token, app_id, app_secret)


def _panel_cuentas():
    st.subheader("Cuentas publicitarias detectadas")
    st.caption("Cada Business conectado aparece aquí aunque todavía no hayas cargado sus "
               "anuncios. El color de cada fila indica su **Business**.")
    todos = db.obtener_anuncios(solo_activos=False)
    conexiones = db.obtener_conexiones()
    if not todos and not conexiones:
        st.info("Aún no hay ningún Business conectado. Agrégalo en **Conexiones (tokens)**.")
        return
    if st.button("Actualizar desde Facebook", icon=":material/refresh:", key="cuentas_refresh"):
        _cuentas_de_conexion.clear()

    # Anuncios ya descargados, agrupados por (Business, cuenta).
    cargados = {}
    for a in todos:
        k = (str(a.get("conexion_id") or 0), a.get("cuenta_id") or a.get("cuenta_nombre") or "—")
        d = cargados.setdefault(k, {"nombre": a.get("cuenta_nombre") or "—",
                                    "moneda": a.get("cuenta_moneda") or "—",
                                    "Anuncios": 0, "Activos": 0})
        d["Anuncios"] += 1
        d["Activos"] += 1 if _es_activo(a) else 0

    filas, resumen, vistos = [], [], set()
    for c in conexiones:
        alias = _alias_conexion(c["id"], conexiones)
        if not c.get("activo"):
            resumen.append(("⏸️", alias, "pausado (no se consulta)"))
            continue
        with st.spinner(f"Consultando {alias} en Facebook…"):
            r = _cuentas_de_conexion(c["id"], c.get("token") or "", c.get("app_id"),
                                     c.get("app_secret"))
        if not r.get("ok"):
            resumen.append(("❌", alias, f"Facebook rechazó la conexión: {r.get('error')}"))
            continue
        cuentas = r.get("cuentas") or []
        sin_ads = 0
        for cta in cuentas:
            k = (str(c["id"]), cta["act_id"])
            vistos.add(k)
            d = cargados.get(k, {})
            if not d.get("Anuncios"):
                sin_ads += 1
            filas.append({"Business": alias, "Cuenta": cta.get("name") or cta["act_id"],
                          "Moneda": cta.get("moneda") or d.get("moneda") or "—",
                          "Anuncios": d.get("Anuncios", 0), "Activos": d.get("Activos", 0),
                          "Estado": "Con anuncios" if d.get("Anuncios") else "Sin anuncios cargados"})
        if not cuentas:
            resumen.append(("⚠️", alias, "conectado, pero el token no ve ninguna cuenta "
                                          "publicitaria (asígnale cuentas al usuario del sistema)"))
        elif sin_ads == len(cuentas):
            resumen.append(("🟡", alias, f"conectado · {len(cuentas)} cuenta(s) · aún sin anuncios: "
                                          "pulsa **Recargar** en la barra lateral"))
        else:
            resumen.append(("✅", alias, f"conectado · {len(cuentas)} cuenta(s)"))

    # Cuentas con anuncios descargados que Facebook no listó (ENV, o ya sin acceso).
    for k, d in cargados.items():
        if k in vistos:
            continue
        filas.append({"Business": _alias_conexion(k[0], conexiones), "Cuenta": d["nombre"],
                      "Moneda": d["moneda"], "Anuncios": d["Anuncios"], "Activos": d["Activos"],
                      "Estado": "Con anuncios"})

    for icono, alias, texto in resumen:
        st.markdown(f"{icono} **{_html.escape(alias)}** — {texto}")
    if not filas:
        st.info("Ningún Business devolvió cuentas todavía.")
    else:
        df = pd.DataFrame(filas).sort_values(["Business", "Cuenta"])
        biz = list(dict.fromkeys(df["Business"]))
        cmap = {b: _BIZ_COLORS[i % len(_BIZ_COLORS)] for i, b in enumerate(biz)}

        def _fila_color(row):
            col = cmap.get(row["Business"], "")
            return [f"background-color: {col}; color: #fff"] * len(row)

        st.dataframe(df.style.apply(_fila_color, axis=1),
                     use_container_width=True, hide_index=True)

    # Limpieza de anuncios de conexiones ya eliminadas (los que salían como "Conexión N").
    _cx_ids = {str(c["id"]) for c in conexiones}
    huerf = sum(1 for a in todos if a.get("conexion_id") not in (None, 0, "0")
                and str(a.get("conexion_id")) not in _cx_ids)
    if huerf:
        st.warning(f"Hay **{huerf}** anuncio(s) de una conexión que ya no existe "
                   "(aparecían como «Conexión N»). Puedes borrarlos:")
        if st.button("🧹 Limpiar anuncios de conexiones eliminadas"):
            n = db.borrar_anuncios_huerfanos()
            st.success(f"Listo: {n} anuncio(s) huérfano(s) eliminado(s).")
            st.rerun()


def _panel_moneda():
    st.subheader("Moneda y tipo de cambio")
    st.caption("Todo se muestra en **USD**. El gasto/presupuesto de Facebook vienen en la "
               "moneda de cada cuenta y se convierten con el tipo de cambio del día (automático).")

    monedas = sorted({(a.get("cuenta_moneda") or "—") for a in db.obtener_anuncios()} - {"—"})
    if monedas:
        st.markdown("**Tipo de cambio de hoy (a USD):**")
        for m in monedas:
            info = fx.info_tasa(m)
            st.caption(f"1 {m} = {info['tasa']:.5f} USD  ·  origen: {info['origen']}")
    else:
        st.info("Aún no se detecta la moneda de tus cuentas. Pulsa **Recargar** en la barra "
                "lateral para traerla de Facebook.")

    st.divider()
    st.markdown("**Fuente de las ventas del dashboard**")
    st.caption("De dónde salen Ventas e Ingresos. Elige **UNA sola** para no duplicar si las "
               "mismas ventas están en varias fuentes.")
    actual = db.get_config("fuente_ventas", "todas")
    op = {"excel": "Solo Excel", "gsheets": "Solo Google Sheets", "supabase": "Solo Supabase",
          "todas": "Todas mis fuentes (Excel + Sheets + Supabase)",
          "meta": "Meta (compras del pixel)"}
    sel_o = st.radio("Fuente de ventas", list(op.keys()),
                     index=list(op.keys()).index(actual) if actual in op else 3,
                     format_func=lambda k: op[k], key="sel_fuente")
    if st.button("Guardar fuente de ventas", type="primary"):
        db.set_config("fuente_ventas", sel_o)
        st.success("Guardado.")

    st.divider()
    st.markdown("**Moneda de las ventas (Excel/Supabase)**")
    st.caption("Si tus ventas ya están en USD, elige USD. Si están en la moneda de la cuenta "
               "(ej. MXN), deja 'Automático'.")
    actual = db.get_config("moneda_ventas", "auto")
    opciones = ["auto", "USD", "MXN", "COP", "EUR", "ARS", "BRL", "CLP", "PEN"]
    idx = opciones.index(actual) if actual in opciones else 0
    sel = st.selectbox("Moneda de las ventas", opciones, index=idx,
                       format_func=lambda x: "Automático (moneda de la cuenta)" if x == "auto" else x)
    if st.button("Guardar moneda de ventas", type="primary"):
        db.set_config("moneda_ventas", sel)
        st.success("Guardado.")

    st.divider()
    st.markdown("**Tipo de cambio manual (opcional)**")
    st.caption("Si prefieres fijar tú el tipo de cambio en vez del automático, escríbelo aquí.")
    c1, c2 = st.columns(2)
    m_manual = c1.text_input("Moneda (ej. MXN)", value="MXN")
    t_manual = c2.number_input("1 unidad = X USD", min_value=0.0, value=0.0, step=0.001, format="%.5f")
    cc1, cc2 = st.columns(2)
    if cc1.button("Fijar tipo de cambio manual") and m_manual.strip() and t_manual > 0:
        db.set_config(f"fx_manual_{m_manual.strip().upper()}", str(t_manual))
        st.success(f"Tipo de cambio manual fijado: 1 {m_manual.strip().upper()} = {t_manual:.5f} USD.")
    if cc2.button("Quitar manual (volver a automático)") and m_manual.strip():
        db.set_config(f"fx_manual_{m_manual.strip().upper()}", "")
        st.success("Se quitó el tipo de cambio manual; vuelve al automático.")


def pagina_tutoriales():
    st.title("Tutoriales")
    st.caption("El tutorial está unificado dentro de Datibot, junto con el de toda la plataforma.")
    st.markdown(
        "Para no tener una gu\u00eda en cada lado, el paso a paso de **Reporte de anuncios** "
        "\u2014conectar Facebook (token de Usuario del Sistema), un 2\u00ba Business, Supabase, "
        "y la facturaci\u00f3n por pa\u00eds\u2014 vive ahora en el "
        "**Tutorial de Datibot**, en la secci\u00f3n **\u00abReporte de anuncios\u00bb**."
    )
    st.link_button(
        "\U0001F4D6  Abrir el tutorial completo en Datibot",
        "https://app.datibot.lat/tutorial#reporte",
    )
    st.caption("Se abre en una pesta\u00f1a nueva, con tu misma sesi\u00f3n.")


def _panel_apariencia():
    st.subheader("Apariencia")
    st.caption("Elige la paleta de colores y si la app va en oscuro o en claro. Se guarda en este "
               "servidor y aplica para todos los que entren.")
    pal_actual, modo_actual = _preferencias_ui()
    # Vista previa: una fila por paleta con sus colores en oscuro y en claro.
    filas = []
    for k, p in PALETAS.items():
        def _sw(T):
            return "".join(f'<i style="background:{T[c]}" title="{c}"></i>'
                           for c in ("bg", "card", "txt", "signal", "green", "amber", "red", "blue", "purple", "cyan"))
        marca = " ✓ en uso" if k == pal_actual else ""
        filas.append(
            f'<div class="pal-row{" on" if k == pal_actual else ""}">'
            f'<div class="pal-nm"><b>{p["nombre"]}</b><span>{marca}</span><small>{p["desc"]}</small></div>'
            f'<div class="pal-sw"><em>Oscuro</em>{_sw(p["dark"])}</div>'
            f'<div class="pal-sw"><em>Claro</em>{_sw(p["light"])}</div></div>')
    st.markdown(
        "<style>.pal-row{display:grid;grid-template-columns:1.4fr 1fr 1fr;gap:10px 16px;align-items:center;"
        "padding:10px 12px;border:1px solid var(--card-brd);border-radius:12px;margin-bottom:8px;background:var(--card);}"
        ".pal-row.on{box-shadow:0 0 0 2px var(--signal);}"
        ".pal-nm b{font-size:15px;} .pal-nm span{color:var(--c-green);font-size:12px;margin-left:6px;font-weight:600;}"
        ".pal-nm small{display:block;color:var(--sub);font-size:12px;margin-top:2px;}"
        ".pal-sw{display:flex;align-items:center;gap:4px;flex-wrap:wrap;} .pal-sw em{font-style:normal;font-size:11px;"
        "color:var(--sub);width:46px;} .pal-sw i{width:18px;height:18px;border-radius:5px;border:1px solid rgba(128,128,128,.35);display:inline-block;}"
        "@media (max-width:768px){.pal-row{grid-template-columns:1fr;gap:6px;}}</style>"
        + "".join(filas), unsafe_allow_html=True)

    claves = list(PALETAS)
    c1, c2 = st.columns([1.2, 1])
    pal_sel = c1.radio("Paleta", claves, index=claves.index(pal_actual),
                       format_func=lambda k: PALETAS[k]["nombre"], key="ui_pal_sel", horizontal=True)
    modos = {"auto": "Automático (según Datibot)", "dark": "Oscuro", "light": "Claro"}
    modo_sel = c2.radio("Modo", list(modos), index=list(modos).index(modo_actual),
                        format_func=lambda k: modos[k], key="ui_modo_sel", horizontal=True,
                        help="Automático: usa el tema que manda Datibot por la URL (?theme=light|dark); "
                             "si no viene, oscuro.")
    if st.button("Aplicar apariencia", type="primary", key="ui_aplicar"):
        db.set_config("ui_paleta", pal_sel)
        db.set_config("ui_modo", modo_sel)
        st.success(f"Listo: paleta {PALETAS[pal_sel]['nombre']} en modo {modos[modo_sel].lower()}.")
        time.sleep(0.6)
        st.rerun()


def pagina_configuracion():
    st.title("Configuración")
    st.caption("Organizada por tipo: de dónde entran tus ventas, cómo conectas tus Business "
               "de Facebook, y cómo conectas la IA. Cada grupo tiene sus propias pestañas.")
    grupos = st.tabs(["📥 Fuentes de ventas", "🔗 Conectar Business",
                      "🤖 Inteligencia Artificial", "🎨 Apariencia", "🛠️ Herramientas"])

    # --- Grupo 1: de dónde entran las ventas ---
    with grupos[0]:
        st.caption("Tus ventas pueden venir de varias fuentes a la vez. Aquí las conectas y "
                   "eliges en qué moneda vienen.")
        t = st.tabs(["Google Sheets", "Supabase", "Business por fuente",
                     "Moneda de las ventas"])
        with t[0]:
            _panel_gsheets()
        with t[1]:
            _panel_supabase()
        with t[2]:
            _panel_business_fuente()
        with t[3]:
            _panel_moneda()

    # --- Grupo 2: conectar Facebook / Business ---
    with grupos[1]:
        st.caption("Conecta tus Business Managers (tokens) y revisa las cuentas publicitarias "
                   "que traen.")
        t = st.tabs(["Conexiones (tokens)", "Cuentas"])
        with t[0]:
            seccion_conexiones()
        with t[1]:
            _panel_cuentas()

    # --- Grupo 3: IA ---
    with grupos[2]:
        st.caption("Conecta el asistente de IA (OpenAI o Anthropic) que responde preguntas "
                   "sobre tus anuncios.")
        _panel_ia()

    # --- Grupo 4: apariencia (paleta y modo) ---
    with grupos[3]:
        _panel_apariencia()

    # --- Grupo 5: herramientas / diagnóstico ---
    with grupos[4]:
        t = st.tabs(["Auditoría de ventas", "Limpieza de ventas", "Diagnóstico API"])
        with t[0]:
            _panel_auditoria_ventas()
        with t[1]:
            _panel_limpieza_ventas()
        with t[2]:
            _panel_diagnostico_api()


def _fig_editorial(fig, height=300):
    """Aplica el estilo editorial (fondo transparente, tinta) a una figura Plotly."""
    fig.update_layout(height=height, margin=dict(t=30, b=10, l=10, r=10),
                      legend=dict(orientation="h", y=1.12, font=dict(color=TXT_HEX, size=12)),
                      paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
                      font=dict(color=TXT_HEX, family="Inter"),
                      xaxis=dict(gridcolor=GRID_HEX, tickfont=dict(color=SUB_HEX), zeroline=False),
                      yaxis=dict(gridcolor=GRID_HEX, tickfont=dict(color=SUB_HEX), zeroline=False))
    return fig


def pagina_graficos():
    """Pestaña de gráficos: ventas por hora, rendimiento, ganancia, conversión y embudo."""
    _top_tabs("graficos")
    ahora = db.ahora()
    rlbl = st.segmented_control("Rango", ["7 días", "14 días", "30 días"],
                                default="14 días", key="graf_dias") or "14 días"
    ndias, preset = {"7 días": (7, "last_7d"), "14 días": (14, "last_14d"),
                     "30 días": (30, "last_30d")}[rlbl]
    # Filtro por producto (columna 'producto' de las ventas). Afecta a las cifras de VENTAS;
    # el gasto de Facebook no viene por producto, así que sigue siendo el total.
    _prods = db.productos_distintos()
    prods_sel = st.multiselect("Producto", _prods, key="graf_productos",
                               placeholder=("Todos los productos" if _prods
                                            else "Sin productos aún: llegan con las ventas"),
                               disabled=not _prods) or None
    if prods_sel:
        st.caption("Ventas e ingresos filtrados por producto. El gasto de Facebook es el total "
                   "de todas las campañas (Facebook no lo separa por producto).")
    medianoche = ahora.replace(hour=0, minute=0, second=0, microsecond=0)
    manana = medianoche + timedelta(days=1)
    desde = medianoche - timedelta(days=ndias - 1)   # ndias calendario, incluye hoy

    # Monedas y tasas a USD (gasto por cuenta, ventas por moneda de ventas).
    anuncios = db.obtener_anuncios(solo_activos=False)
    ad_mon = {a["ad_id"]: (a.get("cuenta_moneda") or "USD") for a in anuncios}
    mv = db.get_config("moneda_ventas", "auto")
    if mv == "auto":
        mons = [m for m in ad_mon.values() if m]
        mv = max(set(mons), key=mons.count) if mons else "USD"
    rate_v = fx.tasa_a_usd(mv)

    # ---------- 1) Ventas por hora (hoy) + comparativo con un día anterior ----------
    st.subheader("Ventas por hora — hoy")
    ayer = (medianoche - timedelta(days=1)).date()
    cmp_dia = st.date_input("Comparar hoy con:", value=ayer, max_value=ayer,
                            format="DD/MM/YYYY", key="graf_cmp_dia",
                            help="Elige cualquier día anterior para compararlo con hoy, hora por hora.")
    horas = [f"{h:02d}" for h in range(24)]
    xh = [f"{h}:00" for h in horas]
    vh = db.ventas_por_hora(medianoche, manana, prods_sel)            # hoy
    y_hoy = [vh.get(h, {}).get("num", 0) for h in horas]
    cmp_ini = datetime.combine(cmp_dia, datetime.min.time())
    vh_cmp = db.ventas_por_hora(cmp_ini, cmp_ini + timedelta(days=1), prods_sel)  # día elegido
    y_cmp = [vh_cmp.get(h, {}).get("num", 0) for h in horas]
    f1 = go.Figure()
    f1.add_trace(go.Bar(x=xh, y=y_hoy, name="Hoy", marker_color=C_GREEN,
                        hovertemplate="%{x} · %{y} venta(s)<extra>Hoy</extra>"))
    f1.add_trace(go.Scatter(x=xh, y=y_cmp, name=cmp_dia.strftime("%d/%m"),
                            mode="lines+markers", line=dict(color=C_PURPLE, width=2),
                            hovertemplate="%{x} · %{y} venta(s)<extra>" + cmp_dia.strftime("%d/%m") + "</extra>"))
    tope = max(1, max(y_hoy + y_cmp))
    f1.update_layout(yaxis_title="Ventas",
                     yaxis=dict(range=[0, tope * 1.25], dtick=1 if tope <= 12 else None,
                                rangemode="tozero", zeroline=False),
                     bargap=0.25)
    f1.update_traces(selector=dict(type="bar"), marker_line_width=0, opacity=0.95)
    if sum(y_hoy) == 0:
        st.caption("Todavía no hay ventas registradas hoy: las barras irán apareciendo a medida "
                   "que entren. La línea es el día que elegiste para comparar.")
    st.plotly_chart(_fig_editorial(f1), use_container_width=True, config={"displayModeBar": False})

    # Comparativo "a esta hora": acumulado hasta la hora actual (hoy vs día elegido).
    h_act = ahora.hour
    acum_hoy = sum(y_hoy[:h_act + 1])
    acum_cmp = sum(y_cmp[:h_act + 1])
    dif = acum_hoy - acum_cmp
    ca, cb = st.columns(2)
    ca.metric(f"Hoy a las {h_act:02d}:{ahora.minute:02d}", f"{acum_hoy} ventas",
              delta=f"{dif:+d} vs {cmp_dia.strftime('%d/%m')}")
    cb.metric(f"{cmp_dia.strftime('%d/%m')} a las {h_act:02d}:00 (misma hora)",
              f"{acum_cmp} ventas")
    _th, _tc = sum(y_hoy), sum(y_cmp)
    st.caption(f"Totales del día completo — Hoy: **{_th}** · {cmp_dia.strftime('%d/%m')}: **{_tc}**.")

    # ---------- Series diarias (gasto USD e ingresos USD) ----------
    dias = [(medianoche - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(ndias - 1, -1, -1)]
    gd = _gasto_diario_cache(preset)   # {ad_id: {dia: spend_nat}}; {} si no hay conexión
    _rate_cache = {}

    def _rc(m):
        m = (m or "USD").upper()
        if m not in _rate_cache:
            _rate_cache[m] = fx.tasa_a_usd(m)
        return _rate_cache[m]
    gasto_dia = {d: 0.0 for d in dias}
    for aid, serie in (gd or {}).items():
        r = _rc(ad_mon.get(aid, "USD"))
        for d, sp in serie.items():
            if d in gasto_dia:
                gasto_dia[d] += (sp or 0.0) * r
    vdt = db.ventas_diarias_totales(desde, manana, prods_sel)   # {dia: {num, ingreso_nat, por_moneda}}
    # Cada venta se convierte con SU moneda (país); '?' usa el respaldo mv.
    ing_dia = {d: sum(val * _rc(mv if mon == "?" else mon)
                      for mon, val in (vdt.get(d, {}).get("por_moneda") or {}).items())
               for d in dias}
    etq = [d[5:] for d in dias]  # MM-DD

    # ---------- 2) Rendimiento general (gasto vs ingresos) ----------
    st.subheader("Rendimiento general — últimos días")
    f2 = go.Figure()
    f2.add_trace(go.Bar(x=etq, y=[round(gasto_dia[d], 2) for d in dias],
                        name="Gasto (USD)", marker_color=TXT_HEX))
    f2.add_trace(go.Scatter(x=etq, y=[round(ing_dia[d], 2) for d in dias],
                            name="Ingresos (USD)", mode="lines+markers",
                            line=dict(color=C_GREEN, width=3)))
    st.plotly_chart(_fig_editorial(f2, 320), use_container_width=True, config={"displayModeBar": False})

    # ---------- 4) Ganancia a través de los días ----------
    st.subheader("Ganancia por día")
    gan = [round(ing_dia[d] - gasto_dia[d], 2) for d in dias]
    cols = [C_GREEN if g >= 0 else C_RED for g in gan]
    f4 = go.Figure(go.Bar(x=etq, y=gan, marker_color=cols,
                          hovertemplate="%{x} · %{y:$,.2f}<extra></extra>"))
    f4.update_layout(yaxis_title="Ganancia (USD)")
    st.plotly_chart(_fig_editorial(f4, 300), use_container_width=True, config={"displayModeBar": False})

    # ---------- Insights del rango (para conversión y embudo) ----------
    ins = _insights_cache(preset, "ad", "", "")   # {ad_id: {impressions, clicks, conversaciones, ...}}
    impresiones = sum((m.get("impressions") or 0) for m in ins.values())
    clics = sum((m.get("clicks") or 0) for m in ins.values())
    conversaciones = sum((m.get("conversaciones") or 0) for m in ins.values())
    ventas_rango = sum(v.get("num", 0) for v in vdt.values())

    # ---------- 3) % de conversaciones que terminan en venta ----------
    st.subheader("Conversión: conversaciones → ventas")
    pct = (ventas_rango / conversaciones * 100.0) if conversaciones > 0 else 0.0
    m1, m2, m3 = st.columns(3)
    m1.metric("Conversaciones", f"{int(conversaciones):,}".replace(",", "."))
    m2.metric("Ventas", f"{int(ventas_rango):,}".replace(",", "."))
    m3.metric("% conv. → venta", f"{pct:.1f}%")
    st.caption("Este mismo porcentaje aparece también en los KPIs de arriba del Dashboard.")

    # ---------- 5) Embudo: Impresiones → Clics → Conversaciones → Ventas ----------
    st.subheader("Embudo")
    f5 = go.Figure(go.Funnel(
        y=["Impresiones", "Clics", "Conversaciones", "Ventas"],
        x=[int(impresiones), int(clics), int(conversaciones), int(ventas_rango)],
        textinfo="value+percent initial",
        marker=dict(color=[C_BLUE, C_CYAN, C_AMBER, C_GREEN])))
    st.plotly_chart(_fig_editorial(f5, 340), use_container_width=True, config={"displayModeBar": False})
    if impresiones == 0:
        st.caption("Impresiones/Clics/Conversaciones vienen de Facebook (conecta y pulsa "
                   "Recargar). Ventas salen de tus fuentes importadas.")


def pagina_productos():
    """Rendimiento por producto: gasto (por nombre de campaña) + ventas/ingresos
    (por la columna 'producto' de las ventas). Da ROAS, CPA y ganancia por producto."""
    st.title("Rendimiento por producto")
    ahora = db.ahora()
    st.selectbox("📅 Rango",
                 ["Hoy", "Ayer", "Últimos 7 días", "Últimos 30 días", "Este mes", "Máximo"],
                 key="f_rango")
    date_preset, since, until, cutoff, hasta = _rango_actual(ahora)

    todos = db.obtener_anuncios(solo_activos=False)
    _cx = {str(c["id"]) for c in db.obtener_conexiones()}
    todos = [a for a in todos
             if a.get("conexion_id") in (None, 0, "0") or str(a.get("conexion_id")) in _cx]
    insights = _insights_cache(date_preset, "ad", since, until)

    _rate_cache = {}
    def _rate(m):
        m = (m or "USD").upper()
        if m not in _rate_cache:
            _rate_cache[m] = fx.tasa_a_usd(m)
        return _rate_cache[m]

    # Ventas por producto (columna 'producto' de las ventas) -> USD.
    vprod = db.ventas_por_producto(cutoff, hasta)
    mv = db.get_config("moneda_ventas", "auto")
    if mv == "auto":
        mons = [a.get("cuenta_moneda") for a in todos if a.get("cuenta_moneda")]
        mv = max(set(mons), key=mons.count) if mons else "USD"
    rate_v = fx.tasa_a_usd(mv)

    # Lista de productos: la columna 'producto' de las ventas (Supabase) — nombres reales.
    productos = db.productos_distintos()
    if not productos:
        st.info("Aún no detecto productos. El producto sale de la **columna 'producto'** "
                "de tus ventas de Supabase (configúrala en Configuración → Supabase) y se "
                "cruza con los anuncios por **ad_id**. Sincroniza tus ventas para verlos.")
        return

    # Cada anuncio se atribuye a UN producto: primero por sus VENTAS (cruce por ad_id),
    # y si aún no vende, por el nombre de la campaña/conjunto/anuncio. El gasto de un
    # anuncio que no cae en ningún producto va a "Otros (sin clasificar)".
    mapa_ids = db.ad_ids_por_producto()            # {producto: set(ad_ids)}
    prod_por_ad = {}
    for prod, ids in mapa_ids.items():
        for aid in ids:
            prod_por_ad.setdefault(str(aid), prod)  # las ventas mandan
    _prod_norm = [(P, _norm_txt(P)) for P in productos]
    for a in todos:
        aid = str(a["ad_id"])
        if aid in prod_por_ad:
            continue
        blob = _norm_txt((a.get("campaign_nombre") or "") + " "
                         + (a.get("adset_nombre") or "") + " " + (a.get("nombre") or ""))
        for P, pn in _prod_norm:
            if pn and pn in blob:
                prod_por_ad[aid] = P
                break

    # Gasto por producto (atribuido por ad_id) + gasto sin clasificar.
    gasto_prod = {P: 0.0 for P in productos}
    gasto_otros = 0.0
    for a in todos:
        m = insights.get(str(a["ad_id"]))
        if not (m and m.get("spend")):
            continue
        sp = m["spend"] * _rate(a.get("cuenta_moneda"))
        P = prod_por_ad.get(str(a["ad_id"]))
        if P in gasto_prod:
            gasto_prod[P] += sp
        else:
            gasto_otros += sp

    # Ventas/ingresos por producto (columna 'producto' de las ventas) -> USD por moneda.
    ing_prod = {P: 0.0 for P in productos}
    ven_prod = {P: 0 for P in productos}
    for prod, d in vprod.items():
        pnv = _norm_txt(prod)
        P = next((PP for PP in productos if _norm_txt(PP) == pnv), prod)
        ing_prod.setdefault(P, 0.0)
        ven_prod.setdefault(P, 0)
        ing_prod[P] += sum(val * _rate(mv if mon == "?" else mon)
                           for mon, val in (d.get("por_moneda") or {}).items())
        ven_prod[P] += int(d["num"])

    filas = []
    for P in sorted(set(gasto_prod) | set(ing_prod), key=lambda s: s.lower()):
        gP = gasto_prod.get(P, 0.0)
        iP = ing_prod.get(P, 0.0)
        nP = ven_prod.get(P, 0)
        roas = (iP / gP) if gP > 0 else 0.0
        cpa = (gP / nP) if nP > 0 else 0.0
        filas.append({"Producto": P, "Gasto (USD)": round(gP, 2), "Ventas": nP,
                      "Ingresos (USD)": round(iP, 2), "ROAS": round(roas, 2),
                      "CPA (USD)": round(cpa, 2), "Ganancia (USD)": round(iP - gP, 2)})
    if gasto_otros > 0:
        filas.append({"Producto": "Otros (sin clasificar)", "Gasto (USD)": round(gasto_otros, 2),
                      "Ventas": 0, "Ingresos (USD)": 0.0, "ROAS": 0.0, "CPA (USD)": 0.0,
                      "Ganancia (USD)": round(-gasto_otros, 2)})

    df = pd.DataFrame(filas).sort_values("Ingresos (USD)", ascending=False)
    # Totales arriba.
    tg = df["Gasto (USD)"].sum(); ti = df["Ingresos (USD)"].sum(); tv = int(df["Ventas"].sum())
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Productos", f"{len(df)}")
    c2.metric("Gasto total", _usd(tg))
    c3.metric("Ingresos", _usd(ti))
    c4.metric("Ganancia", _usd(ti - tg))

    st.dataframe(df, hide_index=True, use_container_width=True, column_config={
        "Gasto (USD)": st.column_config.NumberColumn(format="$%.2f"),
        "Ingresos (USD)": st.column_config.NumberColumn(format="$%.2f"),
        "CPA (USD)": st.column_config.NumberColumn(format="$%.2f"),
        "Ganancia (USD)": st.column_config.NumberColumn(format="$%.2f"),
        "ROAS": st.column_config.NumberColumn(format="%.2f x"),
    })

    # Gráfica: ganancia por producto (verde gana, rojo pierde).
    if not df.empty:
        dch = df.sort_values("Ganancia (USD)", ascending=True)
        cols = [C_GREEN if g >= 0 else C_RED for g in dch["Ganancia (USD)"]]
        fig = go.Figure(go.Bar(x=dch["Ganancia (USD)"], y=dch["Producto"], orientation="h",
                               marker_color=cols))
        fig.update_layout(height=max(240, 42 * len(df)), margin=dict(t=20, b=10, l=10, r=10),
                          paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
                          font=dict(color=TXT_HEX), xaxis=dict(gridcolor=GRID_HEX))
        st.subheader("Ganancia por producto")
        st.plotly_chart(fig, use_container_width=True, config={"displayModeBar": False})

    st.caption("Los productos salen de la **columna 'producto'** de tus ventas (Supabase). "
               "El **gasto** se atribuye a cada anuncio por su **ad_id** (sus ventas dicen de qué "
               "producto es); si un anuncio aún no vende, se usa el nombre de su campaña. El gasto "
               "que no cae en ningún producto aparece como **Otros (sin clasificar)**.")


def pagina_ventas():
    """Historial de TODAS las ventas de los últimos 3 días (todas las fuentes)."""
    st.title("Ventas — últimos 3 días")
    ahora = db.ahora()
    # 3 días calendario: desde anteayer 00:00 hasta ahora (hoy + ayer + anteayer).
    cutoff = ahora.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=2)
    ventas = db.ventas_en_rango(cutoff)
    st.caption(f"Todas las ventas registradas desde **{cutoff.strftime('%d/%m %H:%M')}** hasta ahora "
               "(todas las fuentes: Excel, Google Sheets, Supabase y manuales). "
               "Para corregir una venta mal subida usa **🩹 Corregir venta** en el Dashboard.")
    if not ventas:
        st.info("No hay ventas registradas en los últimos 3 días.")
        return
    nombres = {a["ad_id"]: a.get("nombre") for a in db.obtener_anuncios(solo_activos=False)}
    total = sum(float(v.get("valor_venta") or 0) for v in ventas)
    c1, c2 = st.columns(2)
    c1.metric("Ventas (3 días)", f"{len(ventas)}")
    c2.metric("Total (moneda local)", _num(total))

    filas = []
    for v in ventas:
        aid = str(v.get("ad_id") or "").strip()
        anom = nombres.get(aid) or (aid if aid else "(sin ad_id)")
        fch = str(v.get("hora_venta") or "").replace("T", " ")[:16]
        filas.append({
            "#": v.get("id"),
            "Fecha/hora": fch,
            "Anuncio": (anom or "")[:60],
            "ad_id": aid or "—",
            "Valor": round(float(v.get("valor_venta") or 0), 2),
            "Producto": v.get("producto") or "",
            "País": v.get("pais") or "",
            "Fuente": v.get("hoja_origen") or "",
        })
    df = pd.DataFrame(filas)
    st.caption("✏️ Editable: corrige el **Valor** de cualquier venta, o borra filas con el icono "
               "🗑️ de la izquierda. Luego pulsa **Guardar cambios**.")
    edited = st.data_editor(
        df, hide_index=True, use_container_width=True, height=520, num_rows="dynamic",
        key="ventas_editor",
        disabled=["#", "Fecha/hora", "Anuncio", "ad_id", "Producto", "País", "Fuente"],
        column_config={"Valor": st.column_config.NumberColumn(
            "Valor", format="%.2f", min_value=0.0, help="Corrige aquí el valor mal importado.")})

    cga, cgb = st.columns([1.2, 3])
    if cga.button("💾 Guardar cambios", type="primary", use_container_width=True):
        orig = {int(r["#"]): float(r["Valor"]) for r in filas if r.get("#") is not None}
        vistos, n_upd = set(), 0
        for _, row in edited.iterrows():
            vid = row.get("#")
            if vid is None or (isinstance(vid, float) and pd.isna(vid)):
                continue  # fila agregada a mano: no se inserta desde aquí
            vid = int(vid)
            vistos.add(vid)
            try:
                nuevo = float(row.get("Valor") or 0)
            except (TypeError, ValueError):
                continue
            if vid in orig and abs(nuevo - orig[vid]) > 1e-9:
                db.actualizar_valor_venta(vid, nuevo)
                n_upd += 1
        borradas = set(orig) - vistos      # filas eliminadas en el editor
        for vid in borradas:
            db.borrar_venta(vid)
        if n_upd or borradas:
            db.set_config("ventas_cambio", db.a_texto(db.ahora()))  # refresca el dashboard
            st.success(f"Guardado: {n_upd} corregida(s), {len(borradas)} borrada(s).")
            time.sleep(0.8)
            st.rerun()
        else:
            st.info("No hubo cambios que guardar.")
    cgb.download_button("⬇️ Descargar CSV", df.to_csv(index=False).encode("utf-8"),
                        "ventas_3dias.csv", "text/csv", use_container_width=True)


def pagina_actividad():
    st.title("Bitácora")
    _panel_actividad()


def _panel_actividad():
    st.subheader("📒 Bitácora de actividad")
    st.caption("Registro de cada cambio: subir/bajar presupuesto, pausar/activar. Guarda el "
               "contexto (ROAS, gasto, ventas) del momento — la base para, más adelante, "
               "enseñarle a una IA a decidir.")
    total = db.contar_bitacora()
    filtro = st.radio("Ver", ["Todo", "Solo presupuesto", "Solo estado"],
                      horizontal=True, key="bit_filtro")
    acc = {"Solo presupuesto": "presupuesto", "Solo estado": "estado"}.get(filtro)
    filas = db.leer_bitacora(limite=1000, accion=acc)
    st.caption(f"{total} evento(s) en total.")
    if not filas:
        st.info("Aún no hay actividad registrada. Cambia un presupuesto o pausa/activa un "
                "anuncio y aquí quedará el registro.")
        return

    def _fmt(r):
        ts = db.a_fecha(r.get("ts"))
        cuando = ts.strftime("%d/%m %H:%M") if ts else (r.get("ts") or "")[:16]
        if r["accion"] == "presupuesto":
            cambio = f"{_usd(r.get('valor_anterior') or 0)} → {_usd(r.get('valor_nuevo') or 0)}"
        elif r["accion"] == "estado":
            cambio = "▶ Activado" if (r.get("valor_nuevo") or 0) else "⏸ Pausado"
        else:
            cambio = r.get("detalle") or ""
        # Contexto legible (ROAS/ventas) desde el JSON del detalle.
        ctx = ""
        try:
            d = json.loads(r.get("detalle") or "{}")
            if isinstance(d, dict) and "roas" in d:
                ctx = f"ROAS {d.get('roas')} · {d.get('ventas', 0)} ventas · gasto {_usd(d.get('gasto_usd') or 0)}"
        except Exception:
            ctx = r.get("detalle") or ""
        return {"Fecha": cuando, "Acción": r["accion"], "Anuncio": r.get("nombre") or "",
                "Cuenta": r.get("cuenta") or "", "Cambio": cambio, "Contexto": ctx}

    df = pd.DataFrame([_fmt(r) for r in filas])
    st.dataframe(df, hide_index=True, use_container_width=True, height=460)
    c1, c2 = st.columns(2)
    c1.download_button("⬇️ Descargar CSV (para la IA)", df.to_csv(index=False).encode("utf-8"),
                       "bitacora_actividad.csv", "text/csv", use_container_width=True)
    if c2.button("Borrar toda la bitácora", use_container_width=True):
        if st.session_state.get("_confirm_borrar_bit"):
            n = db.borrar_bitacora()
            st.session_state["_confirm_borrar_bit"] = False
            st.warning(f"Bitácora borrada ({n} eventos).")
        else:
            st.session_state["_confirm_borrar_bit"] = True
            st.error("Pulsa otra vez para confirmar el borrado.")


def _panel_auditoria_ventas():
    st.subheader("Auditoría de ventas")
    st.caption("Radiografía de TODAS las ventas en la base: de qué fuente vienen, en qué "
               "rango de fechas, y si hay duplicados. Sirve para entender cualquier descuadre.")
    ahora = db.ahora()
    media = ahora.replace(hour=0, minute=0, second=0, microsecond=0)
    a = db.auditoria_ventas(media, media + timedelta(days=1))
    c1, c2, c3 = st.columns(3)
    c1.metric("Ventas en la base (total)", f"{a['total']:,}".replace(",", "."))
    c2.metric("Ventas de HOY", a["hoy"])
    c3.metric("Duplicados por contenido", a["dup_sobrantes"],
              help="Filas de más con el mismo ad_id + valor + hora (posibles duplicados "
                   "de importar el mismo dato desde 2 archivos/fuentes).")
    if a["fuentes"]:
        st.markdown("**Por fuente (hoja_origen):**")
        st.dataframe(pd.DataFrame([
            {"Fuente": f["fuente"], "Ventas": f["n"], "Sin ad_id": f["sin_id"],
             "Desde": f["desde"], "Hasta": f["hasta"]} for f in a["fuentes"]]),
            hide_index=True, use_container_width=True)
    st.caption("Cada fuente es una hoja de Excel, 'GoogleSheets' o 'Supabase'. Si ves la "
               "MISMA venta en dos fuentes (p. ej. una hoja de Excel y 'GoogleSheets'), se "
               "cuenta doble. Solución: usa **una sola fuente**, borra las otras y sincroniza "
               "de nuevo. El botón de limpieza está en **Fuentes de ventas → Excel**.")
    hi = db.get_config("hojas_ignorar", "") or ""
    st.markdown("**Hojas excluidas (no se importan):**")
    st.caption("Fijas: Data_Unificada, Anuncios, RETIROS." +
               (f" · Tuyas: {hi}" if hi else " · No has excluido hojas adicionales."))
    if hi and st.button("Limpiar mis hojas excluidas"):
        db.set_config("hojas_ignorar", "")
        st.rerun()


def _panel_diagnostico_api():
    """Muestra el estado real de los llamados a Facebook (para ver si el freno es
    real o estaba 'pegado')."""
    st.subheader("Diagnóstico de la API de Facebook")
    if st.button("🔄 Actualizar diagnóstico"):
        st.rerun()
    est = fb.obtener_estado()
    ahora = db.ahora()
    c1, c2, c3, c4 = st.columns(4)
    up = est.get("ultimo_polling")
    c1.metric("Última carga FB", _fmt_hace(up, ahora) if up else "—")
    c2.metric("Llamados último ciclo", est.get("llamados_ciclo", 0))
    tts = est.get("throttled_ts")
    c3.metric("Último freno", _fmt_hace(tts, ahora) if tts else "nunca")
    reciente = fb._throttled_reciente()
    c4.metric("¿Frenado ahora?", "Sí" if reciente else "No")
    uso = est.get("uso_api")
    st.caption(f"Uso API reportado por Facebook: **{uso if uso is not None else '—'}%** · "
               f"Cuentas: {est.get('num_cuentas', 0)} · Conexiones: {est.get('num_conexiones', 0)}")

    # Cambios de presupuesto en cola (por el límite de Facebook): se reintentan solos.
    pend = fb.pendientes_presupuesto()
    if pend:
        st.warning(f"⏳ Hay **{len(pend)}** cambio(s) de presupuesto en cola (Facebook estaba "
                   "frenado). Se reintentan solos cada ~2 min; también puedes forzarlo:")
        st.dataframe(pd.DataFrame([
            {"Objeto": p.get("etiqueta") or p.get("obj_id"),
             "Nuevo presupuesto": f"${p.get('monto', 0):.2f}",
             "En cola desde": p.get("ts", "")} for p in pend]),
            hide_index=True, use_container_width=True)
        if st.button("Reintentar cambios pendientes ahora", type="primary"):
            n = fb.procesar_pendientes_presupuesto()
            st.success(f"{n} cambio(s) aplicado(s)." if n else
                       "Facebook sigue frenado; siguen en cola, se reintentarán solos.")
            st.rerun()
    else:
        st.caption("✅ No hay cambios de presupuesto pendientes.")
    if tts and not reciente:
        st.success("El último freno ya pasó (hace más de ~12 min). El aviso NO debería "
                   "estar saliendo; si lo ves, es que aún hay frenos recientes.")
    st.markdown("**Registro del sistema** (cada freno queda con su hora y cuenta — así ves "
                "si es real y cada cuánto pasa):")
    msgs = est.get("mensajes", [])
    if msgs:
        st.code("\n".join(msgs[:25]))
    else:
        st.caption("Sin mensajes todavía.")


# --------------------------------------------------------------------------- #
#  Página: Dashboard
# --------------------------------------------------------------------------- #
def _fmt_hace(dt, ahora):
    """'hace 3 min' / 'hace 1 h 5 min' a partir de dos datetimes."""
    if not dt:
        return "aún sin datos"
    seg = int((ahora - dt).total_seconds())
    if seg < 60:
        return "hace unos segundos"
    mins = seg // 60
    if mins < 60:
        return f"hace {mins} min"
    h, m = divmod(mins, 60)
    return f"hace {h} h {m} min" if m else f"hace {h} h"


@st.fragment(run_every=30)
def _timer_actualizacion():
    """Timer en vivo del último 'arrastre' de anuncios. Se refresca solo cada 30 s
    (rerun del fragmento, NO recarga de página → no cierra la sesión). Cuando el
    hilo de fondo trae datos nuevos, dispara un rerun completo para verlos."""
    ahora = db.ahora()
    ult = db.get_config("ultima_actualizacion", "") or ""
    dt = db.a_fecha(ult) if ult else None
    hace = _fmt_hace(dt, ahora)
    cuando = f"{dt.strftime('%d/%m %H:%M')} · {hace}" if dt else hace
    de_noche = ahora.hour >= 23 or ahora.hour < 6
    cad = "cada 1 h (modo noche 11 p.m.–6 a.m.)" if de_noche else "cada 30 min"
    # Indicador de uso del límite de la API de Facebook.
    try:
        est = fb.obtener_estado()
    except Exception:
        est = {}
    # Línea de estado como micro-badges (pills) separados por puntos.
    # La versión va PRIMERO y visible en la barra superior (el sidebar no se ve en el
    # iframe de Datibot): sirve para confirmar de un vistazo que el redespliegue tomó
    # el código nuevo (si sigue una versión vieja, el build no se actualizó).
    badges = [f"⚙️ {APP_VERSION}", f"🔄 Anuncios: {cuando}", f"automática {cad}"]
    uso = est.get("uso_api")
    if uso:  # solo si es > 0 (0% no aporta y confunde)
        badges.append(f"Uso API {uso}%")
    if fb._throttled_reciente():  # se limpia solo cuando ya se recuperó
        badges.append("⚠️ Facebook frenó el ritmo (temporal)")
    vent_check = db.get_config("ultima_sync_ventas", "") or ""
    dtv = db.a_fecha(vent_check) if vent_check else None
    if dtv:
        badges.append(f"Ventas {_fmt_hace(dtv, ahora)}")
    pills = ('<span class="tb-dot">·</span>'.join(
        f'<span class="tb-pill">{b}</span>' for b in badges))
    st.markdown(
        '<style>.tb-row{display:flex;flex-wrap:wrap;align-items:center;gap:4px;margin:2px 0 4px;}'
        '.tb-pill{background:var(--card);border:1px solid var(--card-brd);'
        "border-radius:7px;padding:2px 9px;font-size:11px;color:var(--sub);font-family:'Archivo',sans-serif;}"
        '.tb-dot{color:var(--ter);margin:0 2px;}</style>'
        f'<div class="tb-row">{pills}</div>', unsafe_allow_html=True)

    # Si llegaron datos nuevos (anuncios o ventas) desde el último render, OFRECEMOS
    # actualizar con un botón — NO hacemos un st.rerun() automático. Motivo: un rerun
    # completo aquí DESCARTA cualquier @st.dialog abierto (Info / Presupuesto /
    # Duplicar). Como este fragmento corre cada 30 s y las ventas/anuncios se
    # sincronizan seguido, el rerun automático cerraba los diálogos al instante o no
    # dejaba ni abrirlos ("no se abre nada"). El botón deja al usuario refrescar cuando
    # quiera, sin interrumpir lo que esté haciendo. (Reproducido y verificado: los ticks
    # del fragmento NO cierran el diálogo; solo el st.rerun() completo lo cerraba.)
    vent_cambio = db.get_config("ventas_cambio", "") or ""
    firma = f"{ult}|{vent_cambio}"
    prev = st.session_state.get("_ult_sync_visto")
    if prev is None:
        st.session_state["_ult_sync_visto"] = firma
    elif prev != firma:
        if st.button("🔄 Hay datos nuevos — actualizar", key="_btn_datos_nuevos",
                     use_container_width=True,
                     help="Llegaron anuncios o ventas nuevos. Toca para verlos."):
            st.session_state["_ult_sync_visto"] = firma
            st.rerun()


def _panel_sync_ventas():
    """Diagnóstico y sincronización manual de ventas (Sheets/Supabase)."""
    import gsheets
    hilos = fb.estado_hilos()
    est = fb.obtener_estado()
    ahora = db.ahora()
    vs = db.get_config("ultima_sync_ventas", "")
    dtv = db.a_fecha(vs) if vs else None
    titulo = ("✅ Ventas al día" if hilos.get("ventas_vivo")
              else "⚠️ Sincronización de ventas detenida")
    with st.expander(f"{titulo} · diagnóstico y sincronización manual", expanded=False):
        c1, c2, c3 = st.columns(3)
        c1.metric("Hilo de ventas", "Activo" if hilos.get("ventas_vivo") else "Detenido")
        c2.metric("Última revisión", _fmt_hace(dtv, ahora) if dtv else "—")
        c3.metric("Sheet configurado", "Sí" if gsheets.get_url() else "No")
        if not gsheets.get_url():
            st.warning("No hay URL del Google Sheet. Pégala en **Configuración → "
                       "Google Sheets** y compártelo como 'Cualquiera con el enlace: Lector'.")
        # CAUSA FRECUENTE: el dashboard filtra por fuente y oculta las del Sheet.
        fuente = db.get_config("fuente_ventas", "todas")
        try:
            en_db = db.resumen_ventas_fuente(gsheets.HOJA).get("num", 0)
        except Exception:
            en_db = "?"
        st.caption(f"Ventas del Google Sheet guardadas en la base: **{en_db}** · "
                   f"Fuente del dashboard: **{fuente}**")
        if fuente not in ("todas", "gsheets"):
            st.error(
                f"⚠️ El dashboard está contando **solo '{fuente}'**, así que NO suma las "
                "ventas del Google Sheet aunque sí se sincronizan. Ve a **Configuración → "
                "Moneda → Fuente de las ventas** y elige **'Todas'** o **'Solo Google Sheets'**.")
        en_curso = fb.sync_ventas_en_curso()
        if en_curso:
            st.info("⏳ Sincronizando en segundo plano… el conteo se actualiza solo al terminar. "
                    "Puedes seguir usando la app.")
        b1, b2 = st.columns(2)
        if b1.button("🔄 Sincronizar ventas AHORA", type="primary",
                     use_container_width=True, disabled=en_curso):
            # NO bloquea la UI: corre en segundo plano y el timer refresca al terminar.
            if fb.sincronizar_ventas_async():
                st.success("Sincronización iniciada en segundo plano. El conteo se "
                           "actualizará solo en cuanto termine (unos segundos).")
            else:
                st.info("Ya hay una sincronización en curso.")
            st.rerun()
        if b2.button("♻️ Reiniciar hilos de fondo", use_container_width=True,
                     help="Vuelve a lanzar los hilos si se detuvieron."):
            fb.iniciar_polling()
            st.success("Hilos reiniciados.")
            st.rerun()
        msgs = est.get("mensajes", [])
        if msgs:
            st.caption("Últimos mensajes del sistema (errores de sync, etc.):")
            st.code("\n".join(msgs[:12]))


def pagina_dashboard():
    _top_tabs("dashboard")
    top1, top2 = st.columns([2.5, 2.5])
    with top1:
        _timer_actualizacion()
    with top2:
        st.write("")
        # Tres botones de datos: Recargar es la acción principal (lima); los otros dos, secundarios.
        b1, b2, b3 = st.columns(3)
        if b1.button("🔄 Recargar Facebook", use_container_width=True, type="primary",
                     help="COMPLETO y pesado (unos segundos): vuelve a descubrir cuentas, "
                          "re-lista TODOS los anuncios/conjuntos/campañas y refresca el gasto. "
                          "Úsalo cuando creaste, duplicaste, prendiste/apagaste o cambiaste algo "
                          "en el Administrador de Anuncios y quieres que aparezca aquí. La app "
                          "también lo hace sola cada 30 min."):
            _recargar_facebook()
        if b2.button("↻ Actualizar cifras", use_container_width=True, type="secondary",
                     help="RÁPIDO: refresca solo el gasto/CPM/conversaciones y recalcula la "
                          "tabla, SIN volver a descubrir cuentas ni re-listar anuncios. Úsalo "
                          "para ver cifras al día sin la espera del Recargar completo."):
            try:
                _insights_cache.clear()
                _gasto_diario_cache.clear()
            except Exception:
                pass
            st.rerun()
        if b3.button("🧾 Leer ventas del Sheet", use_container_width=True, type="secondary",
                     help="Lee Google Sheets e importa las ventas NUEVAS (no toca Facebook). "
                          "Úsalo cuando registras o editas una venta a mano en el Sheet y quieres "
                          "verla al instante, sin esperar la sincronización automática."):
            _leer_ventas_sheet()

    # Paneles de la barra lateral (registrar venta arriba; el cuadre lo agrega
    # seccion_vista_general una vez calculados los datos).
    seccion_venta_manual()
    seccion_corregir_ventas()
    seccion_vista_general()
    st.divider()
    seccion_por_pais()
    st.divider()
    # Asistente IA AL FINAL del dashboard (usa los datos ya calculados).
    _seccion_ia(st.session_state.get("_ia_filas", []),
                st.session_state.get("_ia_contexto", ""))


# --------------------------------------------------------------------------- #
#  Entrada principal (navegación por páginas)
# --------------------------------------------------------------------------- #
def main():
    _t_rerun = time.time()
    _inject_theme_vars()   # paleta según ?theme= (sigue el tema de Datibot)
    try:
        _precalentar_al_arrancar(*_rango_actual(db.ahora())[:3])
    except Exception:
        pass
    _gate_password()
    _inject_css()
    _inject_responsive_css()
    # Página por query param (?pagina=…) — permite abrir la Configuración desde
    # Datibot aunque ya no esté en el menú. Se aplica una vez; luego manda la navegación.
    _qp = st.query_params.get("pagina")
    if _qp and not st.session_state.get("_qp_pagina_aplicado"):
        st.session_state["_pagina"] = _qp
        st.session_state["_qp_pagina_aplicado"] = True
    pagina = st.session_state.get("_pagina", "dashboard")
    # 'configuracion' sigue siendo válida aunque esté OCULTA del menú (se abre desde Datibot).
    if pagina not in _PAGINAS and pagina != "configuracion":
        pagina = "dashboard"
    if pagina == "dashboard" and _hay_conexion_fb():
        _precalentar_fb(_llamadas_dashboard(*_rango_actual(db.ahora())[:3]))
    sidebar_estado(pagina)
    if pagina == "configuracion":
        pagina_configuracion()
    elif pagina == "tutoriales":
        pagina_tutoriales()
    elif pagina == "actividad":
        pagina_actividad()
    elif pagina == "ventas":
        pagina_ventas()
    elif pagina == "graficos":
        pagina_graficos()
    elif pagina == "productos":
        pagina_productos()
    else:
        pagina_dashboard()
    # La navegación va al FINAL para que quede al pie de la barra lateral,
    # debajo de los paneles (filtros, registrar venta, IA, cuadre).
    _sidebar_nav(pagina)
    print(f"[perf] rerun {pagina}: {time.time() - _t_rerun:.1f}s", flush=True)


main()
