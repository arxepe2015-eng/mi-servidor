"""
ArxBot — Chatbot integrado estilo WhatsApp Web (Meta)
- APIs por usuario guardadas en BD (tabla arxbot_apis)
- Detección automática de modelos gratuitos, ignora de pago
- 3 tiers de modelos (1=alto, 2=medio, 3=bajo) con 1-3 IAs por tier
- Fallback automático cuando se agota cuota → siguiente IA del tier → siguiente tier
- Niveles de esfuerzo (low/medium/high) por modelo
- Memoria completa del chat con límite configurable de palabras
- Reacciones: usuario ↔ bot
- Generación de archivos
- Nombre configurable: "Arxechat"
"""

import os
import json
import time
import threading
import hashlib
from dataclasses import dataclass, field, asdict
from typing import Optional, List, Dict, Any
from enum import Enum
import requests
import psycopg2
from psycopg2.extras import RealDictCursor


# ============================================================
# ENUMS Y DATACLASSES
# ============================================================
class ModelTier(Enum):
    TIER_1 = 1
    TIER_2 = 2
    TIER_3 = 3


class EffortLevel(Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


@dataclass
class ModelInfo:
    id: str
    name: str
    provider: str
    tier: ModelTier
    effort: EffortLevel
    is_free: bool = True
    quota_exhausted: bool = False
    last_used: float = 0
    error_count: int = 0


@dataclass
class UserAPIConfig:
    id: int
    usuario_id: str
    name: str
    base_url: str
    api_key: str
    enabled: bool = True


@dataclass
class ChatbotConfig:
    name: str = "Arxechat"
    max_words: int = 5000
    auto_reaction_probability: float = 0.15
    file_gen_enabled: bool = True


# ============================================================
# CACHE EN MEMORIA (por usuario)
# ============================================================
_user_models_cache: Dict[str, List[ModelInfo]] = {}
_user_config_cache: Dict[str, ChatbotConfig] = {}
_cache_lock = threading.RLock()


# ============================================================
# BASE DE DATOS - TABLAS
# ============================================================
def _get_db():
    """Obtiene conexión a la BD (usa la misma que app.py)"""
    from app import get_db
    return get_db()


def _init_arxbot_tables():
    """Crea las tablas necesarias para ArxBot"""
    conn = _get_db()
    try:
        cursor = conn.cursor()

        # Tabla de APIs por usuario
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS arxbot_apis (
                id SERIAL PRIMARY KEY,
                usuario_id TEXT NOT NULL,
                name TEXT NOT NULL,
                base_url TEXT NOT NULL,
                api_key TEXT NOT NULL,
                enabled BOOLEAN DEFAULT TRUE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_arxbot_apis_usuario ON arxbot_apis (usuario_id)")

        # Tabla de configuración por usuario
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS arxbot_config (
                usuario_id TEXT PRIMARY KEY,
                name TEXT DEFAULT 'Arxechat',
                max_words INTEGER DEFAULT 5000,
                auto_reaction_probability REAL DEFAULT 0.15,
                file_gen_enabled BOOLEAN DEFAULT TRUE,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        # Tabla de historial de chat por usuario
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS arxbot_history (
                id SERIAL PRIMARY KEY,
                usuario_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                model_info JSONB,
                metadata JSONB DEFAULT '{}',
                timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_arxbot_history_usuario ON arxbot_history (usuario_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_arxbot_history_timestamp ON arxbot_history (usuario_id, timestamp)")

        # Tabla de reacciones por usuario
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS arxbot_reactions (
                id SERIAL PRIMARY KEY,
                usuario_id TEXT NOT NULL,
                msg_id TEXT NOT NULL,
                emoji TEXT NOT NULL,
                from_user BOOLEAN DEFAULT TRUE,
                timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(usuario_id, msg_id, emoji)
            )
        ''')
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_arxbot_reactions_msg ON arxbot_reactions (usuario_id, msg_id)")

        # Tabla de uso de modelos (para stats/rate limiting)
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS arxbot_model_usage (
                id SERIAL PRIMARY KEY,
                usuario_id TEXT NOT NULL,
                model_id TEXT NOT NULL,
                provider TEXT NOT NULL,
                requests INTEGER DEFAULT 0,
                tokens INTEGER DEFAULT 0,
                errors INTEGER DEFAULT 0,
                quota_exhausted BOOLEAN DEFAULT FALSE,
                last_used TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(usuario_id, model_id)
            )
        ''')

        conn.commit()
        cursor.close()
    finally:
        conn.close()


# ============================================================
# INICIALIZACIÓN
# ============================================================
_init_arxbot_tables()


# ============================================================
# FUNCIONES DE APIS POR USUARIO
# ============================================================
def get_user_apis(usuario_id: str) -> List[UserAPIConfig]:
    """Obtiene las APIs configuradas por un usuario"""
    conn = _get_db()
    try:
        cursor = conn.cursor()
        cursor.execute('''
            SELECT id, usuario_id, name, base_url, api_key, enabled
            FROM arxbot_apis
            WHERE usuario_id = %s AND enabled = TRUE
            ORDER BY id
        ''', (usuario_id,))
        rows = cursor.fetchall()
        cursor.close()
        return [UserAPIConfig(**dict(r)) for r in rows]
    finally:
        conn.close()


def add_user_api(usuario_id: str, name: str, base_url: str, api_key: str) -> bool:
    """Añade una API para un usuario (máx 3 por proveedor)"""
    apis = get_user_apis(usuario_id)
    provider_count = sum(1 for a in apis if a.name.lower() == name.lower())
    if provider_count >= 3:
        return False

    conn = _get_db()
    try:
        cursor = conn.cursor()
        cursor.execute('''
            INSERT INTO arxbot_apis (usuario_id, name, base_url, api_key, enabled)
            VALUES (%s, %s, %s, %s, TRUE)
        ''', (usuario_id, name, base_url, api_key))
        conn.commit()
        cursor.close()
        _invalidate_user_cache(usuario_id)
        return True
    finally:
        conn.close()


def remove_user_api(usuario_id: str, api_id: int) -> bool:
    """Elimina una API del usuario"""
    conn = _get_db()
    try:
        cursor = conn.cursor()
        cursor.execute('DELETE FROM arxbot_apis WHERE id = %s AND usuario_id = %s', (api_id, usuario_id))
        deleted = cursor.rowcount > 0
        conn.commit()
        cursor.close()
        if deleted:
            _invalidate_user_cache(usuario_id)
        return deleted
    finally:
        conn.close()


def _discover_models_for_user(usuario_id: str) -> List[ModelInfo]:
    """Descubre modelos gratuitos de las APIs del usuario y los clasifica en tiers"""
    apis = get_user_apis(usuario_id)
    models = []

    for api in apis:
        try:
            headers = {"Authorization": f"Bearer {api.api_key}"}
            resp = requests.get(f"{api.base_url}/models", headers=headers, timeout=10)
            if resp.status_code != 200:
                continue

            data = resp.json()
            models_data = data.get("data", data)

            free_models = []
            for m in models_data:
                model_id = m.get("id") or m.get("name")
                if not model_id:
                    continue

                pricing = m.get("pricing", {})
                prompt_price = float(pricing.get("prompt", 0) or 0)
                completion_price = float(pricing.get("completion", 0) or 0)
                is_free = (prompt_price == 0 and completion_price == 0) or \
                          "free" in model_id.lower() or \
                          m.get("free", False)

                if not is_free:
                    continue

                free_models.append({
                    "id": model_id,
                    "name": m.get("name", model_id),
                    "provider": api.name.lower(),
                    "context": m.get("context_length", 4096)
                })

            free_models.sort(key=lambda x: x["context"], reverse=True)
            n = len(free_models)
            if n == 0:
                continue

            per_tier = max(1, n // 3)
            for i, fm in enumerate(free_models):
                if i < per_tier:
                    tier = ModelTier.TIER_1
                    effort = EffortLevel.HIGH
                elif i < per_tier * 2:
                    tier = ModelTier.TIER_2
                    effort = EffortLevel.MEDIUM
                else:
                    tier = ModelTier.TIER_3
                    effort = EffortLevel.LOW

                models.append(ModelInfo(
                    id=fm["id"],
                    name=fm["name"],
                    provider=fm["provider"],
                    tier=tier,
                    effort=effort,
                    is_free=True
                ))

        except Exception as e:
            print(f"[ArxBot] Error descubriendo modelos de {api.name} para {usuario_id}: {e}")

    return models


def get_user_models(usuario_id: str) -> List[ModelInfo]:
    """Obtiene modelos del usuario (con cache)"""
    with _cache_lock:
        if usuario_id not in _user_models_cache:
            _user_models_cache[usuario_id] = _discover_models_for_user(usuario_id)
        return _user_models_cache[usuario_id]


def _invalidate_user_cache(usuario_id: str):
    with _cache_lock:
        _user_models_cache.pop(usuario_id, None)
        _user_config_cache.pop(usuario_id, None)


# ============================================================
# CONFIGURACIÓN POR USUARIO
# ============================================================
def get_user_config(usuario_id: str) -> ChatbotConfig:
    with _cache_lock:
        if usuario_id not in _user_config_cache:
            conn = _get_db()
            try:
                cursor = conn.cursor()
                cursor.execute('''
                    SELECT name, max_words, auto_reaction_probability, file_gen_enabled
                    FROM arxbot_config WHERE usuario_id = %s
                ''', (usuario_id,))
                row = cursor.fetchone()
                cursor.close()
                if row:
                    _user_config_cache[usuario_id] = ChatbotConfig(
                        name=row['name'],
                        max_words=row['max_words'],
                        auto_reaction_probability=row['auto_reaction_probability'],
                        file_gen_enabled=row['file_gen_enabled']
                    )
                else:
                    _user_config_cache[usuario_id] = ChatbotConfig()
            finally:
                conn.close()
        return _user_config_cache[usuario_id]


def update_user_config(usuario_id: str, **kwargs):
    allowed = ['name', 'max_words', 'auto_reaction_probability', 'file_gen_enabled']
    updates = {k: v for k, v in kwargs.items() if k in allowed}

    if 'max_words' in updates:
        updates['max_words'] = max(100, int(updates['max_words']))
    if 'auto_reaction_probability' in updates:
        updates['auto_reaction_probability'] = max(0.0, min(1.0, float(updates['auto_reaction_probability'])))

    conn = _get_db()
    try:
        cursor = conn.cursor()
        # Upsert
        set_clause = ', '.join([f"{k} = %s" for k in updates.keys()])
        values = list(updates.values()) + [usuario_id]
        cursor.execute(f'''
            INSERT INTO arxbot_config (usuario_id, {', '.join(updates.keys())})
            VALUES ({', '.join(['%s'] * (len(updates) + 1))})
            ON CONFLICT (usuario_id) DO UPDATE SET {set_clause}, updated_at = CURRENT_TIMESTAMP
        ''', values)
        conn.commit()
        cursor.close()
        _invalidate_user_cache(usuario_id)
    finally:
        conn.close()


# ============================================================
# SELECCIÓN DE MODELO CON FALLBACK
# ============================================================
def select_best_model(usuario_id: str, preferred_tier: ModelTier = ModelTier.TIER_1,
                       preferred_effort: EffortLevel = EffortLevel.MEDIUM) -> Optional[ModelInfo]:
    models = get_user_models(usuario_id)

    # Obtener estado de cuota de BD
    conn = _get_db()
    try:
        cursor = conn.cursor()
        cursor.execute('''
            SELECT model_id, quota_exhausted, error_count
            FROM arxbot_model_usage
            WHERE usuario_id = %s
        ''', (usuario_id,))
        usage_data = {row['model_id']: row for row in cursor.fetchall()}
        cursor.close()
    finally:
        conn.close()

    # Aplicar estado de BD a modelos en memoria
    for m in models:
        if m.id in usage_data:
            m.quota_exhausted = usage_data[m.id]['quota_exhausted']
            m.error_count = usage_data[m.id]['error_count']

    tiers_order = [preferred_tier]
    if preferred_tier != ModelTier.TIER_2:
        tiers_order.append(ModelTier.TIER_2)
    tiers_order.append(ModelTier.TIER_3)

    efforts_order = [preferred_effort]
    for e in EffortLevel:
        if e not in efforts_order:
            efforts_order.append(e)

    for tier in tiers_order:
        for effort in efforts_order:
            candidates = [m for m in models
                          if m.tier == tier and m.effort == effort
                          and not m.quota_exhausted and m.error_count < 3]
            if candidates:
                candidates.sort(key=lambda m: m.last_used)
                return candidates[0]

    return None


def mark_model_used(usuario_id: str, model_id: str):
    with _cache_lock:
        for m in _user_models_cache.get(usuario_id, []):
            if m.id == model_id:
                m.last_used = time.time()
                break

    conn = _get_db()
    try:
        cursor = conn.cursor()
        cursor.execute('''
            INSERT INTO arxbot_model_usage (usuario_id, model_id, provider, last_used)
            VALUES (%s, %s, (SELECT provider FROM arxbot_apis WHERE usuario_id = %s AND api_key IN
                (SELECT api_key FROM arxbot_apis WHERE usuario_id = %s LIMIT 1)), %s)
            ON CONFLICT (usuario_id, model_id) DO UPDATE SET last_used = %s
        ''', (usuario_id, model_id, usuario_id, usuario_id, time.time(), time.time()))
        conn.commit()
        cursor.close()
    finally:
        conn.close()


def set_model_quota_exhausted(usuario_id: str, model_id: str, exhausted: bool = True):
    with _cache_lock:
        for m in _user_models_cache.get(usuario_id, []):
            if m.id == model_id:
                m.quota_exhausted = exhausted
                break

    conn = _get_db()
    try:
        cursor = conn.cursor()
        cursor.execute('''
            INSERT INTO arxbot_model_usage (usuario_id, model_id, provider, quota_exhausted)
            VALUES (%s, %s, 'unknown', %s)
            ON CONFLICT (usuario_id, model_id) DO UPDATE SET quota_exhausted = %s
        ''', (usuario_id, model_id, exhausted, exhausted))
        conn.commit()
        cursor.close()
    finally:
        conn.close()


def record_model_usage(usuario_id: str, model_id: str, tokens: int = 0, error: bool = False):
    conn = _get_db()
    try:
        cursor = conn.cursor()
        cursor.execute('''
            INSERT INTO arxbot_model_usage (usuario_id, model_id, provider, requests, tokens, errors)
            VALUES (%s, %s, 'unknown', 1, %s, %s)
            ON CONFLICT (usuario_id, model_id) DO UPDATE SET
                requests = arxbot_model_usage.requests + 1,
                tokens = arxbot_model_usage.tokens + %s,
                errors = arxbot_model_usage.errors + %s
        ''', (usuario_id, model_id, tokens, 1 if error else 0, tokens, 1 if error else 0))
        conn.commit()
        cursor.close()
    finally:
        conn.close()


# ============================================================
# LLAMADA A LA API
# ============================================================
def call_model(usuario_id: str, model: ModelInfo, messages: List[Dict], **kwargs) -> Dict:
    # Buscar la API del usuario que corresponde al provider
    apis = get_user_apis(usuario_id)
    api = next((a for a in apis if a.name.lower() == model.provider), None)
    if not api:
        raise ValueError(f"API no encontrada para {model.provider}")

    headers = {
        "Authorization": f"Bearer {api.api_key}",
        "Content-Type": "application/json"
    }

    payload = {
        "model": model.id,
        "messages": messages,
        "temperature": kwargs.get("temperature", 0.7),
        "max_tokens": kwargs.get("max_tokens", 2048),
    }

    if model.effort == EffortLevel.HIGH:
        payload["max_tokens"] = kwargs.get("max_tokens", 4096)
    elif model.effort == EffortLevel.LOW:
        payload["max_tokens"] = min(kwargs.get("max_tokens", 2048), 1024)

    resp = requests.post(f"{api.base_url}/chat/completions",
                         headers=headers, json=payload, timeout=60)

    if resp.status_code == 429:
        set_model_quota_exhausted(usuario_id, model.id, True)
        raise RuntimeError("QUOTA_EXHAUSTED")

    if resp.status_code >= 400:
        record_model_usage(usuario_id, model.id, error=True)
        raise RuntimeError(f"API_ERROR_{resp.status_code}: {resp.text[:200]}")

    data = resp.json()
    content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
    usage = data.get("usage", {})
    total_tokens = usage.get("total_tokens", 0)

    record_model_usage(usuario_id, model.id, tokens=total_tokens)
    mark_model_used(usuario_id, model.id)

    return {
        "content": content,
        "model": model.id,
        "provider": model.provider,
        "tier": model.tier.value,
        "effort": model.effort.value,
        "tokens": total_tokens
    }


def generate_response(usuario_id: str, user_message: str,
                       preferred_tier: ModelTier = ModelTier.TIER_1,
                       preferred_effort: EffortLevel = EffortLevel.MEDIUM) -> Dict:
    history = get_recent_history(usuario_id, max_tokens=8000)
    messages = history + [{"role": "user", "content": user_message}]

    max_attempts = 9
    attempts = 0
    last_error = None

    while attempts < max_attempts:
        model = select_best_model(usuario_id, preferred_tier, preferred_effort)
        if not model:
            break

        try:
            result = call_model(usuario_id, model, messages)
            result["fallback_used"] = attempts > 0
            return result
        except RuntimeError as e:
            last_error = str(e)
            if "QUOTA_EXHAUSTED" in str(e):
                attempts += 1
                continue
            elif "API_ERROR" in str(e):
                attempts += 1
                continue
            else:
                raise

    return {
        "content": f"⚠️ Todos los modelos disponibles han fallado o agotado cuota. Último error: {last_error}",
        "model": None, "provider": None, "tier": None, "effort": None,
        "tokens": 0, "error": True
    }


# ============================================================
# HISTORIAL Y MEMORIA (POR USUARIO EN BD)
# ============================================================
def add_message(usuario_id: str, role: str, content: str, msg_id: Optional[str] = None,
                model_info: Optional[Dict] = None, metadata: Optional[Dict] = None) -> str:
    import uuid
    if msg_id is None:
        msg_id = str(uuid.uuid4())[:8]

    conn = _get_db()
    try:
        cursor = conn.cursor()
        cursor.execute('''
            INSERT INTO arxbot_history (usuario_id, role, content, model_info, metadata)
            VALUES (%s, %s, %s, %s, %s)
        ''', (usuario_id, role, content, json.dumps(model_info) if model_info else None,
              json.dumps(metadata) if metadata else None))
        conn.commit()
        cursor.close()
    finally:
        conn.close()

    _enforce_word_limit(usuario_id)
    return msg_id


def _enforce_word_limit(usuario_id: str):
    config = get_user_config(usuario_id)
    limit = config.max_words

    conn = _get_db()
    try:
        cursor = conn.cursor()
        cursor.execute('''
            SELECT id, content FROM arxbot_history
            WHERE usuario_id = %s
            ORDER BY timestamp ASC
        ''', (usuario_id,))
        rows = cursor.fetchall()
        cursor.close()

        total = sum(len(r['content'].split()) for r in rows)
        for row in rows:
            if total <= limit:
                break
            cursor = conn.cursor()
            cursor.execute('DELETE FROM arxbot_history WHERE id = %s', (row['id'],))
            conn.commit()
            cursor.close()
            total -= len(row['content'].split())
    finally:
        conn.close()


def get_recent_history(usuario_id: str, max_tokens: int = 8000) -> List[Dict]:
    max_words = int(max_tokens * 0.75)

    conn = _get_db()
    try:
        cursor = conn.cursor()
        cursor.execute('''
            SELECT role, content FROM arxbot_history
            WHERE usuario_id = %s
            ORDER BY timestamp DESC
        ''', (usuario_id,))
        rows = cursor.fetchall()
        cursor.close()

        result = []
        words = 0
        for row in reversed(rows):
            w = len(row['content'].split())
            if words + w > max_words:
                break
            result.insert(0, {"role": row['role'], "content": row['content']})
            words += w
        return result
    finally:
        conn.close()


def get_full_history(usuario_id: str, limit: int = 100) -> List[Dict]:
    conn = _get_db()
    try:
        cursor = conn.cursor()
        cursor.execute('''
            SELECT id, role, content, model_info, metadata, timestamp
            FROM arxbot_history
            WHERE usuario_id = %s
            ORDER BY timestamp DESC
            LIMIT %s
        ''', (usuario_id, limit))
        rows = cursor.fetchall()
        cursor.close()

        result = []
        for row in reversed(rows):
            result.append({
                "id": row['id'],
                "role": row['role'],
                "content": row['content'],
                "model": row['model_info'],
                "metadata": row['metadata'] or {},
                "timestamp": row['timestamp'].timestamp() if row['timestamp'] else 0
            })
        return result
    finally:
        conn.close()


def clear_history(usuario_id: str):
    conn = _get_db()
    try:
        cursor = conn.cursor()
        cursor.execute('DELETE FROM arxbot_history WHERE usuario_id = %s', (usuario_id,))
        cursor.execute('DELETE FROM arxbot_reactions WHERE usuario_id = %s', (usuario_id,))
        conn.commit()
        cursor.close()
    finally:
        conn.close()


def get_word_count(usuario_id: str) -> int:
    conn = _get_db()
    try:
        cursor = conn.cursor()
        cursor.execute('SELECT content FROM arxbot_history WHERE usuario_id = %s', (usuario_id,))
        rows = cursor.fetchall()
        cursor.close()
        return sum(len(r['content'].split()) for r in rows)
    finally:
        conn.close()


# ============================================================
# REACCIONES
# ============================================================
VALID_REACTIONS = ["👍", "👎", "❤️", "😂", "😮", "😢", "😡", "🎉", "🤔", "👀"]

def add_reaction(usuario_id: str, msg_id: str, emoji: str, from_user: bool = True) -> bool:
    if emoji not in VALID_REACTIONS:
        return False
    conn = _get_db()
    try:
        cursor = conn.cursor()
        cursor.execute('''
            INSERT INTO arxbot_reactions (usuario_id, msg_id, emoji, from_user)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (usuario_id, msg_id, emoji) DO NOTHING
        ''', (usuario_id, msg_id, emoji, from_user))
        conn.commit()
        cursor.close()
        return True
    finally:
        conn.close()


def remove_reaction(usuario_id: str, msg_id: str, emoji: str) -> bool:
    conn = _get_db()
    try:
        cursor = conn.cursor()
        cursor.execute('DELETE FROM arxbot_reactions WHERE usuario_id = %s AND msg_id = %s AND emoji = %s',
                       (usuario_id, msg_id, emoji))
        deleted = cursor.rowcount > 0
        conn.commit()
        cursor.close()
        return deleted
    finally:
        conn.close()


def get_reactions(usuario_id: str, msg_id: str) -> List[str]:
    conn = _get_db()
    try:
        cursor = conn.cursor()
        cursor.execute('SELECT emoji FROM arxbot_reactions WHERE usuario_id = %s AND msg_id = %s',
                       (usuario_id, msg_id))
        rows = cursor.fetchall()
        cursor.close()
        return [r['emoji'] for r in rows]
    finally:
        conn.close()


def bot_auto_react(usuario_id: str, msg_id: str) -> Optional[str]:
    import random
    config = get_user_config(usuario_id)
    if random.random() < config.auto_reaction_probability:
        emoji = random.choice(VALID_REACTIONS)
        add_reaction(usuario_id, msg_id, emoji, from_user=False)
        return emoji
    return None


# ============================================================
# GENERACIÓN DE ARCHIVOS
# ============================================================
def generate_file(content: str, filename: str, mime: str = "text/plain") -> Dict:
    import base64
    b64 = base64.b64encode(content.encode("utf-8")).decode("ascii")
    return {"filename": filename, "mime": mime, "data": b64, "size": len(content)}


# ============================================================
# ESTADO / DEBUG
# ============================================================
def get_user_status(usuario_id: str) -> Dict:
    config = get_user_config(usuario_id)
    models = get_user_models(usuario_id)
    apis = get_user_apis(usuario_id)
    word_count = get_word_count(usuario_id)

    # Obtener uso de BD
    conn = _get_db()
    try:
        cursor = conn.cursor()
        cursor.execute('SELECT * FROM arxbot_model_usage WHERE usuario_id = %s', (usuario_id,))
        usage_rows = cursor.fetchall()
        cursor.close()
        usage = {row['model_id']: dict(row) for row in usage_rows}
    finally:
        conn.close()

    return {
        "config": asdict(config),
        "apis": [asdict(a) for a in apis],
        "models": [asdict(m) for m in models],
        "history_messages": len(get_full_history(usuario_id, 1000)),
        "history_words": word_count,
        "word_limit": config.max_words,
        "usage": usage
    }


def reset_user_data(usuario_id: str):
    conn = _get_db()
    try:
        cursor = conn.cursor()
        cursor.execute('DELETE FROM arxbot_history WHERE usuario_id = %s', (usuario_id,))
        cursor.execute('DELETE FROM arxbot_reactions WHERE usuario_id = %s', (usuario_id,))
        cursor.execute('DELETE FROM arxbot_model_usage WHERE usuario_id = %s', (usuario_id,))
        conn.commit()
        cursor.close()
    finally:
        conn.close()
    _invalidate_user_cache(usuario_id)