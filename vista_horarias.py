"""
vista_horarias.py
La página Reglas: estado de las corridas, interruptores, una tarjeta por regla, los conjuntos y el
historial de las reglas de cada hora (horarias.py).
"""
import json
from datetime import timedelta

import pandas as pd
import streamlit as st

import db
import facebook_api as fb
import flujochat_source
import horarias as h
import reglas

QUE = {"apagar": "Apagado", "rescatar": "Encendido (rescate)", "subir": "Subió", "bajar": "Bajó",
       "a_mano": "Lo cambiaste a mano"}
_ESTADO = {"ok": "OK", "errores": "Con errores", "fallo": "Falló", "cortada": "Se cortó a la mitad",
           "perdida": "No se ejecutó", "corriendo": "Corriendo ahora"}
_COPIA = {"pendiente": "Por completar", "lista": "OK", "mala": "Error: quedó apagada", "error": "Error",
          "cancelada": "No se creó", "vencida": "No alcanzó antes de las 12:00"}


def _seguro(txt) -> str:
    """Sin "$" ni formato: Streamlit convierte dos "$" en una fórmula."""
    t = str(txt)
    for c in "\\`*_[]$~<>#":
        t = t.replace(c, "\\" + c)
    return t


def _cuantos(lista, que) -> str:
    return f"{len(lista)} {que}{'' if len(lista) == 1 else 's'}"


def _guardar(**cambios) -> bool:
    malos = h.guardar(**cambios)
    for m in malos:
        st.toast(m)
    return not malos


# ---- arriba: estado, avisos rojos e interruptores ----
def estado(solo_ver: bool) -> None:
    aj, ahora = h.ajustes(), db.ahora()
    ult, prox = h.ultima_corrida(), h.proxima()
    d = aj["desde_hora"]
    linea = ["Las reglas corren cada hora en punto"
             + (f", de {d}:00 AM a 11:00 PM" if d else ", las 24 horas")
             + " (hora Bogotá)"]
    if ult:
        cuando = db.a_fecha(ult["hora"])
        dia = "" if cuando.date() == ahora.date() else f"{cuando:%d/%m} "
        linea.append(f"Última corrida: {dia}{h.hora_txt(cuando)} · {_ESTADO[ult['estado']]}"
                     + (" (simulación)" if ult["simulacion"] else ""))
    else:
        linea.append("Todavía no hay corridas")
    linea.append(f"Próxima: {h.hora_txt(prox)}" if prox else "Detenidas")
    st.markdown('<div class="estado-linea">' + "".join(f"<span>{x}</span>" for x in linea) + "</div>",
                unsafe_allow_html=True)
    st.caption("Escalar (subir presupuesto y duplicar): solo antes de las 12:00 del día. Después "
               "solo se apaga, se baja y se rescata.")

    if h.corre(aj):
        perdidas = db.filas("SELECT hora, estado FROM hr_corridas WHERE estado IN ('perdida', 'cortada') "
                            "AND hora >= ? ORDER BY hora", [db.a_texto(ahora - timedelta(hours=12))])
        if perdidas:
            horas = ", ".join(h.hora_txt(db.a_fecha(x["hora"])) for x in perdidas[-4:])
            st.error(f"La corrida de las {horas} no se ejecutó." if len(perdidas) == 1 else
                     f"Las corridas de {horas} no se ejecutaron.")
        bloqueado = h.bloqueo()
        if bloqueado:
            st.error(f"**El escalado está bloqueado.** {_seguro(bloqueado['motivo'])}. Se libera cuando una "
                     "corrida completa salga bien.")
    errores = (json.loads(ult["resumen"] or "{}").get("errores") or []) if ult else []
    if errores:
        with st.expander(f"Errores de la última corrida ({len(errores)})"):
            for e in errores[:20]:
                st.markdown(f"- {_seguro(e)}")
    if solo_ver:
        return

    n = st.session_state.get("hr_n", 0)
    with st.container(horizontal=True, key="hr_interruptores"):
        st.toggle("Pausar todas las reglas", value=aj["pausadas"], key="hr_pausar",
                  on_change=lambda: _guardar(pausadas=st.session_state["hr_pausar"]))
        st.toggle("Modo simulación", value=aj["simulacion"], key=f"hr_sim_{n}", on_change=_cambiar_simulacion,
                  args=(f"hr_sim_{n}",),
                  help="Corre todo y muestra qué habría hecho, sin tocar Facebook.")
        opciones = sorted({0, 7, d})
        st.selectbox("Horario", opciones, index=opciones.index(d), key="hr_desde_hora", width=250,
                     label_visibility="collapsed",
                     format_func=lambda x: f"Desde las {x}:00 AM" if x else "Corrido, las 24 horas",
                     on_change=lambda: _guardar(desde_hora=st.session_state["hr_desde_hora"]))
    if d:
        st.caption(f"Entre las 12:00 AM y las {d}:00 AM las reglas descansan: no apagan, no encienden, no "
                   "suben ni avisan.")
    if st.session_state.pop("hr_confirmar", False):
        _confirmar_real()
    if aj["simulacion"]:
        st.info("**Modo simulación:** las reglas deciden y te avisan, pero no tocan Facebook.")
    elif h.corre(aj):
        st.warning("**Modo real:** las reglas apagan, encienden, suben y duplican solas en Facebook.")
    _donde(aj)


def _cambiar_simulacion(clave) -> None:
    if st.session_state[clave]:
        _guardar(simulacion=True)
    else:                                      # vuelve a quedar encendida hasta que se confirme
        st.session_state["hr_confirmar"] = True
        st.session_state["hr_n"] = st.session_state.get("hr_n", 0) + 1


@st.dialog("Pasar a modo real")
def _confirmar_real():
    aj = h.ajustes()
    if not (aj["cuentas"] and aj["productos"]):
        st.warning("Primero elige las cuentas y los productos.")
        return
    copias, base, tope = int(aj["copias"]), float(aj["presupuesto_copia"]), float(aj["tope"])
    st.markdown(
        f"Desde la próxima corrida, las reglas van a **apagar, encender, subir presupuestos y crear "
        f"copias encendidas** en {_cuantos(aj['cuentas'], 'cuenta')} y {_cuantos(aj['productos'], 'producto')}.\n\n"
        f"- **No hay tope de gasto diario.** Un solo conjunto que escale puede llegar a "
        f"{h.usd(tope + copias * base)} al día con sus {copias} copias; si esas copias también venden, a "
        f"{h.usd(tope + copias * tope + copias * copias * base)}.\n"
        "- Las reglas anteriores («Apagar automáticamente» y «Crecer») se apagan.")
    c = st.columns(2)
    if c[0].button("Seguir en simulación", use_container_width=True):
        st.rerun()
    if c[1].button("Pasar a modo real", type="primary", use_container_width=True, key="hr_real_si"):
        if _guardar(simulacion=False):
            st.session_state["hr_n"] = st.session_state.get("hr_n", 0) + 1
            st.rerun()


def _donde(aj) -> None:
    cuentas = {str(a["cuenta_id"]): a.get("cuenta_nombre") or str(a["cuenta_id"])
               for a in db.obtener_anuncios() if a.get("cuenta_id")}
    productos = flujochat_source.productos()
    c = st.columns(2)
    opciones = sorted({*cuentas, *aj["cuentas"]}, key=lambda x: cuentas.get(x, x).lower())
    c[0].multiselect("Cuentas publicitarias", opciones, default=aj["cuentas"], key="hr_cuentas",
                     format_func=lambda x: cuentas.get(x, f"Sin acceso …{x[-4:]}"), placeholder="Elige las cuentas",
                     on_change=lambda: _guardar(cuentas=st.session_state["hr_cuentas"]))
    c[1].multiselect("Productos", sorted({*(productos or []), *aj["productos"]}), default=aj["productos"],
                     key="hr_productos", placeholder="Elige los productos",
                     on_change=lambda: _guardar(productos=st.session_state["hr_productos"]))
    if productos is None:
        st.warning("FlujoChat no entregó la lista de productos. Recarga la página en un momento.")
    else:
        ya_no = [p for p in aj["productos"] if p not in productos]
        if ya_no:
            st.warning(f"Ya no hay un producto con número que se llame así: {_seguro(', '.join(ya_no))}. Si le "
                       "cambiaste el nombre, quítalo y elige el nuevo.")
    if not aj["pausadas"] and not (aj["cuentas"] and aj["productos"]):
        st.info("Elige al menos una cuenta y un producto. La primera corrida es en la siguiente hora en punto.")


# ---- una tarjeta por regla ----
def _numero(donde, aj, clave, texto, paso=0.1, ayuda=None):
    return donde.number_input(texto, min_value=0.01, max_value=100000.0, value=float(aj[clave]), step=paso,
                              format="%.2f", key=f"hr_{clave}", help=ayuda)


def tarjetas() -> None:
    aj, hoy = h.ajustes(), db.ahora().date().isoformat()
    veces = {r: 0 for r in h.REGLAS}
    for a in h.acciones(hoy, hoy, aj["simulacion"]):
        if a["estado"] == "ok" and a["regla"] in veces:
            veces[a["regla"]] += 1
    n = h._n
    textos = {
        "1": f"Cuando un conjunto ya gastó {n(aj['margen'])} USD hoy, se apaga si cada conversación cuesta "
             f"{n(aj['costo'])} USD o más, no vendió ayer y hoy no ha vendido o su ROAS es de "
             f"{n(aj['roas_vivir'], 1)} o menos.",
        "2": "Si un conjunto que apagó una regla hoy recibe una venta, se vuelve a encender. Una vez al día por "
             "conjunto, a cualquier hora. Nunca enciende uno que apagaste tú.",
        "3": f"Si hoy no ha vendido, se apaga al pasar de {n(aj['sin_venta'])} USD. Si vendió ayer, al pasar "
             f"de {n(aj['sin_venta_ayer'])} USD.",
        "4": f"Antes de las 12:00, si ya vendió hoy y su ROAS pasa de {n(aj['roas_escalar'], 1)}, sube un escalón "
             f"de presupuesto. La primera vez del día también crea {aj['copias']} copias encendidas de "
             f"{n(aj['presupuesto_copia'], 0)} USD, con el mismo número de WhatsApp.",
        "4B": f"Dos corridas después de subir, si gastó {n(aj['freno'])} USD o más desde la subida y no vendió, "
              "vuelve al presupuesto que tenía. No sube otra vez hasta que venda de nuevo.",
    }

    def tarjeta(r):
        with st.container(border=True, key=f"hr_t_{r}"):
            st.toggle(f"**Regla {r} · {h.NOMBRES[r]}**", value=aj["encendidas"][r], key=f"hr_on_{r}",
                      on_change=lambda: _guardar(encendidas={
                          **h.ajustes()["encendidas"], r: st.session_state[f"hr_on_{r}"]}))
            actuo = (f"Hoy actuó {veces[r]} {'vez' if veces[r] == 1 else 'veces'}"
                     + (" (simulación)" if aj["simulacion"] else ""))
            st.markdown(f'<div class="rg-fr">{textos[r]}</div><div class="rg-s">{actuo}</div>',
                        unsafe_allow_html=True)
            if r == "2":
                return
            with st.form(f"hr_f_{r}", border=False):
                if r == "1":
                    c = st.columns(3, vertical_alignment="bottom")
                    v = {"margen": _numero(c[0], aj, "margen", "Margen (USD)"),
                         "costo": _numero(c[1], aj, "costo", "Costo por conversación (USD)", 0.05),
                         "roas_vivir": _numero(c[2], aj, "roas_vivir", "ROAS mínimo")}
                elif r == "3":
                    c = st.columns(2, vertical_alignment="bottom")
                    v = {"sin_venta": _numero(c[0], aj, "sin_venta", "Si no vendió ayer (USD)"),
                         "sin_venta_ayer": _numero(c[1], aj, "sin_venta_ayer", "Si vendió ayer (USD)")}
                elif r == "4":
                    c = st.columns(3, vertical_alignment="bottom")
                    esc = c[0].text_input("Escalones (USD al día)", ", ".join(f"{x:g}" for x in aj["escalones"]),
                                          key="hr_escalones")
                    tope = c[1].number_input("Tope de escalón (USD)", 1.0, 100000.0, float(aj["tope"]), 5.0,
                                             format="%.0f", key="hr_tope", help="Debe ser uno de los escalones.")
                    v = {"tope": tope, "roas_escalar": _numero(c[2], aj, "roas_escalar", "ROAS mínimo")}
                    c = st.columns(3, vertical_alignment="bottom")
                    v["copias"] = int(c[0].number_input("Cantidad de copias", 0, 10, int(aj["copias"]),
                                                        key="hr_copias"))
                    v["presupuesto_copia"] = _numero(c[1], aj, "presupuesto_copia", "Cada copia (USD al día)", 1.0)
                else:
                    v = {"freno": _numero(st.columns(3)[0], aj, "freno", "Gasto desde la subida (USD)")}
                if st.form_submit_button("Guardar"):
                    try:
                        if r == "4":
                            v["escalones"] = [float(x) for x in esc.replace(";", ",").split(",") if x.strip()]
                    except ValueError:
                        v["escalones"] = []
                    if _guardar(**v):
                        st.toast("Guardado. Aplica desde la próxima corrida.")
                        st.rerun()
    for r in ("1", "2", "3", "4", "4B"):
        tarjeta(r)
    with st.container(border=True, key="hr_t_oro"):
        st.markdown("**Regla de oro · Horario**")
        st.markdown('<div class="rg-fr">Desde las 12:00 PM (hora Bogotá) nunca se sube un presupuesto ni se '
                    'crean copias.</div><div class="rg-s">Siempre encendida: no se puede apagar.</div>', unsafe_allow_html=True)
    with st.container(border=True, key="hr_t_alerta"), st.form("hr_f_alerta", border=False):
        st.markdown("**Aviso de gasto total**")
        st.caption("Si el gasto de hoy de todas las cuentas conectadas pasa de este valor, te llega un aviso por "
                   "Telegram. Se repite cada 100 USD más.")
        alerta = _numero(st.columns(3)[0], aj, "alerta", "Avisar al pasar de (USD)", 50.0)
        if st.form_submit_button("Guardar") and _guardar(alerta=alerta):
            st.toast("Guardado.")


# ---- conjuntos: excluir de reglas ----
def conjuntos() -> None:
    ult, protegidos = h.ultima_corrida(), reglas.no_tocar()
    aj = h.ajustes()
    motivos = {x["id"]: x["motivo"] for x in
               (json.loads((ult or {}).get("resumen") or "{}").get("sin_revisar") or []) if x.get("id")}
    vistos = {}
    for a in db.obtener_anuncios():
        c = str(a.get("adset_id") or "")
        if not c or not (reglas.es_activo(a) or c in protegidos):
            continue
        numero = a.get("whatsapp") or ""
        producto = flujochat_source.producto_de_numero(numero) if numero not in ("", "no") else ""
        f = vistos.setdefault(c, {
            "id": c, "Excluir": c in protegidos, "Conjunto": a.get("adset_nombre") or a.get("nombre") or c,
            "Producto": producto or "—", "WhatsApp": fb.solo_digitos(numero)[-4:] or "—",
            "Número según": {"conjunto": "Facebook", "anuncio": "el anuncio", "chats": "los chats",
                             "pagina": "la página", "pedido": "lo que se pidió"}.get(
                                 a.get("wa_fuente") or ("conjunto" if numero else ""), "—"),
            "Cuenta": a.get("cuenta_nombre") or "", "_cuenta": str(a.get("cuenta_id") or ""),
            "Encendido": False})
        f["Encendido"] = f["Encendido"] or bool(reglas.es_activo(a))
    for f in vistos.values():
        f["¿Se revisa?"] = (
            "No: excluido" if f["Excluir"] else "No: está apagado" if not f["Encendido"] else
            "No: su cuenta no está elegida" if f["_cuenta"] not in aj["cuentas"] else
            f"No: {motivos[f['id']][0].lower()}{motivos[f['id']][1:]}" if f["id"] in motivos else
            "No: su producto no está elegido" if f["Producto"] not in aj["productos"] else "Sí")
    if not vistos:
        st.info("No hay conjuntos encendidos.")
        return
    st.caption("Marca **Excluir** en los conjuntos que ninguna regla debe tocar. Se guarda al marcar.")
    busca = st.text_input("Buscar", key="hr_busca", placeholder="Nombre, producto, cuenta o número",
                          label_visibility="collapsed").strip().lower()
    filas = sorted((f for f in vistos.values() if not busca or busca in " ".join(
        str(f[k]) for k in ("Conjunto", "Producto", "Cuenta", "WhatsApp")).lower()),
        key=lambda f: (f["Producto"], f["Conjunto"].lower()))
    if not filas:
        st.caption("Ningún conjunto coincide con la búsqueda.")
        return
    columnas = ["Excluir", "Conjunto", "Producto", "WhatsApp", "Número según", "¿Se revisa?", "Cuenta"]
    editada = st.data_editor(pd.DataFrame(filas)[columnas], hide_index=True, use_container_width=True,
                             disabled=columnas[1:], key=f"hr_ed_{busca}_{len(protegidos)}")
    cambios = {f["id"]: bool(x) for f, x in zip(filas, editada["Excluir"]) if bool(x) != f["Excluir"]}
    if cambios:
        reglas.guardar_no_tocar(sorted({c for c in protegidos if cambios.get(c, True)}
                                       | {c for c, x in cambios.items() if x}))
        st.rerun()


# ---- historial ----
def filas_historial(desde: str, hasta: str) -> list:
    """Cada acción y cada copia, de la más nueva a la más vieja."""
    acc = h.acciones(desde, hasta)
    por_origen, filas = {}, []
    for a in acc:
        if a["accion"] == "subir":
            por_origen.setdefault((a["dia"], a["adset_id"], a["simulacion"]), a)
        que = QUE[a["accion"]]
        if a["accion"] in ("subir", "bajar"):
            que += f" de {h._n(a['antes'], 0)} a {h._n(a['despues'], 0)} USD"
        filas.append(_fila(a, a["hora"], a["regla"], que, a["nombre"], {
            "ok": "Simulado" if a["simulacion"] else "OK", "haciendo": "Se cortó a la mitad"}.get(
            a["estado"], f"Error: {a['detalle']}"), a["motivo"]))
    for c in db.filas("SELECT * FROM hr_copias WHERE dia >= ? AND dia <= ? ORDER BY id", [desde, hasta]):
        a = por_origen.get((c["dia"], c["origen"], c["simulacion"]))
        if a:
            filas.append(_fila(a, c["hora"], "4", "Copia", c["nombre"],
                               "Simulado" if c["simulacion"] and c["estado"] == "lista" else _COPIA[c["estado"]]
                               + (f". {c['detalle']}" if c["detalle"] else ""), f"Copia de {a['nombre']}"))
    return sorted(filas, key=lambda f: f["_hora"], reverse=True)


def _fila(a, hora, regla, que, nombre, resultado, motivo) -> dict:
    cuando = db.a_fecha(hora)
    r = lambda v, d=2: None if v is None else round(float(v), d)
    return {"_hora": hora, "Día": f"{cuando:%d/%m/%Y}", "Hora": h.hora_txt(cuando),
            "Regla": f"{regla} · {h.NOMBRES[regla]}" if regla else "Tú", "Qué hizo": que, "Conjunto": nombre,
            "Resultado": resultado, "Producto": a["producto"], "WhatsApp": a["numero"], "Cuenta": a["cuenta"],
            "Gasto": r(a["gasto"]), "Conversaciones (Meta)": r(a["conv"], 0), "Costo por conversación": r(h.costo_conv(a)),
            "Ventas": a["ventas"], "Ingresos": r(a["ingresos"]), "ROAS": r(h.roas(a)), "Motivo": motivo}


def historial(producto=None) -> None:
    hoy = db.ahora().date()
    c = st.columns([1.2, 1, 1])
    dias = c[0].date_input("Día", (hoy, hoy), max_value=hoy, format="DD/MM/YYYY", key="hr_dias",
                           help="Toca dos fechas para ver varios días.")
    dias = dias if isinstance(dias, (tuple, list)) else (dias, dias)
    if not dias:
        return
    filas = filas_historial(dias[0].isoformat(), dias[-1].isoformat())
    regla = c[1].selectbox("Regla", ["Todas", *(f"{r} · {h.NOMBRES[r]}" for r in h.REGLAS)], key="hr_f_regla")
    if producto:
        filas = [f for f in filas if f["Producto"] == producto]
    else:
        nombres = sorted({f["Producto"] for f in filas if f["Producto"]})
        cual = c[2].selectbox("Producto", ["Todos", *nombres], key="hr_f_producto")
        filas = [f for f in filas if cual in ("Todos", f["Producto"])]
    filas = [f for f in filas if regla in ("Todas", f["Regla"])]
    if not filas:
        st.info("Las reglas no hicieron nada en esos días con esos filtros.")
    else:
        df = pd.DataFrame(filas).drop(columns="_hora")
        dinero = {k: st.column_config.NumberColumn(format="%.2f") for k in
                  ("Gasto", "Costo por conversación", "Ingresos", "ROAS")}
        st.dataframe(df, hide_index=True, use_container_width=True, column_config=dinero)
        st.download_button("Descargar CSV", df.to_csv(index=False).encode("utf-8-sig"),
                           f"reglas_{dias[0]:%Y-%m-%d}_{dias[-1]:%Y-%m-%d}.csv", "text/csv",
                           icon=":material/download:", key="hr_csv")
    corridas = db.filas("SELECT * FROM hr_corridas WHERE hora >= ? AND hora <= ? ORDER BY hora DESC",
                        [f"{dias[0]}T00:00:00", f"{dias[-1]}T23:59:59"])
    if corridas and not producto:
        with st.expander(f"Corridas ({len(corridas)})"):
            st.dataframe(pd.DataFrame([{
                "Día": f"{db.a_fecha(x['hora']):%d/%m}", "Corrida": h.hora_txt(db.a_fecha(x["hora"])),
                "Resultado": _ESTADO[x["estado"]] + (" (tarde)" if x["tarde"] else ""),
                "Modo": "" if x["simulacion"] is None else "Simulación" if x["simulacion"] else "Real",
                "Errores": " · ".join(json.loads(x["resumen"] or "{}").get("errores") or [])}
                for x in corridas]), hide_index=True, use_container_width=True)
