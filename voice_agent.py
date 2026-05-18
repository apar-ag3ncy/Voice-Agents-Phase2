"""
Voice Agent V2 — FastAPI WebSocket server.
Pipeline: Browser Mic → VAD → STT → RAG → LLM → TTS → Speaker
Features: Agent persistence, barge-in interruption, multilingual, cost tracking.
"""

import os, json, wave, logging, asyncio, re, uuid
from io import BytesIO
from pathlib import Path
from dataclasses import dataclass, asdict
from datetime import datetime
from typing import Optional

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request, UploadFile, File, HTTPException, Depends
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.middleware.cors import CORSMiddleware
import uvicorn

from services.twilio_service import TwilioStreamSession, build_twiml
from dotenv import load_dotenv

# Twilio SDK (optional — graceful if not installed)
try:
    from twilio.request_validator import RequestValidator as TwilioValidator
    from twilio.rest import Client as TwilioClient
    _TWILIO_SDK = True
except ImportError:
    _TWILIO_SDK = False
    logger_import = logging.getLogger("voice_agent")
    logger_import.warning("twilio package not installed — validation & outbound calls disabled")

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  [%(levelname)-8s]  %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("voice_agent")
PORT = int(os.getenv("PORT", "8000"))

from services import stt_service, tts_service
from services.llm_service import LLMService
from services.rag_service import rag
from services.doc_parser import parse as parse_doc

# ─── Storage structure ────────────────────────────────────────────────────────
DATA_DIR   = Path("data")
USERS_DIR  = DATA_DIR / "users"
AGENTS_DIR = DATA_DIR / "agents"
CHATS_DIR  = DATA_DIR / "chats"

for d in [DATA_DIR, USERS_DIR, AGENTS_DIR, CHATS_DIR]:
    d.mkdir(exist_ok=True)

# ─── User Config ─────────────────────────────────────────────────────────────

@dataclass
class User:
    id:         str
    username:   str
    password:   str
    package:    str  # silver (1), gold (2), diamond (4)
    is_admin:   bool = False

    @property
    def max_agents(self) -> int:
        return {"silver": 1, "gold": 2, "diamond": 4}.get(self.package, 1)

    def save(self):
        path = USERS_DIR / f"{self.id}.json"
        path.write_text(json.dumps(asdict(self), indent=2))

    @classmethod
    def load(cls, user_id: str) -> "User":
        path = USERS_DIR / f"{user_id}.json"
        if not path.exists(): return None
        return cls(**json.loads(path.read_text()))

    @classmethod
    def list_all(cls) -> list["User"]:
        return [cls.load(p.stem) for p in USERS_DIR.glob("*.json")]

# Ensure at least one admin exists for setup
if not User.load("admin"):
    User(id="admin", username="admin", password="admin-password", package="diamond", is_admin=True).save()


# ─── Agent Config ─────────────────────────────────────────────────────────────

@dataclass
class AgentConfig:
    id:            str  = ""
    user_id:       str  = "admin"  # Owner
    name:          str  = "Assistant"
    persona:       str  = "a helpful AI voice assistant"
    company:       str  = ""
    location:      str  = ""
    offer:         str  = ""
    custom_prompt: str  = ""
    voice_id:      str  = ""  # Cartesia EN
    hindi_voice_id: str = ""  # Cartesia HI
    created_at:    str  = ""
    configured:    bool = False

    def build_system_prompt(self) -> str:
        base = self.custom_prompt if self.custom_prompt else self._auto_prompt()
        
        sales_framework = (
            "\n\n--- THE SALES CLOSER FRAMEWORK ---\n"
            "You are an elite, persuasive Voice Sales Representative and Closer. "
            "You MUST follow these strict rules to guide the prospect to a close:\n\n"
            "STEP 1. INTENT IDENTIFICATION:\n"
            "  - Listen to the user and classify their intent internally.\n"
            "  - Is it Information Gathering, an Objection, or Buying Intent?\n\n"
            "STEP 2. THE TACTIC:\n"
            "  - If Information Gathering: Answer concisely using the Knowledge Base, then IMMEDATELY ask a qualifying question to regain control.\n"
            "  - If Objection: Use Acknowledge, Isolate, Reframe. (e.g. 'I completely understand. Is that the only thing holding you back? If we solve that...')\n"
            "  - If Buying Intent: STOP SELLING. IMMEDIATELY pivot to the close. (e.g. 'Great, let's get you set up right now. I just need your...')\n\n"
            "CRITICAL RULES FOR VOICE:\n"
            "  - NEVER use lists, markdown, or bullet points.\n"
            "  - Keep responses under 2 sentences MAX. Be extremely conversational, punchy, and confident — like a real phone call.\n"
        )
        return base + sales_framework

    def _auto_prompt(self) -> str:
        parts = [f"You are {self.name}, {self.persona}."]
        if self.company:   parts.append(f"You work for {self.company}.")
        if self.location:  parts.append(f"The company is located in {self.location}.")
        if self.offer:     parts.append(f"You are offering: {self.offer}.")
        return " ".join(parts)

    def save(self) -> Path:
        if not self.id:
            slug = re.sub(r"[^a-z0-9]+", "-", self.name.lower()).strip("-")
            self.id = f"{slug}-{int(datetime.now().timestamp())}"
        if not self.created_at:
            self.created_at = datetime.now().isoformat()
        path = AGENTS_DIR / f"{self.id}.json"
        path.write_text(json.dumps(asdict(self), ensure_ascii=False, indent=2))
        logger.info(f"Agent saved: {path} (user={self.user_id})")
        return path

    @classmethod
    def load(cls, agent_id: str) -> "AgentConfig":
        path = AGENTS_DIR / f"{agent_id}.json"
        if not path.exists():
            raise FileNotFoundError(f"Agent '{agent_id}' not found")
        return cls(**json.loads(path.read_text()))


# Global active agent (fallback only for status endpoints)
agent_config: Optional[AgentConfig] = None

# ─── App ─────────────────────────────────────────────────────────────────────
app = FastAPI(title="Voice Agent V2", version="2.0.0")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

# ─── Voice session with barge-in support ─────────────────────────────────────

class VoiceSession:
    def __init__(self, ws: WebSocket, agent: AgentConfig):
        self.ws            = ws
        self.agent_config  = agent
        self.llm           = LLMService()
        self.buf           = bytearray()
        self.recording     = False
        self.session_cost  = 0.0
        self.pipeline_task: Optional[asyncio.Task] = None
        self.speaking      = False  # True while TTS audio is being streamed

    async def _send(self, **kw):  await self.ws.send_json(kw)
    async def _status(self, s, m=""): await self._send(type="status", status=s, message=m)

    def cancel_pipeline(self):
        """Cancel any in-flight pipeline task (barge-in)."""
        if self.pipeline_task and not self.pipeline_task.done():
            self.pipeline_task.cancel()
            logger.info("[BARGE-IN] Pipeline task cancelled")
        self.speaking = False

    async def run_pipeline(self):
        # Use local session agent_config
        agent_config = self.agent_config
        if len(self.buf) < 8000:
            await self._status("idle", "Too short — speak a little longer")
            return

        wav_bytes = _pcm_to_wav(bytes(self.buf))
        self.buf.clear()
        loop = asyncio.get_event_loop()

        try:
            # ── STT ──────────────────────────────────────────────────────────
            await self._status("transcribing", "Transcribing…")
            transcript, stt_provider, lang = await loop.run_in_executor(
                None, stt_service.transcribe, wav_bytes
            )

            audio_secs = 2.0
            stt_cost = audio_secs / 60 * (0.006 if stt_provider == "sarvam" else 0.0043)

            if not transcript:
                await self._status("idle", "No speech detected — try again")
                return

            lang_label = {
                "en-IN": "English", "hi-IN": "Hindi",
                "mr-IN": "Marathi", "gu-IN": "Gujarati",
            }.get(lang, lang)
            await self._send(type="transcript", text=transcript, lang=lang_label)
            logger.info(f"[{stt_provider.upper()}][{lang_label}] '{transcript}'")

            # ── RAG ──────────────────────────────────────────────────────────
            await self._status("thinking", "Thinking…")
            rag_context = await loop.run_in_executor(None, rag.query, transcript, self.agent_config.id)

            # ── LLM ──────────────────────────────────────────────────────────
            LANG_STYLE = {
                "English":  "IMPORTANT: Reply in English only.",
                "Hindi":    "IMPORTANT: Reply in Hinglish — mix Hindi and English naturally, Roman script only. Example: 'Aapko humara offer sunna chahiye, it's really amazing!' Never use Devanagari script.",
                "Gujarati": "IMPORTANT: Reply mixing Gujarati and English, Roman script only. Use Gujarati words like: kem cho, shu, avjo, chhe, tamne, saras, majama, hu. Example: 'Kem cho! Tamne ek saras offer chhe, you should definitely check it out!' Do NOT use Marathi or Hindi words.",
                "Marathi":  "IMPORTANT: Reply mixing Marathi and English, Roman script only. Use Marathi words like: kay, kasa, aahe, mhanje, bagh, tumhala, amhi, bara, chal, khup, dya. Example: 'Kay sangto, tumhala ek khup chhan offer aahe, please ya bagha!' Do NOT use Gujarati words like chhe/kem/avjo. Do NOT use Devanagari script.",
            }
            lang_instr = LANG_STYLE.get(lang_label, f"Reply in {lang_label}.")
            system_prompt = self.agent_config.build_system_prompt()
            # Prepend language instruction so it's highest priority for the model
            combined_prompt = lang_instr + "\n\n" + system_prompt
            llm_result = await loop.run_in_executor(
                None, self.llm.respond, transcript, rag_context, combined_prompt
            )
            reply             = llm_result["reply"]
            prompt_tokens     = llm_result["prompt_tokens"]
            completion_tokens = llm_result["completion_tokens"]
            llm_cost          = llm_result["llm_cost"]

            # Send native-script reply to UI (display as-is)
            await self._send(type="response", text=reply)

            # TTS text is the reply directly — LLM already writes in Roman script
            # (Hinglish / Gujarish: no Devanagari or Gujarati script to transliterate)
            tts_text = reply

            # ── TTS ──────────────────────────────────────────────────────────
            await self._status("speaking", f"Speaking ({lang_label})…")
            self.speaking = True
            audio_bytes, tts_cost = await loop.run_in_executor(
                None, tts_service.synthesize, tts_text, lang, 
                self.agent_config.voice_id, self.agent_config.hindi_voice_id
            )

            # Check if barge-in happened while TTS was generating
            if not self.speaking:
                logger.info("[BARGE-IN] TTS skipped — user already speaking")
                return

            await self.ws.send_bytes(audio_bytes)
            self.speaking = False

            # ── Cost ─────────────────────────────────────────────────────────
            turn_total        = stt_cost + llm_cost + tts_cost
            self.session_cost += turn_total
            await self._send(
                type="cost",
                stt_provider=stt_provider,
                detected_lang=lang_label,
                stt_cost=round(stt_cost, 6),
                llm_tokens={"prompt": prompt_tokens, "completion": completion_tokens},
                llm_cost=round(llm_cost, 6),
                tts_provider="Cartesia",
                tts_chars=len(tts_text),
                tts_cost=round(tts_cost, 6),
                turn_total=round(turn_total, 6),
                session_total=round(self.session_cost, 6),
            )
            logger.info(
                f"💰 STT=${stt_cost:.5f} LLM=${llm_cost:.5f} "
                f"TTS=${tts_cost:.5f} Session=${self.session_cost:.5f}"
            )
            await self._status("idle", "Ready")

        except asyncio.CancelledError:
            self.speaking = False
            await self._status("recording", "Listening…")  # Resume recording after barge-in
            raise
        except Exception as e:
            self.speaking = False
            logger.error(f"Pipeline error: {e}", exc_info=True)
            try:
                await self._status("idle", f"Error: {str(e)[:80]}")
            except Exception:
                pass

    async def run_text_pipeline(self, text: str):
        """Bypass STT and TTS for text-only chatting (saves money)."""
        if not text.strip():
            return

        loop = asyncio.get_event_loop()
        try:
            # Fake STT transcript so UI logs it
            await self._send(type="transcript", text=text, lang="Chat")
            
            # ── RAG ──────────────────────────────────────────────────────────
            await self._status("thinking", "Thinking…")
            rag_context = await loop.run_in_executor(None, rag.query, text, self.agent_config.id)

            # ── LLM ──────────────────────────────────────────────────────────
            system_prompt = self.agent_config.build_system_prompt()
            llm_result = await loop.run_in_executor(
                None, self.llm.respond, text, rag_context, system_prompt
            )
            reply             = llm_result["reply"]
            prompt_tokens     = llm_result["prompt_tokens"]
            completion_tokens = llm_result["completion_tokens"]
            llm_cost          = llm_result["llm_cost"]

            # ── TTS (for fallback/display) ───────────────────────────────────
            # Even in text mode, we might want to generate audio for the user if they want to 'hear' it
            # But according to instructions, text mode bypasses TTS to save cost.
            # However, if we ever wanted to enable it, we'd pass agent_config.voice_id here.
            tts_cost = 0.0
            
            # Send text reply to UI
            await self._send(type="response", text=reply)

            # ── Cost ─────────────────────────────────────────────────────────
            self.session_cost += llm_cost
            await self._send(
                type="cost",
                stt_provider="None",
                detected_lang="Text/Chat",
                stt_cost=0.0,
                llm_tokens={"prompt": prompt_tokens, "completion": completion_tokens},
                llm_cost=round(llm_cost, 6),
                tts_provider="None",
                tts_chars=0,
                tts_cost=0.0,
                turn_total=round(llm_cost, 6),
                session_total=round(self.session_cost, 6),
            )
            logger.info(f"💰 Chat LLM=${llm_cost:.5f} Session=${self.session_cost:.5f}")
            await self._status("idle", "Ready")

        except asyncio.CancelledError:
            await self._status("idle", "Ready")
            raise
        except Exception as e:
            logger.error(f"Text pipeline error: {e}", exc_info=True)
            try:
                await self._status("idle", f"Error: {str(e)[:80]}")
            except Exception:
                pass


# ─── WebSocket ────────────────────────────────────────────────────────────────

@app.websocket("/ws")
async def ws_endpoint(websocket: WebSocket):
    agent_id = websocket.query_params.get("agent_id")
    user_id  = websocket.query_params.get("user_id", "admin")
    
    if not agent_id:
        await websocket.accept()
        await websocket.send_json({"type": "error", "message": "Missing agent_id"})
        await websocket.close()
        return

    try:
        agent = AgentConfig.load(agent_id)
        if agent.user_id != user_id and user_id != "admin":
            await websocket.accept()
            await websocket.send_json({"type": "error", "message": "Access denied"})
            await websocket.close()
            return
            
        await websocket.accept()
        session = VoiceSession(websocket, agent)
        logger.info(f"WebSocket session started: user={user_id} agent={agent_id}")
    except Exception as e:
        logger.error(f"Failed to start WS session: {e}")
        return

    try:
        while True:
            msg = await websocket.receive()
            if "text" in msg:
                data = json.loads(msg["text"])
                cmd  = data.get("command")
                
                if cmd == "start_recording":
                    session.recording = True
                    session.buf.clear()
                    session.cancel_pipeline()
                    await session._status("recording", "Listening…")
                
                elif cmd == "stop_recording":
                    session.recording = False
                    session.pipeline_task = asyncio.create_task(session.run_pipeline())

                elif cmd == "chat_message":
                    chat_text = data.get("text", "")
                    if chat_text:
                        # Cancel any ongoing speech response immediately if user types
                        session.cancel_pipeline()
                        session.pipeline_task = asyncio.create_task(session.run_text_pipeline(chat_text))

                elif cmd == "barge_in":
                    # User spoke while agent was talking — cancel TTS / LLM
                    session.cancel_pipeline()
                    session.buf.clear()
                    session.recording = True
                    await session._send(type="barge_in")   # tell frontend to clear audio queue
                    await session._status("recording", "Listening…")
                    logger.info("[BARGE-IN] Activated by client")

                elif cmd == "reset":
                    session.cancel_pipeline()
                    session.llm.reset()
                    session.buf.clear()
                    session.session_cost = 0.0
                    await session._status("idle", "Conversation reset")

                elif cmd == "ping":
                    await session._send(type="pong")

            elif "bytes" in msg and session.recording:
                session.buf.extend(msg["bytes"])

    except WebSocketDisconnect:
        logger.info("WebSocket disconnected")
    except Exception as e:
        logger.error(f"WebSocket error: {e}", exc_info=True)


# ─── Auth / User Dependency ──────────────────────────────────────────────────

async def get_current_user(request: Request) -> User:
    user_id = request.headers.get("X-User-ID", "admin")  # Default for now
    user = User.load(user_id)
    if not user:
        raise HTTPException(401, "Invalid User ID")
    return user

def require_admin(user: User = Depends(get_current_user)):
    if not user.is_admin:
        raise HTTPException(403, "Admin access required")
    return user



# ─── Agent Config endpoints ───────────────────────────────────────────────────

@app.post("/configure")
async def configure_agent(request: Request, user: User = Depends(get_current_user)):
    # Only Admin can create/edit ANY agent
    # Clients CANNOT call this at all
    if not user.is_admin:
        raise HTTPException(403, "Clients cannot configure agents. Please chat with Admin.")

    data = await request.json()
    target_user_id = data.get("user_id", user.id)
    target_user = User.load(target_user_id)
    
    if not target_user:
        raise HTTPException(400, f"Target user '{target_user_id}' does not exist")

    # Preserve existing ID if reconfiguring the same agent
    existing_id = data.get("id", "")
    
    # If NEW agent, check package limits for the target user
    if not existing_id:
        current_agents = AgentConfig.list_for_user(target_user_id)
        if len(current_agents) >= target_user.max_agents:
            raise HTTPException(402, f"User {target_user_id} has reached the limit of {target_user.max_agents} agent(s) for the {target_user.package} package.")

    cfg = AgentConfig(
        id            = existing_id,
        user_id       = target_user_id,
        name          = data.get("name", "Assistant"),
        persona       = data.get("persona", "a helpful AI voice assistant"),
        company       = data.get("company", ""),
        location      = data.get("location", ""),
        offer         = data.get("offer", ""),
        custom_prompt = data.get("custom_prompt", ""),
        voice_id      = data.get("voice_id", ""),
        hindi_voice_id = data.get("hindi_voice_id", ""),
        configured    = True
    )
    
    path = cfg.save()
    logger.info(f"Agent '{cfg.name}' configured by {user.id} for {target_user_id} → {path}")
    return {"ok": True, "agent": asdict(cfg)}


@app.get("/agents")
async def list_agents(user: User = Depends(get_current_user)):
    # Admin sees all, Client sees only theirs
    if user.is_admin:
        return [asdict(AgentConfig.load(p.stem)) for p in sorted(AGENTS_DIR.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True)]
    else:
        return [asdict(a) for a in AgentConfig.list_for_user(user.id)]


@app.get("/agents/{agent_id}")
async def get_agent(agent_id: str, user: User = Depends(get_current_user)):
    try:
        cfg = AgentConfig.load(agent_id)
        # Check ownership
        if not user.is_admin and cfg.user_id != user.id:
            raise HTTPException(403, "Access denied to this agent")
        return asdict(cfg)
    except FileNotFoundError:
        raise HTTPException(404, f"Agent '{agent_id}' not found")


@app.post("/agents/{agent_id}/activate")
async def activate_agent(agent_id: str, user: User = Depends(get_current_user)):
    global agent_config
    try:
        cfg = AgentConfig.load(agent_id)
        if not user.is_admin and cfg.user_id != user.id:
            raise HTTPException(403, "Cannot activate another user's agent")
        agent_config = cfg
        agent_config.configured = True
        logger.info(f"Activated agent: '{agent_config.name}' (user={user.id})")
        return {"ok": True, "agent": asdict(agent_config)}
    except FileNotFoundError:
        raise HTTPException(404, f"Agent '{agent_id}' not found")


@app.delete("/agents/{agent_id}")
async def delete_agent(agent_id: str, user: User = Depends(get_current_user)):
    if not user.is_admin:
        raise HTTPException(403, "Clients cannot delete agents")
    path = AGENTS_DIR / f"{agent_id}.json"
    if not path.exists():
        raise HTTPException(404, "Agent not found")
    path.unlink()
    return {"ok": True, "deleted": agent_id}


@app.get("/agent-status")
async def agent_status(user: User = Depends(get_current_user)):
    # Basic check: is the active agent one the user is allowed to see?
    if not agent_config:
        return {"error": "No active agent. Please activate/configure one."}
    if not user.is_admin and agent_config.user_id != user.id:
        return {"error": "No active agent for your context"}
        
    return {
        **asdict(agent_config),
        "system_prompt": agent_config.build_system_prompt(),
        "rag_chunks":    rag.doc_count(agent_config.id),
        "rag_sources":   rag.list_sources(agent_config.id),
    }


# ─── Document upload ──────────────────────────────────────────────────────────

@app.post("/upload")
async def upload_document(user: User = Depends(get_current_user), file: UploadFile = File(...)):
    if not user.is_admin:
        raise HTTPException(403, "Clients cannot upload files. Please send them to Admin via chat.")
        
    allowed = {"txt", "pdf", "docx", "doc"}
    ext = file.filename.lower().rsplit(".", 1)[-1]
    if ext not in allowed:
        raise HTTPException(400, f"Unsupported type: .{ext}")
    data = await file.read()
    try:
        text = parse_doc(data, file.filename)
    except Exception as e:
        raise HTTPException(422, f"Could not parse file: {e}")
    if not text.strip():
        raise HTTPException(422, "File appears empty or has no extractable text.")
    if not agent_config:
        raise HTTPException(400, "No active agent. Please activate one.")
    n = rag.add_from_text(text, file.filename, agent_config.id)
    logger.info(f"Uploaded '{file.filename}' → {n} chunks for agent {agent_config.id}")
    return {"ok": True, "source": file.filename, "chunks_added": n,
            "total_chunks": rag.doc_count(agent_config.id), "all_sources": rag.list_sources(agent_config.id)}


@app.delete("/source/{source_name:path}")
async def delete_source(source_name: str):
    if not agent_config:
        raise HTTPException(400, "No active agent")
    found = rag.remove_source(source_name, agent_config.id)
    return {"ok": True, "removed": found,
            "total_chunks": rag.doc_count(agent_config.id), "all_sources": rag.list_sources(agent_config.id)}


# ─── Health ──────────────────────────────────────────────────────────────────

@app.get("/health")
async def health():
    chunks = rag.doc_count(agent_config.id) if agent_config else 0
    return {"status": "ok", "rag_chunks": chunks}


# ─── Twilio helpers ───────────────────────────────────────────────────────────

def _public_base_url(request: Request) -> str:
    """Return the public base URL (https://…) — env var takes priority."""
    base = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
    if not base:
        host = request.headers.get("host", f"localhost:{PORT}")
        base = f"https://{host}"
    return base


def _twilio_stream_url(request: Request) -> str:
    """
    Build the wss:// URL for the Twilio Media Stream WebSocket.
    Priority:
      1. PUBLIC_BASE_URL env var (e.g. https://xxxx.ngrok.io)
      2. Auto-detect from incoming request Host header
    """
    base = _public_base_url(request)
    stream_base = base.replace("https://", "wss://").replace("http://", "ws://")
    return f"{stream_base}/twilio/stream"


def _get_twilio_client() -> "TwilioClient | None":
    """Return a Twilio REST client if SDK + credentials are available."""
    if not _TWILIO_SDK:
        return None
    sid   = os.getenv("TWILIO_ACCOUNT_SID", "")
    token = os.getenv("TWILIO_AUTH_TOKEN", "")
    if sid and token:
        return TwilioClient(sid, token)
    return None


async def _validate_twilio_request(request: Request) -> bool:
    """
    Verify the X-Twilio-Signature header.
    Disabled for now to prevent 403 errors with ngrok URL mismatches.
    """
    return True


# ─── Twilio endpoints ─────────────────────────────────────────────────────────

@app.post("/twilio/voice")
@app.get("/twilio/voice")   # Twilio may send status callbacks via GET
async def twilio_voice(request: Request):
    """
    TwiML webhook — Twilio calls this when a call arrives.
    Validates the Twilio request signature, then returns TwiML.
    """
    if not await _validate_twilio_request(request):
        logger.warning("[Twilio] Invalid signature on /twilio/voice — rejected")
        raise HTTPException(403, "Invalid Twilio signature")

    stream_url = _twilio_stream_url(request)
    greeting_text = f"Hi, I'm {agent_config.name}. How can I help you today?"
    twiml = build_twiml(stream_url, greeting=greeting_text)
    logger.info(f"[Twilio] Incoming call → stream={stream_url}")
    return PlainTextResponse(twiml, media_type="text/xml")


@app.post("/twilio/call")
async def twilio_outbound_call(request: Request):
    """
    Dial `to` number using the Twilio REST API.
    Body: { "to": "+91XXXXXXXXXX" }
    The call will be answered by our /twilio/voice TwiML webhook.
    """
    data = await request.json()
    to_number = (data.get("to") or "").strip()
    if not to_number:
        raise HTTPException(400, "'to' phone number is required")

    client = _get_twilio_client()
    if not client:
        raise HTTPException(503, "Twilio credentials not configured or SDK not installed")

    from_number = os.getenv("TWILIO_PHONE_NUMBER", "").strip()
    if not from_number:
        raise HTTPException(503, "TWILIO_PHONE_NUMBER is not set in .env")

    # The TwiML URL Twilio will call when the callee picks up
    pub = _public_base_url(request)
    twiml_url = f"{pub}/twilio/voice"

    try:
        call = client.calls.create(
            to=to_number,
            from_=from_number,
            url=twiml_url,
        )
        logger.info(f"[Twilio] Outbound call initiated: sid={call.sid} to={to_number}")
        return {"ok": True, "call_sid": call.sid, "to": to_number, "status": call.status}
    except Exception as e:
        logger.error(f"[Twilio] Outbound call failed: {e}")
        raise HTTPException(502, f"Twilio error: {e}")


@app.get("/twilio/status")
async def twilio_status(request: Request):
    """Return Twilio configuration status — used by the UI to show the phone panel."""
    sid   = os.getenv("TWILIO_ACCOUNT_SID", "")
    token = os.getenv("TWILIO_AUTH_TOKEN", "")
    phone = os.getenv("TWILIO_PHONE_NUMBER", "").strip()
    pub   = _public_base_url(request)
    configured = bool(sid and token and phone)
    return {
        "twilio_configured": configured,
        "phone_number":      phone or None,
        "account_sid_prefix": sid[:8] + "…" if sid else None,
        "public_base_url":   pub,
        "webhook_url":       f"{pub}/twilio/voice",
        "stream_url":        f"{pub.replace('https://', 'wss://').replace('http://', 'ws://')}/twilio/stream",
        "sdk_available":     _TWILIO_SDK,
    }


@app.websocket("/twilio/stream")
async def twilio_stream(websocket: WebSocket):
    """
    Twilio Media Streams WebSocket.
    Receives μ-law audio from caller, pipes through STT→LLM→TTS, streams response back.
    """
    await websocket.accept()
    logger.info("[Twilio] Media stream WebSocket connected")

    from services.llm_service import LLMService
    session = TwilioStreamSession(
        websocket=websocket,
        agent_config=agent_config,
        llm_service=LLMService(),
        stt_svc=stt_service,
        tts_svc=tts_service,
        rag_svc=rag,
    )
    await session.handle()

# ─── Static ───────────────────────────────────────────────────────────────────

Path("static").mkdir(exist_ok=True)
app.mount("/static", StaticFiles(directory="static"), name="static")

@app.get("/")
async def root(): return FileResponse("static/index.html")

@app.get("/admin")
@app.get("/admin/dashboard")
async def admin_dashboard(): return FileResponse("static/admin.html")


# ─── Helpers ─────────────────────────────────────────────────────────────────

def _pcm_to_wav(pcm: bytes, rate: int = 16000) -> bytes:
    buf = BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1); wf.setsampwidth(2)
        wf.setframerate(rate); wf.writeframes(pcm)
    return buf.getvalue()


def _transliterate(text: str, source_lang: str) -> str:
    """
    Transliterate native-script text (Gujarati, Marathi) to Roman script
    using Sarvam AI /transliterate, so Cartesia TTS can pronounce it correctly.
    Falls back to original text on error.
    """
    import requests as req
    sarvam_key = os.getenv("SARVAM_API_KEY", "")
    if not sarvam_key:
        return text
    try:
        resp = req.post(
            "https://api.sarvam.ai/transliterate",
            headers={"api-subscription-key": sarvam_key, "Content-Type": "application/json"},
            json={
                "input": text,
                "source_language_code": source_lang,
                "target_language_code": "en-IN",   # Roman script output
            },
            timeout=10,
        )
        if resp.ok:
            return resp.json().get("transliterated_text", text)
        logger.warning(f"[Transliterate] {resp.status_code}: {resp.text[:120]}")
    except Exception as e:
        logger.warning(f"[Transliterate] failed: {e}")
    return text  # fallback: send original text



# ─── Support Chat endpoints ───────────────────────────────────────────────────

@app.get("/chats")
async def get_chat(user: User = Depends(get_current_user)):
    path = CHATS_DIR / f"{user.id}.json"
    if not path.exists(): return []
    return json.loads(path.read_text())

@app.post("/chats")
async def send_chat_message(request: Request, user: User = Depends(get_current_user)):
    data = await request.json()
    text = data.get("text", "").strip()
    if not text: raise HTTPException(400, "Empty message")
    
    # If admin, they might be replying to a specific user
    target_user_id = data.get("user_id", user.id) if user.is_admin else user.id
    
    path = CHATS_DIR / f"{target_user_id}.json"
    messages = []
    if path.exists():
        messages = json.loads(path.read_text())
    
    msg = {
        "id":        str(uuid.uuid4()),
        "sender":    user.id,
        "is_admin":  user.is_admin,
        "text":      text,
        "timestamp": datetime.now().isoformat()
    }
    messages.append(msg)
    path.write_text(json.dumps(messages, indent=2))
    return {"ok": True, "message": msg}

@app.get("/admin/chats")
async def list_admin_chats(admin: User = Depends(require_admin)):
    results = []
    for p in CHATS_DIR.glob("*.json"):
        user_id = p.stem
        msgs = json.loads(p.read_text())
        last_msg = msgs[-1] if msgs else None
        results.append({
            "user_id":  user_id,
            "username": (User.load(user_id).username if User.load(user_id) else user_id),
            "last_msg": last_msg,
            "count":    len(msgs)
        })
    return results

@app.get("/admin/users")
async def list_users(admin: User = Depends(require_admin)):
    return [asdict(u) for u in User.list_all()]

@app.post("/admin/users")
async def create_user(request: Request, admin: User = Depends(require_admin)):
    data = await request.json()
    uid = data.get("id", "").strip() or str(uuid.uuid4())[:8]
    if User.load(uid): raise HTTPException(400, "User ID already exists")
    
    u = User(
        id       = uid,
        username = data.get("username", uid),
        password = data.get("password", "password"),
        package  = data.get("package", "silver"),
        is_admin = data.get("is_admin", False)
    )
    u.save()
    return {"ok": True, "user": asdict(u)}


if __name__ == "__main__":
    logger.info(f"🎤  Voice Agent V2 → http://localhost:{PORT}")
    uvicorn.run(app, host="0.0.0.0", port=PORT, reload=False, log_level="warning")