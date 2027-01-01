"""
vista_automaticas.py
Reglas → Automáticas: las reglas por conjunto de anuncios (automaticas.py), sus grupos de cuentas, la
simulación de cada una y lo que habrían hecho.
"""
import html as _html
import json
from datetime import timedelta

import pandas as pd
import streamlit as st

import automaticas as au
import db

TIPOS = (("pause", "Apagar"), ("decrease_budget_pct", "Bajar presupuesto"),
         ("set_budget", "Dejar un presupuesto fijo"), ("activate", "Encender"),
         ("increase_budget_pct", "Subir presupuesto"), ("duplicate", "Duplicar"))
QUE = {"apagar": "Apagar", "bajar": "Bajar", "encender": "Encender", "subir": "Subir", "duplicar": "Duplicar"}
MONEDAS = ("USD", "COP", "MXN")


def _seguro(txt) -> str:
    """Sin "$" ni formato: Streamlit convierte dos "$" en una fórmula."""
    t = str(txt)
    for c in "\\`*_[]$~<>#:":
        t = t.replace(c, "\\" + c)
    return t


def _cuantas(n, uno, varios) -> str:
    return f"{n} {uno if n == 1 else varios}"


def pagina() -> None:
    _estado()
    vista = st.segmented_control("Parte", ["Reglas", "Cuentas y topes", "Historial"], default="Reglas",
                                 key="au_vista", label_visibility="collapsed") or "Reglas"
    if vista == "Reglas":
        _reglas()
    elif vista == "Cuentas y topes":
        _grupos()
        _topes()
    else:
        _historial()


# ---- arriba ----
def _estado() -> None:
    lista, ult, ahora = au.lista_reglas(), au.ultima_corrida(), db.ahora()
    prendidas = sum(r["activa"] for r in lista)
    partes = [f"{prendidas} de {_cuantas(len(lista), 'regla encendida', 'reglas encendidas')}",
              f"Revisión cada {au.CADA_MIN} minutos"]
    if ult:
        cuando = db.a_fecha(ult["turno"])
        partes.append(f"Última: {'' if cuando.date() == ahora.date() else f'{cuando:%d/%m} '}{cuando:%H:%M}")
    st.markdown('<div class="estado-linea">' + "".join(f"<span>{x}</span>" for x in partes) + "</div>",
                unsafe_allow_html=True)
    st.info("**Solo simulación.** Estas reglas anotan lo que harían, pero no cambian nada en Facebook.")
    if not ult or not prendidas:
        return
    res = json.loads(ult["resumen"] or "{}")
    for a in res.get("avisos") or []:
        st.warning(_seguro(a) + ".")
    sin = res.get("sin_revisar") or {}
    if sin:
        with st.expander(f"Conjuntos que no se revisaron: {sum(sin.values())}"):
            for motivo, n in sorted(sin.items(), key=lambda x: -x[1]):
                st.markdown(f"- {_seguro(motivo)}: {n}")


# ---- las reglas ----
def _reglas() -> None:
    lista, grupos = au.lista_reglas(), {g["id"]: g for g in (au.grupo(au.TODAS), *au.grupos())}
    with st.container(horizontal=True, gap="small"):
        if st.button("Nueva regla", icon=":material/add:", key="au_nueva"):
            _abrir(au.nueva())
        if st.button("Importar archivo", icon=":material/upload_file:", key="au_importar",
                     type="secondary" if lista else "primary"):
            _dialogo_importar()
    if not lista:
        st.caption("Aún no hay reglas. Importa tu archivo JSON o crea una. Todas quedan apagadas.")
        return
    monedas = sorted({r["moneda"] for r in lista})
    c = st.columns([2, 1], vertical_alignment="bottom")
    busca = c[0].text_input("Buscar", key="au_busca", placeholder="Buscar una regla",
                            label_visibility="collapsed").strip().lower()
    cual = "Todas"
    if len(monedas) > 1:
        cual = c[1].segmented_control("Moneda", ["Todas", *monedas], default="Todas", key="au_moneda",
                                      label_visibility="collapsed") or "Todas"
    hoy = db.ahora().date().isoformat()
    veces = {}
    for a in au.acciones(hoy, hoy):
        veces.setdefault(a["regla_id"], {"simulada": 0, "frenada": 0})[a["estado"]] += 1
    ven = [r for r in lista if busca in r["nombre"].lower() and cual in ("Todas", r["moneda"])]
    if not ven:
        st.caption("Ninguna regla coincide.")
    for tipo, titulo in TIPOS:
        suyas = [r for r in ven if r["accion"] == tipo]
        if not suyas:
            continue
        prendidas = sum(r["activa"] for r in suyas)
        with st.expander(f"{titulo} · {len(suyas)}" + (f" ({_cuantas(prendidas, 'encendida', 'encendidas')})"
                                                       if prendidas else ""), expanded=bool(busca)):
            for r in suyas:
                _tarjeta(r, grupos.get(r["grupo"]), veces.get(r["id"]))


def _prender(ident) -> None:
    au.activar(ident, st.session_state[f"au_on_{ident}"])


def _tarjeta(r, g, hoy) -> None:
    i = r["id"]
    with st.container(border=True, key=f"hr_t_au_{i}"):
        st.toggle(f"**{_seguro(r['nombre'])}**", value=r["activa"], key=f"au_on_{i}", on_change=_prender, args=(i,))
        linea = [g["nombre"] if g else "Sin grupo de cuentas", au.frase_horario(r)]
        if hoy:
            linea.append("Hoy: " + " y ".join(x for x in (
                f"haría {hoy['simulada']}" if hoy["simulada"] else "",
                f"{_cuantas(hoy['frenada'], 'frenada', 'frenadas')}" if hoy["frenada"] else "") if x))
        st.markdown(f'<div class="rg-fr">{_html.escape(au.frase(r))}</div>'
                    f'<div class="rg-s">{_html.escape(". ".join(linea))}.</div>', unsafe_allow_html=True)
        if r["activa"] and not (g and g["cuentas"]):
            st.warning("No revisa nada: su grupo no tiene cuentas. Elígelas en **Cuentas y topes**.")
        with st.container(horizontal=True, gap="small"):
            if st.button("Probar", icon=":material/science:", key=f"au_pr_{i}"):
                _dialogo_probar(r)
            if st.button("Editar", icon=":material/edit:", key=f"au_ed_{i}"):
                _abrir(r)
            if st.button("Borrar", icon=":material/delete:", key=f"au_bo_{i}"):
                _dialogo_borrar(r)


@st.dialog("Importar reglas", width="medium")
def _dialogo_importar():
    st.markdown("Elige el archivo JSON que exportaste de tu otra plataforma. Las reglas quedan **apagadas** y "
                "actúan sobre conjuntos de anuncios.")
    archivo = st.file_uploader("Archivo de reglas", type=["json"], key="au_archivo")
    if not archivo:
        return
    sugerida = 1 if "cop" in archivo.name.lower() or "peso" in archivo.name.lower() else 0
    moneda = st.radio("¿En qué moneda están sus valores?", MONEDAS, index=sugerida, horizontal=True,
                      key=f"au_mon_{archivo.name}")
    st.caption(f"Se les pone [{moneda}] al final del nombre. Revisan todas tus cuentas: lo que esté en otra moneda se "
               f"convierte a {moneda}.")
    if st.button("Importar", type="primary", key="au_imp_si", width="stretch"):
        try:
            res = au.importar(archivo.getvalue(), moneda)
        except ValueError as e:
            st.error(str(e))
            return
        st.success(f"{_cuantas(res['nuevas'], 'regla cargada', 'reglas cargadas')}, todas apagadas."
                   + (f" {res['ya']} ya estaban." if res["ya"] else ""))
        for m in res["malas"]:
            st.warning(_seguro(m))
        st.markdown("Revisan **todas tus cuentas**. Si quieres que una mire solo algunas, edítala.")
        if st.button("Listo", key="au_imp_fin"):
            st.rerun()


@st.dialog("Borrar regla")
def _dialogo_borrar(r):
    st.markdown(f"¿Borrar **{_seguro(r['nombre'])}**? Lo que ya anotó en el historial se conserva.")
    if st.button("Sí, borrar", type="primary", key="au_borrar_si", width="stretch"):
        au.borrar(r["id"])
        st.rerun()


# ---- probar ----
def _resumen_valores(valores, moneda) -> str:
    return " · ".join(f"{au.DATOS[k][0]}: {au.cantidad(k, v, moneda)}" for k, v in valores.items())


@st.dialog("Probar la regla", width="large")
def _dialogo_probar(r):
    st.markdown(f"**{_seguro(r['nombre'])}**")
    st.caption(_seguro(au.frase(r)))
    with st.spinner("Leyendo el gasto de hoy y las ventas…"):
        p = au.probar(r)
    if p["sin_cuentas"]:
        st.warning("Su grupo no tiene cuentas. Elígelas en **Cuentas y topes**.")
        return
    for a in p["avisos"]:
        st.warning(_seguro(a) + ".")
    ya = [x for x in p["cumplen"] if not x["efecto"]["freno"]]
    estado = "apagados con gasto hoy" if r["accion"] == "activate" else "encendidos"
    st.markdown(f"Con los datos de ahora, actuaría en **{len(ya)} de {p['total']}** conjuntos {estado}."
                + (f" Los topes frenarían otros {len(p['cumplen']) - len(ya)}." if len(p["cumplen"]) > len(ya) else ""))
    if not p["en_horario"]:
        st.caption(f"Ahora está fuera de su horario ({r['desde']} a {r['hasta']}): encendida, no actuaría todavía.")
    for x in p["cumplen"]:
        c, e = x["c"], x["efecto"]
        st.markdown(f'<div class="rg-fr"><b>{_html.escape(c["nombre"])}</b>: {_html.escape(e["que"])}'
                    + (f'. <b>Frenada:</b> {_html.escape(e["freno"])}' if e["freno"] else "")
                    + f'</div><div class="rg-s">{_html.escape(_resumen_valores(x["valores"], r["moneda"]))}</div>',
                    unsafe_allow_html=True)
    if p["cerca"]:
        with st.expander(f"Les faltó una sola condición: {len(p['cerca'])}", expanded=not p["cumplen"]):
            for x in p["cerca"][:20]:
                st.markdown(f"- {_seguro(x['c']['nombre'])}: pide {_seguro(x['falta'])} y tiene {_seguro(x['tiene'])}")
    if p["sin_revisar"]:
        with st.expander(f"No se revisaron: {len(p['sin_revisar'])}"):
            for x in p["sin_revisar"][:40]:
                st.markdown(f"- {_seguro(x['nombre'])}: {_seguro(x['motivo'])}")
    st.caption("Es una prueba: no cambió nada en Facebook ni quedó en el historial.")


# ---- crear y editar ----
def _abrir(r) -> None:
    st.session_state["au_n"] = st.session_state.get("au_n", 0) + 1     # los campos empiezan con ESTA regla
    _dialogo_regla(r, st.session_state["au_n"])


def _a_tabla(conds) -> pd.DataFrame:
    filas = [{"Dato": au.DATOS[x["dato"]][0], "Debe ser": au.OPERADORES[x["op"]], "Valor": float(x["valor"]),
              "O la anterior": j > 0} for c in conds for j, x in enumerate((c, *(c.get("o") or [])))]
    return pd.DataFrame(filas, columns=["Dato", "Debe ser", "Valor", "O la anterior"])


def _de_tabla(tabla) -> list:
    dato_de, op_de = {v[0]: k for k, v in au.DATOS.items()}, {v: k for k, v in au.OPERADORES.items()}
    conds = []
    for f in tabla.to_dict("records"):
        if not f.get("Dato") or pd.isna(f.get("Dato")):
            continue
        valor = f.get("Valor")
        x = {"dato": dato_de.get(f["Dato"]), "op": op_de.get(f.get("Debe ser")),
             "valor": None if valor is None or pd.isna(valor) else float(valor)}
        if f.get("O la anterior") is True and conds:
            conds[-1].setdefault("o", []).append(x)
        else:
            conds.append(x)
    return conds


@st.dialog("Regla", width="large")
def _dialogo_regla(r, n):
    d = {**r}
    d["nombre"] = st.text_input("Nombre", r["nombre"], key=f"au_f_nom_{n}", max_chars=120)
    grupos = {g["id"]: g["nombre"] for g in (au.grupo(au.TODAS), *au.grupos())}
    c = st.columns(3)
    d["moneda"] = c[0].selectbox("Moneda de los valores", MONEDAS, MONEDAS.index(r["moneda"]), key=f"au_f_mon_{n}",
                                 help="Lo de las cuentas en otra moneda se convierte a esta.")
    opciones = list(grupos)
    d["grupo"] = c[1].selectbox("Qué cuentas revisa", opciones, key=f"au_f_gru_{n}", placeholder="Elige uno",
                                index=opciones.index(r["grupo"]) if r["grupo"] in opciones else None,
                                format_func=lambda g: grupos[g])
    d["ventana"] = c[2].selectbox("Con los datos de", au.VENTANAS, au.VENTANAS.index(r["ventana"]),
                                  key=f"au_f_ven_{n}", format_func=lambda v: "Hoy" if v == 1 else f"{v} días, con hoy")

    st.markdown("**Cuando se cumpla todo esto**")
    tabla = st.data_editor(
        _a_tabla(r["condiciones"]), key=f"au_f_con_{n}", num_rows="dynamic", hide_index=True, width="stretch",
        column_config={
            "Dato": st.column_config.SelectboxColumn(options=[v[0] for v in au.DATOS.values()], required=True,
                                                     width="medium"),
            "Debe ser": st.column_config.SelectboxColumn(options=list(au.OPERADORES.values()), required=True),
            "Valor": st.column_config.NumberColumn(required=True),
            "O la anterior": st.column_config.CheckboxColumn(
                default=False, help="Marcada: basta con que se cumpla esta fila o la de arriba.")})
    d["condiciones"] = _de_tabla(tabla)

    acciones = list(au.ACCIONES)
    c = st.columns(3)
    a = d["accion"] = c[0].selectbox("Entonces", acciones, acciones.index(r["accion"]), key=f"au_f_acc_{n}",
                                     format_func=au.ACCIONES.get)
    if a not in ("pause", "activate"):
        d["valor"] = c[1].number_input(
            "Porcentaje" if a.endswith("_pct") else "Presupuesto de cada copia" if a == "duplicate"
            else "Presupuesto diario", 0.0, value=float(r["valor"] or 0), key=f"au_f_val_{n}")
    if a == "duplicate":
        d["copias"] = int(c[2].number_input("Cuántas copias", 1, au.MAX_COPIAS, int(r["copias"] or 1),
                                            key=f"au_f_cop_{n}"))
        d["quitar"] = [x.strip().upper() for x in st.text_input(
            "Países que se quitan", ", ".join(r["quitar"]), key=f"au_f_qui_{n}",
            placeholder="CR, PA, CL").split(",") if x.strip()]
    elif a not in ("pause", "activate"):
        d["min"] = c[2].number_input("Presupuesto mínimo", 0.0, value=float(r["min"] or 0), key=f"au_f_min_{n}",
                                     help="Nunca baja del mínimo de Facebook, aunque aquí pongas menos.") or None
        if a != "decrease_budget_pct":
            d["max"] = c[1].number_input("Presupuesto máximo", 0.0, value=float(r["max"] or 0),
                                         key=f"au_f_max_{n}", help="0: sin máximo propio.") or None

    c = st.columns(3)
    d["desde"] = c[0].text_input("Desde", r["desde"], key=f"au_f_des_{n}").strip()
    d["hasta"] = c[1].text_input("Hasta", r["hasta"], key=f"au_f_has_{n}").strip()
    d["cada"] = int(c[2].number_input("Espera por conjunto (min)", 1, 1440, int(r["cada"]), key=f"au_f_cad_{n}"))
    dias = [1, 2, 3, 4, 5, 6, 0]
    d["dias"] = st.multiselect("Días (hora de Bogotá)", dias, default=[x for x in dias if x in r["dias"]],
                               key=f"au_f_dia_{n}", format_func=lambda x: au.DIAS[x], placeholder="Elige los días")

    malos = au.problemas(d)
    if malos:
        st.warning(" ".join(malos))
    else:
        st.markdown(f'<div class="rg-vista"><b>{_html.escape(au.frase(d))}</b></div>', unsafe_allow_html=True)
    if st.button("Guardar", type="primary", key=f"au_f_ok_{n}", disabled=bool(malos), width="stretch",
                 help=None if r["id"] else "Queda apagada hasta que la enciendas."):
        au.guardar(d)
        st.rerun()


# ---- grupos y topes ----
def _grupos() -> None:
    st.subheader("Grupos de cuentas")
    st.caption("Las reglas revisan todas tus cuentas, en pesos o en dólares, y lo convierten todo a la moneda de la "
               "regla. Crea un grupo solo si quieres que alguna mire menos cuentas.")
    cuentas, lista = au.cuentas(), au.grupos()
    nombre = lambda c: (f"{cuentas[c]['nombre']} ({cuentas[c]['moneda'] or 'sin moneda'})" if c in cuentas
                        else f"Sin acceso …{c[-4:]}")
    usan = {}
    for r in au.lista_reglas():
        usan[r["grupo"]] = usan.get(r["grupo"], 0) + 1
    st.markdown(f"**Todas las cuentas** ({len(cuentas)}): "
                f"{_cuantas(usan.get(au.TODAS, 0), 'regla', 'reglas')}.")
    for g in lista:
        i = g["id"]
        with st.container(border=True, key=f"hr_t_gr_{i}"):
            def guardar(i=i):
                au.guardar_grupo(st.session_state[f"au_gn_{i}"] or "Grupo", st.session_state[f"au_gc_{i}"], i)
            st.text_input("Nombre", g["nombre"], key=f"au_gn_{i}", on_change=guardar, max_chars=60)
            opciones = sorted({*cuentas, *g["cuentas"]}, key=lambda c: nombre(c).lower())
            st.multiselect("Cuentas", opciones, default=g["cuentas"], key=f"au_gc_{i}", format_func=nombre,
                           placeholder="Elige las cuentas", on_change=guardar)
            suyas = usan.get(i, 0)
            st.caption(f"Lo usan {_cuantas(suyas, 'regla', 'reglas')}." if suyas else "Ninguna regla lo usa.")
            if not suyas and st.button("Borrar grupo", key=f"au_gb_{i}", icon=":material/delete:"):
                au.borrar_grupo(i)
                st.rerun()
    if st.button("Nuevo grupo", icon=":material/add:", key="au_g_nuevo"):
        au.guardar_grupo("Grupo nuevo", [])
        st.rerun()


def _topes() -> None:
    aj = au.topes()
    st.subheader("Topes generales")
    st.caption("Valen para todas estas reglas. Lo que pase de un tope no se hace: queda en el historial como "
               "«frenada».")
    c = st.columns(3)
    guardar = lambda k: au.guardar_topes(**{k: st.session_state[f"au_t_{k}"]})
    c[0].number_input("Por conjunto (US\\$ al día)", 1.0, 100000.0, float(aj["tope_conjunto"]), 5.0, format="%.0f",
                      key="au_t_tope_conjunto", on_change=guardar, args=("tope_conjunto",))
    c[1].number_input("Por campaña (US\\$ al día)", 1.0, 1000000.0, float(aj["tope_campana"]), 10.0, format="%.0f",
                      key="au_t_tope_campana", on_change=guardar, args=("tope_campana",))
    horas = list(range(6, 25))
    c[2].selectbox("No subir ni duplicar desde", horas, horas.index(int(aj["hora_limite"])), key="au_t_hora_limite",
                   format_func=lambda h: "Sin límite de hora" if h == 24 else f"{h}:00", on_change=guardar,
                   args=("hora_limite",))
    st.caption("Los conjuntos que marcaste como «Excluir» en la pestaña **Conjuntos** tampoco se tocan aquí.")


# ---- historial ----
def _historial() -> None:
    hoy = db.ahora().date()
    c = st.columns([1, 2], vertical_alignment="bottom")
    dia = c[0].date_input("Día", hoy, max_value=hoy, min_value=hoy - timedelta(days=90), key="au_h_dia",
                          format="DD/MM/YYYY")
    filtro = c[1].segmented_control("Resultado", ["Todo", "Haría", "Frenadas"], default="Todo", key="au_h_que") or "Todo"
    filas = au.acciones(dia.isoformat(), dia.isoformat())
    hace, frena = sum(a["estado"] == "simulada" for a in filas), sum(a["estado"] == "frenada" for a in filas)
    filas = [a for a in filas if filtro == "Todo" or (a["estado"] == "simulada") == (filtro == "Haría")]
    if not filas:
        st.caption("No hay acciones ese día." if not hace + frena else "Nada con ese filtro.")
        return
    st.markdown(f"Las reglas habrían hecho **{_cuantas(hace, 'cambio', 'cambios')}** y **{frena}** "
                f"{'quedó frenado' if frena == 1 else 'quedaron frenados'}.")
    st.dataframe(pd.DataFrame([{
        "Hora": a["ts"][11:16], "Conjunto": a["nombre"], "Qué haría": a["que"],
        "Resultado": "Simulado" if a["estado"] == "simulada" else f"Frenada: {a['detalle']}",
        "Regla": a["regla"], "Valores en ese momento": _resumen_valores(json.loads(a["valores"]), a["moneda"]),
        "Campaña": a["campana"], "Cuenta": a["cuenta"]} for a in filas]), hide_index=True, width="stretch",
        column_config={"Valores en ese momento": st.column_config.TextColumn(width="large")})
    st.caption("Cada día empieza con lo que de verdad hay en Facebook. Durante el día, cada regla parte de lo que "
               "las anteriores habrían dejado. El gasto sí es el real.")
