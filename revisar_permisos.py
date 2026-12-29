"""
revisar_permisos.py — a qué puede entrar cada clave de Meta guardada (v206)

Se corre a mano en la consola del servicio de anuncios:
    python revisar_permisos.py            todas las claves
    python revisar_permisos.py Diana      solo las que lleven ese nombre
    python revisar_permisos.py Diana --cuenta "CP #5"      solo esa cuenta publicitaria

Solo lee o pregunta con `validate_only`: no crea, no cambia, no prende ni apaga nada. Las claves nunca se
muestran. Los números de WhatsApp los da FlujoChat, que los lee con la clave de WhatsApp de cada canal: la
clave de anuncios no tiene `whatsapp_business_management` y no lo necesita.

El pixel sale siempre del PRODUCTO (su configuración en FlujoChat), nunca del número ni de la página. La
página de cada número sale de Conexiones; si ahí no hay lista, de FlujoChat (Ajustes → Meta).
"""
import sys, json, sqlite3, hmac, hashlib, re, time, urllib.request, urllib.error
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import quote, unquote
import config
import flujochat_source
import identidad
import parejas
import pixeles
V = 'https://graph.facebook.com/v27.0/'
class Quieto(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a): return None
RED = urllib.request.build_opener(Quieto)
# 1. Claves guardadas, sin repetir. La base se abre en solo lectura. Las claves nunca se imprimen.
db = sqlite3.connect('file:' + quote(config.DB_PATH) + '?mode=ro', uri=True)
perfiles, conocidos, REGLAS = {}, {}, {}
for i, alias, tok, sec, act in db.execute('select id, alias, token, app_secret, activo from conexiones'):
    if (tok or '').strip():
        x = perfiles.setdefault(tok.strip(), [(sec or config.APP_SECRET or '').strip(), []])
        x[1].append((alias or 'Conexión %s' % i) + ('' if act else ' (apagada)'))
        try: guardado = db.execute('select valor from config_kv where clave = ?', (parejas.CLAVE,)).fetchone()
        except sqlite3.Error: guardado = None
        regla = parejas.de_guardado(guardado and guardado[0], i)
        if regla: REGLAS[tok.strip()] = regla
try: conocidos = {a: (n, f) for a, n, f in db.execute('select adset_id, numero, fuente from wa_conjuntos') if n and n != 'no'}
except sqlite3.Error: pass
db.close()
if config.ACCESS_TOKEN: perfiles.setdefault(config.ACCESS_TOKEN.strip(), [(config.APP_SECRET or '').strip(), []])[1].append('del servidor')
ARGS, CUENTA = sys.argv[1:], ''
if '--cuenta' in ARGS:
    donde = ARGS.index('--cuenta')
    ARGS, CUENTA = ARGS[:donde], ' '.join(ARGS[donde + 1:]).strip().lower()
SOLO = ' '.join(ARGS).strip().lower()
if SOLO: perfiles = {t: x for t, x in perfiles.items() if any(SOLO in a.lower() for a in x[1])}
SECRETOS = [s for t, (s2, _) in perfiles.items() for s in (t, s2) if s]
def tapa(m):
    for s in SECRETOS: m = m.replace(s, '***')
    return re.sub(r'\bEA[A-Za-z0-9]{12,}', '***', m)
# 2. Meta: leer, o preguntar con validate_only. Cualquier otro envío se detiene aquí.
ALTO, ESPERA, ESPERA_LIMITE = [], 31, 150
LIMITE = ('[4]', '[4/', '[17]', '[17/', '[32]', '[80000', '[80003', '[80004')      # Meta pide bajar el ritmo
def pide(t, ruta, cuerpo=None):
    r = una_vez(t, ruta, cuerpo)
    for _ in range(2):
        if not str(r.get('mal')).startswith(LIMITE): break
        time.sleep(ESPERA_LIMITE)
        r = una_vez(t, ruta, cuerpo)
    return r
def una_vez(t, ruta, cuerpo):
    if ALTO: return {'mal': 'revisión detenida'}
    if cuerpo is not None and cuerpo.get('execution_options') != ['validate_only']: raise SystemExit('ENVÍO SIN validate_only: NO SE HIZO')
    tok, sec = t
    u = V + ruta
    if sec: u += ('&' if '?' in u else '?') + 'appsecret_proof=' + hmac.new(sec.encode(), tok.encode(), hashlib.sha256).hexdigest()
    q = urllib.request.Request(u, data=json.dumps(cuerpo).encode() if cuerpo else None,
        headers={'Authorization': 'Bearer ' + tok, 'Content-Type': 'application/json'})
    try:
        try: j = json.load(RED.open(q, timeout=40))
        except urllib.error.HTTPError as e: j = json.load(e)
    except Exception: return {'mal': 'Meta no respondió'}
    e = j.get('error') if isinstance(j, dict) else None
    if not e:
        if cuerpo and j.get('id'): ALTO.append('%s %s' % (ruta, j['id']))
        return j
    m = ': '.join(x for x in (e.get('error_user_title'), e.get('error_user_msg') or e.get('message')) if x)
    c = str(e.get('code')) + ('/%s' % e['error_subcode'] if e.get('error_subcode') else '')
    return {'mal': '[%s] %s (fbtrace_id %s)' % (c, tapa(m)[:900], e.get('fbtrace_id') or 'no vino')}
def valida(t, ruta, **c):
    r = pide(t, ruta, dict(c, execution_options=['validate_only']))
    if '[613' in str(r.get('mal')):      # Meta acepta un cambio cada 30 segundos
        time.sleep(ESPERA)
        r = pide(t, ruta, dict(c, execution_options=['validate_only']))
    return 'NO ' + r['mal'] if r.get('mal') else 'OJO: DEVOLVIÓ UN ID' if r.get('id') else 'SÍ'
def todo(t, ruta, tope=1000, lote=100):
    data, after = [], ''
    while True:
        r = pide(t, '%s&limit=%d%s' % (ruta, lote, after))
        if r.get('mal'): return data, r['mal']
        data += r.get('data') or []
        p = r.get('paging') or {}
        c = p.get('next') and (p.get('cursors') or {}).get('after')
        if not c or len(data) >= tope: return data, None
        after = '&after=' + quote(c, safe='')
num = lambda s: ''.join(ch for ch in str(s or '') if ch.isdigit())
fin4 = lambda s: '***' + num(s)[-4:]
fecha = lambda n: 'nunca' if not n else datetime.fromtimestamp(n, timezone.utc).strftime('%Y-%m-%d')
ESTADO = {1: 'activa', 2: 'deshabilitada', 3: 'pago pendiente', 7: 'en revisión de riesgo',
    8: 'pago por liquidar', 9: 'en periodo de gracia', 100: 'por cerrar', 101: 'cerrada'}
PIDE = 'ads_management ads_read business_management pages_show_list pages_read_engagement pages_manage_ads instagram_basic'.split()
BASE = 'fields=id,name,currency,account_status,disable_reason,min_daily_budget,business{id,name}'
PROMO = 'promoted_object{page_id,whatsapp_phone_number,whats_app_business_phone_number_id,pixel_id,custom_event_type}'
ENLACE = re.compile(r'(?:phone=|wa\.me/)[+\s]*(\d{8,15})')
def revisar(t, a, via, paginas, visto):
    out, act, regla = [], a['id'], REGLAS.get(t[0]) or {}
    di = lambda k, v: out.append('%s: %s' % (k, v))
    out.append('* %s | %s | %s | %s | %s (motivo %s) | vía %s' % (a.get('name'), act, (a.get('business') or {}).get('name') or 'sin portafolio',
        a.get('currency'), ESTADO.get(a.get('account_status'), a.get('account_status')), a.get('disable_reason') or 0, ' + '.join(dict.fromkeys(via))))
    x = pide(t, act + '?fields=user_tasks')
    di('tareas', x.get('mal') or ' '.join(x.get('user_tasks') or []) or 'ninguna')
    f = pide(t, act + '?fields=funding_source,funding_source_details')
    fd = (f.get('funding_source_details') or {}).get('id') or f.get('funding_source')
    di('pago', 'no se ve ' + f['mal'] if f.get('mal') else 'sí' if fd and str(fd) != '0' else 'NO TIENE')
    sets, m1 = todo(t, act + '/adsets?fields=id,name,campaign_id,status,effective_status,daily_budget,billing_event,optimization_goal,bid_strategy,'
        'bid_amount,attribution_spec,destination_type,targeting,' + PROMO, 200, 50)
    ads, m2 = todo(t, act + '/ads?fields=id,name,adset_id,effective_status,creative{' + identidad.CAMPOS + '}', 200, 50)
    camp, m3 = todo(t, act + '/campaigns?fields=id,objective,daily_budget,lifetime_budget,status,smart_promotion_type', 300)
    for q, m in (('conjuntos', m1), ('anuncios', m2), ('campañas', m3)):
        if m: di('no pude leer ' + q, m)
    sets = [s for s in sets if s.get('effective_status') not in ('DELETED', 'ARCHIVED')]
    vivo = lambda s: s.get('effective_status') == 'ACTIVE'
    sets.sort(key=lambda s: not vivo(s))
    ads.sort(key=lambda s: not vivo(s))
    di('tiene', '%d conjuntos (%d activos), %d anuncios revisados' % (len(sets), sum(map(vivo, sets)), len(ads)))
    promo = lambda s: s.get('promoted_object') or {}
    cr = lambda y: y.get('creative') or {}
    def pagina(y): return str((cr(y).get('object_story_spec') or {}).get('page_id') or str(cr(y).get('effective_object_story_id') or '').partition('_')[0])
    por_pag = {}
    for y in ads:
        if pagina(y) and cr(y).get('id'): por_pag.setdefault(pagina(y), []).append(y)
    for s in sets:
        if promo(s).get('page_id'): por_pag.setdefault(str(promo(s)['page_id']), [])
    def ver(i, campos='id,name'):
        if (i, campos) not in visto: visto[i, campos] = pide(t, '%s?fields=%s' % (i, campos))
        return visto[i, campos]
    def suya(i):
        """La identidad de Instagram de la página (id, motivo). Solo la lee: si no existe, se crea al duplicar."""
        if ('ig', i) not in visto:
            k = pide(t, i + '?fields=access_token').get('access_token')
            r = pide((k, t[1]) if k else t, i + '/page_backed_instagram_accounts?fields=id')
            visto['ig', i] = (str(((r.get('data') or [{}])[0]).get('id') or ''), r.get('mal'))
        return visto['ig', i]
    por_set, camp_de = {}, {s['id']: s.get('campaign_id') for s in sets}
    for y in ads: por_set.setdefault(y.get('adset_id'), []).append(y)
    def su_pixel(s):
        """El producto de la campaña, con su pixel, o el motivo. Lo dice FlujoChat por sus anuncios."""
        if PRODUCTOS is None: return None, SIN_PRODUCTOS
        suyos = [y['id'] for y in por_set.get(s['id'], [])]
        hermanos = [y['id'] for y in ads if camp_de.get(y.get('adset_id')) == s.get('campaign_id')]
        try: return pixeles.con_pixel(pixeles.producto_de(PRODUCTOS, suyos, hermanos)), ''
        except pixeles.SinPixel as e: return None, str(e)
    wa_pag = {}
    # Páginas: permiso y la prueba d) con un anuncio de cada una.
    d_ok = []
    for i, suyos in list(por_pag.items())[:12]:
        q = paginas.get(i)
        nombre = (q or ver(i)).get('name') or i
        per = ('puede anunciar' if 'ADVERTISE' in (q.get('tasks') or []) else 'SIN permiso de anunciar') if q else 'NO ASIGNADA'
        w = ver(i, 'whatsapp_number')
        wa_pag[i] = num(w.get('whatsapp_number'))
        r, (ident, mal_ig) = 'abajo, por pareja' if regla else 'sin anuncio para probar', suya(i)
        if suyos and not regla:
            y = suyos[0]
            r = valida(t, act + '/ads', name='Prueba sin crear', adset_id=y['adset_id'], creative=(ident and identidad.creativo(cr(y), ident)) or {'creative_id': cr(y)['id']}, status='PAUSED')
            d_ok.append(r == 'SÍ')
        act_n = sum(map(vivo, suyos))
        di('página', '%s (%s) | %s | %d anuncios activos | WhatsApp: %s | d) crear anuncio: %s | identidad de Instagram: %s' % (nombre, i, per, act_n,
            fin4(wa_pag[i]) if wa_pag[i] else 'no se lee' + (' ' + w['mal'][:60] if w.get('mal') else ''), r,
            'la de la página' if ident else 'NO se pudo leer ' + mal_ig if mal_ig else 'no existe; se crea sola al duplicar (d se probó con la original)'))
    # Pixeles e Instagram
    con, mp = todo(t, act + '/adspixels?fields=id,name')
    con = {str(p['id']): p.get('name') for p in con}
    for i in sorted({str(promo(s)['pixel_id']) for s in sets if promo(s).get('pixel_id')}):
        r = ver(i)
        di('pixel', '%s (%s) | %s | %s' % (r.get('name') or con.get(i) or i, i, 'NO se ve' if r.get('mal') else 'se ve',
            'conectado a la cuenta' if i in con else 'no se sabe ' + mp if mp else 'NO conectado a la cuenta'))
    for q in productos_de([p['numero'] for p in regla.get('parejas') or []]):
        di('pixel del producto', '%s | %s' % (q['nombre'], 'NO TIENE PIXEL. ' + pixeles.DONDE if not q['pixel'] else '%s | %s' % (q['pixel'],
            'conectado a la cuenta' if q['pixel'] in con else 'no se sabe ' + mp if mp else 'NO conectado a esta cuenta')))
    ig, faltas = {}, []
    for e in ('instagram_accounts', 'connected_instagram_accounts'):
        l, m = todo(t, '%s/%s?fields=id,username' % (act, e))
        if m: faltas.append(m)
        ig.update({str(z['id']): z.get('username') for z in l})
    usa = sorted({str(cr(y)['instagram_user_id']) for y in ads if cr(y).get('instagram_user_id')})
    for i in usa: di('instagram de los originales (las copias no lo usan)', '%s | %s' % (ig.get(i) or i, 'autorizado en la cuenta' if i in ig else 'no se sabe ' + faltas[0] if faltas else 'NO aparece en la cuenta'))
    if not usa: di('instagram', 'los anuncios no traen uno propio; en la cuenta: ' + (', '.join(str(z) for z in ig.values()) or (faltas[0] if faltas else 'ninguno')))
    # a) insights
    r = pide(t, act + '/insights?date_preset=today&fields=spend,impressions,actions')
    if r.get('mal'): di('a) métricas de hoy', 'NO ' + r['mal'])
    else:
        z = (r.get('data') or [{}])[0]
        cv = sum(int(float(k.get('value', 0))) for k in z.get('actions') or [] if k.get('action_type') == 'onsite_conversion.messaging_conversation_started_7d')
        di('a) métricas de hoy', 'SÍ gasto %s, impresiones %s, conversaciones %s' % (z.get('spend', 0), z.get('impressions', 0), cv))
    # b) campaña de ventas
    di('b) crear campaña', valida(t, act + '/campaigns', name='Prueba sin crear', objective='OUTCOME_SALES', status='PAUSED',
        special_ad_categories=[], buying_type='AUCTION', is_adset_budget_sharing_enabled=False))
    # h) número de cada conjunto. Primero lo que dice Meta; al final lo que ya sabe la plataforma.
    def numero(s):
        n = num(promo(s).get('whatsapp_phone_number'))
        if n: return n, 'conjunto'
        k = promo(s).get('whats_app_business_phone_number_id')
        if k:                            # solo vino el identificador: lo traduce FlujoChat
            n = POR_ID.get(str(k))
            return (n, 'conjunto + clave de WhatsApp') if n else ('', 'identificador que no está en FlujoChat')
        for y in por_set.get(s['id'], []):
            h = ENLACE.findall(unquote(json.dumps(cr(y))))
            if h: return h[0], 'anuncio'
        if s['id'] in conocidos: return num(conocidos[s['id']][0]), 'plataforma/' + str(conocidos[s['id']][1])
        n = wa_pag.get(str(promo(s).get('page_id') or ''))
        return (n, 'página') if n else ('', 'ninguna')
    wa = [s for s in sets if s.get('destination_type') == 'WHATSAPP' or promo(s).get('whatsapp_phone_number') or 'CONVERSATIONS' in str(s.get('optimization_goal')) or s['id'] in conocidos]
    mira = [s for s in wa if vivo(s)] or wa[:10]
    cuenta = {}
    for s in mira[:40]:
        n, de = numero(s)
        cuenta[de, fin4(n) if n else '-'] = cuenta.get((de, fin4(n) if n else '-'), 0) + 1
    di('h) número de WhatsApp', ('%d conjuntos %s: ' % (len(mira[:40]), 'activos' if any(map(vivo, mira)) else 'apagados')
        + ', '.join('%d por %s %s' % (c, k[0], k[1]) for k, c in cuenta.items())) if mira else 'sin conjuntos de WhatsApp')
    # c) conjunto a WhatsApp con compras en el pixel
    camps = {c['id']: c for c in camp}
    if regla: por_pareja(t, act, a, di, regla, sets, ads, camps, numero, suya, su_pixel)
    c_res = 'no verificable: '
    venta = [s for s in sets if (camps.get(s.get('campaign_id')) or {}).get('objective') == 'OUTCOME_SALES' and promo(s).get('page_id') and s.get('targeting')]
    base = sorted(venta, key=lambda s: (not numero(s)[0], s.get('destination_type') != 'WHATSAPP'))[:1]
    if regla: pass
    elif base:
        s, (n, de), (producto, sin) = base[0], numero(base[0]), su_pixel(base[0])
        n = n or wa_pag.get(str(promo(s)['page_id'])) or ''
        if not n: c_res += 'no se conoce ningún número para la página ' + str(promo(s)['page_id'])
        elif not producto: c_res += sin
        else:
            cp = camps[s['campaign_id']]
            cuerpo = {k: s[k] for k in ('targeting', 'attribution_spec', 'bid_strategy', 'bid_amount') if s.get(k)}
            if not (cp.get('daily_budget') or cp.get('lifetime_budget')): cuerpo['daily_budget'] = int(s.get('daily_budget') or a.get('min_daily_budget') or 500)
            else: cuerpo.pop('bid_strategy', None)
            c_res = valida(t, act + '/adsets', name='Prueba sin crear', campaign_id=s['campaign_id'], status='PAUSED', billing_event='IMPRESSIONS',
                optimization_goal='OFFSITE_CONVERSIONS', destination_type='WHATSAPP', promoted_object={'page_id': promo(s)['page_id'],
                'whatsapp_phone_number': n, 'pixel_id': producto['pixel'], 'custom_event_type': 'PURCHASE'}, **cuerpo)
            c_res += ' (página %s, número %s de %s, pixel de «%s»: %s)' % (promo(s)['page_id'], fin4(n), de, producto['nombre'], producto['pixel'])
    else: c_res += 'no hay un conjunto de ventas con página para tomar de modelo'
    if not regla: di('c) crear conjunto a WhatsApp', c_res)
    # f) y g): se envía el MISMO valor que ya tiene, y solo para validar.
    s = next((s for s in sets if int(s.get('daily_budget') or 0) > 0), None)
    k = next((c for c in camp if int(c.get('daily_budget') or 0) > 0 and c.get('status') in ('ACTIVE', 'PAUSED')), None)
    di('f) cambiar presupuesto', valida(t, s['id'], daily_budget=int(s['daily_budget'])) + ' (conjunto)' if s else
        valida(t, k['id'], daily_budget=int(k['daily_budget'])) + ' (campaña: el presupuesto está ahí)' if k else 'no verificable: ningún conjunto con presupuesto diario')
    for q, st in (('pausar', 'PAUSED'), ('activar', 'ACTIVE')):
        s = next((s for s in sets if s.get('status') == st), None)
        di('g) ' + q, valida(t, s['id'], status=st) if s else 'sin conjunto en ese estado para probar')
    return out
def completo(numero):
    """El número con código de país: el que conoce FlujoChat; si no, +57 para los celulares de Colombia."""
    n = next((num(x['numero']) for x in wa_fc or [] if parejas.mismo(x['numero'], numero)), num(numero))
    return '57' + n if len(n) == 10 and n[0] == '3' else n
def copia_de(s, cp, a, quita=()):
    cuerpo = {k: s[k] for k in ('targeting', 'attribution_spec', 'bid_strategy', 'bid_amount') if s.get(k) and k not in quita}
    if cp.get('daily_budget') or cp.get('lifetime_budget'): cuerpo.pop('bid_strategy', None)
    else: cuerpo['daily_budget'] = int(s.get('daily_budget') or a.get('min_daily_budget') or 500)
    return cuerpo
def productos_de(numeros):
    """Los productos de FlujoChat que atienden esos números. Un número puede tener varios."""
    return [p for p in PRODUCTOS or [] if any(parejas.mismo(x, n) for x in p['numeros'] for n in numeros)]
def por_pareja(t, act, a, di, regla, sets, ads, camps, numero, suya, su_pixel):
    """c, d y e con la página oficial de cada número. Todo con validate_only."""
    promo = lambda s: s.get('promoted_object') or {}
    ventas = [s for s in sets if (camps.get(s.get('campaign_id')) or {}).get('objective') == 'OUTCOME_SALES'
              and s.get('targeting')]
    for p in regla['parejas']:
        n, pag = completo(p['numero']), p['pagina_id']
        q = '%s → %s' % (fin4(n), p['pagina'] or pag)
        suyos = [s for s in sets if numero(s)[0] and parejas.mismo(numero(s)[0], n)]
        # c) el conjunto que crea FlujoChat: ventas a WhatsApp con el pixel de cada producto de ese número
        s = next((s for s in suyos if s in ventas), ventas[0] if ventas else None)
        mios = productos_de([n])
        if not s: di('c) crear conjunto | ' + q, 'no verificable: la cuenta no tiene un conjunto de ventas para tomar de modelo')
        elif not mios: di('c) crear conjunto | ' + q, 'no verificable: ' + (SIN_PRODUCTOS if PRODUCTOS is None else 'ningún producto de FlujoChat tiene ese número'))
        for x in mios if s else []: di('c) crear conjunto | %s | %s' % (q, x['nombre']), 'NO se puede: %s no tiene pixel. %s' % (x['nombre'], pixeles.DONDE) if not x['pixel'] else valida(t, act + '/adsets', name='Prueba sin crear', campaign_id=s['campaign_id'], status='PAUSED',
            billing_event='IMPRESSIONS', optimization_goal='OFFSITE_CONVERSIONS', destination_type='WHATSAPP',
            promoted_object={'page_id': pag, 'whatsapp_phone_number': n, 'pixel_id': x['pixel'], 'custom_event_type': 'PURCHASE'},
            **copia_de(s, camps[s['campaign_id']], a)) + ' (pixel %s)' % x['pixel'])
        # d) un anuncio en la página oficial, dentro de un conjunto que ya la use
        casa = [s['id'] for s in sets if str(promo(s).get('page_id') or '') == pag]
        ident, mal = suya(pag)
        y = next((y for y in sorted(ads, key=lambda y: identidad.pagina(y.get('creative') or {}) != pag)
                  if identidad.creativo(y.get('creative') or {}, ident or '0', pag)), None)
        if not casa: r = 'no verificable: ningún conjunto de la cuenta usa esa página todavía'
        elif not y: r = 'no verificable: la cuenta no tiene un anuncio que sirva de modelo'
        elif mal: r = 'NO se pudo leer la identidad de Instagram de la página: ' + mal
        else:
            c = y['creative']
            misma = identidad.pagina(c) == pag
            cre = identidad.creativo(c, ident, pag) if ident else {'creative_id': c['id']} if misma else None
            r = 'no verificable: la página aún no tiene identidad de Instagram; se crea sola al duplicar' if not cre else valida(
                t, act + '/ads', name='Prueba sin crear', adset_id=y['adset_id'] if misma and y['adset_id'] in casa else casa[0],
                creative=cre, status='PAUSED') + ('' if misma else ' (con el contenido de un anuncio de otra página)') + (
                '' if ident else ' (con la identidad original: la de la página se crea al duplicar)')
        di('d) crear anuncio | ' + q, r)
        # e) copiar un conjunto que ya manda a ese número, con sus propios ajustes
        s = next((s for s in suyos if s.get('targeting') and s.get('campaign_id') in camps), None)
        x, sin = su_pixel(s) if s and pixeles.usa_pixel(s) else (None, '')
        if not s: r = 'no verificable: ningún conjunto de la cuenta manda a ese número'
        elif sin: r = 'NO se puede: ' + sin
        else:
            po = {k: v for k, v in promo(s).items() if k == 'custom_event_type'}
            if x: po['pixel_id'] = x['pixel']
            fijo = dict(name='Prueba sin crear', campaign_id=s['campaign_id'], status='PAUSED', billing_event=s.get('billing_event') or 'IMPRESSIONS',
                destination_type=s.get('destination_type') or 'WHATSAPP', promoted_object={**po, 'page_id': pag, 'whatsapp_phone_number': n})
            if s.get('optimization_goal'): fijo['optimization_goal'] = s['optimization_goal']
            r = valida(t, act + '/adsets', **fijo, **copia_de(s, camps[s['campaign_id']], a))
            if '1885423' in r:           # igual que al duplicar: Meta ya no acepta ese intervalo en conjuntos nuevos
                r = valida(t, act + '/adsets', **fijo, **copia_de(s, camps[s['campaign_id']], a, ('attribution_spec',))) + ' (sin el intervalo de atribución viejo)'
            if x: r += ' (pixel de «%s»%s)' % (x['nombre'], '' if str(promo(s).get('pixel_id') or '') == x['pixel'] else '; el original usa otro')
            antes = str(promo(s).get('page_id') or '')
            r += '' if antes == pag else ' (el original usa otra página: %s)' % (parejas.nombre_de(regla, antes) if antes else 'no se lee')
        di('e) duplicar conjunto | ' + q, r)
def whatsapp_de_paginas(t, regla, paginas):
    print('  --- Página de cada número: qué WhatsApp tiene conectado cada página')
    for p in regla['parejas'] + [{**v, 'numero': ''} for v in regla['vetadas']]:
        i, partes = p['pagina_id'], []
        q = paginas.get(i)
        k = pide(t, i + '?fields=access_token').get('access_token')
        leido, mal = '', ''
        for campo in ('whatsapp_number', 'has_whatsapp_number', 'has_whatsapp_business_number'):
            r = pide((k, t[1]) if k else t, i + '?fields=' + campo)
            if r.get('mal'): partes.append('%s: NO %s' % (campo, r['mal']))
            elif campo == 'whatsapp_number':
                leido = num(r.get(campo))
                partes.append('principal: ' + (fin4(leido) if leido else 'Meta no lo dice'))
            else: partes.append('%s: %s' % ('tiene WhatsApp' if campo == 'has_whatsapp_number' else 'es de WhatsApp Business',
                {True: 'sí', False: 'NO'}.get(r.get(campo), 'Meta no lo dice')))
        va = 'no se usa' if not p['numero'] else 'debe ser %s: %s' % (fin4(p['numero']),
            'no se pudo comprobar' if not leido else 'COINCIDE' if parejas.mismo(leido, p['numero']) else 'el principal es OTRO (puede tener varios: manda la prueba c)')
        print('  %s (%s) | %s | %s | %s' % (p['pagina'] or i, i, 'NO ASIGNADA a la clave' if not q else 'puede anunciar'
            if 'ADVERTISE' in (q.get('tasks') or []) else 'SIN permiso de anunciar', ' | '.join(partes), va), flush=True)
print('\n' * 30)
# Los números, leídos por FlujoChat con la clave de WhatsApp de cada canal.
wa_fc = flujochat_source.numeros_conectados()
POR_ID = {x['id']: num(x['numero']) for x in wa_fc or [] if x['id']}
print('===== NÚMEROS DE WHATSAPP (con la clave de cada canal)')
if wa_fc is None: print('  FlujoChat no contestó: revisa que su API esté redesplegada')
elif wa_fc and not POR_ID: print('  FlujoChat contestó sin identificadores: falta redesplegar su API')
for x in wa_fc or []:
    print('  %s | id %s | %s | %s | %s' % (fin4(x['numero']), x['id'] or '-', x['nombre'] or '-', x['producto'],
        'NO se pudo leer: ' + x['error'] if x['error'] else x['estado'] or 'sin estado'))
# El pixel de cada producto, de su configuración en FlujoChat. Es la única fuente.
print('\n===== PIXEL DE CADA PRODUCTO (FlujoChat → producto → Ajustes → Links de entrega)')
SIN_PRODUCTOS = 'esta plataforma no está unida a FlujoChat, así que no se sabe el pixel del producto'
try: PRODUCTOS = pixeles.productos()
except pixeles.SinPixel as e: PRODUCTOS, SIN_PRODUCTOS = None, str(e)
if PRODUCTOS is None: print('  ' + SIN_PRODUCTOS)
for p in PRODUCTOS or []: print('  %s | %s | números: %s' % (p['nombre'], p['pixel'] or 'NO TIENE PIXEL', ', '.join(map(fin4, p['numeros'])) or 'ninguno'))
if not perfiles: print('NO HAY CLAVES GUARDADAS' + (' CON ESE NOMBRE' if SOLO else ''))
for n, (tok, (sec, nombres)) in enumerate(perfiles.items(), 1):
    t = (tok, sec)
    yo = pide(t, 'me?fields=id,name')
    print('\n===== PERFIL P%d | %s | %s' % (n, ', '.join(nombres), yo.get('mal') or yo.get('name')), flush=True)
    d = pide(t, 'debug_token?input_token=' + quote(tok, safe=''))
    g = d.get('data') or {}
    sc = set(g.get('scopes') or [])
    if d.get('mal'): print('  tipo: no se ve', d['mal'])
    else: print('  tipo: %s | app: %s | vigente: %s | vence: %s | acceso a datos hasta: %s' % (g.get('type'), g.get('application'),
        'sí' if g.get('is_valid') else 'NO', fecha(g.get('expires_at')), fecha(g.get('data_access_expires_at'))))
    if yo.get('mal'): continue
    per, mal = todo(t, 'me/permissions?fields=permission,status')
    sc |= {x['permission'] for x in per if x.get('status') == 'granted'}
    print('  permisos: ' + ' | '.join('%s=%s' % (k, 'sí' if k in sc else 'NO') for k in PIDE))
    for x in g.get('granular_scopes') or []:
        if x.get('target_ids') and x.get('scope') in PIDE: print('  %s solo para: %s' % (x['scope'], ' '.join(x['target_ids'])))
    vistas = {}
    def mete(lista, via):
        for a in lista: vistas.setdefault(a['id'], (a, []))[1].append(via)
    mias, mal = todo(t, 'me/adaccounts?' + BASE)
    if mal: print('  cuentas:', mal)
    mete(mias, 'directa')
    neg, mal = todo(t, 'me/businesses?fields=id,name')
    print('  portafolios:', mal or ', '.join(str(b.get('name')) for b in neg) or 'ninguno')
    for b in {b['id']: b for b in neg + [a.get('business') for a in mias] if b}.values():
        for r, via in (('owned_ad_accounts', 'dueño'), ('client_ad_accounts', 'cliente')):
            l, mal = todo(t, '%s/%s?%s' % (b['id'], r, BASE))
            if mal: print('  %s %s: %s' % (b.get('name'), via, mal))
            mete(l, via + ' ' + str(b.get('name')))
    pag, mal = todo(t, 'me/accounts?fields=id,name,tasks')
    paginas, visto = {str(x['id']): x for x in pag}, {}
    print('  páginas asignadas: ' + (mal or ', '.join('%s%s' % (x.get('name'), '' if 'ADVERTISE' in (x.get('tasks') or []) else ' (sin anunciar)') for x in pag) or 'ninguna'))
    if not REGLAS.get(tok) and PRODUCTOS is not None:        # las que se eligieron en FlujoChat, si esta clave ve la página
        suyas = [dict(p) for p in flujochat_source.pixeles_de_productos()['parejas'] if p['pagina_id'] in paginas]
        if suyas:
            REGLAS[tok] = {'parejas': suyas, 'vetadas': []}
            print('  parejas de número y página: las de FlujoChat (Ajustes → Meta)')
    if REGLAS.get(tok): whatsapp_de_paginas(t, REGLAS[tok], paginas)
    else: print('  sin parejas de número y página guardadas (Conexiones → Página de cada número): c y d se prueban con lo que ya hay')
    if CUENTA: vistas = {k: v for k, v in vistas.items() if CUENTA in (v[0].get('name') or '').lower() or CUENTA in k}
    print('  revisando %d cuentas...' % len(vistas), flush=True)
    def una(v):
        try: return revisar(t, v[0], v[1], paginas, visto)
        except Exception as e: return ['* %s | %s | falló la revisión: %s' % (v[0].get('name'), v[0]['id'], type(e).__name__)]
    with ThreadPoolExecutor(3) as ex:
        for o in ex.map(una, vistas.values()): print('\n' + tapa('\n   '.join(o)), flush=True)
if ALTO: print('\n>>>>> META DEVOLVIÓ UN ID AUNQUE SE PIDIÓ SOLO VALIDAR. AVÍSAME: ' + ', '.join(ALTO))
print('\n===== FIN: copia desde el primer PERFIL hasta aquí =====')
