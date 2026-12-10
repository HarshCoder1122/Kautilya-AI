import os
import re
import json
import uuid
import asyncio
import time as _time
import sys
from datetime import datetime
from dotenv import load_dotenv

from livekit import rtc, api
from livekit.agents import (
    AutoSubscribe,
    JobContext,
    WorkerOptions,
    cli,
    Agent,
    AgentSession,
)
from livekit.agents.llm import ChatMessage
from livekit.plugins import sarvam, silero, cartesia, google, elevenlabs
from livekit.agents import tts as _tts
try:
    # Canonical home in every livekit-agents 1.x; `tts.DEFAULT_API_CONNECT_OPTIONS`
    # no longer exists in newer releases (1.9+), which crashed this import.
    from livekit.agents import DEFAULT_API_CONNECT_OPTIONS as _DEFAULT_CONN_OPTS
except ImportError:
    _DEFAULT_CONN_OPTS = _tts.DEFAULT_API_CONNECT_OPTIONS
from livekit.agents.utils import shortuuid as _shortuuid
import httpx as _httpx
from services.llm_service import call_vertex_gemini


# ============== Custom RevealIQ TTS (streams raw PCM from /v1/audio/stream) ==============
class RevealIQTTS(_tts.TTS):
    def __init__(self, *, base_url: str, api_key: str, model: str, voice: str, speed: float = 1.0):
        super().__init__(
            capabilities=_tts.TTSCapabilities(streaming=False),
            sample_rate=24000,
            num_channels=1,
        )
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._model = model
        self._voice = voice
        self._speed = speed

    def synthesize(self, text, *, conn_options=_DEFAULT_CONN_OPTS):
        return _RevealIQChunkedStream(tts=self, input_text=text, conn_options=conn_options)


class _RevealIQChunkedStream(_tts.ChunkedStream):
    async def _run(self, output_emitter):
        output_emitter.initialize(
            request_id=_shortuuid(),
            sample_rate=self._tts.sample_rate,
            num_channels=self._tts.num_channels,
            mime_type="audio/pcm",
            stream=False,
        )
        headers = {"Content-Type": "application/json"}
        if self._tts._api_key and self._tts._api_key != "none":
            headers["Authorization"] = f"Bearer {self._tts._api_key}"
        payload = {
            "model": self._tts._model,
            "input": self._input_text,
            "voice": self._tts._voice,
            "speed": self._tts._speed,
        }
        async with _httpx.AsyncClient(timeout=60) as client:
            async with client.stream("POST", f"{self._tts._base_url}/v1/audio/stream", json=payload, headers=headers) as resp:
                resp.raise_for_status()
                async for chunk in resp.aiter_bytes(2048):
                    if chunk:
                        output_emitter.push(chunk)
        output_emitter.flush()

load_dotenv()

# Force unbuffered output for faster logs on HF
sys.stdout.reconfigure(line_buffering=True) if hasattr(sys.stdout, 'reconfigure') else None

# ---- Module-level pre-warm (runs ONCE when worker process starts) ----
_PREWARMED_VAD = None

def _get_vad():
    global _PREWARMED_VAD
    if _PREWARMED_VAD is None:
        _PREWARMED_VAD = silero.VAD.load()
        print("[PreWarm] VAD loaded", flush=True)
    return _PREWARMED_VAD

# Call this at module load time so idle workers are ready:
try:
    _get_vad()
    print("[PreWarm] VAD pre-loaded at startup", flush=True)
except Exception as e:
    print(f"[PreWarm] VAD warmup failed: {e}", flush=True)

# ============== Firebase Admin Initialization ==============
db = None
FIREBASE_AVAILABLE = False
firestore = None  # populated after init

def initialize_firebase():
    global db, FIREBASE_AVAILABLE, firestore
    try:
        import firebase_admin
        from firebase_admin import credentials, firestore as _firestore
        if not firebase_admin._apps:
            sa_json = os.environ.get("FIREBASE_SERVICE_ACCOUNT_JSON")
            if sa_json:
                try:
                    info = json.loads(sa_json)
                    cred = credentials.Certificate(info)
                    firebase_admin.initialize_app(cred)
                except:
                    if os.path.exists(sa_json):
                        cred = credentials.Certificate(sa_json)
                        firebase_admin.initialize_app(cred)
            if not firebase_admin._apps:
                try: firebase_admin.initialize_app()
                except: pass
        if firebase_admin._apps:
            db = _firestore.client()
            firestore = _firestore
            FIREBASE_AVAILABLE = True
            print("[Firebase] Connected and Ready", flush=True)
    except Exception as e:
        print(f"[Firebase Error] {e}", flush=True)

initialize_firebase()


# ============== Helpers ==============
GEMINI_LIVE_MODEL = os.environ.get("GEMINI_LIVE_MODEL", "gemini-3.1-flash-live-preview")

# Indian-accent / pronunciation guidance appended to Gemini Live system prompts.
INDIAN_ACCENT_INSTRUCTION = (
    "VOICE & ACCENT INSTRUCTIONS:\n"
    "- Speak in a natural Indian English accent (like a native Indian speaker from India).\n"
    "- Do NOT use a generic American or British accent.\n"
    "- When the user speaks Hindi or Hinglish, respond in Hindi/Hinglish written in the same script.\n"
    "- Pronounce Indian names, words and places the Indian way (e.g. 'Mumbai', 'Delhi', 'Bharat', 'Namaste').\n"
    "- Keep tone warm, polite, conversational and human — like a helpful Indian customer support agent.\n"
)


def _is_phone_like(s: str) -> bool:
    if not s:
        return False
    s = s.strip()
    if s.startswith("+"):
        return True
    digits = s.replace("-", "").replace(" ", "")
    return digits.isdigit() and len(digits) >= 7


def _phone_variants(raw: str):
    """Return all reasonable lookup keys for a phone number."""
    if not raw:
        return []
    s = raw.strip()
    no_plus = s.lstrip("+")
    out = []
    for v in (s, no_plus, "+" + no_plus):
        if v and v not in out:
            out.append(v)
    # Strip likely country code (91 for India) — best-effort
    if no_plus.startswith("91") and len(no_plus) >= 12:
        local = no_plus[2:]
        for v in (local, "+91" + local):
            if v not in out:
                out.append(v)
    return out


def _extract_phone_from_token(tok: str):
    """Return the token if it looks like a phone number, else None."""
    if not tok:
        return None
    t = tok.strip()
    if t.startswith("+") and t[1:].replace("-", "").isdigit():
        return t
    digits = t.replace("-", "").replace(" ", "")
    if digits.isdigit() and len(digits) >= 7:
        return t
    return None


def _ids_match(left: str, right: str) -> bool:
    """Loose but explicit match for provider call identifiers."""
    if not left or not right:
        return False
    return str(left).strip() == str(right).strip()


def _clean_placeholders(text: str) -> str:
    """Removes raw template variables like {name}, {email_id} if they weren't resolved."""
    if not text: return ""
    return re.sub(r'\{[a-zA-Z0-9_ \-]+\}', '', text).strip()


def _build_kb_context(kb_files, max_chars: int = 6000) -> str:
    """Condense an agent's knowledge base into a bounded text block for the system
    prompt. Realtime voice models (incl. Gemini Live) set their instructions ONCE
    at session start and can't do per-turn RAG, so we hand them the KB up-front.
    We use the stored semantic `chunks` (falling back to raw `content`) and cap the
    total size so instructions stay manageable."""
    if not kb_files:
        return ""
    parts, total = [], 0
    for f in kb_files[:10]:
        if total >= max_chars:
            break
        name = (f.get('name') or 'document').strip()
        chunks = [c for c in (f.get('chunks') or []) if isinstance(c, str) and c.strip()]
        body = "\n".join(chunks) if chunks else (f.get('content') or '')
        body = body.strip()
        if not body:
            continue
        remaining = max_chars - total
        if len(body) > remaining:
            body = body[:remaining]
        parts.append(f"### {name}\n{body}")
        total += len(body)
    if not parts:
        return ""
    return (
        "\n\nKNOWLEDGE BASE — authoritative reference for this agent. Use these "
        "facts to answer questions when relevant; never contradict or invent "
        "details beyond them:\n\n" + "\n\n".join(parts)
    )


def _resolve_agent_id(room_name: str):
    """Best-effort parser for LiveKit room names.

    Web (dashboard) format:           voice-<agent_id>--<short_uuid>
    Vobiz / SIP room formats seen:    voice-_+<phone>_<call_uuid>
                                      voice-+<phone>_<call_uuid>
                                      voice-<phone>_<call_uuid>
    For SIP rooms we return the **phone number** as `agent_id` (it acts as the
    lookup key for `active_calls`) and the trailing token as `call_id`.
    """
    clean = (room_name or "").replace("sip:", "").replace("sip-", "")
    parts = clean
    if "voice-" in parts:
        parts = clean.split("voice-", 1)[-1]

    # ---- Web call: <agent_id>--<short_uuid> ----
    if "--" in parts:
        agent_id, call_id = parts.split("--", 1)
        agent_id = (agent_id or "").lstrip("_")
        return agent_id, call_id or None

    # ---- SIP / telephony: pieces separated by underscores ----
    stripped = parts.lstrip("_")
    if "_" in stripped:
        tokens = [t for t in stripped.split("_") if t]
        phone = None
        for tok in tokens:
            ph = _extract_phone_from_token(tok)
            if ph:
                phone = ph
                break
        # Last token (which isn't the phone) = call uuid
        call_id = None
        for tok in reversed(tokens):
            if _extract_phone_from_token(tok) is None:
                call_id = tok
                break
        if phone:
            return phone, call_id
        # Fallback: keep the whole stripped string
        return stripped, None

    return stripped or None, None


def _looks_like_sip_room(room_name: str, room: rtc.Room) -> bool:
    if not room_name:
        return False
    rn = room_name.lower()
    # 1. Web calls always use '--' separator
    if "--" in rn:
        return False
    # 2. Check identity of participants
    for p in (room.remote_participants or {}).values():
        if (p.identity or "").lower().startswith("sip"):
            return True
    # 3. Check room name patterns
    if "sip" in rn:
        return True
    if rn.startswith("voice-") and "_" in rn:
        after = rn.split("voice-", 1)[-1]
        if after.startswith("_+") or after.startswith("+"):
            return True
        # Check if it resolves to a phone number
        aid, _ = _resolve_agent_id(room_name)
        if aid and _is_phone_like(aid):
            return True
    return False


async def _lookup_by_phone(phone_raw: str, call_id: str = None):
    """Resolve (agent_doc, agent_id) for a phone number, race-safe.

    Strategy:
      1. **FIFO claim** — read `active_calls/<phone>/pending` ordered by
         created_at ASC, transactionally mark the OLDEST unclaimed entry as
         claimed and return its agent_id. This survives the case where two
         simultaneous calls to the same phone wrote into `active_calls`
         within milliseconds of each other (latest-wins would mis-route the
         first call to the second call's agent).
      2. **Top-level fallback** — if no pending docs exist (e.g. webhook
         ran before this code shipped, or campaign worker only wrote the
         legacy shape), fall back to the latest-wins `active_calls/<phone>`
         document to remain backwards-compatible.
    """
    if not (db and phone_raw):
        return None, None

    for v in _phone_variants(phone_raw):
        pending_call_already_claimed = False

        # ---- 1. Deterministic lookup by call_id (NEW) ----
        try:
            if call_id:
                pending_ref = db.collection('active_calls').document(v).collection('pending').document(call_id)
                
                @firestore.transactional
                def _claim_deterministic(tx, ref):
                    snap = ref.get(transaction=tx)
                    if not snap.exists:
                        return None
                    data = snap.to_dict() or {}
                    if data.get('claimed'):
                        return {"_already_claimed": True, **data}
                    tx.update(ref, {"claimed": True, "claimed_at": firestore.SERVER_TIMESTAMP})
                    return data

                tx_result = _claim_deterministic(db.transaction(), pending_ref)
                if tx_result and tx_result.get('_already_claimed'):
                    pending_call_already_claimed = True
                    print(f"[Config] active_calls/{v}/pending/{call_id} already claimed; rejecting duplicate room", flush=True)
                    continue
                if tx_result and tx_result.get('agent_id'):
                    mapped = tx_result['agent_id']
                    agent_doc = db.collection('agents').document(mapped).get()
                    if agent_doc.exists:
                        print(f"[Config] 🎯 active_calls/{v}/pending/{call_id} → agent {mapped} (Deterministic)", flush=True)
                        return agent_doc, mapped
        except Exception as e:
            print(f"[Config] Deterministic claim error on {v}/{call_id}: {e}", flush=True)

        # ---- 2. FIFO claim fallback ----
        # In standard SIP mode, LiveKit generates a random suffix (call_id)
        # which won't match the Vobiz CallUUID. If the deterministic lookup
        # above failed, we fall back to FIFO claim to catch the pending call.
        try:
            pending_q = (db.collection('active_calls').document(v)
                           .collection('pending')
                           .where(filter=firestore.FieldFilter('claimed', '==', False))
                           .where(filter=firestore.FieldFilter('completed', '!=', True))
                           .order_by('created_at')
                           .limit(1))
            pending_docs = list(pending_q.stream())
            if pending_docs:
                claim_ref = pending_docs[0].reference

                @firestore.transactional
                def _claim_fifo(tx, ref):
                    snap = ref.get(transaction=tx)
                    if not snap.exists:
                        return None
                    data = snap.to_dict() or {}
                    if data.get('claimed'):
                        return None
                    tx.update(ref, {"claimed": True,
                                     "claimed_at": firestore.SERVER_TIMESTAMP})
                    return data

                tx_result = _claim_fifo(db.transaction(), claim_ref)
                if tx_result and tx_result.get('agent_id'):
                    mapped = tx_result['agent_id']
                    agent_doc = db.collection('agents').document(mapped).get()
                    if agent_doc.exists:
                        print(f"[Config] 🎯 active_calls/{v}/pending → agent {mapped} (FIFO claim)", flush=True)
                        return agent_doc, mapped
        except Exception as e:
            print(f"[Config] FIFO claim error on {v}: {e}", flush=True)

        # ---- 3. Legacy top-level doc fallback ----
        try:
            if pending_call_already_claimed:
                continue
            call_doc = db.collection('active_calls').document(v).get()
            if call_doc.exists:
                call_data = call_doc.to_dict() or {}
                stored_call_id = call_data.get('call_uuid') or call_data.get('call_id')
                # Only skip if we have BOTH IDs and they strictly mismatch.
                # If room_call_id is a random suffix, we ignore the mismatch.
                is_real_uuid = len(str(call_id)) > 15 
                if call_id and stored_call_id and is_real_uuid and not _ids_match(call_id, stored_call_id):
                    print(f"[Config] Skipping active_calls/{v} legacy mapping: mismatch {call_id} vs {stored_call_id}", flush=True)
                    continue
                mapped = call_data.get('agent_id')
                if mapped:
                    doc = db.collection('agents').document(mapped).get()
                    if doc.exists:
                        print(f"[Config] 🎯 active_calls/{v} → agent {mapped} (legacy)", flush=True)
                        return doc, mapped
        except Exception as e:
            print(f"[Config] active_calls/{v} lookup error: {e}", flush=True)
    return None, None


async def _cleanup_pending_doc(phone: str, call_id: str):
    """Mark the pending doc as completed so it never gets re-claimed."""
    if not (db and phone and call_id):
        return
    try:
        for v in _phone_variants(phone):
            ref = db.collection('active_calls').document(v).collection('pending').document(call_id)
            
            def _update_doc():
                snap = ref.get()
                if snap.exists:
                    ref.update({
                        "completed": True,
                        "completed_at": firestore.SERVER_TIMESTAMP,
                        "claimed": True,
                    })
                    return True
                return False

            updated = await asyncio.to_thread(_update_doc)
            if updated:
                print(f"[Cleanup] Marked pending/{call_id} as completed for {v}", flush=True)
                break
    except Exception as e:
        print(f"[Cleanup] Error: {e}", flush=True)


async def _lookup_by_call_id(call_id: str):
    if not (db and call_id):
        return None, None
    try:
        m_ref = db.collection('call_mappings').document(call_id)

        @firestore.transactional
        def _claim_call_mapping(tx, ref):
            snap = ref.get(transaction=tx)
            if not snap.exists:
                return None
            data = snap.to_dict() or {}
            if data.get('worker_claimed'):
                return {"_already_claimed": True, **data}
            if data.get('agent_id'):
                tx.set(ref, {
                    "worker_claimed": True,
                    "worker_claimed_at": firestore.SERVER_TIMESTAMP,
                }, merge=True)
            return data

        data = _claim_call_mapping(db.transaction(), m_ref)
        if data and data.get('_already_claimed'):
            print(f"[Config] call_mappings/{call_id} already claimed; rejecting duplicate room", flush=True)
            return None, "__already_claimed__"
        mapped = (data or {}).get('agent_id')
        if mapped:
            doc = db.collection('agents').document(mapped).get()
            if doc.exists:
                print(f"[Config] 🎯 call_mappings/{call_id} → agent {mapped} (global claim)", flush=True)
                return doc, mapped
    except Exception as e:
        print(f"[Config] call_mappings/{call_id} lookup error: {e}", flush=True)
    return None, None


async def _lookup_by_vobiz_number(phone_raw: str):
    if not (db and phone_raw):
        return None, None
    try:
        for v in _phone_variants(phone_raw):
            results = db.collection('agents').where(filter=firestore.FieldFilter('vobiz_number', '==', v)).limit(1).get()
            if results:
                d = results[0]
                if d.exists:
                    print(f"[Config] 🎯 agent.vobiz_number={v} → agent {d.id}", flush=True)
                    return d, d.id
    except Exception as e:
        print(f"[Config] vobiz_number lookup error: {e}", flush=True)
    return None, None


async def _resolve_agent_doc(ctx: JobContext, parsed_id: str, call_id: str, is_sip: bool):
    """Resolve the Firestore agent document.

    Web calls: `parsed_id` IS the agent UUID — direct hit, zero retries.
    SIP calls: `parsed_id` is the customer phone number; we look it up in
    `active_calls`, then `call_mappings`, then by `vobiz_number`. Each lookup
    retries up to ~3s to wait out webhook write latency.
    """
    if not (FIREBASE_AVAILABLE and db) or not parsed_id:
        return None, parsed_id

    if not is_sip:
        # Web call → parsed_id is the agent UUID
        try:
            doc = db.collection('agents').document(parsed_id).get()
            if doc.exists:
                return doc, parsed_id
        except Exception as e:
            print(f"[Config] Direct agent lookup failed: {e}", flush=True)
        return None, parsed_id

    # ---------- SIP path ----------
    print(f"[Config] SIP fallback chain → phone={parsed_id} call_id={call_id}", flush=True)

    # Pass 1: try every signal up-front. Increased check frequency for faster startup.
    for attempt in range(15):  # ~3s with 0.2s sleeps
        # 1. Global call-id claim. This prevents duplicate rooms for the same
        # provider call from starting two agent sessions across phone variants.
        doc, aid = await _lookup_by_call_id(call_id)
        if aid == "__already_claimed__":
            return None, parsed_id
        if doc:
            try:
                ctx.room.metadata = json.dumps({"resolved_agent_id": aid, "resolved_call_id": call_id})
            except Exception:
                pass
            return doc, aid

        # 2. active_calls by phone (set by trigger_vobiz_call BEFORE dial)
        doc, aid = await _lookup_by_phone(parsed_id, call_id)
        if doc:
            try:
                ctx.room.metadata = json.dumps({"resolved_agent_id": aid, "resolved_call_id": call_id or ""})
            except Exception:
                pass
            return doc, aid

        # 3. Look at any SIP participants that have joined
        try:
            for _, p in (ctx.room.remote_participants or {}).items():
                identity = (p.identity or "")
                # Identity examples: "sip_+911171366938", "sip-+911...", "+911..."
                identity_clean = identity.replace("sip-", "")
                if identity_clean.startswith("sip_"):
                    identity_clean = identity_clean[len("sip_"):]
                # Try the full cleaned identity AND any embedded tokens
                candidates = [identity_clean]
                for tok in identity_clean.split("_"):
                    if _extract_phone_from_token(tok):
                        candidates.append(tok)
                for c in candidates:
                    doc, aid = await _lookup_by_phone(c, call_id)
                    if doc:
                        try:
                            ctx.room.metadata = json.dumps({"resolved_agent_id": aid, "resolved_call_id": call_id or ""})
                        except Exception:
                            pass
                        return doc, aid
        except Exception as e:
            print(f"[Config] participant scan error: {e}", flush=True)

        if attempt < 14:
            await asyncio.sleep(0.2)

    # 4. Last resort: agent document with this phone as vobiz_number
    doc, aid = await _lookup_by_vobiz_number(parsed_id)
    if doc:
        return doc, aid

    return None, parsed_id


def _build_voice_llm():
    """LLM for the STT→LLM→TTS voice pipeline. Vertex AI when configured,
    otherwise the free providers, lowest latency first (Groq → Gemini API →
    the rest; see services/llm_providers.voice_llm_targets). With more than
    one available they're wrapped in LiveKit's FallbackAdapter, so a 429 on
    one provider moves the turn to the next instead of going silent."""
    from services.llm_providers import voice_llm_targets
    plugins = []
    for kind, cfg in voice_llm_targets():
        try:
            if kind == "vertex":
                from config import VERTEX_PROJECT_ID, VERTEX_LOCATION, VERTEX_CREDENTIALS
                # Explicit budget=0 so a real-time voice turn never pays for a
                # hidden reasoning pass — TTFT matters here more than anywhere else.
                plugins.append(google.LLM(model=cfg["model"], vertexai=True,
                                          project=VERTEX_PROJECT_ID, location=VERTEX_LOCATION,
                                          credentials=VERTEX_CREDENTIALS,
                                          thinking_config={"thinking_budget": 0}))
            elif kind == "gemini":
                plugins.append(google.LLM(model=cfg["model"], api_key=cfg["api_key"], vertexai=False,
                                          thinking_config={"thinking_budget": 0}))
            else:
                from livekit.plugins import openai as lk_openai
                kwargs = dict(model=cfg["model"], base_url=cfg["base_url"], api_key=cfg["api_key"])
                if "gpt-oss" in cfg["model"]:
                    # Keep the reasoning pass minimal for a fast first word.
                    kwargs["reasoning_effort"] = "low"
                try:
                    plugins.append(lk_openai.LLM(**kwargs))
                except TypeError:
                    kwargs.pop("reasoning_effort", None)   # older plugin versions
                    plugins.append(lk_openai.LLM(**kwargs))
            print(f"[Agent] Voice LLM option: {kind}:{cfg.get('provider', kind)}:{cfg['model']}", flush=True)
        except Exception as e:
            print(f"[Agent] Voice LLM option {kind}/{cfg.get('model')} unavailable: {e}", flush=True)
    if not plugins:
        raise RuntimeError("No LLM provider configured for voice agents — set GROQ_API_KEY or "
                           "GEMINI_API_KEY (or NVIDIA_API_KEY / OPENROUTER_API_KEY)")
    if len(plugins) == 1:
        return plugins[0]
    try:
        from livekit.agents.llm import FallbackAdapter
        return FallbackAdapter(plugins)
    except Exception as e:
        print(f"[Agent] FallbackAdapter unavailable ({e}) — using first voice LLM only", flush=True)
        return plugins[0]


def _gemini_live_auth_kwargs():
    """Gemini Live auth when Vertex isn't configured: the free Gemini API key."""
    from services.llm_providers import registry
    reg = registry()
    if "vertex" in reg or "gemini" not in reg:
        return {}
    return {"api_key": reg["gemini"]["keys"][0], "vertexai": False}


def _resolve_gemini_model(db_model: str) -> str:
    """Map the dashboard's friendly Gemini aliases to a real, currently-supported
    Live API model id. The legacy `gemini-2.0-flash-exp` is no longer offered
    by Google; we now default to `gemini-3.1-flash-live-preview`.
    """
    default = GEMINI_LIVE_MODEL  # gemini-3.1-flash-live-preview
    if not db_model:
        return default
    m = db_model.lower().strip()

    # Friendly aliases coming from the Studio dropdown
    aliases = {
        "gemini-live": default,
        "gemini-flash-live": default,
        "gemini-2.0-flash": default,
        "gemini-2.0-flash-live": default,
        "gemini-2.0-flash-exp": default,   # legacy / discontinued
        "gemini-2.5-flash": default,
        "gemini-2.5-flash-live": default,
    }
    if m in aliases:
        return aliases[m]

    # If it already looks like a real live-preview model id, pass it through.
    if "live" in m and "preview" in m:
        return db_model

    return default


# ============== Agent ==============
# Integration tools — registered as @function_tool so the voice LLM can invoke
# them mid-call. Each one dispatches to services.integration_tools using the
# owning user's uid (captured from the agent doc at session start).
try:
    from livekit.agents.llm import function_tool
    _HAS_FUNCTION_TOOL = True
except ImportError:
    _HAS_FUNCTION_TOOL = False
    def function_tool(*a, **kw):
        def _wrap(f): return f
        return _wrap


def _clean_tts_token(token):
    """Space-PRESERVING clean for streaming tokens. clean_text_for_tts() ends
    with .strip(), which would glue adjacent streamed tokens together
    ('Hello'+' there' -> 'Hellothere'). Here we keep the token's leading/
    trailing whitespace and only clean the inner text, so word boundaries
    survive the token stream."""
    from services.tts_service import clean_text_for_tts
    if not token:
        return token
    lead = " " if token[:1].isspace() else ""
    trail = " " if token[-1:].isspace() else ""
    core = clean_text_for_tts(token)
    if not core:
        return " " if (lead or trail) else ""
    return f"{lead}{core}{trail}"


# ---- TTS text-cleaning wrapper — filters special characters before synthesis ----
class _CleanStreamProxy:
    """Proxies a SynthesizeStream, cleaning every text token as it is pushed.
    Streaming TTS (e.g. Sarvam) is driven by AgentSession via stream()/push_text,
    NOT synthesize() — so this is what actually prevents raw signs/symbols from
    being spoken mid-call. All other calls delegate to the wrapped stream."""
    def __init__(self, inner_stream):
        self._inner = inner_stream

    def push_text(self, token):
        cleaned = _clean_tts_token(token)
        if cleaned:
            self._inner.push_text(cleaned)

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def __aiter__(self):
        return self._inner.__aiter__()

    async def __aenter__(self):
        return await self._inner.__aenter__()

    async def __aexit__(self, *a):
        return await self._inner.__aexit__(*a)


class _CleanTTSWrapper(_tts.TTS):
    """Wraps any TTS to filter special characters before synthesis so output
    sounds natural and human-like. Mathematical operators (<=, >=, ->), markdown,
    programming symbols etc. are converted to spoken-word equivalents. Cleans
    BOTH the one-shot synthesize() path and the streaming stream()/push_text
    path (the latter matters for streaming-only providers like Sarvam)."""
    def __init__(self, inner_tts):
        super().__init__(
            capabilities=inner_tts.capabilities,
            sample_rate=inner_tts.sample_rate,
            num_channels=inner_tts.num_channels,
        )
        self._inner = inner_tts

    def synthesize(self, text, **kwargs):
        from services.tts_service import clean_text_for_tts
        cleaned = clean_text_for_tts(text)
        return self._inner.synthesize(cleaned, **kwargs)

    def stream(self, **kwargs):
        return _CleanStreamProxy(self._inner.stream(**kwargs))

    def prewarm(self):
        try:
            return self._inner.prewarm()
        except AttributeError:
            return None

    async def aclose(self):
        return await self._inner.aclose()


class KautilyaAgent(Agent):
    def __init__(self, owner_uid=None, **kwargs):
        if 'instructions' not in kwargs:
            kwargs['instructions'] = "You are Kautilya AI assistant."
        super().__init__(**kwargs)
        self._owner_uid = owner_uid

    def _exec_tool(self, name, args):
        if not self._owner_uid:
            return {"ok": False, "error": "no owner uid bound to agent"}
        try:
            from services.integration_tools import execute_tool
            return execute_tool(self._owner_uid, name, args)
        except Exception as e:
            return {"ok": False, "error": str(e)}

    @function_tool()
    async def send_whatsapp(self, to: str, message: str):
        """Send a WhatsApp message. to: recipient phone in E.164. message: text body."""
        return await asyncio.to_thread(self._exec_tool, "send_whatsapp", {"to": to, "message": message})

    @function_tool()
    async def post_slack(self, message: str):
        """Post a message to the user's configured Slack channel."""
        return await asyncio.to_thread(self._exec_tool, "post_slack", {"message": message})

    @function_tool()
    async def create_calendar_event(self, title: str, start: str, end: str, description: str = "", attendees: list = None, tz: str = "Asia/Kolkata"):
        """Create a Google Calendar event. start/end are RFC3339 datetimes."""
        return await asyncio.to_thread(self._exec_tool, "create_calendar_event",
                                       {"title": title, "start": start, "end": end,
                                        "description": description, "attendees": attendees or [], "tz": tz})

    @function_tool()
    async def lookup_crm_contact(self, phone: str = "", email: str = ""):
        """Look up a contact in the connected CRM (HubSpot or Zoho) by phone or email."""
        return await asyncio.to_thread(self._exec_tool, "lookup_crm_contact", {"phone": phone, "email": email})

    @function_tool()
    async def log_crm_activity(self, contact_id: str, note: str, source: str = "hubspot"):
        """Append a note/activity to a CRM contact's timeline."""
        return await asyncio.to_thread(self._exec_tool, "log_crm_activity",
                                       {"contact_id": contact_id, "note": note, "source": source})

    @function_tool()
    async def create_or_update_crm_contact(self, phone: str = "", email: str = "",
                                           first_name: str = "", last_name: str = "",
                                           company: str = "", title: str = "", notes: str = ""):
        """Create a new CRM contact (or update an existing one matched by phone/email).
        Call this AS SOON as you have captured name/email/company from the caller — don't wait until call end."""
        return await asyncio.to_thread(self._exec_tool, "create_or_update_crm_contact", {
            "phone": phone, "email": email, "first_name": first_name, "last_name": last_name,
            "company": company, "title": title, "notes": notes,
        })

    @function_tool()
    async def send_gmail(self, to: str, subject: str, body: str, cc: str = ""):
        """Send an email from the owner's Gmail account. Use this to send call summary,
        case studies, pricing info, brochures, or any follow-up material the caller requested.
        HTML is allowed in the body."""
        return await asyncio.to_thread(self._exec_tool, "send_gmail",
                                       {"to": to, "subject": subject, "body": body, "cc": cc})

    @function_tool()
    async def read_sheet_rows(self, spreadsheet_id: str, search_column: str = "",
                              search_value: str = "", sheet_name: str = "Sheet1"):
        """Look up a contact's previous data in the CRM Google Sheet by phone or email.
        Use at the START of a call to check if the caller has prior history."""
        return await asyncio.to_thread(self._exec_tool, "read_sheet_rows",
                                       {"spreadsheet_id": spreadsheet_id, "search_column": search_column,
                                        "search_value": search_value, "sheet_name": sheet_name})

    @function_tool()
    async def update_sheet_row(self, spreadsheet_id: str, key_column: str, key_value: str,
                               values: list, sheet_name: str = "Sheet1"):
        """Save or update contact data in the CRM Google Sheet. Finds the existing row by
        key_column/key_value (phone), updates it in-place, or appends if new contact.
        Call this to persist conversation data so call continuity is maintained even after drops."""
        return await asyncio.to_thread(self._exec_tool, "update_sheet_row",
                                       {"spreadsheet_id": spreadsheet_id, "key_column": key_column,
                                        "key_value": key_value, "values": values, "sheet_name": sheet_name})

    @function_tool()
    async def append_sheet_row(self, spreadsheet_id: str, values: list, sheet_name: str = "Sheet1"):
        """Add a new row of data to a Google Sheet."""
        return await asyncio.to_thread(self._exec_tool, "append_sheet_row",
                                       {"spreadsheet_id": spreadsheet_id, "values": values,
                                        "sheet_name": sheet_name})

    @function_tool()
    async def create_spreadsheet(self, title: str, headers: list = None):
        """Create a new Google Sheet spreadsheet with a name and column headers."""
        return await asyncio.to_thread(self._exec_tool, "create_spreadsheet",
                                       {"title": title, "headers": headers})


async def entrypoint(ctx: JobContext):
    # START CONNECT AND LOOKUP IN PARALLEL
    connect_task = asyncio.create_task(ctx.connect(auto_subscribe=AutoSubscribe.AUDIO_ONLY))
    started_at = _time.time()

    print(f"[Agent] Rapid Startup for room: {ctx.room.name}", flush=True)

    system_prompt = "You are Kautilya AI assistant."
    welcome_message = "Hello, I am Kautilya."
    agent_language = "hi-IN"
    selected_model = "kautilya-daily"
    owner_uid = None
    agent_data = {}  # full agent doc dict — used for crm_spreadsheet_id, kb_files etc.
    crm_spreadsheet_id = ""  # Google Sheets CRM sheet ID (from agent config)
    # For OUTBOUND calls we dialed the number ourselves, so we already have it —
    # the dialer bakes it into room metadata as `to_number`. Captured below and
    # used as the lead's phone (no need to mine it out of the transcript).
    dialed_number = ""

    raw_agent_id, call_id = _resolve_agent_id(ctx.room.name)
    is_sip = _looks_like_sip_room(ctx.room.name, ctx.room)
    print(f"[Agent] Parsed agent_id={raw_agent_id} call_id={call_id} is_sip={is_sip}", flush=True)


    agent_voice = "shubh"
    handoff_enabled = False
    handoff_number = ""
    handoff_callback_message = "All our support team members are busy right now. Would you like to add a callback request?"

    # ----- FAST PATH: read agent config from room metadata (set by pre-warm) -----
    agent_id = raw_agent_id
    meta_loaded = False
    try:
        if ctx.room.metadata:
            meta = json.loads(ctx.room.metadata) or {}
            if isinstance(meta, dict) and meta.get("agent_id"):
                agent_id = meta["agent_id"]
                system_prompt = meta.get("system_prompt") or system_prompt
                welcome_message = meta.get("welcome_message") or welcome_message
                agent_language = meta.get("language") or agent_language
                selected_model = meta.get("model") or selected_model
                agent_voice = meta.get("voice") or agent_voice
                owner_uid = meta.get("uid")
                dialed_number = meta.get("to_number") or dialed_number
                meta_loaded = True
                print(f"[Config] ⚡ Loaded from room metadata: agent={agent_id} model={selected_model}", flush=True)
    except Exception as e:
        print(f"[Config] room.metadata parse warning: {e}", flush=True)

    if meta_loaded and is_sip and call_id:
        _, claim_status = await _lookup_by_call_id(call_id)
        if claim_status == "__already_claimed__":
            print(f"[Agent] Rejecting duplicate SIP metadata room: {ctx.room.name}", flush=True)
            try:
                if connect_task.done(): await connect_task
                else: connect_task.cancel(); await connect_task
            except: pass
            return

    # Fallback path: resolve via Firestore
    if not meta_loaded:
        doc, agent_id = await _resolve_agent_doc(ctx, raw_agent_id, call_id, is_sip)
        if doc and getattr(doc, 'exists', False):
            try:
                data = doc.to_dict() or {}
                agent_data = data  # stash for later (sheet CRM, KB links, etc.)
                system_prompt = data.get("system_prompt") or system_prompt
                welcome_message = data.get("welcome_message") or welcome_message
                agent_language = data.get("language") or agent_language
                selected_model = (data.get("model") or selected_model)
                agent_voice = data.get("voice") or agent_voice
                owner_uid = data.get("uid")
                crm_spreadsheet_id = data.get("crm_spreadsheet_id") or ""
                handoff_enabled = bool(data.get("handoff_enabled", False))
                handoff_number = data.get("handoff_number", "")
                handoff_callback_message = data.get("handoff_callback_message") or handoff_callback_message
                print(f"[Config] Loaded agent {agent_id} (Firestore)", flush=True)
            except Exception as e:
                print(f"[Config] Error reading agent doc: {e}", flush=True)
        else:
            if is_sip:
                print(f"[Agent] Rejecting SIP room without mapping: {ctx.room.name}", flush=True)
                try:
                    if connect_task.done(): await connect_task
                    else: connect_task.cancel(); await connect_task
                except: pass
                return
    
    system_prompt = _clean_placeholders(system_prompt)
    welcome_message = _clean_placeholders(welcome_message)

    # Knowledge base injection & config enrichment from Firestore
    if db and agent_id:
        try:
            def _load_agent_data():
                doc_snap = db.collection('agents').document(agent_id).get()
                if doc_snap and getattr(doc_snap, 'exists', False):
                    return doc_snap.to_dict() or {}
                return {}
            agent_data = await asyncio.to_thread(_load_agent_data)
            
            # Inject knowledge base
            kb_files = agent_data.get('knowledge_base') or []
            kb_ctx = _build_kb_context(kb_files)
            if kb_ctx:
                system_prompt += kb_ctx
                print(f"[KB] Injected {len(kb_files)} knowledge file(s) into voice agent instructions", flush=True)
            
            # Populate spreadsheet ID if not loaded
            if not crm_spreadsheet_id:
                crm_spreadsheet_id = agent_data.get("crm_spreadsheet_id") or ""
        except Exception as _ke:
            print(f"[Config] agent data load warning: {_ke}", flush=True)

    # Google Sheets CRM Auto-Creation:
    # If Google Sheets is connected, no HubSpot/Zoho connected, and crm_spreadsheet_id is empty,
    # auto-create a spreadsheet and save its ID to the agent config.
    if owner_uid and agent_id and not crm_spreadsheet_id:
        try:
            from services.integration_tools import _is_connected, execute_tool
            has_crm = _is_connected(owner_uid, 'hubspot') or _is_connected(owner_uid, 'zoho')
            has_sheets = _is_connected(owner_uid, 'google_sheets')
            if not has_crm and has_sheets:
                agent_name = (agent_data or {}).get("name") or agent_id
                title = f"Kautilya CRM - {agent_name}"
                print(f"[Sheets CRM] Auto-creating Google Sheet CRM: '{title}'...", flush=True)
                res = await asyncio.to_thread(execute_tool, owner_uid, "create_spreadsheet", {"title": title})
                if res.get("ok"):
                    crm_spreadsheet_id = res["spreadsheet_id"]
                    if db:
                        def _save_sheet_id():
                            db.collection('agents').document(agent_id).update({"crm_spreadsheet_id": crm_spreadsheet_id})
                        await asyncio.to_thread(_save_sheet_id)
                        print(f"[Sheets CRM] Auto-created spreadsheet ID: {crm_spreadsheet_id} and saved to agent doc", flush=True)
        except Exception as _se:
            print(f"[Sheets CRM] Auto-creation failed: {_se}", flush=True)

    if handoff_enabled:
        system_prompt += f"\n\nHANDOFF: If user wants human, say: \"{handoff_callback_message}\""

    # Inbound caller CRM enrichment — when a customer calls IN, look them up in
    # the owner's connected CRM by their SIP caller-id and inject what we know
    # so the agent can greet them by name and reference past context.
    # For inbound SIP, the caller phone is usually in raw_agent_id (Vobiz/Exotel
    # both pass it). For outbound, telephony_routes already did the lookup pre-call.
    caller_phone = ""
    if is_sip and raw_agent_id and _is_phone_like(raw_agent_id):
        caller_phone = raw_agent_id
    elif is_sip and call_id and _is_phone_like(call_id):
        caller_phone = call_id

    crm_context_line = ""
    if owner_uid and caller_phone:
        try:
            from services.integration_tools import _lookup_crm_contact
            crm = _lookup_crm_contact(owner_uid, {"phone": caller_phone})
            if crm.get("ok") and crm.get("contact"):
                c = crm["contact"]
                name = (c.get("firstname") or c.get("First_Name") or "").strip()
                last = (c.get("lastname") or c.get("Last_Name") or "").strip()
                company = (c.get("company") or c.get("Account_Name") or "").strip()
                stage = (c.get("lifecyclestage") or c.get("Lead_Status") or "").strip()
                cid = c.get("vid") or c.get("id") or c.get("contact_id") or ""
                parts = [f"{name} {last}".strip(), company, f"stage: {stage}" if stage else ""]
                summary = " | ".join(p for p in parts if p)
                if summary:
                    crm_context_line = (
                        f"\n\nINBOUND CALLER (from {crm['source']} CRM, phone {caller_phone}): {summary}. "
                        f"Contact ID: {cid}. Greet them by name. Use log_crm_activity with this contact_id to append notes."
                    )
                    print(f"[Inbound] CRM hit for {caller_phone}: {summary}", flush=True)
            else:
                crm_context_line = (
                    f"\n\nINBOUND CALLER: unknown number {caller_phone} — NOT in CRM. "
                    f"Politely ask for their name and email, then IMMEDIATELY call create_or_update_crm_contact "
                    f"with phone={caller_phone} so we capture this lead. Don't wait until call end."
                )
                print(f"[Inbound] CRM miss for {caller_phone} — instructed agent to create contact", flush=True)
        except Exception as _e:
            print(f"[Inbound] CRM lookup soft-fail: {_e}", flush=True)

    # Call-center playbook: instruct the agent to actively use CRM tools.
    system_prompt += crm_context_line + (
        "\n\nCALL-CENTER PROTOCOL (always follow):\n"
        "1. CAPTURE: If caller name / email / company isn't already provided above, ask conversationally — never robotically.\n"
        "2. VERIFY CRITICAL DETAILS: Since speech-to-text (STT) can mishear or hallucinate email spelling or phone digits, ALWAYS repeat the phone number or email back to the caller to confirm (e.g., 'Just to confirm, I have recorded your email as: name at domain dot com. Is that correct?' or repeat digits back individually). If they say it is wrong, ask them to spell it out or repeat it, and correct it before saving.\n"
        "3. UPSERT: The moment you have their name + (phone or email), call create_or_update_crm_contact. Don't batch it for later.\n"
        "4. LOG: As soon as you understand their issue or intent, call log_crm_activity with the contact_id to record what they said.\n"
        "5. SCHEDULE: If you commit to any follow-up with a time, call create_calendar_event before ending the call.\n"
        "6. ESCALATE: Use post_slack to alert the team if the issue is urgent or out-of-scope.\n"
        "7. EMAIL FOLLOW-UP: If the caller shares their email AND asks for information (case studies, pricing, brochure, etc.) or you discuss important action items, use send_gmail to email them a summary and the requested materials DURING the call — don't wait until later. Use links from the knowledge base when available.\n"
        "Speak naturally — do not narrate that you're 'logging' or 'saving' anything."
    )

    # Google Sheets CRM protocol — for users without HubSpot/Zoho, the agent can
    # read/write lead data from a configured Google Sheet. The sheet acts as a
    # lightweight CRM with phone as the primary key.
    if crm_spreadsheet_id and owner_uid:
        try:
            from services.integration_tools import _is_connected
            has_crm = _is_connected(owner_uid, 'hubspot') or _is_connected(owner_uid, 'zoho')
            has_sheets = _is_connected(owner_uid, 'google_sheets')
            if not has_crm and has_sheets:
                system_prompt += (
                    f"\n\nGOOGLE SHEETS CRM PROTOCOL (no HubSpot/Zoho connected — use this instead):\n"
                    f"- CRM Spreadsheet ID: {crm_spreadsheet_id}\n"
                    f"- Tab (sheet_name): 'CRM' — ALWAYS pass sheet_name='CRM' on every read/update.\n"
                    f"- Columns: Phone | Email | Name | Company | Intent | Last Call Summary | Last Call Date | Call Count | Status\n"
                    f"- At START of call: look up the caller by phone in column A using read_sheet_rows (spreadsheet_id='{crm_spreadsheet_id}', sheet_name='CRM', search_column='A', search_value=caller_phone).\n"
                    f"- If found: greet them by name, reference their previous intent/summary for continuity.\n"
                    f"- During call: capture name, email, company, intent as usual.\n"
                    f"- Before call ends (or if you sense the call may drop): save via update_sheet_row (spreadsheet_id='{crm_spreadsheet_id}', sheet_name='CRM', key_column='A', key_value=phone).\n"
                    f"- This ensures NO data is lost even if the call drops mid-conversation.\n"
                )
                print(f"[Config] 📊 Google Sheets CRM protocol enabled (sheet: {crm_spreadsheet_id[:20]}...)", flush=True)
        except Exception as _e:
            print(f"[Config] Sheets CRM check soft-fail: {_e}", flush=True)

    await connect_task

    is_gemini_live = "gemini" in (selected_model or "").lower()
    session = None
    agent_obj = None
    transcript_turns = []
    # Silence-watchdog state — any committed turn counts as activity; a USER
    # turn also clears the "already nudged" flag so the nudge→hangup cycle
    # restarts fresh every time the caller speaks.
    silence_state = {"last": _time.time(), "nudged": False}

    def _record_turn(role, content):
        silence_state["last"] = _time.time()
        if str(role).lower() == 'user':
            silence_state["nudged"] = False
        if not content: return
        text = str(content).strip()
        if not text: return
        if transcript_turns and transcript_turns[-1].get('role') == role:
            last = transcript_turns[-1].get('content', '')
            if text == last or text in last or last in text:
                transcript_turns[-1] = {"role": role, "content": text, "ts": _time.time()}
                return
        transcript_turns.append({"role": role, "content": text, "ts": _time.time()})

    def _attach_session_events(sess):
        if sess is None: return
        try:
            # ---- Multimodal / Gemini Realtime path ----
            @sess.on("conversation_item_added")
            def _on_item(ev):
                item = getattr(ev, 'item', None) or ev
                role = getattr(item, 'role', None) or 'unknown'
                content = getattr(item, 'text_content', None) or getattr(item, 'content', '')
                _record_turn(str(role).lower(), content)
        except: pass

        try:
            # ---- Standard VoiceAssistant / Pipeline path ----
            # Some versions use SpeechEvent with .transcript; others pass string.
            @sess.on("user_speech_committed")
            def _on_user_speech(ev):
                txt = getattr(ev, 'transcript', str(ev))
                _record_turn("user", txt)

            @sess.on("agent_speech_committed")
            def _on_agent_speech(ev):
                txt = getattr(ev, 'transcript', str(ev))
                _record_turn("assistant", txt)
        except: pass

    try:
        if is_gemini_live:
            api_model = _resolve_gemini_model(selected_model)
            gemini_instructions = f"{system_prompt}\n\n{INDIAN_ACCENT_INSTRUCTION}\nIMPORTANT: Greet with: \"{welcome_message}\""
            llm_kwargs = {
                "model": api_model,
                "voice": agent_voice if agent_voice in ["Puck", "Charon", "Kore", "Fenrir", "Aoede"] else "Puck",
                "instructions": gemini_instructions,
                "temperature": 0.8,
                **_gemini_live_auth_kwargs(),
            }
            try: llm_plugin = google.realtime.RealtimeModel(language=agent_language, **llm_kwargs)
            except: llm_plugin = google.realtime.RealtimeModel(**llm_kwargs)

            session = AgentSession(llm=llm_plugin)
            agent_obj = KautilyaAgent(instructions=gemini_instructions, owner_uid=owner_uid)
            _attach_session_events(session)
            await session.start(room=ctx.room, agent=agent_obj)

            greet_prompt = f"Greet me warmly in {agent_language} with: \"{welcome_message}\". Say it immediately."
            # Realtime models (Gemini Live) speak via generate_reply —
            # session.say() needs a TTS plugin the realtime session doesn't
            # have, so it silently failed (bare except) and the agent sat
            # quiet until the CALLER spoke first. generate_reply is the
            # canonical "speak first" API for realtime models.
            try:
                if hasattr(session, 'generate_reply'):
                    await session.generate_reply(instructions=greet_prompt)
                    print("[Agent] Gemini greet dispatched", flush=True)
                elif hasattr(session, 'say'):
                    await session.say(welcome_message)
            except Exception as _ge:
                print(f"[Agent] Gemini greet failed ({_ge}) — retrying via say()", flush=True)
                try: await session.say(welcome_message)
                except Exception: pass
        else:
            vad = _get_vad()
            stt = sarvam.STT(language=agent_language)
            
            # Map dynamic provider and voice
            voice_str = agent_voice or "sarvam:shubh"
            provider = "sarvam"
            voice_id = voice_str
            
            if ":" in voice_str:
                parts = voice_str.split(":", 1)
                provider = parts[0].lower()
                voice_id = parts[1]
            else:
                # Heuristic fallbacks for legacy/un-prefixed settings
                if voice_str.startswith(("hf_", "hm_", "af_", "am_")):
                    provider = "revealiq"
                elif len(voice_str) == 36 and "-" in voice_str:
                    provider = "cartesia"
                elif voice_str in ["21m00Tcm4TlvDq8ikWAM", "AZnzlk1XhkUvS5ch7s7i", "EXAVITQu4vr4xnSDxMaL", "ErXw9S1aaH7HBy8S4H2u", "Lcf7m3M63S7G38m7V8p7", "MF3m7V8p7m7V8p7m7V8p"]:
                    provider = "elevenlabs"

            print(f"[Agent] Configured TTS provider: {provider}, voice ID: {voice_id}", flush=True)

            if provider == "revealiq":
                model_name = "kokoro-hi" if ("hi" in voice_id.lower() or voice_id.startswith(("hf_", "hm_"))) else "kokoro-en"
                hf_token = os.environ.get("REVEALIQ_HF_TOKEN") or os.environ.get("HF_TOKEN") or "none"
                tts = RevealIQTTS(
                    base_url=os.environ.get("REVEALIQ_TTS_URL", "https://HarshSharma1212-RevealIQ-ASR.hf.space"),
                    api_key=hf_token,
                    model=model_name,
                    voice=voice_id,
                )
            elif provider == "cartesia":
                tts = cartesia.TTS(
                    voice=voice_id,
                    model="sonic-english"
                )
            elif provider == "elevenlabs":
                # Ensure ElevenLabs API key is mapped correctly for LiveKit plugin
                if "ELEVENLABS_API_KEY" in os.environ and "ELEVEN_API_KEY" not in os.environ:
                    os.environ["ELEVEN_API_KEY"] = os.environ["ELEVENLABS_API_KEY"]
                tts = elevenlabs.TTS(
                    voice_id=voice_id,
                    model="eleven_monolingual_v1"
                )
            else:
                # Default to Sarvam Bulbul v3
                tts = sarvam.TTS(target_language_code=agent_language, speaker=voice_id, model="bulbul:v3")

            # Talks to the provider directly (no hop through our own proxy),
            # which matters for a real-time voice turn.
            llm_plugin = _build_voice_llm()
            # Wrap TTS through the cleaner so special characters are filtered
            tts = _CleanTTSWrapper(tts)
            session = AgentSession(vad=vad, stt=stt, llm=llm_plugin, tts=tts)
            agent_obj = KautilyaAgent(instructions=system_prompt, owner_uid=owner_uid)
            _attach_session_events(session)
            await session.start(room=ctx.room, agent=agent_obj)
            await asyncio.sleep(0.8)
            await session.say(welcome_message)
    except Exception as e:
        print(f"[Agent] ❌ Session start failed: {e}", flush=True)
        return

    # ---- Silence watchdog: nudge after N sec of dead air, hang up after M ----
    # Configurable per agent (Agent Studio → "Silence Timeout" / "Call
    # Disconnect"). 0 disables that stage. Works for BOTH pipelines: the
    # Sarvam/Groq AgentSession and Gemini Live (RealtimeModel).
    def _cfg_secs(key, default):
        try:
            v = (agent_data or {}).get(key)
            if v is None or str(v).strip() == "":
                return default
            return max(0, int(float(v)))
        except Exception:
            return default
    silence_nudge_secs = _cfg_secs('silence_nudge_seconds', 15)
    silence_hangup_secs = _cfg_secs('silence_disconnect_seconds', 30)
    if silence_hangup_secs and silence_nudge_secs and silence_hangup_secs <= silence_nudge_secs:
        silence_hangup_secs = silence_nudge_secs + 10  # disconnect must come after the nudge

    _lang_hi = (agent_language or '').lower().startswith('hi')
    nudge_message = (agent_data or {}).get('silence_nudge_message') or (
        "Hello? Kya aap mujhe sun sakte hain?" if _lang_hi else "Hello? Are you still there?")
    goodbye_message = (agent_data or {}).get('silence_goodbye_message') or (
        "Koi baat nahi, yeh call ab end ho rahi hai. Aap kabhi bhi dobara call kar sakte hain. Dhanyavaad!" if _lang_hi
        else "It seems you're busy right now, so I'll end the call. Feel free to call back anytime. Thank you!")

    def _session_busy():
        # Don't count time as silence while the agent is speaking/thinking or
        # the caller is mid-utterance (long answers must not trigger a hangup).
        try:
            if 'speaking' in str(getattr(session, 'agent_state', '')).lower(): return True
            if 'thinking' in str(getattr(session, 'agent_state', '')).lower(): return True
        except Exception: pass
        try:
            if 'speaking' in str(getattr(session, 'user_state', '')).lower(): return True
        except Exception: pass
        return False

    async def _speak_nudge(text):
        try:
            if is_gemini_live and hasattr(session, 'generate_reply'):
                await session.generate_reply(instructions=(
                    f"The caller has been silent for a while. Gently check in — "
                    f"say something like: \"{text}\""))
            elif hasattr(session, 'say'):
                await session.say(text)
        except Exception as _ne:
            print(f"[Silence] nudge failed: {_ne}", flush=True)

    async def _hangup_call():
        # Deleting the room kicks every participant (incl. the SIP leg) — this
        # is the reliable way to hang up a phone call. The connection_state
        # change then breaks the watch loop and post-call analysis runs as usual.
        try:
            lkapi = api.LiveKitAPI()
            try:
                await lkapi.room.delete_room(api.DeleteRoomRequest(room=ctx.room.name))
            finally:
                try: await lkapi.aclose()
                except Exception: pass
            print("[Silence] Room deleted — call disconnected", flush=True)
        except Exception as _he:
            print(f"[Silence] delete_room failed ({_he}) — falling back to room.disconnect", flush=True)
            try: await ctx.room.disconnect()
            except Exception: pass

    while ctx.room.connection_state == rtc.ConnectionState.CONN_CONNECTED:
        await asyncio.sleep(1)
        if not (silence_nudge_secs or silence_hangup_secs):
            continue
        if _session_busy():
            silence_state["last"] = _time.time()
            continue
        idle = _time.time() - silence_state["last"]
        if silence_nudge_secs and not silence_state["nudged"] and idle >= silence_nudge_secs:
            print(f"[Silence] {int(idle)}s of dead air — nudging caller", flush=True)
            silence_state["nudged"] = True
            silence_state["last"] = _time.time()
            await _speak_nudge(nudge_message)
        elif silence_hangup_secs and idle >= (
                max(silence_hangup_secs - silence_nudge_secs, 5)
                if (silence_state["nudged"] and silence_nudge_secs) else silence_hangup_secs):
            print(f"[Silence] Still silent after nudge — saying goodbye and ending call", flush=True)
            try:
                if is_gemini_live and hasattr(session, 'generate_reply'):
                    await session.generate_reply(instructions=f"Briefly and politely say goodbye: \"{goodbye_message}\"")
                    await asyncio.sleep(2.5)
                elif hasattr(session, 'say'):
                    await session.say(goodbye_message)
                    await asyncio.sleep(0.5)
            except Exception: pass
            await _hangup_call()
            break

    # ========== SESSION ENDED — Persist transcript & call log ==========
    duration_seconds = int(_time.time() - started_at)
    print(f"[Agent] Session ended (duration {duration_seconds}s). Saving log...", flush=True)

    if not transcript_turns and session and hasattr(session, 'chat_ctx'):
        for m in getattr(session.chat_ctx, 'messages', []):
            _record_turn((getattr(m, 'role', '') or 'unknown').lower(), getattr(m, 'content', ''))

    convo_turns = [t for t in transcript_turns if t.get('role') in ('user', 'assistant')]
    transcript_text = "\n".join(f"{t['role'].upper()}: {t['content']}" for t in convo_turns).strip()
    msg_count = len(convo_turns)

    # Save transcript to global collection for compatibility with background analytics
    if FIREBASE_AVAILABLE and db and transcript_text and agent_id:
        try:
            t_doc = {
                "agent_id": agent_id,
                "call_id": call_id or ctx.room.name,
                "transcript": transcript_text,
                "created_at": firestore.SERVER_TIMESTAMP,
                "source": 'voice_sip' if is_sip else 'voice_web'
            }
            await asyncio.to_thread(db.collection('transcripts').add, t_doc)
            print(f"[Agent] Transcript saved for {agent_id} ({len(transcript_text)} chars)", flush=True)
        except Exception as e:
            print(f"[Agent] Transcript save warning: {e}", flush=True)

    summary = ""
    sentiment = "neutral"
    key_topics = []
    lead_fields = {}
    outcome_label = "completed" if transcript_text else "no_audio"

    print(f"[Agent] Analyzing transcript ({msg_count} turns, {len(transcript_text)} chars)...", flush=True)

    try:
        if transcript_text and msg_count >= 2:
            analysis_prompt = (
                "You are a call analyst. Extract JSON only:\n"
                '{"summary": "...", "sentiment": "positive|neutral|negative", "outcome": "...", "topics": [...], '
                '"lead": {"name": "...", "email": "...", "company": "...", "phone": "...", "intent": "...", "score": 0-10}, '
                '"follow_up": {"datetime": "ISO8601 datetime or empty string", "topic": "what the follow-up is about"}, '
                '"requested_materials": ["case_study", "pricing", "brochure", "demo"...or empty list if nothing was requested], '
                '"action_items": ["item1", "item2"...or empty list]}\n'
                "Use \"\" for anything not mentioned; never invent emails/phone digits.\n\n"
                f"TRANSCRIPT:\n{transcript_text[:6000]}"
            )
            # Post-call analysis uses Gemini Flash-Lite (Kautilya Fast) —
            # hardcoded to this specific lightweight model regardless of tier
            # registry swaps, since this path is timing-critical (see below), not
            # a quality showcase. Crucially we call it with thinking OFF
            # (max_thinking=False) and a hard read_timeout that bounds the real
            # HTTP request: this block runs after the room disconnects while
            # LiveKit waits for the entrypoint to exit, so a slow/hanging model
            # gets the worker SIGKILLed ("entrypoint did not exit in time")
            # BEFORE the call log / lead is written. A stable GA fallback model
            # covers the case where the primary is briefly unavailable.
            from services.llm_service import call_vertex_gemini
            from services.agent_loop_service import FAST_MODEL, _FALLBACK_MODEL
            result = None
            try:
                result = await asyncio.wait_for(
                    asyncio.to_thread(
                        call_vertex_gemini,
                        [{"role": "user", "content": analysis_prompt}],
                        stream=False, max_tokens=500, model=FAST_MODEL,
                        max_thinking=False, expose_thinking=False, is_pro=True,
                        # Tight socket read timeout so the blocking worker thread
                        # actually dies at ~12s. asyncio.wait_for below only
                        # cancels the AWAIT, not the OS thread — without a bounded
                        # read timeout the thread would linger on the request and
                        # keep the process alive until LiveKit SIGKILLs the worker
                        # (the "entrypoint did not exit in time" crash), losing the
                        # analysis + follow-up. 12s < 15s wait_for < shutdown grace.
                        read_timeout=12),
                    timeout=15,
                )
            except (asyncio.TimeoutError, Exception) as _e:
                print(f"[Agent] Gemini analysis timed out/failed: {_e}", flush=True)
                result = None
            # Fallback to the stable GA model only if the primary was empty/slow/unavailable
            if not result:
                print(f"[Agent] Primary analysis model empty — falling back to GA Gemini", flush=True)
                try:
                    result = await asyncio.wait_for(
                        asyncio.to_thread(
                            call_vertex_gemini,
                            [{"role": "user", "content": analysis_prompt}],
                            stream=False, max_tokens=500,
                            model=_FALLBACK_MODEL['fast'],
                            max_thinking=False, expose_thinking=False,
                            # Same reason as above: bound the socket read so the
                            # thread dies at ~8s and can't outlive the shutdown
                            # window and get the worker SIGKILLed.
                            read_timeout=8),
                        timeout=10,
                    )
                except (asyncio.TimeoutError, Exception) as _e:
                    print(f"[Agent] Fallback analysis timed out/failed: {_e}", flush=True)
                    result = None
            print(f"[Agent] Analysis result received from LLM: {bool(result)}", flush=True)
            if result:
                cleaned = re.sub(r"<thinking>.*?</thinking>", "", result, flags=re.DOTALL).strip()
                m = re.search(r"\{[\s\S]*\}", cleaned)
                if m:
                    parsed = json.loads(m.group(0))
                    summary = parsed.get('summary', '')
                    sentiment = str(parsed.get('sentiment', 'neutral')).strip().lower()
                    if sentiment not in ('positive', 'neutral', 'negative'):
                        sentiment = 'neutral'
                    outcome_label = parsed.get('outcome', outcome_label)
                    key_topics = (parsed.get('topics') or [])[:5]
                    print(f"[Agent] Analysis parsed: sentiment={sentiment}, outcome={outcome_label}", flush=True)

                    lead_data = parsed.get('lead') or {}
                    if owner_uid:
                        # We ALWAYS know the customer's number for a phone call —
                        # the one we dialed (outbound) or the caller id (inbound).
                        # Prefer that verified number over whatever the LLM mined
                        # from the transcript (STT routinely garbles digits), and
                        # fall back to the extracted one only if we have nothing.
                        known_phone = (dialed_number or caller_phone or '').strip().lstrip('+')
                        extracted_phone = str(lead_data.get('phone') or '').strip().lstrip('+')
                        contact_phone = known_phone or extracted_phone
                        # Save when there's anything useful — and a known phone
                        # number alone is enough, since it's a real reachable lead.
                        # Stash the parsed lead fields so the agent_log written
                        # below can surface name/email/company per call.
                        lead_score = int(lead_data.get('score') or 0) if str(lead_data.get('score') or '0').isdigit() else 0
                        lead_fields = {
                            "name": str(lead_data.get('name') or '')[:120],
                            "email": str(lead_data.get('email') or '')[:200],
                            "company": str(lead_data.get('company') or '')[:160],
                            "phone": contact_phone[:40],
                            "intent": str(lead_data.get('intent') or '')[:400],
                            "score": lead_score,
                        }
                        if contact_phone or any(lead_data.get(k) for k in ['name', 'email']):
                            # Dedupe by phone so repeat callers update one lead.
                            # Soft-fail the query (missing index / transient) so a
                            # lookup error never blocks the actual lead capture.
                            existing = []
                            if contact_phone:
                                try:
                                    existing = await asyncio.to_thread(
                                        lambda: list(db.collection('leads')
                                                     .where(filter=firestore.FieldFilter('uid', '==', owner_uid))
                                                     .where(filter=firestore.FieldFilter('phone', '==', contact_phone[:40]))
                                                     .limit(1).stream()))
                                except Exception as qe:
                                    print(f"[Agent] lead dedup query failed ({qe}) — creating new", flush=True)
                                    existing = []
                            lead_status = 'hot' if lead_score >= 7 else ('warm' if lead_score >= 4 else 'new')
                            lead_doc = {
                                "uid": owner_uid,
                                "agent_id": agent_id,
                                **lead_fields,
                                "message": summary,
                                "source": 'voice_sip' if is_sip else 'voice_web',
                                "status": lead_status,
                                "sentiment": sentiment,
                                "updated_at": firestore.SERVER_TIMESTAMP,
                            }
                            if existing:
                                _eid = existing[0].id
                                await asyncio.to_thread(
                                    lambda: db.collection('leads').document(_eid).set(lead_doc, merge=True))
                                print(f"[Agent] 🔄 Lead updated: {_eid}", flush=True)
                            else:
                                lead_id = 'lead_' + uuid.uuid4().hex[:20]
                                lead_doc["id"] = lead_id
                                lead_doc["created_at"] = firestore.SERVER_TIMESTAMP
                                await asyncio.to_thread(db.collection('leads').document(lead_id).set, lead_doc)
                                print(f"[Agent] 🏆 Lead captured: {lead_id}", flush=True)
                else:
                    print(f"[Agent] No JSON found in LLM response: {result[:200]}...", flush=True)
            else:
                print(f"[Agent] LLM returned empty analysis result", flush=True)
    except Exception as e:
        print(f"[Agent] Analysis block error: {e}", flush=True)

    # ========== POST-CALL FOLLOW-UPS (email summary, calendar invite, sheets CRM) ==========
    follow_up_data = {}
    requested_materials = []
    action_items = []

    # Extract follow_up, requested_materials, action_items from parsed analysis
    try:
        # 'parsed' was set during the analysis JSON parsing above (line ~1156)
        # It only exists if the LLM returned valid JSON
        follow_up_data = parsed.get('follow_up') or {}
        requested_materials = parsed.get('requested_materials') or []
        action_items = parsed.get('action_items') or []
    except (NameError, AttributeError):
        pass

    # --- 1. Send follow-up email to lead ---
    lead_email = (lead_fields.get('email') or '').strip()
    lead_name = (lead_fields.get('name') or '').strip()
    if owner_uid and lead_email and '@' in lead_email and summary:
        try:
            from services.integration_tools import _is_connected, execute_tool

            if _is_connected(owner_uid, 'gmail'):
                # Build email body
                first_name = lead_name.split(' ')[0] if lead_name else 'there'

                # Build action items section if any
                items_html = ""
                if action_items:
                    items_list = "".join(f"<li style='margin:4px 0;'>{item}</li>" for item in action_items[:10])
                    items_html = f"""<p style="font-size:15px;font-weight:600;margin:18px 0 8px;">Action Items:</p>
                    <ul style="margin:0;padding-left:20px;color:#333;">{items_list}</ul>"""

                # Build requested materials section from KB
                materials_html = ""
                if requested_materials:
                    kb_files = (agent_data or {}).get('knowledge_base') or []
                    material_links = []
                    for mat in requested_materials[:5]:
                        mat_lower = mat.lower().replace('_', ' ')
                        # Try to match KB files by name
                        for kf in kb_files:
                            kf_name = (kf.get('name') or '').lower()
                            if mat_lower in kf_name or any(w in kf_name for w in mat_lower.split()):
                                content_preview = (kf.get('content') or '')[:500]
                                if content_preview:
                                    material_links.append(f"<li style='margin:4px 0;'><strong>{kf.get('name', mat)}</strong>: {content_preview}...</li>")
                                break
                        else:
                            material_links.append(f"<li style='margin:4px 0;'>{mat.replace('_', ' ').title()}: We'll send this separately.</li>")

                    if material_links:
                        materials_html = f"""<p style="font-size:15px;font-weight:600;margin:18px 0 8px;">Requested Information:</p>
                        <ul style="margin:0;padding-left:20px;color:#333;">{''.join(material_links)}</ul>"""

                email_body = f"""<!doctype html><html><body style="margin:0;background:#f6f7f9;">
<div style="max-width:560px;margin:24px auto;padding:24px;background:#fff;border:1px solid #e6e8eb;border-radius:12px;font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;color:#1a1a1a;">
  <p style="font-size:16px;margin:0 0 14px;">Hi {first_name},</p>
  <p style="font-size:15px;line-height:1.6;margin:0 0 14px;">Thanks for your time on the call today. Here's a quick recap:</p>
  <p style="font-size:15px;line-height:1.6;margin:0 0 18px;color:#333;">{summary}</p>
  {items_html}
  {materials_html}
  <p style="font-size:15px;line-height:1.6;margin:18px 0 0;">If anything's unclear or you'd like to take the next step, just reply to this email — happy to help.</p>
</div></body></html>"""

                email_result = await asyncio.wait_for(
                    asyncio.to_thread(execute_tool, owner_uid, "send_gmail", {
                        "to": lead_email,
                        "subject": "Following up on our call",
                        "body": email_body,
                    }),
                    timeout=10,
                )
                if (email_result or {}).get("ok"):
                    print(f"[Agent] 📧 Follow-up email sent to {lead_email}", flush=True)
                else:
                    print(f"[Agent] Follow-up email failed: {(email_result or {}).get('error')}", flush=True)
        except (asyncio.TimeoutError, Exception) as _e:
            print(f"[Agent] Follow-up email soft-fail: {_e}", flush=True)

    # --- 2. Create calendar invite for scheduled follow-up ---
    follow_up_dt = (follow_up_data.get('datetime') or '').strip()
    follow_up_topic = (follow_up_data.get('topic') or 'Follow-up call').strip()
    if owner_uid and follow_up_dt and len(follow_up_dt) > 8:
        try:
            from services.integration_tools import _is_connected, execute_tool
            if _is_connected(owner_uid, 'google_calendar'):
                # Parse and create end time (default 30 min meeting)
                from datetime import datetime as _dt, timedelta as _td
                try:
                    start_dt = _dt.fromisoformat(follow_up_dt.replace('Z', '+00:00'))
                    end_dt = start_dt + _td(minutes=30)
                    attendees = [lead_email] if lead_email and '@' in lead_email else []
                    cal_result = await asyncio.wait_for(
                        asyncio.to_thread(execute_tool, owner_uid, "create_calendar_event", {
                            "title": follow_up_topic,
                            "start": start_dt.isoformat(),
                            "end": end_dt.isoformat(),
                            "description": f"Follow-up from call. Summary: {summary[:300]}",
                            "attendees": attendees,
                            "tz": "Asia/Kolkata",
                        }),
                        timeout=10,
                    )
                    if (cal_result or {}).get("ok"):
                        print(f"[Agent] 📅 Follow-up calendar event created: {follow_up_topic}", flush=True)
                    else:
                        print(f"[Agent] Calendar event failed: {(cal_result or {}).get('error')}", flush=True)
                except (ValueError, Exception) as _e:
                    print(f"[Agent] Calendar datetime parse error: {_e}", flush=True)
        except (asyncio.TimeoutError, Exception) as _e:
            print(f"[Agent] Calendar follow-up soft-fail: {_e}", flush=True)

    # --- 3. Auto-save to Google Sheets CRM (if configured, no HubSpot/Zoho) ---
    if owner_uid and crm_spreadsheet_id and lead_fields:
        try:
            from services.integration_tools import _is_connected, execute_tool
            has_crm = _is_connected(owner_uid, 'hubspot') or _is_connected(owner_uid, 'zoho')
            has_sheets = _is_connected(owner_uid, 'google_sheets')

            if not has_crm and has_sheets:
                contact_phone = lead_fields.get('phone', '') or dialed_number or caller_phone or ''
                if contact_phone:
                    row_values = [
                        contact_phone.lstrip('+'),
                        lead_fields.get('email', ''),
                        lead_fields.get('name', ''),
                        lead_fields.get('company', ''),
                        lead_fields.get('intent', '')[:200],
                        (summary or '')[:500],
                        datetime.now().isoformat()[:19],
                        '1',
                        'active',
                    ]
                    sheet_result = await asyncio.wait_for(
                        asyncio.to_thread(execute_tool, owner_uid, "update_sheet_row", {
                            "spreadsheet_id": crm_spreadsheet_id,
                            "key_column": "A",
                            "key_value": contact_phone.lstrip('+'),
                            "values": row_values,
                            "sheet_name": "CRM",
                        }),
                        timeout=10,
                    )
                    action = (sheet_result or {}).get('action', '?')
                    print(f"[Agent] 📊 Lead {action} in Google Sheet CRM", flush=True)
        except (asyncio.TimeoutError, Exception) as _e:
            print(f"[Agent] Sheets CRM auto-save soft-fail: {_e}", flush=True)

    if not summary and convo_turns: summary = convo_turns[0]['content'][:200]

    if is_sip and raw_agent_id and call_id:
        await _cleanup_pending_doc(raw_agent_id, call_id)

    try:
        if FIREBASE_AVAILABLE and db and agent_id:
            # Customer number we actually know (dialed for outbound, caller id
            # for inbound) so Call Analytics shows the right "to_number".
            known_number = (dialed_number or caller_phone or lead_fields.get('phone') or '').strip()
            log_payload = {
                'agent_id': agent_id, 'call_id': call_id or ctx.room.name,
                'channel': 'voice_sip' if is_sip else 'voice_web',
                'duration': duration_seconds, 'status': outcome_label,
                'messages': msg_count, 'transcript': transcript_text,
                'transcript_json': [
                    {"role": "agent" if t.get('role') == 'assistant' else "customer",
                     "text": t.get('content', '')}
                    for t in convo_turns if t.get('content')
                ],
                'summary': summary, 'sentiment': sentiment, 'topics': key_topics,
                'to_number': known_number, 'from_number': caller_phone or '',
                'intent': lead_fields.get('intent', ''),
                'lead_name': lead_fields.get('name', ''),
                'lead_email': lead_fields.get('email', ''),
                'lead_company': lead_fields.get('company', ''),
                'lead_phone': (known_number or '').lstrip('+'),
                'lead_score': lead_fields.get('score', 0),
                'model': selected_model, 'language': agent_language,
                'created_at': firestore.SERVER_TIMESTAMP, 'timestamp': int(_time.time()),
            }
            
            def _save_final_logs():
                db.collection('agents').document(agent_id).collection('agent_logs').add(log_payload)
                db.collection('agents').document(agent_id).update({"call_count": firestore.Increment(1)})

            await asyncio.to_thread(_save_final_logs)
            print(f"[Agent] ✅ Log saved for {agent_id}", flush=True)
    except Exception as e:
        print(f"[Agent] ❌ Save failed: {e}", flush=True)


if __name__ == "__main__":
    try: num_idle = int(os.environ.get("LIVEKIT_NUM_IDLE", "2"))
    except: num_idle = 2

    worker_kwargs = {"entrypoint_fnc": entrypoint}
    agent_name = os.environ.get("LIVEKIT_AGENT_NAME", "").strip()
    if agent_name: worker_kwargs["agent_name"] = agent_name

    try: opts = WorkerOptions(num_idle_processes=num_idle, **worker_kwargs)
    except: opts = WorkerOptions(**worker_kwargs)

    cli.run_app(opts)
