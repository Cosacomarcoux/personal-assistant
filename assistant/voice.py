"""Voice in and out.

Claude can't listen or speak, so OpenAI's speech-to-text turns voice messages
into text for the assistant, and text-to-speech reads its replies aloud.
"""
import re

import httpx

API_URL = "https://api.openai.com/v1/audio/transcriptions"


FALLBACK_TRANSCRIBE = "whisper-1"  # OpenAI's long-standing model, if the configured one fails
NO_KEY = ("falta la clave de OpenAI. Cargá OPENAI_API_KEY en Railway → Variables "
          "(GUIA.md, paso 4) y Jarvis va a poder escuchar y hablar.")


def explain(status: int, body: str) -> str:
    """OpenAI's error, in plain words the owner can act on."""
    low = body.lower()
    if status == 401:
        return "la clave de OpenAI no es válida. Revisá OPENAI_API_KEY en Railway (sin espacios ni comillas)."
    if status == 429 and ("quota" in low or "billing" in low or "credit" in low):
        return "tu cuenta de OpenAI no tiene saldo. Cargá crédito en platform.openai.com → Billing."
    if status == 429:
        return "OpenAI está recibiendo demasiados pedidos. Probá de nuevo en un minuto."
    if status == 413:
        return "el audio es demasiado largo. Probá con uno más corto."
    return f"el servicio de audio respondió {status}: {body[:200]}"


def _model_problem(status: int, body: str) -> bool:
    return status in (400, 403, 404) and "model" in body.lower()


async def transcribe(config, audio: bytes, filename: str = "voice.ogg") -> str:
    if not config.openai_api_key:
        raise RuntimeError(NO_KEY)
    models = [config.transcribe_model] + ([FALLBACK_TRANSCRIBE] if config.transcribe_model != FALLBACK_TRANSCRIBE else [])
    async with httpx.AsyncClient(timeout=60) as client:
        for model in models:
            r = await client.post(
                API_URL,
                headers={"Authorization": f"Bearer {config.openai_api_key.strip()}"},
                data={"model": model},
                files={"file": (filename, audio)},
            )
            if r.status_code == 200:
                return r.json().get("text", "").strip()
            if not _model_problem(r.status_code, r.text):
                break
    raise RuntimeError(explain(r.status_code, r.text))


SPEECH_URL = "https://api.openai.com/v1/audio/speech"
MODES = ("auto", "always", "off")  # auto = answer voice with voice
VOICES = ("alloy", "ash", "ballad", "coral", "echo", "fable", "nova", "onyx", "sage", "shimmer",
          "verse")


def wants_voice(mode: str, spoken: bool) -> bool:
    return mode == "always" or (mode == "auto" and spoken)


def for_speech(text: str) -> str:
    """Drop what sounds bad read aloud (links, markdown symbols)."""
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"[*_`#>]", "", text)
    return text.strip()[:4000]  # the API takes at most 4096 characters


async def speak(config, text: str, voice: str | None = None, style: str | None = None,
                fmt: str = "opus") -> bytes:
    """Text -> audio: OGG/Opus for Telegram voice messages, mp3 for the voice page."""
    if not config.openai_api_key:
        raise RuntimeError(NO_KEY)
    async with httpx.AsyncClient(timeout=120) as client:
        r = await client.post(
            SPEECH_URL,
            headers={"Authorization": f"Bearer {config.openai_api_key.strip()}"},
            json={"model": config.tts_model, "voice": voice or config.tts_voice,
                  "input": for_speech(text), "response_format": fmt,
                  "instructions": (style or config.tts_style)
                  + " Speak in the language of the text."},
        )
    if r.status_code != 200:
        raise RuntimeError(explain(r.status_code, r.text))
    return r.content
