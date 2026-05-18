"""
Twilio Media Streams integration.

Flow:
  Twilio phone call → POST /twilio/voice → TwiML <Connect><Stream>
      → WebSocket /twilio/stream
          ↓  μ-law 8 kHz audio frames (base64 JSON)
          STT → LLM → TTS
          ↑  μ-law 8 kHz audio frames (base64 JSON)

Audio codec notes:
  • Twilio sends/receives μ-law (G.711) at 8 kHz, mono, 8-bit.
  • Our STT (Sarvam / Deepgram) expects 16 kHz WAV → upsample 8→16 kHz.
  • Our TTS (Cartesia) returns PCM s16le 16 kHz → downsample 16→8 kHz → encode μ-law.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import struct
import wave
from io import BytesIO
from typing import Optional

logger = logging.getLogger("twilio_service")

# ── Audio helpers ─────────────────────────────────────────────────────────────

try:
    import audioop  # Python ≤ 3.12
except ImportError:
    try:
        import audioop_lts as audioop  # Python ≥ 3.13 (audioop-lts package)
    except ImportError:
        audioop = None  # type: ignore
        logger.warning(
            "audioop not available — μ-law conversion will be skipped. "
            "Install audioop-lts: pip install audioop-lts"
        )


def _ulaw_to_pcm16(ulaw_bytes: bytes) -> bytes:
    """μ-law 8 kHz → PCM s16le 8 kHz."""
    if audioop:
        return audioop.ulaw2lin(ulaw_bytes, 2)
    # Manual fallback (ITU-T G.711)
    out = bytearray()
    for b in ulaw_bytes:
        b = ~b & 0xFF
        sign = b & 0x80
        exp = (b >> 4) & 0x07
        mantissa = b & 0x0F
        sample = ((mantissa << 1) | 1) << (exp + 2)
        sample = -(sample - 33) if sign else (sample - 33)
        sample = max(-32768, min(32767, sample))
        out += struct.pack("<h", sample)
    return bytes(out)


def _pcm16_to_ulaw(pcm_bytes: bytes) -> bytes:
    """PCM s16le → μ-law."""
    if audioop:
        return audioop.lin2ulaw(pcm_bytes, 2)
    # Manual fallback (ITU-T G.711)
    out = bytearray()
    for i in range(0, len(pcm_bytes) - 1, 2):
        sample = struct.unpack_from("<h", pcm_bytes, i)[0]
        sign = 0 if sample < 0 else 0x80
        if sample < 0:
            sample = -sample
        sample = min(sample, 32635)
        sample += 33
        exp = 7
        for e in range(7, -1, -1):
            if sample >= (1 << (e + 3)):
                exp = e
                break
        mantissa = (sample >> (exp + 3)) & 0x0F
        ulaw = ~(sign | (exp << 4) | mantissa) & 0xFF
        out.append(ulaw)
    return bytes(out)


def _upsample_8_to_16(pcm8: bytes) -> bytes:
    """Upsample 8 kHz PCM s16le → 16 kHz by duplicating each sample."""
    if audioop:
        return audioop.ratecv(pcm8, 2, 1, 8000, 16000, None)[0]
    # Simple duplication
    out = bytearray()
    for i in range(0, len(pcm8) - 1, 2):
        sample = pcm8[i : i + 2]
        out += sample + sample
    return bytes(out)


def _downsample_16_to_8(pcm16: bytes) -> bytes:
    """Downsample 16 kHz PCM s16le → 8 kHz by dropping every other sample."""
    if audioop:
        return audioop.ratecv(pcm16, 2, 1, 16000, 8000, None)[0]
    # Simple decimation
    out = bytearray()
    for i in range(0, len(pcm16) - 1, 4):
        out += pcm16[i : i + 2]
    return bytes(out)


def _pcm16_to_wav(pcm: bytes, rate: int = 16000) -> bytes:
    buf = BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(pcm)
    return buf.getvalue()


# ── TwiML builder ─────────────────────────────────────────────────────────────

def build_twiml(stream_url: str, greeting: str = "") -> str:
    """
    Build TwiML that:
      1. Optionally says a greeting (using Twilio <Say>)
      2. Opens a bidirectional Media Stream to `stream_url` (must be wss://)
    """
    say_block = f"<Say>{greeting}</Say>" if greeting else ""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<Response>"
        f"{say_block}"
        '<Connect>'
        f'<Stream url="{stream_url}" track="inbound_track"/>'
        "</Connect>"
        "</Response>"
    )


# ── Twilio stream session ─────────────────────────────────────────────────────

# How many bytes of 16 kHz PCM to accumulate before running the pipeline.
# 16 kHz × 2 bytes × 0.5 s ≈ 16 000 bytes (lowered to catch short "hello")
_MIN_PIPELINE_BYTES = 16_000
# Silence threshold: if we haven't received audio for this many seconds, flush.
_SILENCE_TIMEOUT_S = 1.2


class TwilioStreamSession:
    """
    Manages a single Twilio Media Stream WebSocket connection.

    Twilio message types received:
      connected  – handshake (no audio)
      start      – stream metadata (stream_sid, account_sid …)
      media      – audio payload (base64 μ-law, 8 kHz)
      stop       – call ended

    We respond with:
      media      – base64 μ-law audio to play back to caller
      clear      – drop any buffered outgoing audio (for barge-in)
    """

    def __init__(self, websocket, agent_config, llm_service, stt_svc, tts_svc, rag_svc):
        self.ws = websocket
        self.agent_config = agent_config
        self.llm = llm_service
        self.stt = stt_svc
        self.tts = tts_svc
        self.rag = rag_svc

        self.stream_sid: Optional[str] = None
        self.call_sid: Optional[str] = None
        self.buf = bytearray()          # accumulated 16 kHz PCM
        self.pipeline_task: Optional[asyncio.Task] = None
        self.speaking = False
        self.is_user_speaking = False
        self.is_connected = True
        self._silence_handle: Optional[asyncio.TimerHandle] = None
        self.session_cost = 0.0

    # ── Internal send helpers ────────────────────────────────────────────────

    async def _send_media(self, pcm16_bytes: bytes):
        """Encode PCM → μ-law 8 kHz → base64 and send to Twilio."""
        pcm8 = _downsample_16_to_8(pcm16_bytes)
        ulaw = _pcm16_to_ulaw(pcm8)
        payload = base64.b64encode(ulaw).decode()
        await self.ws.send_json({
            "event": "media",
            "streamSid": self.stream_sid,
            "media": {"payload": payload},
        })

    async def _send_clear(self):
        """Tell Twilio to drop its outgoing audio queue (barge-in)."""
        await self.ws.send_json({
            "event": "clear",
            "streamSid": self.stream_sid,
        })

    # ── Pipeline ─────────────────────────────────────────────────────────────

    def _cancel_pipeline(self):
        if self.pipeline_task and not self.pipeline_task.done():
            self.pipeline_task.cancel()
            logger.info("[Twilio BARGE-IN] pipeline cancelled")
        self.speaking = False

    def _reschedule_silence(self, loop: asyncio.AbstractEventLoop):
        """Restart the silence timer every time audio arrives."""
        if self._silence_handle:
            self._silence_handle.cancel()
        self._silence_handle = loop.call_later(
            _SILENCE_TIMEOUT_S, self._on_silence, loop
        )

    def _on_silence(self, loop: asyncio.AbstractEventLoop):
        """Called when caller stops speaking — flush buffer through pipeline."""
        self.is_user_speaking = False
        if len(self.buf) > 0:
            if self.pipeline_task and not self.pipeline_task.done():
                logger.info("[Twilio DEBUG] Pipeline already running, ignoring silence trigger")
                return
            self.pipeline_task = loop.create_task(self._run_pipeline())

    async def _run_pipeline(self):
        logger.info(f"[Twilio DEBUG] _run_pipeline started, buf len = {len(self.buf)}")
        if len(self.buf) < _MIN_PIPELINE_BYTES:
            logger.info(f"[Twilio] Buffer too short ({len(self.buf)} bytes), skipping pipeline")
            self.buf.clear()
            return

        wav_bytes = _pcm16_to_wav(bytes(self.buf))
        self.buf.clear()
        loop = asyncio.get_event_loop()

        try:
            # ── STT ──────────────────────────────────────────────────────────
            logger.info("[Twilio] Running STT…")
            transcript, stt_provider, lang = await loop.run_in_executor(
                None, self.stt.transcribe, wav_bytes
            )

            if not transcript:
                logger.info("[Twilio] No speech detected")
                return

            lang_label = {
                "en-IN": "English", "hi-IN": "Hindi",
                "mr-IN": "Marathi", "gu-IN": "Gujarati",
            }.get(lang, lang)
            logger.info(f"[Twilio STT/{stt_provider}][{lang_label}] '{transcript}'")

            stt_cost = 1.5 / 60 * (0.006 if stt_provider == "sarvam" else 0.0043)

            # ── RAG ──────────────────────────────────────────────────────────
            rag_context = await loop.run_in_executor(None, self.rag.query, transcript, self.agent_config.id)

            # ── LLM ──────────────────────────────────────────────────────────
            LANG_STYLE = {
                "English":  "IMPORTANT: Reply in English only.",
                "Hindi":    "IMPORTANT: Reply in Hinglish — mix Hindi and English naturally, Roman script only. Never use Devanagari script.",
                "Gujarati": "IMPORTANT: Reply mixing Gujarati and English, Roman script only. Do NOT use Marathi or Hindi words.",
                "Marathi":  "IMPORTANT: Reply mixing Marathi and English, Roman script only. Do NOT use Gujarati words. Do NOT use Devanagari script.",
            }
            lang_instr = LANG_STYLE.get(lang_label, f"Reply in {lang_label}.")
            system_prompt = self.agent_config.build_system_prompt()
            combined_prompt = lang_instr + "\n\n" + system_prompt

            llm_result = await loop.run_in_executor(
                None, self.llm.respond, transcript, rag_context, combined_prompt
            )
            reply             = llm_result["reply"]
            llm_cost          = llm_result["llm_cost"]
            prompt_tokens     = llm_result["prompt_tokens"]
            completion_tokens = llm_result["completion_tokens"]
            logger.info(f"[Twilio LLM] '{reply[:80]}…'")

            if not self.is_connected or self.pipeline_task and self.pipeline_task.cancelled():
                logger.info("[Twilio BARGE-IN] LLM cancelled before TTS")
                return

            # ── TTS ──────────────────────────────────────────────────────────
            self.speaking = True
            audio_bytes, tts_cost = await loop.run_in_executor(
                None, self.tts.synthesize, reply, lang
            )

            if not self.speaking or not self.is_connected:
                logger.info("[Twilio BARGE-IN] TTS skipped")
                return

            # Stream audio back in chunks so caller hears it progressively
            CHUNK = 3200  # 100 ms of 16 kHz PCM s16le (3200 bytes = 1600 samples)
            for i in range(0, len(audio_bytes), CHUNK):
                if not self.speaking:
                    break
                await self._send_media(audio_bytes[i : i + CHUNK])
                await asyncio.sleep(0)  # yield to event loop

            self.speaking = False

            # ── Cost tracking ─────────────────────────────────────────────────
            turn_total = stt_cost + llm_cost + tts_cost
            self.session_cost += turn_total
            logger.info(
                f"[Twilio 💰] STT=${stt_cost:.5f} LLM=${llm_cost:.5f} "
                f"TTS=${tts_cost:.5f} | tokens={prompt_tokens}+{completion_tokens} "
                f"| session=${self.session_cost:.5f}"
            )

        except asyncio.CancelledError:
            self.speaking = False
            raise
        except Exception as e:
            self.speaking = False
            logger.error(f"[Twilio pipeline] error: {e}", exc_info=True)

    # ── Message handler ───────────────────────────────────────────────────────

    async def handle(self):
        """Main loop — receive and handle all Twilio WebSocket messages."""
        loop = asyncio.get_event_loop()

        try:
            while True:
                msg = await self.ws.receive_json()
                event = msg.get("event", "")

                if event == "connected":
                    logger.info("[Twilio] Media stream connected")

                elif event == "start":
                    meta = msg.get("start", {})
                    self.stream_sid = meta.get("streamSid") or msg.get("streamSid")
                    self.call_sid   = meta.get("callSid")
                    logger.info(f"[Twilio] Stream started: sid={self.stream_sid} call={self.call_sid}")

                elif event == "media":
                    raw = base64.b64decode(msg["media"]["payload"])
                    pcm8  = _ulaw_to_pcm16(raw)   # 8 kHz PCM s16le
                    pcm16 = _upsample_8_to_16(pcm8)  # 16 kHz PCM s16le
                    
                    # Voice Activity Detection (VAD) using audio energy
                    import audioop
                    energy = audioop.rms(pcm16, 2)
                    
                    if energy > 800:  # Threshold for human speech
                        # Barge-in: if agent is speaking AND user starts speaking, cancel
                        if self.speaking:
                            self._cancel_pipeline()
                            await self._send_clear()
                            self.buf.clear()
                            
                        self.is_user_speaking = True
                        self._reschedule_silence(loop)

                    # Only accumulate buffer if they have started speaking
                    if self.is_user_speaking:
                        self.buf.extend(pcm16)

                elif event == "stop":
                    logger.info(f"[Twilio] Stream stopped (call ended): {self.call_sid}")
                    self.is_connected = False
                    self._cancel_pipeline()
                    break

        except Exception as e:
            logger.error(f"[Twilio stream] error: {e}", exc_info=True)
        finally:
            self._cancel_pipeline()
            if self._silence_handle:
                self._silence_handle.cancel()
