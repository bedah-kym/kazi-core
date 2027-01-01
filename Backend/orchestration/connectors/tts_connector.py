"""Text-to-speech connector (``generate_speech``).

Turns text into a voice note in the chat. Modality is a connector
choice, not a pipeline stage (v0.6 brief §4.2). The model is told that the
note is in the chat; it never gets the sound.

Provider-agnostic: the connector speaks the OpenAI-compatible ``/audio/speech``
shape (the de-facto standard that OpenAI, LocalAI, openedai-speech, Kokoro and
most self-hosted servers expose). Pick a provider with ``TTS_PROVIDER`` and
point ``TTS_URL`` at any compatible endpoint — including a self-hosted one — so
nothing is locked to OpenAI. ``TTS_API_KEY`` (or a provider-specific key like
``OPENAI_API_KEY``) supplies the credential when the endpoint needs one.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import os
from typing import Any, Dict, List, Optional

import httpx
from asgiref.sync import sync_to_async

from orchestration.base_connector import BaseConnector

logger = logging.getLogger(__name__)

_VALID_FORMATS = {"mp3", "opus", "aac", "flac", "wav", "pcm"}

# name -> defaults. ``credential`` is the per-provider key name; ``requires_key``
# is False for self-hosted endpoints that need no auth.
_PROVIDERS: Dict[str, Dict[str, Any]] = {
    "openai": {
        "url": "https://api.openai.com/v1/audio/speech",
        "model": "gpt-4o-mini-tts",
        "voice": "alloy",
        "credential": "OPENAI_API_KEY",
        "requires_key": True,
    },
    # Any OpenAI-compatible server (self-hosted Llama/Kokoro/LocalAI/…).
    "openai_compatible": {
        "url": "",
        "model": "tts-1",
        "voice": "alloy",
        "credential": None,
        "requires_key": False,
    },
}


_REFUSALS = {
    404: ("model_missing", (
        "The voice service does not have the model {model!r}, or its address is wrong. Set TTS_MODEL, "
        "or use another service with TTS_PROVIDER=openai_compatible, TTS_URL and TTS_MODEL."
    )),
    429: ("limit_reached", "The voice service's limit is reached. Try again later."),
}


# A busy or restarting service gets this many seconds before each new try.
_RETRY_PAUSES = (0.5, 1.5)


async def _post(url: str, headers: Dict[str, str], payload: Dict[str, Any]) -> httpx.Response:
    async with httpx.AsyncClient(timeout=60.0) as client:
        for pause in _RETRY_PAUSES:
            try:
                response = await client.post(url, headers=headers, json=payload)
                if response.status_code != 429 and response.status_code < 500:
                    return response
            except httpx.ConnectError:
                pass
            await asyncio.sleep(pause)
        return await client.post(url, headers=headers, json=payload)


def _error(reason: str, message: str) -> Dict[str, Any]:
    return {"status": "error", "message": message, "reason": reason}


def _env_setting(name: str, default: Any = None) -> Any:
    """The environment first, then Django settings, as ``get_credential`` does."""
    value = os.environ.get(name)
    if value:
        return value
    try:
        from django.conf import settings
        return getattr(settings, name, default)
    except Exception:
        return default


class TTSConnector(BaseConnector):
    name = "tts"
    version = "1.0.0"
    actions = ["generate_speech"]
    # Credentials are resolved per provider inside execute() so a keyless
    # self-hosted endpoint still registers.
    required_credentials: List[str] = []

    def get_action_catalog_entries(self) -> List[Dict[str, Any]]:
        return [
            {
                "action": "generate_speech",
                "aliases": ["speak", "text_to_speech", "tts", "sing"],
                "service": "voice",
                "description": (
                    "Put a voice note in this chat: the text read aloud, with its words shown under the "
                    "player. Prefer this when the user asks you to sing, speak, or play something aloud."
                ),
                "params": {
                    "text": {"type": "string", "required": True, "description": "The words to speak or sing."},
                    "voice": {"type": "string", "required": False, "description": "Voice name (defaults to the configured voice)."},
                    "format": {"type": "string", "required": False, "description": "Audio format: mp3 (default), opus or wav."},
                },
                "return_description": "Says whether the voice note is in the chat, with its message id, format and size.",
                "risk_level": "low",
                "confirmation_policy": "never",
                "capability_gate": "allow_voice",
                "mutates_state": True, "reaches": "room",
                "postcondition": {"kind": "record", "target": ["text"]},
            }
        ]

    def _resolve_provider(self) -> Dict[str, Any]:
        """Return the resolved provider config or an error dict."""
        name = str(_env_setting("TTS_PROVIDER", "openai") or "openai").strip().lower()
        spec = _PROVIDERS.get(name)
        if not spec:
            supported = ", ".join(sorted(_PROVIDERS))
            return {"error": f"Unknown TTS provider {name!r}; supported: {supported}."}

        url = str(_env_setting("TTS_URL", "") or spec["url"])
        if not url:
            return {"error": f"TTS provider {name!r} needs TTS_URL (no built-in endpoint)."}

        key: Optional[str] = self.get_credential("TTS_API_KEY")
        # The provider's own key goes to the provider's own address only.
        if not key and spec["credential"] and url == spec["url"]:
            key = self.get_credential(spec["credential"])
        if spec["requires_key"] and not key:
            return {"error": "Voice is not configured (no TTS API key). A server without a key needs TTS_PROVIDER=openai_compatible."}

        return {
            "name": name,
            "url": url,
            "key": key,
            "model": str(_env_setting("TTS_MODEL", "") or spec["model"]),
            "voice": str(_env_setting("TTS_VOICE", "") or spec["voice"]),
        }

    def is_set_up(self) -> bool:
        return "error" not in self._resolve_provider()

    async def execute(self, parameters: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        action = parameters.get("action", "generate_speech")
        if action != "generate_speech":
            return {"status": "error", "message": f"Unknown action: {action}"}

        from chatbot.kazi_voice import EXTENSIONS, NoSuchRoom, chat_of_workflow, post_voice_note, words_to_say
        from orchestration.reply_addresses import how_to_hide

        room_id, user_id = context.get("room_id"), context.get("user_id")
        if not room_id and user_id:
            try:
                room_id = await sync_to_async(chat_of_workflow)(context.get("workflow"), user_id)
            except Exception as exc:
                logger.error("Chat of a workflow not found: %s", type(exc).__name__)
                return _error("no_chat", "The chat for the voice note could not be looked up, so none was made.")
        if not room_id or not user_id:
            return _error("no_chat", "There is no chat to put the voice note in, so none was made.")

        # Here and not at the top: a run of a schedule has no room in its context, and its owner is the one who asks.
        hide, _ = await how_to_hide({"room_id": room_id, "user_id": user_id})
        words = words_to_say(parameters.get("text"), hide)
        kind = str(parameters.get("format") or "mp3").lower()
        speech = await self.make_speech({**parameters, "text": words, "format": kind if kind in EXTENSIONS else "mp3"})
        if speech["status"] != "success":
            return speech
        made = speech["data"]
        audio = base64.b64decode(made.pop("audio_base64"))
        try:
            message = await sync_to_async(post_voice_note)(
                room_id, user_id, words, audio, made["format"])
        except NoSuchRoom:
            return _error("no_chat", "The person is not in this chat any more, so the voice note was not sent.")
        except Exception as exc:
            logger.error("Voice note made but not posted: %s", type(exc).__name__)
            return _error("not_delivered", "The voice note was made, but it could not be put in the chat. The person did not get it.")
        told = "The voice note is in the chat, with its words under it. Whether it was played is not known."
        if words != str(parameters["text"]).strip():
            if "[REDACTED SECRET]" in words:
                told += " A secret in the text was left out: it was neither said nor shown."
            if "[REDACTED EMAIL]" in words or "[REDACTED PHONE]" in words:
                told += " An email address or phone number was left out, because others may read this chat: use names."
        return {
            "status": "success",
            "message": told,
            "data": {"in_chat": True, "message_id": message.id, **made},
        }

    async def verify(self, parameters: Dict[str, Any], result: Dict[str, Any], context: Dict[str, Any]) -> bool:
        from chatbot.kazi_voice import voice_note_is_there

        message_id = (result.get("data") or {}).get("message_id")
        return await sync_to_async(voice_note_is_there)(context.get("room_id"), message_id)

    async def make_speech(self, parameters: Dict[str, Any]) -> Dict[str, Any]:
        """The sound itself, as base64 in ``data``. Never hand this to a model."""
        text = str(parameters.get("text") or "").strip()
        if not text:
            return {"status": "error", "message": "generate_speech requires non-empty 'text'."}

        provider = self._resolve_provider()
        if provider.get("error"):
            return _error("not_configured", provider["error"])

        fmt = str(parameters.get("format") or "mp3").lower()
        if fmt not in _VALID_FORMATS:
            fmt = "mp3"
        voice = str(parameters.get("voice") or provider["voice"])

        headers = {}
        if provider["key"]:
            headers["authorization"] = f"Bearer {provider['key']}"
        payload = {
            "model": provider["model"],
            "input": text,
            "voice": voice,
            "response_format": fmt,
        }

        try:
            response = await _post(provider["url"], headers, payload)
        except httpx.HTTPError as exc:
            logger.warning("TTS provider unreachable: %s", exc)
            return {"status": "error", "message": "The voice provider is unreachable."}

        if response.status_code != 200:
            reason, message = _REFUSALS.get(
                response.status_code, ("failed", f"The voice provider returned status {response.status_code}."),
            )
            logger.warning("TTS provider refused: status=%s model=%s", response.status_code, provider["model"])
            return _error(reason, message.format(model=provider["model"]))

        audio = response.content or b""
        if not audio:
            return {"status": "error", "message": "The voice provider returned no audio."}
        return {
            "status": "success",
            "message": f"Generated {len(audio)} bytes of speech.",
            "data": {
                "audio_base64": base64.b64encode(audio).decode("ascii"),
                "format": fmt,
                "bytes": len(audio),
                "voice": voice,
                "provider": provider["name"],
            },
        }
