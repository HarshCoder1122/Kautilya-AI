"""
Kautilya AI — LLM Service
Unified LLM call interface. call_vertex_gemini() is the single entry point
for chat/completion; it routes each call across whichever providers are
configured (Vertex AI, the free Gemini API, Groq, NVIDIA NIM, OpenRouter,
Cerebras, or any OpenAI-compatible server) via services/llm_providers.py,
failing over on rate limits and outages.
"""
import os
import json
import time
import requests
import sqlite3
import hashlib
import threading
import contextvars
from requests.adapters import HTTPAdapter
from config import (
    OPENROUTER_API_KEY,
    CHAT_DATA_DIR,
)

def _make_pooled_session(pool_connections=20, pool_maxsize=50):
    """Session with connection pooling AND TCP_NODELAY so streaming SSE
    chunks flush immediately instead of waiting for Nagle's algorithm to
    coalesce them. Nagle adds 40-200ms of perceived latency to every token.
    """
    import socket
    from urllib3.poolmanager import PoolManager

    class _NoDelayAdapter(HTTPAdapter):
        def init_poolmanager(self, *args, **kwargs):
            kwargs['socket_options'] = [
                (socket.IPPROTO_TCP, socket.TCP_NODELAY, 1),  # flush each packet
                (socket.SOL_SOCKET,  socket.SO_KEEPALIVE, 1),  # keep socket warm
            ]
            super().init_poolmanager(*args, **kwargs)

    s = requests.Session()
    adapter = _NoDelayAdapter(
        pool_connections=pool_connections,
        pool_maxsize=pool_maxsize,
        max_retries=0,
    )
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    return s


# Shared session — module-level so OpenRouter calls reuse the same TLS pool.
_OPENROUTER_SESSION = _make_pooled_session()

# ── Per-request PRO flag ─────────────────────────────────────────────────
# Set once per request by the route handlers (set_request_pro). Vertex calls
# accept an explicit is_pro but don't currently act on it (no key-rotation
# lane to reserve with a single provider) — kept for interface parity and
# any future PRO-specific routing. Reads default to
# False (free). Note: ContextVars are per-thread — a PRO flag set in the
# request thread is visible to LLM calls made on that same thread (the normal
# streaming path), but NOT to calls offloaded onto a separate executor thread;
# those callers can pass is_pro explicitly to call_nvidia instead.
_request_is_pro = contextvars.ContextVar("kautilya_request_is_pro", default=False)


def set_request_pro(is_pro):
    """Mark the current request context as PRO (or not). Call once per request,
    before any LLM call, so reserved-key routing kicks in."""
    try:
        _request_is_pro.set(bool(is_pro))
    except Exception:
        pass


def build_capacity_event(is_pro=False):
    """Structured SSE event for 'we hit full capacity'. Free users get the
    PRO upsell (their requests would skip the queue on the reserved lane);
    PRO users — who already had the reserved lane and still failed — get a
    plain soft-retry with no upsell. The `chunk` keeps old clients working;
    `event: capacity` lets the frontend render the upgrade card + PRO button."""
    if is_pro:
        return {
            "event": "capacity", "upgrade": False,
            "chunk": "\n\n⚠️ Our AI is momentarily overloaded. Please try again in a few seconds.",
        }
    return {
        "event": "capacity", "upgrade": True,
        "chunk": ("\n\n⚡ We're at **full capacity** right now and free access is temporarily "
                  "throttled. **Upgrade to PRO** for priority access — PRO requests skip the "
                  "queue on a reserved lane."),
    }




# ==========================================
# Google Gemini (Vertex AI or the Gemini API) — google-genai transport
# ==========================================
_vertex_client = None
_vertex_client_lock = threading.Lock()


def _get_vertex_client():
    """Lazy singleton genai.Client wired to Vertex AI. Returns None if the
    google-genai SDK isn't installed or the project isn't configured."""
    global _vertex_client
    if _vertex_client is not None:
        return _vertex_client
    with _vertex_client_lock:
        if _vertex_client is not None:
            return _vertex_client
        try:
            from google import genai
            from config import VERTEX_PROJECT_ID, VERTEX_LOCATION, VERTEX_CREDENTIALS
            if not VERTEX_PROJECT_ID:
                print("[Vertex] VERTEX_PROJECT_ID not set — Vertex AI disabled")
                return None
            kwargs = {"vertexai": True, "project": VERTEX_PROJECT_ID, "location": VERTEX_LOCATION}
            if VERTEX_CREDENTIALS is not None:
                kwargs["credentials"] = VERTEX_CREDENTIALS
            _vertex_client = genai.Client(**kwargs)
            print(f"[Vertex] Client ready (project={VERTEX_PROJECT_ID}, location={VERTEX_LOCATION})")
        except Exception as e:
            print(f"[Vertex] Failed to initialize client: {e}")
            return None
    return _vertex_client


def _messages_to_gemini(messages):
    """OpenAI-style messages -> (system_instruction: str|None, contents: list[dict]).

    Gemini has no "system" role in the turn sequence — system text is passed
    separately via GenerateContentConfig.system_instruction. "assistant"
    becomes "model". Multimodal content (image_url data: URIs) and native
    tool-calling messages (assistant tool_calls / role="tool" results) are
    translated to Gemini's function_call / function_response parts so the
    OpenAI-compatible proxy (Cline/Cursor/Continue) keeps working.
    """
    from google.genai import types

    system_parts = []
    contents = []
    # tool_call_id -> function name, so a later role="tool" message (which
    # OpenAI callers often omit the name on) can be matched back to it.
    call_id_to_name = {}

    for m in messages:
        role = m.get("role")
        content = m.get("content")

        if role == "system":
            if isinstance(content, str) and content.strip():
                system_parts.append(content)
            elif isinstance(content, list):
                for p in content:
                    if isinstance(p, dict) and p.get("type") == "text":
                        system_parts.append(p.get("text", ""))
            continue

        if role == "tool":
            name = m.get("name") or call_id_to_name.get(m.get("tool_call_id"), "tool_result")
            result_text = content if isinstance(content, str) else json.dumps(content, default=str)
            try:
                part = types.Part.from_function_response(name=name, response={"result": result_text})
                contents.append({"role": "user", "parts": [part]})
            except Exception:
                contents.append({"role": "user", "parts": [types.Part.from_text(text=f"[tool result: {name}] {result_text}")]})
            continue

        gemini_role = "model" if role == "assistant" else "user"
        parts = []

        if isinstance(content, str):
            if content:
                parts.append(types.Part.from_text(text=content))
        elif isinstance(content, list):
            for p in content:
                if not isinstance(p, dict):
                    continue
                ptype = p.get("type")
                if ptype == "text":
                    txt = p.get("text", "")
                    if txt:
                        parts.append(types.Part.from_text(text=txt))
                elif ptype == "image_url":
                    img_url = (p.get("image_url") or {}).get("url", "")
                    if img_url.startswith("data:"):
                        try:
                            header, b64data = img_url.split(",", 1)
                            mime = header.split(":")[1].split(";")[0]
                            import base64 as _b64
                            parts.append(types.Part.from_bytes(data=_b64.b64decode(b64data), mime_type=mime))
                        except Exception:
                            pass
                    elif img_url:
                        try:
                            parts.append(types.Part.from_uri(file_uri=img_url, mime_type="image/jpeg"))
                        except Exception:
                            pass

        # Assistant messages carrying OpenAI-style tool_calls -> function_call parts.
        for tc in (m.get("tool_calls") or []):
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") or {}
            name = fn.get("name")
            if not name:
                continue
            call_id_to_name[tc.get("id")] = name
            args = fn.get("arguments")
            if isinstance(args, str):
                try:
                    args = json.loads(args) if args.strip() else {}
                except Exception:
                    args = {}
            elif not isinstance(args, dict):
                args = {}
            try:
                fc_part = types.Part.from_function_call(name=name, args=args)
                # Gemini 3.x requires a `thought_signature` on every replayed
                # function_call part (its own signed reasoning continuity
                # token) or it 400s the whole request. OpenAI-format callers
                # (Cline/Cursor/Continue) have no field to carry that opaque
                # signature back to us, so we can never legitimately have the
                # real one here. Google's own documented escape hatch for
                # exactly this situation is this literal sentinel string as
                # the (unencoded) signature bytes — it tells the API "trust
                # this call, skip signature validation" instead of rejecting.
                fc_part.thought_signature = b"skip_thought_signature_validator"
                parts.append(fc_part)
            except Exception:
                pass

        if parts:
            contents.append({"role": gemini_role, "parts": parts})

    system_instruction = "\n\n".join(p for p in system_parts if p) or None
    return system_instruction, contents


def _tools_to_gemini(tools):
    """OpenAI tool schema (list of {"type":"function","function":{...}}) ->
    a single google.genai.types.Tool with function declarations. OpenAI's
    `parameters` is already JSON Schema, so it maps straight onto
    FunctionDeclaration.parametersJsonSchema — no schema-object translation
    needed."""
    from google.genai import types
    decls = []
    for t in (tools or []):
        if not isinstance(t, dict):
            continue
        fn = t.get("function") or t
        name = fn.get("name")
        if not name:
            continue
        try:
            decls.append(types.FunctionDeclaration(
                name=name,
                description=fn.get("description") or "",
                parametersJsonSchema=fn.get("parameters") or {"type": "object", "properties": {}},
            ))
        except Exception as e:
            print(f"[Vertex] Skipping malformed tool schema for {name}: {e}")
    if not decls:
        return None
    return [types.Tool(functionDeclarations=decls)]


def _gemini_function_call_to_delta(fc, index):
    """A Gemini function_call part -> one OpenAI-style streamed tool_calls
    delta entry. Gemini hands back complete (non-fragmented) args, so this
    is emitted as a single whole-argument chunk rather than char-by-char."""
    import uuid as _uuid
    try:
        args = dict(fc.args) if fc.args else {}
    except Exception:
        args = {}
    return [{
        "index": index,
        "id": f"call_{_uuid.uuid4().hex[:24]}",
        "type": "function",
        "function": {"name": fc.name, "arguments": json.dumps(args)},
    }]


_genai_key_clients = {}
_genai_key_clients_lock = threading.Lock()


def _genai_client_for(provider, key):
    """Vertex → the service-account client; Gemini API → one client per AI
    Studio key (same SDK, same request shape, just API-key auth)."""
    if provider == "vertex":
        return _get_vertex_client()
    with _genai_key_clients_lock:
        c = _genai_key_clients.get(key)
        if c is None:
            from google import genai
            c = genai.Client(api_key=key)
            _genai_key_clients[key] = c
        return c


def _genai_config(system_instruction, *, temperature, max_tokens, top_p, max_thinking,
                  show_thinking, reasoning_budget, tools, json_mode, read_timeout, with_thinking=True):
    from google.genai import types
    cfg_kwargs = {"temperature": temperature, "max_output_tokens": max_tokens, "top_p": top_p}
    if system_instruction:
        cfg_kwargs["system_instruction"] = system_instruction
    if with_thinking:
        cfg_kwargs["thinking_config"] = types.ThinkingConfig(
            include_thoughts=bool(show_thinking),
            thinking_budget=(reasoning_budget or 8192) if max_thinking else 0,
        )
    gemini_tools = _tools_to_gemini(tools)
    if gemini_tools:
        cfg_kwargs["tools"] = gemini_tools
    if json_mode:
        cfg_kwargs["response_mime_type"] = "application/json"
    if read_timeout:
        # Bounds the actual HTTP socket read, not just the asyncio-level
        # await. Callers on a tight shutdown deadline (e.g. LiveKit's
        # post-call analysis, which SIGKILLs the whole worker if a blocking
        # thread outlives the room-teardown window) need the request itself
        # to die on time.
        cfg_kwargs["http_options"] = types.HttpOptions(timeout=int(read_timeout * 1000))
    return types.GenerateContentConfig(**cfg_kwargs)


def _genai_error(e):
    """google-genai exception → llm_providers.ProviderError."""
    from services.llm_providers import ProviderError, _classify
    code = getattr(e, "code", None)
    body = str(e)
    err = ProviderError(_classify(code if isinstance(code, int) else None, body), body[:400],
                        code if isinstance(code, int) else None)
    err.headers, err.body = {}, body
    return err


def _genai_stream(client, model, contents, config, show_thinking):
    """Gemini stream → app events. The HTTP request starts on the first
    next(); API errors surface as ProviderError."""
    def gen():
        thinking_active = False
        finish_reason = None
        tc_index = 0
        try:
            for chunk in client.models.generate_content_stream(model=model, contents=contents, config=config):
                cands = getattr(chunk, "candidates", None)
                if not cands:
                    continue
                cand = cands[0]
                fr = getattr(cand, "finish_reason", None)
                if fr:
                    finish_reason = str(fr)
                content_obj = cand.content
                if not content_obj or not content_obj.parts:
                    continue
                for part in content_obj.parts:
                    fc = getattr(part, "function_call", None)
                    if fc and getattr(fc, "name", None):
                        delta = _gemini_function_call_to_delta(fc, tc_index)
                        tc_index += 1
                        yield {"tool_calls": delta}
                        continue
                    text = getattr(part, "text", None)
                    if not text:
                        continue
                    if getattr(part, "thought", False):
                        if show_thinking:
                            thinking_active = True
                            yield {"thinking": text}
                    else:
                        if thinking_active:
                            yield {"thinking_done": True}
                            thinking_active = False
                        yield {"chunk": text}
        except Exception as e:
            if getattr(e, "code", None) is not None:
                raise _genai_error(e)
            raise
        if thinking_active:
            yield {"thinking_done": True}
        if finish_reason and "MAX_TOKENS" in finish_reason.upper():
            yield {"_finish_reason": "length"}
    return gen()


def _attempt_genai(cand, messages, stream, **kw):
    """One Vertex / Gemini-API attempt. Retries once without a thinking
    config if the model rejects it (some Pro models can't turn thinking off)."""
    from services.llm_providers import ProviderError
    client = _genai_client_for(cand["provider"], cand["key"])
    if client is None:
        raise ProviderError("auth", f"{cand['provider']} client unavailable")
    system_instruction, contents = _messages_to_gemini(messages)
    if not contents:
        raise ProviderError("bad_request", "no message content")
    for with_thinking in (True, False):
        config = _genai_config(system_instruction, with_thinking=with_thinking, **kw)
        try:
            if stream:
                it = _genai_stream(client, cand["model"], contents, config, kw["show_thinking"])
                first = next(it)            # forces the request so errors surface here

                def chained(first=first, it=it):
                    yield first
                    yield from it
                return chained()
            resp = client.models.generate_content(model=cand["model"], contents=contents, config=config)
            return getattr(resp, "text", None) or ""
        except StopIteration:
            return iter(()) if stream else ""
        except Exception as e:
            perr = e if isinstance(e, ProviderError) else (
                _genai_error(e) if getattr(e, "code", None) is not None else None)
            if perr is None:
                raise
            msg = str(perr).lower()
            if with_thinking and perr.kind == "bad_request" and ("thinking" in msg or "budget" in msg):
                continue
            raise perr


def _attempt_openai(cand, messages, stream, *, temperature, max_tokens, top_p, max_thinking,
                    show_thinking, reasoning_budget, reasoning_effort, tools, tool_choice,
                    json_mode, read_timeout):
    from services import llm_providers as lp
    payload = lp.build_openai_payload(
        cand, messages, temperature=temperature, top_p=top_p, max_tokens=max_tokens, tools=tools,
        tool_choice=tool_choice, stream=stream, json_mode=json_mode, max_thinking=max_thinking,
        show_thinking=show_thinking, reasoning_budget=reasoning_budget, reasoning_effort=reasoning_effort)
    if stream:
        # Read timeout is the max gap between SSE events, not the total.
        timeout = (6, read_timeout or _envfloat("LLM_STREAM_READ_TIMEOUT", 120))
        return lp.openai_stream(cand["provider"], cand["key"], payload, show_thinking, timeout)
    timeout = (min(6, read_timeout) if read_timeout else 6, read_timeout or 120)
    return lp.openai_complete(cand["provider"], cand["key"], payload, timeout)


def _envfloat(name, default):
    try:
        return float(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


def _iter_candidates(model, messages, tools, max_tokens, deadline=None):
    """Yield (candidate, fitted max_tokens) in order, skipping ones that are
    cooling down or can't fit this request, up to LLM_MAX_ATTEMPTS real tries
    and, when the caller set read_timeout, never past that total deadline."""
    from services import llm_providers as lp
    tier, cands = lp.plan_candidates(model, messages, tools)
    if not cands:
        print(f"[LLM Router] No provider configured for tier '{tier}' — set GEMINI_API_KEY, "
              "GROQ_API_KEY, NVIDIA_API_KEY or OPENROUTER_API_KEY")
        return
    est_full = lp.estimate_tokens(messages, tools)
    est_text = lp.estimate_tokens(messages, tools, with_images=False)
    max_attempts = max(1, int(_envfloat("LLM_MAX_ATTEMPTS", 6)))
    tried = 0
    for cand in cands:
        if tried >= max_attempts:
            print(f"[LLM Router] {tier}: stopping after {tried} attempts")
            return
        if deadline is not None and deadline - time.time() < 1.5:
            print(f"[LLM Router] {tier}: out of time after {tried} attempts")
            return
        if not lp.candidate_available(cand):
            continue
        fitted = lp.fit_max_tokens(cand, est_full if cand["vision"] else est_text, max_tokens)
        if fitted is None:
            print(f"[LLM Router] skip {cand['provider']}:{cand['model']} — request (~{est_text} tokens) "
                  f"exceeds its free-tier window")
            continue
        tried += 1
        yield cand, fitted


def call_vertex_gemini(messages, temperature=0.7, max_tokens=16384, stream=True,
                       model="kautilya-pro", tools=None, tool_choice=None,
                       expose_thinking=True, max_thinking=False, top_p=0.9,
                       reasoning_budget=None, reasoning_effort=None, is_pro=None,
                       read_timeout=None, json_mode=False):
    """THE chat/completion entry point for the whole app. (The name is
    historical; it predates the multi-provider router and is kept so the
    ~30 call sites don't churn.)

    `model` is a tier ("kautilya-pro" / "pro"), a legacy Gemini id (mapped
    to its tier), or "provider:model" to pin one. The call walks the tier's
    provider chain (services/llm_providers.py) — Vertex if configured, then
    the free tiers — failing over on 429s, auth/billing errors, missing
    models and outages.

    Streaming yields:
      • `{"thinking": "<token>"}`   — a delta of the model's reasoning trace.
      • `{"chunk": "<token>"}`      — a delta of the final answer.
      • `{"thinking_done": True}`   — emitted once reasoning ends.
      • `{"tool_calls": [...]}`     — one whole OpenAI-shaped tool call per event.
      • `{"_finish_reason": "length"}` — sentinel: truncated by max_tokens.

    Returns None (streaming or not) only when every provider failed before
    producing anything, so callers' "at capacity" paths still work. A stream
    that dies after content has started simply ends. Non-streaming calls
    return the answer text.
    """
    from services import llm_providers as lp

    if isinstance(messages, str):
        messages = [{"role": "user", "content": messages}]
    if not messages:
        return None

    cache_key = _hash_payload(messages, model, temperature, max_tokens, tools, tool_choice, top_p,
                              reasoning_budget, reasoning_effort, json_mode)
    cached_val = _get_from_cache(cache_key)
    if cached_val is not None:
        res_type, res_data = cached_val
        if res_type == "stream" and stream:
            return generate_cached_stream(res_data, expose_thinking)
        if res_type != "stream" and not stream:
            return res_data

    show_thinking = bool(max_thinking and expose_thinking)
    common = dict(temperature=temperature, top_p=top_p, max_thinking=max_thinking,
                  show_thinking=show_thinking, reasoning_budget=reasoning_budget, tools=tools,
                  json_mode=json_mode, read_timeout=read_timeout)

    # read_timeout is a TOTAL budget across every failover attempt, not per
    # attempt — timing-critical callers (LiveKit post-call analysis) rely on
    # the whole call finishing inside it.
    deadline = (time.time() + read_timeout) if read_timeout else None

    def attempt(cand, fitted, as_stream):
        kw = dict(common, max_tokens=fitted)
        if deadline is not None:
            kw["read_timeout"] = max(1.0, deadline - time.time())
        if lp.provider_info(cand["provider"])["kind"] == "genai":
            return _attempt_genai(cand, messages, as_stream, **kw)
        return _attempt_openai(cand, messages, as_stream, reasoning_effort=reasoning_effort,
                               tool_choice=tool_choice, **kw)

    def label(cand):
        return f"{cand['provider']}:{cand['model']}"

    if not stream:
        for cand, fitted in _iter_candidates(model, messages, tools, max_tokens, deadline):
            t0 = time.time()
            try:
                text = attempt(cand, fitted, False)
            except lp.ProviderError as e:
                lp.note_failure(cand, e)
                print(f"[LLM Router] {label(cand)} failed ({e.kind}): {str(e)[:200]}")
                continue
            except Exception as e:
                record_model_result(label(cand), False, error=e)
                print(f"[LLM Router] {label(cand)} error: {e}")
                continue
            if text:
                lp.note_success(cand, (time.time() - t0) * 1000)
                print(f"[LLM Router] {lp.tier_for_model(model)} → {label(cand)} "
                      f"({round((time.time() - t0) * 1000)} ms)")
                _save_to_cache(cache_key, "string", text)
                return text
            print(f"[LLM Router] {label(cand)} returned an empty answer — trying next")
        return None

    def chain():
        for cand, fitted in _iter_candidates(model, messages, tools, max_tokens, deadline):
            t0 = time.time()
            try:
                gen = attempt(cand, fitted, True)
            except lp.ProviderError as e:
                lp.note_failure(cand, e)
                print(f"[LLM Router] {label(cand)} failed ({e.kind}): {str(e)[:200]}")
                continue
            except Exception as e:
                record_model_result(label(cand), False, error=e)
                print(f"[LLM Router] {label(cand)} error: {e}")
                continue

            collected, content_seen, thinking_open = [], False, False
            has_tool_calls = truncated = False
            try:
                for ev in gen:
                    if "chunk" in ev or "tool_calls" in ev:
                        if not content_seen:
                            print(f"[LLM Router] {lp.tier_for_model(model)} → {label(cand)} "
                                  f"(first token {round((time.time() - t0) * 1000)} ms)")
                        content_seen = True
                        has_tool_calls = has_tool_calls or "tool_calls" in ev
                    if "thinking" in ev:
                        thinking_open = True
                    elif "thinking_done" in ev:
                        thinking_open = False
                    if ev.get("_finish_reason") == "length":
                        truncated = True
                    collected.append(ev)
                    yield ev
            except Exception as e:
                err = e if isinstance(e, lp.ProviderError) else None
                if err is not None:
                    lp.note_failure(cand, err)
                else:
                    record_model_result(label(cand), False, error=e)
                print(f"[LLM Router] {label(cand)} stream broke "
                      f"{'mid-answer' if content_seen else 'before answering'}: {str(e)[:200]}")
                if content_seen:
                    return            # can't splice a second model into a half-written answer
                if thinking_open:
                    yield {"thinking_done": True}
                continue

            if not content_seen:
                print(f"[LLM Router] {label(cand)} streamed no answer — trying next")
                if thinking_open:
                    yield {"thinking_done": True}
                continue

            lp.note_success(cand, (time.time() - t0) * 1000)
            if not has_tool_calls and not truncated:
                _save_to_cache(cache_key, "stream", json.dumps(collected))
            return

    # Prime: pull the first event now, so "every provider failed" comes back
    # as None (callers' fallback / "at capacity" paths depend on that)
    # instead of as an empty stream.
    it = chain()
    try:
        first = next(it)
    except StopIteration:
        print(f"[LLM Router] All providers failed for {model}")
        return None

    def primed():
        yield first
        yield from it
    return primed()


def call_openrouter(messages, temperature=0.7, max_tokens=16384, stream=True, model="qwen/qwen3-coder:free"):
    """Call OpenRouter API."""
    if not OPENROUTER_API_KEY:
        return None
    try:
        clean_messages = []
        for m in messages:
            content = m.get("content", "")
            if isinstance(content, list):
                clean_messages.append({"role": m["role"], "content": content})
            else:
                clean_messages.append({"role": m["role"], "content": str(content)})
        headers = {
            "Authorization": f"Bearer {OPENROUTER_API_KEY}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://jarvis-ai.onrender.com",
            "X-Title": "KAUTILYA AI Assistant",
            "Connection": "keep-alive",
        }
        if stream:
            headers["Accept-Encoding"] = "identity"
        resp = _OPENROUTER_SESSION.post(
            "https://openrouter.ai/api/v1/chat/completions",
            headers=headers,
            json={"model": model, "messages": clean_messages, "temperature": temperature, "max_tokens": max_tokens, "stream": stream},
            timeout=(5, 60), stream=stream
        )
        if resp.status_code == 200:
            if stream:
                def generate():
                    for line in resp.iter_lines():
                        if line:
                            line = line.decode('utf-8')
                            if line.startswith('data: '):
                                try:
                                    json_str = line[6:]
                                    if json_str.strip() == '[DONE]':
                                        break
                                    data = json.loads(json_str)
                                    content = data["choices"][0].get("delta", {}).get("content")
                                    if content:
                                        yield {"chunk": content}
                                except:
                                    pass
                return generate()
            else:
                return resp.json()["choices"][0]["message"].get("content", "")
        else:
            print(f"[OpenRouter] Error {resp.status_code}: {resp.text[:200]}")
    except Exception as e:
        print(f"[OpenRouter] Failed: {e}")
    return None


# ==========================================
# Kautilya AI Heavy Caching Engine
# ==========================================
_db_lock = threading.Lock()
# Bounded LRU. Previously a plain dict that NEVER evicted — keyed by the full
# payload hash and holding entire response bodies, it grew without limit for
# every distinct prompt until the worker OOM'd. OrderedDict + a hard cap keeps
# the hot-path accelerator fast while bounding RSS; the SQLite table remains
# the durable cache, so an eviction just costs one disk read on the next hit.
from collections import OrderedDict
_IN_MEMORY_CACHE_MAX = int(os.environ.get("LLM_MEMCACHE_MAX", "500"))
_in_memory_cache = OrderedDict()
_mem_cache_lock = threading.Lock()
_cache_init_done = False


def _memcache_get(key):
    with _mem_cache_lock:
        if key in _in_memory_cache:
            _in_memory_cache.move_to_end(key)  # mark most-recently-used
            return _in_memory_cache[key]
    return None


def _memcache_put(key, value):
    with _mem_cache_lock:
        _in_memory_cache[key] = value
        _in_memory_cache.move_to_end(key)
        while len(_in_memory_cache) > _IN_MEMORY_CACHE_MAX:
            _in_memory_cache.popitem(last=False)  # evict least-recently-used

def _get_cache_db():
    import os
    db_path = os.path.join(CHAT_DATA_DIR, "llm_cache.db")
    conn = sqlite3.connect(db_path, timeout=15.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
    except Exception:
        pass
    conn.execute("""
        CREATE TABLE IF NOT EXISTS nvidia_cache (
            cache_key TEXT PRIMARY KEY,
            response_type TEXT,
            response_data TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.commit()
    return conn

def _init_cache_db_safe():
    global _cache_init_done
    if _cache_init_done:
        return True
    try:
        conn = _get_cache_db()
        conn.close()
        _cache_init_done = True
        return True
    except Exception as e:
        print(f"[NVIDIA Cache] SQLite initialization failed, using in-memory only: {e}")
        return False

def _get_from_cache(cache_key):
    cached = _memcache_get(cache_key)
    if cached is not None:
        print("[NVIDIA Cache] In-memory cache HIT!")
        return cached

    if not _init_cache_db_safe():
        return None

    try:
        with _db_lock:
            conn = _get_cache_db()
            cursor = conn.cursor()
            cursor.execute("SELECT response_type, response_data FROM nvidia_cache WHERE cache_key = ?", (cache_key,))
            row = cursor.fetchone()
            conn.close()
            if row:
                res_type, res_data = row
                print("[NVIDIA Cache] SQLite cache HIT!")
                if res_type == "stream":
                    parsed = json.loads(res_data)
                else:
                    parsed = res_data
                _memcache_put(cache_key, (res_type, parsed))
                return res_type, parsed
    except Exception as e:
        print(f"[NVIDIA Cache] Error reading cache: {e}")
    return None

def _save_to_cache(cache_key, response_type, response_data):
    try:
        _memcache_put(cache_key, (response_type, response_data if response_type == "string" else json.loads(response_data)))
    except Exception:
        pass
    
    if not _init_cache_db_safe():
        return
        
    try:
        with _db_lock:
            conn = _get_cache_db()
            conn.execute(
                "INSERT OR REPLACE INTO nvidia_cache (cache_key, response_type, response_data) VALUES (?, ?, ?)",
                (cache_key, response_type, response_data)
            )
            conn.commit()
            conn.close()
            print("[NVIDIA Cache] Saved to SQLite cache!")
    except Exception as e:
        print(f"[NVIDIA Cache] Error writing cache: {e}")

def _hash_payload(messages, model, temperature, max_tokens, tools, tool_choice, top_p, reasoning_budget, reasoning_effort, json_mode=False):
    try:
        payload = {
            "model": str(model),
            "messages": messages,
            "temperature": float(temperature) if temperature is not None else 0.7,
            "max_tokens": int(max_tokens) if max_tokens is not None else None,
            "tools": tools,
            "tool_choice": tool_choice,
            "top_p": float(top_p) if top_p is not None else 0.9,
            "reasoning_budget": reasoning_budget,
            "reasoning_effort": reasoning_effort,
            "json_mode": bool(json_mode),
        }
        payload_str = json.dumps(payload, sort_keys=True, default=str)
        return hashlib.sha256(payload_str.encode('utf-8')).hexdigest()
    except Exception as e:
        print(f"[NVIDIA Cache] Error hashing payload: {e}")
        return hashlib.sha256(str(messages).encode('utf-8')).hexdigest()

def generate_cached_stream(chunks, expose_thinking=True):
    for chunk in chunks:
        if "thinking" in chunk and not expose_thinking:
            continue
        if "thinking_done" in chunk and not expose_thinking:
            continue
        yield chunk
        time.sleep(0.001)


# ==========================================
# Self-healing model mesh — per-model circuit breaker
# ==========================================
# Every upstream call records its outcome here. After N consecutive failures
# a model's circuit OPENS: callers skip it instantly (no 5s connect timeout
# burned per request) and their existing fallback chains kick in immediately.
# When the cooldown lapses the circuit half-opens — the next request probes
# the model and a single success snaps everything back to healthy.
# Live state is exposed at /api/health/llm.
_MODEL_HEALTH_LOCK = threading.Lock()
_MODEL_HEALTH = {}
_CB_FAILURE_THRESHOLD = max(1, int(os.environ.get("LLM_CB_FAILURE_THRESHOLD", "3")))
_CB_COOLDOWN_SECONDS = max(5, int(os.environ.get("LLM_CB_COOLDOWN_SECONDS", "45")))


def _health_entry(model):
    e = _MODEL_HEALTH.get(model)
    if e is None:
        e = {"consecutive_failures": 0, "cooldown_until": 0.0,
             "total_calls": 0, "total_failures": 0,
             "last_error": None, "last_latency_ms": None,
             "last_success_ts": None, "last_failure_ts": None}
        _MODEL_HEALTH[model] = e
    return e


def model_circuit_open(model):
    """True → model is cooling down after repeated failures: skip the call.
    Returns False again once the cooldown lapses (half-open probe)."""
    with _MODEL_HEALTH_LOCK:
        return time.time() < _health_entry(model)["cooldown_until"]


def record_model_result(model, ok, latency_ms=None, error=None):
    with _MODEL_HEALTH_LOCK:
        e = _health_entry(model)
        e["total_calls"] += 1
        now = time.time()
        if ok:
            e["consecutive_failures"] = 0
            e["cooldown_until"] = 0.0
            e["last_success_ts"] = now
            if latency_ms is not None:
                e["last_latency_ms"] = round(latency_ms)
        else:
            e["total_failures"] += 1
            e["consecutive_failures"] += 1
            e["last_failure_ts"] = now
            e["last_error"] = str(error)[:200] if error else None
            if e["consecutive_failures"] >= _CB_FAILURE_THRESHOLD:
                e["cooldown_until"] = now + _CB_COOLDOWN_SECONDS
                print(f"[ModelMesh] {model} circuit OPEN for {_CB_COOLDOWN_SECONDS}s "
                      f"({e['consecutive_failures']} consecutive failures; last: {e['last_error']})")


def llm_health_snapshot():
    """Read-only mesh state for /api/health/llm."""
    now = time.time()
    out = {}
    with _MODEL_HEALTH_LOCK:
        for model, e in _MODEL_HEALTH.items():
            cooling = now < e["cooldown_until"]
            out[model] = {
                "status": "cooling_down" if cooling else (
                    "degraded" if e["consecutive_failures"] > 0 else "healthy"),
                "consecutive_failures": e["consecutive_failures"],
                "cooldown_remaining_s": max(0, round(e["cooldown_until"] - now)) if cooling else 0,
                "total_calls": e["total_calls"],
                "total_failures": e["total_failures"],
                "last_latency_ms": e["last_latency_ms"],
                "last_error": e["last_error"],
            }
    return {
        "object": "llm.health",
        "circuit_breaker": {"failure_threshold": _CB_FAILURE_THRESHOLD,
                            "cooldown_seconds": _CB_COOLDOWN_SECONDS},
        "models": out,
    }

