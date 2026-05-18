"""
STT Service — Sarvam (primary, auto language detection) with Deepgram fallback.
Returns (transcript, provider, detected_language_code).
"""

import os
import logging
import requests

logger = logging.getLogger("stt_service")

SARVAM_API_KEY   = os.getenv("SARVAM_API_KEY", "")
DEEPGRAM_API_KEY = os.getenv("DEEPGRAM_API_KEY", "")

# Languages we want to detect and handle
SUPPORTED_LANGS = {"en-IN", "hi-IN", "mr-IN", "gu-IN"}


# ─── Sarvam ──────────────────────────────────────────────────────────────────

def _sarvam(wav_bytes: bytes) -> tuple[str, str]:
    """Returns (transcript, detected_language_code)."""
    headers = {"api-subscription-key": SARVAM_API_KEY}
    files   = {"file": ("audio.wav", wav_bytes, "audio/wav")}
    data    = {
        "model":         "saarika:v2.5",
        "language_code": "unknown",     # ← auto-detect from audio
    }

    resp = requests.post(
        "https://api.sarvam.ai/speech-to-text",
        headers=headers,
        files=files,
        data=data,
        timeout=15,
    )
    resp.raise_for_status()
    result = resp.json()

    transcript = result.get("transcript", result.get("text", "")).strip()
    # Sarvam returns detected language in "language_code"
    lang = result.get("language_code", "en-IN")

    # Normalize to supported set
    if lang not in SUPPORTED_LANGS:
        lang = "en-IN"

    return transcript, lang


# ─── Deepgram fallback ───────────────────────────────────────────────────────

def _deepgram(wav_bytes: bytes) -> tuple[str, str]:
    if not DEEPGRAM_API_KEY:
        logger.warning("No DEEPGRAM_API_KEY — cannot fall back")
        return "", "en-IN"

    headers = {
        "Authorization": f"Token {DEEPGRAM_API_KEY}",
        "Content-Type":  "audio/wav",
    }
    # Detect all four target languages
    params = {"model": "nova-2", "detect_language": "true"}

    resp = requests.post(
        "https://api.deepgram.com/v1/listen",
        headers=headers,
        params=params,
        data=wav_bytes,
        timeout=15,
    )
    resp.raise_for_status()
    body   = resp.json()
    ch     = body.get("results", {}).get("channels", [{}])[0]
    alt    = ch.get("alternatives", [{}])[0]
    text   = alt.get("transcript", "").strip()
    # Deepgram returns detected_language as BCP-47 code
    lang   = ch.get("detected_language", "en")
    # Map to Indian standard codes
    lang_map = {"hi": "hi-IN", "mr": "mr-IN", "gu": "gu-IN", "en": "en-IN"}
    lang = lang_map.get(lang, "en-IN")

    return text, lang


# ─── Public API ──────────────────────────────────────────────────────────────

def transcribe(wav_bytes: bytes) -> tuple[str, str, str]:
    """
    Returns (transcript, provider_name, language_code).
    language_code ∈ {"en-IN", "hi-IN", "mr-IN", "gu-IN"}
    """
    try:
        text, lang = _sarvam(wav_bytes)
        logger.info(f"[Sarvam STT] lang={lang} '{text}'")
        return text, "sarvam", lang
    except Exception as e:
        logger.warning(f"Sarvam failed ({e}) — trying Deepgram …")

    try:
        text, lang = _deepgram(wav_bytes)
        logger.info(f"[Deepgram STT] lang={lang} '{text}'")
        return text, "deepgram", lang
    except Exception as e:
        logger.error(f"Deepgram also failed: {e}")
        return "", "none", "en-IN"
