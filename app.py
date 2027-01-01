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
import itertools
import re
import threading
import time
import json
import html as _html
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
import desde_cambio
import calculos
import crecer
import facebook_api as fb
import flujochat_source
import foto
import excel_watcher as watcher
import supabase_source as supa
import vista_automaticas
import vista_horarias
import gsheets as gs
import horarias
import numeros
import parejas
import preparacion
import reglas
import servicios as servicios_fondo
import productos as catalogo
import fx
import ia
import sso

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
APP_VERSION = "v211 · 2027-01-01"

# Límites para pintar las filas y para avisar al duplicar. Se cambian en Configuración →
# Límites y colores; estos son los que trae la app. Montos en US$.
LIMITES = {"roas": 1.2, "conv": 0.70, "venta": 2.20, "minimo": 5.0, "duplicar": 100.0}
_LIMITES_SEG = 15


def _limites() -> dict:
    """Los límites guardados. En memoria unos segundos: se consultan por cada fila."""
    previo = st.session_state.get("_limites")
    if previo and time.time() - previo[0] < _LIMITES_SEG:
        return previo[1]
    try:
        datos = json.loads(db.get_config("limites_filas", "") or "{}")
        lim = {k: float(datos.get(k, v)) for k, v in LIMITES.items()}
    except Exception:
        lim = dict(LIMITES)
    st.session_state["_limites"] = (time.time(), lim)
    return lim


def _color_fila(f) -> str:
    """Franja de la fila con las cifras del rango elegido: "va-bien" (verde), "va-mal" (roja),
    "poco" (gris: aún no hay datos para juzgar) o "" (normal)."""
    gasto = f.get("gasto")
    if f.get("sin_gasto") or gasto is None:     # su cuenta falló: no se sabe
        return ""
    lim, roas = _limites(), round(f.get("roas") or 0, 2)
    if f.get("num") and gasto > 0 and roas >= 1.5:
        return "va-bien"
    if round(gasto, 2) < lim["minimo"]:
        return "poco"
    # Gastó y no vendió nada: no hay costo por venta que comparar, pero ya es un perdedor.
    caro = (not f.get("num") or _conv_cara(f)
            or round(f.get("costo_venta") or 0, 2) > lim["venta"])
    return "va-mal" if roas <= lim["roas"] and caro else ""

# --------------------------------------------------------------------------- #
#  Paleta editorial (tema "papel"). Estos colores se usan en los estilos inline
#  generados desde Python. Los estilos globales viven en _inject_css().
# --------------------------------------------------------------------------- #
C_PAPER = "var(--bg)"     # fondo papel
C_INK = "var(--txt)"    # texto principal (tinta) — variable de tema (negro en claro, claro en oscuro)
C_MUTED = "var(--sub)"  # texto secundario — variable de tema
C_LINE = "var(--card-brd)"      # bordes/hairlines sobre papel
C_SIGNAL = "var(--signal)"    # acento de la paleta
C_OK = "var(--c-green)"        # verde legible sobre papel

# HEX por tema para Plotly y SVGs inline. Plotly pinta a canvas/SVG y NO resuelve
# variables CSS (var(--txt) le sale negro/transparente), así que necesita hex reales.
# Los fija _inject_theme_vars() según ?theme; aquí van los valores por defecto (tema
# oscuro, que es el que se sirve por defecto en el iframe).
TXT_HEX = "#ece9df"     # texto/marcas de gráfica (equivale a --txt)
GRID_HEX = "#2f3427"    # rejilla/ejes de gráfica (equivale a --card-brd)
TER_HEX = "#a3a396"     # gris terciario para SVGs (roas None, etc.; equivale a --sub)

# Colores con significado (verde gana, rojo pierde, ámbar atención). Los fija _inject_theme_vars()
# según el tema: en oscuro se usan tintes más claros para que contrasten (>= 4.5:1).
C_GREEN, C_RED, C_AMBER, C_BLUE, C_PURPLE, C_CYAN = "#15753A", "#C8283D", "#8F5200", "#2448D6", "#52545A", "#52545A"
# Series de las gráficas: el acento es SIEMPRE ingresos/ventas; el neutro, gasto o comparación.
ACC_HEX, NEU_HEX = "#2448D6", "rgba(22,23,26,.46)"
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
    servicios_fondo.iniciar()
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


def _x(v) -> str:
    """ROAS con coma decimal, como el resto de las cifras: 1,25x."""
    return f"{float(v or 0):.2f}x".replace(".", ",")


def _pct(v, dec=2) -> str:
    """Porcentaje con coma decimal: 1,22%."""
    return f"{float(v or 0):.{dec}f}%".replace(".", ",")


def _equilibrio_html(roas) -> str:
    """La línea de equilibrio: el corte del centro es ROAS 1,00x (ingresos = gasto) y el
    punto dice de qué lado está el anuncio. A la izquierda pierde; a la derecha gana."""
    r = max(0.0, float(roas or 0))
    cls = "gana" if r >= 2 else "medio" if r >= 1 else "pierde"
    lado = "por encima" if r >= 1 else "por debajo"
    return (f'<span class="eq" role="img" title="ROAS {_x(r)}, {lado} del equilibrio (1,00x)" '
            f'aria-label="ROAS {_x(r)}, {lado} del equilibrio">'
            f'<i class="{cls}" style="left:{min(r, 2.0) * 50:.0f}%"></i></span>')


def _roas_cls(roas, gasto) -> str:
    """Color del ROAS: verde gana, ámbar apenas, rojo pierde. Sin gasto, neutro."""
    if not gasto or gasto <= 0:
        return "neutro-t"
    r = roas or 0.0
    return "gana-t" if r >= 2 else "medio-t" if r >= 1 else "pierde-t"


def _partir_nombre(nombre: str):
    """("24/12 | Tricotín", " | AD 7 [2]"): separa el final que distingue a un anuncio de otro:
    lo último después de "|" (si es corto) y la marca de las copias."""
    m = re.search(r"\s*(?:\|\s*[^|\[]{1,9}?)?\s*(?:\[\d+\]|[-–—]\s*copia(?:\s*\d+)?)?\s*$",
                  nombre, re.IGNORECASE)
    return (nombre[:m.start()], nombre[m.start():]) if m and m.start() else (nombre, "")


def _roas_cell(roas, gasto) -> str:
    """ROAS de una fila con su línea de equilibrio. Sin gasto no hay nada que comparar."""
    if not gasto or gasto <= 0:
        return f'<div class="big" style="color:var(--sub)">{_x(roas)}</div>'
    r = roas or 0.0
    cls = "gana-t" if r >= 2 else "medio-t" if r >= 1 else "pierde-t"
    return f'<div class="big {cls}">{_x(r)}</div>{_equilibrio_html(r)}'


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


def _spark_bars(serie, color=None, w=72, h=28, linea=None, linea_color=None):
    """Mini-gráfica de una fila: barras = ingresos de cada día (acento) y línea = gasto
    (neutro), en la misma escala. Si la línea va por DEBAJO de la barra, ese día hubo
    ganancia. Mismos colores que la gráfica de Gráficos."""
    # Se leen aquí (no como valor por defecto): _inject_theme_vars los cambia con el tema.
    color = color or ACC_HEX
    linea_color = linea_color or TXT_HEX
    vals = [max(0.0, float(x or 0)) for x in (serie or [])]
    lvals = [max(0.0, float(x or 0)) for x in (linea or [])] if linea is not None else []
    n = max(len(vals), len(lvals))
    if n == 0:
        return f'<svg width="{w}" height="{h}"></svg>'
    hi = max((vals + lvals) or [0.0])
    gap = 2.0
    bw = (w - gap * (n - 1)) / n
    partes = []
    for i, v in enumerate(vals):
        bh = max(2.0, (v / hi) * (h - 2)) if hi > 0 and v > 0 else 1.0
        partes.append(f'<rect x="{i * (bw + gap):.1f}" y="{h - bh:.1f}" width="{bw:.1f}" '
                      f'height="{bh:.1f}" rx="1" fill="{color if hi > 0 and v > 0 else GRID_HEX}"/>')
    if lvals and hi > 0:
        pts = " ".join(f"{i * (bw + gap) + bw / 2:.1f},{h - 1 - (v / hi) * (h - 2):.1f}"
                       for i, v in enumerate(lvals))
        # Primero un borde del color del fondo: la línea se lee también encima de las barras.
        for trazo, ancho in (("var(--bg)", 4), (linea_color, 1.5)):
            partes.append(f'<polyline points="{pts}" fill="none" stroke-linejoin="round" '
                          f'stroke-linecap="round" style="stroke:{trazo};stroke-width:{ancho}"/>')
    return (f'<svg width="{w}" height="{h}" viewBox="0 0 {w} {h}" aria-hidden="true">'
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
    # "turno": contador que ordena descargas y pedidos de refresco. Es un número y no la hora
    # para que un ajuste del reloj del servidor no los confunda.
    return {"datos": {}, "en_curso": {}, "forzar": {}, "turno": itertools.count(1),
            "lock": threading.Lock()}


# Si una descarga falla se reintenta antes de que venza el dato, pero no en cada clic. Si
# Facebook frenó por límite de uso se espera el plazo normal, para no empeorarlo.
REINTENTO_FALLO_SEG = 120


class _CacheFB:
    """Caché "sirve lo último y refresca por detrás" para las lecturas de Facebook.

    Antes eran @st.cache_data(ttl=10 min): al vencer, el SIGUIENTE clic (Info,
    Presupuesto, Duplicar, el interruptor…) se quedaba esperando a que se descargara
    otra vez el gasto de TODAS las cuentas de todos los Business, y la pantalla
    quedaba gris (parecía que los botones no funcionaban). Ahora, si el dato está
    vencido se devuelve el último al instante y se refresca en un hilo aparte; solo
    la primera carga (o tras "Recargar Facebook") espera a Facebook.

    Los datos se guardan POR CUENTA. Si una cuenta falla, conserva sus últimos datos
    buenos (antes quedaban vacíos: el gasto desaparecía y la ganancia salía inflada) y
    `estado()` dice cuál falló, de qué hora son sus datos y por qué. Nunca se usan datos
    de OTRO DÍA para un rango que se mueve con la fecha ("Hoy", "Ayer"…).

    `fn` devuelve lo mismo que fb._descargar_por_cuenta. `otro_dia`: los datos llevan su
    propia fecha o son acumulados, así que sirven aunque cambie el día.
    """

    def __init__(self, nombre, fn, ttl, vacio=dict, otro_dia=False):
        self.nombre, self.fn, self.ttl = nombre, fn, ttl
        self.vacio, self.otro_dia = vacio, otro_dia

    def _vale(self, args, dia):
        """¿Unos datos descargados el día `dia` sirven hoy para este rango?"""
        fechas_fijas = any(re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(a)) for a in args)
        return (dia == db.ahora().date() or self.otro_dia or "maximum" in args or fechas_fijas)

    def _lista(self, args):
        """La entrada guardada si se puede mostrar ya, o None. Llamar con el lock tomado."""
        alm = _swr_almacen()
        e = alm["datos"].get((self.nombre,) + tuple(args))
        if e is None or not self._vale(args, e["cuando"].date()):
            return None
        pedido = max(alm["forzar"].get(self.nombre, 0), e["forzar"])
        return e if e["turno"] > pedido else None

    def falta(self, args):
        """True si al pedir estos datos habría que esperar a Facebook."""
        with _swr_almacen()["lock"]:
            return self._lista(args) is None

    def _traer(self, args):
        """Descarga y guarda. Nunca lanza: si algo falla, quedan los últimos datos buenos."""
        t, turno, cuando = time.time(), next(_swr_almacen()["turno"]), db.ahora()
        try:
            d = self.fn(*args)
        except Exception as e:
            d = {"partes": {}, "fallos": [{"con": None, "act": None, "todo": True,
                                           "nombre": "tus cuentas", "motivo": fb.motivo_seguro(e)}]}
        nota = "" if not d["fallos"] else " · FALLÓ: " + "; ".join(
            f"{f['nombre']}: {f['motivo']}" for f in d["fallos"][:5])
        if len(d["fallos"]) > 5:
            nota += f" y {len(d['fallos']) - 5} más"
        print(f"[perf] Facebook {self.nombre}{args}: {time.time() - t:.1f}s{nota}", flush=True)
        return self._guardar(args, d, turno, cuando)

    def _guardar(self, args, d, turno, cuando):
        alm = _swr_almacen()
        clave = (self.nombre,) + tuple(args)
        with alm["lock"]:
            previa = alm["datos"].get(clave)
            if previa and previa["turno"] > turno:    # otra descarga más nueva ya terminó
                previa["refrescando"] = False
                return previa["val"]
            viejas = previa["partes"] if previa else {}
            nuevas = {k: {**p, "cuando": cuando} for k, p in d["partes"].items()}
            # La misma cuenta puede llegar por dos conexiones: si una sí respondió, basta.
            con_dato = {act for _con, act in nuevas}
            rescatadas, atrasadas, sin_datos = {}, [], []
            for f in d["fallos"]:
                if f["act"] in con_dato:
                    continue
                suyas = {k: p for k, p in viejas.items()
                         if f.get("todo") or (k[0] == f["con"] and f["act"] in (None, k[1]))}
                utiles = {k: p for k, p in suyas.items()
                          if k[1] not in con_dato and self._vale(args, p["cuando"].date())}
                for k, p in utiles.items():
                    if k not in rescatadas:
                        rescatadas[k] = p
                        atrasadas.append({"nombre": p["nombre"], "cuando": p["cuando"],
                                          "motivo": f["motivo"]})
                if not utiles and not (suyas and all(k[1] in con_dato for k in suyas)):
                    sin_datos.append(f)
            partes = {**rescatadas, **nuevas}           # lo nuevo siempre manda
            hay_fallo = bool(atrasadas or sin_datos)
            frenado = any("límite" in x["motivo"] for x in atrasadas + sin_datos)
            alm["datos"][clave] = {
                "ts": time.time(), "turno": turno, "cuando": cuando, "forzar": 0,
                "ttl": min(self.ttl, REINTENTO_FALLO_SEG) if hay_fallo and not frenado else self.ttl,
                "partes": partes, "val": fb.unir_partes(partes, self.vacio),
                "atrasadas": atrasadas, "sin_datos": sin_datos, "refrescando": False}
            return alm["datos"][clave]["val"]

    def _cargar(self, args):
        """Descarga y guarda. Si otra descarga de la MISMA clave ya está en curso (p. ej. el
        precalentado en paralelo), la espera en vez de repetir la llamada a Facebook."""
        alm = _swr_almacen()
        clave = (self.nombre,) + tuple(args)
        with alm["lock"]:
            e = self._lista(args)
            if e is not None:
                return e["val"]
            ev = alm["en_curso"].get(clave)
            dueno = ev is None
            if dueno:
                ev = alm["en_curso"][clave] = threading.Event()
        if not dueno:
            ev.wait(timeout=180)
            with alm["lock"]:
                e = self._lista(args)
            if e is not None:
                return e["val"]
            return self._cargar(args)          # cambió el día o pidieron refrescar: otra vez
        try:
            return self._traer(args)
        finally:
            with alm["lock"]:
                alm["en_curso"].pop(clave, None)
            ev.set()

    def __call__(self, *args):
        alm = _swr_almacen()
        with alm["lock"]:
            e = self._lista(args)
            lanzar = bool(e) and time.time() - e["ts"] >= e["ttl"] and not e["refrescando"]
            if lanzar:
                e["refrescando"] = True
        if e is not None:
            if lanzar:
                threading.Thread(target=self._traer, args=(args,), daemon=True).start()
            return copy.deepcopy(e["val"])
        return copy.deepcopy(self._cargar(args))

    def estado(self, *args):
        """Qué cuentas muestran datos anteriores y cuáles no tienen datos. No descarga."""
        with _swr_almacen()["lock"]:
            e = _swr_almacen()["datos"].get((self.nombre,) + tuple(args))
            return ((list(e["atrasadas"]), list(e["sin_datos"])) if e else ([], []))

    def quienes_faltan(self, *args):
        """Función que dice si a un ANUNCIO le falta el dato porque su cuenta falló y no hay
        nada guardado. Sirve para no confundir "Facebook no respondió" con "gastó 0"."""
        with _swr_almacen()["lock"]:
            e = _swr_almacen()["datos"].get((self.nombre,) + tuple(args))
            sin, con_dato = (e["sin_datos"], {act for _c, act in e["partes"]}) if e else ([], set())

        def falta(a):
            act = str(a.get("cuenta_id") or "")
            return act not in con_dato and any(
                x.get("todo") or x["act"] == act
                or (x["act"] is None and str(x["con"]) == str(a.get("conexion_id") or 0))
                for x in sin)
        return falta if sin else (lambda a: False)

    def clear(self, solo_fallidas=False):
        """Obliga a descargar de nuevo la próxima vez. NO borra los datos: si esa descarga
        falla, son los que se siguen mostrando."""
        alm = _swr_almacen()
        if not solo_fallidas:
            fb.olvidar_recientes()
        with alm["lock"]:
            if not solo_fallidas:
                alm["forzar"][self.nombre] = next(alm["turno"])
                return
            for k, e in alm["datos"].items():
                if k[0] == self.nombre and (e["atrasadas"] or e["sin_datos"]):
                    e["forzar"] = next(alm["turno"])


class _DeFoto:
    """Lo mismo que _CacheFB, pero de la única foto de Meta (foto.py), que es la que también usan
    las reglas, Telegram y FlujoChat. `leer(foto, desde, hasta)` saca las cifras. Las fechas que no
    caben en la foto (más de 31 días atrás) se piden aparte con `otra`."""

    def __init__(self, leer, fechas, otra):
        self.leer, self.fechas, self.otra = leer, fechas, otra

    def _rango(self, args):
        r = self.fechas(*args)
        return r if r and foto.cubre(*r) else None

    def falta(self, args):
        r = self._rango(args)
        return not foto.hay(r[0]) if r else self.otra.falta(args)

    def _cargar(self, args):
        r = self._rango(args)
        return foto.actual(r[0]) if r else self.otra._cargar(args)

    def __call__(self, *args):
        r = self._rango(args)
        return self.leer(foto.actual(r[0]), *r) if r else self.otra(*args)

    def estado(self, *args):
        return foto.estado() if self._rango(args) else self.otra.estado(*args)

    def quienes_faltan(self, *args):
        if not self._rango(args):
            return self.otra.quienes_faltan(*args)
        sin = foto.estado()[1]
        con_dato = {str(act) for _c, act in foto.actual()["partes"]}

        def falta(a):
            act = str(a.get("cuenta_id") or "")
            return act not in con_dato and any(
                x.get("todo") or x["act"] == act
                or (x["act"] is None and str(x["con"]) == str(a.get("conexion_id") or 0))
                for x in sin)
        return falta if sin else (lambda a: False)

    def clear(self, solo_fallidas=False):
        self.otra.clear(solo_fallidas)


def _nombres(items, maximo=4) -> str:
    """Nombres de cuentas sin repetir, listos para Markdown: "A, B y 2 más"."""
    vistos = list(dict.fromkeys(re.sub(r"([\\\\`*_\[\]$~<>])", r"\\\1", str(x["nombre"])) for x in items))
    extra = len(vistos) - maximo
    return ", ".join(vistos[:maximo]) + (f" y {extra} más" if extra > 0 else "")


def _por_motivo(items) -> str:
    """[{nombre, motivo}] en Markdown, juntando las cuentas con el mismo motivo:
    "**A, B:** motivo. **C:** otro motivo."."""
    grupos = {}
    for x in items:
        grupos.setdefault(x["motivo"], []).append(x)
    return " ".join(f"**{_nombres(v)}:** {m}." for m, v in grupos.items())


def _hora12(dt) -> str:
    """10:15 AM, igual que en FlujoChat."""
    return f"{dt.hour % 12 or 12}:{dt:%M} {'AM' if dt.hour < 12 else 'PM'}"


def _actualizar_ahora(todo=False):
    """Toma otra foto de Meta. La usan todas las pantallas, las reglas, Telegram y FlujoChat."""
    foto.tomar(a_fondo=True, max_edad=0 if todo else foto.MIN_SEG)
    _gasto_lifetime_cache.clear(solo_fallidas=not todo)
    _gasto_pais_cache.clear()


def _aviso_fb(llamadas, si_falta, reintento="Pulsa **Actualizar ahora** para reintentar.") -> str:
    """Aviso (Markdown) si Facebook no entregó algo de `llamadas` [(caché, args)]: qué cuentas
    usan datos anteriores y de qué hora, a cuáles no se les conoce el gasto, por qué, y qué
    hacer. `si_falta`: qué pasa en pantalla con las que no tienen datos. "" si todo está bien."""
    atrasadas, sin_datos = [], []
    for c, a in llamadas:
        atr, sin = c.estado(*a)
        atrasadas += atr
        sin_datos += sin
    if not (atrasadas or sin_datos):
        return ""
    ahora, txt = db.ahora(), []
    if sin_datos:
        txt.append(f"**Falta la cuenta {_nombres(sin_datos)}.** Facebook no respondió y no "
                   f"hay datos guardados que sirvan para estas fechas. {si_falta}")
    if atrasadas:
        mas_vieja = min(x["cuando"] for x in atrasadas)
        hora = ("" if mas_vieja.date() == ahora.date() else mas_vieja.strftime("%d/%m ")) + _hora12(mas_vieja)
        desde = "desde las" if len({x["cuando"] for x in atrasadas}) > 1 else "de las"
        txt.append(f"**Los datos de {_nombres(atrasadas)} son {desde} {hora}** "
                   f"({_fmt_hace(mas_vieja, ahora)}). Facebook no entregó unos más nuevos.")
    motivos = list(dict.fromkeys(x["motivo"] for x in atrasadas + sin_datos))
    txt.append(f"Motivo: {'; '.join(motivos[:3])}.")
    todo = " ".join(motivos)
    if "token" in todo or "permiso" in todo or "no devolvió sus cuentas" in todo:
        txt.append("Revisa esa conexión en **Configuración → Conectar Business**.")
    elif "límite" in todo:
        txt.append("Espera unos minutos. " + reintento)
    else:
        txt.append(reintento)
    txt.append("Compara con Meta antes de pausar o cambiar presupuestos.")
    return " ".join(txt)


def _insights_fb(date_preset: str, nivel: str = "ad", since: str = "", until: str = ""):
    """Insights de Facebook (gasto/CPM/conversaciones) por rango y nivel. Registra la
    hora de la última descarga COMPLETA (sin cuentas caídas)."""
    tr = {"since": since, "until": until} if (since and until) else None
    d = fb.descargar_insights(date_preset, nivel, time_range=tr)
    if not d["fallos"]:
        try:
            db.set_config("ultima_insights_ts", db.a_texto(db.ahora()))
        except Exception:
            pass
    return d


# Cifras por anuncio y gasto por día: salen de la foto. El acumulado de siempre (para "gasto desde
# el último cambio") y los rangos de más de 31 días se piden aparte.
_insights_cache = _DeFoto(
    foto.metricas,
    lambda preset, nivel="ad", since="", until="": (since, until) if since and until else fb._fechas(preset),
    _CacheFB("insights", _insights_fb, INSIGHTS_TTL))
_gasto_diario_cache = _DeFoto(foto.gasto_diario, fb._fechas, None)      # nunca pasa de 30 días
_gasto_lifetime_cache = _CacheFB("gasto_lifetime", lambda: fb.descargar_gasto_lifetime(),
                                 INSIGHTS_TTL, otro_dia=True)


def _cambiar_periodo_snapshot(ad_ids, nativo):
    """Cambia el período (presupuesto) de cada anuncio y guarda cuánto llevaba gastado en ese
    instante: así el gasto "desde el cambio" es exacto."""
    desde_cambio.guardar_acumulado({aid: db.cambiar_periodo(aid, nativo) for aid in ad_ids})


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
            _actualizar_ahora(todo=True)
        except Exception:
            pass
    if r["num_anuncios"]:
        st.toast(f"{r['num_anuncios']} anuncios de {r['num_cuentas']} cuenta(s)", icon=":material/check:")
    if _huerf:
        st.toast(f"Limpiadas {_huerf} cuenta(s)/anuncio(s) de conexiones eliminadas", icon=":material/delete_sweep:")
    if r["errores"]:
        st.error("Errores: " + "; ".join(r["errores"])[:300])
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
  <div class="acc-name">Ads Command Center</div>
</div>
"""


def sidebar_estado(pagina: str = "dashboard"):
    # Marca arriba a la izquierda (en todas las páginas); dentro de FlujoChat ya está la suya.
    if not _embebido_flujochat():
        st.sidebar.markdown(_BRAND_HTML, unsafe_allow_html=True)
    # Los filtros solo aplican al Dashboard (los botones de datos van arriba a la derecha).
    if pagina == "dashboard":
        sidebar_filtros()


# ---- Abierta desde un producto de FlujoChat (?producto=<id>) ----
# Todas las páginas muestran solo sus anuncios. Lo que es de todo el negocio (Configuración, gasto
# por país, cuadre de ventas) queda en «Todos».
_FC_TODOS = "todos"
_PAGINAS_PRODUCTO = ("dashboard", "graficos", "reglas", "actividad")


def _producto_fc():
    """{"nombre", "ids"} del producto elegido, o None si se ve todo el negocio. Al abrir desde
    un producto de FlujoChat es el de esa pestaña; se cambia con _elegir_producto_fc."""
    return st.session_state.get("_fc_producto") if _embebido_flujochat() else None


def _abierto_en_producto() -> bool:
    return _embebido_flujochat() and bool(st.session_state.get("_fc_lista"))


def _leer_producto_fc():
    """Se llama una vez por recarga, antes de dibujar. Si no se sabe cuáles son sus anuncios, la
    página se detiene: nunca se muestran los de todos como si fueran suyos."""
    pid = st.query_params.get("producto") or st.session_state.get("_fc_producto_id")
    if not _embebido_flujochat() or not pid:
        return
    st.session_state["_fc_producto_id"] = pid = str(pid)[:64]
    elegido = st.session_state.get("_fc_elegido") or pid
    try:
        propio = flujochat_source.anuncios_de_producto(pid)
        st.session_state["_fc_lista"] = {pid: propio["nombre"], **propio["otros"]}
        if elegido not in (pid, _FC_TODOS):
            try:
                propio = flujochat_source.anuncios_de_producto(elegido)
            except RuntimeError as e:      # se vuelve al de la pestaña, y se dice
                st.session_state["_fc_elegido"] = elegido = pid
                st.warning(f"No se pudo abrir ese producto. {e} Sigues en {_md(propio['nombre'])}.")
        st.session_state["_fc_producto"] = None if elegido == _FC_TODOS else propio
    except RuntimeError as e:
        st.error(f"No se pudieron separar los anuncios de este producto. {e}")
        st.button("Intentar otra vez", icon=":material/refresh:", type="primary", key="fc_reintentar")
        st.caption("Mientras tanto, los de todo el negocio están en **Todos → Anuncios**.")
        st.stop()


def _elegir_producto_fc():
    """Producto: el de la pestaña de FlujoChat, otro o todos. Sigue elegido en Gráficos y Reglas."""
    lista = st.session_state.get("_fc_lista") or {}
    propio = st.session_state.get("_fc_producto_id")
    opciones = [*lista, _FC_TODOS]
    actual = st.session_state.get("_fc_elegido") or propio
    st.session_state["f_producto_fc"] = actual if actual in opciones else propio

    def _cambio():
        st.session_state["_fc_elegido"] = st.session_state["f_producto_fc"]
        # Los filtros son nombres del producto anterior: en otro no existen.
        for k in ("f_business", "f_cuenta", "f_campana"):
            st.session_state[k] = []
        st.session_state["f_pais"] = "Todos"
    st.selectbox("Producto", opciones, key="f_producto_fc", on_change=_cambio,
                 format_func=lambda i: "Todos los productos" if i == _FC_TODOS else
                 f"{lista[i]} (esta pestaña)" if i == propio else lista[i])


def _fila_producto_fc():
    """El mismo selector en Gráficos, Reglas y Bitácora: siempre se ve de quién son las cifras."""
    if _abierto_en_producto():
        with st.columns([1, 2])[0]:
            _elegir_producto_fc()


def _del_producto(filas) -> list:
    """Solo los anuncios (o ventas) del producto abierto; sin producto, todos."""
    p = _producto_fc()
    return filas if p is None else [f for f in filas if str(f.get("ad_id")) in p["ids"]]


def _avisos_del_producto(avisos) -> list:
    p = _producto_fc()
    return avisos if p is None else [
        a for a in avisos if p["ids"].intersection(map(str, json.loads(a["ad_ids"] or "[]")))]


# Páginas de la app (para la navegación propia en el pie de la barra lateral).
_PAGINAS = {
    "dashboard": ("Dashboard", ":material/dashboard:"),
    "graficos": ("Gráficos", ":material/insights:"),
    "reglas": ("Reglas", ":material/rule:"),
    "actividad": ("Bitácora", ":material/history:"),
    "configuracion": ("Configuración", ":material/settings:"),
}


def _top_tabs(active: str, ancho: bool = True):
    """Pestañas grandes arriba: Dashboard | Gráficos | Reglas (misma letra de título).
    La activa se ve en tinta; las otras en gris y clicables para cambiar de vista.
    `ancho`: ocupan toda la fila (en el Dashboard la comparten con los botones de datos)."""
    st.markdown('<span class="toptabs-anchor"></span>', unsafe_allow_html=True)
    cols = st.columns([1.35, 1.35, 1.35, 2.65] if ancho else 3, vertical_alignment="bottom")
    for i, (key, label) in enumerate([("dashboard", "Dashboard"), ("graficos", "Gráficos"),
                                      ("reglas", "Reglas")]):
        with cols[i]:
            if key == active:
                st.markdown(f'<div class="toptab active">{label}</div>', unsafe_allow_html=True)
            elif st.button(label, key=f"toptab_{key}", use_container_width=True):
                st.session_state["_pagina"] = key
                st.rerun()
    if active != "dashboard":      # ahí va junto a Ver por y Estado
        _fila_producto_fc()


def _sidebar_nav(pagina: str):
    """Navegación al PIE de la barra lateral (Configuración abajo, como se pidió)."""
    if pagina == "dashboard" or not _embebido_flujochat():      # si no, no hay nada que separar
        st.sidebar.divider()
    for key, (label, icon) in _PAGINAS.items():
        if _producto_fc() and key not in _PAGINAS_PRODUCTO:
            continue
        if st.sidebar.button(label, icon=icon, use_container_width=True,
                             type="primary" if key == pagina else "secondary",
                             key=f"nav_{key}"):
            st.session_state["_pagina"] = key
            st.rerun()
    # Cerrar sesión (solo si hay contraseña configurada). Dentro de FlujoChat, la sesión es la
    # de FlujoChat.
    if config.APP_PASSWORD and not _embebido_flujochat():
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
    st.sidebar.markdown(f'<div class="acc-version sub" style="font-size:12px;color:var(--ter)">'
                        f'{APP_VERSION}</div>', unsafe_allow_html=True)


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


def sidebar_filtros():
    """Filtros globales que afectan al Dashboard (se guardan en session_state).
    En el sidebar: Buscar, Rango de fechas y un expander 'Filtros' con el resto.
    (Ver por / Estado están arriba en el Dashboard.)"""
    if not _embebido_flujochat():      # ahí no hay marca que separar
        st.sidebar.divider()
    st.sidebar.text_input("Buscar", key="f_buscar", placeholder="Nombre o ID",
                          help="Busca por fragmento en el nombre del anuncio, conjunto, "
                               "campaña o el ID. Ej: 'BOLIS' encuentra '[18/8] p6 BOLIS'.")
    st.sidebar.selectbox("Rango de fechas",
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

    # Las descargas empiezan AQUÍ y no antes: tras un reinicio del servidor, el navegador
    # devuelve el rango elegido justo al dibujar el selector. Antes de eso la app solo ve
    # "Hoy": esperaba unos datos que nadie pidió y luego bajaba los del rango real de a uno.
    hueco_carga = st.empty()      # siempre está: así lo de abajo no cambia de sitio
    if _hay_conexion_fb():
        _precalentar_fb(_llamadas_dashboard(*_rango_actual(db.ahora())[:3]), avisar=hueco_carga)

    todos = _del_producto(db.obtener_anuncios(solo_activos=False))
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
        | {_alias_conexion(c["id"], conexiones) for c in conexiones
           if c.get("activo") and not _producto_fc()})
    cuentas = sorted({(a.get("cuenta_nombre") or "—") for a in todos})
    paises = sorted({(a.get("cuenta_pais") or "—") for a in todos})
    campanas = sorted({a.get("campaign_nombre") for a in todos if a.get("campaign_nombre")})
    # Cuenta cuántos filtros hay activos, para mostrarlo en el título del expander.
    n_act = sum(bool(st.session_state.get(k)) for k in
                ("f_business", "f_cuenta", "f_campana")) \
        + (1 if st.session_state.get("f_pais", "Todos") not in ("Todos", None) else 0)
    # Filtro rápido: mostrar solo los anuncios en vigilancia.
    n_vig = len(_del_producto([{"ad_id": i} for i in _get_vigilados()]))
    st.sidebar.toggle(f"Solo en vigilancia ({n_vig})", key="f_solo_vig",
                      help="Muestra únicamente los anuncios que tienes marcados en vigilancia.")
    titulo = f"Filtros ({n_act})" if n_act else "Filtros"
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
        st.selectbox("País", ["Todos"] + paises, key="f_pais")
        # Se llena al final, cuando llegue el gasto por país: aquí frenaría toda la página.
        st.session_state["_hueco_pais"] = None if _producto_fc() else st.container()


def _resumen_pais():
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
_es_activo = reglas.es_activo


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


class _Cifras:
    """Gasto, ventas e ingresos (en USD) de un grupo de anuncios. La tabla y el cuadro de
    totales usan este mismo cálculo, para que no se contradigan."""

    def __init__(self, insights, ventas_agg, ahora, falta_gasto):
        self.insights, self.ventas_agg = insights, ventas_agg
        self.ahora, self.falta_gasto = ahora, falta_gasto
        self._tasas, self._desde = {}, None
        # Moneda en la que vienen las ventas (Excel/Supabase): 'auto' = la de la cuenta.
        self.moneda_ventas = db.get_config("moneda_ventas", "auto")
        # Fuente de ventas del dashboard: excel / gsheets / supabase / todas / meta.
        self.fuente = db.get_config("fuente_ventas", "todas")
        # ¿Hay conexión activa a Facebook? Si la hay, el gasto es el REAL de Meta y un
        # anuncio sin entrega en el período gasta 0 (no se estima, para no inflarlo).
        try:
            self.hay_conexion = bool(fb.SDK_DISPONIBLE and fb._conexiones_efectivas())
        except Exception:
            self.hay_conexion = False

    def tasa(self, moneda):
        """Tipo de cambio a USD (todo se muestra en dólares)."""
        moneda = (moneda or "USD").upper()
        if moneda not in self._tasas:
            self._tasas[moneda] = fx.tasa_a_usd(moneda)
        return self._tasas[moneda]

    def ing_usd(self, por_moneda, fallback):
        """Convierte un desglose {moneda: total_nativo} a USD usando la tasa de CADA
        moneda. Las ventas cuya moneda quedó desconocida ('?') usan `fallback` (la
        moneda de la cuenta o la configurada). Cada venta se convierte con SU moneda."""
        tot = 0.0
        for mon, val in (por_moneda or {}).items():
            tot += val * self.tasa(fallback if mon == "?" else mon)
        return tot

    def desde(self, anuncios):
        """Ventas y gasto de cada anuncio desde su último cambio (ver desde_cambio.py). Se
        calcula una sola vez, con todos los anuncios de la primera llamada."""
        if self._desde is None:
            nadie = {"acumulado": {}, "diario": {}, "fa": lambda a: True, "fd": lambda a: True}
            if self.hay_conexion:
                nadie = {"acumulado": _gasto_lifetime_cache(), "diario": _gasto_diario_cache("last_7d"),
                         "fa": _gasto_lifetime_cache.quienes_faltan(),
                         "fd": _gasto_diario_cache.quienes_faltan("last_7d")}
                # Vacío del todo = no hubo respuesta, no que nadie haya gastado.
                for k, f in (("acumulado", "fa"), ("diario", "fd")):
                    if not nadie[k]:
                        nadie[f] = lambda a: True
            self._desde = desde_cambio.calcular(
                anuncios, nadie["acumulado"], nadie["diario"],
                (self.ahora - timedelta(days=6)).strftime("%Y-%m-%d"), nadie["fa"], nadie["fd"],
                self.tasa, lambda pm, moneda: self.ing_usd(
                    pm, moneda if self.moneda_ventas == "auto" else self.moneda_ventas),
                self.ahora, self.fuente if self.fuente != "meta" else "todas")
        return self._desde

    def grupo(self, ads, estimar=lambda a: True):
        """Cifras de `ads`, que deben ser de la misma moneda. `estimar(anuncio)`: si se le
        puede estimar el gasto cuando no hay conexión a Facebook."""
        # Moneda de la cuenta del grupo y tipo de cambio a USD.
        moneda = ads[0].get("cuenta_moneda") or "USD"
        rate_c = self.tasa(moneda)
        moneda_v = moneda if self.moneda_ventas == "auto" else self.moneda_ventas
        rate_v = self.tasa(moneda_v)

        # Insights vienen SIEMPRE a nivel anuncio (una sola llamada) y se SUMAN por
        # grupo (conjunto/campaña) aquí en Python -> cambiar de vista es instantáneo
        # y no dispara llamados nuevos a Facebook.
        ins = _agregar_insights([x["ad_id"] for x in ads], self.insights)

        # Fuente de ventas: tus fuentes (ya filtradas en ventas_agg) o Meta (pixel).
        if self.fuente == "meta":
            num = int(ins.get("compras") or 0)
            ingresos_nat = float(ins.get("compras_valor") or 0.0)
            ingresos = ingresos_nat * rate_c  # compras de Meta vienen en moneda de la cuenta
        else:
            ventas = [self.ventas_agg.get(x["ad_id"], {}) for x in ads]
            num = sum(v.get("num_ventas", 0) for v in ventas)
            ingresos_nat = sum(v.get("ingreso_total", 0.0) for v in ventas)
            # Cada venta se convierte con SU moneda (país). moneda_v es el respaldo
            # para las ventas cuya moneda no se pudo determinar ('?').
            por_moneda = {}
            for v in ventas:
                for mon, val in (v.get("por_moneda") or {}).items():
                    por_moneda[mon] = por_moneda.get(mon, 0.0) + val
            ingresos = (self.ing_usd(por_moneda, moneda_v) if por_moneda
                        else ingresos_nat * rate_v)  # -> USD

        # Equivalente en pesos colombianos (COP) del ingreso, como referencia bajo el
        # valor en USD. Solo para ventas propias (Supabase/Sheets), no para Meta.
        rate_cop = self.tasa("COP") or 0.0
        ingresos_cop = (ingresos / rate_cop
                        if (self.fuente != "meta" and rate_cop and ingresos) else None)

        spend_nat = ins.get("spend")
        if spend_nat is not None:
            gasto_nat = spend_nat
        elif self.hay_conexion:
            # Con conexión activa: sin fila de insights = sin entrega = gasto 0.
            # (Antes se estimaba desde el presupuesto e inflaba el total.)
            gasto_nat = 0.0
        else:
            # Sin conexión a Facebook: mostramos un gasto estimado desde el presupuesto.
            gasto_nat = sum((calculos.metricas_periodo_actual(x["ad_id"], self.ahora) or {}).get(
                "gasto_estimado", 0.0) for x in ads if estimar(x))
        return {
            "moneda": moneda, "rate_c": rate_c, "moneda_v": moneda_v, "ins": ins,
            "num": num, "ingresos_nat": ingresos_nat, "ingresos": ingresos,
            "ingresos_cop": ingresos_cop, "conv": ins.get("conversaciones"),
            "gasto_nat": gasto_nat, "gasto": gasto_nat * rate_c,
            # La cuenta falló y no hay nada guardado: el gasto NO es 0, no se conoce (se ve "—").
            "sin_gasto": self.hay_conexion and any(
                str(x["ad_id"]) not in self.insights and self.falta_gasto(x) for x in ads)}

    def por_cuenta(self, anuncios):
        """Las cifras sumadas por cuenta, para el cuadro de totales. No arma las filas de la
        tabla (períodos, gráficas…): sumar toda la historia de anuncios sería muy lento."""
        cuentas = {}
        for a in anuncios:
            cuentas.setdefault((a.get("cuenta_id"), a.get("cuenta_moneda")), []).append(a)
        # Un anuncio apagado no gasta: sin conexión, solo se estima el gasto de los activos.
        return [self.grupo(ads, estimar=_es_activo) for ads in cuentas.values()]


def _construir_filas(anuncios, nivel, cifras):
    insights, ahora = cifras.insights, cifras.ahora
    hay_conexion, _ing_usd = cifras.hay_conexion, cifras.ing_usd

    # Facturación diaria por anuncio de los últimos 7 días (una sola consulta),
    # para el mini gráfico de barras "salud/facturación 7d" de cada fila.
    _dias7 = [(ahora - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(6, -1, -1)]
    _diario7 = db.ingresos_diarios_por_ad(ahora - timedelta(days=7))
    # Gasto diario por anuncio (Facebook) para dibujar la LÍNEA de gasto sobre las
    # barras. Vacío si no hay conexión; se cachea aparte (una llamada por cuenta).
    _gastodia7 = _gasto_diario_cache("last_7d") if hay_conexion else {}
    # Anuncios cuya cuenta falló en esa descarga: ahí "no aparece" no significa 0.
    _falta7 = _gasto_diario_cache.quienes_faltan("last_7d")

    # Número y origen de cada conjunto: los anuncios copiados dentro de uno no lo traen.
    _numero_conj = {a.get("adset_id"): {
        "numero": a.get("whatsapp") or "", "fuente": a.get("wa_fuente") or "",
        "motivo": a.get("wa_motivo") or "", "alerta": a.get("wa_alerta") or ""}
        for a in sorted(anuncios, key=lambda a: bool(a.get("whatsapp")))}
    _copias = {a.get("adset_id") for a in anuncios if a.get("es_copia")}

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
        v = cifras.grupo(ads)
        ins, rate_c, moneda_cuenta, moneda_v = v["ins"], v["rate_c"], v["moneda"], v["moneda_v"]
        num, ingresos, ingresos_nat = v["num"], v["ingresos"], v["ingresos_nat"]
        gasto, gasto_nat = v["gasto"], v["gasto_nat"]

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

        # Datos "desde la última modificación de presupuesto".
        ad_ids_grupo = [x["ad_id"] for x in ads]
        ab = db.periodo_abierto(rep["ad_id"])
        inicio_mod = db.a_fecha(ab["hora_inicio"]) if ab else None
        mod = desde_cambio.sumar(cifras.desde(anuncios).get(str(i)) for i in ad_ids_grupo)
        gasto_mod = mod["gasto"] if mod else None
        gmod_es_real = not (mod and mod["aprox"])
        if gasto_mod is None and inicio_mod and not hay_conexion:
            # Sin conexión a Facebook: estimado con el presupuesto, como el resto de la tabla.
            mins = max(0.0, (ahora - inicio_mod).total_seconds() / 60.0)
            gasto_mod = float(ab["presupuesto"]) / config.MINUTOS_POR_DIA * mins * rate_c
            gmod_es_real = False
        imod_usd = mod["ingresos"] if mod else 0.0
        ventas_mod = mod["ventas"] if mod else 0
        roas_mod = (imod_usd / gasto_mod) if gasto_mod else 0.0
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
        gasto7 = [] if not _gastodia7 or any(map(_falta7, ads)) else None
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
            "ingresos_cop": v["ingresos_cop"],
            "ganancia": ingresos - (gasto or 0.0), "roas": roas,
            "sin_gasto": v["sin_gasto"], "estimado": spend is None and not hay_conexion,
            "creado": rep.get("fecha_creacion"), "ult_mod": inicio_mod,
            "num_cambios": _ncambios, "ult_mod_ts": _ultmod_ts,
            "roas_mod": roas_mod, "ingresos_mod": imod_usd,
            "gasto_mod": gasto_mod, "ventas_mod": ventas_mod,
            "utilidad_mod": None if gasto_mod is None else imod_usd - gasto_mod,
            "gmod_es_real": gmod_es_real,
            "conv": ins.get("conversaciones"),
            "impresiones": ins.get("impressions"), "clics": ins.get("clicks"),
            "spend_nat": spend_nat, "compras_meta": ins.get("compras"),
            "compras_valor_meta": ins.get("compras_valor"),
            "costo_conv": costo_conv, "costo_conv_nat": costo_conv_nat,
            # datos para acciones (modificar presupuesto / duplicar / prender-apagar)
            "ad_rep": rep["ad_id"], "ad_ids": [x["ad_id"] for x in ads],
            "adset_rep": rep.get("adset_id"), "conjunto": rep.get("adset_nombre"),
            "whatsapp": sorted({_numero_conj[x.get("adset_id")]["numero"] for x in ads}),
            "wa": [_numero_conj[i] for i in dict.fromkeys(x.get("adset_id") for x in ads)],
            "es_copia": any(x.get("adset_id") in _copias for x in ads),
            "conjuntos": len({x.get("adset_id") for x in ads}),
            "conexion_id": rep.get("conexion_id"),
            "budget_obj_id": rep.get("budget_obj_id") or rep.get("adset_id"),
            "budget_nivel": rep.get("budget_nivel") or "adset",
            "cuenta_id": rep.get("cuenta_id"), "cuenta_nombre": rep.get("cuenta_nombre"),
            "status_obj_id": status_obj, "status_nivel": nivel,
            "marca": {"id": str(gkey), "ads": [str(x["ad_id"]) for x in ads], "activos": activos,
                      "estados": [str(x.get("effective_status") or "") for x in ads]},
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
    """Monto de la tabla, sin repetir la moneda (la tabla dice arriba que todo va en US$).
    `sub` = línea pequeña opcional ya formateada (p. ej. el equivalente en pesos)."""
    big = f'<div class="big {cls}">{_num(usd) if usd is not None else "—"}</div>'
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
#     debajo se muestra el equivalente en la moneda que el usuario elija. Con USD (la
#     opción inicial) no se repite el mismo monto debajo.
#     soles = PEN · chi = CLP · ven = VES ---
_MONEDAS_SUBTITULO = ["USD", "MXN", "COP", "VES", "CLP", "PEN"]
# Clave nueva (antes "moneda_subtitulo"): así todos empiezan en USD, sin heredar el COP guardado.
_CONF_EQUIVALENTE = "moneda_equivalente"
_DEC_MONEDA = {"MXN": 2, "COP": 0, "VES": 2, "CLP": 0, "PEN": 2}


def _moneda_subtitulo():
    m = db.get_config(_CONF_EQUIVALENTE, "USD")
    return m if m in _MONEDAS_SUBTITULO else "USD"


def _fmt_local(monto, dec):
    """Formato latino: miles con punto y decimales con coma. Ej. 1.234,56 / 45.000."""
    if dec <= 0:
        return f"{int(round(monto)):,}".replace(",", ".")
    ent, _, fr = f"{monto:,.{dec}f}".partition(".")
    return ent.replace(",", ".") + "," + fr


def _sub_local(usd, cod=None):
    """Subtítulo con el equivalente del valor en USD en la moneda elegida. Devuelve None
    si no hay valor, si no hay tipo de cambio o si se eligió USD (ya es el valor grande)."""
    if usd in (None, ""):
        return None
    cod = cod or _moneda_subtitulo()
    if cod == "USD":
        return None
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
        # cutoff = ayer 00:00, hasta = hoy 00:00. facebook_api lo pide con el calendario de la
        # operación, no con el de cada cuenta: gasto y ventas cubren las mismas horas.
        return "yesterday", "", "", medianoche - timedelta(days=1), medianoche
    if rango_lbl == "Este mes":
        return "this_month", "", "", medianoche.replace(day=1), manana
    RANGO = {
        "Últimos 7 días": ("last_7d", medianoche - timedelta(days=6)),
        "Últimos 30 días": ("last_30d", medianoche - timedelta(days=29)),
        "Máximo": ("maximum", None),
    }
    dp, cut = RANGO.get(rango_lbl, ("today", medianoche))
    # Tope superior = mañana 00:00 (excepto Máximo): descarta ventas con fecha futura.
    tope = None if rango_lbl == "Máximo" else manana
    return dp, "", "", cut, tope


_gasto_pais_cache = _CacheFB(
    "gasto_pais",
    lambda date_preset, since="", until="": fb.descargar_gasto_por_pais(
        date_preset, {"since": since, "until": until} if (since and until) else None),
    900, vacio=list)


def _llamadas_dashboard(date_preset, since, until):
    """Las 4 descargas de Facebook que necesita el Dashboard para un rango."""
    return [(_gasto_pais_cache, (date_preset, since, until)),
            (_insights_cache, (date_preset, "ad", since, until)),
            (_gasto_diario_cache, ("last_7d",)),
            (_gasto_lifetime_cache, ())]


def _precalentar_fb(llamadas, esperar=True, avisar=None):
    """Descarga EN PARALELO las que aún no estén guardadas. Antes iban una tras otra
    (país 4,9 s + insights 6,4 s + 7 días 4,6 s + acumulado 8,2 s ≈ 24 s); en paralelo
    tarda lo que la más lenta. El gasto por país no se espera: va al final de la página.
    `avisar`: hueco de la página donde se dice que se están buscando las cifras."""
    from concurrent.futures import ThreadPoolExecutor
    faltan = [(c, a) for c, a in llamadas if c.falta(a)]
    if not faltan:
        return []
    ex = ThreadPoolExecutor(max_workers=len(faltan))
    futs = [(c, ex.submit(c._cargar, a)) for c, a in faltan]
    ex.shutdown(wait=False)
    if esperar:
        _esperar_futuros([f for c, f in futs if c is not _gasto_pais_cache], avisar)
    return [f for _c, f in futs]


def _esperar_futuros(futs, avisar=None,
                     texto="Buscando en Facebook las cifras de estas fechas…"):
    """Espera las descargas sin trabar la página: si cambias otra vez las fechas o tocas un
    botón, Streamlit puede cortar aquí y atenderte (la descarga sigue por detrás)."""
    from concurrent.futures import wait
    if not futs:
        return
    if avisar is None:
        wait(futs)
        return
    while wait(futs, timeout=0.25).not_done:
        avisar.info(texto, icon=":material/sync:")
    avisar.empty()


def _hay_conexion_fb():
    try:
        return bool(fb.SDK_DISPONIBLE and fb._conexiones_efectivas())
    except Exception:
        return False


@st.cache_resource(show_spinner=False, ttl=6 * 3600)
def _preparar_hoy():
    """Cada 6 horas, si alguien entra, deja listos por detrás los datos de "Hoy" (el rango con el que
    abre toda sesión nueva). Se llama en el login, para que al entrar ya estén, y al TERMINAR
    de dibujar una página: así no compite con las descargas del rango que se está viendo."""
    if _hay_conexion_fb():
        def tarea():
            _precalentar_fb(_llamadas_dashboard("today", "", ""))
        threading.Thread(target=tarea, daemon=True).start()
    return True


def seccion_por_pais():
    """Gasto (de Facebook) y facturación (si las ventas traen país) por país."""
    ahora = db.ahora()
    date_preset, since, until, cutoff, hasta = _rango_actual(ahora)

    st.subheader("Rendimiento por país")
    if _hay_conexion_fb():
        hueco = st.empty()
        _esperar_futuros(_precalentar_fb([(_gasto_pais_cache, (date_preset, since, until))],
                                         esperar=False), hueco, "Buscando el gasto por país…")

    # Gasto por país (breakdown de Facebook) -> USD
    gasto = {}
    for r in _gasto_pais_cache(date_preset, since, until):
        nombre = fb.pais_nombre(r["country"])
        gasto[nombre] = gasto.get(nombre, 0.0) + r["spend"] * fx.tasa_a_usd(r["moneda"])
    aviso = _aviso_fb([(_gasto_pais_cache, (date_preset, since, until))],
                      "Falta en esta tabla.") if _hay_conexion_fb() else ""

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

    if aviso:
        st.caption(aviso)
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
    st.dataframe(df.style.format({"Gasto (USD)": _num, "Facturación (USD)": _num,
                                  "Ganancia (USD)": _num, "ROAS": _x}),
                 use_container_width=True, hide_index=True)
    if not ingresos:
        st.caption("Solo se ve el gasto por país. Para ver la **facturación por país**, agrega el "
                   "país a tus ventas (columna 'Pais' en el Excel o mapea la columna en Supabase).")


def _seccion_ia(filas, contexto):
    """Asistente de IA tipo chat, al final del Dashboard."""
    with st.expander("Pregúntale a la IA sobre tus anuncios", expanded=False):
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


def _anuncios_vigentes() -> list:
    """Todos los anuncios, sin los HUÉRFANOS: los de una conexión (business) que ya se
    eliminó. (ENV = conexion_id NULL/0 siempre válido.) Así no aparecen cuentas fantasma."""
    conexiones = {str(c["id"]) for c in db.obtener_conexiones()}
    return [a for a in _del_producto(db.obtener_anuncios(solo_activos=False))
            if a.get("conexion_id") in (None, 0, "0") or str(a.get("conexion_id")) in conexiones]


def _filtro_producto(clasif) -> list:
    """Filtro «Producto» del Dashboard. Devuelve los ids elegidos ([] = todos)."""
    if not clasif.productos:
        st.multiselect("Producto", [], key="f_prod_vacio", disabled=True,
                       placeholder="Créalos en Configuración",
                       help="En **Configuración → Productos** escribes tus productos y las "
                            "palabras que usas en el nombre de sus campañas.")
        return []
    ids = [p["id"] for p in clasif.productos] + [catalogo.SIN]
    if "f_prod" in st.session_state:      # por si borraste uno que estaba elegido
        st.session_state["f_prod"] = [i for i in st.session_state["f_prod"] if i in ids]
    elegidos = st.multiselect(
        "Producto", ids, key="f_prod", format_func=clasif.nombre,
        placeholder="Todos los productos",
        help="Se reconoce por el nombre de la campaña. Puedes elegir varios. La lista se edita "
             "en **Configuración → Productos**.")
    # Elegirlos todos es lo mismo que no filtrar (si no, saldrían del total las ventas sin ID).
    return [] if len(elegidos) == len(ids) else elegidos


def seccion_vista_general():
    ahora = db.ahora()
    todos = _anuncios_vigentes()
    clasif = catalogo.Clasificador(todos)

    # Ver por, Estado y Producto ARRIBA (Buscar, Rango y demás filtros están en el sidebar).
    ct1, ct2, ct3 = st.columns([2.2, 1.6, 1.6])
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
    suyo = _producto_fc()
    with ct3:
        if _abierto_en_producto():
            productos_sel = []
            _elegir_producto_fc()
        else:
            productos_sel = _filtro_producto(clasif)
    nivel = _NIVELES.get(nivel_lbl, "adset")

    filtro = st.session_state.get("f_estado") or "Activos"
    rango_lbl = st.session_state.get("f_rango", "Hoy")
    cuentas_sel = st.session_state.get("f_cuenta", []) or []
    business_sel = st.session_state.get("f_business", []) or []
    pais_sel = st.session_state.get("f_pais", "Todos")

    date_preset, since, until, cutoff, hasta_dt = _rango_actual(ahora)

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
    if productos_sel:
        anuncios = [a for a in anuncios if clasif.de(a) in productos_sel]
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

    if suyo and not todos:
        st.info(f"**{_md(suyo['nombre'])}** todavía no tiene anuncios. Aparecen aquí cuando le "
                "escribe gente que llega por ellos.")
        return
    if not anuncios:
        st.info("No hay datos para este filtro. Cambia los filtros o pulsa **Recargar Facebook** "
                "para traer los anuncios de Facebook.")
        return

    # Insights SIEMPRE a nivel anuncio (una sola llamada, reutilizable en todas las
    # vistas); se agregan por conjunto/campaña en Python.
    insights = _insights_cache(date_preset, "ad", since, until)
    fuente = db.get_config("fuente_ventas", "todas")
    ventas_agg = db.ventas_agg_por_ad(cutoff, hasta_dt,
                                      fuente if fuente != "meta" else "todas")
    cifras = _Cifras(insights, ventas_agg, ahora,
                     _insights_cache.quienes_faltan(date_preset, "ad", since, until))
    # El cuadro de totales suma encendidos Y apagados: un anuncio que apagaste hoy también
    # gastó y vendió hoy. "Estado" solo elige qué filas se ven en la tabla.
    totales = cifras.por_cuenta(anuncios)
    # Sin filtros, el total es TODO lo que gastó: también los anuncios que ya no salen en la lista.
    # Es la misma suma que hacen FlujoChat, las reglas y Telegram.
    acota = bool(suyo or business_sel or cuentas_sel or campanas_sel or productos_sel
                 or pais_sel != "Todos" or q or st.session_state.get("f_solo_vig"))
    conocidos = {str(a["ad_id"]) for a in todos}
    if not acota:
        fuera = [m for i, m in insights.items() if str(i) not in conocidos and m.get("usd")]
        if fuera:
            totales.append({"gasto": sum(m["usd"] for m in fuera), "ingresos": 0.0, "num": 0,
                            "conv": sum(m["conversaciones"] for m in fuera), "sin_gasto": False})
    # Utilidad desde el último cambio: la suma de los encendidos, cada uno desde el suyo.
    por_ad = cifras.desde(anuncios) if anuncios else {}
    desde = [por_ad[str(a["ad_id"])] for a in anuncios if _es_activo(a) and str(a["ad_id"]) in por_ad]
    if filtro != "Todos":
        anuncios = [a for a in anuncios if _es_activo(a) == (filtro == "Activos")]
    filas = _construir_filas(anuncios, nivel, cifras)
    if clasif.productos and not suyo:      # dentro de un producto todos son suyos
        de_anuncio = {a["ad_id"]: clasif.nombre(clasif.de(a)) for a in anuncios}
        for f in filas:
            f["producto"] = de_anuncio[f["ad_rep"]]

    # Las ventas sin anuncio conocido (llegaron sin ID, o el suyo ya no está en la lista) también
    # suman en el total. No se sabe de qué campaña, cuenta o país son: con un filtro de esos no
    # cuentan, porque inflarían su ganancia. Con solo Business, cuentan las fuentes de ese Business.
    sin_adid = None
    if fuente != "meta" and (not acota or business_sel and not (
            suyo or cuentas_sel or campanas_sel or productos_sel or pais_sel != "Todos" or q
            or st.session_state.get("f_solo_vig"))):
        from collections import Counter
        moneda_v = db.get_config("moneda_ventas", "auto") or "auto"
        if moneda_v == "auto":
            monc = Counter((a.get("cuenta_moneda") or "USD") for a in todos)
            moneda_v = monc.most_common(1)[0][0] if monc else "USD"
        if business_sel:
            mapa_biz = _business_por_fuente()
            sueltas = [d for fnt, d in db.ventas_sin_adid_por_fuente(cutoff, hasta_dt).items()
                       if set(mapa_biz.get(fnt) or []) & set(business_sel)]
        else:
            sueltas = [d for i, d in ventas_agg.items() if str(i or "").strip() not in conocidos]
        sa_num = sum(int(d.get("num") or d.get("num_ventas") or 0) for d in sueltas)
        if sa_num:
            sin_adid = {"num": sa_num, "ingreso_usd": sum(
                val * fx.tasa_a_usd(moneda_v if mon == "?" else mon)
                for d in sueltas for mon, val in (d.get("por_moneda") or {}).items())}

    # Si Facebook falló, se dice ANTES de las cifras: de eso dependen las decisiones.
    aviso = _aviso_fb([(_insights_cache, (date_preset, "ad", since, until))],
                      "Sus filas muestran «—», y la ganancia y el ROAS totales **no están completos**.") if _hay_conexion_fb() else ""
    if aviso:
        st.warning(aviso)
    if fb.ZONAS_SIN_HORA:
        st.warning("Facebook no entregó el gasto por hora de "
                   + ", ".join(sorted(set(fb.ZONAS_SIN_HORA.values()))[:5])
                   + ". Su día empieza a otra hora que el tuyo, así que su gasto de hoy **puede "
                   "no coincidir** con tus ventas de hoy.")
    fechas = rango_lbl
    if since:       # calendario: las fechas elegidas (hasta_dt es el día siguiente al último)
        fechas = " a ".join(dict.fromkeys(
            d.strftime("%d/%m/%Y") for d in (cutoff, hasta_dt - timedelta(days=1))))
    _render_totales(totales, sin_adid, fechas, desde=desde, con_filtros=acota)
    if fuente == "todas" and not suyo:
        for fnt, d in db.ventas_que_no_suman(cutoff, hasta_dt).items():
            usd = sum(v * fx.tasa_a_usd("USD" if m == "?" else m) for m, v in d["por_moneda"].items())
            st.caption(f"Aparte hay {d['num']} venta(s) de {fnt} por {_usd(usd)} que no "
                       "se suman aquí ni en el Resumen.")

    if suyo:
        st.caption("Aquí cuentan las ventas que llegaron por sus anuncios. Las que llegaron sin "
                   "anuncio se suman en el Dashboard del producto.")

    # Solo mostramos aviso si Facebook frenó (el gasto puede quedar corto). La frescura
    # rutinaria del gasto ya no se muestra (ruido); el botón ↻ Actualizar la refresca.
    if not aviso and _hay_conexion_fb():
        otro = _aviso_fb([(_gasto_diario_cache, ("last_7d",)), (_gasto_lifetime_cache, ())],
                         "Puede faltar en el gráfico de 7 días y en «desde el último cambio».")
        if otro:
            st.caption(otro)
        elif fb._throttled_reciente():
            st.caption("Facebook frenó hace poco: la lista de anuncios y sus presupuestos pueden "
                       "tardar en ponerse al día.")

    if not suyo:
        _cuadre_ventas(todos, ventas_agg, filas, rango_lbl, cutoff, hasta_dt)

    # La IA se renderiza al FINAL del dashboard (pagina_dashboard); aquí solo guardamos
    # los datos ya calculados para que los use.
    st.session_state["_ia_filas"] = filas
    st.session_state["_ia_contexto"] = (
        f"Vista por: {nivel_lbl} · estado: {filtro} · rango: {rango_lbl} · "
        f"{len(filas)} elementos · montos en USD"
        + (f" · AVISO, no saques conclusiones del gasto, la ganancia ni el ROAS de esas cuentas: {aviso}"
           if aviso else ""))

    if not insights and not aviso:
        st.info("El **gasto**, CPM y conversaciones vienen de Facebook. Aún no se ven porque no "
                "hay conexión activa: agrega un token en **Configuración → Conectar Business** y pulsa "
                "**Recargar Facebook**. Mientras tanto el gasto es estimado.")

    if not filas:
        st.info(f"No hay anuncios {filtro.lower()} con estos filtros. El cuadro de arriba suma "
                "encendidos y apagados. Para verlos en la tabla, elige **Todos** en Estado.")
        return
    filas = _ordenar_filas(filas)
    for k in st.session_state.pop("_desmarcar", []):
        if st.session_state.get(k):
            st.session_state[k] = False
    st.markdown(_TABLA_CSS, unsafe_allow_html=True)
    _barra_acciones_conjunto(filas)
    # Contenedor con key -> clase .st-key-tabla_ads. En computador, si no cabe, se desliza
    # de lado; en celular cada fila es una línea: nombre, Gasto y ROAS (ver _TABLA_CSS).
    filas_pag, pag, paginas, total, tam = _paginar(filas, nivel)
    nota = "Montos en US$"
    if paginas > 1:
        ini = (pag - 1) * tam
        nota += f" · Mostrando {ini + 1}–{ini + len(filas_pag)} de {total}"
    with st.container(key="tabla_nota"):
        st.caption(nota)
    # Solo celular: muestra la casilla de cada fila para cambiar varias a la vez. Lo demás
    # (cifras, gráfica, presupuesto, duplicar, encender) sale al tocar la fila.
    with st.container(key="solo_movil"):
        st.toggle("Seleccionar", key="movil_seleccionar")
    st.session_state["_marcas"] = [f["marca"] for f in filas_pag]
    _marcas_vivas()
    with st.container(key="tabla_ads"):
        _render_lista_nativa(filas_pag, nivel)
    _controles_pagina(pag, paginas, total)


# Paginación de la tabla. Sin ella, "Apagados" (o "Todos") dibujaba TODOS los anuncios
# de la historia: cientos de filas con casilla, interruptor, 3 botones y mini gráfico.
# El navegador tardaba más de un minuto en pintarlas y, mientras tanto, ningún botón
# respondía (Info, Presupuesto, Duplicar, el interruptor). Los totales de arriba no
# dependen de la página ni de "Estado"; aquí solo se eligen las filas que se dibujan.
_TAMANOS_PAGINA = [25, 50, 100]


def _paginar(filas, nivel):
    total = len(filas)
    tam = st.session_state.get("tabla_tam", _TAMANOS_PAGINA[0])
    firma = (nivel, st.session_state.get("f_estado"),
             tuple(st.session_state.get("f_prod") or ()), total, tam)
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
    if c[0].button("Anterior", icon=":material/chevron_left:", key="pag_ant", disabled=pag <= 1, use_container_width=True):
        st.session_state["tabla_pag"] = pag - 1
        st.rerun()
    if c[1].button("Siguiente", icon=":material/chevron_right:", key="pag_sig", disabled=pag >= paginas, use_container_width=True):
        st.session_state["tabla_pag"] = pag + 1
        st.rerun()
    c[2].markdown(f"<div class='pag-txt'>Página {pag} de "
                  f"{paginas} · {total} filas</div>", unsafe_allow_html=True)
    c[3].selectbox("Filas por página", _TAMANOS_PAGINA, key="tabla_tam")


# Columnas ordenables: etiqueta -> (clave del dato, es_texto)
_COLS_SORT = {
    "nombre": ("nombre", True), "presupuesto": ("presupuesto", False),
    "gasto": ("gasto", False), "cpm": ("cpm", False), "num": ("num", False),
    "ingresos": ("ingresos", False), "ganancia": ("ganancia", False),
    "roas": ("roas", False), "conv": ("conv", False), "costo_conv": ("costo_conv", False),
    "costo_venta": ("costo_venta", False), "cuenta": ("cuenta", True),
    "ult_mod": ("ult_mod_ts", True), "utilidad_mod": ("utilidad_mod", False),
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
        if aid.lower() in ("", "nan", "none", "(sin anuncio)"):
            sin_id += n
        elif aid not in ids_conocidos:
            huerfanas += n
            huerf_detalle.append((aid, n))
    ocultas = max(0, total_rango - mostradas - sin_id - huerfanas)
    huerf_detalle.sort(key=lambda x: -x[1])
    titulo = f"Cuadre de ventas ({total_rango})"
    with st.sidebar.expander(titulo, expanded=False):
        st.markdown(
            f"**{total_rango}** venta(s) registradas en la base para **«{rango_lbl}»** "
            "(solo esta fecha). Se reparten así:\n\n"
            f"- **{mostradas}** se muestran en la tabla (anuncios visibles).\n"
            f"- **{sin_id}** sin anuncio — sí van en el total.\n"
            f"- **{ocultas}** ocultas en la tabla por filtros (Estado/Producto/País/Cuenta/Buscar). "
            "Las que oculta **Estado** sí suman en el cuadro de totales. Para ver todas, "
            "pon **Estado = Todos** y quita los demás filtros.\n"
            f"- **{huerfanas}** huérfanas: su ID no coincide con ningún anuncio cargado "
            "(el anuncio es de una cuenta/token que no está conectado, o fue borrado). "
            "También van en el total. Conecta/recarga esa cuenta para atribuirlas.")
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


def _selector_equivalente():
    """Moneda del subtítulo. El valor grande siempre es USD (oficial); debajo va el
    equivalente, si se elige otra moneda. Va antes de los totales, que la leen guardada."""
    csel = st.selectbox(
        "Ver equivalente en", _MONEDAS_SUBTITULO,
        index=_MONEDAS_SUBTITULO.index(_moneda_subtitulo()),
        format_func=lambda m: "Dólares (USD)" if m == "USD" else m,
        key="sel_moneda_equivalente",
        help="El valor principal siempre está en dólares. Si eliges otra moneda, "
             "debajo verás su equivalente.")
    if csel != _moneda_subtitulo():
        db.set_config(_CONF_EQUIVALENTE, csel)


_RANGOS_RAPIDOS = {"Hoy": "Hoy", "Ayer": "Ayer", "7 días": "Últimos 7 días",
                   "30 días": "Últimos 30 días"}


def _botones_rango():
    """Hoy | Ayer | 7 días | 30 días. Es el mismo «Rango de fechas» de la barra lateral, donde
    siguen Este mes, Máximo y el calendario: con esos, aquí no queda ninguno marcado."""
    actual = st.session_state.get("f_rango", "Hoy")
    st.session_state["f_rango_btn"] = next(
        (corto for corto, largo in _RANGOS_RAPIDOS.items() if largo == actual), None)

    def _cambio():
        # Tocar el ya marcado lo suelta (None): se deja como estaba.
        corto = st.session_state.get("f_rango_btn")
        if corto:
            st.session_state["f_rango"] = _RANGOS_RAPIDOS[corto]
    st.segmented_control("Fechas", list(_RANGOS_RAPIDOS), key="f_rango_btn", on_change=_cambio)


def _render_totales(filas, sin_adid, rango, con_filtros=False, desde=()):
    """El cuadro de totales. `filas`: las cifras por cuenta (ver _Cifras.por_cuenta)."""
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

    csel = _moneda_subtitulo()      # se elige arriba (_selector_equivalente)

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

    # Como en un libro de caja: primero el resultado (Ganancia) y de dónde sale (Ingresos y
    # Gasto); debajo, en pequeño, las otras cuatro cifras. Solo la ganancia y el ROAS llevan
    # color, y solo cuando hay movimiento: en cero van en tinta normal.
    def _us(v, signo=False):
        txt = _num(v)
        return f'{"+" if signo and v > 0 else ""}{txt}<small>US$</small>'

    def _celda(titulo, valor, meta="", cls="", clave=False, ayuda="", otra=None):
        tip = f' title="{ayuda}"' if ayuda else ""
        return (f'<div class="caja-c{" clave" if clave else ""}"{tip}>'
                f'<div class="caja-l">{titulo}</div><div class="caja-v {cls}">{valor}</div>'
                f'<div class="caja-m">{meta or ""}</div>'
                + (f'<div class="caja-l caja-otra">{otra[0]}</div><div class="caja-v">{otra[1]}</div>'
                   if otra else "") + '</div>')

    cls_g = "gana-t" if round(ganancia, 2) > 0 else "pierde-t" if round(ganancia, 2) < 0 else ""
    cls_r = ("" if gasto <= 0 else
             "gana-t" if roas >= 2 else "medio-t" if roas >= 1 else "pierde-t")
    # % de conversaciones que terminan en compra (ventas ÷ conversaciones).
    conv_pct = (num / conv * 100.0) if conv > 0 else 0.0
    v_gan, v_gas, v_roas = _us(ganancia, signo=True), _us(gasto), _x(roas)
    v_cv, v_cc, v_conv = _us(costo_venta), _us(costo_conv), f"{conv:,.0f}".replace(",", ".")
    m_gan, m_gas, m_roas = nat["Ganancia"], nat["Gasto total"], "Equilibrio en 1,00x"
    m_cv, m_cc, m_ven = nat["Costo/venta"], nat["Costo/conv"], f"{_pct(conv_pct, 1)} de las conversaciones"
    # Si Facebook no entregó el gasto de algunas filas, lo que sale de restar o dividir por él
    # NO es el valor real: es un tope. Se dice con palabras y sin verde. Si faltan todas, "—".
    faltan = sum(1 for f in filas if f.get("sin_gasto"))
    if faltan:
        cls_g = cls_r = ""
        v_cc, m_cc, m_ven, v_conv = "—", "Sin dato", "", "—"        # tampoco se conocen las conversaciones
        if faltan == len(filas):
            v_gan = v_gas = v_roas = v_cv = "—"
            m_gan = m_gas = m_roas = m_cv = "Sin dato"
        else:
            de = f"falta el gasto de {faltan} cuenta{'s' if faltan != 1 else ''}"
            m_gan = m_roas = f"Como máximo: {de}"
            m_gas = m_cv = f"Como mínimo: {de}"
    con = [x for x in desde if x["gasto"] is not None]
    ud = sum(x["ingresos"] - x["gasto"] for x in con)
    v_ud = _us(ud, signo=True) if con else "—"
    cls_ud = "" if not con or not round(ud, 2) else "gana-t" if ud > 0 else "pierde-t"
    sin_ud = len(desde) - len(con)
    m_ud = ("Sin dato" if not con else f"Falta{'n' if sin_ud != 1 else ''} {sin_ud} sin dato"
            if sin_ud else "Encendidos, cada uno desde el suyo")
    arriba = (
        _celda("Ganancia", v_gan, m_gan, cls_g, clave=True, ayuda="Ingresos menos gasto")
        + _celda("Ingresos", _us(ingresos), nat["Ingresos"])
        + _celda("Gasto", v_gas, m_gas))
    abajo = (
        _celda("Ventas", f"{num:,}".replace(",", "."), m_ven,
               ayuda="Conversaciones que terminan en compra: ventas ÷ conversaciones")
        + _celda("ROAS", v_roas, m_roas, cls_r,
                 ayuda="En 1,00x los ingresos igualan al gasto")
        + _celda("Costo por venta", v_cv, m_cv)
        + _celda("Costo por conversación", v_cc, m_cc,
                 ayuda="Gasto de Meta ÷ Conversaciones (Meta)",
                 otra=("Conversaciones (Meta)", v_conv))
        + _celda("Utilidad desde el último cambio", v_ud, m_ud, cls_ud,
                 ayuda="Anuncios encendidos: ingresos menos gasto, cada uno desde su último "
                       "cambio de presupuesto. No depende de la fecha elegida"))
    st.markdown(f'<div class="caja"><div class="caja-f uno">{arriba}</div>'
                f'<div class="caja-f dos">{abajo}</div></div>', unsafe_allow_html=True)
    st.markdown(f'<div class="caja-m">{rango} · Suma de {"sus" if _producto_fc() else "todos los"} anuncios'
                f'{" · Con tus filtros" if con_filtros else ""}</div>', unsafe_allow_html=True)

    # Nota chica de ventas sin ad_id (van incluidas en el total de arriba).
    if sa_num:
        st.markdown(
            f'<div class="caja-m" title="Sí están incluidas en el total; no se pudieron '
            f'atribuir a un anuncio (llegaron sin ID, o su anuncio ya no está en la lista).">'
            f'El total incluye {sa_num} venta(s) sin ID de anuncio · {_usd(sa_ing)}'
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


def _conv_cara(f) -> bool:
    """¿Cada conversación cuesta más que el tope? Se compara la cifra que se ve, redondeada."""
    return round(f.get("costo_conv") or 0, 2) > _limites()["conv"]


def _hace_horas(dt, ahora) -> str:
    """Tiempo transcurrido, siempre en minutos u horas: hace 35 min · hace 5 h · hace 50 h."""
    mins = max(0, int((ahora - dt).total_seconds() // 60))
    return f"hace {mins} min" if mins < 60 else f"hace {mins // 60} h"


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
            roas_txt = "— · aún sin gasto reportado desde el cambio"
        else:
            roas_txt = "—"
    else:
        roas_txt = f"{_x(roas)} · {'por encima' if roas >= 1 else 'por debajo'} del equilibrio"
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
    _glbl = "Gasto publicitario" if f.get("gmod_es_real") else "Gasto (aproximado)"
    _gtxt = "sin dato" if f.get("gasto_mod") is None else _d(gasto_mod)
    return (
        f"**Rendimiento desde el último cambio** · {_hace_amigable(umod, ahora)}\n\n"
        f"{presup_line}"
        f"Ventas: **{ventas}**  \n"
        f"{_glbl}: **{_gtxt}**  \n"
        f"Ingreso: **{_d(ingreso)}**  \n"
        f"Utilidad: **{_utilidad_mod(f)[0]}**  \n"
        f"ROAS: **{roas_txt}**\n\n"
        f"Haz clic para ver el detalle y la gráfica de 7 días.")


def _perf_block_html(f, ahora) -> str:
    """Bloque 'Rendimiento desde el último cambio de presupuesto' (usado en la
    card de detalle). Datos en tiempo real desde SQLite."""
    umod = f.get("ult_mod")
    if not umod:
        return '<div class="perf-block">Sin cambios de presupuesto registrados</div>'
    mins = max(0, int((ahora - umod).total_seconds() // 60))
    roas = f.get("roas_mod") or 0.0
    ventas = int(f.get("ventas_mod") or 0)
    cls = "gana-t" if roas >= 2 else "medio-t" if roas >= 1 else "pierde-t"
    utxt, ucls = _utilidad_mod(f)
    # Pasados 30 min, un ROAS menor que 1,5 se marca para revisar (sin parpadeos).
    alerta = '<span class="pierde-t">Conviene revisarlo</span>' if mins > 30 and roas < 1.5 else ""
    return (
        f'<div class="perf-block"><span>{_hace_amigable(umod, ahora)}</span>'
        f'<span>Ventas <b>{ventas}</b></span>'
        f'<span>Ingresos <b>{_usd(f.get("ingresos_mod") or 0.0)}</b></span>'
        f'<span>Utilidad <b class="{ucls}">{utxt}</b></span>'
        f'<span>ROAS <b class="{cls}">{_x(roas)}</b></span>{_equilibrio_html(roas)}{alerta}</div>')


def _utilidad_mod(f) -> tuple:
    """(texto, clase de color) de la utilidad desde el último cambio."""
    u = f.get("utilidad_mod")
    if u is None:
        return "—", ""
    cls = "gana-t" if round(u, 2) > 0 else "pierde-t" if round(u, 2) < 0 else ""
    return f'{"+" if round(u, 2) > 0 else ""}{_num(u)}', cls


def _utilidad_mod_cell(f) -> str:
    txt, cls = _utilidad_mod(f)
    if txt == "—":
        return ('<div class="big" title="Facebook no entregó el gasto desde ese cambio.">—</div>'
                '<div class="sub">Sin dato</div>')
    n = int(f.get("ventas_mod") or 0)
    sub = f'{n} venta{"s" if n != 1 else ""}' + ("" if f.get("gmod_es_real") else " · aprox.")
    desde = "Desde el último cambio de presupuesto" if f.get("num_cambios") else "Desde que se creó"
    return (f'<div title="{desde}"><div class="big {cls}">{txt}</div>'
            f'<div class="sub">{sub}</div></div>')


def _limpiar_seleccion(filas):
    """Se desmarcan al volver a dibujar la página: borrar la casilla de la memoria no la desmarca
    en la pantalla, y ya dibujada no se puede cambiar."""
    st.session_state["_desmarcar"] = [f"sel_{f['sub']}" for f in filas]


def _bulk_estado(sel, activar):
    ok, ya_no, err = 0, 0, []
    aviso = st.empty()
    for n, f in enumerate(sel, 1):
        aviso.info(f"{'Activando' if activar else 'Pausando'} {n} de {len(sel)}. Facebook a veces hace "
                   "esperar 30 segundos entre cambios: no cierres esta página.")
        r = fb.cambiar_estado(f["status_obj_id"], f.get("status_nivel", "ad"),
                              activar, f.get("conexion_id"))
        if r.get("ok"):
            db.set_estado_ads(f["ad_ids"], activar)
            _bitacora_estado(f, activar)
            ok += 1
        elif r.get("eliminado"):
            ya_no += 1
        else:
            err.append(r.get("error", ""))
    verbo = "activado(s)" if activar else "pausado(s)"
    st.session_state["_estado_msg"] = ("ok" if ok or (ya_no and not err) else "err",
        f"{ok} {verbo}." + (f" {ya_no} eliminado(s) en Facebook: ya no salen encendidos."
                            if ya_no else "") + (f" {len(err)} con error: {horarias.limpio(err[0])}" if err else ""))


def _numero_tapado(numero) -> str:
    """+57 300 *** 4001: el país, el comienzo y los 4 últimos."""
    n = fb.solo_digitos(numero)
    m = re.match(r"(521|549|1|34|5[1-8]|50\d|59\d)(?=\d{7})", n)
    pais = {"521": "52", "549": "54"}.get(m[1], m[1]) if m else ""
    resto = n[len(m[1]):] if m else n
    return f"+{pais} {resto[:3]} *** {n[-4:]}" if pais else f"+*** {n[-4:]}"


_RE_COPIA = re.compile(r"(\[\d+\]|[-–—]\s*(copia|copy)(\s*\d+)?|·\s*copia\s*\d+\s*·\s*\d\d/\d\d)\s*$",
                       re.IGNORECASE)


def _origen_y_numero(f) -> tuple:
    """(¿copia?, [números], texto de la línea bajo el nombre). Los números son los del conjunto
    en Facebook. "" en la lista = conjunto de WhatsApp cuyo número no se pudo leer."""
    campana = f.get("status_nivel") == "campaign"
    copia = bool(_RE_COPIA.search(str(f["nombre"] if campana or f.get("status_nivel") == "adset"
                                      else f.get("conjunto") or "")) or (f.get("es_copia") and not campana))
    numeros = f.get("whatsapp") or [""]
    alerta = next((w["alerta"] for w in f.get("wa") or [] if w["alerta"]), "")
    if alerta:
        return copia, numeros, f"⚠️ {alerta}"
    if "" in numeros:
        return copia, numeros, "Número sin confirmar"
    que = "Copia" if copia else ("Campaña original" if campana else "Conjunto original")
    if numeros == ["no"]:
        return copia, [], f"{que} · Sin WhatsApp"
    fines = list(dict.fromkeys(n[-4:] for n in numeros if n != "no"))
    segun = {_SEGUN.get(w["fuente"], "") for w in f.get("wa") or [] if w["numero"] != "no"} or {""}
    segun = segun.pop() if len(segun) == 1 else ""
    if segun and not copia:                      # con «según los chats» no cabe el nombre largo
        que = "Original"
    return copia, numeros, f"{que} · {' y '.join(fines[:2])}" + (
        f" y {len(fines) - 2} más" if len(fines) > 2 else "") + segun


_SEGUN = {"chats": " · según los chats", "pagina": " · según la página", "pedido": " · sin comprobar"}


def _por_que_numero(f) -> str:
    """El motivo corto cuando el número falta o no está comprobado. "" si no hay nada que decir."""
    for w in f.get("wa") or []:
        if w["alerta"]:
            return ("Los mensajes llegan a un número distinto del que dice el anuncio. Revísalo en "
                    "Facebook. Las reglas automáticas no tocan este conjunto.")
        if not w["numero"]:
            m = w["motivo"] or "Facebook no lo entrega"
            return m[0].upper() + m[1:] + "."
    fuentes = {w["fuente"] for w in f.get("wa") or []}
    if "pagina" in fuentes:
        return "Es el número de la página. Para duplicarlo tendrás que confirmar el número."
    if "pedido" in fuentes:
        return "Es el número que se pidió al copiarlo, pero Facebook no deja comprobarlo."
    return ""


def _linea_origen(f) -> str:
    _, numeros, texto = _origen_y_numero(f)
    if "" in numeros or texto.startswith("⚠️"):
        return (f'<span class="{"pierde-t dist" if texto.startswith("⚠️") else "medio-t"}" '
                f'title="{_html.escape(_por_que_numero(f))}">{_html.escape(texto)}</span>')
    # En celular se corta «Conjunto original», nunca los 4 dígitos.
    que, _, fin = texto.partition(" · ")
    ayuda = _html.escape(_por_que_numero(f) or "WhatsApp al que llegan los mensajes")
    return (f'<span class="o1" title="{ayuda}">{_html.escape(que)}</span>'
            f'<span class="o2" title="{ayuda}"> · {_html.escape(fin)}</span>')


def _barra_acciones_conjunto(filas):
    """Barra de acciones para modificar VARIOS anuncios a la vez (los seleccionados)."""
    sel = [f for f in filas if st.session_state.get(f"sel_{f['sub']}")]
    if not sel:
        return
    with st.container(border=True):
        st.markdown(f"**{len(sel)} seleccionado(s)** — acción en conjunto")
        if all(f.get("status_nivel") == "adset" for f in sel):
            if st.button(f"Duplicar {len(sel)} conjunto" + ("s" if len(sel) != 1 else ""),
                         icon=":material/content_copy:", key="bulk_dup"):
                st.session_state["lote_sel"] = sel
                for k in ("lote_avance", "_lote_leidos"):
                    st.session_state.pop(k, None)
                _dialog_lote()
        else:
            st.caption("Para duplicar varios a la vez, elige la vista **Conjuntos**.")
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
            saltadas = [f for f in sel if _presupuesto_repartido(f)]
            sel = [f for f in sel if not _presupuesto_repartido(f)]
            nuevos = {}
            for f in sel:
                rate = f.get("rate_c") or 1.0
                # % -> se aplica al presupuesto propio de cada anuncio; fijo -> mismo monto.
                monto_usd = round(float(f["presupuesto"] or 0.0) * factor, 2) \
                    if factor is not None else nuevo
                nativo = (monto_usd / rate) if rate else monto_usd
                for aid in f["ad_ids"]:
                    nuevos[aid] = db.cambiar_periodo(aid, nativo)
                _bitacora_presupuesto(f, f.get("presupuesto"), monto_usd)  # bitácora
                if fb.SDK_DISPONIBLE and hay and f.get("budget_obj_id"):
                    fb.actualizar_presupuesto_async(
                        f["budget_obj_id"], f.get("budget_nivel", "adset"), nativo,
                        f.get("conexion_id"), etiqueta=str(f.get("nombre", ""))[:40],
                        moneda=f.get("moneda"))
            if hay:
                desde_cambio.guardar_acumulado_aparte(nuevos)
            resumen = btn_lbl if factor is not None else f"→ {_usd(nuevo)}"
            omitidas = (f" No se cambiaron {len(saltadas)} campaña(s): {_MSG_REPARTIDO}"
                        if saltadas else "")
            st.session_state["_estado_msg"] = (
                ("ok", f"Presupuesto de {len(sel)} anuncio(s): {resumen}. "
                       f"Aplicándose en Facebook.{omitidas}") if sel
                else ("err", omitidas.strip()))
            _limpiar_seleccion(filas)
            st.rerun()
        if c3.button("Pausar", icon=":material/pause:", key="bulk_pause", use_container_width=True):
            _bulk_estado(sel, activar=False)
            _limpiar_seleccion(filas)
            st.rerun()
        if c4.button("Activar", icon=":material/play_arrow:", key="bulk_act", use_container_width=True):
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


def _clase_id(i) -> str:
    return re.sub(r"[^\w-]", "_", str(i))


def _css_texto(t) -> str:
    """Un texto cualquiera como cadena de CSS: el motivo lo escribe Meta y no puede salirse de ahí."""
    return "".join(c if c.isalnum() and c.isascii() or c == " " else f"\\{ord(c):x} " for c in str(t))


@st.fragment(run_every=30)
def _marcas_vivas():
    """Color y etiqueta de las filas que Meta prepara, revisa o rechazó. Va aparte de la tabla para
    cambiar sola: volver a dibujar la tabla cerraría la ventana que la persona tenga abierta."""
    try:
        fichas = preparacion.por_id()
    except Exception:
        return
    reglas_css = []
    for fila in st.session_state.get("_marcas") or []:
        m, f = preparacion.marca(fila, fichas), fichas.get(fila["id"])
        origen = f"Duplicada de: {f['origen']}" if f and f["origen"] else ""
        if not m and not origen:
            continue
        k, texto = f".mk-{_clase_id(fila['id'])}", " · ".join(x for x in (origen, m and m["motivo"]) if x)
        if m:
            c = _COLOR_MARCA[m["clase"]]
            reglas_css.append(
                f'{k}::before{{content:"{_css_texto(m["texto"])}";--c:{c};}}'
                f'.st-key-tabla_ads [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] .fm):has({k})'
                f'{{background:color-mix(in srgb,{c} 14%,transparent) !important;}}')
        if texto:
            reglas_css.append(f'{k}::after{{content:"{_css_texto(texto)}";}}')
        reglas_css.append(f"{k}{{display:block;}} .fm:has({k}){{height:auto;min-height:52px;padding-block:8px;}}")
    st.markdown(f"<style>{''.join(reglas_css)}</style>", unsafe_allow_html=True)


def _de_este_producto():
    """Con un producto abierto: qué copias son suyas. Una recién hecha todavía no está en la lista de
    FlujoChat, pero su original o su campaña sí."""
    p = _producto_fc()
    if p is None:
        return None
    suyos = set(p["ids"])
    for a in db.obtener_anuncios(solo_activos=False):
        if str(a["ad_id"]) in p["ids"]:
            suyos |= {str(a[k]) for k in ("adset_id", "campaign_id") if a.get(k)}
    return lambda f: any(str(f[k] or "") in suyos for k in ("id", "origen_id", "adset_id", "campaign_id"))


@st.fragment(run_every=30)
def _en_preparacion():
    """Arriba de la tabla, con cualquier filtro: lo recién creado o duplicado y cómo va en Meta."""
    try:
        lineas = preparacion.resumen(_de_este_producto())
    except Exception as e:
        print(f"[preparacion] no se pudo mostrar ({type(e).__name__})", flush=True)
        return
    if not lineas:
        return
    esc, ahora = _html.escape, db.ahora()
    todas = st.session_state.get("prep_todas")
    vivas = [x for x in lineas if x["clase"] in _COLOR_MARCA]
    listas = [x for x in lineas if x["clase"] not in _COLOR_MARCA]
    visibles = lineas if todas else (vivas[:6] + listas[:max(0, 5 - len(vivas))])
    html = []
    for x in visibles:
        copia = ""
        if x["es_copia"]:
            copia = f'<div class="prep-o">Duplicada de: {esc(x["origen"] or "una que ya no está en la lista")}</div>'
        datos = ", ".join(t for t in (x["que"] + (f' con {x["adentro"]}' if x["adentro"] else ""),
                                      x["cuenta"], _hace_horas(x["creado"], ahora)) if t)
        motivo = f'<div class="prep-m">{esc(x["motivo"])}</div>' if x["motivo"] else ""
        html.append(f'<li class="prep-f" data-c="{x["clase"]}"><span class="prep-e">{esc(x["texto"])}</span>'
                    f'<div class="prep-t"><div class="prep-n">{esc(x["nombre"])}</div>{copia}'
                    f'<div class="prep-d">{esc(datos)}</div>{motivo}</div></li>')
    with st.container(key="en_preparacion"):
        st.markdown(_PREP_CSS + '<div class="prep-h">Recién creadas en Meta</div>'
                    '<div class="prep-s">Se actualiza sola. Aquí salen durante 24 horas, aunque queden en pausa.</div>'
                    f'<ul class="prep">{"".join(html)}</ul>', unsafe_allow_html=True)
        if len(lineas) > len(visibles) or todas:
            if st.button("Ver menos" if todas else f"Ver las {len(lineas)}", key="prep_ver", type="tertiary"):
                st.session_state["prep_todas"] = not todas
                st.rerun(scope="fragment")


_COLOR_MARCA = {"morado": "#7c3aed", "azul": "#2563eb", "rojo": "#dc2626"}
_PREP_CSS = """<style>
.prep-h{ font-weight:600; color:var(--txt); }
.prep-s{ font-size:13px; color:var(--sub); margin-bottom:8px; }
.stApp ul.prep{ list-style:none; margin:0 !important; padding:0 !important; display:grid; gap:6px; width:100%; }
.st-key-en_preparacion{ margin-bottom:12px; padding-bottom:16px; } .st-key-en_preparacion [data-testid="stElementContainer"], .st-key-en_preparacion [data-testid="stMarkdown"]{ width:100% !important; }
.stApp li.prep-f{ --c:var(--sub); display:flex; gap:12px; align-items:flex-start; margin:0 !important; padding:10px 12px;
    border-radius:10px; max-width:none !important; background:color-mix(in srgb,var(--c) 14%,transparent); }
.stApp li.prep-f[data-c="morado"]{ --c:#7c3aed; } .stApp li.prep-f[data-c="azul"]{ --c:#2563eb; }
.stApp li.prep-f[data-c="rojo"]{ --c:#dc2626; } .stApp li.prep-f[data-c="ok"]{ --c:#15803d; }
.prep-e, .mk::before{ display:inline-block; white-space:nowrap; font-size:12px; line-height:16px; font-weight:600;
    padding:2px 8px; border-radius:6px; color:#fff; background:var(--c); }
.prep-e{ flex:0 0 auto; width:150px; text-align:center; }
li.prep-f[data-c="off"] .prep-e{ color:var(--txt); background:color-mix(in srgb,var(--sub) 22%,transparent); }
.prep-t{ min-width:0; font-size:13px; line-height:18px; color:var(--sub); }
.prep-n{ font-size:14px; font-weight:600; color:var(--txt); overflow-wrap:anywhere; }
.prep-o{ color:var(--txt); overflow-wrap:anywhere; }
.prep-m{ color:var(--txt); font-weight:500; margin-top:2px; overflow-wrap:anywhere; }
@media (max-width:640px){ .stApp li.prep-f{ flex-direction:column; gap:6px; } .prep-e{ width:auto; } }
</style>"""


def _aviso_ya_duplicada(obj_id) -> None:
    """Antes de crear otra copia: las que ya se pidieron en las últimas 24 horas."""
    try:
        previas = preparacion.copias_recientes(obj_id)
    except Exception:
        return
    if not previas:
        return
    u, n = previas[0], len(previas)
    cuantas = "" if n == 1 else f" Van {n} copias en las últimas 24 horas."
    st.warning(f"Ya la duplicaste {_hace_horas(db.a_fecha(u['creado']), db.ahora())}: «{_md(u['nombre'])}» está "
               f"«{preparacion.etiqueta(u['estado'])[1]}».{cuantas} Si sigues, se crea otra.")


def _render_lista_nativa(filas, nivel):
    esc = _html.escape
    ahora = db.ahora()
    _msg = st.session_state.pop("_estado_msg", None)
    if _msg:
        (st.success if _msg[0] == "ok" else st.error)(_msg[1])
        if st.session_state.pop("_msg_flotante", False):
            st.toast(_msg[1])
    primera = {"ad": "Anuncio", "adset": "Conjunto", "campaign": "Campaña"}[nivel]
    # Encabezado y datos usan la MISMA rejilla de columnas nativas -> alineación exacta.
    # Una columna lleva dos cifras, una debajo de otra: cada una tiene su título y ordena.
    titulos = [[(primera, "nombre")], [("Presupuesto", "presupuesto")], [("Gasto", "gasto")],
               [("Conv.", "conv"), ("Costo/conv.", "costo_conv")], [("CPM", "cpm")],
               [("Ventas", "num")], [("Costo/venta", "costo_venta")], [("Ingresos", "ingresos")],
               [("Ganancia", "ganancia")], [("ROAS", "roas")], [("Último cambio", "ult_mod")],
               [("Utilidad desde el cambio", "utilidad_mod")], [("7 días", "serie7")]]
    # Ancho de la columna del conjunto/anuncio (ampliable con el toggle).
    name_w = 5.6 if st.session_state.get("f_ancho_nombre") else 3.35
    GRID_W = [name_w, 1.05, 1.0, .9, 1.0, .6, .9, 1.0, 1.05, .85, 1.05, 1.5, .95]
    ayudas = {"Presupuesto": "Presupuesto diario", "Gasto": "Importe gastado",
              "Costo/conv.": "Costo por conversación: gasto ÷ Conversaciones (Meta). En rojo si pasa de " + _usd(_limites()["conv"]),
              "CPM": "Costo por mil impresiones; debajo, el CTR",
              "Costo/venta": "Costo por venta", "Ganancia": "Ingresos menos gasto",
              "Conv.": "Conversaciones (Meta)",
              "ROAS": ("Ingresos ÷ gasto. La línea de debajo marca el equilibrio (1,00x): "
                       "a la izquierda pierde, a la derecha gana."),
              "Último cambio": ("Cuánto hace del último cambio de presupuesto. "
                                "Ordena por esta columna para ver los más recientes primero."),
              "Utilidad desde el cambio": ("Ingresos menos gasto desde el último cambio de presupuesto; "
                                           "si no tiene cambios, desde que se creó. No depende de la "
                                           "fecha elegida."),
              "7 días": ("Últimos 7 días: barras = ingresos, línea = gasto. "
                         "Si la línea va por debajo de la barra, ese día hubo ganancia.")}

    # Encabezados clicables (botones nativos): reordenan SIN recargar la página.
    sort_c = st.query_params.get("sort", "roas")
    dir_c = st.query_params.get("dir", "desc")

    ACC = [1.15, 13.4, 0.5, 0.5, 0.5]
    vigilados = _get_vigilados()
    # Marcador para fijar (sticky) la fila de títulos al hacer scroll.
    st.markdown('<span class="tbl-hdr-anchor"></span>', unsafe_allow_html=True)
    hc = st.columns(ACC, vertical_alignment="center")
    hc[0].markdown('<div class="th" style="text-align:left">Activo</div>', unsafe_allow_html=True)
    with hc[1]:
        bcols = st.columns(GRID_W, gap="small", vertical_alignment="center")
        for col, pares in zip(bcols, titulos):
            for label, key in pares:
                # La columna del mini gráfico no se ordena: título simple (sin botón).
                if key == "serie7":
                    col.markdown(f'<div class="th" title="{esc(ayudas.get(label, ""))}">{esc(label)}</div>',
                                 unsafe_allow_html=True)
                    continue
                arrow = (" ↓" if dir_c == "desc" else " ↑") if sort_c == key else ""
                if col.button(f"{label}{arrow}", key=f"sort_{key}", type="tertiary",
                              help=ayudas.get(label), use_container_width=True):
                    nd = "asc" if (sort_c == key and dir_c == "desc") else "desc"
                    st.query_params["sort"] = key
                    st.query_params["dir"] = nd
                    st.rerun()
    hc[3].markdown('<div class="th cen" style="margin:0 -24px !important">Acciones</div>',
                   unsafe_allow_html=True)
    st.markdown('<hr class="rowline">', unsafe_allow_html=True)

    for f in filas:
        g = f["ganancia"] or 0.0
        gcls = "gana-t" if round(g, 2) > 0 else "pierde-t" if round(g, 2) < 0 else ""
        cpm = _num(f["cpm"]) if f["cpm"] is not None else "—"
        ctr = _pct(f["ctr"]) if f["ctr"] is not None else "—"
        conv = int(f["conv"]) if f["conv"] is not None else "—"
        costoc = _num(f["costo_conv"]) if f.get("costo_conv") is not None else "—"
        caro = " pierde-t" if _conv_cara(f) else ""
        costov = _money_html(f["costo_venta"] if f.get("costo_venta") else None)
        # Su cuenta falló y no hay datos guardados: "—", nunca un 0 que parezca real.
        sin_gasto = f.get("sin_gasto")
        raya = '<div class="big">—</div>'
        # El punto junto al nombre dice el estado: verde activo, gris apagado, ámbar mixto.
        a_n, t_n = f["activos"], f["total"]
        if t_n and a_n == t_n:
            est_cls, est_txt = "ok", "Activo"
        elif a_n == 0:
            est_cls, est_txt = "", "Apagado"
        else:
            est_cls, est_txt = "ojo", "Mixto: unos activos y otros apagados"
        origen = _linea_origen(f)
        # La etiqueta la llena _marcas_vivas, que se actualiza sola.
        marca = f'<div class="mk mk-{_clase_id(f["sub"])}"></div>'
        aviso = ' · <span class="gana-t">ROAS alto</span>' if f["roas"] and f["roas"] > 5 else ""
        # ¿Está EN VIGILANCIA? (cualquiera de sus ad_ids marcado) → nombre subrayado.
        es_vig = any(str(a) in vigilados for a in f.get("ad_ids", []))
        vig = ' vig" title="En vigilancia' if es_vig else ""
        # El nombre va en una línea: si no cabe se corta, menos el final "[2]" de las copias.
        base, fin = _partir_nombre(str(f["nombre"])[:120])
        nombre_html = (
            f'<div class="ad-name" title="{esc(str(f["nombre"]))}"><span class="pt {est_cls}" title="{est_txt}" role="img" '
            f'aria-label="{est_txt}"></span><div>'
            f'<div class="nm"><span class="n{vig}">{esc(base)}</span><span class="nf">{esc(fin)}</span></div>'
            f'<div class="sub">{origen}{aviso}</div>{marca}</div></div>')
        gasto_cell = raya if sin_gasto else (
            _money_html(f["gasto"]) + ('<div class="sub">Estimado</div>' if f["estimado"] else ""))
        # Mini gráfica de 7 días: ingresos (barras) y gasto (línea).
        serie7 = f.get("serie7") or []
        gasto7 = f.get("gasto7") or []
        dias7 = f.get("dias7") or []
        _tip = " · ".join(
            f'{d[5:]}: ingresos {_usd(i)}, gasto {_usd(gx)}'
            for d, i, gx in zip(dias7, serie7, (gasto7 or [0] * len(serie7))))
        _g7 = f", gasto {_usd(sum(gasto7))}" if gasto7 else ""
        spark_cell = (
            f'<div title="Últimos 7 días: ingresos {_usd(sum(serie7))}{_g7}. {esc(_tip)}">'
            f'{_spark_bars(serie7, linea=(gasto7 or None))}</div>')
        # Cuánto hace del último cambio de presupuesto.
        _ult = f.get("ult_mod")
        ultmod_cell = (f'<div class="big">{_hace_horas(_ult, ahora)}</div>'
                       if _ult is not None and int(f.get("num_cambios") or 0) > 0
                       else '<div class="sub">Sin cambios</div>')
        cells = [
            nombre_html,
            _money_html(f["presupuesto"]),
            gasto_cell,
            f'<div class="big">{conv}</div><div class="sub{caro}">{costoc}</div>',
            f'<div class="big">{cpm}</div><div class="sub">{ctr} CTR</div>',
            f'<div class="big">{f["num"]}</div>',
            costov,
            _money_html(f["ingresos"],
                        sub=(_sub_local(f["ingresos"]) if f.get("ingresos_cop") else None)),
            None,   # ganancia y ROAS: se llenan abajo (los comparte la fila de celular)
            None,
            ultmod_cell,
            _utilidad_mod_cell(f),
            spark_cell,
        ]
        ganancia_cell = raya if sin_gasto else (
            f'<div class="big {gcls}">{"+" if round(g, 2) > 0 else ""}{_num(g)}</div>')
        roas_cell = raya if sin_gasto else _roas_cell(f["roas"], f["gasto"])
        cells[8], cells[9] = ganancia_cell, roas_cell
        # Fila de celular: nombre, Gasto y ROAS en una línea (en computador está oculta).
        # El color de la franja lo decide _color_fila.
        color = _color_fila(f)
        movil_html = (
            f'<div class="fm{" " + color if color else ""}"><div class="fm-i"><div class="fm-n"><span class="pt {est_cls}" title="{est_txt}" '
            f'role="img" aria-label="{est_txt}"></span><span class="fm-t{vig}">{esc(base)}</span>'
            f'<span class="fm-f">{esc(fin)}</span></div><div class="fm-o">{origen}</div>{marca}</div>'
            f'<div class="fm-v"><span class="fm-l">Gasto: </span>'
            f'<span class="big">{"—" if sin_gasto else _num(f["gasto"])}</span></div>'
            f'<div class="fm-v"><span class="fm-l">ROAS: </span>'
            f'<span class="big {"" if sin_gasto else _roas_cls(f["roas"], f["gasto"])}">'
            f'{"—" if sin_gasto else _x(f["roas"])}</span></div></div>')
        rc = st.columns(ACC, vertical_alignment="center")
        activo = rc[0].container(horizontal=True, gap="small", vertical_alignment="center")
        activo.checkbox(" ", key=f"sel_{f['sub']}", label_visibility="collapsed",
                       help="Seleccionar para modificar en conjunto (varios a la vez)")
        activo.toggle(" ", value=(f["activos"] > 0), key=f"tg_{f['sub']}",
                      on_change=_toggle_estado_cb, args=(f,),
                      label_visibility="collapsed",
                      help="Encender o apagar en Facebook")
        with rc[1]:
            st.markdown(movil_html, unsafe_allow_html=True)
            dcols = st.columns(GRID_W, gap="small", vertical_alignment="top")
            for i, (col, cell) in enumerate(zip(dcols, cells)):
                col.markdown(f'<div class="gcell{" izq" if i < 1 else ""}">{cell}</div>',
                             unsafe_allow_html=True)
        rc[2].markdown('<span class="iconbtn-anchor"></span>', unsafe_allow_html=True)
        if rc[2].button("", icon=":material/info:", key=f"info_{f['sub']}",
                        help=_perf_help_text(f, ahora)):
            st.session_state["info_row"] = f
            for k in ("accion", "pct", "pres", "dup"):   # abre limpio: nada a medio cambiar
                st.session_state.pop(f"det_{k}_{f['sub']}", None)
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
    st.caption(f"{_md(_origen_y_numero(f)[2])} · {f['activos']}/{f['total']} activos · "
               + (f"**{_md(f['producto'])}** · " if f.get("producto") else "")
               + f"{f.get('cuenta','')} · ID del anuncio: {f.get('sub','')}")

    st.markdown(_TABLA_CSS, unsafe_allow_html=True)
    # Solo en celular (en computador ya está en la fila): cifras, mini gráfica, presupuesto
    # y acciones. Allí lo demás se abre con "Más información" (ver _TABLA_CSS).
    with st.container(key="det_movil"):
        st.markdown(_cifras_detalle_html(f) + _mini_grafica_html(f), unsafe_allow_html=True)
        _editar_detalle(f)
    with st.container(key="det_info"):
        _detalle_info(f)
    with st.container(key="det_grafica"):
        _detalle_grafica(f)


def _cifras_detalle_html(f) -> str:
    """Las cifras de la fila que en celular no caben en la lista."""
    sin, g = f.get("sin_gasto"), f["ganancia"] or 0.0
    gcls = "gana-t" if round(g, 2) > 0 else "pierde-t" if round(g, 2) < 0 else ""

    def monto(v):
        return _num(v) if v is not None else "—"
    datos = [
        ("Gasto", "—" if sin else monto(f["gasto"]), ""),
        ("ROAS", "—" if sin else _x(f["roas"]), "" if sin else _roas_cls(f["roas"], f["gasto"])),
        ("Ganancia", "—" if sin else ("+" if round(g, 2) > 0 else "") + _num(g), "" if sin else gcls),
        ("Ventas", str(f["num"]), ""),
        ("Ingresos", monto(f["ingresos"]), ""),
        ("Costo/venta", monto(f["costo_venta"] or None), ""),
        ("Conversac.", str(int(f["conv"])) if f["conv"] is not None else "—", ""),
        ("Costo/conv.", monto(f.get("costo_conv")),
         "pierde-t" if _conv_cara(f) else ""),
        ("Utilidad desde el último cambio", *_utilidad_mod(f)),
    ]
    celdas = "".join(f'<div><span class="sub">{n}</span><span class="big {c}">{v}</span></div>'
                     for n, v, c in datos)
    rango = _html.escape(str(st.session_state.get("f_rango", "Hoy")))
    estado = f'{f["activos"]}/{f["total"]} activos' if f["total"] > 1 else (
        "Activo" if f["activos"] else "Apagado")
    # tabindex: la ventana enfoca lo primero que encuentra. Sin esto enfoca "−35 %" y, si la
    # pantalla es baja, se abre deslizada hasta allí en vez de mostrar las cifras.
    # En el celular no hay mouse: el motivo del número se lee aquí.
    por_que = _por_que_numero(f)
    aviso = ""
    if por_que:
        dicho = numeros.explicado(f.get("status_obj_id")) if f.get("status_nivel") == "adset" else []
        aviso = ('<div class="sub det-num">' + "<br>".join(map(_html.escape, [por_que, *dicho])) + "</div>")
    return (f'<div class="sub det-pie" tabindex="0">{rango} · US$ · {estado}</div>{aviso}'
            f'<div class="det">{celdas}</div>')


def _corto(v) -> str:
    """Monto para un espacio mínimo: 9,4 · 128 · 12,3k."""
    v = float(v or 0)
    if v >= 10000:
        return f"{v / 1000:.1f}k".replace(".", ",")
    return f"{v:.0f}" if v >= 100 or v == 0 else f"{v:.1f}".replace(".", ",")


def _mini_grafica_html(f) -> str:
    """La mini gráfica de la fila en grande: barras = ingresos, línea = gasto. Debajo van las
    cifras de cada día (en el celular no hay mouse para verlas) y sirven de leyenda."""
    ing, gas = f.get("serie7") or [], f.get("gasto7") or []
    dias = [db.a_fecha(f"{d} 00:00:00") for d in f.get("dias7") or []]
    hi = max(ing + gas + [0.01])
    semana = ("lun", "mar", "mié", "jue", "vie", "sáb", "dom")
    barras = "".join(f'<i style="height:{v / hi * 100:.1f}%"></i>' for v in ing)
    linea = ""
    if gas:
        pts = " ".join(f"{i * 10 + 5},{100 - v / hi * 100:.1f}" for i, v in enumerate(gas))
        linea = (f'<svg viewBox="0 0 {len(gas) * 10} 100" preserveAspectRatio="none" '
                 f'aria-hidden="true"><polyline class="b" points="{pts}"/>'
                 f'<polyline points="{pts}"/></svg>')

    def fila(nombre, celdas, cls=""):
        return f'<tr class="{cls}"><th scope="row">{nombre}</th>{"".join(celdas)}</tr>'
    tabla = (
        "<table><tbody>"
        + fila('<span class="fm-l">Día</span>',
               [f'<td>{"hoy" if i == len(dias) - 1 else semana[d.weekday()]}</td>'
                for i, d in enumerate(dias)], "d")
        + fila('<span class="k i"></span>Ingresos', [f"<td>{_corto(v)}</td>" for v in ing])
        + fila('<span class="k g"></span>Gasto',
               [f"<td>{_corto(v)}</td>" for v in gas] or ["<td>—</td>"] * len(ing))
        + "</tbody></table>")
    total = (f"ROAS {_x(sum(ing) / sum(gas))}" if sum(gas) > 0
             else "Gasto sin dato" if not gas else "Sin gasto")
    return (f'<div class="mini"><div class="mini-t"><span>Últimos 7 días</span><span>{total}</span>'
            f'</div><div class="mini-g">{barras}{linea}</div>{tabla}</div>')


# El presupuesto de una campaña puede estar repartido en varios conjuntos. La fila muestra la
# SUMA, pero Facebook solo acepta cambios conjunto por conjunto: enviar el total a uno lo dispara.
_MSG_REPARTIDO = ("Su presupuesto está repartido en varios conjuntos y aquí ves la suma. "
                  "Cámbialo conjunto por conjunto en la vista «Conjunto de anuncios».")


def _presupuesto_repartido(f) -> bool:
    return (f.get("status_nivel") == "campaign" and f.get("budget_nivel") != "campaign"
            and (f.get("conjuntos") or 1) > 1)


@st.fragment
def _editar_detalle(f):
    """Presupuesto y acciones del celular. Es un fragmento aparte: al tocar un botón no se
    vuelve a pedir la gráfica a Facebook."""
    with st.container(key="det_pres"):
        _presupuesto_movil(f)
    with st.container(key="det_acciones"):
        _acciones_detalle(f)


def _presupuesto_movil(f):
    """Subir o bajar el presupuesto: se elige el cambio, se ve el resultado y se confirma."""
    sub, conocido = f["sub"], f["presupuesto"] is not None
    actual = round(float(f["presupuesto"] or 0.0), 2)
    st.markdown(f'<div class="mini-t"><span>Presupuesto diario</span><span class="big">'
                f'{_num(actual) if conocido else "—"}</span></div>', unsafe_allow_html=True)
    if _presupuesto_repartido(f):
        st.caption(_MSG_REPARTIDO)
        return
    k_pct, k_monto = f"det_pct_{sub}", f"det_pres_{sub}"

    def por_porcentaje():
        pct = st.session_state.get(k_pct) or 0
        st.session_state[k_monto] = round(actual * (1 + pct / 100), 2)

    def a_mano():
        st.session_state[k_pct] = None
    if actual > 0:
        st.segmented_control("Cambiar un porcentaje", [-35, -20, 20, 35], key=k_pct,
                             format_func=lambda v: f"{'+' if v > 0 else '−'}{abs(v)} %",
                             on_change=por_porcentaje, label_visibility="collapsed",
                             width="stretch")
    st.session_state.setdefault(k_monto, actual)
    nuevo = round(st.number_input("Nuevo presupuesto diario (US$)", min_value=0.0, step=1.0,
                                  key=k_monto, on_change=a_mano,
                                  label_visibility="collapsed") or 0.0, 2)
    de_quien = {("ad", "adset"): "Es el presupuesto del conjunto: cambia para todos sus anuncios.",
                ("ad", "campaign"): "Es el presupuesto de la campaña: cambia para todos sus conjuntos.",
                ("adset", "campaign"): "Es el presupuesto de la campaña: cambia para todos sus conjuntos.",
                }.get((f.get("status_nivel"), f.get("budget_nivel")))
    if nuevo == actual or nuevo <= 0:
        if de_quien:
            st.caption(de_quien)
        return
    subir = nuevo > actual
    pct = f" ({'+' if subir else '−'}{abs(nuevo / actual - 1) * 100:.0f} %)" if actual else ""
    moneda = (f.get("moneda") or "USD").upper()
    local = (f" Facebook recibe ≈ {_num(nuevo / (f.get('rate_c') or 1))} {moneda}."
             if moneda != "USD" else "")
    st.markdown(f'<div class="det-cambio"><b>{_num(actual)} → {_num(nuevo)} US$ al día</b>{pct}.'
                f'{local} {de_quien or ""}</div>', unsafe_allow_html=True)
    if actual and nuevo > actual * 2:
        st.warning("Es más del doble del presupuesto actual. Revisa el monto.")
    verbo = "Subir" if subir else "Bajar"
    with st.container(horizontal=True, gap="small", key="det_pres_ok"):
        cambiar = st.button(f"{verbo} a {_num(nuevo)}", type="primary", key=f"det_presok_{sub}",
                            width="stretch")
        vigilar = st.button(f"{verbo} y vigilar", key=f"det_presvig_{sub}", width="stretch")
    if cambiar or vigilar:
        with st.spinner("Guardando el cambio…"):
            _aplicar_presupuesto(f, actual, nuevo, vigilar)
        st.session_state["_msg_flotante"] = True
        st.rerun()      # cierra la ventana; el resultado sale en la lista


def _estado_desde_detalle(f, activar):
    """Enciende o apaga desde la ventana, igual que el interruptor de la fila."""
    st.session_state[f"tg_{f['sub']}"] = activar
    _toggle_estado_cb(f)
    st.session_state["_msg_flotante"] = True   # se ve aunque se esté al final de la lista


def _acciones_detalle(f):
    """Acciones del celular: cada una se abre debajo de los botones."""
    activo = f["activos"] > 0
    cambiar = "Apagar" if activo else "Encender"
    accion = st.segmented_control("Acciones", ["Duplicar", cambiar, "Más información"],
                                  key=f"det_accion_{f['sub']}", label_visibility="collapsed",
                                  width="stretch")
    if accion in ("Duplicar", cambiar):
        with st.container(key="det_panel"):
            if accion == "Duplicar":
                _duplicar_movil(f)
            else:
                _confirmar_estado(f, cambiar)
    elif accion:
        # La gráfica grande y los datos ya están en la ventana: esta marca los muestra.
        st.markdown('<span class="det-mas"></span>', unsafe_allow_html=True)
    if accion:
        # Lo que se abre queda debajo: se suben los botones para que se vea. Va sin animación
        # para que ningún botón de confirmar pase por debajo del dedo.
        st.html(f"""<script>/* {accion} */ requestAnimationFrame(() => {{
            const b = document.querySelector('.st-key-det_acciones');
            if (b && b.offsetParent) b.scrollIntoView({{block: 'start'}});
        }});</script>""", unsafe_allow_javascript=True)


def _confirmar_estado(f, cambiar):
    """Encender puede gastar dinero: siempre pide confirmar y dice cuánto."""
    activar = cambiar == "Encender"
    if activar:
        tope = (f" Su presupuesto es de {_usd(f['presupuesto'])} al día."
                if f["presupuesto"] is not None else "")
        st.warning(f"Facebook puede empezar a gastar.{tope}")
    else:
        st.caption("Se pausa en Facebook y deja de gastar.")
    if st.button(f"Sí, {cambiar.lower()}", type="primary", key=f"det_estado_{f['sub']}",
                 use_container_width=True, on_click=_estado_desde_detalle, args=(f, activar)):
        st.rerun()      # cierra la ventana; el resultado sale en la lista


_OTRO_NUMERO = "otro"


def _elegir_numero(f, paginas, clave, candidatos=()) -> str:
    """Los números que ya se encontraron, los de esa página o uno escrito a mano. Devuelve solo
    dígitos ("" si falta)."""
    guardado = f"dupnums_{clave}"
    if guardado not in st.session_state:
        with st.spinner("Buscando los números de la página…"):
            st.session_state[guardado] = fb.numeros_de_paginas(
                paginas, f.get("cuenta_id"), f.get("conexion_id"))
    # Al final, los conectados en FlujoChat: sirven aunque Facebook no diga el de la página.
    conectados = {fb.solo_digitos(x["numero"]): x for x in flujochat_source.numeros_conectados() or []}
    opciones = []
    for n in (*candidatos, *st.session_state[guardado], *conectados):
        if n and not any(fb.mismo_numero(n, x) for x in opciones):
            opciones.append(n)
    regla = parejas.de(f.get("conexion_id"))
    if regla:                            # solo los que tienen página oficial en este perfil
        opciones = [n for n in opciones if any(parejas.mismo(n, p["numero"]) for p in regla["parejas"])]

    def etiqueta(n):
        x = next((v for k, v in conectados.items() if fb.mismo_numero(k, n)), None)
        estado = " · sin conexión en WhatsApp" if x and x["estado"] not in ("", "CONNECTED") else ""
        return f"+{n}" + (f" · {x['nombre'] or x['producto']} ({x['producto']}){estado}" if x else "")
    elegido = st.selectbox(
        "Número de WhatsApp de las copias", [*opciones, _OTRO_NUMERO], index=None,
        placeholder="Elige un número", key=f"dupnum_{clave}",
        format_func=lambda n: "Escribir otro número" if n == _OTRO_NUMERO else etiqueta(n),
        help="Debe estar conectado a la página del anuncio; si no, Facebook rechaza la copia.")
    if elegido != _OTRO_NUMERO:
        return elegido or ""
    numero = fb.solo_digitos(st.text_input(
        "Número con el código del país", key=f"dupnumt_{clave}", placeholder="+57 300 000 0000",
        help="Debe estar conectado a la página del anuncio; si no, Facebook rechaza la copia."))
    if numero and not 10 <= len(numero) <= 15:
        st.caption("Escríbelo completo, con el código del país.")
        return ""
    return numero


def _numero_y_producto(numero) -> str:
    """"+57 300 *** 4001 (Velas)", en Markdown. Dice si FlujoChat no conoce ese número."""
    prod = flujochat_source.producto_de_numero(numero)
    detras = (f"({_md(prod)})" if prod else "(ese número no está en ningún producto de FlujoChat)"
              if prod == "" else "(no se pudo preguntar a FlujoChat de qué producto es)")
    return f"**{_md(_numero_tapado(numero))}** {detras}"


def _numero_copias(f, nivel, clave) -> tuple:
    """El número de las copias, la página que le toca a ese número (si el Business tiene parejas) y el
    pixel, que es el del producto de la campaña."""
    elegidos, listo = _numero_de_las_copias(f, nivel, clave)
    previo = st.session_state.get(f"dupleido_{clave}")
    conjuntos = previo[1]["conjuntos"] if previo else []
    avisos, puede = fb.pixeles_de_copias(nivel, conjuntos, elegidos)
    listo = listo and puede
    for tipo, texto in avisos:
        getattr(st, tipo)(_md(texto))
    con = f.get("conexion_id")
    if nivel == "ad":                    # el conjunto ya existe: su página no se puede cambiar
        c = conjuntos[0] if conjuntos else None
        if c and c["numero"] and parejas.de(con):
            avisos, puede = fb.paginas_de_copias(conjuntos, {c["id"]: c["numero"]}, con)
            if puede and any(tipo == "warning" for tipo, _ in avisos):
                avisos, puede = [("error", "El conjunto usa una página que no es la de su número. Duplica el conjunto "
                                           "completo: la copia sale en la página correcta.")], False
            listo = listo and puede
            for tipo, texto in avisos:
                getattr(st, tipo)(texto)
        return elegidos, listo
    avisos, puede = fb.paginas_de_copias(conjuntos, elegidos, con)
    for tipo, texto in avisos:
        getattr(st, tipo)(texto)
    return elegidos, listo and puede


def _numero_de_las_copias(f, nivel, clave) -> tuple:
    """Muestra con qué WhatsApp quedarán las copias. Devuelve ({conjunto: número}, se puede crear).
    El número sale del conjunto original en Facebook, nunca del producto de FlujoChat."""
    obj, guardado = f.get("status_obj_id"), f"dupleido_{clave}"
    previo = st.session_state.get(guardado)
    if not previo or time.time() - previo[0] > 300 or previo[1]["error"]:
        with st.spinner("Leyendo el número de WhatsApp del original…"):
            previo = (time.time(), fb.leer_numeros(nivel, obj, f.get("conexion_id")))
        st.session_state[guardado] = previo
        st.session_state.pop(f"dupnums_{clave}", None)
    leido = previo[1]
    if leido["error"]:
        st.error(f"No se pudo leer el original, así que no se puede duplicar: {leido['error']}")
        return {}, False
    conjuntos = leido["conjuntos"]
    if not conjuntos:
        st.caption("El original no lleva a WhatsApp: las copias no llevan número.")
        return {}, True
    faltan = [c for c in conjuntos if not c["numero"]]
    if nivel == "ad":                    # se quedan en el conjunto que ya existe
        st.markdown("Los mensajes llegarán al mismo WhatsApp del conjunto"
                    + ("." if faltan else f": {_numero_y_producto(conjuntos[0]['numero'])}"))
        return {}, True
    numeros = {c["id"]: c["numero"] for c in conjuntos if c["numero"]}
    distintos = list(dict.fromkeys(numeros.values()))
    if len(distintos) == 1:
        st.markdown(f"Los mensajes llegarán al: {_numero_y_producto(distintos[0])}")
    elif distintos:
        st.markdown("Los mensajes llegarán al WhatsApp de cada conjunto:\n" + "\n".join(
            f"- {_md(c['nombre'])}: {_numero_y_producto(c['numero'])}"
            for c in conjuntos if c["numero"]))
    if len(conjuntos) == 1 and conjuntos[0]["numero"] and conjuntos[0]["fuente"] == "chats":
        st.caption("Es el número por el que entraron los chats de este anuncio.")
    if faltan:
        for c in faltan:
            quien = "El original" if len(conjuntos) == 1 else f"«{_md(c['nombre'])}»"
            if c["alerta"]:
                st.error(f"⚠️ {c['alerta']}. Elige con cuál deben quedar las copias.")
            else:
                st.warning(f"{quien} no tiene un número confirmado ("
                           + ("sale de la página" if c["fuente"] == "pagina" else
                              "es el que se pidió al copiarlo" if c["fuente"] == "pedido" else _md(c["motivo"]))
                           + "). Elige con cuál deben quedar las copias.")
        cambiar = faltan
    elif st.toggle("Usar otro número", key=f"dupotro_{clave}"):
        cambiar = conjuntos
    else:
        return numeros, True
    elegido = _elegir_numero(f, {c["page_id"] for c in cambiar}, clave,
                             list(dict.fromkeys(n for c in cambiar for n in c["candidatos"])))
    if not elegido:
        return numeros, False
    st.markdown(f"Los mensajes llegarán al que elegiste: {_numero_y_producto(elegido)}")
    return {**numeros, **{c["id"]: elegido for c in cambiar}}, True


def _usd_md(v) -> str:
    """Monto para Markdown: con dos «$» en un texto, Streamlit lo toma por una fórmula."""
    return _usd(v).replace("$", "\\$")


def _activar_al_duplicar(clave, diario, comparte="") -> tuple:
    """Interruptor «Activar al duplicar», encendido por defecto, con lo que empezaría a gastar.
    `diario`: US$ al día que se suman; None si las copias no traen presupuesto propio. Devuelve
    (activar, se puede seguir)."""
    activar = st.toggle("Activar al duplicar", value=True, key=f"dupact_{clave}")
    cuanto = (f"{_usd_md(diario)} al día" if diario is not None else comparte)
    if not activar:
        st.caption(f"Quedan en pausa. Al encenderlas gastarían {cuanto}." if diario is not None
                   else f"Quedan en pausa. {comparte}")
        return False, True
    st.markdown(f"Empieza a gastar **{cuanto}** en cuanto se active." if diario is not None
                else f"Empiezan a gastar en cuanto se activen. {comparte}")
    tope = _limites()["duplicar"]
    if diario is not None and round(diario, 2) > tope:
        return True, st.checkbox(f"Sí, quiero sumar {_usd_md(diario)} al día (es más de {_usd_md(tope)})",
                                 key=f"dupsi_{clave}_{diario:.2f}")
    return True, True


def _gasto_de_copias(f, nivel, n, presu) -> tuple:
    """(US$ al día que suman n copias o None, frase si no traen presupuesto propio)."""
    if nivel == "ad":
        return None, "Comparten el presupuesto de su conjunto."
    if f.get("budget_nivel") == "campaign":
        if nivel == "adset":
            return None, "Comparten el presupuesto de la campaña."
        # Cada campaña copiada lleva el presupuesto de la original.
        return ((n * f["presupuesto"], "") if f.get("presupuesto") is not None
                else (None, "Cada copia lleva el presupuesto de la campaña original."))
    return n * presu * (max(1, int(f.get("conjuntos") or 1)) if nivel == "campaign" else 1), ""


MAX_COPIAS_LOTE = 50


def _numeros_lote(sel) -> dict:
    """{conjunto: (número o "", por qué no)} de los elegidos; "no" si no manda a WhatsApp. Se lee de
    nuevo al abrir la ventana, una vez por conjunto."""
    leidos = st.session_state.setdefault("_lote_leidos", {})
    for f in sel:
        if f["sub"] not in leidos:
            r = fb.leer_numeros("adset", f.get("status_obj_id"), f.get("conexion_id"))
            c = (r["conjuntos"] or [None])[0]
            leidos[f["sub"]] = (
                ("", r["error"]) if r["error"] else ("no", "") if c is None else
                (c["numero"], c["alerta"] or ("el número sale de la página" if c["fuente"] == "pagina" else
                                              "el número no está comprobado" if c["fuente"] == "pedido"
                                              else c["motivo"])))
    return {f["sub"]: leidos[f["sub"]] for f in sel}


def _crear_lote(pedidos, activar, avance) -> None:
    """Duplica uno por uno y anota cada resultado en `avance`. Aquí no se dibuja nada: si la
    persona cierra la ventana a mitad, el lote termina igual."""
    for i, p in enumerate(pedidos):
        f = p["f"]
        try:
            res = fb.duplicar_objeto(
                "adset", f.get("status_obj_id"), p["n"],
                float(p["presu"] / (f.get("rate_c") or 1)) if p["presu"] is not None
                else float(f.get("presup_nat") or 0),
                activar=activar, conexion_id=f.get("conexion_id"), cuenta_id=f.get("cuenta_id"),
                cuenta_nombre=f.get("cuenta_nombre"), reutilizar_post=True, dry_run=False,
                moneda=f.get("moneda"),
                numeros={str(f.get("status_obj_id")): p["numero"]} if p["numero"] else {})
        except Exception as e:
            res = {"exitosas": [], "fallidas": [{"nombre": "", "error": type(e).__name__}]}
        ok = res.get("exitosas", [])
        motivos = [res["error_global"]] if res.get("error_global") else []
        motivos += [x["error"] for x in res.get("fallidas", [])]
        motivos += [f"Un anuncio no se copió: {m}" for x in ok for m in x.get("anuncios_fallidos") or []]
        avisos = [m for x in ok for m in x.get("avisos") or []]
        avance.append({"nombre": f["nombre"], "pedidas": p["n"], "hechas": len(ok),
                       "encendidas": sum(1 for x in ok if x.get("encendida")),
                       "motivos": list(dict.fromkeys(motivos)), "avisos": list(dict.fromkeys(avisos))})
        if res.get("limite"):       # Facebook frenó: insistir solo alarga la espera
            avance += [{"nombre": q["f"]["nombre"], "pedidas": q["n"], "hechas": 0, "encendidas": 0,
                        "motivos": ["No se intentó: Facebook frenó por límite de uso. "
                                    "Inténtalo más tarde."], "avisos": []} for q in pedidos[i + 1:]]
            break


def _resumen_lote(avance) -> None:
    hechas, pedidas = sum(r["hechas"] for r in avance), sum(r["pedidas"] for r in avance)
    enc = sum(r["encendidas"] for r in avance)
    texto = (f"Copias creadas: {hechas} de {pedidas}. "
             + (f"{enc} encendida" + ("s" if enc != 1 else "") if enc else "Ninguna encendida")
             + (f" y {hechas - enc} en pausa." if enc and hechas > enc else "."))
    (st.success if hechas == pedidas and not any(r["motivos"] for r in avance)
     else st.warning if hechas else st.error)(texto)
    for r in avance:
        linea = f"**{_md(r['nombre'])}**: {r['hechas']} de {r['pedidas']}"
        if r["motivos"]:
            st.error(linea + ". " + " ".join(_md(m) for m in r["motivos"]))
        elif r["avisos"]:
            st.warning(linea + ". " + " ".join(_md(m) for m in r["avisos"]))
        else:
            st.markdown(f":material/check: {linea}")
    if hechas:
        st.caption("Ya salen en la tabla. Pulsa **Recargar Facebook** para ponerlas al día. "
                   "Todo quedó en la Bitácora.")


@st.dialog("Duplicar varios conjuntos", width="large", on_dismiss="rerun")
def _dialog_lote():
    sel = st.session_state.get("lote_sel") or []
    avance = st.session_state.get("lote_avance")
    if avance:
        _resumen_lote(avance)
        if st.button("Listo", type="primary", key="lote_listo", use_container_width=True):
            _limpiar_seleccion(sel)
            st.rerun()
        return
    if not (fb.SDK_DISPONIBLE and fb._conexiones_efectivas()):
        st.info("Necesitas una conexión de Facebook activa para duplicar.")
        return
    with st.spinner("Leyendo los números de WhatsApp…"):
        numeros = _numeros_lote(sel)
    pedidos, fuera = [], []
    with st.container(key="lote"):
        for f in sel:
            sub, (numero, por_que) = f["sub"], numeros[f["sub"]]
            if not numero:
                fuera.append((f["nombre"], por_que))
                continue
            propio = f.get("budget_nivel") != "campaign"
            with st.container(key=f"lotef_{sub}", border=True):
                st.markdown(f"**{_md(f['nombre'])}**  \n" + (
                    "No manda a WhatsApp" if numero == "no" else _numero_y_producto(numero)))
                _aviso_ya_duplicada(f.get("status_obj_id"))
                with st.container(horizontal=True, gap="small", vertical_alignment="bottom"):
                    n = int(st.number_input("Copias", 1, 10, 1, 1, key=f"loten_{sub}"))
                    presu = (st.number_input("US$ al día por copia", min_value=0.5, value=4.0,
                                             step=1.0, key=f"lotep_{sub}") if propio else None)
                st.caption((f"Suma {_usd_md(n * presu)} al día" if propio
                            else "Comparte el presupuesto de su campaña")
                           + (f" · El original tiene {_usd_md(f['presupuesto'])}"
                              if propio and f.get("presupuesto") is not None else ""))
            pedidos.append({"f": f, "n": n, "presu": presu, "numero": "" if numero == "no" else numero})
    if fuera:
        st.warning("Sin un número confirmado, quedan fuera del lote. Duplícalos uno por uno para "
                   "elegir el número:\n" + "\n".join(f"- {_md(n)}: {_md(m)}" for n, m in fuera))
    if not pedidos:
        return
    copias = sum(p["n"] for p in pedidos)
    con_monto = [p for p in pedidos if p["presu"] is not None]
    total = sum(p["n"] * p["presu"] for p in con_monto) if con_monto else None
    st.markdown(f"**{len(pedidos)} conjunto{'s' if len(pedidos) != 1 else ''} · {copias} "
                f"copia{'s' if copias != 1 else ''}"
                + (f" · {_usd_md(total)} al día en total**" if total is not None else "**"))
    activar, listo = _activar_al_duplicar("lote", total, "Comparten el presupuesto de su campaña.")
    if copias > MAX_COPIAS_LOTE:
        st.warning(f"Máximo {MAX_COPIAS_LOTE} copias a la vez, para que Facebook no frene.")
        listo = False
    # La clave cambia con cada uso: un segundo toque mientras se crean no duplica otra vez.
    vez = st.session_state.setdefault("lote_vez", 0)
    if st.button(f"Duplicar y activar {copias}" if activar else f"Duplicar {copias} en pausa",
                 type="primary", key=f"lote_ok_{vez}", use_container_width=True, disabled=not listo):
        st.session_state["lote_vez"] = vez + 1
        st.session_state["lote_avance"] = avance = []
        with st.spinner(f"Creando {copias} copias, una por una. Puede tardar varios minutos…"):
            _crear_lote(pedidos, activar, avance)
        st.rerun(scope="fragment")


def _duplicar_movil(f):
    """Duplicar desde el celular: solo pide lo que sí cambia en Facebook."""
    sub, nivel = f["sub"], f.get("status_nivel", "ad")
    lbl = {"adset": "conjunto", "campaign": "campaña"}.get(nivel, "anuncio")
    if not (fb.SDK_DISPONIBLE and fb._conexiones_efectivas()):
        st.info("Necesitas una conexión de Facebook activa para duplicar.")
        return
    _aviso_ya_duplicada(f.get("status_obj_id"))
    # El anuncio copiado usa el presupuesto de su conjunto; con presupuesto de campaña, el de
    # la campaña. Solo se pide un monto cuando cada conjunto nuevo tiene el suyo.
    pide_monto = nivel != "ad" and f.get("budget_nivel") != "campaign"
    with st.container(horizontal=True, gap="small", key="det_dup_campos"):
        n = int(st.number_input("Copias", min_value=1, max_value=10, value=1, step=1,
                                key=f"det_dupn_{sub}"))
        presu = (st.number_input("US$ al día por conjunto", min_value=0.5, value=4.0, step=1.0,
                                 key=f"det_dupp_{sub}") if pide_monto else None)
    activar, seguir = _activar_al_duplicar(f"m_{sub}", *_gasto_de_copias(f, nivel, n, presu))
    numeros, listo = _numero_copias(f, nivel, f"m_{sub}")
    listo = listo and seguir
    # La clave cambia con cada uso: un segundo toque mientras se crean las copias ya no
    # corresponde a ningún botón y no duplica otra vez.
    k_res = f"det_dup_{sub}"
    vez = st.session_state.setdefault("det_dup_vez", 0)
    copias = f"{n} copia" + ("s" if n != 1 else "")
    sitio = st.empty()

    def boton(numero):
        que = copias if not st.session_state.get(k_res) else (
            f"otras {copias}" if n != 1 else "otra copia")
        return sitio.button(f"Duplicar y activar {que}" if activar
                            else f"Duplicar {que} en pausa", type="primary",
                            key=f"det_dupok_{sub}_{numero}", width="stretch",
                            disabled=not listo)
    if boton(vez):
        st.session_state["det_dup_vez"] = vez + 1
        st.session_state.pop(k_res, None)
        nativo = (presu / (f.get("rate_c") or 1)) if pide_monto else float(f.get("presup_nat") or 0)
        with st.spinner(f"Creando {copias}… No cierres esta ventana."):
            res = fb.duplicar_objeto(
                nivel, f.get("status_obj_id"), n, float(nativo), activar=bool(activar),
                conexion_id=f.get("conexion_id"), cuenta_id=f.get("cuenta_id"),
                cuenta_nombre=f.get("cuenta_nombre"), reutilizar_post=True, dry_run=False,
                moneda=f.get("moneda"), numeros=numeros)
        st.session_state[k_res] = _avisos_duplicado(res, nivel, lbl)
        boton(vez + 1)
    for tipo, texto in st.session_state.get(k_res) or []:
        getattr(st, tipo)(texto)


def _avisos_duplicado(res, nivel, lbl) -> list:
    """Resultado de duplicar como avisos: [("success" | "info" | "warning" | "error", texto)]."""
    avisos = [("error", res["error_global"])] if res.get("error_global") else []
    ok = res.get("exitosas", [])
    if ok:
        avisos.append(("success", f"{len(ok)} copia(s) de {lbl} creada(s)."))
        if nivel == "ad":
            nrp = res.get("post_reutilizado", 0)
            if res.get("post_id") and nrp:
                avisos.append(("info", f"{nrp} copia(s) usan la misma publicación "
                                       f"({res['post_id']}) → conservan interacciones."))
            avisos += [("warning", m) for m in dict.fromkeys(m for x in ok for m in x.get("avisos") or [])]
        else:
            numeros = list(dict.fromkeys(n for x in ok for n in x.get("numeros") or []))
            raros = list(dict.fromkeys(m for x in ok for m in x.get("avisos") or []))
            if numeros and not raros:
                avisos.append(("success", "Comprobado en Facebook: quedaron con el WhatsApp "
                                          + ", ".join(_md(_numero_tapado(n)) for n in numeros) + "."))
            avisos += [("warning", m) for m in raros]
            avisos.append(("info", "Ya salen al inicio de la página, en **Recién creadas en Meta**. "
                                   "Su estado cambia solo; no hace falta recargar."))
    # El conjunto se creó pero su anuncio no: sin este aviso la copia queda vacía sin que se note.
    sin_copiar = [m for x in ok for m in x.get("anuncios_fallidos") or []]
    if sin_copiar:
        avisos.append(("error", f"{len(sin_copiar)} anuncio(s) no se copiaron y su conjunto quedó "
                                "vacío. Facebook dijo: " + " | ".join(dict.fromkeys(sin_copiar))))
    avisos += [("error", f"{x['nombre']}: {x['error']}") for x in res.get("fallidas", [])]
    if any(t == "error" for t, _ in avisos):
        avisos.append(("info", "El motivo quedó guardado en la Bitácora."))
    return avisos


def _detalle_info(f):
    # Bloque "Rendimiento desde el último cambio" (mismo de la fila), en tiempo real.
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
            "Gasto (USD)": "Sin dato" if f.get("sin_gasto") else _usd(f["gasto"]),
            "Gasto (moneda cuenta)": (f"{_num(f.get('spend_nat'))} {f['moneda']}"
                                      if f.get("spend_nat") is not None else "—"),
            "Impresiones": (f"{int(f['impresiones']):,}".replace(",", ".")
                            if f.get("impresiones") is not None else "—"),
            "Clics": (f"{int(f['clics']):,}".replace(",", ".")
                      if f.get("clics") is not None else "—"),
            "CPM (USD)": _usd(f["cpm"]) if f["cpm"] is not None else "—",
            "CTR": _pct(f["ctr"]) if f["ctr"] is not None else "—",
            "Compras (Meta)": (int(f["compras_meta"]) if f.get("compras_meta") is not None else "—"),
            "Valor compras (Meta, USD)": (_usd((f.get("compras_valor_meta") or 0) * rate)
                                          if f.get("compras_valor_meta") is not None else "—"),
            "Conversaciones (Meta)": int(f["conv"]) if f["conv"] is not None else "—",
            "Ventas (tus fuentes)": f["num"],
            "Ingresos (tus fuentes, USD)": _usd(f["ingresos"]),
        }
        st.table(pd.DataFrame(list(ver.items()), columns=["Métrica", "Valor"]))


def _detalle_grafica(f):
    # Gráfica: gasto (Facebook) e ingresos (tus ventas). Rango de días configurable.
    ahora = db.ahora()
    _rangos = {"7 días": (7, "last_7d"), "14 días": (14, "last_14d"),
               "30 días": (30, "last_30d"), "90 días": (90, "last_90d")}
    _sel = st.segmented_control("Días de la gráfica", list(_rangos.keys()),
                                default="7 días", key=f"chart_dias_{f.get('sub')}") or "7 días"
    ndias, preset = _rangos[_sel]
    dias = [(ahora - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(ndias - 1, -1, -1)]
    rate = f.get("rate_c") or 1.0
    rango = fb._fechas(preset)
    if foto.cubre(*rango):
        serie = (None if f.get("sin_gasto") else
                 foto.serie(foto.actual(rango[0]), f.get("status_obj_id"), f.get("status_nivel", "ad"), *rango))
    else:
        serie = fb.serie_diaria(f.get("status_obj_id"), f.get("status_nivel", "ad"),
                                f.get("conexion_id"), date_preset=preset)
    sin_respuesta = serie is None      # Facebook falló: no es lo mismo que "gastó 0"
    gasto_por_dia = {s["date"]: s["spend"] * rate for s in (serie or []) if s.get("date")}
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
    if not sin_respuesta:
        fig.add_trace(go.Bar(x=etiquetas, y=gastos, name="Gasto (US$)", marker_color=NEU_HEX))
    fig.add_trace(go.Scatter(x=etiquetas, y=ingresos, name="Ingresos (US$)", mode="lines",
                             line=dict(color=ACC_HEX, width=2.5)))
    st.plotly_chart(_fig_editorial(fig, 280), use_container_width=True,
                    config={"displayModeBar": False})
    if sin_respuesta:
        st.caption("Facebook no respondió: la gráfica muestra solo los ingresos. El gasto de "
                   "estos días **no es 0**; cierra y vuelve a abrir esta ventana para reintentar.")
    elif not serie:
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
    elif r.get("eliminado"):
        st.session_state[key] = False
        st.session_state["_estado_msg"] = ("err" if activar else "ok", f"{f['nombre']}: {r['error']}")
    else:
        st.session_state[key] = not activar  # revertir el toggle
        st.session_state["_estado_msg"] = ("err", f"No se pudo cambiar el estado: {r['error']}")


def _aplicar_presupuesto(f, actual, nuevo, vigilar: bool):
    """Guarda el cambio al instante y lo envía a Facebook en SEGUNDO PLANO."""
    rate = f.get("rate_c") or 1.0
    nativo = (nuevo / rate) if rate else nuevo
    _cambiar_periodo_snapshot(f["ad_ids"], nativo)  # guarda snapshot del gasto
    _set_vigilancia(f["ad_ids"], vigilar)     # vigila o quita según el botón
    _bitacora_presupuesto(f, actual, nuevo)   # registra en la bitácora
    _ojo = " En vigilancia." if vigilar else ""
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


def _pop_presupuesto(f):
    st.markdown(f"**{esc_nombre(f)}**")
    actual = float(f["presupuesto"] or 0.0)
    st.caption(f"Presupuesto actual: {_usd(actual)}"
               + (f" ({_num(f['presup_nat'])} {f['moneda']})" if (f['moneda'] or 'USD').upper() != 'USD' else ""))
    if _presupuesto_repartido(f):
        st.warning(_MSG_REPARTIDO)
        return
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
        st.caption("Este anuncio está en vigilancia")

    # DOS botones: cambiar sin más, o vigilar (subrayar) + cambiar.
    cbt1, cbt2 = st.columns([1, 1.25])
    if cbt1.button("Cambiar presupuesto", type="primary", key=f"presbtn_{f['sub']}",
                   use_container_width=True):
        _aplicar_presupuesto(f, actual, nuevo, False)
        st.rerun()
    if cbt2.button("Cambiar y vigilar", icon=":material/visibility:", key=f"presbtnvig_{f['sub']}",
                   use_container_width=True,
                   help="Cambia el presupuesto Y deja el anuncio subrayado en vigilancia."):
        _aplicar_presupuesto(f, actual, nuevo, True)
        st.rerun()


def _pop_duplicar(f):
    # Duplica según el NIVEL de la vista actual (anuncio / conjunto / campaña).
    nivel = f.get("status_nivel", "ad")
    obj_id = f.get("status_obj_id")
    lbl = {"ad": "anuncio", "adset": "conjunto", "campaign": "campaña"}.get(nivel, "anuncio")
    st.markdown(f"**Duplicar {lbl}: {esc_nombre(f)}**")
    st.caption(f"Estás en la vista **{lbl}**. Se duplica el {lbl} de forma **manual** "
               "(sin `/copies`), reutilizando el mismo creativo → **conserva la publicación "
               "y su prueba social** (likes, comentarios, compartidos).")
    hay = bool(fb._conexiones_efectivas()) if fb.SDK_DISPONIBLE else False
    if not hay:
        st.info("Necesitas una conexión de Facebook activa para duplicar.")
        return
    n = st.number_input("Número de copias", min_value=1, max_value=10, value=1, step=1,
                        key=f"dupn_{f['sub']}")
    _aviso_ya_duplicada(obj_id)
    presu = st.number_input(f"Presupuesto por copia (USD)", min_value=0.0,
                            value=4.0, step=1.0, key=f"dupp_{f['sub']}",
                            help="Se aplica al conjunto nuevo (si la campaña no es CBO).")
    numeros, listo = _numero_copias(f, nivel, f"d_{f['sub']}")
    activar, seguir = _activar_al_duplicar(f"d_{f['sub']}",
                                           *_gasto_de_copias(f, nivel, int(n), presu))
    reutilizar = True
    dry = st.toggle("Solo comprobar (no crea nada)", value=False,
                    key=f"dupdry_{f['sub']}",
                    help="Facebook revisa la copia y dice si la aceptaría. No se crea nada.")
    # La clave cambia con cada uso: como viene encendido, un doble toque gastaría el doble.
    vez = st.session_state.setdefault("dup_vez", 0)
    if st.button("Comprobar con Facebook" if dry else "Duplicar y activar" if activar
                 else "Duplicar en pausa", type="primary", key=f"dupbtn_{f['sub']}_{vez}",
                 use_container_width=True, disabled=not listo or not (seguir or dry)):
        if not dry:
            st.session_state["dup_vez"] = vez + 1
        nativo = presu / (f["rate_c"] or 1)
        with st.spinner(f"{'Comprobando con Facebook' if dry else 'Duplicando'} ({lbl})..."):
            res = fb.duplicar_objeto(nivel, obj_id, int(n), float(nativo),
                                     activar=bool(activar), conexion_id=f.get("conexion_id"),
                                     cuenta_id=f.get("cuenta_id"),
                                     cuenta_nombre=f.get("cuenta_nombre"),
                                     reutilizar_post=bool(reutilizar), dry_run=bool(dry),
                                     moneda=f.get("moneda"), numeros=numeros)
            revision = fb.revisar_duplicado(
                nivel, obj_id, float(nativo), conexion_id=f.get("conexion_id"),
                cuenta_id=f.get("cuenta_id"), moneda=f.get("moneda"),
                numeros=numeros) if dry else []
        if dry:
            ok = res.get("exitosas", [])
            if res.get("error_global"):
                st.error(res["error_global"])
            rechazos = [x for x in revision if not x["ok"]]
            for x in rechazos:
                st.error(f"Facebook rechazaría esto. {x['que']}: {x['error']}")
            if revision and not rechazos:
                st.success("Facebook aceptaría la copia. No se creó nada.")
            with st.expander("Ver lo que se enviaría"):
                st.json(ok if ok else res)
            for x in res.get("fallidas", []):
                st.error(f"{x['nombre']}: {x['error']}")
            return
        for tipo, texto in _avisos_duplicado(res, nivel, lbl):
            getattr(st, tipo)(texto)


def esc_nombre(f):
    return _html.escape(str(f.get("nombre", "")))[:52]


# --------------------------------------------------------------------------- #
#  Render de la tabla rica (HTML)
# --------------------------------------------------------------------------- #
_TABLA_CSS = """
<style>
.mk{ display:none; margin-top:4px; font-size:12px; line-height:16px; color:var(--txt); white-space:normal; overflow-wrap:anywhere; }
.mk::before{ margin-right:6px; }
.st-key-tabla_ads{ font-variant-numeric:tabular-nums lining-nums; }
.big{ font-family:'Archivo',sans-serif; font-stretch:85%; font-size:14px; line-height:20px;
    font-weight:500; color:var(--txt); white-space:nowrap; }
.sub{ font-family:'Archivo',sans-serif; font-stretch:80%; font-size:12px; line-height:16px;
    color:var(--sub); white-space:nowrap; }
.gcell{ text-align:right; } .gcell.izq{ text-align:left; }
.gcell .eq, .gcell svg{ margin-left:auto; }
.gcell svg{ display:block; max-width:100%; }
.ad-name{ display:flex; align-items:flex-start; }
.ad-name .pt{ margin-top:6px; }
.ad-name > div{ min-width:0; flex:1; }
.ad-name .nm{ font-size:14px; line-height:20px; font-weight:500; color:var(--txt);
    display:flex; white-space:pre; }
.ad-name .n{ min-width:0; overflow:hidden; text-overflow:ellipsis; } .ad-name .nf{ flex:none; }
.ad-name .sub, .cta{ overflow:hidden; text-overflow:ellipsis; }
.vig{ text-decoration:underline; text-decoration-color:var(--acc); text-decoration-thickness:2px;
    text-underline-offset:4px; }
/* Encabezados: son botones (ordenan). Se alinean igual que su columna. */
.st-key-tabla_ads .th, .st-key-tabla_ads button[kind="tertiary"] p{
    font-family:'Archivo',sans-serif !important; font-stretch:85%; font-size:12px !important;
    line-height:16px !important; font-weight:500 !important; color:var(--sub) !important;
    white-space:nowrap !important; margin:0 !important; }
.st-key-tabla_ads .th{ text-align:right; } .st-key-tabla_ads .th.cen{ text-align:center; }
.st-key-tabla_ads button[kind="tertiary"]{ padding:0 !important; min-height:24px !important; height:24px;
    border:none !important; background:transparent !important; justify-content:flex-end !important; }
.st-key-tabla_ads button[kind="tertiary"] div, .st-key-tabla_ads button[kind="tertiary"] span{
    justify-content:flex-end !important; }
.st-key-sort_nombre button[kind="tertiary"], .st-key-sort_nombre button[kind="tertiary"] div,
.st-key-sort_nombre button[kind="tertiary"] span{ justify-content:flex-start !important; }
/* Casilla e interruptor, uno al lado del otro. */
.st-key-tabla_ads [data-testid="stHorizontalBlock"]:has(> [class*="st-key-sel_"]){ flex-wrap:nowrap !important; gap:6px !important; }
.st-key-tabla_ads [data-testid="stHorizontalBlock"] > :is([class*="st-key-sel_"], [class*="st-key-tg_"]){ width:auto !important; flex:none !important; min-width:0 !important; }
/* Columna con dos títulos (Conv. y Costo/conv.): uno debajo del otro, igual que sus cifras. */
.st-key-tabla_ads [data-testid="stColumn"] [data-testid="stColumn"] > [data-testid="stVerticalBlock"]:has(> [class*="st-key-sort_"]){ gap:0 !important; }
.st-key-tabla_ads .st-key-sort_conv button, .st-key-tabla_ads .st-key-sort_costo_conv button{ min-height:18px !important; height:18px !important; }
.st-key-tabla_ads .st-key-sort_utilidad_mod button{ height:auto !important; }
.st-key-tabla_ads .st-key-sort_utilidad_mod button p{ white-space:normal !important; text-align:right; }
.st-key-tabla_ads button[kind="tertiary"]:hover p,
.st-key-tabla_ads button[kind="tertiary"].orden p{ color:var(--txt) !important; }
/* Filas juntas: el aire va dentro de cada una, así el verde la llena de línea a línea. */
.st-key-tabla_ads{ gap:0 !important; }
.st-key-tabla_ads > [data-testid="stLayoutWrapper"], .st-key-tabla_ads > div > [data-testid="stLayoutWrapper"]{
    padding:0; }
.st-key-tabla_ads [data-testid="stHorizontalBlock"]{ gap:8px !important; }
.st-key-tabla_ads [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] .fm){ padding:6px 8px; }
.st-key-tabla_ads [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] .fm):hover{ background:var(--surf2); }
.st-key-tabla_ads [data-testid="stColumn"]{ min-width:0 !important; }
.st-key-tabla_ads [data-testid="stMarkdownContainer"]{ margin-bottom:0 !important; }
.st-key-tabla_ads [data-testid="stColumn"] [data-testid="stVerticalBlock"]{ gap:8px !important; }
hr.rowline{ margin:0 !important; border:none; border-top:1px solid var(--card-brd); }
/* Fila de títulos fija al bajar. El hermano del ancla puede ser stLayoutWrapper o stHorizontalBlock. */
[data-testid="stElementContainer"]:has(.tbl-hdr-anchor) + *{
    position:sticky; top:0; z-index:30; background:var(--surf2); padding:6px 8px !important; border-radius:8px 8px 0 0; }
/* Info / Presupuesto / Duplicar: botones cuadrados de 36 px, discretos */
html body .stApp .st-key-tabla_ads [data-testid="stElementContainer"]:has(.iconbtn-anchor) + [data-testid="stElementContainer"] button{
    width:36px !important; min-width:36px; min-height:36px !important; height:36px; padding:0 !important;
    border:1px solid transparent !important; }
html body .stApp .st-key-tabla_ads [data-testid="stElementContainer"]:has(.iconbtn-anchor) + [data-testid="stElementContainer"] button *{
    color:var(--sub) !important; -webkit-text-fill-color:var(--sub) !important; }
html body .stApp .st-key-tabla_ads [data-testid="stElementContainer"]:has(.iconbtn-anchor) + [data-testid="stElementContainer"] button:hover{
    background:var(--surf2) !important; border-color:var(--card-brd) !important; }
html body .stApp .st-key-tabla_ads [data-testid="stElementContainer"]:has(.iconbtn-anchor) + [data-testid="stElementContainer"] button:hover *{
    color:var(--txt) !important; -webkit-text-fill-color:var(--txt) !important; }
/* Si no cabe, la tabla se desliza de lado: ninguna cifra se parte en dos líneas. */
@container pagina (max-width:1180px){
    .st-key-tabla_ads [data-testid="stHorizontalBlock"]{ gap:4px !important; }
    .st-key-tabla_ads .big{ font-stretch:75%; font-size:13px; }
    .st-key-tabla_ads .th, .st-key-tabla_ads button[kind="tertiary"] p{ font-stretch:70%; }
    .st-key-tabla_ads .sub{ font-stretch:72%; }
}
@container pagina (max-width:1040px){
    .st-key-tabla_ads{ overflow-x:auto !important; overscroll-behavior-x:contain; padding-bottom:8px; }
    .st-key-tabla_ads [data-testid="stHorizontalBlock"]{ flex-wrap:nowrap !important; }
    .st-key-tabla_ads > *{ min-width:1080px !important; }
}
/* ===== Celular: una línea por fila (nombre, Gasto y ROAS); al tocarla se abre el detalle ===== */
/* En computador no se ve nada de esto. Se oculta el contenedor: si no, deja un hueco. */
[data-testid="stLayoutWrapper"]:has(> .st-key-solo_movil),
[data-testid="stLayoutWrapper"]:has(> .st-key-det_movil),
.st-key-tabla_ads [data-testid="stElementContainer"]:has(.fm){ display:none; }
.neutro-t{ color:var(--sub) !important; }
/* «Número distinto» se lee completo: los dos números son lo importante. */
.ad-name .sub:has(.dist){ white-space:normal !important; }
@media (max-width:940px), (min-width:560px) and (max-height:500px) and (orientation:landscape) and (pointer:coarse){
    /* Nota e interruptor "Seleccionar" comparten una línea */
    .st-key-tabla_nota{ min-height:40px; justify-content:center; padding-right:152px; }
    .st-key-tabla_nota p{ font-size:12px !important; line-height:16px !important; }
    .st-key-tabla_nota p::after{ content:" · Toca para ver más"; }
    [data-testid="stLayoutWrapper"]:has(> .st-key-solo_movil){ display:flex; width:auto !important; align-self:flex-end;
        height:40px; margin-top:-56px; }
    .st-key-solo_movil label{ min-height:40px; align-items:center; }
    .st-key-solo_movil *{ white-space:nowrap; }
    .st-key-tabla_ads{ overflow:visible !important; padding-bottom:0; --fm-cols:minmax(0,1fr) 76px 60px; }
    .st-key-tabla_ads > *{ min-width:0 !important; }
    .st-key-tabla_ads > [data-testid="stLayoutWrapper"], .st-key-tabla_ads > div > [data-testid="stLayoutWrapper"]{ padding:0; }
    /* La fila: se muestra la línea de celular y se esconde la rejilla de 14 columnas. */
    .st-key-tabla_ads [data-testid="stElementContainer"]:has(.fm){ display:block; width:100%; }
    .st-key-tabla_ads [data-testid="stElementContainer"]:has(.fm) ~ *{ display:none !important; }
    .fm{ display:grid; grid-template-columns:var(--fm-cols); gap:8px; align-items:center; height:52px; padding:0 8px; }
    .fm-n{ display:flex; align-items:center; min-width:0; font-size:14px; line-height:20px; font-weight:500;
        color:var(--txt); white-space:pre; }
    .fm-n .pt{ flex:none; margin-top:0; }
    .fm-t{ min-width:0; overflow:hidden; text-overflow:ellipsis; } .fm-f{ flex:none; }
    .fm-i{ min-width:0; }
    .fm-o .o1{ overflow:hidden; text-overflow:ellipsis; } .fm-o .o2{ flex:none; }
    .fm-o{ display:flex; padding-left:16px; overflow:hidden; text-overflow:ellipsis; white-space:pre; font-size:12px;
        line-height:16px; font-weight:400; font-stretch:80%; color:var(--sub); }
    .fm:has(.dist){ height:auto; min-height:52px; padding-block:8px; } .fm-o:has(.dist){ white-space:normal; }
    .fm-v{ text-align:right; min-width:0; }
    .st-key-tabla_ads .fm-v .big{ font-size:15px; line-height:20px; font-stretch:85%; }
    .fm-l{ position:absolute; width:1px; height:1px; overflow:hidden; clip-path:inset(50%); white-space:nowrap; }
    .st-key-tabla_ads [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] .fm){ position:relative; display:flex !important; flex-wrap:nowrap !important; align-items:center; gap:0 !important; padding:0; }
    .st-key-tabla_ads [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] .fm) > [data-testid="stColumn"]{ display:none !important; }
    .st-key-tabla_ads [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] .fm) > [data-testid="stColumn"]:has(.fm){ display:block !important; flex:1 1 0 !important; width:auto !important; }
    /* El botón Info cubre toda la fila, invisible: tocar la fila es tocar ese botón. */
    .st-key-tabla_ads [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] .fm) > [data-testid="stColumn"]:has([class*="st-key-info_"]){ display:block !important; position:absolute; inset:0; width:auto !important; z-index:1; }
    .st-key-tabla_ads [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] .fm) > [data-testid="stColumn"]:has([class*="st-key-info_"]) :is([data-testid="stVerticalBlock"], [class*="st-key-info_"], [class*="st-key-info_"] div){ width:100% !important; height:100% !important; }
    .st-key-tabla_ads [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] .fm) > [data-testid="stColumn"]:has([class*="st-key-info_"]) [data-testid="stElementContainer"]:has(.iconbtn-anchor){ display:none; }
    html body .stApp .st-key-tabla_ads [data-testid="stElementContainer"]:has(.iconbtn-anchor) + [data-testid="stElementContainer"][class*="st-key-info_"] button{ width:100% !important; height:100% !important; min-height:40px !important; border:0 !important;
        border-radius:4px !important; background:transparent !important; }
    html body .stApp .st-key-tabla_ads [data-testid="stElementContainer"]:has(.iconbtn-anchor) + [data-testid="stElementContainer"][class*="st-key-info_"] button *{ opacity:0; }
    html body .stApp .st-key-tabla_ads [data-testid="stElementContainer"]:has(.iconbtn-anchor) + [data-testid="stElementContainer"][class*="st-key-info_"] button:active{ background:color-mix(in srgb, var(--txt) 8%, transparent) !important; }
    html body .stApp .st-key-tabla_ads [data-testid="stElementContainer"]:has(.iconbtn-anchor) + [data-testid="stElementContainer"][class*="st-key-info_"] button:focus-visible{ outline:2px solid var(--acc) !important; outline-offset:-2px; }
    /* "Seleccionar": aparece la casilla a la izquierda; el resto de la fila sigue abriendo el detalle. */
    .st-key-tabla_ads [class*="st-key-tg_"]{ display:none; }
    .stApp:has(.st-key-movil_seleccionar input:checked) .st-key-tabla_ads [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] .fm) > [data-testid="stColumn"]:first-child{ display:block !important; flex:0 0 40px !important; width:40px !important; }
    .stApp:has(.st-key-movil_seleccionar input:checked) .st-key-tabla_ads [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] .fm) > [data-testid="stColumn"]:has([class*="st-key-info_"]){ left:40px; }
    .st-key-tabla_ads [class*="st-key-sel_"] label{ width:40px; padding-left:8px; min-height:40px; align-items:center; }
    /* Títulos: nombre, Gasto y ROAS; se tocan para ordenar. */
    [data-testid="stElementContainer"]:has(.tbl-hdr-anchor) + * > [data-testid="stHorizontalBlock"] > [data-testid="stColumn"]:not(:has([class*="st-key-sort_"])),
    [data-testid="stElementContainer"]:has(.tbl-hdr-anchor) + * [data-testid="stColumn"] [data-testid="stColumn"]:not(:has(.st-key-sort_nombre, .st-key-sort_gasto, .st-key-sort_roas)){ display:none !important; }
    .st-key-tabla_ads [data-testid="stColumn"] [data-testid="stHorizontalBlock"]:has([class*="st-key-sort_"]){
        display:grid !important; grid-template-columns:var(--fm-cols); gap:8px !important; padding:0 8px; }
    .st-key-tabla_ads [data-testid="stColumn"] [data-testid="stColumn"]:has([class*="st-key-sort_"]){ width:auto !important; }
    .st-key-tabla_ads button[kind="tertiary"]{ height:36px; min-height:36px !important; }
    .st-key-tabla_ads .th, .st-key-tabla_ads button[kind="tertiary"] p{ font-size:13px !important; font-stretch:85%; }
    /* Quedan fijos debajo de la barra del menú, para que la flecha no los tape. */
    [data-testid="stElementContainer"]:has(.tbl-hdr-anchor) + *{ padding:0 !important; }
    .stApp:has([data-testid="stHeader"] button) [data-testid="stHeader"]{
        background:var(--bg) !important; height:48px !important; min-height:48px; }
    .stApp:has([data-testid="stHeader"] button) [data-testid="stElementContainer"]:has(.tbl-hdr-anchor) + *{ top:48px; }
    /* Ventana de detalle: cifras, mini gráfica, presupuesto y acciones. Lo demás (gráfica
       grande y datos) se ve con "Más información". */
    [data-testid="stLayoutWrapper"]:has(> .st-key-det_movil){ display:flex; order:1; }
    [data-testid="stLayoutWrapper"]:has(> .st-key-det_grafica){ order:2; }
    [data-testid="stLayoutWrapper"]:has(> .st-key-det_info){ order:3; }
    [data-testid="stDialog"]:not(:has(.det-mas)) [data-testid="stLayoutWrapper"]:is(:has(> .st-key-det_grafica), :has(> .st-key-det_info)){ display:none; }
    [data-testid="stDialog"] [data-testid="stElementContainer"]:has(> [data-testid="stHtml"]){ display:none; }
    /* Sube desde abajo, a todo el ancho; el título y la X quedan fijos y lo demás se desliza.
       La altura es fija: si creciera hacia arriba al elegir un monto, al tocar "+" varias veces
       seguidas el siguiente toque caería sobre el botón que confirma el cambio. */
    [data-testid="stDialog"]:has(.st-key-det_movil) > div{ align-items:flex-end; justify-content:center; padding:0 !important; height:100%; }
    [data-testid="stDialog"]:has(.st-key-det_movil) div[role="dialog"]{ display:flex; flex-direction:column; width:100% !important;
        max-width:600px !important; height:min(94dvh, 740px); margin:0 !important; border-radius:16px 16px 0 0 !important; border-width:1px 0 0 !important; }
    [data-testid="stDialog"]:has(.st-key-det_movil) div[role="dialog"] > div:first-child{ flex:none; padding:12px 64px 8px 16px !important; }
    [data-testid="stDialog"]:has(.st-key-det_movil) div[role="dialog"] > div:first-child p{ font-size:13px !important; line-height:20px !important;
        font-weight:500 !important; color:var(--sub) !important; }
    [data-testid="stDialog"]:has(.st-key-det_movil) div[role="dialog"] > div:nth-child(2){ flex:1 1 0; overflow-y:auto; overscroll-behavior:contain;
        padding:0 16px calc(16px + env(safe-area-inset-bottom)) !important; }
    [data-testid="stDialog"]:has(.st-key-det_movil) div[role="dialog"] > div:nth-child(2) > [data-testid="stVerticalBlock"]{ height:auto !important; }
    [data-testid="stDialog"]:has(.st-key-det_movil) div[role="dialog"] > button[aria-label="Close"]{ top:0 !important; right:4px !important;
        width:44px !important; height:44px !important; }
    [data-testid="stDialog"] [data-testid="stVerticalBlock"]:has(> [data-testid="stLayoutWrapper"] > .st-key-det_movil){ gap:8px; }
    [data-testid="stDialog"]:has(.st-key-det_movil) h4{ padding:0 !important; font-size:16px !important; line-height:22px !important; overflow-wrap:anywhere; }
    [data-testid="stDialog"]:has(.st-key-det_movil) h4 + *{ display:none; }
    [data-testid="stDialog"]:has(.st-key-det_movil) [data-testid="stMarkdownContainer"]:has(> :is(h4, [data-testid="stHeadingWithActionElements"])),
    [data-testid="stDialog"]:has(.st-key-det_movil) [data-testid="stElementContainer"]:has(h4) :is([data-testid="stMarkdownContainer"], p),
    [data-testid="stDialog"]:has(.st-key-det_movil) [data-testid="stElementContainer"]:has(h4) + [data-testid="stElementContainer"] [data-testid="stMarkdownContainer"]{ margin-bottom:0 !important; }
    [data-testid="stDialog"]:has(.st-key-det_movil) [data-testid="stElementContainer"]:has(h4) + [data-testid="stElementContainer"] p{
        font-family:'Archivo',sans-serif; font-stretch:75%; font-size:12px !important; line-height:16px !important; overflow-wrap:anywhere; }
    .st-key-det_movil, .st-key-det_pres, .st-key-det_acciones{ gap:12px !important; }
    .st-key-det_movil [data-testid="stMarkdownContainer"]{ margin-bottom:0 !important; }
    .det-pie{ margin-bottom:8px; outline:none; }
    .det-num{ white-space:normal !important; overflow-wrap:anywhere; margin-bottom:12px; }
    .det{ display:grid; grid-template-columns:repeat(4, minmax(0,auto)); justify-content:space-between; gap:8px;
        font-variant-numeric:tabular-nums lining-nums; }
    .det > div{ display:flex; flex-direction:column; min-width:0; }
    .det .big{ font-size:16px; line-height:24px; }
    .mini{ margin-top:16px; font-variant-numeric:tabular-nums lining-nums; }
    .mini-t{ display:flex; justify-content:space-between; align-items:baseline; gap:8px; font-size:13px;
        line-height:20px; font-weight:500; color:var(--txt); }
    .mini-t .big{ font-size:16px; }
    .mini-g{ position:relative; display:grid; grid-auto-flow:column; grid-auto-columns:minmax(0,1fr);
        align-items:end; justify-items:center; height:56px; margin:8px 0 0 72px; border-bottom:1px solid var(--card-brd); }
    .mini-g i{ display:block; width:20px; max-width:70%; min-height:1px; background:var(--acc); border-radius:3px 3px 0 0; }
    .mini-g svg{ position:absolute; inset:0; width:100%; height:100%; overflow:visible; }
    .mini-g polyline{ fill:none; stroke:var(--txt); stroke-width:2; stroke-linejoin:round; stroke-linecap:round;
        vector-effect:non-scaling-stroke; }
    .mini-g polyline.b{ stroke:var(--card); stroke-width:5; }
    .mini table{ width:100%; table-layout:fixed; border-collapse:collapse; margin:4px 0 0; }
    .mini tr{ border:0 !important; background:none !important; }
    .mini :is(th, td){ padding:0 !important; border:0 !important; background:none !important; font-family:'Archivo',sans-serif;
        font-stretch:78%; font-size:12px; line-height:18px; font-weight:400; text-align:center; color:var(--txt) !important; }
    .mini th{ width:72px; text-align:left; } .mini :is(th, tr.d td){ color:var(--sub) !important; }
    .mini .k{ display:inline-block; width:10px; height:10px; margin-right:6px; border-radius:2px; background:var(--acc); vertical-align:-1px; }
    .mini .k.g{ height:2px; border-radius:1px; background:var(--txt); vertical-align:3px; }
    /* Espacio para que los botones lleguen arriba: así el de confirmar nunca queda donde se tocó. */
    .st-key-det_acciones:has(.st-key-det_panel){ min-height:calc(min(94dvh, 740px) - 57px); }
    .st-key-det_panel{ gap:12px !important; }
    .st-key-det_pres{ padding-top:12px; border-top:1px solid var(--card-brd); }
    /* "Más información": gráfica grande y fichas en 2 x 2 */
    .st-key-det_grafica [data-testid="stElementContainer"]:has(> [data-testid="stButtonGroup"]){ width:100% !important; }
    .st-key-det_grafica{ gap:8px !important; } .st-key-det_info{ gap:12px !important; padding-bottom:8px; }
    .st-key-det_info [data-testid="stMarkdownContainer"]{ margin-bottom:0 !important; }
    .st-key-det_info [data-testid="stElementContainer"]:has(+ [data-testid="stLayoutWrapper"] [data-testid="stMetric"]){ display:none; }
    .st-key-det_info [data-testid="stHorizontalBlock"]{ display:grid !important; grid-template-columns:1fr 1fr; gap:12px 8px !important; }
    .st-key-det_info [data-testid="stColumn"]{ width:auto !important; min-width:0 !important; }
    .st-key-det_info [data-testid="stMetricValue"], .st-key-det_info [data-testid="stMetricValue"] *{ font-size:16px !important; line-height:24px !important; }
    .st-key-det_info [data-testid="stMetricDelta"], .st-key-det_info [data-testid="stMetricDelta"] *{ font-family:'Archivo',sans-serif;
        font-stretch:75%; font-size:12px !important; }
    .st-key-det_info [data-testid="stMetricDelta"] svg{ width:12px; height:12px; }
    .st-key-det_info [data-testid="stExpander"] summary{ min-height:44px; }
    .det-cambio{ font-size:13px; line-height:20px; color:var(--sub); } .det-cambio b{ color:var(--txt); font-weight:500; }
    /* Botones de 44 px que siempre caben en una línea y nunca cambian de sitio */
    :is(.st-key-det_movil, .st-key-det_grafica) [data-testid="stButtonGroup"], :is(.st-key-det_movil, .st-key-det_grafica) [data-testid="stButtonGroup"] [role]:has(> button){ width:100%; }
    :is(.st-key-det_movil, .st-key-det_grafica) [data-testid="stButtonGroup"] :has(> button){
        display:flex; flex-wrap:nowrap !important; gap:6px; width:100%; max-width:100%; }
    html body .stApp :is(.st-key-det_movil, .st-key-det_grafica) [data-testid="stButtonGroup"] button,
    [data-testid="stDialog"] :is(.st-key-det_movil, .st-key-det_grafica) [data-testid="stButtonGroup"] button{
        flex:1 1 auto !important; width:auto !important; min-width:0; margin:0; padding:0 4px !important; height:44px !important; min-height:44px !important;
        border:1px solid var(--brd2) !important; border-radius:8px !important; }
    :is(.st-key-det_movil, .st-key-det_grafica) [data-testid="stButtonGroup"] button p{ font-size:13px !important; white-space:nowrap; }
    .st-key-det_movil .stButton button{ min-height:44px; padding:0 8px; } .st-key-det_movil .stButton button p{ white-space:nowrap; }
    /* − y + grandes, uno a cada lado del monto. 16 px: con menos, el iPhone agranda la pantalla al escribir. */
    .st-key-det_movil [data-testid="stNumberInputContainer"]{ height:48px !important; }
    .st-key-det_movil [data-testid="stNumberInputContainer"] input{ font-size:16px !important; text-align:center; }
    .st-key-det_movil [data-testid="stNumberInputContainer"] > div:last-child{ display:contents; }
    .st-key-det_movil [data-testid="stNumberInputContainer"] > div:first-child{ order:1; flex:1 1 0; min-width:0; }
    .st-key-det_movil [data-testid="stNumberInputContainer"] button{ width:48px !important; min-width:48px; height:100% !important; }
    .st-key-det_movil [data-testid="stNumberInputContainer"] button svg{ width:12px; height:12px; }
    .st-key-det_movil [data-testid="stNumberInputStepUp"]{ order:2; }
}
@media (max-width:940px) and (max-height:680px){
    .st-key-det_movil, .st-key-det_pres, .st-key-det_acciones{ gap:8px !important; }
    .mini{ margin-top:8px; } .mini-g{ height:44px; } .st-key-det_pres{ padding-top:8px; } .det-pie{ margin-bottom:4px; }
}
/* Bloque "Rendimiento desde el último cambio" (ventana Info) */
.perf-block{ display:flex; flex-wrap:wrap; align-items:center; gap:8px 24px; padding:12px 16px;
    background:var(--surf2); border:1px solid var(--card-brd); border-radius:8px;
    font-size:13px; line-height:20px; color:var(--sub); font-variant-numeric:tabular-nums lining-nums; }
.perf-block b{ color:var(--txt); font-weight:500; }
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
@import url('https://fonts.googleapis.com/css2?family=Archivo:wdth,wght@62..125,400..700&family=Inter:wght@400;500;600&display=swap');
[data-testid="stSidebar"], [data-testid="stSidebarCollapsedControl"],
[data-testid="collapsedControl"], header[data-testid="stHeader"], [data-testid="stToolbar"]{ display:none !important; }
[data-testid="stAppViewContainer"], .stApp{ background:var(--bg) !important; }
[data-testid="stElementContainer"]:has([data-testid="stMarkdownContainer"] > style:only-child){ display:none !important; }
/* Centrado con márgenes automáticos: si la pantalla es baja, se puede subir hasta el logo. */
[data-testid="stMain"]{ display:flex !important; align-items:center !important; justify-content:flex-start !important; min-height:100vh; }
[data-testid="stMainBlockContainer"], .block-container{ max-width:432px !important; width:100%;
    margin-block:auto !important; padding:32px 16px !important; }
.stApp, .stApp [data-testid="stMarkdownContainer"], .stApp p, .stApp label, .stApp input, .stApp button{ font-family:'Inter',sans-serif; color:var(--txt); }

[data-testid="stMarkdownContainer"]:has(> .login-brand),
[data-testid="stMarkdownContainer"]:has(> .login-cardtitle),
[data-testid="stMarkdownContainer"]:has(> .login-feats2){ margin-bottom:0 !important; }
.login-brand{ margin:0 0 8px; }
.login-logo{ width:48px; height:48px; margin:0 0 24px; border-radius:12px; color:var(--on-signal);
    background:var(--signal); display:flex; align-items:center; justify-content:center; }
.login-logo svg{ width:28px; height:28px; }
.login-title, .login-title *{ font-family:'Archivo',sans-serif !important; font-stretch:80% !important;
    font-weight:600 !important; font-size:32px !important; line-height:40px !important; margin:0; padding:0 !important;
    color:var(--txt) !important; -webkit-text-fill-color:var(--txt) !important; }
.login-sub{ color:var(--sub) !important; font-size:14px !important; line-height:20px !important; margin:8px 0 0 !important; }

.st-key-login_card{ padding:24px !important; background:var(--card) !important;
    border:1px solid var(--card-brd) !important; border-radius:12px !important; }
.login-cardtitle{ font-size:16px; line-height:24px; font-weight:500; color:var(--txt); }
.stTextInput label p{ color:var(--sub) !important; font-size:13px !important; line-height:20px !important; }
[data-testid="stTextInputRootElement"]{ background:var(--bg) !important; border:1px solid var(--brd2) !important;
    border-radius:8px !important; min-height:44px; }
[data-testid="stTextInputRootElement"] *{ background-color:transparent !important; border-color:transparent !important; }
.stTextInput input{ color:var(--txt) !important; font-size:14px !important; }
.stTextInput input::placeholder{ color:var(--ter) !important; opacity:1; }
.stTextInput button svg{ fill:var(--sub) !important; }
[data-testid="stTextInputRootElement"]:focus-within{ border-color:var(--acc) !important;
    box-shadow:0 0 0 1px var(--acc) !important; }
html body .stApp .stButton button{ width:100%; min-height:44px; border-radius:8px !important;
    border:1px solid transparent !important; background:var(--signal) !important; box-shadow:none !important;
    transition:background-color .15s cubic-bezier(.22,1,.36,1), transform .15s cubic-bezier(.22,1,.36,1); }
html body .stApp .stButton button:hover{ background:color-mix(in srgb, var(--signal) 88%, var(--txt)) !important; }
html body .stApp .stButton button:active{ transform:scale(.98); }
html body .stApp .stButton button:focus-visible{ outline:2px solid var(--acc) !important; outline-offset:2px; }
html body .stApp .stButton button p{ color:var(--on-signal) !important; font-size:14px !important; font-weight:500; }

.login-feats2{ display:grid; gap:8px; margin:8px 0 0; }
.login-feats2 .feat{ display:flex; align-items:center; gap:8px; color:var(--sub); font-size:13px; line-height:20px; }
.login-feats2 .feat span{ color:var(--sub); }
.login-feats2 .feat svg{ width:16px; height:16px; flex:none; stroke:var(--sub); }
.login-foot{ color:var(--ter); font-size:12px; line-height:16px; margin-top:16px; }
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
  <p class="login-sub">Gasto, ventas y ganancia de tus anuncios de Facebook</p>
</div>
"""

_LOGIN_FEATS = """
<div class="login-feats2">
  <div class="feat">
    <svg viewBox="0 0 24 24" fill="none" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">
      <rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/>
      <rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/></svg>
    <span>Campañas, conjuntos y anuncios</span>
  </div>
  <div class="feat">
    <svg viewBox="0 0 24 24" fill="none" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">
      <path d="M3 3v18h18"/><path d="M7 15l4-5 3 3 5-7"/></svg>
    <span>ROAS, gasto y presupuesto de hoy</span>
  </div>
  <div class="feat">
    <svg viewBox="0 0 24 24" fill="none" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">
      <path d="M10 13a5 5 0 0 0 7 0l3-3a5 5 0 0 0-7-7l-1 1"/>
      <path d="M14 11a5 5 0 0 0-7 0l-3 3a5 5 0 0 0 7 7l1-1"/></svg>
    <span>Ventas de Google Sheets y Supabase</span>
  </div>
</div>
"""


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
    # Entrada desde FlujoChat: permiso firmado que vence en minutos y sirve una vez (sso.py).
    # No se guarda en la URL: si se recarga, FlujoChat pide un permiso nuevo.
    permiso = st.query_params.get("sso")
    if permiso:
        del st.query_params["sso"]
        if sso.verificar(permiso):
            st.session_state["_auth_ok"] = True
            return
    # Sesión recordada en la URL (sobrevive el F5/recarga del navegador).
    if st.query_params.get("s") == _auth_token():
        st.session_state["_auth_ok"] = True
        return

    _preparar_hoy()      # mientras se escribe la contraseña
    st.markdown(_LOGIN_CSS, unsafe_allow_html=True)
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
    st.markdown(f'<div class="login-foot">{_html.escape(APP_VERSION)} · Hecho por Daniel M</div>',
                unsafe_allow_html=True)
    st.stop()


# --------------------------------------------------------------------------- #
#  Sección — Conexiones (multi-Business / tokens)
# --------------------------------------------------------------------------- #
def _limpiar_cache_insights():
    """Cambiaron las conexiones: la foto se vuelve a tomar por detrás."""
    threading.Thread(target=foto.tomar, kwargs={"a_fondo": True, "max_edad": 0}, daemon=True).start()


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


def _parejas_de_conexion(c):
    """La página de Facebook con la que sale cada número de este Business."""
    regla = parejas.de(c["id"])
    n = len(regla.get("parejas", []))
    with st.expander(f"Página de cada número ({n} pareja{'s' if n != 1 else ''})" if regla
                     else "Página de cada número (sin definir)"):
        st.caption("Una pareja por línea. Al duplicar se usa siempre la página del número, y FlujoChat lo respeta al "
                   "crear campañas. Un número sin pareja no se puede usar. Si la dejas vacía, no hay restricción.")
        with st.form(f"form_parejas_{c['id']}"):
            texto = st.text_area("Número → página", value=regla.get("texto", ""), height=140, placeholder=(
                "3001234567 → Nombre de la página (123456789)\nOtra página (987654321) → sin número"))
            if st.form_submit_button("Guardar parejas", type="primary"):
                datos = parejas.leer_texto(texto)
                faltan = datos["errores"]
                if texto.strip() and not (datos["parejas"] or datos["vetadas"]):
                    faltan = faltan or ["No encontré ninguna pareja. Escribe una por línea, con una flecha →."]
                if not faltan and any(not x["pagina_id"] for x in datos["parejas"] + datos["vetadas"]):
                    paginas = fb.paginas_de_la_clave(c["id"])
                    faltan = (["Facebook no contestó qué páginas ve esta clave. Prueba otra vez."] if paginas is None
                              else parejas.completar(datos, paginas))
                elif not faltan:
                    faltan = parejas.completar(datos, [])
                if faltan:
                    st.error("No se guardó. " + " ".join(faltan))
                else:
                    parejas.guardar(c["id"], texto, datos)
                    st.success("Guardado. FlujoChat lo recibe en la próxima revisión.")
        for p in regla.get("parejas", []):
            st.caption(f"***{p['numero'][-4:]} → {_md(p['pagina'] or p['pagina_id'])} ({p['pagina_id']})")
        for p in regla.get("vetadas", []):
            st.caption(f"{_md(p['pagina'] or p['pagina_id'])} ({p['pagina_id']}): no se usa")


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
                col[0].caption(f"Último error: {c['ultimo_error']}")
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

            _parejas_de_conexion(c)

    st.subheader("Conectar un Business")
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
#  Paletas: fondos neutros y un solo acento, en versión oscura y clara. Se elige en Configuración →
#  Apariencia (db: ui_paleta, ui_modo). Todos los colores de la app salen de aquí.
# --------------------------------------------------------------------------- #
def _tema(bg, card, surf2, sbar, txt, sub, ter, signal, on_signal, acc, green, red, amber):
    """Un tema: rampa neutra (superficies y 3 tonos de texto), UN acento y 3 colores con
    significado. Las líneas salen del color de texto con transparencia.
    signal = relleno del acento (botón principal) · acc = el mismo acento como tinta
    (líneas de gráfica, enlaces), más oscuro en claro para que se lea."""
    r, g, b = (int(txt[i:i + 2], 16) for i in (1, 3, 5))
    return dict(bg=bg, card=card, surf2=surf2, sbar=sbar, txt=txt, sub=sub, ter=ter,
                brd=f"rgba({r},{g},{b},.10)", brd2=f"rgba({r},{g},{b},.20)",
                neu=f"rgba({r},{g},{b},.46)",
                signal=signal, on_signal=on_signal, acc=acc,
                green=green, red=red, amber=amber)


PALETAS = {
    "selva": {
        "nombre": "Selva", "desc": "Gris con un punto de oliva, acento lima",
        "dark": _tema("#141513", "#1A1B19", "#242522", "#0F100E", "#EDEEE9", "#A4A79E", "#8D9087",
                      "#D7FF3A", "#18181B", "#D7FF3A", "#4CC38A", "#FF7B7F", "#E9B44C"),
        "light": _tema("#FAFAF8", "#FFFFFF", "#F2F2EF", "#F5F5F2", "#171816", "#52554D", "#686B62",
                       "#D7FF3A", "#18181B", "#566B00", "#15753A", "#C8283D", "#8F5200"),
    },
    "tinta": {
        "nombre": "Tinta", "desc": "Gris de papel, acento cobalto",
        "dark": _tema("#131416", "#191A1D", "#232428", "#0F1012", "#ECECEA", "#A2A3A8", "#8B8C92",
                      "#8DA3FF", "#0E1024", "#8DA3FF", "#4CC38A", "#FF7B7F", "#E9B44C"),
        "light": _tema("#FAFAF8", "#FFFFFF", "#F2F2EF", "#F5F5F2", "#16171A", "#52545A", "#686A72",
                       "#2448D6", "#FFFFFF", "#2448D6", "#15753A", "#C8283D", "#8F5200"),
    },
    "terminal": {
        "nombre": "Terminal", "desc": "Gris frío, acento ámbar",
        "dark": _tema("#131518", "#191C20", "#23272C", "#0F1113", "#EAEDF1", "#A1A6AE", "#8A9099",
                      "#FFB020", "#15130A", "#FFB020", "#4CC38A", "#FF7B7F", "#E9B44C"),
        "light": _tema("#F9FAFA", "#FFFFFF", "#F1F3F4", "#F4F5F6", "#14171C", "#4F555E", "#656C76",
                       "#FFB020", "#15130A", "#8F5600", "#15753A", "#C8283D", "#8F5200"),
    },
    "pizarra": {
        "nombre": "Pizarra", "desc": "Gris neutro, acento violeta",
        "dark": _tema("#141416", "#1A1A1D", "#242428", "#0F0F11", "#ECECEF", "#A3A2A9", "#8D8C94",
                      "#A898FF", "#15131F", "#A898FF", "#4CC38A", "#FF7B7F", "#E9B44C"),
        "light": _tema("#FAFAFB", "#FFFFFF", "#F2F2F4", "#F5F5F7", "#17171A", "#535259", "#69686F",
                       "#6D4AFF", "#FFFFFF", "#5B3DE0", "#15753A", "#C8283D", "#8F5200"),
    },
}
PALETA_DEFECTO, MODO_DEFECTO = "selva", "auto"

# Dentro de la página «Anuncios» de FlujoChat (?origen=flujochat; «embed» lo reserva Streamlit y
# no llega): los colores de sus tres temas (apps/web/app/marca.css), sus letras y sus formas, y sin
# marca ni «Cerrar sesión» propios. Si cambia la marca allá, se cambia aquí.
# No está en PALETAS: no se elige en Apariencia, solo se usa al abrir desde FlujoChat.
# `elegido`/`en_elegido`: lo seleccionado (--picked). `borde`: el de las tarjetas (--edge).
PALETA_FLUJOCHAT = {
    "dark": {**_tema("#0A0A0A", "#141414", "#1C1C1C", "#0A0A0A", "#FFFFFF", "#A3A3A3", "#A3A3A3",
                     "#CCFF00", "#0A0A0A", "#CCFF00", "#4ADE80", "#FF5C62", "#FFB224"),
             "brd": "#2A2A2A", "brd2": "#6E6E6E", "elegido": "#CCFF00", "en_elegido": "#0A0A0A",
             "borde": "1px solid #2A2A2A"},
    "light": {**_tema("#F4F4F4", "#FFFFFF", "#ECECEC", "#F4F4F4", "#0A0A0A", "#4A4A4A", "#595959",
                      "#CCFF00", "#0A0A0A", "#4A5C00", "#0B6B38", "#C9252D", "#8A5300"),
              "brd": "#DCDCDC", "brd2": "#767676", "elegido": "#CCFF00", "en_elegido": "#0A0A0A",
              "borde": "1px solid #DCDCDC"},
    "vivo": {**_tema("#FDF6E8", "#FFFFFF", "#F5ECD9", "#FDF6E8", "#111111", "#45423B", "#5C584F",
                     "#EC5B3D", "#111111", "#3545F5", "#0B6B38", "#C01F2B", "#8A5300"),
             "brd": "#DDD2BB", "brd2": "#111111", "elegido": "#3545F5", "en_elegido": "#FFFFFF",
             "borde": "2px solid #111111"},
}


def _embebido_flujochat() -> bool:
    """¿Se abrió desde FlujoChat? Se recuerda en la sesión: la app cambia la URL al navegar."""
    if st.query_params.get("origen") == "flujochat":
        st.session_state["_embed_fc"] = True
    return bool(st.session_state.get("_embed_fc"))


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
    if _embebido_flujochat():
        theme = qp if qp in PALETA_FLUJOCHAT else "dark"
    elif modo == "auto":
        theme = qp if qp in ("light", "dark") else "dark"
    else:
        theme = modo
    T = PALETA_FLUJOCHAT[theme] if _embebido_flujochat() else PALETAS[pal][theme]
    global TXT_HEX, GRID_HEX, TER_HEX, SUB_HEX, C_OK, C_SIGNAL
    global C_GREEN, C_RED, C_AMBER, C_BLUE, C_PURPLE, C_CYAN, C_WARN, C_BAD, ACC_HEX, NEU_HEX
    TXT_HEX, GRID_HEX, TER_HEX, SUB_HEX = T["txt"], T["brd"], T["ter"], T["sub"]
    C_GREEN, C_RED, C_AMBER = T["green"], T["red"], T["amber"]
    ACC_HEX, NEU_HEX = T["acc"], T["neu"]
    C_BLUE, C_PURPLE, C_CYAN = T["acc"], T["sub"], T["sub"]
    C_WARN, C_BAD, C_OK, C_SIGNAL = C_AMBER, C_RED, C_GREEN, T["signal"]
    css = (f"--bg:{T['bg']};--card:{T['card']};--surf2:{T['surf2']};--sbar:{T['sbar']};"
           f"--card-brd:{T['brd']};--brd2:{T['brd2']};--txt:{T['txt']};--sub:{T['sub']};--ter:{T['ter']};"
           f"--signal:{T['signal']};--on-signal:{T['on_signal']};--acc:{T['acc']};--neu:{T['neu']};"
           f"--c-green:{T['green']};--c-red:{T['red']};--c-amber:{T['amber']};"
           f"--tabla-filtro:{'invert(.9) hue-rotate(180deg)' if theme == 'dark' else 'none'};")
    if _embebido_flujochat():
        titulo, texto = (("Anton", "Space Grotesk") if theme == "vivo" else ("Space Grotesk", "Inter"))
        css += (f"--elegido:{T['elegido']};--en-elegido:{T['en_elegido']};--borde:{T['borde']};"
                f"--l-titulo:'{titulo}','Space Grotesk',sans-serif;--l-texto:'{texto}',sans-serif;"
                f"--p-titulo:{400 if theme == 'vivo' else 600};")
    st.markdown(f"<style>:root{{{css}}} html{{color-scheme:{'dark' if theme == 'dark' else 'light'};}}</style>", unsafe_allow_html=True)
    st.session_state["_ui_theme"] = theme
    st.session_state["_ui_paleta"] = pal


def _inject_flujochat_css():
    """Dentro de FlujoChat: sus letras, sus formas y lo elegido en su color, sin el menú de
    Streamlit y con los bordes que ya pone la página de FlujoChat."""
    if not _embebido_flujochat():
        return
    st.markdown("""
    <style>
    @import url('https://fonts.googleapis.com/css2?family=Anton&family=Inter:wght@400;500;600&family=Space+Grotesk:wght@400;500;600&display=swap');
    .stApp :is(p, span, div, label, input, textarea, button, h4, h5, h6, td, th, li, a, small, strong):not([data-testid="stIconMaterial"]):not([class*="material"]){
        font-family:var(--l-texto) !important; font-stretch:normal !important; }
    html body .stApp.stApp.stApp :is(h1, h2, h3, h1 *, h2 *, h3 *){
        font-family:var(--l-titulo) !important; font-stretch:normal !important;
        font-weight:var(--p-titulo) !important; }
    /* Las cifras van con la letra de los nombres. Los títulos, con una angosta: si no, se montan. */
    html body .stApp.stApp.stApp .st-key-tabla_ads :is(.th, button[kind="tertiary"] p){
        font-family:'Archivo',sans-serif !important; font-stretch:72% !important; }
    html body .stApp.stApp.stApp .st-key-tabla_ads .gcell:not(.izq) .big{ font-size:12.5px; letter-spacing:-.03em; }
    html body .stApp.stApp.stApp .st-key-tabla_ads .gcell:not(.izq) .sub{ font-size:10.5px; letter-spacing:-.03em; }
    .stApp [data-testid="stIconMaterial"]{
        font-family:'Material Symbols Outlined','Material Symbols Rounded','Material Icons' !important; }

    /* Dashboard | Gráficos | Reglas: las mismas pestañas de FlujoChat (.segmented). */
    .stApp [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stLayoutWrapper"]{
        width:fit-content !important; padding:4px; border-radius:16px; background:var(--surf2); }
    .stApp [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stLayoutWrapper"] [data-testid="stHorizontalBlock"]{
        gap:4px !important; flex-wrap:nowrap !important; align-items:center !important; }
    .stApp [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stLayoutWrapper"] [data-testid="stColumn"]:not(:has(.toptab, button)){
        display:none !important; }
    html body .stApp .toptab.active,
    html body .stApp [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stLayoutWrapper"] button{
        min-height:40px !important; padding:0 16px !important; border-radius:12px !important;
        display:flex; align-items:center; }
    html body .stApp .toptab.active{ background:var(--elegido); color:var(--en-elegido);
        font-family:var(--l-texto) !important; font-size:14px !important; line-height:20px !important;
        font-weight:500 !important; }
    html body .stApp [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stLayoutWrapper"] button p{
        font-family:var(--l-texto) !important; font-size:14px !important; line-height:20px !important;
        font-weight:500 !important; color:var(--sub) !important; -webkit-text-fill-color:var(--sub) !important; }

    /* Ver por, Estado, periodos: en su caja, y lo elegido con el color de FlujoChat. */
    .stApp [data-testid="stButtonGroup"] > div:has(button){ width:fit-content; max-width:100%; gap:4px !important;
        padding:4px !important; border-radius:16px; background:var(--surf2) !important; }
    .stApp button[kind="segmented_control"], .stApp button[kind="segmented_controlActive"]{
        border-radius:12px !important; margin:0 !important; padding:4px 14px !important; }
    .stApp button[kind="segmented_controlActive"]{ background:var(--elegido) !important;
        background-color:var(--elegido) !important; border-color:transparent !important; }
    .stApp button[kind="segmented_controlActive"] *{ color:var(--en-elegido) !important;
        -webkit-text-fill-color:var(--en-elegido) !important; }

    /* Botones y campos de 12, tarjetas de 20, como allá. */
    .stApp .stButton button, .stApp .stDownloadButton button, .stApp .stFormSubmitButton button,
    [data-testid="stDialog"] .stButton button, .stApp [data-testid="stTextInputRootElement"],
    .stApp [data-testid="stNumberInputContainer"], .stApp .stTextArea [data-baseweb="textarea"],
    .stApp [data-baseweb="select"] > div, .stApp [data-testid="stDateInput"] div[data-baseweb="input"],
    .stApp [data-testid="stSidebar"] [data-testid="stExpander"] details,
    .stApp [data-testid="stAlertContainer"]{ border-radius:12px !important; }
    .stApp :is(.caja, .inf-l), .stApp [data-testid="stMain"] [data-testid="stExpander"] details,
    .stApp div[data-testid="stVerticalBlockBorderWrapper"]{
        border:var(--borde) !important; border-radius:20px !important; }
    /* Con la columna cerrada, el botón que la vuelve a abrir vive en esta barra: ahí se deja. */
    .stApp:not(:has([data-testid="stExpandSidebarButton"])) [data-testid="stToolbar"],
    [data-testid="stToolbarActions"], [data-testid="stAppDeployButton"], [data-testid="stMainMenu"],
    [data-testid="stDecoration"], [data-testid="stStatusWidget"]{ display:none !important; }
    header[data-testid="stHeader"]{ background:transparent !important; height:0 !important; min-height:0 !important; }
    /* Sin la franja vacía de arriba: el menú de FlujoChat ya está encima. */
    .stMainBlockContainer, [data-testid="stMainBlockContainer"], .block-container{ padding-top:12px !important; }
    /* El botón de cerrarla flota junto a «Buscar»: en su propia fila dejaba un hueco arriba. */
    [data-testid="stSidebarHeader"]{ position:absolute !important; top:8px; right:44px; z-index:3; width:auto !important;
        height:auto !important; min-height:0 !important; margin:0 !important; padding:0 !important; }
    [data-testid="stSidebarHeader"] [data-testid="stLogoSpacer"]{ display:none !important; }
    [data-testid="stSidebarUserContent"]{ padding-top:16px !important; }
    /* En celular la barra es una capa: por encima de la cabecera, que si no tapa «Buscar». */
    @media (max-width:768px){ .stApp [data-testid="stSidebar"]{ z-index:999991 !important; } }
    [data-testid="stExpandSidebarButton"]{ position:fixed !important; top:8px; left:12px; z-index:1000;
        width:40px; height:40px; min-height:40px !important; border-radius:12px !important;
        background:var(--card) !important; border:1px solid var(--card-brd) !important; }
    [data-testid="stExpandSidebarButton"]:hover{ background:var(--surf2) !important; }
    /* Sitio para el botón, sin la franja vacía de arriba. */
    .stApp:has([data-testid="stExpandSidebarButton"]) [data-testid="stMainBlockContainer"]{ padding-left:68px !important; }
    @media (max-width:940px){
        .stApp:has([data-testid="stExpandSidebarButton"]) [data-testid="stMainBlockContainer"]{
            padding-left:16px !important; padding-top:60px !important; } }
    </style>
    """, unsafe_allow_html=True)


def _inject_responsive_css():
    """Ajustes para pantallas medianas y celular. Va DESPUÉS de _inject_css."""
    st.markdown("""
    <style>
    /* ===================== Pantallas medianas: menos columnas, nada se parte ===================== */
    @media (max-width:1180px){
        .caja-f.uno{ grid-template-columns:1fr 1fr; }
        .caja-c.clave{ grid-column:1 / -1; border-bottom:1px solid var(--card-brd); }
        .caja-c.clave + .caja-c{ border-left:none; }
    }
    /* ===================== Celular acostado: solo pestañas y anuncios, a todo el ancho =====================
       La columna de la izquierda (Buscar, filtros) queda para el celular parado. */
    @media (min-width:560px) and (max-height:500px) and (orientation:landscape) and (pointer:coarse){
        .stApp [data-testid="stSidebar"], .stApp [data-testid="stHeader"], [data-testid="stExpandSidebarButton"]{ display:none !important; }
        .stApp [data-testid="stMainBlockContainer"], .stApp:has([data-testid="stExpandSidebarButton"]) [data-testid="stMainBlockContainer"]{
            padding:8px max(16px, env(safe-area-inset-right)) 32px max(16px, env(safe-area-inset-left)) !important; }
        .stApp:has([data-testid="stHeader"] button) [data-testid="stElementContainer"]:has(.tbl-hdr-anchor) + *{ top:0 !important; }
        html body .stApp button[kind="segmented_control"], html body .stApp button[kind="segmented_controlActive"]{ padding:4px 10px !important; }
    }
    /* ===================== Celular / tableta ===================== */
    @media (max-width:768px){
        [data-testid="stMainBlockContainer"], .block-container{ padding:64px 16px 48px !important; }
        .caja-c, .caja-f.dos .caja-c{ padding:16px; }
        .caja-f.dos{ grid-template-columns:1fr 1fr; }
        .caja-f.dos .caja-c:nth-child(odd){ border-left:none; }
        .caja-f.dos .caja-c:nth-child(n+3){ border-top:1px solid var(--card-brd); }
        .caja-f.dos .caja-c:nth-child(5){ grid-column:1 / -1; }
        .caja-c.clave .caja-v{ font-size:32px; line-height:40px; }
        .caja-v{ font-size:20px; line-height:28px; } .caja-c:not(.clave) .caja-v{ padding-top:0; }
        .stButton button{ min-height:44px; }
        html body .stApp [class*="st-key-nav_"] .stButton button, html body .stApp .st-key-logout_btn .stButton button{
            min-height:44px !important; height:44px; }
        [class*="st-key-nav_"] , .st-key-logout_btn{ margin-bottom:-12px; }
        /* Menú lateral: capa opaca por encima del contenido */
        [data-testid="stSidebar"]{ z-index:999 !important; background:var(--sbar) !important; }
        [data-testid="stSidebar"] > div, [data-testid="stSidebarContent"]{ background:var(--sbar) !important; }
        /* Dashboard | Gráficos en una sola línea */
        .toptab.active{ font-size:28px; }
        html body .stApp [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stLayoutWrapper"] button p,
        html body .stApp [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stHorizontalBlock"] button p{
            font-size:28px !important; }
        [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stLayoutWrapper"] [data-testid="stHorizontalBlock"],
        [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stHorizontalBlock"]{
            flex-wrap:nowrap !important; align-items:baseline !important; }
        .stTabs [data-baseweb="tab"]{ padding:8px 12px; }
        /* Los dos botones de recargar, uno al lado del otro */
        .st-key-acciones_datos [data-testid="stHorizontalBlock"]{ flex-wrap:nowrap !important; gap:8px !important; }
        .st-key-acciones_datos [data-testid="stColumn"]{ flex:1 1 0 !important; width:auto !important; min-width:0 !important; }
        .st-key-acciones_datos button{ padding:0 8px !important; }
        html body .stApp button[kind="segmented_control"], html body .stApp button[kind="segmented_controlActive"]{ padding:4px 8px !important; }
        .stTabs .stTabs [data-baseweb="tab-list"]{ gap:16px; }
        .emb{ grid-template-columns:1fr max-content max-content; gap:4px 12px; }
        .emb .b{ grid-column:1 / -1; margin-bottom:12px; }
    }
    /* Tres pestañas arriba: en pantallas muy angostas bajan de tamaño para caber en una línea. */
    @media (max-width:372px){
        html body .stApp .toptab.active,
        html body .stApp [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stLayoutWrapper"] button p{
            font-size:22px !important; }
        html body .stApp [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stLayoutWrapper"] [data-testid="stHorizontalBlock"]{
            gap:16px !important; } }
    </style>
    """, unsafe_allow_html=True)


def _inject_css():
    """Hoja de estilo única de la app (dirección «libro de caja»)."""
    st.markdown("""
    <style>
    @import url('https://fonts.googleapis.com/css2?family=Archivo:wdth,wght@62..125,400..700&family=Inter:wght@400;500;600&display=swap');
    /* «Libro de caja»: superficies neutras, líneas finas, cifras alineadas y UN acento.
       La paleta (:root con --bg/--card/--txt/…) la pone ANTES _inject_theme_vars().
       Espacios en múltiplos de 4 · radios 8 (controles), 12 (tarjetas), 16 (ventanas)
       · letra 12/13/14/20/32 · pesos 400/500, 600 solo en títulos y cifras clave. */
    :root{ --ease:cubic-bezier(.22,1,.36,1); }
    html, body{ background:var(--bg); }
    .stApp{ background:var(--bg) !important; color:var(--txt) !important; }
    [data-testid="stAppViewContainer"], [data-testid="stMain"],
    [data-testid="stMainBlockContainer"], .block-container,
    [data-testid="stHeader"]{ background:transparent !important; }
    [data-testid="stMainBlockContainer"], .block-container{
        padding:64px 32px !important; max-width:1600px;
        container:pagina / inline-size; }  /* la tabla se ajusta al espacio real, no a la ventana */
    /* La cabecera de Streamlit es transparente, mide 60 px y queda ENCIMA del contenido: sin
       esto se come los clics de lo que haya debajo (los títulos-pestaña y, al bajar, los
       encabezados fijos de la tabla). Solo sus botones reciben clics. */
    [data-testid="stHeader"], [data-testid="stHeader"] *{ pointer-events:none; }
    [data-testid="stHeader"] button, [data-testid="stHeader"] button *,
    [data-testid="stHeader"] a, [data-testid="stHeader"] a *{ pointer-events:auto; }
    [data-testid="stSidebar"]{ z-index:2; }  /* sin tocar position: en celular Streamlit la pone fija como capa */
    /* Los bloques que solo traen <style> o un ancla no ocupan sitio (antes dejaban un hueco
       de 16 px cada uno). Sus estilos y los selectores de hermano siguen funcionando. */
    [data-testid="stElementContainer"]:has([data-testid="stMarkdownContainer"] > style:only-child),
    [data-testid="stElementContainer"]:has(.toptabs-anchor),
    [data-testid="stElementContainer"]:has(.tbl-hdr-anchor),
    [data-testid="stElementContainer"]:has(.iconbtn-anchor){ display:none !important; }

    ::-webkit-scrollbar{ width:8px; height:8px; }
    ::-webkit-scrollbar-thumb{ background:var(--brd2); border-radius:4px; }
    ::-webkit-scrollbar-track{ background:transparent; }

    /* ---------- Letra ---------- */
    body, .stApp, .stMarkdown, [data-testid="stMarkdownContainer"], [data-baseweb="select"] *,
    p, label, input, textarea, button, li, td, th{
        font-family:'Inter',sans-serif; color:var(--txt); }
    strong, b{ font-weight:600; }
    h1, h2, h3, h4, .stMarkdown h1, .stMarkdown h2, .stMarkdown h3, .stMarkdown h4{
        color:var(--txt) !important; -webkit-text-fill-color:var(--txt) !important;
        text-transform:none !important; }
    h1, .stMarkdown h1, h2, .stMarkdown h2, h3, .stMarkdown h3, .toptab.active, .acc-name,
    [data-testid="stMetricValue"],
    [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stHorizontalBlock"] button p,
    [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stLayoutWrapper"] button p{
        font-family:'Archivo',sans-serif !important; font-stretch:80% !important;
        font-weight:600 !important; letter-spacing:0 !important;
        font-variant-numeric:tabular-nums lining-nums; }
    h1, .stMarkdown h1{ font-size:32px !important; line-height:40px !important; padding:0 !important; }
    h2, .stMarkdown h2, h3, .stMarkdown h3{ font-size:20px !important; line-height:28px !important;
        padding:16px 0 4px !important; }
    h4, .stMarkdown h4{ font-family:'Inter',sans-serif !important; font-size:14px !important;
        line-height:20px !important; font-weight:600 !important; }
    [data-testid="stCaptionContainer"], .stCaption, small{ color:var(--sub) !important; }
    [data-testid="stCaptionContainer"] p{ font-size:13px !important; line-height:20px !important;
        max-width:76ch; }
    [data-testid="stWidgetLabel"] p, .stCheckbox label p, .stRadio label p{
        font-size:13px !important; line-height:20px !important; }
    [data-testid="stMetricValue"]{ color:var(--txt); font-size:28px !important; }
    [data-testid="stMetricValue"] *{ font-family:inherit !important; font-stretch:inherit !important;
        font-weight:inherit !important; letter-spacing:inherit !important; }
    [data-testid="stMetricLabel"], [data-testid="stMetricLabel"] p{ color:var(--sub) !important;
        font-size:13px !important; text-transform:none !important; letter-spacing:0 !important; }
    .stMarkdown a, [data-testid="stCaptionContainer"] a{ color:var(--acc) !important; }
    hr{ border-color:var(--card-brd) !important; }

    /* ---------- Íconos: un solo juego (Material), un tamaño, el color de su texto ---------- */
    [class*="material-symbols"], [class*="material-icons"], .material-icons,
    span[data-testid="stIconMaterial"], [data-testid="stIconMaterial"]{
        font-family:'Material Symbols Outlined','Material Symbols Rounded','Material Icons' !important;
        -webkit-text-fill-color:initial; }
    .stButton [data-testid="stIconMaterial"], .stDownloadButton [data-testid="stIconMaterial"]{
        font-size:18px !important; }

    [data-testid="stTooltipIcon"] svg{ stroke:var(--sub) !important; }

    /* ---------- Barra lateral ---------- */
    [data-testid="stSidebar"]{ background:var(--sbar) !important; border-right:1px solid var(--card-brd); }
    [data-testid="stSidebar"] hr{ margin:8px 0 !important; }
    .acc-brand{ display:flex; align-items:center; gap:12px; padding:0 0 4px; }
    .acc-logo{ width:32px; height:32px; border-radius:8px; flex:none; color:var(--on-signal);
        background:var(--signal); display:flex; align-items:center; justify-content:center; }
    .acc-logo svg{ width:20px; height:20px; }
    .acc-name{ font-size:16px; line-height:20px; color:var(--txt); }
    [data-testid="stSidebar"] label, [data-testid="stSidebar"] label p{ color:var(--sub) !important; }
    [data-testid="stSidebar"] [data-testid="stExpander"] summary p{
        font-size:14px !important; font-weight:400 !important; }
    /* Menú: filas de 36 px alineadas a la izquierda. La activa es un paso de superficie. */
    [class*="st-key-nav_"], .st-key-logout_btn{ margin-bottom:-12px; }
    html body .stApp [class*="st-key-nav_"] .stButton button, html body .stApp .st-key-logout_btn .stButton button{
        min-height:36px !important; height:36px; padding:0 12px !important;
        justify-content:flex-start !important; border:1px solid transparent !important;
        background:transparent !important; background-color:transparent !important; }
    html body .stApp [class*="st-key-nav_"] .stButton button > div, html body .stApp .st-key-logout_btn .stButton button > div,
    html body .stApp [class*="st-key-nav_"] .stButton button > div > span, html body .stApp .st-key-logout_btn .stButton button > div > span{
        justify-content:flex-start !important; }
    html body .stApp [class*="st-key-nav_"] .stButton button *, html body .stApp .st-key-logout_btn .stButton button *{
        color:var(--sub) !important; -webkit-text-fill-color:var(--sub) !important; font-weight:400 !important; }
    html body .stApp [class*="st-key-nav_"] .stButton button:hover, html body .stApp .st-key-logout_btn .stButton button:hover{
        background:var(--surf2) !important; background-color:var(--surf2) !important; }
    html body .stApp [class*="st-key-nav_"] .stButton button[kind="primary"]{
        background:var(--surf2) !important; background-color:var(--surf2) !important;
        border-color:var(--card-brd) !important; }
    html body .stApp [class*="st-key-nav_"] .stButton button[kind="primary"] *{
        color:var(--txt) !important; -webkit-text-fill-color:var(--txt) !important; font-weight:500 !important; }
    [data-testid="stSidebar"] [data-testid="stElementContainer"]:has(.acc-version){ margin-top:12px; }
    [data-testid="stStatusWidget"]{ display:none !important; }

    /* ---------- Botones: el acento SOLO en la acción principal ---------- */
    .stButton button, .stDownloadButton button, .stFormSubmitButton button,
    [data-testid="stBaseButton-primary"], [data-testid="stBaseButton-secondary"],
    button[kind="primary"], button[kind="secondary"],
    button[kind="primaryFormSubmit"], button[kind="secondaryFormSubmit"]{
        border-radius:8px !important; min-height:40px; padding:4px 16px;
        font-family:'Inter',sans-serif !important; font-weight:500 !important; font-size:14px !important;
        text-transform:none !important; letter-spacing:0 !important; box-shadow:none !important;
        transition:background-color .15s var(--ease), border-color .15s var(--ease), transform .15s var(--ease) !important; }
    .stButton button p, .stDownloadButton button p, .stFormSubmitButton button p{
        font-size:14px !important; line-height:20px !important; font-weight:inherit; }
    html body .stApp button[kind="primary"], html body .stApp button[kind="primaryFormSubmit"],
    [data-testid="stDialog"] button[kind="primary"]{
        background:var(--signal) !important; background-color:var(--signal) !important;
        border:1px solid transparent !important; }
    html body .stApp button[kind="primary"] *, html body .stApp button[kind="primaryFormSubmit"] *,
    [data-testid="stDialog"] button[kind="primary"] *{
        color:var(--on-signal) !important; -webkit-text-fill-color:var(--on-signal) !important; }
    html body .stApp button[kind="primary"]:hover, html body .stApp button[kind="primaryFormSubmit"]:hover,
    [data-testid="stDialog"] button[kind="primary"]:hover{
        background-color:color-mix(in srgb, var(--signal) 88%, var(--txt)) !important;
        background:color-mix(in srgb, var(--signal) 88%, var(--txt)) !important; }
    html body .stApp button[kind="secondary"], html body .stApp button[kind="secondaryFormSubmit"],
    [data-testid="stDialog"] button[kind="secondary"], .stDownloadButton button{
        background:transparent !important; background-color:transparent !important;
        border:1px solid var(--brd2) !important; }
    html body .stApp button[kind="secondary"] *, html body .stApp button[kind="secondaryFormSubmit"] *,
    [data-testid="stDialog"] button[kind="secondary"] *, .stDownloadButton button *{
        color:var(--txt) !important; -webkit-text-fill-color:var(--txt) !important; }
    html body .stApp button[kind="secondary"]:hover, html body .stApp button[kind="secondaryFormSubmit"]:hover,
    [data-testid="stDialog"] button[kind="secondary"]:hover, .stDownloadButton button:hover{
        background:var(--surf2) !important; background-color:var(--surf2) !important; }
    .stButton button:active, .stDownloadButton button:active, .stFormSubmitButton button:active{
        transform:scale(.98); }
    .stApp button:disabled, [data-testid="stDialog"] button:disabled{ opacity:.45; }
    /* Foco visible con teclado, en el acento de la paleta */
    .stApp button:focus-visible, .stApp input:focus-visible, .stApp textarea:focus-visible,
    [data-testid="stDialog"] button:focus-visible, [data-testid="stDialog"] input:focus-visible{
        outline:2px solid var(--acc) !important; outline-offset:2px !important; }

    /* ---------- Campos ---------- */
    [data-testid="stTextInputRootElement"], [data-testid="stNumberInputContainer"],
    .stTextArea [data-baseweb="textarea"], [data-baseweb="select"] > div,
    [data-testid="stDateInput"] div[data-baseweb="input"], [data-testid="stTimeInput"] [data-baseweb="select"] > div{
        background:var(--card) !important; border:1px solid var(--brd2) !important;
        border-radius:8px !important; box-shadow:none !important; color:var(--txt) !important; }
    [data-testid="stTextInputRootElement"] *, [data-testid="stNumberInputContainer"] div,
    [data-testid="stNumberInputContainer"] input, .stTextArea [data-baseweb="base-input"],
    .stTextArea textarea, [data-testid="stDateInput"] div[data-baseweb="base-input"],
    [data-testid="stDateInput"] input{
        background-color:transparent !important; color:var(--txt) !important; border-color:transparent; }
    .stTextInput input, .stNumberInput input, .stTextArea textarea, [data-baseweb="select"] *,
    [data-testid="stDateInput"] input{ font-size:14px !important; }
    [data-testid="stTextInputRootElement"]:focus-within, [data-testid="stNumberInputContainer"]:focus-within,
    .stTextArea [data-baseweb="textarea"]:focus-within, [data-baseweb="select"] > div:focus-within,
    [data-testid="stDateInput"] div[data-baseweb="input"]:focus-within{
        border-color:var(--acc) !important; box-shadow:0 0 0 1px var(--acc) !important; }
    .stApp [data-testid="stTextInputRootElement"] input:focus-visible,
    .stApp [data-testid="stNumberInputContainer"] input:focus-visible,
    .stApp [data-baseweb="select"] input:focus-visible,
    .stApp [data-testid="stDateInput"] input:focus-visible,
    .stApp .stTextArea textarea:focus-visible{ outline:none !important; }
    input::placeholder, textarea::placeholder{ color:var(--ter) !important; opacity:1 !important; }
    [data-testid="stMultiSelect"] [data-baseweb="select"] > div > div > div:not([data-baseweb="tag"]){ color:var(--sub) !important; }
    [data-testid="stSelectbox"] [data-baseweb="select"] > div > div > div,
    [data-baseweb="select"] input{ color:var(--txt) !important; }
    [data-testid="stDateInput"] [data-baseweb="input"] svg, [data-baseweb="select"] svg{ fill:var(--sub) !important; }
    [data-baseweb="popover"] li:hover, [role="option"]:hover{ background:var(--surf2) !important; }

    /* Casillas, interruptores y opciones: el color de la paleta, nunca el de config.toml */
    [data-testid="stCheckbox"] label > div:first-of-type:not(:has(p)){
        background:var(--brd2) !important; transition:background-color .15s var(--ease); }
    [data-testid="stCheckbox"] label:has(input:checked) > div:first-of-type{
        background:var(--txt) !important; border-color:var(--txt) !important; box-shadow:none !important; }
    [data-testid="stCheckbox"] label:has(input:checked) > div:first-of-type > div{ background:var(--bg) !important; }
    [data-testid="stCheckbox"] label > span:first-of-type{ border-color:var(--brd2) !important; border-radius:4px !important; }
    [data-testid="stCheckbox"] label:has(input:not(:checked)) > span:first-of-type{ background-color:var(--card) !important; }
    [data-testid="stCheckbox"] label:has(input:checked) > span:first-of-type{
        background-color:var(--acc) !important; border-color:var(--acc) !important; }
    [data-testid="stRadio"] label[data-baseweb="radio"] > div:first-child{ background:var(--brd2) !important; }
    [data-testid="stRadio"] label[data-baseweb="radio"] > div:first-child > div{ background:var(--card) !important; }
    [data-testid="stRadio"] label[data-baseweb="radio"]:has(input:checked) > div:first-child{ background:var(--acc) !important; }

    /* ---------- Superficies ---------- */
    [data-testid="stExpander"], div[data-testid="stVerticalBlockBorderWrapper"]{
        background:transparent !important; border:none !important; border-radius:8px; box-shadow:none; }
    [data-testid="stExpander"] details, div[data-testid="stVerticalBlockBorderWrapper"]{
        background:var(--card) !important; border:1px solid var(--card-brd) !important;
        border-radius:12px !important; }
    /* Abierto o con el mouse encima, Streamlit le pone un fondo claro: en oscuro no se leía. */
    [data-testid="stExpander"] summary{ background:transparent !important; }
    [data-testid="stExpander"] summary:hover p{ color:var(--txt) !important; }
    [data-testid="stSidebar"] [data-testid="stExpander"] details{ border-radius:8px !important; }
    [data-testid="stExpander"] [data-testid="stIconMaterial"],
    [data-testid="stSidebarCollapseButton"] [data-testid="stIconMaterial"],
    [data-testid="stSidebarCollapsedControl"] [data-testid="stIconMaterial"],
    [data-testid="stExpandSidebarButton"] [data-testid="stIconMaterial"],
    [data-testid="stSidebarCollapsedControl"] svg, [data-testid="stSidebarCollapseButton"] svg{
        color:var(--sub) !important; fill:var(--sub) !important; opacity:1 !important; }
    [data-testid="stAlertContainer"]{ border-radius:8px !important; padding:12px 16px !important;
        background:var(--surf2) !important; border:1px solid var(--card-brd) !important; }
    [data-testid="stAlertContainer"], [data-testid="stAlertContainer"] *{ color:var(--txt) !important; }
    [data-testid="stAlertContainer"] p{ font-size:14px !important; }
    [data-testid="stAlertContainer"]:has([data-testid="stAlertContentError"]){
        border-color:color-mix(in srgb, var(--c-red) 50%, transparent) !important; }
    [data-testid="stAlertContainer"]:has([data-testid="stAlertContentWarning"]){
        border-color:color-mix(in srgb, var(--c-amber) 50%, transparent) !important; }
    [data-testid="stAlertContainer"]:has([data-testid="stAlertContentSuccess"]){
        border-color:color-mix(in srgb, var(--c-green) 50%, transparent) !important; }

    /* Ver por / Estado / Rango: la opción activa es un paso de superficie con línea.
       OJO 1.57: no usa data-selected; la activa es kind="segmented_controlActive". */
    [data-testid="stButtonGroup"]{ background:transparent !important; border:none !important; padding:0 !important; }
    button[kind="segmented_control"], button[kind="segmented_controlActive"]{
        min-height:36px !important; border-radius:8px !important; padding:4px 12px !important;
        font-family:'Inter',sans-serif; text-transform:none !important; letter-spacing:0 !important;
        border:1px solid transparent !important; box-shadow:none !important;
        background:transparent !important; background-color:transparent !important; }
    button[kind="segmented_control"] p, button[kind="segmented_controlActive"] p{ font-size:14px !important; }
    button[kind="segmented_control"] *{ color:var(--sub) !important; -webkit-text-fill-color:var(--sub) !important; }
    button[kind="segmented_control"]:hover *{ color:var(--txt) !important; -webkit-text-fill-color:var(--txt) !important; }
    button[kind="segmented_controlActive"]{
        background:var(--surf2) !important; background-color:var(--surf2) !important; border-color:var(--brd2) !important; }
    button[kind="segmented_controlActive"] *{ font-weight:500 !important;
        color:var(--txt) !important; -webkit-text-fill-color:var(--txt) !important; }

    /* st.dataframe se dibuja en un lienzo con el tema CLARO de config.toml y no lee variables:
       en oscuro se invierte (--tabla-filtro), si no queda un rectángulo blanco. */
    [data-testid="stDataFrame"]{ filter:var(--tabla-filtro); }
    .stApp code, [data-testid="stDialog"] code{ background:var(--surf2) !important; color:var(--txt) !important;
        border-radius:4px; padding:0 4px; font-size:13px; }

    /* Popovers de Streamlit cerrados y abiertos: misma superficie */
    [data-testid="stPopoverButton"], [data-testid="stPopover"] button[aria-expanded="true"]{
        background:var(--card) !important; background-color:var(--card) !important;
        border:1px solid var(--brd2) !important; color:var(--txt) !important; }
    [data-testid="stPopover"] button[aria-expanded="true"] *{ color:var(--txt) !important; }

    /* ---------- Pestañas de Configuración: grupos con relleno, sub-pestañas con subrayado ---------- */
    .stTabs [data-baseweb="tab-list"]{ gap:4px; flex-wrap:wrap; padding:4px;
        background:var(--surf2); border:1px solid var(--card-brd); border-radius:12px; }
    .stTabs [data-baseweb="tab"]{ border-radius:8px; color:var(--sub); padding:8px 16px; height:36px;
        margin:0 !important; background:transparent; }
    .stTabs [data-baseweb="tab"] p{ font-size:14px !important; font-weight:400; color:inherit !important; }
    .stTabs [data-baseweb="tab"]:hover{ color:var(--txt); }
    .stTabs [aria-selected="true"]{ color:var(--txt) !important; background:var(--card) !important;
        box-shadow:0 0 0 1px var(--card-brd); }
    .stTabs [aria-selected="true"] p{ font-weight:500 !important; }
    .stTabs [data-baseweb="tab-highlight"], .stTabs [data-baseweb="tab-border"]{ display:none !important; }
    .stTabs [data-baseweb="tab-panel"]{ padding-top:16px; }
    .stTabs .stTabs [data-baseweb="tab-list"]{ gap:24px; padding:0; background:transparent;
        border:none; border-bottom:1px solid var(--card-brd); border-radius:0; }
    .stTabs .stTabs [data-baseweb="tab"]{ padding:8px 0; border-radius:0; background:transparent !important;
        box-shadow:none !important; position:relative; }
    .stTabs .stTabs [aria-selected="true"]::after{ content:""; position:absolute; left:0; right:0; bottom:-1px;
        height:2px; background:var(--acc); }

    /* ---------- Dashboard | Gráficos: títulos que también son pestañas ----------
       Streamlit 1.57 envuelve st.columns en stLayoutWrapper (antes stHorizontalBlock
       directo): se apuntan AMBOS. La activa es un <div>; la otra, un <button>. */
    .toptab.active{ font-size:32px; line-height:40px; color:var(--txt); white-space:nowrap; }
    [data-testid="stMarkdownContainer"]:has(> .toptab.active){ margin-bottom:0 !important; }
    html body .stApp [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stHorizontalBlock"] button,
    html body .stApp [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stLayoutWrapper"] button{
        background:transparent !important; background-color:transparent !important; border:none !important;
        padding:0 !important; min-height:40px !important; width:auto !important;
        justify-content:flex-start !important; transform:none !important; }
    html body .stApp [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stHorizontalBlock"] button p,
    html body .stApp [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stLayoutWrapper"] button p{
        font-size:32px !important; line-height:40px !important; white-space:nowrap !important;
        color:var(--ter) !important; -webkit-text-fill-color:var(--ter) !important; }
    html body .stApp [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stHorizontalBlock"] button:hover p,
    html body .stApp [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stLayoutWrapper"] button:hover p{
        color:var(--txt) !important; -webkit-text-fill-color:var(--txt) !important; }
    [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stLayoutWrapper"] [data-testid="stColumn"],
    [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stHorizontalBlock"] [data-testid="stColumn"]{
        flex:0 0 auto !important; width:auto !important; min-width:0 !important; }
    [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stLayoutWrapper"] [data-testid="stHorizontalBlock"],
    [data-testid="stElementContainer"]:has(.toptabs-anchor) + [data-testid="stHorizontalBlock"]{ gap:24px !important; }
    .estado-linea{ font-size:13px; line-height:20px; color:var(--sub); font-variant-numeric:tabular-nums; }
    .estado-linea span + span::before{ content:"·"; margin:0 8px; color:var(--ter); }
    .estado-linea .aviso{ color:var(--c-amber); }
    .st-key-acciones_datos button p{ white-space:nowrap; }
    .st-key-acciones_datos button{ padding:4px 12px !important; }
    @container pagina (max-width:1040px){
        .st-key-acciones_datos button{ padding:4px !important; }
        .st-key-acciones_datos button p{ font-size:13px !important; }
        .st-key-acciones_datos [data-testid="stHorizontalBlock"]{ gap:8px !important; } }

    /* Streamlit les pone margin-bottom:-16px a los bloques de texto: aquí se comía el aire. */
    [data-testid="stMarkdownContainer"]:has(> .caja), [data-testid="stMarkdownContainer"]:has(> .ley),
    [data-testid="stMarkdownContainer"]:has(> .rg-vista), [data-testid="stMarkdownContainer"]:has(> .emb), [data-testid="stMarkdownContainer"]:has(> .estado-linea),
    [data-testid="stMarkdownContainer"]:has(> .perf-block), [data-testid="stMarkdownContainer"]:has(> .pal-row),
    [data-testid="stMarkdownContainer"]:has(> .linea-estado){ margin-bottom:0 !important; }
    .linea-estado{ font-size:14px; line-height:20px; }
    [data-testid="stMarkdownContainer"]:has(> .pag-txt){ margin-bottom:0 !important; }
    .pag-txt{ font-size:13px; line-height:40px; color:var(--sub); }
    .st-key-tabla_nota{ margin-top:16px; }

    /* Punto de estado (cuentas conectadas, filas de la tabla) */
    .pt{ display:inline-block; width:8px; height:8px; border-radius:50%; margin-right:8px; flex:none;
        background:var(--ter); }
    .pt.ok{ background:var(--c-green); } .pt.mal{ background:var(--c-red); } .pt.ojo{ background:var(--c-amber); }

    /* ---------- Firma: la línea de equilibrio ----------
       El corte del centro es ROAS 1,00x (los ingresos igualan al gasto). El punto es dónde
       está el anuncio: a la izquierda pierde, a la derecha gana (tope: 2,00x). */
    .eq{ position:relative; display:block; width:56px; height:8px; }
    .eq::before{ content:""; position:absolute; left:0; right:0; top:50%; height:1px; background:var(--brd2); }
    .eq::after{ content:""; position:absolute; left:50%; top:0; width:1px; height:8px; background:var(--sub); }
    .eq i{ position:absolute; top:50%; width:6px; height:6px; margin:-3px 0 0 -3px; border-radius:50%;
        background:var(--c-amber); z-index:1; }
    .eq i.gana{ background:var(--c-green); } .eq i.pierde{ background:var(--c-red); }
    .gana-t{ color:var(--c-green) !important; } .pierde-t{ color:var(--c-red) !important; }
    .medio-t{ color:var(--c-amber) !important; }
    /* Franja de la fila: roja = pierde, gris = pocos datos (_color_fila), verde = va bien. */
    .st-key-tabla_ads [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] .va-mal){
        background:color-mix(in srgb, var(--c-red) 14%, transparent) !important; }
    .st-key-tabla_ads [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] .poco){
        background:color-mix(in srgb, var(--sub) 10%, transparent) !important; }
    .st-key-tabla_ads [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] .va-bien){
        background:color-mix(in srgb, var(--c-green) 13%, transparent) !important; }

    /* ---------- Resumen de caja (cifras del Dashboard) ---------- */
    .caja{ background:var(--card); border:1px solid var(--card-brd); border-radius:12px; overflow:hidden;
        font-variant-numeric:tabular-nums lining-nums; }
    .caja-f{ display:grid; }
    .caja-f.uno{ grid-template-columns:2fr 1fr 1fr; }
    .caja-f.dos{ grid-template-columns:repeat(4,1fr) 1.3fr; border-top:1px solid var(--card-brd); }
    .caja-c{ padding:20px 24px; min-width:0; }
    .caja-c + .caja-c{ border-left:1px solid var(--card-brd); }
    .caja-f.dos .caja-c{ padding:16px 24px; }
    .caja-l{ font-size:13px; line-height:20px; color:var(--sub); }
    .caja-v{ font-family:'Archivo',sans-serif; font-stretch:80%; font-weight:500; color:var(--txt);
        font-size:28px; line-height:40px; white-space:nowrap; }
    .caja-c.clave .caja-v{ font-size:40px; line-height:48px; font-weight:600; }
    .caja-c:not(.clave) .caja-v{ padding-top:8px; }
    .caja-f.dos .caja-v{ font-size:20px; line-height:28px; padding-top:0 !important; }
    .caja-v small{ font-size:13px; font-weight:400; font-family:'Inter',sans-serif; font-stretch:100%;
        margin-left:8px; color:var(--sub) !important; }
    .caja-otra{ margin-top:12px; }
    .caja-m{ font-size:12px; line-height:16px; min-height:16px; color:var(--sub); }
    .caja-m:empty{ display:none; }    /* en dólares no hay equivalente: sin hueco */

    /* ---------- Reglas: un aviso por fila, separado con una línea ---------- */
    .st-key-rg_informe{ margin-bottom:16px; }
    .inf-l{ border:1px solid var(--card-brd); border-radius:12px; background:var(--card); overflow:hidden; }
    .inf{ display:grid; grid-template-columns:48px minmax(0,1fr) 220px; gap:16px; padding:10px 16px;
        font-size:14px; line-height:20px; color:var(--txt); font-variant-numeric:tabular-nums; }
    .inf + .inf{ border-top:1px solid var(--card-brd); }
    .inf b{ font-weight:500; color:var(--txt); } .inf-h{ font-size:12px; color:var(--sub); } .inf-h b{ display:block; font-size:14px; }
    .inf-n{ font-weight:500; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
    .inf-s{ font-size:12px; line-height:16px; color:var(--sub); } .inf-q{ font-size:13px; text-align:right; }
    @media (max-width:940px){ .inf{ grid-template-columns:48px minmax(0,1fr); gap:4px 12px; }
        .inf-q{ grid-column:2; text-align:left; } }
    .rg{ padding:16px 0; border-top:1px solid var(--card-brd); font-size:14px; line-height:20px;
        color:var(--txt); font-variant-numeric:tabular-nums lining-nums; }
    .rg:last-child{ border-bottom:1px solid var(--card-brd); }
    .rg-t{ display:flex; justify-content:space-between; align-items:baseline; gap:16px; }
    .rg-n{ font-weight:500; min-width:0; overflow-wrap:anywhere; } .rg-v{ flex:none; font-size:13px; font-weight:500; }
    .rg-s{ font-size:12px; line-height:16px; color:var(--sub); margin:4px 0 8px; overflow-wrap:anywhere; }
    .rg-d{ color:var(--sub); margin-top:4px; } .rg-d b{ color:var(--txt); font-weight:500; }
    .rg-d ul, .rg-vista ul{ margin:0; padding-left:20px; }
    .rg-d li, .rg-vista li{ margin:0; font-size:14px; line-height:20px; }
    html body .stApp [class*="st-key-hr_t_"]{ border:1px solid var(--card-brd) !important; border-radius:12px; padding:16px !important; }
    .rg-fr{ font-size:14px; line-height:20px; color:var(--txt); } .rg-fr + .rg-s{ margin:4px 0 12px; }
    [class*="st-key-rg_regla_"] [data-testid="stToggle"] p, [class*="st-key-rg_regla_"] label p{ font-weight:500; }
    .st-key-rg_mas_cond button *{ color:var(--txt) !important; -webkit-text-fill-color:var(--txt) !important; }
    [class*="st-key-rg_cond_"] button[kind="tertiary"] *{ color:var(--sub) !important; -webkit-text-fill-color:var(--sub) !important; }
    .rg-vista{ padding:12px 16px; background:var(--surf2); border-radius:8px; font-size:14px; line-height:20px;
        color:var(--sub); font-variant-numeric:tabular-nums lining-nums; }
    .rg-vista b{ color:var(--txt); font-weight:500; }
    .rg-tab{ width:100%; border-collapse:collapse; font-size:14px; line-height:20px;
        font-variant-numeric:tabular-nums lining-nums; }
    .rg-tab :is(th,td){ padding:8px 0 !important; border:0 !important; border-bottom:1px solid var(--card-brd) !important;
        text-align:right; vertical-align:top; color:var(--txt); background:none !important; }
    .rg-tab th{ font-size:13px; font-weight:400; color:var(--sub) !important; white-space:nowrap; }
    .rg-tab :is(th,td):first-child{ text-align:left; width:100%; overflow-wrap:anywhere; }
    .rg-tab :is(th,td) + :is(th,td){ padding-left:16px !important; white-space:nowrap; }
    .rg-tab .sub{ font-size:12px; line-height:16px; color:var(--sub); white-space:normal; }
    @media (max-width:640px){
        .rg-t{ flex-direction:column; gap:0; }
        /* Con menos de 16 px, el iPhone agranda la pantalla al escribir. */
        .st-key-rg_dialogo input{ font-size:16px !important; }
        .st-key-rg_dialogo button[kind]{ min-height:44px; }
        .st-key-rg_dialogo{ gap:12px !important; }
        /* Cada condición: el dato y la X arriba; la comparación y el valor abajo. */
        [class*="st-key-rg_cond_"]{ display:grid !important; grid-template-columns:5fr 4fr 40px; gap:8px !important;
            padding:8px; border:1px solid var(--card-brd); border-radius:8px; }
        [class*="st-key-rg_cond_"] > *, [class*="st-key-rg_cond_"] > * > *{ width:100% !important; min-width:0 !important;
            max-width:none !important; }
        [class*="st-key-rg_cond_"] > :nth-child(1){ grid-area:1 / 1 / 2 / 3; }
        [class*="st-key-rg_cond_"] > :nth-child(2){ grid-area:2 / 1 / 3 / 2; }
        [class*="st-key-rg_cond_"] > :nth-child(3){ grid-area:2 / 2 / 3 / 4; }
        [class*="st-key-rg_cond_"] > :nth-child(4){ grid-area:1 / 3 / 2 / 4; }
        [data-testid="stDialog"]:has(.st-key-rg_dialogo) > div{ padding:8px 0 0 !important; }
        [data-testid="stDialog"]:has(.st-key-rg_dialogo) div[role="dialog"]{ width:calc(100% - 16px) !important; margin:0 8px 8px !important; }
        [data-testid="stDialog"]:has(.st-key-rg_dialogo) div[role="dialog"] > div:first-child{ padding:12px 56px 4px 16px !important; }
        [data-testid="stDialog"]:has(.st-key-rg_dialogo) div[role="dialog"] > div:first-child p{ font-size:20px !important; line-height:28px !important; }
        [data-testid="stDialog"]:has(.st-key-rg_dialogo) div[role="dialog"] > div:nth-child(2){ padding:8px 16px 16px !important; }
        [data-testid="stDialog"]:has(.st-key-rg_dialogo) div[role="dialog"] > button[aria-label="Close"]{ top:4px !important; right:4px !important;
            width:44px !important; height:44px !important; }
    }

    /* ---------- Leyenda con totales (Gráficos) y embudo ---------- */
    .ley{ display:flex; flex-wrap:wrap; gap:8px 40px; font-variant-numeric:tabular-nums lining-nums; }
    .ley-i .caja-l{ display:flex; align-items:center; }
    .ley-i .caja-l i{ width:12px; height:4px; border-radius:2px; margin-right:8px; background:var(--neu); }
    .ley-i.acento .caja-l i{ background:var(--acc); }
    .ley-i .caja-v{ font-size:20px; line-height:28px; } .ley-i.acento .caja-v{ font-size:28px; line-height:28px; }
    .emb{ display:grid; grid-template-columns:max-content max-content max-content 1fr; gap:12px 16px;
        align-items:center; max-width:880px; font-size:14px; line-height:20px;
        font-variant-numeric:tabular-nums lining-nums; }
    .emb .b{ height:8px; border-radius:4px; background:var(--surf2); overflow:hidden; }
    .emb .b i{ display:block; height:100%; min-width:2px; border-radius:4px; background:var(--neu); }
    .emb .b.acento i{ background:var(--acc); }
    .emb .n{ text-align:right; font-weight:500; } .emb .p{ text-align:right; color:var(--sub); font-size:13px; }

    @media (prefers-reduced-motion: reduce){
        *, *::before, *::after{ animation:none !important; transition:none !important; } }

    /* ===================================================================== *
     *  PORTALES de Streamlit (diálogos, popovers, calendario, tooltips,     *
     *  menús, toasts). Se montan a nivel <body>, FUERA de .stApp, así que    *
     *  .stApp{background:var(--bg)} NO los alcanza y reciben la superficie   *
     *  CLARA del tema base (config.toml base=light). Encima, el texto        *
     *  hereda var(--txt) del tema activo (claro en oscuro) -> ilegible.      *
     *  Solución: forzar la superficie de cada portal a var(--card)/surf2.    *
     *  Así en oscuro el texto claro queda legible, y en claro var(--card)=   *
     *  #FFFFFF con texto var(--txt) sigue correcto.                            */

    /* Diálogos: Info / Presupuesto / Duplicar (@st.dialog) */
    [data-testid="stDialog"] div[role="dialog"]{
        background:var(--card) !important; color:var(--txt) !important;
        border:1px solid var(--card-brd) !important; border-radius:16px !important; }
    [data-testid="stDialog"] div[role="dialog"] h1,
    [data-testid="stDialog"] div[role="dialog"] h2,
    [data-testid="stDialog"] div[role="dialog"] h3,
    [data-testid="stDialog"] div[role="dialog"] h4,
    [data-testid="stDialog"] div[role="dialog"] [data-testid="stWidgetLabel"] p,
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
        border:1px solid var(--card-brd) !important; border-radius:8px !important; }
    [data-testid="stTooltipContent"]{ background:var(--surf2) !important; border-radius:8px !important; }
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
       seleccionado lleva el acento de la paleta. */
    [data-baseweb="calendar"], [data-baseweb="datepicker"]{
        background:var(--card) !important; color:var(--txt) !important;
        border:1px solid var(--card-brd) !important; border-radius:12px !important; }
    [data-baseweb="calendar"] *{ background-color:transparent !important; color:var(--txt) !important; }
    [data-baseweb="calendar"] [role="gridcell"]::after{ background-color:transparent !important; }
    [data-baseweb="calendar"] [role="gridcell"] > div:hover{ background-color:var(--surf2) !important; }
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
    [role="option"][aria-selected="true"]{ background:var(--surf2) !important; color:var(--txt) !important; }

    /* Steppers de number_input (+ / -) */
    [data-testid="stNumberInputStepUp"], [data-testid="stNumberInputStepDown"]{
        background:var(--surf2) !important; color:var(--sub) !important; border-color:var(--brd2) !important; }
    [data-testid="stNumberInputStepUp"]:hover, [data-testid="stNumberInputStepDown"]:hover{
        background:var(--surf2) !important; color:var(--txt) !important; }

    /* Avisos st.toast */
    [data-testid="stToast"]{ background:var(--card) !important; color:var(--txt) !important;
        border:1px solid var(--card-brd) !important; }
    [data-testid="stToast"] *{ color:var(--txt) !important; }

    /* Chips de multiselect (BaseWeb tag): superficie neutra */
    [data-baseweb="tag"]{ background:var(--surf2) !important; border:1px solid var(--card-brd) !important;
        border-radius:4px !important; }
    [data-baseweb="tag"] span, [data-baseweb="tag"] svg{ color:var(--txt) !important; fill:var(--sub) !important; }
    </style>
    """, unsafe_allow_html=True)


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
    st.markdown("**Excluir pestañas que no son de ventas**")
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
    st.subheader("Limpieza de ventas")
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
            st.error("Esto borra TODO el historial de ventas. Pulsa otra vez para confirmar.")


def _panel_flujochat():
    """Ventas de FlujoChat: cada comprobante válido con el anuncio por el que llegó la persona."""
    import flujochat_source as fc
    st.caption("Los comprobantes que FlujoChat da por válidos entran aquí con el **anuncio** por el "
               "que llegó cada persona. Se leen solos cada pocos minutos, junto con las otras "
               "fuentes. Si FlujoChat rechaza después un comprobante, la venta se quita.")
    if not config.flujochat_configurado():
        st.info("Falta configurar. En Easypanel, en este servicio, agrega "
                "**FLUJOCHAT_API_URL** (la dirección de la API de FlujoChat, por ejemplo "
                "`https://api.tu-dominio.com`) y usa la misma **FLUJOCHAT_SSO_SECRET** que ya "
                "tiene FlujoChat. Luego vuelve a implementar.")
        return
    lec = db.lectura_ventas(fc.HOJA)
    if lec["ultimo_ok"]:
        st.success(f"Conectado. Última lectura correcta: {lec['ultimo_ok']}.")
    if lec["motivo"]:
        st.warning(f"La última lectura falló: {lec['motivo']}.")
    st.caption("Si una venta entra también por Supabase o el Sheet (un bot que sigue en "
               "Scalechat), se contaría dos veces: cada bot debe registrar sus ventas en una sola "
               "fuente.")
    if st.button("Leer ventas de FlujoChat ahora", type="primary", key="fc_sync"):
        r = fc.sincronizar()
        if r["ok"]:
            st.success(f"Nuevas: {r['insertadas']} · Actualizadas: {r.get('actualizadas', 0)} · "
                       f"Quitadas: {r.get('quitadas', 0)} (de {r.get('leidas', 0)} comprobantes "
                       f"de los últimos {fc.DIAS} días).")
            if r["insertadas"]:
                db.set_config("ventas_cambio", db.a_texto(db.ahora()))
        else:
            st.error(r["error"])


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
                st.warning("Conectado, pero la tabla **devolvió 0 filas**. Causas más comunes:\n\n"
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
                f"Leídas: **{r.get('leidas', 0)}** · "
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
    if st.button("Borrar ventas de Supabase y re-importar (corrige fechas y moneda)"):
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
        (db.fuentes_ventas_distintas() or []) + ["GoogleSheets", "Supabase", "FlujoChat"]))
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


@st.cache_data(ttl=600, show_spinner=False)
def _cuentas_de_conexion(conexion_id, token, app_id, app_secret):
    """Cuentas publicitarias que Facebook dice que tiene un Business (cache 10 min)."""
    return fb.probar_conexion(token, app_id, app_secret)


def _panel_cuentas():
    st.subheader("Cuentas publicitarias detectadas")
    st.caption("Cada Business conectado aparece aquí aunque todavía no hayas cargado sus "
               "anuncios.")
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
            resumen.append(("", alias, "pausado (no se consulta)"))
            continue
        with st.spinner(f"Consultando {alias} en Facebook…"):
            r = _cuentas_de_conexion(c["id"], c.get("token") or "", c.get("app_id"),
                                     c.get("app_secret"))
        if not r.get("ok"):
            resumen.append(("mal", alias, f"Facebook rechazó la conexión: {r.get('error')}"))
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
            resumen.append(("ojo", alias, "conectado, pero el token no ve ninguna cuenta "
                                          "publicitaria (asígnale cuentas al usuario del sistema)"))
        elif sin_ads == len(cuentas):
            resumen.append(("ojo", alias, f"conectado · {len(cuentas)} cuenta(s) · aún sin anuncios: "
                                          "pulsa Recargar Facebook en el Dashboard"))
        else:
            resumen.append(("ok", alias, f"conectado · {len(cuentas)} cuenta(s)"))

    # Cuentas con anuncios descargados que Facebook no listó (ENV, o ya sin acceso).
    for k, d in cargados.items():
        if k in vistos:
            continue
        filas.append({"Business": _alias_conexion(k[0], conexiones), "Cuenta": d["nombre"],
                      "Moneda": d["moneda"], "Anuncios": d["Anuncios"], "Activos": d["Activos"],
                      "Estado": "Con anuncios"})

    for punto, alias, texto in resumen:
        st.markdown(f'<div class="linea-estado"><span class="pt {punto}"></span>'
                    f'<b>{_html.escape(alias)}</b> · {_html.escape(str(texto))}</div>',
                    unsafe_allow_html=True)
    if not filas:
        st.info("Ningún Business devolvió cuentas todavía.")
    else:
        df = pd.DataFrame(filas).sort_values(["Business", "Cuenta"])
        st.dataframe(df, use_container_width=True, hide_index=True)

    # Limpieza de anuncios de conexiones ya eliminadas (los que salían como "Conexión N").
    _cx_ids = {str(c["id"]) for c in conexiones}
    huerf = sum(1 for a in todos if a.get("conexion_id") not in (None, 0, "0")
                and str(a.get("conexion_id")) not in _cx_ids)
    if huerf:
        st.warning(f"Hay **{huerf}** anuncio(s) de una conexión que ya no existe "
                   "(aparecían como «Conexión N»). Puedes borrarlos:")
        if st.button("Limpiar anuncios de conexiones eliminadas"):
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
          "todas": ("FlujoChat y Supabase: las mismas ventas del Resumen" if config.flujochat_configurado()
                    else "Todas mis fuentes (Excel + Sheets + Supabase)"),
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
        foto.tomar(max_edad=0)       # todas las pantallas pasan al nuevo cambio a la vez
        st.success(f"Tipo de cambio manual fijado: 1 {m_manual.strip().upper()} = {t_manual:.5f} USD.")
    if cc2.button("Quitar manual (volver a automático)") and m_manual.strip():
        db.set_config(f"fx_manual_{m_manual.strip().upper()}", "")
        foto.tomar(max_edad=0)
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


def _panel_limites():
    st.subheader("Límites y colores")
    st.caption("Deciden la franja de cada fila de la tabla, con las fechas que elijas arriba. "
               "Aplican para todos los productos. Montos en US$.")
    lim = _limites()
    with st.form("limites", border=False):
        st.markdown("**Franja roja:** ROAS igual o menor al límite, y además conversación o venta "
                    "más caras que su límite, o ninguna venta.")
        c = st.columns(3)
        roas = c[0].number_input("ROAS", 0.0, 10.0, lim["roas"], 0.1, format="%.2f")
        conv = c[1].number_input("Costo por conversación", 0.0, 1000.0, lim["conv"], 0.05, format="%.2f",
                                 help="También es el límite para pintar esa cifra en rojo.")
        venta = c[2].number_input("Costo por venta", 0.0, 1000.0, lim["venta"], 0.1, format="%.2f")
        st.markdown("**Franja gris:** gastó menos de esto. Son muy pocos datos para juzgar.")
        minimo = st.columns(3)[0].number_input("Gasto mínimo", 0.0, 10000.0, lim["minimo"], 1.0,
                                                format="%.2f")
        st.markdown("**Al duplicar:** pide confirmar otra vez si las copias suman más que esto al día.")
        tope = st.columns(3)[0].number_input("Total diario", 1.0, 100000.0, lim["duplicar"], 10.0,
                                              format="%.2f")
        if st.form_submit_button("Guardar límites", type="primary"):
            db.set_config("limites_filas", json.dumps(dict(
                roas=roas, conv=conv, venta=venta, minimo=minimo, duplicar=tope)))
            st.session_state.pop("_limites", None)
            st.success("Límites guardados.")
    st.caption("La franja verde no cambia: ya vendió y su ROAS es de 1,5 o más.")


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
                           for c in ("bg", "surf2", "txt", "sub", "signal", "green", "amber", "red"))
        marca = "En uso" if k == pal_actual else ""
        filas.append(
            f'<div class="pal-row{" on" if k == pal_actual else ""}">'
            f'<div class="pal-nm"><b>{p["nombre"]}</b><span>{marca}</span><small>{p["desc"]}</small></div>'
            f'<div class="pal-sw"><em>Oscuro</em>{_sw(p["dark"])}</div>'
            f'<div class="pal-sw"><em>Claro</em>{_sw(p["light"])}</div></div>')
    st.markdown(
        "<style>.pal-row{display:grid;grid-template-columns:1.4fr 1fr 1fr;gap:8px 16px;align-items:center;"
        "padding:12px 16px;border:1px solid var(--card-brd);border-radius:12px;margin-bottom:8px;background:var(--card);}"
        ".pal-row.on{border-color:var(--acc);}"
        ".pal-nm b{font-size:14px;font-weight:500;} .pal-nm span{color:var(--sub);font-size:12px;margin-left:8px;}"
        ".pal-nm small{display:block;color:var(--sub);font-size:12px;margin-top:2px;}"
        ".pal-sw{display:flex;align-items:center;gap:4px;flex-wrap:wrap;} .pal-sw em{font-style:normal;font-size:12px;"
        "color:var(--sub);width:48px;} .pal-sw i{width:20px;height:20px;border-radius:4px;border:1px solid var(--brd2);display:inline-block;}"
        "@media (max-width:768px){.pal-row{grid-template-columns:1fr;gap:8px;}}</style>"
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


def _n_campanas(campanas) -> str:
    n, act = len(campanas), sum(any(map(_es_activo, c["anuncios"])) for c in campanas)
    return (f"{n} campaña{'s' if n != 1 else ''}"
            + (f", {act} activa{'s' if act != 1 else ''}" if n else ""))


def _tabla_campanas(campanas, clasif):
    """Las campañas, primero las activas, con la forma en que se les puso el producto."""
    filas = [{"Campaña": c["nombre"] or c["id"], "Cuenta": c["cuenta"],
              "Activa": "Sí" if any(map(_es_activo, c["anuncios"])) else "No",
              "Asignación": ("A mano" if c["a_mano"] else
                             "Coincide con " + " y ".join(map(clasif.nombre, c["candidatos"]))
                             if c["duda"] else "Por su nombre" if c["candidatos"] else "—")}
             for c in campanas]
    filas.sort(key=lambda f: (f["Activa"] == "No", f["Campaña"].lower()))
    st.dataframe(pd.DataFrame(filas), hide_index=True, use_container_width=True)


def _panel_productos():
    """Crear, editar y borrar productos, y asignar campañas a mano."""
    clasif = catalogo.Clasificador(_anuncios_vigentes())
    st.caption("Escribe tus productos y las palabras que usas en el nombre de sus **campañas**. "
               "La app los reconoce sola, también en las campañas nuevas. No cambia nada en "
               "Facebook.")
    for p in clasif.productos:
        suyas = clasif.de_producto(p["id"])
        with st.container(border=True, key=f"pr_{p['id']}"):
            st.markdown(f"**{_md(p['nombre'])}**")
            st.markdown(f'<div class="rg-s">{_html.escape(", ".join(p["palabras"]))} · '
                        f'{_n_campanas(suyas)}</div>', unsafe_allow_html=True)
            if suyas:
                with st.expander("Ver campañas"):
                    _tabla_campanas(suyas, clasif)
            with st.container(horizontal=True, gap="small"):
                if st.button("Editar", icon=":material/edit:", key=f"pr_ed_{p['id']}"):
                    _abrir_producto(p)
                if st.button("Borrar", icon=":material/delete:", key=f"pr_bo_{p['id']}"):
                    st.session_state["pr_borrar"] = p
                    _dialog_borrar_producto()
    if not clasif.productos:
        st.info("Todavía no tienes productos. Crea el primero con **Nuevo producto**.")
    if st.button("Nuevo producto", icon=":material/add:", type="primary", key="pr_nuevo"):
        _abrir_producto({"id": "", "nombre": "", "palabras": []})

    sin = clasif.de_producto(catalogo.SIN)
    dudas = [c for c in sin if c["duda"]]
    if dudas:
        n = len(dudas)
        st.warning(f"**{n} campaña{'s coinciden' if n != 1 else ' coincide'} con varios "
                   "productos.** Mientras no elijas uno abajo, cuenta como "
                   f"«{catalogo.NOMBRE_SIN}»: " + "; ".join(
                       f"{_md(c['nombre'])} ({_md(' y '.join(map(clasif.nombre, c['candidatos'])))})"
                       for c in dudas[:5]) + (f" y {n - 5} más." if n > 5 else "."))
    if sin:
        with st.expander(f"{catalogo.NOMBRE_SIN} ({_n_campanas(sin)})",
                         expanded=not clasif.productos):
            _tabla_campanas(sin, clasif)
    if clasif.productos and clasif.campanas:
        _asignar_a_mano(clasif)


def _asignar_a_mano(clasif):
    st.subheader("Asignar a mano")
    st.caption("Para campañas sin el producto en el nombre, o que coinciden con varios. Lo que "
               "asignes aquí manda sobre las palabras.")
    # Primero las dudosas, después las que no tienen producto y luego las demás.
    orden = sorted(clasif.campanas.values(), key=lambda c: (
        not c["duda"], c["producto"] != catalogo.SIN,
        not any(map(_es_activo, c["anuncios"])), c["nombre"].lower()))
    AUTO = "auto"
    with st.form("pr_asignar", clear_on_submit=True, border=True):
        # El final del id distingue las campañas que se llaman igual.
        elegidas = st.multiselect(
            "Campañas", [c["id"] for c in orden], key="pr_campanas",
            placeholder="Elige una o varias",
            format_func=lambda i: (f"{clasif.campanas[i]['nombre'] or 'Sin nombre'} · "
                                   f"{clasif.campanas[i]['cuenta']} · …{i[-4:]} · "
                                   f"{clasif.nombre(clasif.campanas[i]['producto'])}"))
        destino = st.selectbox(
            "Producto", [p["id"] for p in clasif.productos] + [catalogo.SIN, AUTO],
            index=None, placeholder="Elige uno", key="pr_destino",
            format_func=lambda i: ("Automático (según el nombre)" if i == AUTO
                                   else clasif.nombre(i)))
        if st.form_submit_button("Asignar", type="primary"):
            if not elegidas or not destino:
                st.error("Elige al menos una campaña y un producto.")
            else:
                catalogo.asignar(elegidas, None if destino == AUTO else destino)
                st.rerun()


def _abrir_producto(p):
    # `n` cambia en cada apertura: los campos empiezan con los valores de ESTE producto.
    st.session_state["pr_n"] = st.session_state.get("pr_n", 0) + 1
    st.session_state["pr_edit"] = p
    _dialog_producto()


@st.dialog("Producto", width="medium")
def _dialog_producto():
    p, n = st.session_state.get("pr_edit"), st.session_state.get("pr_n")
    if not p:
        return
    nuevo = {"id": p["id"], "nombre": st.text_input(
        "Nombre", value=p["nombre"], key=f"pr_nom_{n}", max_chars=60,
        placeholder="Ej.: Tricotín").strip()}
    nuevo["palabras"] = catalogo.separar(st.text_input(
        "Palabras en el nombre de la campaña", value=", ".join(p["palabras"]),
        key=f"pr_pal_{n}", max_chars=300, placeholder="Ej.: tricotin, moldes",
        help="Sepáralas con comas. Basta con que salga una. No importan las tildes ni las "
             "mayúsculas, pero debe estar completa: si usas «amigurumi» y «amigurumis», "
             "escribe las dos. También puedes usar una frase, como «moldes de ropa»."))
    malos = catalogo.problemas(nuevo)
    if nuevo["palabras"]:
        # Vista previa con los demás productos: muestra cómo quedaría todo al guardar.
        yo = p["id"] or "nuevo"
        vista = catalogo.Clasificador(
            _anuncios_vigentes(),
            [x for x in catalogo.lista() if x["id"] != yo] + [{**nuevo, "id": yo}])
        suyas = vista.de_producto(yo)
        dudas = [c for c in vista.campanas.values() if c["duda"] and yo in c["candidatos"]]
        st.markdown(f"**Vista previa:** {_n_campanas(suyas)}. Pulsa Enter para actualizarla.")
        if suyas:
            _tabla_campanas(suyas, vista)
        if dudas:
            st.warning("También coinciden con otro producto, así que tendrás que elegir: "
                       + "; ".join(_md(c["nombre"]) for c in dudas[:5])
                       + (f" y {len(dudas) - 5} más." if len(dudas) > 5 else "."))
    if st.button("Guardar", type="primary", key=f"pr_guardar_{n}", width="stretch"):
        malos = catalogo.guardar(nuevo)
        if not malos:
            st.session_state.pop("pr_edit", None)
            st.rerun()
        for m in malos:
            st.error(_md(m))
    elif nuevo["nombre"] and nuevo["palabras"]:      # mientras escribe, sin regañar por campos vacíos
        for m in malos:
            st.caption(_md(m))


@st.dialog("Borrar producto")
def _dialog_borrar_producto():
    p = st.session_state.get("pr_borrar")
    if not p:
        return
    st.markdown(f"¿Borrar **{_md(p['nombre'])}** de la lista? También se borra lo que le asignaste "
                "a mano. Tus campañas no cambian.")
    if st.button("Sí, borrar", type="primary", key="pr_borrar_si", width="stretch"):
        catalogo.borrar(p["id"])
        st.session_state.pop("pr_borrar", None)
        st.rerun()


def pagina_configuracion():
    st.title("Configuración")
    st.caption("De dónde entran tus ventas, tus Business de Facebook, la IA y los colores de la app")
    grupos = st.tabs(["Fuentes de ventas", "Conectar Business", "Productos",
                      "Reglas de apagado", "Límites y colores", "Inteligencia artificial",
                      "Apariencia", "Herramientas"])

    # --- Grupo 1: de dónde entran las ventas ---
    with grupos[0]:
        st.caption("Tus ventas pueden venir de varias fuentes a la vez. Aquí las conectas y "
                   "eliges en qué moneda vienen.")
        t = st.tabs(["Google Sheets", "Supabase", "FlujoChat", "Business por fuente",
                     "Moneda de las ventas"])
        with t[0]:
            _panel_gsheets()
        with t[1]:
            _panel_supabase()
        with t[2]:
            _panel_flujochat()
        with t[3]:
            _panel_business_fuente()
        with t[4]:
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

    # --- Grupo 3: productos (para filtrar las campañas) ---
    with grupos[2]:
        _panel_productos()

    # --- Grupo 4: reglas de apagado (la misma vista de la página Reglas) ---
    with grupos[3]:
        _mis_reglas()

    # --- Grupo 5: cuándo se pinta una fila de rojo o de gris ---
    with grupos[4]:
        _panel_limites()

    # --- Grupo 6: IA ---
    with grupos[5]:
        st.caption("Conecta el asistente de IA (OpenAI o Anthropic) que responde preguntas "
                   "sobre tus anuncios.")
        _panel_ia()

    # --- Grupo 7: apariencia (paleta y modo) ---
    with grupos[6]:
        _panel_apariencia()

    # --- Grupo 8: herramientas / diagnóstico ---
    with grupos[7]:
        t = st.tabs(["Auditoría de ventas", "Limpieza de ventas", "Diagnóstico API"])
        with t[0]:
            _panel_auditoria_ventas()
        with t[1]:
            _panel_limpieza_ventas()
        with t[2]:
            _panel_diagnostico_api()


def _fig_editorial(fig, height=224):
    """Estilo común de las gráficas: fondo transparente, rejilla tenue solo horizontal,
    letra de 12 px y números con coma decimal."""
    ejes = dict(tickfont=dict(color=SUB_HEX, size=12), title_font=dict(color=SUB_HEX, size=12),
                zeroline=False, linecolor=GRID_HEX, tickcolor=GRID_HEX)
    fig.update_layout(height=height, margin=dict(t=24, b=8, l=8, r=8), separators=",.",
                      legend=dict(orientation="h", y=1.16, x=0, font=dict(color=SUB_HEX, size=12)),
                      paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
                      font=dict(color=TXT_HEX, family="Inter", size=12), bargap=0.3,
                      hoverlabel=dict(font=dict(family="Inter", size=12)))
    fig.update_xaxes(showgrid=False, type="category", **ejes)
    fig.update_yaxes(gridcolor=GRID_HEX, **ejes)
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
    # Abierta desde un producto de FlujoChat, todo (también el gasto) es solo de sus anuncios.
    suyo = _producto_fc()
    ids = suyo["ids"] if suyo else None
    _prods = [] if suyo else db.productos_distintos()
    if suyo:
        st.caption("Solo cuentan sus anuncios y las ventas que llegaron por ellos.")
    prods_sel = None if suyo or _abierto_en_producto() else st.multiselect("Producto", _prods, key="graf_productos",
                               placeholder=("Todos los productos" if _prods
                                            else "Sin productos aún: llegan con las ventas"),
                               disabled=not _prods) or None
    if prods_sel:
        st.caption("Ventas e ingresos filtrados por producto. El gasto de Facebook es el total "
                   "de todas las campañas (Facebook no lo separa por producto).")
    sitio_aviso = st.empty()   # el aviso de Facebook va arriba, aunque se sepa más abajo
    medianoche = ahora.replace(hour=0, minute=0, second=0, microsecond=0)
    manana = medianoche + timedelta(days=1)
    desde = medianoche - timedelta(days=ndias - 1)   # ndias calendario, incluye hoy

    # Monedas y tasas a USD (gasto por cuenta, ventas por moneda de ventas).
    anuncios = _del_producto(db.obtener_anuncios(solo_activos=False))
    ad_mon = {a["ad_id"]: (a.get("cuenta_moneda") or "USD") for a in anuncios}
    mv = db.get_config("moneda_ventas", "auto")
    if mv == "auto":
        mons = [m for m in ad_mon.values() if m]
        mv = max(set(mons), key=mons.count) if mons else "USD"
    rate_v = fx.tasa_a_usd(mv)

    # ---------- 1) Ventas por hora (hoy) + comparativo con un día anterior ----------
    st.subheader("Ventas de hoy por hora")
    ayer = (medianoche - timedelta(days=1)).date()
    cmp_dia = st.date_input("Comparar hoy con", value=ayer, max_value=ayer,
                            format="DD/MM/YYYY", key="graf_cmp_dia",
                            help="Cualquier día anterior, hora por hora")
    horas = [f"{h:02d}" for h in range(24)]
    xh = [f"{h}:00" for h in horas]
    vh = db.ventas_por_hora(medianoche, manana, prods_sel, ids)            # hoy
    y_hoy = [vh.get(h, {}).get("num", 0) for h in horas]
    cmp_ini = datetime.combine(cmp_dia, datetime.min.time())
    vh_cmp = db.ventas_por_hora(cmp_ini, cmp_ini + timedelta(days=1), prods_sel, ids)  # día elegido
    y_cmp = [vh_cmp.get(h, {}).get("num", 0) for h in horas]
    f1 = go.Figure()
    f1.add_trace(go.Bar(x=xh, y=y_hoy, name="Hoy", marker_color=ACC_HEX,
                        hovertemplate="%{x} · %{y} venta(s)<extra>Hoy</extra>"))
    f1.add_trace(go.Scatter(x=xh, y=y_cmp, name=cmp_dia.strftime("%d/%m"),
                            mode="lines", line=dict(color=NEU_HEX, width=2),
                            hovertemplate="%{x} · %{y} venta(s)<extra>" + cmp_dia.strftime("%d/%m") + "</extra>"))
    tope = max(1, max(y_hoy + y_cmp))
    f1.update_layout(yaxis=dict(range=[0, tope * 1.25], dtick=1 if tope <= 12 else None,
                                rangemode="tozero", zeroline=False),
                     )
    f1.update_traces(selector=dict(type="bar"), marker_line_width=0)
    if sum(y_hoy) == 0:
        st.caption("Hoy aún no hay ventas. Las barras aparecen cuando entren; la línea es el "
                   "día con el que comparas.")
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
    st.caption(f"Día completo · Hoy: {_th} · {cmp_dia.strftime('%d/%m')}: {_tc}")

    # ---------- Series diarias (gasto USD e ingresos USD) ----------
    dias = [(medianoche - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(ndias - 1, -1, -1)]
    gd = _gasto_diario_cache(preset)   # {ad_id: {dia: spend_nat}}; {} si no hay conexión
    monedas_foto = {str(i): p["moneda"] for _a, p, i, _x in foto.anuncios(foto.actual())}
    _rate_cache = {}

    def _rc(m):
        m = (m or "USD").upper()
        if m not in _rate_cache:
            _rate_cache[m] = fx.tasa_a_usd(m)
        return _rate_cache[m]
    gasto_dia = {d: 0.0 for d in dias}
    for aid, serie in (gd or {}).items():
        if suyo and str(aid) not in ids:
            continue
        r = _rc(ad_mon.get(aid) or monedas_foto.get(str(aid)))
        for d, sp in serie.items():
            if d in gasto_dia:
                gasto_dia[d] += (sp or 0.0) * r
    vdt = db.ventas_diarias_totales(desde, manana, prods_sel, ids)   # {dia: {num, ingreso_nat, por_moneda}}
    # Cada venta se convierte con SU moneda (país); '?' usa el respaldo mv.
    ing_dia = {d: sum(val * _rc(mv if mon == "?" else mon)
                      for mon, val in (vdt.get(d, {}).get("por_moneda") or {}).items())
               for d in dias}
    etq = [d[5:] for d in dias]  # MM-DD

    # ---------- 2) Rendimiento general (gasto vs ingresos) ----------
    # La gráfica principal: ingresos en el acento, gasto en neutro. La leyenda lleva los
    # totales del rango, así el número y su color se leen juntos.
    st.subheader(f"Ingresos y gasto, últimos {ndias} días")
    tot_i, tot_g = sum(ing_dia.values()), sum(gasto_dia.values())
    st.markdown(
        '<div class="ley">'
        f'<div class="ley-i acento"><div class="caja-l"><i></i>Ingresos</div>'
        f'<div class="caja-v">{_num(tot_i)}<small>US$</small></div></div>'
        f'<div class="ley-i"><div class="caja-l"><i></i>Gasto</div>'
        f'<div class="caja-v">{_num(tot_g)}<small>US$</small></div></div></div>',
        unsafe_allow_html=True)
    f2 = go.Figure()
    f2.add_trace(go.Bar(x=etq, y=[round(gasto_dia[d], 2) for d in dias], name="Gasto",
                        marker_color=NEU_HEX,
                        hovertemplate="%{x} · %{y:,.2f} US$<extra>Gasto</extra>"))
    f2.add_trace(go.Scatter(x=etq, y=[round(ing_dia[d], 2) for d in dias], name="Ingresos",
                            mode="lines+markers", line=dict(color=ACC_HEX, width=3),
                            marker=dict(color=ACC_HEX, size=6),
                            hovertemplate="%{x} · %{y:,.2f} US$<extra>Ingresos</extra>"))
    f2.update_layout(showlegend=False)
    st.plotly_chart(_fig_editorial(f2, 360), use_container_width=True, config={"displayModeBar": False})

    # ---------- 4) Ganancia a través de los días ----------
    st.subheader("Ganancia por día")
    gan = [round(ing_dia[d] - gasto_dia[d], 2) for d in dias]
    cols = [C_GREEN if g >= 0 else C_RED for g in gan]
    f4 = go.Figure(go.Bar(x=etq, y=gan, marker_color=cols,
                          hovertemplate="%{x} · %{y:,.2f} US$<extra></extra>"))
    # La línea de equilibrio: ahí los ingresos igualan al gasto (ROAS 1,00x).
    f4.add_hline(y=0, line=dict(color=SUB_HEX, width=1))
    f4.add_annotation(text="Equilibrio", x=1, xref="paper", xanchor="left", xshift=8, y=0,
                      yref="y", yanchor="middle", showarrow=False,
                      font=dict(color=SUB_HEX, size=12))
    _fig_editorial(f4).update_layout(margin_r=80)   # sitio para el rótulo, fuera de las barras
    st.plotly_chart(f4, use_container_width=True, config={"displayModeBar": False})

    # ---------- Insights del rango (para conversión y embudo) ----------
    ins = _insights_cache(preset, "ad", "", "")   # {ad_id: {impressions, clicks, conversaciones, ...}}
    if suyo:
        ins = {k: m for k, m in ins.items() if str(k) in ids}
    aviso = _aviso_fb([(_gasto_diario_cache, (preset,)), (_insights_cache, (preset, "ad", "", ""))],
                      "No se suma aquí, así que la ganancia sale **más alta de lo real**.",
                      "Pulsa **Actualizar ahora** en el Dashboard para reintentar.") if _hay_conexion_fb() else ""
    if aviso:
        sitio_aviso.warning(aviso)
    impresiones = sum((m.get("impressions") or 0) for m in ins.values())
    clics = sum((m.get("clicks") or 0) for m in ins.values())
    conversaciones = sum((m.get("conversaciones") or 0) for m in ins.values())
    ventas_rango = sum(v.get("num", 0) for v in vdt.values())

    # ---------- 3) % de conversaciones que terminan en venta ----------
    st.subheader("De conversación a venta")
    pct = (ventas_rango / conversaciones * 100.0) if conversaciones > 0 else 0.0
    m1, m2, m3 = st.columns(3)
    m1.metric("Conversaciones (Meta)", f"{int(conversaciones):,}".replace(",", "."))
    m2.metric("Ventas", f"{int(ventas_rango):,}".replace(",", "."))
    m3.metric("Terminan en venta", _pct(pct, 1))
    st.caption("El Dashboard muestra este porcentaje debajo de Ventas, para el rango elegido allí")

    # ---------- 5) Embudo: Impresiones → Clics → Conversaciones → Ventas ----------
    st.subheader("Embudo")
    # Lista con barras finas: cada paso, su cantidad y su parte de las impresiones.
    pasos = [("Impresiones", impresiones), ("Clics", clics),
             ("Conversaciones (Meta)", conversaciones), ("Ventas", ventas_rango)]
    filas_emb = ""
    for nombre, n in pasos:
        parte = (n / impresiones * 100.0) if impresiones > 0 else 0.0
        ancho = min(100.0, parte)
        cantidad = f"{int(n):,}".replace(",", ".")
        barra = f'<i style="width:{ancho:.2f}%"></i>' if n else ""
        filas_emb += (
            f'<span>{nombre}</span><span class="n">{cantidad}</span>'
            f'<span class="p">{_pct(parte)}</span>'
            f'<span class="b{" acento" if nombre == "Ventas" else ""}">{barra}</span>')
    st.markdown(f'<div class="emb" title="Porcentaje sobre las impresiones">{filas_emb}</div>',
                unsafe_allow_html=True)
    if impresiones == 0:
        st.caption("Las impresiones, los clics y las conversaciones vienen de Facebook: conéctalo "
                   "y pulsa Recargar Facebook. Las ventas salen de tus fuentes.")


def pagina_productos():
    """Rendimiento por producto: gasto (por nombre de campaña) + ventas/ingresos
    (por la columna 'producto' de las ventas). Da ROAS, CPA y ganancia por producto."""
    st.title("Rendimiento por producto")
    ahora = db.ahora()
    st.selectbox("Rango",
                 ["Hoy", "Ayer", "Últimos 7 días", "Últimos 30 días", "Este mes", "Máximo"],
                 key="f_rango")
    date_preset, since, until, cutoff, hasta = _rango_actual(ahora)

    todos = db.obtener_anuncios(solo_activos=False)
    _cx = {str(c["id"]) for c in db.obtener_conexiones()}
    todos = [a for a in todos
             if a.get("conexion_id") in (None, 0, "0") or str(a.get("conexion_id")) in _cx]
    insights = _insights_cache(date_preset, "ad", since, until)
    aviso = _aviso_fb([(_insights_cache, (date_preset, "ad", since, until))],
                      "No se suma aquí, así que la ganancia sale **más alta de lo real**.",
                      "Pulsa **Actualizar ahora** en el Dashboard para reintentar.") if _hay_conexion_fb() else ""
    if aviso:
        st.warning(aviso)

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

    conocidos = {str(a["ad_id"]) for a in todos}      # los que ya no salen en la lista también gastaron
    gasto_otros += sum(m.get("usd") or 0 for i, m in insights.items() if str(i) not in conocidos)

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
               "Las de FlujoChat se corrigen en sus Comprobantes.")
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
    st.caption("Corrige el **Valor** de cualquier venta, o borra filas con el icono "
               "de la izquierda. Luego pulsa **Guardar cambios**.")
    edited = st.data_editor(
        df, hide_index=True, use_container_width=True, height=520, num_rows="dynamic",
        key="ventas_editor",
        disabled=["#", "Fecha/hora", "Anuncio", "ad_id", "Producto", "País", "Fuente"],
        column_config={"Valor": st.column_config.NumberColumn(
            "Valor", format="%.2f", min_value=0.0, help="Corrige aquí el valor mal importado.")})

    cga, cgb = st.columns([1.2, 3])
    if cga.button("Guardar cambios", type="primary", use_container_width=True):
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
    cgb.download_button("Descargar CSV", df.to_csv(index=False).encode("utf-8"),
                        "ventas_3dias.csv", "text/csv", use_container_width=True)


# --------------------------------------------------------------------------- #
#  Página Reglas (fase 1: solo avisan; ver reglas.py)
# --------------------------------------------------------------------------- #
_VEREDICTOS = {
    "acierto": ("Habría acertado", "gana-t"), "error": ("Se habría equivocado", "pierde-t"),
    "siguiendo": ("En seguimiento", ""), "sin_gasto": ("Sin gasto ni ventas después", ""),
    "apagado": ("Se apagó antes de poder medir", ""),
    "sin_ids": ("No se puede medir: faltan ventas con ID", ""),
    "incompleto": ("Seguimiento incompleto", ""),
}


def pagina_reglas():
    """Las reglas por conjunto (automaticas.py) y las de cada hora (horarias.py). Las anteriores quedan
    en su propia pestaña."""
    _top_tabs("reglas")
    suyo = _producto_fc()
    if suyo:
        st.caption("Las reglas son las mismas para todos tus productos: se cambian en **Todos**. Aquí ves "
                   "lo que hicieron en este.")
    vistas = ["Historial", "Reglas anteriores"] if suyo else ["Automáticas", "Cada hora", "Conjuntos",
                                                              "Historial cada hora", "Reglas anteriores"]
    vista = st.segmented_control("Sección", vistas, default=vistas[0], key="hr_vista_p" if suyo else "hr_vista",
                                 label_visibility="collapsed") or vistas[0]
    if vista == "Automáticas":
        vista_automaticas.pagina()
        return
    vista_horarias.estado(solo_ver=bool(suyo))
    if vista == "Cada hora":
        vista_horarias.tarjetas()
    elif vista == "Conjuntos":
        vista_horarias.conjuntos()
    elif vista in ("Historial", "Historial cada hora"):
        vista_horarias.historial(suyo["nombre"] if suyo else None)
    elif horarias.en_real():
        st.info("Desde que las reglas de cada hora están en modo real, estas ya no avisan ni actúan. Aquí "
                "queda su historial.")
        _reglas_apagados(_avisos_del_producto(
            db.avisos_reglas(desde=db.ahora() - timedelta(days=30))), db.ahora())
    else:
        st.caption("Siguen como las tenías mientras las nuevas están en simulación. Se apagan solas al pasar a "
                   "modo real.")
        _reglas_anteriores(suyo)


def _reglas_anteriores(suyo):
    linea = st.empty()       # se llena después de los botones, con lo que ellos cambien
    # Sin st.rerun(): al cortar la página antes de dibujar los filtros, Streamlit olvida la
    # opción elegida pero la pantalla la sigue marcando, y la lista no coincide.
    with st.container(key="rg_acciones", horizontal=True, vertical_alignment="center"):
        if st.button("Revisar ahora", icon=":material/refresh:", key="rg_revisar"):
            with st.spinner("Leyendo el gasto y las ventas…"):
                r = reglas.revisar()
            st.toast("Ya había una revisión en curso." if r.get("en_curso")
                     else "La revisión no se completó. Mira el aviso." if r["error"]
                     else "Revisión terminada.")
        if not suyo:      # estos dos valen para todos los productos: se cambian en «Todos»
            st.toggle("Revisar automáticamente", value=bool(reglas.ajustes()["activa"]), key="rg_activa",
                      on_change=lambda: reglas.guardar_ajustes(activa=st.session_state["rg_activa"]))
            st.toggle("Apagar automáticamente", value=bool(reglas.ajustes()["apagar_auto"]),
                      key="rg_apagar_auto",
                      on_change=lambda: reglas.guardar_ajustes(apagar_auto=st.session_state["rg_apagar_auto"]),
                      help="Encendido: la app pausa sola en Facebook los conjuntos que una regla marca "
                           "como seguros, hasta el máximo por revisión; nunca los dudosos. Apagado: solo avisa y "
                           "tú los apagas desde Avisos.")

    ahora, est, aj = db.ahora(), reglas.ultima_revision(), reglas.ajustes()
    cuando = db.a_fecha(est.get("cuando"))
    cada = f'Revisa cada {aj["cada"]} min con la app encendida'
    modo = (f'<b>Apaga sola en Facebook los conjuntos que marca como seguros (máx. {aj["max_revision"]} por revisión)</b>'
            if aj["apagar_auto"] else
            "<b>No apaga sola: marca los conjuntos y tú los apagas desde Avisos</b>")
    linea.markdown(
        f'<div class="estado-linea"><span>{modo}</span>'
        f'<span>Última revisión: {_fmt_hace(cuando, ahora) if cuando else "todavía ninguna"}</span>'
        f'<span>{cada if aj["activa"] else "Revisiones automáticas detenidas"}</span>'
        '</div>', unsafe_allow_html=True)
    if aj["apagar_auto"]:
        st.warning("**El apagado automático está encendido.** La app pausa sola en Facebook los "
                   "conjuntos que una regla marca como seguros. "
                   + ("Para solo avisar, cámbialo en **Todos → Anuncios**." if suyo else
                      "Para solo avisar, apaga el interruptor **Apagar automáticamente**."))
    _reglas_estado(est)
    avisos = _avisos_del_producto(db.avisos_reglas(desde=ahora - timedelta(days=30)))
    _reglas_apagados(avisos, ahora)
    vista = st.segmented_control(
        "Vista", ["Avisos", "Mis reglas"] if suyo else ["Mis reglas", "Crecer", "Avisos", "Mis datos"],
        default="Avisos" if suyo else "Mis reglas", key="rg_vista",
        label_visibility="collapsed") or ("Avisos" if suyo else "Mis reglas")
    if vista == "Mis reglas":
        if suyo:
            st.info("Las reglas son las mismas para todos tus productos: si cambias una aquí, "
                    "cambia en todos.")
        _mis_reglas(avisos)
    elif vista == "Crecer":
        _reglas_crecer(est)
    elif vista == "Avisos":
        _reglas_resumen([a for a in avisos if a["tipo"] == "apagaria"])
        _reglas_avisos(avisos, {} if suyo else est)
    else:
        _reglas_datos(est, ahora)


_QUIEN_APAGO = {"regla": "Lo apagó la regla", "tu": "Lo apagaste tú",
                "sin_dato": "Lo apagó la regla o se apagó en Facebook"}


def _reglas_apagados(avisos, ahora):
    """Informe siempre a la vista: qué conjuntos de los señalados se apagaron, cuándo y por qué."""
    todos = reglas.apagados(avisos)
    hoy = ahora.date()
    rangos = {"Hoy": (0, 0), "Ayer": (1, 1), "7 días": (6, 0), "30 días": (29, 0)}

    def del_rango(nombre):
        ini, fin = (hoy - timedelta(days=x) for x in rangos[nombre])
        return [a for a in todos if ini <= a["hora"].date() <= fin]
    with st.container(key="rg_informe"):
        st.subheader("Lo que apagaron las reglas")
        rango = st.segmented_control("Periodo del informe", list(rangos), default="Hoy", key="rg_inf_rango",
                                     format_func=lambda n: f"{n} ({len(del_rango(n))})",
                                     label_visibility="collapsed") or "Hoy"
        filas = del_rango(rango)
        if not filas:
            st.caption("Las reglas no han apagado nada hoy." if rango == "Hoy" else
                       "En esos días las reglas no apagaron nada.")
            return
        ver = st.session_state.get("rg_inf_ver", 10)
        esc = _html.escape
        html = []
        for a in filas[:ver]:
            d = json.loads(a["datos"])
            otra_vez = any(reglas.es_activo(x) for x in
                           (db.obtener_anuncio(i) for i in json.loads(a["ad_ids"])) if x)
            html.append(
                f'<div class="inf"><div class="inf-h">{a["hora"]:%d/%m}<b>{a["hora"]:%H:%M}</b></div>'
                f'<div class="inf-c"><div class="inf-n" title="{esc(str(a["nombre"]))}">{esc(str(a["nombre"]))}</div>'
                f'<div><b>Por qué:</b> {esc(d["valores"])}</div>'
                f'<div class="inf-s">Regla «{esc(d["regla"])}»: {esc(d["frase"])}</div></div>'
                f'<div class="inf-q">{_QUIEN_APAGO[a["quien"]]}'
                f'<div class="inf-s">{esc(a["cuenta"] or "")}</div>'
                + ('<div class="medio-t">Está encendido otra vez</div>' if otra_vez else "") + "</div></div>")
        st.markdown(f'<div class="inf-l">{"".join(html)}</div>', unsafe_allow_html=True)
        if len(filas) > ver:
            st.button(f"Ver más ({len(filas) - ver})", key="rg_inf_mas",
                      on_click=lambda: st.session_state.update(rg_inf_ver=ver + 20))


def _reglas_estado(est):
    """Por qué la última revisión no pudo evaluar todo. Va antes de cualquier cifra."""
    if not est:
        st.info("La primera revisión empieza unos 3 minutos después de abrir la app. También "
                "puedes pulsar **Revisar ahora**.")
        return
    if est.get("error"):
        # Lo demás (datos, conteos) es de la última revisión completa: sus avisos ya no aplican.
        detalle = _por_motivo(est.get("cuentas_sin_dato") or [])
        st.warning(f"{est['error']} {detalle} Puede que falten avisos nuevos.")
        return
    fallos = est.get("no_apagados") or []
    if fallos:
        st.error("**Facebook no dejó apagar " + (f"{len(fallos)} conjuntos" if len(fallos) > 1 else
                 "un conjunto") + ".** Siguen gastando; la próxima revisión lo intenta otra vez. "
                 + " · ".join(f"{_md(x['nombre'])}: {_md(x['motivo'])}" for x in fallos[:5]))
    activas = [r for r in reglas.lista() if r["activa"]]
    bloqueos = (est.get("salud") or {}).get("bloqueos", [])
    if bloqueos and any(reglas.usa(r, reglas.CON_VENTAS) for r in activas):
        st.warning(f"**No se revisaron las reglas que usan ventas.** {' '.join(bloqueos)}")
    if any(reglas.usa(r, reglas.CON_CONVERSACIONES) for r in activas):
        for x in est.get("dudas_conv") or []:
            st.warning(f"**{_nombres([x])}:** {x['motivo']}. Sus avisos por conversaciones "
                       "quedan con dudas.")
    sin = est.get("cuentas_sin_dato") or []
    if sin:
        st.warning("No se revisaron estas cuentas, porque Facebook no entregó su gasto. "
                   + _por_motivo(sin))


# ---- Mis reglas (también en Configuración) ----
def _mis_reglas(avisos=None):
    """Crear, editar, activar y borrar las reglas. La misma vista sale en Reglas y en
    Configuración."""
    avisos = avisos if avisos is not None else db.avisos_reglas(desde=db.ahora() - timedelta(days=30))
    prom = reglas.ultima_revision().get("promedios") or {}
    ref = [f"{_num(prom['conversacion'])} US$ por conversación" if prom.get("conversacion") else "",
           f"{_num(prom['venta'])} US$ de ingreso por venta" if prom.get("venta") else ""]
    ref = " y ".join(x for x in ref if x).replace("$", "\\$")     # dos "$" serían una fórmula
    st.caption("Cada regla revisa los conjuntos encendidos y sus anuncios activos. Deben cumplirse "
               "**todas** sus condiciones. "
               + ("Los que marca como seguros los apaga sola." if reglas.ajustes()["apagar_auto"] else
                  "Te avisa, y desde la pestaña **Avisos** apagas cada uno con un toque.")
               + (f" Tus promedios: **{ref}**." if ref else ""))
    lista = reglas.lista()
    for r in lista:
        suyos = [a for a in avisos if a["regla"] == r["id"] and a["tipo"] == "apagaria"]
        v = [reglas.veredicto(a) for a in suyos]
        medidos = v.count("acierto") + v.count("error")
        dudosos = sum(a["regla"] == r["id"] and a["tipo"] == "dudoso" for a in avisos)
        apagados = sum(bool(a["apagado_en"]) for a in suyos)
        cuenta = " · ".join(x for x in (
            "" if r["activa"] else "Detenida",
            f"Señaló {len(suyos)} en 30 días" if suyos else "",
            f"{apagados} ya se apagaron" if apagados else "",
            f"acertó {v.count('acierto')} de {medidos}" if medidos else "",
            f"{dudosos} con dudas" if dudosos else "") if x)
        cuenta = cuenta or "Ningún conjunto la ha cumplido todavía"
        with st.container(border=True, key=f"rg_regla_{r['id']}"):
            st.toggle(_md(r["nombre"]), value=r["activa"], key=f"rg_on_{r['id']}",
                      on_change=lambda i=r["id"]: reglas.activar(i, st.session_state[f"rg_on_{i}"]))
            st.markdown(f'<div class="rg-fr">{_html.escape(reglas.frase(r))}</div>'
                        f'<div class="rg-s">{cuenta}</div>', unsafe_allow_html=True)
            with st.container(horizontal=True, gap="small"):
                if st.button("Editar", icon=":material/edit:", key=f"rg_ed_{r['id']}"):
                    _abrir_regla(r)
                if st.button("Borrar", icon=":material/delete:", key=f"rg_bo_{r['id']}"):
                    st.session_state["rg_borrar"] = r
                    _dialog_borrar_regla()
    if not lista:
        st.info("No tienes reglas. Crea la primera con **Nueva regla**.")
    if st.button("Nueva regla", icon=":material/add:", type="primary", key="rg_nueva"):
        _abrir_regla(reglas.nueva())
    _reglas_limites()


def _md(txt) -> str:
    """Texto del usuario, sin que Streamlit lo interprete como formato."""
    return re.sub(r"([\\`*_\[\]$~<>:#])", r"\\\1", str(txt))


def _abrir_regla(r):
    # `n` cambia en cada apertura: los campos empiezan con los valores de ESTA regla.
    n = st.session_state["rg_n"] = st.session_state.get("rg_n", 0) + 1
    st.session_state["rg_edit"] = {**r, "condiciones": [
        {**c, "k": f"{n}_{i}"} for i, c in enumerate(r["condiciones"])]}
    _dialog_regla()


def _usar_ejemplo(n):
    nombre = st.session_state.get(f"rg_ej_{n}")
    ej = next((e for e in reglas.EJEMPLOS if e["nombre"] == nombre), None)
    if ej:
        m = st.session_state["rg_n"] = st.session_state["rg_n"] + 1
        st.session_state["rg_edit"] = {**reglas.nueva(ej), "condiciones": [
            {**c, "k": f"{m}_{i}"} for i, c in enumerate(reglas.nueva(ej)["condiciones"])]}


def _agregar_condicion():
    d = st.session_state["rg_edit"]
    k = st.session_state["rg_k"] = st.session_state.get("rg_k", 0) + 1
    libres = [c for c in reglas.CAMPOS if c not in {x["campo"] for x in d["condiciones"]}]
    d["condiciones"].append({"campo": (libres or ["gasto"])[0], "op": ">=", "valor": 1, "k": f"mas{k}"})


def _quitar_condicion(k):
    d = st.session_state["rg_edit"]
    d["condiciones"] = [c for c in d["condiciones"] if c["k"] != k]


@st.dialog("Regla", width="medium")
def _dialog_regla():
    d, n = st.session_state.get("rg_edit"), st.session_state.get("rg_n")
    if not d:
        return
    with st.container(key="rg_dialogo"):
        if not d["id"]:
            st.selectbox("Empezar con un ejemplo", [e["nombre"] for e in reglas.EJEMPLOS], index=None,
                         placeholder="Opcional", key=f"rg_ej_{n}", on_change=_usar_ejemplo, args=(n,))
        r = {"id": d["id"], "activa": d["activa"], "condiciones": []}
        r["nombre"] = st.text_input("Nombre", value=d["nombre"], key=f"rg_nom_{n}", max_chars=60,
                                    placeholder="Ej.: Gasta y no trae conversaciones").strip()

        st.markdown("**Avisar cuando se cumpla todo esto:**")
        campos, ops = list(reglas.CAMPOS), list(reglas.OPERADORES)
        for c in list(d["condiciones"]):
            k = c["k"]
            with st.container(key=f"rg_cond_{k}", horizontal=True, gap="small",
                              vertical_alignment="center"):
                campo = st.selectbox("Dato", campos, index=campos.index(c["campo"]), key=f"rg_c_{k}",
                                     format_func=lambda x: reglas.CAMPOS[x][0],
                                     label_visibility="collapsed", width=210)
                op = st.selectbox("Comparación", ops, index=ops.index(c["op"]), key=f"rg_o_{k}",
                                  format_func=lambda x: reglas.OPERADORES[x],
                                  label_visibility="collapsed", width=150)
                entero = campo in reglas.ENTEROS
                minimo = None if campo == "ganancia" else 0 if entero else 0.0
                valor = st.number_input(
                    "Valor", min_value=minimo, step=1 if entero else 0.10,
                    value=int(float(c["valor"])) if entero else float(c["valor"]),
                    format="%d" if entero else "%.2f", key=f"rg_v_{k}_{entero}_{minimo is None}",
                    label_visibility="collapsed", width=140)
                st.button("", icon=":material/close:", key=f"rg_x_{k}", help="Quitar esta condición",
                          on_click=_quitar_condicion, args=(k,), type="tertiary",
                          disabled=len(d["condiciones"]) == 1)
            r["condiciones"].append({"campo": campo, "op": op, "valor": valor or 0})
        if len(d["condiciones"]) < reglas.MAX_CONDICIONES:
            st.button("Agregar condición", icon=":material/add:", key="rg_mas_cond", type="tertiary",
                      on_click=_agregar_condicion)

        periodos = list(reglas.PERIODOS)
        c1, c2 = st.columns(2)
        r["periodo"] = c1.selectbox(
            "Con los datos de", periodos, index=periodos.index(d["periodo"]), key=f"rg_p_{n}",
            format_func=lambda x: reglas.PERIODOS[x][0],
            help="Si encendiste el conjunto hace menos, solo cuenta desde el día en que lo encendiste.")
        r["espera_h"] = int(c2.number_input(
            "Esperar antes de revisar (horas)", 0, 720, int(d["espera_h"]), 1, key=f"rg_e_{n}",
            help="Después de crear o encender el conjunto, o de cambiarle el presupuesto. "
                 "Con 0 lo revisa de inmediato."))
        cuentas = {str(a["cuenta_id"]): a.get("cuenta_nombre") or str(a["cuenta_id"])
                   for a in db.obtener_anuncios() if a.get("cuenta_id")}
        for c in d["cuentas"]:
            cuentas.setdefault(c, c)
        with st.expander("Aplicar solo a algunos conjuntos",
                         expanded=bool(d["cuentas"] or d["contiene"])):
            r["cuentas"] = st.multiselect("Cuentas", sorted(cuentas, key=lambda c: cuentas[c].lower()),
                                          default=d["cuentas"], key=f"rg_cu_{n}",
                                          format_func=lambda c: cuentas[c], placeholder="Todas")
            r["contiene"] = st.text_input(
                "El nombre del conjunto o de la campaña contiene", value=d["contiene"],
                key=f"rg_co_{n}", max_chars=60, placeholder="Vacío: todos. Ej.: tricotín").strip()

        malos = reglas.problemas(r)
        if any(c["campo"] in ("costo_conv", "costo_venta", "roas") for c in r["condiciones"]):
            st.caption("Si no hay conversaciones, ventas o gasto, ese costo o el ROAS no se puede "
                       "calcular y la regla no se cumple. Para ese caso, usa «Conversaciones (Meta) "
                       "igual a 0» o «Ventas igual a 0».")
        if malos == ["Ponle un nombre."] or not malos:
            st.markdown(f'<div class="rg-vista"><b>{_html.escape(reglas.frase(r))}</b>'
                        f'{_probar_html(r)}</div>', unsafe_allow_html=True)
        for m in malos:
            st.caption(m)
        if st.button("Guardar regla", type="primary", key=f"rg_g_{n}", disabled=bool(malos),
                     width="stretch"):
            reglas.guardar(r)
            st.session_state.pop("rg_edit", None)
            st.rerun()


def _probar_html(r) -> str:
    """Qué conjuntos señalaría la regla con los datos de la última revisión."""
    p = reglas.probar(r)
    if not p:
        return ("<br>Para ver a cuáles señalaría, cierra esta ventana, pulsa «Revisar ahora» en "
                "Reglas y vuelve a abrirla.")
    motivos = {"no_tocar": "está en «No tocar»", "espera": "está en espera",
               "reencendidos": "lo encendiste hace poco después de un aviso"}
    ya = [x for x in p["cumplen"] if not x["motivo"]]
    filas = "".join(
        f'<li>{_html.escape(str(x["nombre"]))}: {_html.escape(x["valores"])}'
        + (f' No lo revisa: {motivos[x["motivo"]]}.' if x["motivo"] else "") + "</li>"
        for x in p["cumplen"][:8])
    if len(p["cumplen"]) > 8:
        filas += f'<li>y {len(p["cumplen"]) - 8} más.</li>'
    de = f'{p["total"]} conjunto{"s" if p["total"] != 1 else ""} encendido{"s" if p["total"] != 1 else ""}'
    cuando = _fmt_hace(p["cuando"], db.ahora())
    nota = ("<br>Al revisarla de verdad, también se comprueban los datos y los límites de seguridad."
            if ya else "")
    return (f'<br>Con los datos de {cuando}, cumplirían <b>{len(ya)} de {de}</b>.'
            f'{f"<ul>{filas}</ul>" if filas else ""}{nota}')


@st.dialog("Borrar regla")
def _dialog_borrar_regla():
    r = st.session_state.get("rg_borrar")
    if not r:
        return
    st.markdown(f"¿Borrar **{_md(r['nombre'])}**? Sus avisos anteriores se conservan.")
    if st.button("Sí, borrar", type="primary", key="rg_borrar_si", width="stretch"):
        reglas.borrar(r["id"])
        st.session_state.pop("rg_borrar", None)
        st.rerun()


def _reglas_limites():
    aj = reglas.ajustes()
    st.subheader("Límites de seguridad")
    st.caption("Se aplican a todas las reglas. Si se pasa un límite, el aviso queda con dudas y "
               "no se apagaría.")

    def guardar(clave):
        reglas.guardar_ajustes(**{clave: int(st.session_state[f"rg_aj_{clave}"])})
    g = st.columns(4, vertical_alignment="bottom")
    opciones = sorted({15, 30, 60, int(aj["cada"])})
    g[0].selectbox("Revisar cada", opciones, index=opciones.index(int(aj["cada"])), key="rg_aj_cada",
                   format_func=lambda m: f"{m} min", on_change=guardar, args=("cada",),
                   help="El cambio empieza después de la próxima revisión. Entre revisiones, un "
                        "conjunto puede gastar más que el límite de tu regla.")
    for col, clave, texto, lo, hi, paso, ayuda in (
            (g[1], "max_revision", "Máximo por revisión", 1, 50, 1,
             "Cuántos conjuntos apagaría como máximo cada vez. Los demás esperan a la siguiente."),
            (g[2], "max_porcentaje", "% máximo por revisión", 5, 100, 5,
             "De tus conjuntos encendidos. Desde 3 señalados a la vez, si se pasa puede ser un error "
             "en los datos y no se apaga ninguno."),
            (g[3], "cobertura_min", "% mínimo de ventas con ID", 50, 100, 5,
             "Solo para reglas que usan ventas.")):
        col.number_input(texto, lo, hi, int(aj[clave]), paso, key=f"rg_aj_{clave}",
                         on_change=guardar, args=(clave,), help=ayuda)

    st.subheader("No tocar")
    nombres, protegidos = {}, reglas.no_tocar()
    for a in db.obtener_anuncios():
        c = str(a.get("adset_id") or "")
        if c and (_es_activo(a) or c in protegidos):
            nombres[c] = f'{a.get("adset_nombre") or a.get("nombre") or c} · {a.get("cuenta_nombre") or ""} · …{c[-4:]}'
    opciones = sorted(set(nombres) | protegidos, key=lambda c: nombres.get(c, c).lower())
    st.multiselect("Conjuntos que ninguna regla revisa", opciones, default=sorted(protegidos),
                   key="rg_no_tocar", format_func=lambda c: nombres.get(c, c), placeholder="Ninguno",
                   on_change=lambda: reglas.guardar_no_tocar(st.session_state["rg_no_tocar"]))


# ---- Crecer: subir el presupuesto y duplicar los que venden (crecer.py) ----
_CRECER_ESTADO = {"hecho": ("Hecho", "gana-t"), "error": ("No se pudo", "pierde-t"),
                  "haciendo": ("Se quedó a la mitad: revísalo en Facebook", "pierde-t"),
                  "descartado": ("Descartado por ti", ""), "vencido": ("Ya no aplica", "")}


def _reglas_crecer(est):
    st.caption("Cuando un conjunto tiene ventas nuevas desde su último cambio, estas reglas le suben el "
               "presupuesto, lo duplican o las dos. **Gastan dinero**: por eso primero proponen y tú "
               "tocas el botón.")
    auto = st.toggle("Hacerlo automáticamente", value=crecer.automatico(), key="cr_auto",
                     on_change=lambda: crecer.guardar_automatico(st.session_state["cr_auto"]),
                     help=f"Encendido: en cada revisión la app sube y duplica sola, máximo "
                          f"{crecer.MAX_POR_REVISION} conjuntos por revisión y sin pasar los topes de la "
                          "regla. Apagado: solo propone.")
    if auto:
        st.warning("**La app sube presupuestos y duplica sola en Facebook.** Para volver a decidir tú, "
                   "apaga **Hacerlo automáticamente**.")
    bloqueos = (est.get("salud") or {}).get("bloqueos", [])
    if bloqueos:
        st.warning("**Ahora no propone nada.** " + " ".join(bloqueos))
    if (est.get("crecer") or {}).get("error"):
        st.warning("La última revisión de estas reglas falló. Se intenta otra vez en la próxima.")
    msg = st.session_state.pop("cr_msg", None)
    if msg:
        (st.success if msg[0] else st.error)(msg[1])

    todas = db.acciones_crecer()
    pendientes = [a for a in todas if a["estado"] == "pendiente"]
    st.subheader(f"Propuestas ({len(pendientes)})")
    if not pendientes:
        st.caption("Ningún conjunto cumple ahora una regla para crecer.")
    for a in pendientes:
        st.markdown(_accion_html(a), unsafe_allow_html=True)
        with st.container(horizontal=True, gap="small"):
            if st.button("Hacerlo", icon=":material/trending_up:", key=f"cr_si_{a['id']}"):
                st.session_state["cr_hacer"] = a["id"]
                _dialog_crecer()
            if st.button("Descartar", key=f"cr_no_{a['id']}", type="tertiary",
                         help="El conteo de ventas nuevas empieza otra vez desde ahora."):
                crecer.descartar(a["id"])
                st.rerun()

    st.subheader("Reglas para crecer")
    for r in crecer.lista():
        with st.container(border=True, key=f"rg_regla_cr_{r['id']}"):
            st.toggle(_md(r["nombre"]), value=r["activa"], key=f"cr_on_{r['id']}",
                      on_change=lambda i=r["id"]: crecer.activar(i, st.session_state[f"cr_on_{i}"]))
            st.markdown(f'<div class="rg-fr">{_html.escape(crecer.frase(r))}</div>',
                        unsafe_allow_html=True)
            with st.container(horizontal=True, gap="small"):
                if st.button("Editar", icon=":material/edit:", key=f"cr_ed_{r['id']}"):
                    _abrir_crecer(r)
                if st.button("Borrar", icon=":material/delete:", key=f"cr_bo_{r['id']}"):
                    crecer.borrar(r["id"])
                    st.rerun()
    if st.button("Nueva regla para crecer", icon=":material/add:", type="primary", key="cr_nueva"):
        _abrir_crecer(crecer.nueva())

    hechas = [a for a in todas if a["estado"] in ("hecho", "error", "haciendo", "descartado")][:30]
    if hechas:
        st.subheader("Lo que ya se hizo")
        st.markdown("".join(map(_accion_html, hechas)), unsafe_allow_html=True)


def _accion_html(a) -> str:
    d, esc = json.loads(a["datos"]), _html.escape
    hacer = []
    if a["subir"]:
        hacer.append(f'subir el presupuesto {a["subir"]} % (tope {_num(a["tope"])} US$ al día)')
    if a["copias"]:
        n = a["copias"]
        hacer.append(f'crear {n} copia{"s" if n != 1 else ""} '
                     f'{"encendida" if a["encender"] else "apagada"}{"s" if n != 1 else ""}')
    plan = " y ".join(hacer)
    plan = f'{plan[:1].upper()}{plan[1:]}.'
    if a["nivel"] == "campaign" and a["subir"]:
        plan += " El presupuesto está en la campaña: sube para todos sus conjuntos."
    txt, cls = _CRECER_ESTADO.get(a["estado"], ("", ""))
    n = a["ventas"]
    cifras = (f'{n} venta{"s" if n != 1 else ""} nueva{"s" if n != 1 else ""} desde su último cambio '
              f'({db.a_fecha(d["desde"]):%d/%m %H:%M}). En 7 días gastó {_num(d["gasto"])} y vendió '
              f'{_num(d["ingresos"])} US$'
              + (f', ROAS {_x(d["roas"])}.' if d.get("roas") is not None else ".")
              + (f' Utilidad desde el último cambio de presupuesto: {_num(d["utilidad"])} US$.'
                 if d.get("utilidad") is not None else ""))
    cuando = db.a_fecha(a["hecho_en"] or a["creado"])
    res = f'<div class="rg-d">{esc(a["resultado"])}</div>' if a["resultado"] else ""
    return (f'<div class="rg"><div class="rg-t"><span class="rg-n">{esc(str(a["nombre"]))}</span>'
            f'<span class="rg-v {cls}">{txt}</span></div>'
            f'<div class="rg-s">{esc(d["regla"])} · {cuando:%d/%m %H:%M} · {esc(a["cuenta"] or "")} · '
            f'ID {esc(a["adset_id"])}</div>'
            f'<div class="rg-x">{cifras}</div><div class="rg-d">{plan}</div>{res}</div>')


@st.dialog("Subir y duplicar")
def _dialog_crecer():
    a = db.accion_crecer(st.session_state.get("cr_hacer") or 0)
    if not a or a["estado"] != "pendiente":
        st.caption("Esa propuesta ya no está pendiente.")
        return
    st.markdown(_accion_html(a), unsafe_allow_html=True)
    st.warning("Esto cambia tu cuenta de Facebook ahora y puede gastar más dinero cada día."
               + ("" if a["encender"] or not a["copias"] else
                  " La copia queda apagada: no gasta hasta que la enciendas."))
    if a["copias"]:
        with st.spinner("Leyendo el número de WhatsApp del original…"):
            leido = fb.leer_numeros("adset", a["adset_id"], a["conexion_id"])
        numero = next((c["numero"] for c in leido["conjuntos"]), "")
        if numero:
            st.markdown(f"La copia quedará con el WhatsApp **+{numero}**, el del original.")
        elif leido["error"] or leido["conjuntos"]:
            st.warning("No se pudo leer el WhatsApp del original: **no se va a duplicar**. "
                       "Hazlo con el botón Duplicar del conjunto y elige ahí el número.")
    if st.button("Sí, hacerlo en Facebook", type="primary", key="cr_ok", width="stretch"):
        with st.spinner("Cambiando en Facebook…"):
            r = crecer.hacer(a["id"], usuario=config.APP_USER)
        st.session_state["cr_msg"] = (r["ok"], f"«{_md(a['nombre'])}»: {_md(r['texto'])}")
        st.rerun()


def _abrir_crecer(r):
    st.session_state["cr_n"] = st.session_state.get("cr_n", 0) + 1
    st.session_state["cr_edit"] = dict(r)
    _dialog_regla_crecer()


@st.dialog("Regla para crecer", width="medium")
def _dialog_regla_crecer():
    d, n = st.session_state.get("cr_edit"), st.session_state.get("cr_n")
    if not d:
        return
    r = {"id": d["id"], "activa": d["activa"]}
    r["nombre"] = st.text_input("Nombre", value=d["nombre"], key=f"cr_nom_{n}", max_chars=60).strip()
    st.markdown("**Cuando un conjunto tenga:**")
    c1, c2, c3 = st.columns(3, vertical_alignment="bottom")
    r["ventas"] = int(c1.number_input("Ventas nuevas", 1, 100, int(d["ventas"]), 1, key=f"cr_v_{n}",
                                      help="Desde su último cambio: cuando lo creaste, lo encendiste, le "
                                           "cambiaste el presupuesto o actuó una de estas reglas."))
    r["roas"] = float(c2.number_input("ROAS mínimo (7 días)", 0.0, 100.0, float(d["roas"]), 0.1,
                                      key=f"cr_r_{n}", help="Para no subirle a uno que vende pero pierde "
                                                            "dinero. Con 0 no se mira."))
    r["espera_h"] = int(c3.number_input("Horas entre cambios", 0, 720, int(d["espera_h"]), 1,
                                        key=f"cr_e_{n}", help="Un cambio seguido de otro hace que Facebook "
                                                              "vuelva a aprender. Con 0 no espera."))
    st.markdown("**Hacer esto:**")
    c1, c2 = st.columns(2, vertical_alignment="bottom")
    r["subir"] = int(c1.number_input("Subir el presupuesto (%)", 0, 100, int(d["subir"]), 5,
                                     key=f"cr_s_{n}", help="Con 0 no lo sube."))
    r["tope"] = float(c2.number_input("Sin pasar de (US$ al día)", 0.0, 10000.0, float(d["tope"]), 1.0,
                                      key=f"cr_t_{n}", help="El presupuesto nunca queda por encima."))
    c1, c2 = st.columns(2, vertical_alignment="bottom")
    r["copias"] = int(c1.number_input("Duplicar (copias cada vez)", 0, 3, int(d["copias"]), 1,
                                      key=f"cr_c_{n}", help="Con 0 no lo duplica. La copia empieza con el "
                                                            "presupuesto que tenía antes de subirlo."))
    r["max_copias"] = int(c2.number_input("Máximo de copias por conjunto", 0, 10, int(d["max_copias"]), 1,
                                          key=f"cr_m_{n}", help="En total. Una copia no se vuelve a copiar."))
    r["encender"] = st.toggle("Encender la copia de una vez", value=bool(d["encender"]), key=f"cr_en_{n}",
                              help="Encendida empieza a gastar apenas Facebook la apruebe.")
    cuentas = {str(a["cuenta_id"]): a.get("cuenta_nombre") or str(a["cuenta_id"])
               for a in db.obtener_anuncios() if a.get("cuenta_id")}
    for c in d["cuentas"]:
        cuentas.setdefault(c, c)
    with st.expander("Aplicar solo a algunos conjuntos", expanded=bool(d["cuentas"] or d["contiene"])):
        r["cuentas"] = st.multiselect("Cuentas", sorted(cuentas, key=lambda c: cuentas[c].lower()),
                                      default=d["cuentas"], key=f"cr_cu_{n}",
                                      format_func=lambda c: cuentas[c], placeholder="Todas")
        r["contiene"] = st.text_input("El nombre del conjunto o de la campaña contiene",
                                      value=d["contiene"], key=f"cr_co_{n}", max_chars=60,
                                      placeholder="Vacío: todos").strip()
    malos = crecer.problemas(r)
    if not malos:
        st.markdown(f'<div class="rg-vista"><b>{_html.escape(crecer.frase(r))}</b></div>',
                    unsafe_allow_html=True)
    for m in malos:
        st.caption(m)
    if st.button("Guardar regla", type="primary", key=f"cr_g_{n}", disabled=bool(malos), width="stretch"):
        crecer.guardar(r)
        st.session_state.pop("cr_edit", None)
        st.rerun()


# ---- Avisos ----
def _reglas_resumen(avisos):
    """Qué habría pasado si las reglas apagaran de verdad (30 días)."""
    v = {a["id"]: reglas.veredicto(a) for a in avisos}
    medidos = [a for a in avisos if v[a["id"]] in ("acierto", "error")]
    aciertos = sum(v[a["id"]] == "acierto" for a in medidos)
    neto = sum(a["gasto_despues"] - a["ingresos_despues"] for a in medidos)
    if not medidos:
        valor, cls, nota = "—", "", "Aún no hay resultados para medir"
    else:
        valor = f'{"+" if round(neto, 2) > 0 else ""}{_num(neto)}<small>US$</small>'
        cls = "gana-t" if round(neto, 2) > 0 else "pierde-t" if round(neto, 2) < 0 else ""
        nota = ("Habrías ahorrado esto" if neto > 0 else "Habrías dejado de ganar esto" if neto < 0
                else "Ni ganabas ni perdías")

    def celda(titulo, v_, meta="", c="", clave=False):
        return (f'<div class="caja-c{" clave" if clave else ""}"><div class="caja-l">{titulo}</div>'
                f'<div class="caja-v {c}">{v_}</div><div class="caja-m">{meta}</div></div>')
    st.markdown(
        '<div class="caja"><div class="caja-f uno">'
        + celda("Si hubieran apagado", valor, nota, cls, True)
        + celda("Señalados", len(avisos), f"{sum(bool(a['apagado_en']) for a in avisos)} ya se apagaron · 30 días")
        + celda("Habría acertado", f"{aciertos} de {len(medidos)}" if medidos else "—",
                f"Se mide {reglas.HORAS_VEREDICTO // 24} días después")
        + '</div></div>', unsafe_allow_html=True)


def _aviso_html(a) -> str:
    d, esc = json.loads(a["datos"]), _html.escape
    v = reglas.veredicto(a)
    txt, cls = _VEREDICTOS[v]
    if a["tipo"] == "dudoso":
        cls = ""                               # no cuenta en el resumen: sin color
    if a["seguido_hasta"]:
        hasta = db.a_fecha(a["seguido_hasta"])
        horas = int((hasta - db.a_fecha(a["creado"])).total_seconds() // 3600)
        lapso = f"{horas} h" if horas < 48 else f"{horas // 24} días"
        n = round(a["conv_despues"])
        despues = (f'<b>Después del aviso ({lapso}):</b> gastó {_num(a["gasto_despues"])} y trajo '
                   f'{n} conversaci{"ón" if n == 1 else "ones"}')
        if a["ventas_fiables"]:
            gan = a["ingresos_despues"] - a["gasto_despues"]
            despues += (f'. Ventas: {a["ventas_despues"]} por {_num(a["ingresos_despues"])} → '
                        f'<b>{"+" if round(gan, 2) > 0 else ""}{_num(gan)} US$</b>')
        else:
            despues += ". Sus ventas no se pueden confirmar"
        despues = f'<div class="rg-d">{despues}</div>'
    else:
        despues = '<div class="rg-d">El seguimiento empieza en la próxima revisión.</div>'
    dudas = "".join(f"<li>{esc(x)}.</li>" for x in (a["dudas"] or "").split("\n") if x)
    dudas = f'<div class="rg-d">No lo apagaría todavía:<ul>{dudas}</ul></div>' if dudas else ""
    if d.get("fallo") and not a["apagado_en"]:
        dudas += (f'<div class="rg-d pierde-t">Facebook no dejó apagarlo: {esc(d["fallo"])} '
                  'La próxima revisión lo intenta otra vez.</div>')
    return (f'<div class="rg"><div class="rg-t"><span class="rg-n">{esc(str(a["nombre"]))}</span>'
            f'<span class="rg-v {cls}">{txt}</span></div>'
            f'<div class="rg-s">{esc(d["regla"])} · {db.a_fecha(a["creado"]):%d/%m %H:%M} · '
            f'{esc(a["cuenta"] or "")} · ID {esc(a["adset_id"])}</div>'
            f'<div class="rg-x" title="{esc(d["frase"])}">{esc(d["valores"])}</div>{dudas}{despues}</div>')


def _aplicar_aviso(a):
    """Apaga en Facebook el conjunto de un aviso. Acción MANUAL (botón + confirmación): el
    motor de reglas solo apaga por su cuenta con «Apagar automáticamente» encendido."""
    ids = json.loads(a["ad_ids"])
    ans = [x for x in (db.obtener_anuncio(i) for i in ids) if x]
    conexion_id = ans[0].get("conexion_id") if ans else None
    r = fb.cambiar_estado(a["adset_id"], "adset", False, conexion_id)
    if r["ok"]:
        db.set_estado_ads(ids, False)
        db.actualizar_aviso_regla(a["id"], {
            "apagado_en": db.a_texto(db.ahora()),
            "datos": json.dumps({**json.loads(a["datos"]), "apagado_por": "tu"}, ensure_ascii=False)})
        _bitacora_estado({"nombre": a["nombre"], "status_obj_id": a["adset_id"],
                          "status_nivel": "adset", "cuenta": a["cuenta"]}, False)
        st.session_state["rg_apagar_msg"] = (
            "ok", f"«{a['nombre']}»: apagado en Facebook. Deja de gastar.")
    elif r.get("eliminado"):
        st.session_state["rg_apagar_msg"] = ("ok", f"«{a['nombre']}»: {r['error']}")
    else:
        st.session_state["rg_apagar_msg"] = ("err", f"No se pudo apagar: {r['error']}")


@st.dialog("Apagar conjunto")
def _dialog_apagar_aviso():
    a = st.session_state.get("rg_apagar")
    if not a:
        return
    d = json.loads(a["datos"])
    st.markdown(f"**{_md(a['nombre'])}**")
    st.caption(f"{a['cuenta'] or ''} · ID {a['adset_id']}")
    st.markdown(f"Regla: **{_md(d['regla'])}** — {_md(d['valores'])}")
    st.warning("Se pausa el conjunto en Facebook y deja de gastar. Puedes volver a "
               "encenderlo cuando quieras.")
    if st.button("Sí, apagar en Facebook", type="primary", key="rg_apagar_ok", width="stretch"):
        with st.spinner("Apagando en Facebook…"):
            _aplicar_aviso(a)
        st.session_state.pop("rg_apagar", None)
        st.rerun()


def _reglas_avisos(avisos, est):
    grupos = {"apagaria": "Señalados", "dudoso": "Con dudas"}
    n = {t: sum(a["tipo"] == t for a in avisos) for t in grupos}
    st.subheader("Avisos de los últimos 30 días")
    msg = st.session_state.pop("rg_apagar_msg", None)
    if msg:
        (st.success if msg[0] == "ok" else st.error)(msg[1])
        st.toast(msg[1])
    tipo = st.segmented_control("Avisos", list(grupos), default="apagaria", key="rg_tipo",
                                format_func=lambda t: f"{grupos[t]} ({n[t]})",
                                label_visibility="collapsed") or "apagaria"
    sus_avisos = [a for a in avisos if a["tipo"] == tipo]
    if not sus_avisos:
        st.caption("Ninguna regla habría apagado un conjunto." if tipo == "apagaria"
                   else "No hay avisos con dudas.")
    else:
        if tipo == "apagaria":
            auto = reglas.ajustes()["apagar_auto"]
            st.caption("Con estas cifras, la regla lo apagaría. " + (
                "El apagado automático está encendido: los seguros se pausan solos; también "
                "puedes apagar cualquiera aquí." if auto else
                "El apagado automático está apagado: aquí lo apagas tú, con el botón de cada uno."))
        else:
            st.caption("Cumplen una regla, pero algún dato no es seguro o se pasó un límite. No se "
                       "habrían apagado.")
        ver = st.session_state.get("rg_ver", 20)
        if tipo == "apagaria":
            for a in sus_avisos[:ver]:
                st.markdown(_aviso_html(a), unsafe_allow_html=True)
                ids = json.loads(a["ad_ids"])
                encendido = any(reglas.es_activo(x)
                                for x in (db.obtener_anuncio(i) for i in ids) if x)
                if not encendido:
                    st.caption("Ya está apagado.")
                elif st.button("Apagar en Facebook", icon=":material/power_settings_new:",
                               key=f"rg_ap_{a['id']}"):
                    st.session_state["rg_apagar"] = a
                    _dialog_apagar_aviso()
        else:
            st.markdown("".join(map(_aviso_html, sus_avisos[:ver])), unsafe_allow_html=True)
        if len(sus_avisos) > ver:
            st.button(f"Ver más ({len(sus_avisos) - ver})", key="rg_mas",
                      on_click=lambda: st.session_state.update(rg_ver=ver + 20))
        st.caption("Las ventas de después pueden venir de conversaciones anteriores al aviso: "
                   "habrían llegado aunque se apagara. Por eso, un error puede ser menor de lo que parece.")
    c, completa = est.get("cuenta") or {}, db.a_fecha(est.get("completa"))
    if c and completa:
        partes = [("revisados", "revisados"), ("ya_avisados", "ya avisados"),
                  ("no_tocar", "en «No tocar»"), ("reencendidos", "encendidos por ti después de un aviso"),
                  ("sin_gasto", "sin gasto confirmado")]
        st.caption(f"Última revisión completa ({completa:%d/%m %H:%M}): "
                   f"{c.get('activos', 0)} conjuntos encendidos. "
                   + " · ".join(f"{c[k]} {t}" for k, t in partes if c.get(k)))


# ---- Mis datos ----
def _reglas_datos(est, ahora):
    st.subheader("¿Tus ventas sirven para apagar?")
    salud = est.get("salud") or {}
    if not salud:
        st.caption("Se sabrá después de la primera revisión completa.")
        return
    esc, minimo = _html.escape, reglas.ajustes()["cobertura_min"]

    def pct(x):
        if x["pct"] is None:
            return "—"
        return f'<span class="{"" if x["pct"] >= minimo else "pierde-t"}">{x["pct"]} %</span>'

    def filas(datos, lectura):
        out = ""
        for x in datos:
            sub = ""
            if lectura and x.get("clave"):
                lec = db.lectura_ventas(x["clave"])      # la de ahora, no la de la revisión
                ok = db.a_fecha(lec["ultimo_ok"])
                sub = f'Última lectura correcta: {_fmt_hace(ok, ahora) if ok else "ninguna"}'
                sub += f' · Falla: {esc(lec["motivo"])}' if lec["motivo"] else ""
                sub = f'<div class="sub">{sub}</div>'
            out += (f'<tr><td>{esc(x["nombre"])}{sub}</td><td>{x["ventas"]}</td>'
                    f'<td>{x["con_id"]}</td><td>{pct(x)}</td></tr>')
        return out
    cob = salud.get("cobertura")
    st.caption("Esto solo afecta a las reglas que usan ventas, ROAS, ganancia o costo por venta. Las de "
               "gasto y conversaciones no lo necesitan.")
    st.caption((f"**{cob} %** de las ventas recientes trae el ID de un anuncio conocido. Es el dato más "
                "bajo entre los últimos 7 días y los últimos 3. " if cob is not None
                else "No hay ventas en los últimos 7 días. ")
               + f"El mínimo es {minimo} %. Una venta sin ID no se le suma a ningún anuncio, y entonces "
               "parece que no vende.")
    for b in salud.get("bloqueos", []):
        st.warning(b)
    for d in salud.get("dudas", []):
        st.warning(f"{d}. Los avisos que usan ventas quedan con dudas.")
    cab = "<thead><tr><th>{}</th><th>Ventas</th><th>Con ID</th><th>%</th></tr></thead>"
    c1, c2 = st.columns(2)
    for col, titulo, datos, lectura in ((c1, "De dónde vienen", salud.get("fuentes") or [], True),
                                        (c2, "Producto", salud.get("productos") or [], False)):
        if datos:
            col.markdown(f'<table class="rg-tab">{cab.format(titulo)}<tbody>{filas(datos, lectura)}'
                         "</tbody></table>", unsafe_allow_html=True)


def pagina_actividad():
    st.title("Bitácora")
    _fila_producto_fc()
    _panel_actividad()
    if not _producto_fc():       # son de todas las cuentas, no de un producto
        _panel_solicitudes_fb()


def _panel_solicitudes_fb():
    """Cuántas solicitudes se le hicieron a Facebook cada día, y si frenó alguna."""
    filas = db.solicitudes_fb()
    st.subheader("Solicitudes a Facebook")
    if not filas:
        st.caption("Se empiezan a contar desde esta versión. Aquí sale cada día.")
        return
    dias = {}
    for f in filas:
        d = dias.setdefault(f["dia"], {"Día": f"{f['dia'][8:]}/{f['dia'][5:7]}", "Total": 0,
                                       **dict.fromkeys(fb.TIPOS_SOLICITUD, 0),
                                       "Frenos": 0, "Uso máximo": 0})
        d["Total"] += f["n"]
        d[f["tipo"]] = f["n"]
        d["Frenos"] += f["frenos"]
        d["Uso máximo"] = max(d["Uso máximo"], f["uso_max"])
    st.caption("Últimos 14 días. «Frenos» son las que Facebook rechazó por ir muy rápido. «Uso máximo» "
               "es lo más cerca que se estuvo del tope, según Facebook. No cuenta los mensajes de WhatsApp.")
    st.dataframe(pd.DataFrame([{**d, "Uso máximo": f"{d['Uso máximo']} %" if d["Uso máximo"] else "Sin dato"}
                               for d in dias.values()]), hide_index=True, use_container_width=True)


def _panel_actividad():
    st.caption("Cada cambio de presupuesto y cada anuncio pausado o activado, con el ROAS, el "
               "gasto y las ventas de ese momento. También cada duplicado y, si falló, por qué.")
    suyo = _producto_fc()
    filtro = st.radio("Ver", ["Todo", "Solo presupuesto", "Solo estado", "Solo duplicados"],
                      horizontal=True, key="bit_filtro")
    acc = {"Solo presupuesto": "presupuesto", "Solo estado": "estado",
           "Solo duplicados": "duplicar"}.get(filtro)
    filas = db.leer_bitacora(limite=20000 if suyo else 1000, accion=acc)
    if suyo:
        objetos = {str(a.get(k)) for a in _del_producto(db.obtener_anuncios(solo_activos=False))
                   for k in ("ad_id", "adset_id", "campaign_id") if a.get(k)}
        filas = [f for f in filas if str(f.get("obj_id")) in objetos][:1000]
    total = len(filas) if suyo else db.contar_bitacora()
    st.caption(f"{total} evento(s) en total")
    if not filas:
        st.info("Aún no hay actividad. Cuando cambies un presupuesto, o pauses o actives un "
                "anuncio, quedará registrado aquí.")
        return

    def _fmt(r):
        ts = db.a_fecha(r.get("ts"))
        cuando = ts.strftime("%d/%m %H:%M") if ts else (r.get("ts") or "")[:16]
        if r["accion"] == "presupuesto":
            cambio = f"{_usd(r.get('valor_anterior') or 0)} → {_usd(r.get('valor_nuevo') or 0)}"
        elif r["accion"] == "estado":
            cambio = "Activado" if (r.get("valor_nuevo") or 0) else "Pausado"
        else:
            cambio = r.get("detalle") or ""
        # Contexto legible (ROAS/ventas) desde el JSON del detalle.
        ctx = ""
        try:
            d = json.loads(r.get("detalle") or "{}")
            if isinstance(d, dict) and "roas" in d:
                ctx = f"ROAS {_x(d.get('roas'))} · {d.get('ventas', 0)} ventas · gasto {_usd(d.get('gasto_usd') or 0)}"
        except Exception:
            ctx = "" if r["accion"] == "duplicar" else r.get("detalle") or ""
        return {"Fecha": cuando, "Acción": r["accion"], "Anuncio": r.get("nombre") or "",
                "Cuenta": r.get("cuenta") or "", "Cambio": cambio, "Contexto": ctx}

    df = pd.DataFrame([_fmt(r) for r in filas])
    st.dataframe(df, hide_index=True, use_container_width=True, height=460)
    c1, c2 = st.columns(2)
    c1.download_button("Descargar CSV (para la IA)", df.to_csv(index=False).encode("utf-8"),
                       "bitacora_actividad.csv", "text/csv", use_container_width=True)
    if not suyo and c2.button("Borrar toda la bitácora", use_container_width=True):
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
    if st.button("Actualizar diagnóstico"):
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

    _panel_solicitudes_fb()

    # Cuentas que llegaron al límite: la app no las consulta hasta la hora que sale aquí.
    espera = fb.cuentas_en_espera()
    if espera:
        st.markdown("**Cuentas en espera:** la app las volverá a consultar después de esta hora. "
                    "«todas» pausa todas las lecturas de la cuenta. Si sale otro nombre, solo "
                    "se pausa esa consulta.")
        st.dataframe(pd.DataFrame([{"Cuenta": x["nombre"], "Consulta": x["consulta"],
                                    "Motivo": x["motivo"], "Hasta": x["hasta"]} for x in espera]),
                     hide_index=True, use_container_width=True)

    # Cambios de presupuesto en cola (por el límite de Facebook): se reintentan solos.
    pend = fb.pendientes_presupuesto()
    if pend:
        st.warning(f"Hay **{len(pend)}** cambio(s) de presupuesto en cola (Facebook estaba "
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
        st.caption("No hay cambios de presupuesto pendientes")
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
    """Versión, último 'arrastre' de anuncios y uso de la API, al pie del Dashboard. Se refresca
    solo cada 30 s (rerun del fragmento, NO recarga de página → no cierra la sesión)."""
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
    # Línea de estado en texto. La versión va PRIMERO (el sidebar no se ve en el iframe de
    # Datibot): confirma de un vistazo que el redespliegue tomó el código nuevo.
    partes = [f"<span>{APP_VERSION}</span>", f"<span>Anuncios: {cuando}</span>",
              f"<span>Se actualizan {cad}</span>"]
    vent_check = db.get_config("ultima_sync_ventas", "") or ""
    dtv = db.a_fecha(vent_check) if vent_check else None
    if dtv:
        partes.append(f"<span>Ventas: {_fmt_hace(dtv, ahora)}</span>")
    hoy = sum(f["n"] for f in db.solicitudes_fb(1))
    if hoy:
        partes.append("<span>Solicitudes a Facebook hoy: " + f"{hoy:,}".replace(",", ".") + "</span>")
    uso = est.get("uso_api")
    if uso:  # solo si es > 0 (0% no aporta y confunde)
        partes.append(f"<span>Uso de la API: {uso}%</span>")
    if fb._throttled_reciente():  # se limpia solo cuando ya se recuperó
        partes.append('<span class="aviso">Facebook frenó el ritmo por un momento</span>')
    st.markdown(f'<div class="estado-linea">{"".join(partes)}</div>', unsafe_allow_html=True)


def _linea_foto():
    """«Datos de Meta de las 10:15 AM» y el dólar usado: lo mismo que dicen las demás pantallas."""
    if not _hay_conexion_fb():
        return
    f = foto.actual()
    cuando = f["cuando"]
    if cuando:
        dia = "" if cuando.date() == db.ahora().date() else f" del {cuando:%d/%m}"
        txt = f"Datos de Meta de las {_hora12(cuando)}{dia}"
        st.session_state["_foto_vista"] = db.a_texto(cuando)
    else:
        txt = "Meta todavía no ha entregado datos"
    tasas = [f"1 USD = {_num(1 / t)} {m}" for m, t in sorted(f["tasas"].items()) if m != "USD" and t]
    st.caption(" · ".join([txt, *tasas]))


@st.fragment(run_every=30)
def _boton_datos_nuevos():
    """«Ver datos nuevos», arriba: solo sale cuando llegaron anuncios o ventas."""
    ult = db.get_config("ultima_actualizacion", "") or ""
    # Si llegaron datos nuevos (anuncios o ventas) desde el último render, OFRECEMOS
    # actualizar con un botón — NO hacemos un st.rerun() automático. Motivo: un rerun
    # completo aquí DESCARTA cualquier @st.dialog abierto (Info / Presupuesto /
    # Duplicar). Como este fragmento corre cada 30 s y las ventas/anuncios se
    # sincronizan seguido, el rerun automático cerraba los diálogos al instante o no
    # dejaba ni abrirlos ("no se abre nada"). El botón deja al usuario refrescar cuando
    # quiera, sin interrumpir lo que esté haciendo. (Reproducido y verificado: los ticks
    # del fragmento NO cierran el diálogo; solo el st.rerun() completo lo cerraba.)
    vent_cambio = db.get_config("ventas_cambio", "") or ""
    f = foto._FOTO                 # sin esperar a Facebook
    firma = f"{ult}|{vent_cambio}|{db.a_texto(f['cuando']) if f and f['cuando'] else ''}"
    prev = st.session_state.get("_ult_sync_visto")
    if prev is None:
        st.session_state["_ult_sync_visto"] = firma
    elif prev != firma:
        if st.button("Ver datos nuevos", icon=":material/refresh:", key="_btn_datos_nuevos",
                     help="Llegaron anuncios o ventas nuevos"):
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
    titulo = ("Ventas al día" if hilos.get("ventas_vivo")
              else "Sincronización de ventas detenida")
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
                f"El dashboard está contando **solo '{fuente}'**, así que NO suma las "
                "ventas del Google Sheet aunque sí se sincronizan. Ve a **Configuración → "
                "Moneda → Fuente de las ventas** y elige **'Todas'** o **'Solo Google Sheets'**.")
        en_curso = fb.sync_ventas_en_curso()
        if en_curso:
            st.info("Sincronizando en segundo plano… el conteo se actualiza solo al terminar. "
                    "Puedes seguir usando la app.")
        b1, b2 = st.columns(2)
        if b1.button("Sincronizar ventas ahora", type="primary",
                     use_container_width=True, disabled=en_curso):
            # NO bloquea la UI: corre en segundo plano y el timer refresca al terminar.
            if fb.sincronizar_ventas_async():
                st.success("Sincronización iniciada en segundo plano. El conteo se "
                           "actualizará solo en cuanto termine (unos segundos).")
            else:
                st.info("Ya hay una sincronización en curso.")
            st.rerun()
        if b2.button("Reiniciar hilos de fondo", use_container_width=True,
                     help="Vuelve a lanzar los hilos si se detuvieron."):
            fb.iniciar_polling()
            st.success("Hilos reiniciados.")
            st.rerun()
        msgs = est.get("mensajes", [])
        if msgs:
            st.caption("Últimos mensajes del sistema (errores de sync, etc.):")
            st.code("\n".join(msgs[:12]))


def pagina_dashboard():
    izq, der = st.columns([3, 2], vertical_alignment="center")
    with izq:
        _top_tabs("dashboard", ancho=False)
    with der, st.container(key="acciones_datos"):
        # Recargar es la acción principal; Actualizar, la secundaria. Las ventas del Sheet se
        # leen solas (y a mano en Configuración → Fuentes de ventas).
        b1, b2 = st.columns(2)
        if b1.button("Recargar Facebook", icon=":material/sync:", use_container_width=True, type="primary",
                     help="COMPLETO y pesado (unos segundos): vuelve a descubrir cuentas, "
                          "re-lista TODOS los anuncios/conjuntos/campañas y refresca el gasto. "
                          "Úsalo cuando creaste, duplicaste, prendiste/apagaste o cambiaste algo "
                          "en el Administrador de Anuncios y quieres que aparezca aquí. La app "
                          "también lo hace sola cada 30 min."):
            _recargar_facebook()
        if b2.button("Actualizar ahora", icon=":material/refresh:", use_container_width=True, type="secondary",
                     help="Pide a Meta el gasto y las conversaciones de este momento. Con esos "
                          "números quedan todas las pantallas, también las de FlujoChat, las reglas "
                          "y Telegram. Solos se actualizan cada 15 minutos."):
            with st.spinner("Pidiendo los datos a Meta…"):
                _actualizar_ahora()
            st.rerun()
    izq, der = st.columns([3, 2], vertical_alignment="bottom")
    with izq:
        _botones_rango()
    with der:
        _selector_equivalente()
    _linea_foto()
    _boton_datos_nuevos()
    _en_preparacion()

    seccion_vista_general()
    st.divider()
    if not _producto_fc():     # Facebook da el gasto por país por cuenta, no por producto
        seccion_por_pais()
    if st.session_state.get("_hueco_pais") is not None:
        with st.session_state["_hueco_pais"]:
            _resumen_pais()
    if not _producto_fc():
        st.divider()
    # Asistente IA AL FINAL del dashboard (usa los datos ya calculados).
    _seccion_ia(st.session_state.get("_ia_filas", []),
                st.session_state.get("_ia_contexto", ""))
    _timer_actualizacion()


# --------------------------------------------------------------------------- #
#  Entrada principal (navegación por páginas)
# --------------------------------------------------------------------------- #
def main():
    _t_rerun = time.time()
    _inject_theme_vars()   # paleta según ?theme= (sigue el tema de Datibot)
    _gate_password()
    _inject_css()
    _inject_responsive_css()
    _inject_flujochat_css()
    _leer_producto_fc()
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
    if _producto_fc() and pagina not in _PAGINAS_PRODUCTO:
        pagina = "dashboard"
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
    elif pagina == "reglas":
        pagina_reglas()
    elif pagina == "productos":
        pagina_productos()
    else:
        pagina_dashboard()
    # La navegación va al FINAL para que quede al pie de la barra lateral,
    # debajo de los paneles (filtros, registrar venta, IA, cuadre).
    _sidebar_nav(pagina)
    _preparar_hoy()
    print(f"[perf] rerun {pagina}: {time.time() - _t_rerun:.1f}s", flush=True)


main()
