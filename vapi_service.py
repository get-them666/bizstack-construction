"""Vapi voice-agent client for AI outbound calls.

Everything is done through Vapi's REST API so no dashboard setup is needed:
- The assistant (customLLM) points back at this site's /vapi/llm endpoint, so the
  voice brain (tools, prompts, handlers) lives entirely in this app.
- The phone number is a free Vapi US number unless VAPI_PHONE_NUMBER_ID is set.
- Pin ids ahead of time with VAPI_ASSISTANT_ID / VAPI_PHONE_NUMBER_ID if desired.

Only enabled when VAPI_API_KEY is present. Falls back to the legacy SignalWire
path elsewhere, so this is purely additive.
"""

import json
import os
import threading
import urllib.parse
import urllib.request

API_BASE = "https://api.vapi.ai"


class VapiService:
    def __init__(self, default_base: str = "https://bizstackperks.com"):
        self._default_base = default_base
        self._assistant_id = None
        self._phone_id = None
        self._lock = threading.Lock()

    def is_configured(self) -> bool:
        return bool(os.getenv("VAPI_API_KEY"))

    def _headers(self) -> dict:
        return {
            "Authorization": f"Bearer {os.getenv('VAPI_API_KEY')}",
            "Content-Type": "application/json",
            "User-Agent": "bizstack-voice/1.0",
        }

    def _request(self, method: str, path: str, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(API_BASE + path, data=data, headers=self._headers(), method=method)
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode() or ("{}" if method != "GET" else "[]")
            return json.loads(raw)

    def _app_base(self) -> str:
        return (os.getenv("APP_BASE_URL", "") or self._default_base).rstrip("/")

    def _llm_secret(self) -> str:
        return (os.getenv("VAPI_LLM_SECRET") or os.getenv("VAPI_WEBHOOK_SECRET") or "").strip()

    def _llm_url(self) -> str:
        url = f"{self._app_base()}/vapi/llm"
        secret = self._llm_secret()
        if secret:
            url += "?" + urllib.parse.urlencode({"key": secret})
        return url

    @staticmethod
    def _display_url(url: str) -> str:
        """URL for logs: never print the shared secret query parameter."""
        parts = urllib.parse.urlsplit(url or "")
        if not parts.query:
            return url or ""
        query = [
            (key, "***" if key == "key" else value)
            for key, value in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        ]
        return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query, safe="*")))

    def _sync_assistant_url(self, assistant_id: str) -> None:
        """Make sure the Vapi assistant points its custom-LLM URL back at this app.

        The assistant lives in the Vapi dashboard, not in this repo, so its
        model.url keeps pointing at whatever domain the app had when the
        assistant was created. When that URL errors, Vapi still speaks the
        assistant's firstMessage and then goes silent for the rest of the call
        -- the bot "answers" and then never replies again.

        This app's voice brain lives at {app_base}/vapi/llm, so make the
        assistant agree. One GET, and one PATCH only when it has drifted.
        """
        want = self._llm_url()
        if not self.is_configured():
            return
        try:
            assistant = self._request("GET", f"/assistant/{assistant_id}")
        except Exception as e:
            print(f"📞[vapi] could not read assistant {assistant_id}: {e}", flush=True)
            return
        current = ((assistant.get("model") or {}).get("url") or "").rstrip("/")
        if current == want.rstrip("/"):
            return
        try:
            self._request("PATCH", f"/assistant/{assistant_id}", {
                "model": {
                    "provider": "custom-llm",
                    "model": (assistant.get("model") or {}).get("model") or "voice-agent",
                    "url": want,
                },
            })
            print(f"📞[vapi] assistant {assistant_id} LLM url {self._display_url(current) or '(unset)'} -> {self._display_url(want)}", flush=True)
        except Exception as e:
            print(f"📞[vapi] could not repoint assistant {assistant_id}: {e}", flush=True)

    def sync_assistant(self) -> None:
        """Public entry point: make sure the configured assistant is usable."""
        pinned = (os.getenv("VAPI_ASSISTANT_ID", "") or "").strip()
        if not pinned:
            return
        self._sync_assistant_url(pinned)

    def _ensure_assistant(self) -> str:
        pinned = os.getenv("VAPI_ASSISTANT_ID", "") or os.getenv("VAPI_ASSISTANT_ID")
        if pinned and pinned.strip():
            pinned = pinned.strip()
            self._sync_assistant_url(pinned)
            return pinned
        if self._assistant_id:
            return self._assistant_id
        with self._lock:
            if self._assistant_id:
                return self._assistant_id
            existing = self._request("GET", "/assistant")
            if isinstance(existing, list):
                for a in existing:
                    if (a.get("name") or "").startswith("bizstack-voice"):
                        self._assistant_id = a["id"]
                        self._sync_assistant_url(a["id"])
                        return a["id"]
            created = self._request("POST", "/assistant", {
                "name": "bizstack-voice",
                "model": {
                    "provider": "custom-llm",
                    "url": self._llm_url(),
                    "model": "voice-agent",
                },
                "firstMessage": "Hey, thanks for reaching out — how can I help?",
                "voice": {
                    "provider": "11labs",
                    "model": "eleven_turbo_v2_5",
                    "voiceId": "ryan",
                    "stability": 0.5,
                    "similarityBoost": 0.75,
                },
            })
            self._assistant_id = created["id"]
            return created["id"]

    def _ensure_phone(self, assistant_id: str) -> str:
        pinned = os.getenv("VAPI_PHONE_NUMBER_ID", "").strip()
        if pinned:
            return pinned
        if self._phone_id:
            return self._phone_id
        with self._lock:
            if self._phone_id:
                return self._phone_id
            existing = self._request("GET", "/phone-number")
            if isinstance(existing, list):
                for p in existing:
                    if (p.get("name") or "").startswith("bizstack-voice"):
                        self._phone_id = p["id"]
                        return p["id"]
            created = self._request("POST", "/phone-number", {
                "provider": "vapi",
                "name": "bizstack-voice",
                "assistantId": assistant_id,
                "numberDesiredAreaCode": os.getenv("VAPI_AREA_CODE", "757"),
            })
            self._phone_id = created["id"]
            return created["id"]

    @staticmethod
    def _e164(number: str) -> str:
        """A usable E.164 number, or ``""``.

        The old fallback returned ``"+" + digits`` for anything, so a lead with
        a five-digit placeholder became ``"+12345"`` and was handed to the
        carrier. Guessing is not acceptable on a residential number.
        """
        digits = "".join(ch for ch in (number or "").strip() if ch.isdigit())
        if len(digits) == 11 and digits.startswith("1"):
            return "+" + digits
        if len(digits) == 10:
            return "+1" + digits
        return ""

    def create_ai_outbound_call(self, to: str, context: str = "", notes: str = "") -> str:
        if not self.is_configured():
            raise RuntimeError("Vapi is not configured (VAPI_API_KEY missing).")
        customer = self._e164(to)
        if not customer:
            # Validate before _ensure_assistant/_ensure_phone: those create a
            # real assistant and buy a phone number, which must never happen
            # just because someone passed a malformed lead number.
            raise ValueError(f"Vapi: not a usable phone number: {to!r}")
        assistant_id = self._ensure_assistant()
        phone_id = self._ensure_phone(assistant_id)
        body = {
            "assistantId": assistant_id,
            "phoneNumberId": phone_id,
            "customer": {"number": customer},
        }
        seed = (context or "").strip() or (notes or "").strip()
        if seed:
            body["assistantOverrides"] = {
                "firstMessage": seed,
                "model": {
                    "provider": "custom-llm",
                    "url": self._llm_url(),
                    "model": "voice-agent",
                    "messages": [{"role": "system", "content": seed}],
                },
            }
        created = self._request("POST", "/call", body)
        return created.get("id") or ""