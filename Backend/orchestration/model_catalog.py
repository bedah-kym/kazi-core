"""
Frozen model catalog and selection helpers.

Single source of truth for the models the chatroom model picker offers, plus
the ``provider/model`` id convention shared by the picker UI, the REST API, and
the agent-loop per-room override.
"""
from dataclasses import dataclass
from typing import List, Optional, Tuple

from django.conf import settings

# Legacy cache key for the per-room model preference. The choice now lives on
# Chatroom.model_pref; this key is read once to carry a pre-migration choice
# over, then deleted.
MODEL_PREF_KEY = "model_pref:{room_id}"

# The longest reply asked of a model whose own limit is not known.
DEFAULT_MAX_OUTPUT = 4096


@dataclass(frozen=True)
class ModelInfo:
    provider: str
    model: str
    label: str
    tier: str  # "fast" | "high" | "vision"
    tool_calling: bool = True
    hears: bool = False  # takes the recording of a voice note, not only its words
    sees: bool = False  # takes pictures; set only after a real request with two pictures and a tool worked
    max_output: int = DEFAULT_MAX_OUTPUT  # the longest reply its provider documents, in tokens


# ``max_output`` was read on 2027-01-02 from each provider's own pages:
# - DeepSeek, api-docs.deepseek.com/quick_start/pricing: 384K. Its Flash model answers for both flash names here.
# - Anthropic, platform.claude.com/docs/en/about-claude/models/overview: 128K for Sonnet 4.6, 64K for Haiku 4.5.
# - OpenAI, developers.openai.com/api/docs/models/<model>: 128,000 for all three.
CATALOG: List[ModelInfo] = [
    ModelInfo("deepseek", "deepseek-v4-pro", "DeepSeek Pro", "high", max_output=384_000),
    ModelInfo("deepseek", "deepseek-v4-flash", "DeepSeek Flash", "fast", sees=True, max_output=384_000),
    ModelInfo("deepseek", "deepseek-v4-flash-vision-exp", "DeepSeek Flash Vision", "vision", sees=True, max_output=384_000),
    ModelInfo("anthropic", "claude-sonnet-4-6", "Claude Sonnet", "high", max_output=128_000),
    ModelInfo("anthropic", "claude-haiku-4-5-20251001", "Claude Haiku", "fast", max_output=64_000),
    ModelInfo("openai", "gpt-6.1-sol", "GPT-6.1 Sol", "high", sees=True, max_output=128_000),
    ModelInfo("openai", "gpt-6.3-astra", "GPT-6.3 Astra", "high", hears=True, sees=True, max_output=128_000),
    ModelInfo("openai", "gpt-6.1-terra", "GPT-6.1 Terra", "fast", sees=True, max_output=128_000),
    ModelInfo("huggingface", "meta-llama/Llama-3.1-8B-Instruct", "Llama 3.1 8B", "fast"),
]

# provider -> settings/env key that gates whether its models are offered.
_PROVIDER_KEYS = {
    "anthropic": "ANTHROPIC_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
    "huggingface": "HF_API_TOKEN",
    "openai": "OPENAI_API_KEY",
}

_PROVIDER_LABELS = {
    "deepseek": "DeepSeek",
    "anthropic": "Anthropic",
    "huggingface": "Hugging Face",
    "openai": "OpenAI",
}


def provider_configured(provider: str) -> bool:
    """True when the provider's API key is non-empty in settings/env."""
    key = _PROVIDER_KEYS.get(provider)
    if not key:
        return False
    return bool(str(getattr(settings, key, "") or "").strip())


def provider_label(provider: str) -> str:
    return _PROVIDER_LABELS.get(provider, provider)


def available_models() -> List[ModelInfo]:
    """Models whose provider key is configured — the "models you have" set."""
    return [info for info in CATALOG if provider_configured(info.provider)]


def model_id(info: ModelInfo) -> str:
    return f"{info.provider}/{info.model}"


def parse_model_id(value: str) -> Optional[Tuple[str, str]]:
    """Split "provider/model" into (provider, model), or None if malformed."""
    if not value or "/" not in value:
        return None
    provider, _, model = value.partition("/")
    provider = provider.strip()
    model = model.strip()
    if not provider or not model:
        return None
    return provider, model


def find_model(provider: str, model: str) -> Optional[ModelInfo]:
    for info in CATALOG:
        if info.provider == provider and info.model == model:
            return info
    return None


def max_output(provider: str, model: str) -> int:
    """The longest reply this model may be asked for, in tokens. A model that is not in the catalog gets a low limit."""
    info = find_model(provider, model)
    return info.max_output if info is not None else DEFAULT_MAX_OUTPUT


def pick(provider: str, tier: str) -> Optional[str]:
    """Return the model name for a provider/tier pairing, or None if absent."""
    for info in CATALOG:
        if info.provider == provider and info.tier == tier:
            return info.model
    return None


def model_pref_key(room_id) -> str:
    return MODEL_PREF_KEY.format(room_id=room_id)
