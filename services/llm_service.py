"""
LLM Service — OpenRouter with per-session memory, RAG context injection,
and per-turn token + cost logging.
"""

import os
import logging
import requests

logger = logging.getLogger("llm_service")

OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "")
GPT_MODEL          = os.getenv("GPT_MODEL", "openai/gpt-4.1-nano")

# OpenRouter pricing for gpt-4.1-nano (approximate)
COST_PER_PROMPT_TOKEN     = 0.10  / 1_000_000
COST_PER_COMPLETION_TOKEN = 0.30  / 1_000_000

BASE_SYSTEM_PROMPT = os.getenv(
    "SYSTEM_PROMPT",
    "You are a professional multilingual sales voice agent. "
    "Speak concisely and naturally. No markdown, no bullet points.",
)

MAX_HISTORY = 10   # number of turns (user + assistant pairs) to keep


class LLMService:
    def __init__(self):
        self.history: list[dict] = []
        self.session_cost: float = 0.0

    # ── public ───────────────────────────────────────────────────────────────

    def respond(self, user_text: str, rag_context: str = "", system_prompt: str = "") -> dict:
        """
        Returns dict:
          { "reply", "prompt_tokens", "completion_tokens", "llm_cost" }
        system_prompt overrides BASE_SYSTEM_PROMPT if provided.
        """
        base = system_prompt or BASE_SYSTEM_PROMPT
        full_prompt = base + (f"\n\n{rag_context}" if rag_context else "")

        self.history.append({"role": "user", "content": user_text})
        # Trim history to MAX_HISTORY turns (each turn = 2 messages)
        if len(self.history) > MAX_HISTORY * 2:
            self.history = self.history[-(MAX_HISTORY * 2):]

        messages = [{"role": "system", "content": full_prompt}] + self.history

        headers = {
            "Authorization": f"Bearer {OPENROUTER_API_KEY}",
            "HTTP-Referer": "http://localhost",
            "Content-Type": "application/json",
        }
        payload = {
            "model": GPT_MODEL,
            "messages": messages,
            "max_tokens": 400,
            "temperature": 0.7,
        }

        resp = requests.post(
            "https://openrouter.ai/api/v1/chat/completions",
            headers=headers,
            json=payload,
            timeout=20,
        )
        resp.raise_for_status()
        data = resp.json()

        reply  = data["choices"][0]["message"]["content"].strip()
        usage  = data.get("usage", {})
        prompt_tokens     = usage.get("prompt_tokens", 0)
        completion_tokens = usage.get("completion_tokens", 0)
        cost = (
            prompt_tokens     * COST_PER_PROMPT_TOKEN
            + completion_tokens * COST_PER_COMPLETION_TOKEN
        )

        self.history.append({"role": "assistant", "content": reply})
        self.session_cost += cost

        logger.info(
            f"[LLM] tokens=({prompt_tokens}p/{completion_tokens}c) "
            f"cost=${cost:.6f} | '{reply[:60]}…'"
        )

        return {
            "reply": reply,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "llm_cost": cost,
        }

    def reset(self):
        self.history.clear()
        self.session_cost = 0.0
        logger.info("Conversation history + session cost reset")
