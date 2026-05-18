"""
TTS Service — Cartesia only (sonic-2 multilingual).
- English → VOICE_ID (English cloned voice), language: "en"
- Hindi / Marathi / Gujarati → HINDI_VOICE_ID (Hindi cloned voice), language: "hi"
  Note: caller should pass already-transliterated Roman/Devanagari text for best results.
Returns (raw_pcm_s16le_16kHz_mono, cost_usd).
"""

import os
import logging
import requests

logger = logging.getLogger("tts_service")

CARTESIA_API_KEY = os.getenv("CARTESIA_API_KEY", "")

COST_PER_CHAR = 0.000015   # Cartesia pricing estimate


def synthesize(text: str, language_code: str = "en-IN", voice_id_en: str = None, voice_id_hi: str = None) -> tuple[bytes, float]:
    """
    Synthesize speech using Cartesia sonic-2.
    `text` should already be in Roman/Devanagari script (transliteration done by caller).
    Returns (raw_pcm_s16le_16kHz_mono, cost_usd).
    """
    # Fallback to .env defaults if not provided explicitly
    if not voice_id_en:
        voice_id_en = os.getenv("VOICE_ID", "")
    if not voice_id_hi:
        voice_id_hi = os.getenv("HINDI_VOICE_ID", "") or voice_id_en

    if language_code == "en-IN":
        cartesia_lang, voice_id = "en", voice_id_en
    else:
        # Hindi, Marathi, Gujarati — all use the Hindi voice with language "hi"
        cartesia_lang, voice_id = "hi", voice_id_hi

    headers = {
        "X-API-Key":        CARTESIA_API_KEY,
        "Cartesia-Version": "2024-06-10",
        "Content-Type":     "application/json",
    }
    payload = {
        "model_id":   "sonic-2",
        "voice":      {"mode": "id", "id": voice_id},
        "transcript": text,
        "language":   cartesia_lang,
        "output_format": {
            "container":   "raw",
            "encoding":    "pcm_s16le",
            "sample_rate": 16000,
        },
    }

    resp = requests.post(
        "https://api.cartesia.ai/tts/bytes",
        headers=headers,
        json=payload,
        timeout=20,
    )
    if not resp.ok:
        logger.error(f"[Cartesia TTS] {resp.status_code}: {resp.text}")
        raise RuntimeError(f"Cartesia TTS {resp.status_code}: {resp.text}")

    cost = len(text) * COST_PER_CHAR
    logger.info(
        f"[Cartesia TTS] {len(resp.content):,} bytes | "
        f"{language_code}→{cartesia_lang} | voice={voice_id[:8]}… | ${cost:.5f}"
    )
    return resp.content, cost
