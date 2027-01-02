"""
ArxBot — Chatbot integrado estilo WhatsApp Web (Meta)
- Configuración de APIs: NVIDIA y OpenRouter (máx 3 cada una)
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


# ============================================================
# CONFIGURACIÓN
# ============================================================
class ModelTier(Enum):
    TIER_1 = 1  # Alto (mejores modelos)
    TIER_2 = 2  # Medio
    TIER_3 = 3  # Bajo (fallback)


class EffortLevel(Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


@dataclass
class ModelInfo:
    id: str
    name: str
    provider: str  # "nvidia" | "openrouter"
    tier: ModelTier
    effort: EffortLevel
    is_free: bool = True
    quota_exhausted: bool = False
    last_used: float = 0
    error_count: int = 0


@dataclass
class APIConfig:
    name: str  # "NVIDIA" | "OpenRouter"
    base_url: str
    api_key: str
    enabled: bool = True
    max_models: int = 3  # máx 3 modelos por API


@dataclass
class ChatbotConfig:
    name: str = "Arxechat"
    max_words: int = 5000
    auto_reaction_probability: float = 0.15  # 15% reaccionar a mensaje usuario
    file_gen_enabled: bool = True


# ============================================================
# ESTADO GLOBAL (en memoria, persistir en BD si se desea)
# ============================================================
_config = ChatbotConfig()
_api_configs: List[APIConfig] = []
_models: List[ModelInfo] = []
_chat_history: List[Dict[str, Any]] = []  # mensajes completos
_reactions: Dict[str, List[str]] = {}      # msg_id -> [emojis]
_model_usage: Dict[str, Dict] = {}         # model_id -> {requests, tokens, errors}
_lock = threading.RLock()


# ============================================================
# INICIALIZACIÓN / CONFIG
# ============================================================
def init_from_env():
    """Lee variables de entorno y popula _api_configs y _models"""
    global _api_configs, _models

    # NVIDIA
    nvidia_key = os.environ.get("NVIDIA_API_KEY", "").strip()
    if nvidia_key:
        _api_configs.append(APIConfig(
            name="NVIDIA",
            base_url="https://integrate.api.nvidia.com/v1",
            api_key=nvidia_key,
            enabled=True,
            max_models=3
        ))

    # OpenRouter
    or_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if or_key:
        _api_configs.append(APIConfig(
            name="OpenRouter",
            base_url="https://openrouter.ai/api/v1",
            api_key=or_key,
            enabled=True,
            max_models=3
        ))

    # Descubrir modelos disponibles (solo gratuitos)
    _discover_models()


def _discover_models():
    """Llama a /models de cada API, filtra gratuitos y clasifica en tiers"""
    global _models
    _models = []

    for api in _api_configs:
        if not api.enabled or not api.api_key:
            continue

        try:
            headers = {"Authorization": f"Bearer {api.api_key}"}
            resp = requests.get(f"{api.base_url}/models", headers=headers, timeout=10)
            if resp.status_code != 200:
                continue

            data = resp.json()
            models_data = data.get("data", data)  # OpenRouter usa 'data', NVIDIA similar

            free_models = []
            for m in models_data:
                model_id = m.get("id") or m.get("name")
                if not model_id:
                    continue

                # Heurística: gratuito si pricing es 0 o "free" en nombre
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

            # Ordenar por context length (proxy de capacidad) y repartir en 3 tiers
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

                _models.append(ModelInfo(
                    id=fm["id"],
                    name=fm["name"],
                    provider=fm["provider"],
                    tier=tier,
                    effort=effort,
                    is_free=True
                ))

        except Exception as e:
            print(f"[ArxBot] Error descubriendo modelos de {api.name}: {e}")


def get_config() -> ChatbotConfig:
    with _lock:
        return _config


def update_config(**kwargs):
    with _lock:
        for k, v in kwargs.items():
            if hasattr(_config, k):
                setattr(_config, k, v)


def get_api_configs() -> List[Dict]:
    with _lock:
        return [asdict(a) for a in _api_configs]


def add_api_config(name: str, base_url: str, api_key: str) -> bool:
    """Añade nueva API (máx 3 por proveedor)"""
    with _lock:
        count = sum(1 for a in _api_configs if a.name.lower() == name.lower())
        if count >= 3:
            return False
        _api_configs.append(APIConfig(name=name, base_url=base_url, api_key=api_key))
        _discover_models()
        return True


def remove_api_config(name: str, index: int = 0):
    with _lock:
        matches = [i for i, a in enumerate(_api_configs) if a.name.lower() == name.lower()]
        if index < len(matches):
            _api_configs.pop(matches[index])
            _discover_models()


def get_models_by_tier(tier: ModelTier) -> List[ModelInfo]:
    with _lock:
        return [m for m in _models if m.tier == tier and not m.quota_exhausted]


def get_all_models() -> List[Dict]:
    with _lock:
        return [asdict(m) for m in _models]


def set_model_quota_exhausted(model_id: str, exhausted: bool = True):
    with _lock:
        for m in _models:
            if m.id == model_id:
                m.quota_exhausted = exhausted
                break


def record_model_usage(model_id: str, tokens: int = 0, error: bool = False):
    with _lock:
        if model_id not in _model_usage:
            _model_usage[model_id] = {"requests": 0, "tokens": 0, "errors": 0}
        _model_usage[model_id]["requests"] += 1
        _model_usage[model_id]["tokens"] += tokens
        if error:
            _model_usage[model_id]["errors"] += 1


# ============================================================
# SELECCIÓN DE MODELO CON FALLBACK
# ============================================================
def select_best_model(preferred_tier: ModelTier = ModelTier.TIER_1,
                       preferred_effort: EffortLevel = EffortLevel.MEDIUM) -> Optional[ModelInfo]:
    """
    Selecciona el mejor modelo disponible:
    1. Tier preferido, effort preferido
    2. Tier preferido, otro effort
    3. Tier siguiente, effort preferido
    4. Tier siguiente, otro effort
    5. Tier 3, cualquier effort
    """
    with _lock:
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
                candidates = [m for m in _models
                              if m.tier == tier and m.effort == effort
                              and not m.quota_exhausted and m.error_count < 3]
                if candidates:
                    # Round-robin simple: el menos usado recientemente
                    candidates.sort(key=lambda m: m.last_used)
                    return candidates[0]

    return None


def mark_model_used(model_id: str):
    with _lock:
        for m in _models:
            if m.id == model_id:
                m.last_used = time.time()
                break


# ============================================================
# LLAMADA A LA API (con reintentos y fallback automático)
# ============================================================
def call_model(model: ModelInfo, messages: List[Dict], **kwargs) -> Dict:
    """Llama al modelo; si falla por cuota, marca exhausted y lanza excepción para fallback"""
    api = next((a for a in _api_configs if a.name.lower() == model.provider), None)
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

    # Esfuerzo: algunos proveedores usan 'reasoning_effort' o parámetros extra
    if model.effort == EffortLevel.HIGH:
        payload["max_tokens"] = kwargs.get("max_tokens", 4096)
    elif model.effort == EffortLevel.LOW:
        payload["max_tokens"] = min(kwargs.get("max_tokens", 2048), 1024)

    resp = requests.post(f"{api.base_url}/chat/completions",
                         headers=headers, json=payload, timeout=60)

    if resp.status_code == 429:
        # Cuota agotada
        set_model_quota_exhausted(model.id, True)
        raise RuntimeError("QUOTA_EXHAUSTED")

    if resp.status_code >= 400:
        with _lock:
            for m in _models:
                if m.id == model.id:
                    m.error_count += 1
                    break
        raise RuntimeError(f"API_ERROR_{resp.status_code}: {resp.text[:200]}")

    data = resp.json()
    content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
    usage = data.get("usage", {})
    total_tokens = usage.get("total_tokens", 0)

    record_model_usage(model.id, tokens=total_tokens)
    mark_model_used(model.id)

    return {
        "content": content,
        "model": model.id,
        "provider": model.provider,
        "tier": model.tier.value,
        "effort": model.effort.value,
        "tokens": total_tokens
    }


def generate_response(user_message: str,
                       preferred_tier: ModelTier = ModelTier.TIER_1,
                       preferred_effort: EffortLevel = EffortLevel.MEDIUM) -> Dict:
    """
    Genera respuesta con fallback automático entre modelos/tiers.
    Devuelve dict con contenido, modelo usado, metadatos.
    """
    # Construir mensajes con historial (últimos N que quepan en contexto)
    history = get_recent_history(max_tokens=8000)
    messages = history + [{"role": "user", "content": user_message}]

    max_attempts = 9  # 3 tiers × 3 modelos máx
    attempts = 0
    last_error = None

    while attempts < max_attempts:
        model = select_best_model(preferred_tier, preferred_effort)
        if not model:
            break

        try:
            result = call_model(model, messages)
            result["fallback_used"] = attempts > 0
            return result
        except RuntimeError as e:
            last_error = str(e)
            if "QUOTA_EXHAUSTED" in str(e):
                # El modelo ya marcado exhausted; select_best_model no lo volverá a elegir
                attempts += 1
                continue
            elif "API_ERROR" in str(e):
                attempts += 1
                continue
            else:
                raise

    # Si llegamos aquí, todos fallaron
    return {
        "content": f"⚠️ Todos los modelos disponibles han fallado o agotado cuota. Último error: {last_error}",
        "model": None,
        "provider": None,
        "tier": None,
        "effort": None,
        "tokens": 0,
        "error": True
    }


# ============================================================
# HISTORIAL Y MEMORIA
# ============================================================
def add_message(role: str, content: str, msg_id: Optional[str] = None,
                model_info: Optional[Dict] = None, metadata: Optional[Dict] = None) -> str:
    """Añade mensaje al historial, aplica límite de palabras"""
    import uuid
    if msg_id is None:
        msg_id = str(uuid.uuid4())[:8]

    msg = {
        "id": msg_id,
        "role": role,  # "user" | "assistant" | "system"
        "content": content,
        "timestamp": time.time(),
        "model": model_info,
        "metadata": metadata or {}
    }

    with _lock:
        _chat_history.append(msg)
        _enforce_word_limit()

    return msg_id


def _enforce_word_limit():
    """Elimina mensajes más antiguos hasta estar bajo max_words"""
    limit = _config.max_words
    total = sum(len(m["content"].split()) for m in _chat_history)

    while total > limit and len(_chat_history) > 1:
        removed = _chat_history.pop(0)
        total -= len(removed["content"].split())


def get_recent_history(max_tokens: int = 8000) -> List[Dict]:
    """Devuelve historial formateado para API (role, content) que quepa en max_tokens aprox"""
    with _lock:
        # Estimación burda: 1 token ≈ 0.75 palabras en español
        max_words = int(max_tokens * 0.75)
        result = []
        words = 0
        for msg in reversed(_chat_history):
            w = len(msg["content"].split())
            if words + w > max_words:
                break
            result.insert(0, {"role": msg["role"], "content": msg["content"]})
            words += w
        return result


def get_full_history() -> List[Dict]:
    with _lock:
        return list(_chat_history)


def clear_history():
    with _lock:
        _chat_history.clear()
        _reactions.clear()


def set_word_limit(limit: int):
    with _lock:
        _config.max_words = max(100, limit)
        _enforce_word_limit()


def get_word_count() -> int:
    with _lock:
        return sum(len(m["content"].split()) for m in _chat_history)


# ============================================================
# REACCIONES
# ============================================================
VALID_REACTIONS = ["👍", "👎", "❤️", "😂", "😮", "😢", "😡", "🎉", "🤔", "👀"]

def add_reaction(msg_id: str, emoji: str, from_user: bool = True) -> bool:
    if emoji not in VALID_REACTIONS:
        return False
    with _lock:
        if msg_id not in _reactions:
            _reactions[msg_id] = []
        if emoji not in _reactions[msg_id]:
            _reactions[msg_id].append(emoji)
        return True


def remove_reaction(msg_id: str, emoji: str) -> bool:
    with _lock:
        if msg_id in _reactions and emoji in _reactions[msg_id]:
            _reactions[msg_id].remove(emoji)
            return True
    return False


def get_reactions(msg_id: str) -> List[str]:
    with _lock:
        return list(_reactions.get(msg_id, []))


def bot_auto_react(msg_id: str) -> Optional[str]:
    """Bot reacciona aleatoriamente a mensaje de usuario"""
    import random
    if random.random() < _config.auto_reaction_probability:
        emoji = random.choice(VALID_REACTIONS)
        add_reaction(msg_id, emoji, from_user=False)
        return emoji
    return None


# ============================================================
# GENERACIÓN DE ARCHIVOS
# ============================================================
def generate_file(content: str, filename: str, mime: str = "text/plain") -> Dict:
    """Genera archivo descargable (el frontend maneja la descarga)"""
    import base64
    b64 = base64.b64encode(content.encode("utf-8")).decode("ascii")
    return {
        "filename": filename,
        "mime": mime,
        "data": b64,
        "size": len(content)
    }


# ============================================================
# ESTADO / DEBUG
# ============================================================
def get_status() -> Dict:
    with _lock:
        return {
            "config": asdict(_config),
            "apis": [asdict(a) for a in _api_configs],
            "models": [asdict(m) for m in _models],
            "history_messages": len(_chat_history),
            "history_words": get_word_count(),
            "word_limit": _config.max_words,
            "usage": dict(_model_usage)
        }


def reset_all():
    with _lock:
        _chat_history.clear()
        _reactions.clear()
        _model_usage.clear()
        for m in _models:
            m.quota_exhausted = False
            m.error_count = 0
            m.last_used = 0


# ============================================================
# INICIALIZACIÓN AL IMPORTAR
# ============================================================
init_from_env()