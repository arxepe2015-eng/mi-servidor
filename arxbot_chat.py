# -*- coding: utf-8 -*-
"""
ArxBot: el chatbot de Arxechat (un chat más, pero con una IA al otro lado).

Se activa desde app.py con:  arxbot_chat.iniciar(socketio, get_db, sid_a_usuario, registrar_archivo, url_archivo, poner_reaccion)

- Cada persona añade sus propias claves de API (NVIDIA y/o OpenRouter, máximo 3 de cada una).
- Al añadir una clave se comprueba si vale, se listan sus modelos GRATIS (los de pago se ignoran) y se prueba
  cuáles funcionan de verdad.
- Los modelos que funcionan se ordenan por tamaño y se reparten en 3 niveles: 1 (los más grandes), 2 (medios)
  y 3 (los más ligeros). Cada nivel tiene varios modelos parecidos: cuando uno agota su cuota, el siguiente
  sigue con la misma conversación. Si se gasta el nivel entero, pasa al siguiente nivel.
- Es un único chat con memoria: se manda la conversación entera (hasta un límite de palabras que fija cada persona).
"""
import os
import re
import json
import time
import html
import base64
import hashlib
import datetime
import threading
import mimetypes
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor

try:
    from cryptography.fernet import Fernet, InvalidToken
except Exception:  # sin la librería las claves se guardan ofuscadas (no debería pasar: está en requirements.txt)
    Fernet = None
    InvalidToken = Exception

BOT_ID = 'ARXBOT'
BOT_NOMBRE = 'ArxBot'
MAX_APIS_POR_PROVEEDOR = 3
NIVELES = 3
MAX_MODELOS_A_PROBAR = 15          # por clave: se prueban como mucho estos (repartidos de más grande a más pequeño)
LIMITE_PALABRAS_DEFECTO = 5000
LIMITE_PALABRAS_MIN, LIMITE_PALABRAS_MAX = 500, 60000
MAX_CARACTERES_MENSAJE = 12000
ESFUERZOS = ('bajo', 'medio', 'alto')
MAX_TOKENS_POR_ESFUERZO = {'bajo': 1200, 'medio': 3000, 'alto': 6000}
MAX_ARCHIVOS_POR_RESPUESTA = 5
MAX_BYTES_ARCHIVO_IA = 1024 * 1024
TIMEOUT_LLAMADA = 100
DIR = os.path.dirname(os.path.abspath(__file__))

PROVEEDORES = {
    'nvidia': {'nombre': 'NVIDIA', 'base': os.environ.get('ARXBOT_URL_NVIDIA', 'https://integrate.api.nvidia.com/v1')},
    'openrouter': {'nombre': 'OpenRouter', 'base': os.environ.get('ARXBOT_URL_OPENROUTER', 'https://openrouter.ai/api/v1')},
}

# Modelos de NVIDIA que no sirven para chatear (embeddings, visión, seguridad, voz, imagen...).
NO_CHAT = ('embed', 'rerank', 'guard', 'safety', 'reward', 'retriev', 'parse', 'clip', 'ingest', 'vila', 'cosmos',
           'riva', 'diffusion', 'flux', 'nvclip', 'paligemma', 'neva', 'kosmos', 'fuyu', 'deplot', 'vision', 'vl-',
           '-vl', 'whisper', 'tts', 'asr', 'translate', 'usdcode', 'bge', 'arctic-embed', 'content-safety', 'topic-control',
           'nemoguard', 'gliner', 'pii', 'molmim', 'genmol', 'diffdock', 'esm', 'evo2', 'proteinmpnn', 'rfdiffusion', 'fourcastnet')

_salir = threading.Event()
_ctx = {}                      # funciones que pasa app.py
_ocupados = set()              # personas a las que ArxBot está contestando ahora mismo
_ocupados_lock = threading.Lock()
_ultimo_modelo = {}            # usuario -> "proveedor · modelo" con el que se contestó por última vez
_cache_logo = {}


# ----------------------------------------------------------------------------------------------------------------
# Utilidades
# ----------------------------------------------------------------------------------------------------------------
def _ahora():
    return datetime.datetime.utcnow()

def _medianoche_utc():
    d = _ahora()
    return datetime.datetime(d.year, d.month, d.day) + datetime.timedelta(days=1)

def _iso(dt):
    return (dt.isoformat() + 'Z') if dt else None

def _secreto():
    base = (os.environ.get('ARXBOT_SECRET') or os.environ.get('SECRET_KEY') or os.environ.get('VAPID_PRIVATE_KEY')
            or os.environ.get('insignias-key') or os.environ.get('INSIGNIAS_KEY') or 'arxbot')
    return hashlib.sha256(('arxbot-claves:' + base).encode('utf-8')).digest()

def cifrar(clave):
    if Fernet:
        return 'f:' + Fernet(base64.urlsafe_b64encode(_secreto())).encrypt(clave.encode('utf-8')).decode('ascii')
    return 'b:' + base64.b64encode(clave.encode('utf-8')).decode('ascii')

def descifrar(valor):
    try:
        if valor.startswith('f:') and Fernet:
            return Fernet(base64.urlsafe_b64encode(_secreto())).decrypt(valor[2:].encode('ascii')).decode('utf-8')
        if valor.startswith('b:'):
            return base64.b64decode(valor[2:]).decode('utf-8')
    except (InvalidToken, Exception):
        pass
    return None

def _db():
    return _ctx['get_db']()

def clave_chat(uid):
    return '_'.join(sorted([uid, BOT_ID]))

def texto_plano(texto):
    """Mensaje guardado (HTML) -> texto normal para pasárselo a la IA."""
    t = texto or ''
    if t.startswith('sticker:'):
        return '[sticker]'
    if t.startswith('<img'):
        return '[foto adjunta]'
    if t.startswith('📁 <a'):
        m = re.search(r'download="([^"]*)"', t)
        return '[archivo adjunto: %s]' % (html.unescape(m.group(1)) if m else 'archivo')
    t = re.sub(r'<br\s*/?>', '\n', t)
    return html.unescape(t)

def contar_palabras(texto):
    return len(texto_plano(texto).split())


# ----------------------------------------------------------------------------------------------------------------
# Base de datos
# ----------------------------------------------------------------------------------------------------------------
def crear_tablas():
    conn = _db()
    try:
        cur = conn.cursor()
        cur.execute('''CREATE TABLE IF NOT EXISTS arxbotia_apis (
            id SERIAL PRIMARY KEY, usuario_id TEXT NOT NULL, proveedor TEXT NOT NULL, clave TEXT NOT NULL, sufijo TEXT,
            estado TEXT DEFAULT 'validando', detalle TEXT, creada TIMESTAMP DEFAULT (NOW() AT TIME ZONE 'utc'))''')
        cur.execute("CREATE INDEX IF NOT EXISTS idx_arxbotia_apis_usuario ON arxbotia_apis (usuario_id)")
        cur.execute('''CREATE TABLE IF NOT EXISTS arxbotia_modelos (
            api_id INTEGER NOT NULL REFERENCES arxbotia_apis(id) ON DELETE CASCADE, modelo TEXT NOT NULL, tam REAL,
            razonamiento BOOLEAN DEFAULT FALSE, funciona BOOLEAN DEFAULT FALSE, gratis BOOLEAN DEFAULT TRUE,
            nivel INTEGER, agotado_hasta TIMESTAMP, PRIMARY KEY (api_id, modelo))''')
        cur.execute('''CREATE TABLE IF NOT EXISTS arxbotia_config (
            usuario_id TEXT PRIMARY KEY, esfuerzo TEXT DEFAULT 'medio', nivel INTEGER DEFAULT 1,
            limite_palabras INTEGER DEFAULT 5000)''')
        cur.execute("ALTER TABLE arxbotia_config ADD COLUMN IF NOT EXISTS proveedor TEXT DEFAULT 'nvidia'")
        conn.commit()
        cur.close()
    finally:
        conn.close()


# ----------------------------------------------------------------------------------------------------------------
# Llamadas HTTP a las APIs (compatibles con OpenAI)
# ----------------------------------------------------------------------------------------------------------------
def _http(metodo, url, clave=None, cuerpo=None, timeout=30, extra=None):
    """Devuelve (estado_http, texto_respuesta). Estado 0 = no se pudo conectar / tiempo agotado."""
    cab = {'Accept': 'application/json', 'User-Agent': 'Arxechat-ArxBot/1.0'}
    if clave:
        cab['Authorization'] = 'Bearer ' + clave
    if extra:
        cab.update(extra)
    datos = None
    if cuerpo is not None:
        datos = json.dumps(cuerpo).encode('utf-8')
        cab['Content-Type'] = 'application/json'
    req = urllib.request.Request(url, data=datos, headers=cab, method=metodo)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode('utf-8', 'replace'), dict(r.headers)
    except urllib.error.HTTPError as e:
        try:
            cuerpo_err = e.read().decode('utf-8', 'replace')
        except Exception:
            cuerpo_err = ''
        return e.code, cuerpo_err, dict(e.headers or {})
    except Exception as e:
        return 0, repr(e), {}

def _json(texto):
    try:
        return json.loads(texto)
    except Exception:
        return None

def _extra_cabeceras(proveedor):
    if proveedor == 'openrouter':
        return {'HTTP-Referer': 'https://arxechat.onrender.com', 'X-Title': 'Arxechat ArxBot'}
    return None

def tam_modelo(mid):
    """Tamaño aproximado (en miles de millones de parámetros) deducido del nombre. Es una estimación."""
    s = mid.lower()
    m = re.search(r'(\d+)x(\d+(?:\.\d+)?)b', s)
    if m:
        return float(m.group(1)) * float(m.group(2))
    nums = [float(x) for x in re.findall(r'(?<![\d.])(\d+(?:\.\d+)?)b(?![a-z])', s) if float(x) <= 3000]
    if nums:
        return max(nums)
    if re.search(r'ultra|opus|-pro|pro-|large|max|405|sonnet', s):
        return 200.0
    if re.search(r'mini|small|nano|lite|tiny|flash|haiku|instant|edge', s):
        return 8.0
    return 40.0

def _muestra_repartida(lista, n):
    """n elementos repartidos por toda la lista ya ordenada (así se prueban modelos grandes, medios y pequeños)."""
    if len(lista) <= n:
        return list(lista)
    paso = (len(lista) - 1) / float(n - 1)
    idx = sorted(set(int(round(i * paso)) for i in range(n)))
    return [lista[i] for i in idx]


# ----------------------------------------------------------------------------------------------------------------
# Comprobar una clave nueva: ¿vale? ¿qué modelos gratis tiene? ¿cuáles funcionan?
# ----------------------------------------------------------------------------------------------------------------
def _comprobar_clave(proveedor, clave):
    """Devuelve (ok, detalle)."""
    base = PROVEEDORES[proveedor]['base']
    url = base + ('/auth/key' if proveedor == 'openrouter' else '/models')
    est, cuerpo, _ = _http('GET', url, clave, timeout=25, extra=_extra_cabeceras(proveedor))
    if est == 200:
        return True, ''
    if est in (401, 403):
        return False, 'La clave no es válida (rechazada por %s).' % PROVEEDORES[proveedor]['nombre']
    if est == 0:
        return False, 'No se pudo conectar con %s.' % PROVEEDORES[proveedor]['nombre']
    return False, 'Respuesta inesperada de %s (%s).' % (PROVEEDORES[proveedor]['nombre'], est)

def _candidatos(proveedor, clave):
    """Lista de dicts {modelo, tam, razonamiento} de modelos GRATIS de chat. Los de pago se descartan aquí."""
    base = PROVEEDORES[proveedor]['base']
    est, cuerpo, _ = _http('GET', base + '/models', clave if proveedor == 'nvidia' else None, timeout=40,
                           extra=_extra_cabeceras(proveedor))
    j = _json(cuerpo) if est == 200 else None
    datos = (j or {}).get('data') if isinstance(j, dict) else None
    res = []
    if not isinstance(datos, list):
        return res
    for m in datos:
        mid = m.get('id') if isinstance(m, dict) else None
        if not isinstance(mid, str):
            continue
        baja = mid.lower()
        if proveedor == 'openrouter':
            pr = m.get('pricing') or {}
            try:
                gratis = float(pr.get('prompt', 1)) == 0 and float(pr.get('completion', 1)) == 0
            except Exception:
                gratis = False
            if not gratis:
                continue
            arq = m.get('architecture') or {}
            salidas = arq.get('output_modalities') or []
            if salidas and 'text' not in salidas:
                continue
            razon = 'reasoning' in (m.get('supported_parameters') or [])
        else:
            if any(k in baja for k in NO_CHAT):
                continue
            razon = False
        res.append({'modelo': mid, 'tam': tam_modelo(mid), 'razonamiento': razon})
    res.sort(key=lambda x: -x['tam'])
    return res

def _probar_modelo(proveedor, clave, modelo):
    """Una llamada mínima. Devuelve 'ok', 'limitado' (existe pero sin cuota ahora), 'pago' o 'no'."""
    base = PROVEEDORES[proveedor]['base']
    est, cuerpo, _ = _http('POST', base + '/chat/completions', clave, {
        'model': modelo, 'messages': [{'role': 'user', 'content': 'Responde solo: ok'}], 'max_tokens': 16,
    }, timeout=45, extra=_extra_cabeceras(proveedor))
    if est == 200:
        j = _json(cuerpo) or {}
        return 'ok' if j.get('choices') else 'no'
    if est == 402:
        return 'pago'
    if est == 429:
        return 'limitado'
    return 'no'

def validar_api(api_id):
    """Corre en segundo plano tras añadir (o reprobar) una clave."""
    conn = _db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT usuario_id, proveedor, clave FROM arxbotia_apis WHERE id = %s", (api_id,))
        f = cur.fetchone()
        cur.close()
    finally:
        conn.close()
    if not f:
        return
    uid, proveedor = f['usuario_id'], f['proveedor']
    clave = descifrar(f['clave'])
    try:
        if not clave:
            _guardar_estado_api(api_id, 'error', 'No se pudo leer la clave guardada. Bórrala y vuelve a añadirla.')
            return
        ok, detalle = _comprobar_clave(proveedor, clave)
        if not ok:
            _guardar_estado_api(api_id, 'error', detalle)
            return
        cands = _candidatos(proveedor, clave)
        if not cands:
            _guardar_estado_api(api_id, 'sin_modelos', 'La clave es válida, pero no se encontraron modelos gratis.')
            return
        muestra = _muestra_repartida(cands, MAX_MODELOS_A_PROBAR)
        with ThreadPoolExecutor(max_workers=4) as pool:
            resultados = list(pool.map(lambda c: _probar_modelo(proveedor, clave, c['modelo']), muestra))
        conn = _db()
        try:
            cur = conn.cursor()
            cur.execute("DELETE FROM arxbotia_modelos WHERE api_id = %s", (api_id,))
            buenos = 0
            for c, r in zip(muestra, resultados):
                if r == 'pago':
                    continue
                funciona = r in ('ok', 'limitado')
                buenos += 1 if funciona else 0
                agotado = (_ahora() + datetime.timedelta(minutes=10)) if r == 'limitado' else None
                cur.execute("""INSERT INTO arxbotia_modelos (api_id, modelo, tam, razonamiento, funciona, gratis, agotado_hasta)
                               VALUES (%s, %s, %s, %s, %s, TRUE, %s)""",
                            (api_id, c['modelo'], c['tam'], c['razonamiento'], funciona, agotado))
            conn.commit()
            cur.close()
        finally:
            conn.close()
        if buenos:
            _guardar_estado_api(api_id, 'ok', '%d de %d modelos gratis funcionan.' % (buenos, len(muestra)))
        else:
            _guardar_estado_api(api_id, 'sin_modelos', 'La clave es válida, pero ningún modelo gratis respondió.')
    except Exception as e:
        print('ArxBot: error validando la clave', api_id, repr(e), flush=True)
        _guardar_estado_api(api_id, 'error', 'Error al comprobar la clave. Inténtalo de nuevo.')
    finally:
        recalcular_niveles(uid)
        avisar(uid)

def _guardar_estado_api(api_id, estado, detalle):
    conn = _db()
    try:
        cur = conn.cursor()
        cur.execute("UPDATE arxbotia_apis SET estado = %s, detalle = %s WHERE id = %s", (estado, detalle, api_id))
        conn.commit()
        cur.close()
    finally:
        conn.close()

def recalcular_niveles(uid):
    """Reparte todos los modelos que funcionan de esta persona en 3 niveles por tamaño (1 = los más grandes)."""
    conn = _db()
    try:
        cur = conn.cursor()
        cur.execute("""SELECT m.api_id, m.modelo, m.tam FROM arxbotia_modelos m JOIN arxbotia_apis a ON a.id = m.api_id
                       WHERE a.usuario_id = %s AND a.estado = 'ok' AND m.funciona AND m.gratis
                       ORDER BY m.tam DESC, m.modelo""", (uid,))
        filas = cur.fetchall()
        cur.execute("""UPDATE arxbotia_modelos SET nivel = NULL WHERE api_id IN (SELECT id FROM arxbotia_apis WHERE usuario_id = %s)""", (uid,))
        n = len(filas)
        for i, f in enumerate(filas):
            nivel = min(NIVELES, (i * NIVELES) // n + 1)
            cur.execute("UPDATE arxbotia_modelos SET nivel = %s WHERE api_id = %s AND modelo = %s", (nivel, f['api_id'], f['modelo']))
        conn.commit()
        cur.close()
    finally:
        conn.close()


# ----------------------------------------------------------------------------------------------------------------
# Estado que ve la persona
# ----------------------------------------------------------------------------------------------------------------
def _config(cur, uid):
    cur.execute("SELECT esfuerzo, proveedor, limite_palabras FROM arxbotia_config WHERE usuario_id = %s", (uid,))
    f = cur.fetchone()
    if not f:
        return {'esfuerzo': 'medio', 'proveedor': 'nvidia', 'limite_palabras': LIMITE_PALABRAS_DEFECTO}
    return {'esfuerzo': f['esfuerzo'] if f['esfuerzo'] in ESFUERZOS else 'medio',
            'proveedor': f['proveedor'] if f['proveedor'] in PROVEEDORES else 'nvidia',
            'limite_palabras': f['limite_palabras'] or LIMITE_PALABRAS_DEFECTO}

def _mensajes_memoria(cur, uid):
    """Mensajes de la conversación que cuentan como memoria (los posteriores a la última vez que se vació el chat)."""
    ck = clave_chat(uid)
    cur.execute("""SELECT m.id, m.emisor, m.texto FROM mensajes m WHERE m.clave_chat = %s
                   AND m.fecha > COALESCE((SELECT vaciado_en FROM chat_vaciado WHERE clave_chat = %s AND usuario_id = %s), '-infinity'::timestamp)
                   ORDER BY m.fecha, m.id""", (ck, ck, uid))
    return cur.fetchall()

def palabras_usadas(cur, uid):
    return sum(contar_palabras(f['texto']) for f in _mensajes_memoria(cur, uid))

def estado(uid):
    conn = _db()
    try:
        cur = conn.cursor()
        cfg = _config(cur, uid)
        cur.execute("SELECT id, proveedor, sufijo, estado, detalle FROM arxbotia_apis WHERE usuario_id = %s ORDER BY id", (uid,))
        apis = cur.fetchall()
        cur.execute("""SELECT m.api_id, m.modelo, m.nivel, m.funciona, m.agotado_hasta FROM arxbotia_modelos m
                       JOIN arxbotia_apis a ON a.id = m.api_id WHERE a.usuario_id = %s""", (uid,))
        modelos = cur.fetchall()
        usadas = palabras_usadas(cur, uid)
        ck = clave_chat(uid)
        cur.execute("""SELECT COUNT(*) AS n FROM mensajes WHERE clave_chat = %s AND emisor = %s AND leido = 0
                       AND fecha > COALESCE((SELECT vaciado_en FROM chat_vaciado WHERE clave_chat = %s AND usuario_id = %s), '-infinity'::timestamp)""",
                    (ck, BOT_ID, ck, uid))
        sin_leer = cur.fetchone()['n']
        cur.close()
    finally:
        conn.close()
    ahora = _ahora()
    lista_apis = []
    for a in apis:
        ms = [m for m in modelos if m['api_id'] == a['id']]
        lista_apis.append({'id': a['id'], 'proveedor': a['proveedor'], 'nombre': PROVEEDORES.get(a['proveedor'], {}).get('nombre', a['proveedor']),
                           'sufijo': a['sufijo'], 'estado': a['estado'], 'detalle': a['detalle'] or '',
                           'modelos_ok': len([m for m in ms if m['funciona']]), 'modelos_total': len(ms)})
    proveedores = []
    for pid, pinfo in PROVEEDORES.items():
        ms = [m for m in modelos if m['funciona'] and m['api_id'] in {x['id'] for x in apis if x['proveedor'] == pid and x['estado'] == 'ok'}]
        libres = [m for m in ms if not m['agotado_hasta'] or m['agotado_hasta'] <= ahora]
        motivo = 'sin_modelos' if not ms else ('' if libres else 'agotado')
        proximo = min((m['agotado_hasta'] for m in ms if m['agotado_hasta']), default=None) if ms and not libres else None
        proveedores.append({'id': pid, 'nombre': pinfo['nombre'], 'modelos': len(ms), 'disponible': bool(libres), 'motivo': motivo, 'hasta': _iso(proximo)})
    return {'apis': lista_apis, 'proveedores': proveedores, 'esfuerzo': cfg['esfuerzo'], 'proveedor': cfg['proveedor'],
            'limite_palabras': cfg['limite_palabras'], 'palabras_usadas': usadas,
            'ocupado': (uid in _ocupados), 'sin_leer': sin_leer, 'ultimo_modelo': _ultimo_modelo.get(uid, ''),
            'max_apis': MAX_APIS_POR_PROVEEDOR}

def avisar(uid):
    try:
        _ctx['socketio'].emit('arxbot_estado_cambio', estado(uid), room=uid)
    except Exception as e:
        print('ArxBot: no se pudo avisar del estado:', repr(e), flush=True)


# ----------------------------------------------------------------------------------------------------------------
# Hablar con la IA
# ----------------------------------------------------------------------------------------------------------------
def _prompt_sistema(esfuerzo):
    hoy = _ahora().strftime('%d/%m/%Y')
    p = ("Te llamas ArxBot. Eres el asistente de inteligencia artificial integrado en Arxechat, una aplicación de chat. "
         "Si alguien te pregunta cómo te llamas o quién eres, di que eres ArxBot, el asistente de Arxechat. "
         "Responde en el idioma de la persona (por defecto, español), de forma clara y natural, como en un chat. "
         "No uses HTML. Hoy es %s.\n"
         "Puedes reaccionar al último mensaje de la persona con un emoji escribiendo al principio de tu respuesta la etiqueta "
         "[[reaccion:👍]] (cambia el emoji). Hazlo solo cuando de verdad encaje, no en todos los mensajes.\n"
         "Si te piden un archivo (código, texto, csv, json, html, markdown...), créalo con un bloque como este, un bloque por archivo:\n"
         "```archivo:nombre.ext\ncontenido del archivo\n```\n"
         "El nombre no lleva carpetas. Fuera de esos bloques explica brevemente lo que has hecho.") % hoy
    if esfuerzo == 'bajo':
        p += "\nSé breve y directo."
    elif esfuerzo == 'alto':
        p += "\nRazona con cuidado, paso a paso, y da respuestas completas y detalladas."
    return p

def _construir_mensajes(uid, esfuerzo):
    conn = _db()
    try:
        cur = conn.cursor()
        filas = _mensajes_memoria(cur, uid)
        cur.close()
    finally:
        conn.close()
    msgs = []
    for f in filas:
        rol = 'assistant' if f['emisor'] == BOT_ID else 'user'
        t = texto_plano(f['texto']).strip()
        if not t:
            continue
        if msgs and msgs[-1]['role'] == rol:
            msgs[-1]['content'] += '\n' + t
        else:
            msgs.append({'role': rol, 'content': t})
    while msgs and msgs[0]['role'] != 'user':
        msgs.pop(0)
    return [{'role': 'system', 'content': _prompt_sistema(esfuerzo)}] + msgs

def _candidatos_para(uid, proveedor):
    """Modelos por orden de uso: primero todos los del servicio elegido (del más grande al más pequeño) y, cuando
    se acaban, los del otro servicio. Se saltan los agotados. Cada elemento: api_id, proveedor, clave, modelo, razonamiento."""
    conn = _db()
    try:
        cur = conn.cursor()
        cur.execute("""SELECT m.api_id, m.modelo, m.razonamiento, m.tam, a.proveedor, a.clave
                       FROM arxbotia_modelos m JOIN arxbotia_apis a ON a.id = m.api_id
                       WHERE a.usuario_id = %s AND a.estado = 'ok' AND m.funciona AND m.gratis
                         AND (m.agotado_hasta IS NULL OR m.agotado_hasta <= %s)
                       ORDER BY (a.proveedor = %s) DESC, a.proveedor, m.tam DESC, m.api_id""", (uid, _ahora(), proveedor))
        filas = cur.fetchall()
        cur.close()
    finally:
        conn.close()
    return filas

def _marcar_agotado(api_id, modelo, hasta, funciona=None):
    conn = _db()
    try:
        cur = conn.cursor()
        if funciona is False:
            cur.execute("UPDATE arxbotia_modelos SET funciona = FALSE WHERE api_id = %s AND modelo = %s", (api_id, modelo))
        elif funciona is None and hasta is None:
            pass
        else:
            cur.execute("UPDATE arxbotia_modelos SET agotado_hasta = %s WHERE api_id = %s AND modelo = %s", (hasta, api_id, modelo))
        conn.commit()
        cur.close()
    finally:
        conn.close()

def _llamar_modelo(c, msgs, esfuerzo):
    """Una llamada de chat. Devuelve (texto|None, motivo_fallo). Gestiona por sí misma el marcado de cuotas."""
    base = PROVEEDORES[c['proveedor']]['base']
    clave = descifrar(c['clave'])
    if not clave:
        return None, 'clave'
    cuerpo = {'model': c['modelo'], 'messages': msgs, 'max_tokens': MAX_TOKENS_POR_ESFUERZO[esfuerzo], 'temperature': 0.7}
    if c['proveedor'] == 'openrouter' and c['razonamiento']:
        cuerpo['reasoning'] = {'effort': {'bajo': 'low', 'medio': 'medium', 'alto': 'high'}[esfuerzo]}
    est, resp, cab = _http('POST', base + '/chat/completions', clave, cuerpo, timeout=TIMEOUT_LLAMADA, extra=_extra_cabeceras(c['proveedor']))
    if est == 200:
        j = _json(resp) or {}
        try:
            t = j['choices'][0]['message'].get('content')
        except Exception:
            t = None
        if isinstance(t, str) and t.strip():
            return t.strip(), ''
        _marcar_agotado(c['api_id'], c['modelo'], _ahora() + datetime.timedelta(minutes=5))
        return None, 'vacio'
    baja = (resp or '').lower()
    if est == 402:
        _marcar_agotado(c['api_id'], c['modelo'], None, funciona=False)   # de pago: no se vuelve a usar
        return None, 'pago'
    if est == 429 or (est == 403 and ('quota' in baja or 'credit' in baja or 'limit' in baja)):
        if any(k in baja for k in ('per day', 'daily', 'quota', 'credit', 'free-models-per-day')):
            hasta = _medianoche_utc()
        else:
            try:
                espera = min(300, max(20, int(float(cab.get('Retry-After', 60)))))
            except Exception:
                espera = 60
            hasta = _ahora() + datetime.timedelta(seconds=espera)
        _marcar_agotado(c['api_id'], c['modelo'], hasta)
        return None, 'cuota'
    if est in (401, 403):
        _guardar_estado_api(c['api_id'], 'error', 'La clave fue rechazada. Bórrala y añádela otra vez.')
        return None, 'clave'
    if est in (400, 404, 422):
        _marcar_agotado(c['api_id'], c['modelo'], None, funciona=False)
        return None, 'modelo'
    _marcar_agotado(c['api_id'], c['modelo'], _ahora() + datetime.timedelta(minutes=5))
    return None, 'error'

def generar_respuesta(uid):
    """Devuelve (texto, 'proveedor · modelo') o (None, motivo)."""
    conn = _db()
    try:
        cur = conn.cursor()
        cfg = _config(cur, uid)
        cur.close()
    finally:
        conn.close()
    msgs = _construir_mensajes(uid, cfg['esfuerzo'])
    if len(msgs) < 2:
        return None, 'vacio'
    probados = set()
    hubo_cuota = False
    for _ in range(40):
        cands = [c for c in _candidatos_para(uid, cfg['proveedor']) if (c['api_id'], c['modelo']) not in probados]
        if not cands:
            break
        c = cands[0]
        probados.add((c['api_id'], c['modelo']))
        _ctx['socketio'].emit('arxbot_pensando', {'activo': True, 'modelo': '%s · %s' % (PROVEEDORES[c['proveedor']]['nombre'], c['modelo'])}, room=uid)
        texto, motivo = _llamar_modelo(c, msgs, cfg['esfuerzo'])
        if texto:
            _ultimo_modelo[uid] = '%s · %s' % (PROVEEDORES[c['proveedor']]['nombre'], c['modelo'])
            return texto, _ultimo_modelo[uid]
        if motivo == 'cuota':
            hubo_cuota = True
    if not hubo_cuota:
        # ¿no hay candidatos porque todos están agotados (cuota) o porque no hay modelos?
        conn = _db()
        try:
            cur = conn.cursor()
            cur.execute("""SELECT 1 FROM arxbotia_modelos m JOIN arxbotia_apis a ON a.id = m.api_id
                           WHERE a.usuario_id = %s AND a.estado = 'ok' AND m.funciona AND m.gratis LIMIT 1""", (uid,))
            hubo_cuota = cur.fetchone() is not None
            cur.close()
        finally:
            conn.close()
    return None, ('cuota' if hubo_cuota else 'sin_modelos')


# ----------------------------------------------------------------------------------------------------------------
# Convertir la respuesta de la IA en mensajes del chat (texto, reacción, archivos)
# ----------------------------------------------------------------------------------------------------------------
RE_REACCION = re.compile(r'\[\[\s*reacci[oó]n\s*:\s*([^\]\s]{1,8})\s*\]\]', re.I)
RE_ARCHIVO = re.compile(r'```archivo:([^\n`]{1,100})\n(.*?)```', re.S)
EXT_OK = {'txt': 'text/plain', 'md': 'text/markdown', 'csv': 'text/csv', 'json': 'application/json', 'html': 'text/html',
          'css': 'text/css', 'js': 'text/javascript', 'py': 'text/x-python', 'ts': 'text/plain', 'java': 'text/plain',
          'c': 'text/plain', 'cpp': 'text/plain', 'h': 'text/plain', 'xml': 'application/xml', 'yaml': 'text/plain',
          'yml': 'text/plain', 'sql': 'text/plain', 'sh': 'text/plain', 'ini': 'text/plain', 'log': 'text/plain',
          'svg': 'image/svg+xml', 'tex': 'text/plain', 'bat': 'text/plain', 'ino': 'text/plain', 'lua': 'text/plain'}

def _nombre_archivo(n):
    n = os.path.basename(n.strip().replace('\\', '/'))
    n = re.sub(r'[^A-Za-z0-9._ -]', '_', n)[:80].strip('. ') or 'archivo.txt'
    if '.' not in n or n.rsplit('.', 1)[1].lower() not in EXT_OK:
        n += '.txt'
    return n

def _emoji_valido(e):
    return bool(e) and len(e) <= 8 and not re.search(r'[A-Za-z0-9<>&"\']', e)

def _texto_a_html(t):
    return html.escape(t, quote=False).replace('\n', '<br>')

def _insertar_mensaje_bot(uid, texto, archivo_id=None):
    conn = _db()
    try:
        cur = conn.cursor()
        cur.execute("""INSERT INTO mensajes (clave_chat, emisor, receptor, texto, nombreEmisor, es_grupo, leido)
                       VALUES (%s, %s, %s, %s, %s, 0, 0) RETURNING id, fecha""",
                    (clave_chat(uid), BOT_ID, uid, texto, BOT_NOMBRE))
        f = cur.fetchone()
        if archivo_id:
            cur.execute("UPDATE mensajes SET archivo_id = %s WHERE id = %s", (archivo_id, f['id']))
        conn.commit()
        cur.close()
    finally:
        conn.close()
    msg = {'id': f['id'], 'clave_chat': clave_chat(uid), 'emisor': BOT_ID, 'receptor': uid, 'texto': texto,
           'nombreEmisor': BOT_NOMBRE, 'esGrupo': 0, 'fecha': _iso(f['fecha'])}
    _ctx['socketio'].emit('recibir_mensaje', msg, room=uid)
    return msg

def publicar_respuesta(uid, texto_ia, id_mensaje_usuario):
    reaccion = None
    m = RE_REACCION.search(texto_ia)
    if m:
        reaccion = m.group(1)
        texto_ia = RE_REACCION.sub('', texto_ia, count=1)
    archivos = []
    def sustituir(mm):
        if len(archivos) < MAX_ARCHIVOS_POR_RESPUESTA:
            archivos.append((_nombre_archivo(mm.group(1)), mm.group(2)))
        return ''
    texto_ia = RE_ARCHIVO.sub(sustituir, texto_ia).strip()
    if reaccion and _emoji_valido(reaccion) and id_mensaje_usuario:
        try:
            _ctx['poner_reaccion'](id_mensaje_usuario, BOT_ID, reaccion)
        except Exception as e:
            print('ArxBot: no se pudo reaccionar:', repr(e), flush=True)
    if texto_ia:
        _insertar_mensaje_bot(uid, _texto_a_html(texto_ia))
    elif archivos:
        _insertar_mensaje_bot(uid, _texto_a_html('Aquí tienes.'))
    for nombre, contenido in archivos:
        datos = contenido.strip('\n').encode('utf-8')[:MAX_BYTES_ARCHIVO_IA]
        mime = EXT_OK.get(nombre.rsplit('.', 1)[1].lower(), 'text/plain')
        conn = _db()
        try:
            cur = conn.cursor()
            aid = _ctx['registrar_archivo'](cur, uid, mime, nombre, datos)
            conn.commit()
            cur.close()
        finally:
            conn.close()
        enlace = '📁 <a href="%s" download="%s" style="color:var(--link-color); text-decoration:underline; font-weight:bold;">%s</a>' % (
            _ctx['url_archivo'](aid), html.escape(nombre, quote=True), html.escape(nombre, quote=False))
        _insertar_mensaje_bot(uid, enlace, archivo_id=aid)


# ----------------------------------------------------------------------------------------------------------------
# Mensaje de una persona para ArxBot (lo llama app.py desde _procesar_mensaje_nuevo)
# ----------------------------------------------------------------------------------------------------------------
def _rechazar(sid, data, motivo, texto):
    _ctx['socketio'].emit('arxbot_rechazado', {'tempId': data.get('tempId'), 'motivo': motivo, 'mensaje': texto}, room=sid)

def mensaje_de_usuario(data, sid):
    uid = data.get('emisor')
    texto = data.get('texto')
    if not sid or _ctx['sid_a_usuario'].get(sid) != uid or not isinstance(texto, str) or not texto.strip():
        return
    if len(texto) > MAX_CARACTERES_MENSAJE:
        _rechazar(sid, data, 'largo', 'El mensaje es demasiado largo para ArxBot.')
        return
    conn = _db()
    try:
        cur = conn.cursor()
        cfg = _config(cur, uid)
        usadas = palabras_usadas(cur, uid)
        cur.close()
    finally:
        conn.close()
    if usadas + contar_palabras(texto) > cfg['limite_palabras']:
        _rechazar(sid, data, 'memoria', 'La memoria de ArxBot está llena (%d de %d palabras). Borra mensajes del chat (los tuyos o los de ArxBot) o sube el límite en Ajustes → ArxBot.' % (usadas, cfg['limite_palabras']))
        return
    with _ocupados_lock:
        if uid in _ocupados:
            _rechazar(sid, data, 'ocupado', 'ArxBot aún está contestando. Espera a que termine.')
            return
        _ocupados.add(uid)
    try:
        conn = _db()
        try:
            cur = conn.cursor()
            cur.execute("""INSERT INTO mensajes (clave_chat, emisor, receptor, texto, nombreEmisor, es_grupo, leido, visto_en_pantalla,
                                                 responde_a_id, responde_a_texto, responde_a_nombre, responde_a_emisor_id)
                           VALUES (%s, %s, %s, %s, %s, 0, 1, TRUE, %s, %s, %s, %s) RETURNING id, fecha""",
                        (clave_chat(uid), uid, BOT_ID, texto, data.get('nombreEmisor') or '', data.get('respondeAId'),
                         data.get('respondeATexto'), data.get('respondeANombre'), data.get('respondeAEmisorId')))
            f = cur.fetchone()
            ma = re.search(r'/archivo/(\d+)\.', texto) if (texto.startswith('<img') or texto.startswith('📁 <a')) else None
            if ma:
                cur.execute("UPDATE mensajes SET archivo_id = %s WHERE id = %s", (int(ma.group(1)), f['id']))
            conn.commit()
            cur.close()
        finally:
            conn.close()
    except Exception:
        with _ocupados_lock:
            _ocupados.discard(uid)
        raise
    msg = {'id': f['id'], 'clave_chat': clave_chat(uid), 'emisor': uid, 'receptor': BOT_ID, 'texto': texto,
           'nombreEmisor': data.get('nombreEmisor'), 'esGrupo': 0, 'fecha': _iso(f['fecha']), 'tempId': data.get('tempId'),
           'responde_a_id': data.get('respondeAId'), 'responde_a_texto': data.get('respondeATexto'),
           'responde_a_nombre': data.get('respondeANombre'), 'responde_a_emisor_id': data.get('respondeAEmisorId'),
           'visto_en_pantalla': True}
    _ctx['socketio'].emit('recibir_mensaje', msg, room=uid)
    _ctx['socketio'].emit('mensaje_visto', {'mensaje_id': f['id']}, room=uid)
    threading.Thread(target=_responder, args=(uid, f['id']), daemon=True).start()

def _responder(uid, id_mensaje_usuario):
    try:
        avisar(uid)
        _ctx['socketio'].emit('arxbot_pensando', {'activo': True, 'modelo': ''}, room=uid)
        texto, info = generar_respuesta(uid)
        if texto:
            publicar_respuesta(uid, texto, id_mensaje_usuario)
        else:
            if info == 'sin_modelos':
                aviso = 'No tengo ningún modelo disponible. Añade una clave de API en Ajustes → ArxBot.'
            elif info == 'cuota':
                aviso = 'Cuota agotada: se ha gastado el uso gratis de todos los modelos. Vuelve mañana (se reinicia a medianoche UTC).'
            else:
                aviso = 'No he podido contestar ahora. Inténtalo de nuevo.'
            _ctx['socketio'].emit('arxbot_aviso', {'mensaje': aviso}, room=uid)
    except Exception as e:
        print('ArxBot: error al responder:', repr(e), flush=True)
        _ctx['socketio'].emit('arxbot_aviso', {'mensaje': 'Error al contestar. Inténtalo de nuevo.'}, room=uid)
    finally:
        with _ocupados_lock:
            _ocupados.discard(uid)
        _ctx['socketio'].emit('arxbot_pensando', {'activo': False}, room=uid)
        avisar(uid)


# ----------------------------------------------------------------------------------------------------------------
# Eventos de Socket.IO (ajustes de ArxBot)
# ----------------------------------------------------------------------------------------------------------------
def _autorizado(data, sid):
    uid = (data or {}).get('usuario_id')
    return uid if uid and _ctx['sid_a_usuario'].get(sid) == uid else None

def _seguro(fn):
    """Si un evento falla, la persona recibe un mensaje en vez de quedarse esperando para siempre."""
    import functools, traceback
    @functools.wraps(fn)
    def envoltura(*args, **kw):
        try:
            return fn(*args, **kw)
        except Exception as e:
            traceback.print_exc()
            return {'ok': False, 'mensaje': 'Error en el servidor de ArxBot: %s' % repr(e)[:200]}
    return envoltura

def _registrar_eventos(socketio):
    from flask import request

    def ev_estado(data):
        uid = _autorizado(data, request.sid)
        return {'ok': True, 'estado': estado(uid)} if uid else {'ok': False}

    def ev_agregar(data):
        uid = _autorizado(data, request.sid)
        if not uid:
            return {'ok': False, 'mensaje': 'No autorizado.'}
        proveedor = (data.get('proveedor') or '').strip().lower()
        clave = (data.get('clave') or '').strip()
        if proveedor not in PROVEEDORES:
            return {'ok': False, 'mensaje': 'Proveedor no válido.'}
        if not (10 <= len(clave) <= 400) or re.search(r'\s', clave):
            return {'ok': False, 'mensaje': 'La clave no parece válida (sin espacios, entre 10 y 400 caracteres).'}
        conn = _db()
        try:
            cur = conn.cursor()
            cur.execute("SELECT clave FROM arxbotia_apis WHERE usuario_id = %s AND proveedor = %s", (uid, proveedor))
            existentes = cur.fetchall()
            if len(existentes) >= MAX_APIS_POR_PROVEEDOR:
                return {'ok': False, 'mensaje': 'Ya tienes %d claves de %s (es el máximo). Borra una para añadir otra.' % (MAX_APIS_POR_PROVEEDOR, PROVEEDORES[proveedor]['nombre'])}
            if any(descifrar(e['clave']) == clave for e in existentes):
                return {'ok': False, 'mensaje': 'Esa clave ya está añadida.'}
            cur.execute("INSERT INTO arxbotia_apis (usuario_id, proveedor, clave, sufijo, estado, detalle) VALUES (%s, %s, %s, %s, 'validando', 'Comprobando la clave y los modelos gratis...') RETURNING id",
                        (uid, proveedor, cifrar(clave), clave[-4:]))
            api_id = cur.fetchone()['id']
            conn.commit()
            cur.close()
        finally:
            conn.close()
        threading.Thread(target=validar_api, args=(api_id,), daemon=True).start()
        return {'ok': True, 'api_id': api_id, 'estado': estado(uid)}

    def ev_quitar(data):
        uid = _autorizado(data, request.sid)
        if not uid:
            return {'ok': False}
        conn = _db()
        try:
            cur = conn.cursor()
            cur.execute("DELETE FROM arxbotia_apis WHERE id = %s AND usuario_id = %s", (data.get('api_id'), uid))
            conn.commit()
            cur.close()
        finally:
            conn.close()
        recalcular_niveles(uid)
        return {'ok': True, 'estado': estado(uid)}

    def ev_reprobar(data):
        uid = _autorizado(data, request.sid)
        if not uid:
            return {'ok': False}
        conn = _db()
        try:
            cur = conn.cursor()
            cur.execute("UPDATE arxbotia_apis SET estado = 'validando', detalle = 'Comprobando la clave y los modelos gratis...' WHERE id = %s AND usuario_id = %s RETURNING id",
                        (data.get('api_id'), uid))
            f = cur.fetchone()
            conn.commit()
            cur.close()
        finally:
            conn.close()
        if not f:
            return {'ok': False}
        threading.Thread(target=validar_api, args=(f['id'],), daemon=True).start()
        return {'ok': True, 'estado': estado(uid)}

    def ev_config(data):
        uid = _autorizado(data, request.sid)
        if not uid:
            return {'ok': False}
        conn = _db()
        try:
            cur = conn.cursor()
            cfg = _config(cur, uid)
            if data.get('esfuerzo') in ESFUERZOS:
                cfg['esfuerzo'] = data['esfuerzo']
            if data.get('proveedor') in PROVEEDORES:
                cfg['proveedor'] = data['proveedor']
            if isinstance(data.get('limite_palabras'), int) and not isinstance(data.get('limite_palabras'), bool):
                cfg['limite_palabras'] = max(LIMITE_PALABRAS_MIN, min(LIMITE_PALABRAS_MAX, data['limite_palabras']))
            cur.execute("""INSERT INTO arxbotia_config (usuario_id, esfuerzo, proveedor, limite_palabras) VALUES (%s, %s, %s, %s)
                           ON CONFLICT (usuario_id) DO UPDATE SET esfuerzo = EXCLUDED.esfuerzo, proveedor = EXCLUDED.proveedor, limite_palabras = EXCLUDED.limite_palabras""",
                        (uid, cfg['esfuerzo'], cfg['proveedor'], cfg['limite_palabras']))
            conn.commit()
            cur.close()
        finally:
            conn.close()
        return {'ok': True, 'estado': estado(uid)}

    socketio.on_event('arxbot_estado', _seguro(ev_estado))
    socketio.on_event('arxbot_agregar_api', _seguro(ev_agregar))
    socketio.on_event('arxbot_quitar_api', _seguro(ev_quitar))
    socketio.on_event('arxbot_reprobar_api', _seguro(ev_reprobar))
    socketio.on_event('arxbot_config', _seguro(ev_config))


def servir_logo():
    """Bytes del logo (PNG). Se guarda una sola vez en la base de datos como bytes y se sirve desde ahí."""
    if 'b' in _cache_logo:
        return _cache_logo['b']
    datos = None
    try:
        conn = _db()
        try:
            cur = conn.cursor()
            cur.execute("SELECT datos FROM imagenes_perfil WHERE hash = %s LIMIT 1", ('arxbot-logo',))
            f = cur.fetchone()
            if f:
                datos = bytes(f['datos'])
            else:
                with open(os.path.join(DIR, 'arxbot_logo.png'), 'rb') as fh:
                    datos = fh.read()
                cur.execute("INSERT INTO imagenes_perfil (mime, datos, hash, tamano) VALUES ('image/png', %s, 'arxbot-logo', %s)",
                            (psycopg2_binary(datos), len(datos)))
                conn.commit()
            cur.close()
        finally:
            conn.close()
    except Exception as e:
        print('ArxBot: logo desde disco (la base no respondió):', repr(e), flush=True)
        try:
            with open(os.path.join(DIR, 'arxbot_logo.png'), 'rb') as fh:
                datos = fh.read()
        except Exception:
            datos = b''
    _cache_logo['b'] = datos
    return datos

def psycopg2_binary(b):
    import psycopg2
    return psycopg2.Binary(b)


def iniciar(socketio, get_db, sid_a_usuario, registrar_archivo, url_archivo, poner_reaccion, app=None):
    _ctx.update({'socketio': socketio, 'get_db': get_db, 'sid_a_usuario': sid_a_usuario,
                 'registrar_archivo': registrar_archivo, 'url_archivo': url_archivo, 'poner_reaccion': poner_reaccion})
    crear_tablas()
    _registrar_eventos(socketio)
    if app is not None:
        from flask import Response

        @app.route('/arxbot/logo.png')
        def _ruta_logo():
            return Response(servir_logo(), mimetype='image/png', headers={'Cache-Control': 'public, max-age=86400'})
    # Tras un reinicio, las claves que se quedaron "comprobando" se vuelven a comprobar.
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute("SELECT id FROM arxbotia_apis WHERE estado = 'validando'")
        pendientes = [f['id'] for f in cur.fetchall()]
        cur.close()
        conn.close()
        for i in pendientes:
            threading.Thread(target=validar_api, args=(i,), daemon=True).start()
    except Exception as e:
        print('ArxBot: no se pudieron reanudar comprobaciones:', repr(e), flush=True)
