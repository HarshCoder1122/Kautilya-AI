"""
Kautilya AI — multi-provider LLM router (free tiers first).

Every chat/completion call in the app goes through
services/llm_service.call_vertex_gemini(). That function used to talk to
Vertex AI only; it now asks this module for an ordered chain of
(provider, model, key) candidates for the requested *tier* and walks it,
failing over on rate limits (429), bad keys / billing, retired models,
oversized requests and outages. Free tiers are small, so the point of the
chain is that the moment one provider says "slow down", the next one
answers instead of the user seeing an error.

A provider is switched on just by setting its key. None is required; set as
many as you can, because more providers means more free quota:

  provider    env var(s)                         free tier (Dec 2026)
  ──────────  ─────────────────────────────────  ─────────────────────────────────────
  gemini      GEMINI_API_KEY (aistudio.google)   Flash / Flash-Lite, per-model daily caps
  groq        GROQ_API_KEY                       30 RPM, 1K req/day, 8K tokens/min
  nvidia      NVIDIA_API_KEY (build.nvidia.com)  ~40 RPM, big open models
  openrouter  OPENROUTER_API_KEY                 ":free" models, 50 req/day
  cerebras    CEREBRAS_API_KEY                   $5 trial credit
  custom      CUSTOM_LLM_BASE_URL (+ _API_KEY,   any OpenAI-compatible server: Mistral,
              CUSTOM_LLM_MODELS)                 GitHub Models, Ollama, LM Studio, …
  vertex      VERTEX_PROJECT_ID (+ creds)        paid — used first whenever configured

Tiers are the app's four model choices: coder, pro, daily, fast. Callers may
pass a tier ("kautilya-pro"), a legacy Gemini id ("gemini-3.1-pro-preview",
mapped to its tier by name), or pin one model with "provider:model", e.g.
"groq:openai/gpt-oss-120b" (the tier chain still backs it up).

Everything is overridable from env without code changes:
  LLM_CHAIN_<TIER>          provider order, e.g. LLM_CHAIN_PRO="nvidia,gemini,openrouter"
  <PROVIDER>_MODELS_<TIER>  model preference list, e.g. NVIDIA_MODELS_CODER="deepseek-ai/deepseek-v4-flash"
                            ("~text" = newest model whose id contains text, resolved
                            against the provider's live /models list)

Run `python -m services.llm_providers` from backend/ to see what's configured,
and add `--test` to send a one-line prompt through every tier.
"""
import os
import re
import json
import time
import uuid
import threading

import requests

TIERS = ("coder", "pro", "daily", "fast")

# ── Default provider order per tier ─────────────────────────────────────────
# Vertex (paid) always goes first when it's configured. Then: the big-context
# providers for the heavy tiers (Pro/Coder system prompts alone are ~9-11K
# tokens, which Groq's 8K tokens/min free tier can never fit), and the fast,
# generous providers for Daily/Fast. A provider with no key is skipped.
_DEFAULT_CHAINS = {
    "coder": ["vertex", "custom", "nvidia", "gemini", "openrouter", "groq", "cerebras"],
    "pro":   ["vertex", "custom", "nvidia", "gemini", "openrouter", "groq", "cerebras"],
    "daily": ["vertex", "custom", "gemini", "groq", "nvidia", "openrouter", "cerebras"],
    "fast":  ["vertex", "custom", "groq", "gemini", "cerebras", "nvidia", "openrouter"],
}

# ── Default model preferences per provider per tier ─────────────────────────
# Exact ids first (verified against each provider's docs, Dec 2026), then
# "~fragment" patterns that resolve against the provider's live model list,
# so a renamed or newly-released model is picked up without a code change.
_DEFAULT_MODELS = {
    "vertex": {
        "coder": ["gemini-3.1-pro-preview"],
        "pro":   ["gemini-3.1-pro-preview"],
        "daily": ["gemini-3.6-flash"],
        "fast":  ["gemini-3.5-flash-lite"],
    },
    # Google AI Studio free tier: Flash + Flash-Lite only (Pro is paid-only).
    # Quotas are per model, so listing two models doubles the free requests.
    "gemini": {
        "coder": ["gemini-3.8-flash", "gemini-3.6-flash"],
        "pro":   ["gemini-3.8-flash", "gemini-3.6-flash"],
        "daily": ["gemini-3.6-flash", "gemini-3.8-flash"],
        "fast":  ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"],
    },
    "groq": {
        "coder": ["openai/gpt-oss-120b"],
        "pro":   ["openai/gpt-oss-120b"],
        "daily": ["openai/gpt-oss-120b", "qwen/qwen3.8-27b"],
        "fast":  ["openai/gpt-oss-20b", "llama-3.1-8b-instant"],
    },
    "nvidia": {
        "coder": ["deepseek-ai/deepseek-v4-flash", "~deepseek-v4", "~qwen3-coder",
                  "moonshotai/kimi-k3.1-pro", "~kimi-k3"],
        "pro":   ["moonshotai/kimi-k3.1-pro", "~kimi-k3", "z-ai/glm-5.2", "~glm-5",
                  "deepseek-ai/deepseek-v4-flash", "~deepseek-v4"],
        "daily": ["~glm-5-3-flash", "deepseek-ai/deepseek-v4-flash", "~deepseek-v4",
                  "~minimax-m3", "nvidia/nemotron-3-ultra-550b-a55b"],
        "fast":  ["~nemotron-3-5-lightning", "~glm-5-3-flash", "~minimax-m3-1-flash",
                  "deepseek-ai/deepseek-v4-flash"],
    },
    # Only ":free" ids are ever chosen by a "~pattern" here (see _FUZZY_FILTER).
    "openrouter": {
        "coder": ["qwen/qwen3-coder:free", "~qwen3-coder", "openai/gpt-oss-120b:free"],
        "pro":   ["openai/gpt-oss-120b:free", "~deepseek", "~kimi", "~glm",
                  "meta-llama/llama-3.3-70b-instruct:free"],
        "daily": ["openai/gpt-oss-120b:free", "meta-llama/llama-3.3-70b-instruct:free", "~gemma"],
        "fast":  ["openai/gpt-oss-20b:free", "~gemma", "meta-llama/llama-3.3-70b-instruct:free"],
    },
    "cerebras": {
        "coder": ["gpt-oss-120b", "qwen-3.8-27b"],
        "pro":   ["gpt-oss-120b", "qwen-3.8-27b"],
        "daily": ["gpt-oss-120b", "qwen-3.8-27b"],
        "fast":  ["qwen-3.8-27b", "gpt-oss-120b"],
    },
    "custom": {t: [] for t in TIERS},  # filled from CUSTOM_LLM_MODELS
}

# Provider facts: transport, endpoint, output/context ceilings, vision.
_PROVIDER_INFO = {
    "vertex":     {"kind": "genai", "max_output": 65536, "context": 1_000_000, "vision": True},
    "gemini":     {"kind": "genai", "max_output": 65536, "context": 1_000_000, "vision": True},
    "groq":       {"kind": "openai", "base_url": "https://api.groq.com/openai/v1",
                   "max_output": 32768, "context": 131072, "vision": False},
    "nvidia":     {"kind": "openai", "base_url": "https://integrate.api.nvidia.com/v1",
                   "max_output": 32768, "context": 131072, "vision": False},
    "openrouter": {"kind": "openai", "base_url": "https://openrouter.ai/api/v1",
                   "max_output": 16384, "context": 131072, "vision": False},
    "cerebras":   {"kind": "openai", "base_url": "https://api.cerebras.ai/v1",
                   "max_output": 16384, "context": 65536, "vision": False},
    "custom":     {"kind": "openai", "base_url": "",
                   "max_output": 16384, "context": 131072, "vision": False},
}

# Model ids that can see images even on a provider that's text-only overall.
_VISION_ID_RE = re.compile(r"(vision|-vl\b|-vl-|omni|llama-4|gemma-3|gemma-4|pixtral)", re.I)
# Never pick these by a "~pattern" — they're not chat models.
_NON_CHAT_RE = re.compile(r"(embed|rerank|guard|safety|reward|whisper|tts|transcri|image|video|"
                          r"retriev|parse|ocr|clip\b|vila|nvclip|deplot|safeguard|orpheus)", re.I)
_FUZZY_FILTER = {
    # Never wander onto a paid OpenRouter model by accident.
    "openrouter": lambda mid: mid.endswith(":free") or os.environ.get("OPENROUTER_ALLOW_PAID") == "1",
}


def _envint(name, default):
    try:
        return int(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


def _clean_key(v):
    # A stray trailing newline in a pasted secret breaks the Authorization
    # header (it crashed the frontend proxy once already) — strip it.
    return (v or "").strip()


def _keys_from_env(*names):
    out = []
    for n in names:
        k = _clean_key(os.environ.get(n))
        if k and k not in out:
            out.append(k)
    return out


# ════════════════════════════════════════════════════════════════════════════
# Provider registry
# ════════════════════════════════════════════════════════════════════════════
_REGISTRY = None
_REGISTRY_LOCK = threading.Lock()


def _build_registry():
    reg = {}

    # Vertex — only if a project is set (creds or ADC handled by config.py).
    try:
        from config import VERTEX_PROJECT_ID
    except Exception:
        VERTEX_PROJECT_ID = ""
    if VERTEX_PROJECT_ID and os.environ.get("DISABLE_VERTEX", "").strip() not in ("1", "true", "yes"):
        reg["vertex"] = {"keys": ["vertex"]}

    gemini_keys = _keys_from_env("GEMINI_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY_2",
                                 "GEMINI_API_KEY_3", "GEMINI_API_KEY_4", "GEMINI_API_KEY_5")
    if gemini_keys:
        reg["gemini"] = {"keys": gemini_keys}

    groq_keys = _keys_from_env("GROQ_API_KEY", "GROQ_API_KEY_BACKUP", "GROQ_API_KEY_3",
                               "GROQ_API_KEY_4", "GROQ_API_KEY_5")
    if groq_keys:
        reg["groq"] = {"keys": groq_keys}

    nvidia_keys = _keys_from_env("NVIDIA_API_KEY", "NVIDIA_API_KEY_BACKUP", "NVIDIA_API_KEY_3",
                                 "NVIDIA_API_KEY_4", "NVIDIA_API_KEY_5")
    if nvidia_keys:
        reg["nvidia"] = {"keys": nvidia_keys}

    or_keys = _keys_from_env("OPENROUTER_API_KEY")
    if or_keys:
        reg["openrouter"] = {"keys": or_keys}

    cb_keys = _keys_from_env("CEREBRAS_API_KEY")
    if cb_keys:
        reg["cerebras"] = {"keys": cb_keys}

    custom_url = _clean_key(os.environ.get("CUSTOM_LLM_BASE_URL")).rstrip("/")
    if custom_url:
        # Local servers (Ollama / LM Studio) need no key; send a dummy one.
        reg["custom"] = {"keys": [_clean_key(os.environ.get("CUSTOM_LLM_API_KEY")) or "none"],
                         "base_url": custom_url}

    return reg


def registry():
    global _REGISTRY
    if _REGISTRY is None:
        with _REGISTRY_LOCK:
            if _REGISTRY is None:
                _REGISTRY = _build_registry()
                names = ", ".join(f"{p}({len(v['keys'])} key{'s' if len(v['keys']) != 1 else ''})"
                                  for p, v in _REGISTRY.items()) or "NONE"
                print(f"[LLM Router] Providers enabled: {names}")
                if not _REGISTRY:
                    print("[LLM Router] WARNING: no LLM provider configured — set at least one of "
                          "GEMINI_API_KEY, GROQ_API_KEY, NVIDIA_API_KEY, OPENROUTER_API_KEY")
    return _REGISTRY


def provider_info(provider):
    info = dict(_PROVIDER_INFO.get(provider, _PROVIDER_INFO["custom"]))
    if provider == "custom":
        info["base_url"] = (registry().get("custom") or {}).get("base_url", "")
        info["vision"] = os.environ.get("CUSTOM_LLM_VISION", "").strip() in ("1", "true", "yes")
        info["max_output"] = _envint("CUSTOM_LLM_MAX_OUTPUT", info["max_output"])
        info["context"] = _envint("CUSTOM_LLM_CONTEXT", info["context"])
    return info


# ════════════════════════════════════════════════════════════════════════════
# Tier resolution
# ════════════════════════════════════════════════════════════════════════════
def tier_for_model(model):
    """Map whatever a caller passes as `model` to one of the four tiers."""
    m = (model or "").strip().lower()
    if m.startswith("kautilya-"):
        m = m[len("kautilya-"):]
    if m in TIERS:
        return m
    if m == "research":
        return "pro"
    if "coder" in m or "code" in m:
        return "coder"
    if "lite" in m or "fast" in m or "instant" in m or "lightning" in m:
        return "fast"
    if "pro" in m or "ultra" in m or "120b" in m:
        return "pro"
    return "daily"


def split_pinned(model):
    """'groq:openai/gpt-oss-120b' → ('groq', 'openai/gpt-oss-120b'); else (None, None)."""
    if isinstance(model, str) and ":" in model:
        head, rest = model.split(":", 1)
        if head.strip().lower() in _PROVIDER_INFO and rest.strip():
            return head.strip().lower(), rest.strip()
    return None, None


def chain_for_tier(tier):
    raw = os.environ.get(f"LLM_CHAIN_{tier.upper()}", "").strip()
    order = [p.strip().lower() for p in raw.split(",") if p.strip()] if raw else _DEFAULT_CHAINS[tier]
    reg = registry()
    out = [p for p in order if p in reg]
    # Vertex stays first whenever configured unless the env chain says otherwise.
    if not raw and "vertex" in reg and out and out[0] != "vertex":
        out = ["vertex"] + [p for p in out if p != "vertex"]
    return out


def model_prefs(provider, tier):
    env = os.environ.get(f"{provider.upper()}_MODELS_{tier.upper()}", "").strip()
    if env:
        return [x.strip() for x in env.split(",") if x.strip()]
    if provider == "custom":
        specific = os.environ.get(f"CUSTOM_LLM_MODEL_{tier.upper()}", "").strip()
        if specific:
            return [x.strip() for x in specific.split(",") if x.strip()]
        return [x.strip() for x in os.environ.get("CUSTOM_LLM_MODELS", "").split(",") if x.strip()]
    if provider == "vertex":
        v = os.environ.get(f"VERTEX_MODEL_{tier.upper()}", "").strip()
        if v:
            return [v]
    return list(_DEFAULT_MODELS.get(provider, {}).get(tier, []))


# ── Live model discovery (OpenAI-compatible GET /models) ────────────────────
_DISCOVERY = {}           # provider -> (expires_at, set(ids) | None)
_DISCOVERY_LOCK = threading.Lock()


def _norm(s):
    return re.sub(r"[._]", "-", (s or "").lower())


def _list_models(provider, allow_network=True):
    """Set of model ids the provider currently serves, or None if unknown.
    Cached (6h on success, 5 min on failure) so it costs one call, rarely.
    allow_network=False only consults the cache (for async callers)."""
    now = time.time()
    with _DISCOVERY_LOCK:
        hit = _DISCOVERY.get(provider)
        if hit and hit[0] > now:
            return hit[1]
    if not allow_network:
        return None
    info = provider_info(provider)
    ids = None
    if info["kind"] == "openai" and info.get("base_url"):
        key = (registry().get(provider) or {}).get("keys", [""])[0]
        try:
            r = requests.get(f"{info['base_url']}/models",
                             headers={"Authorization": f"Bearer {key}"}, timeout=(5, 15))
            if r.status_code == 200:
                data = r.json()
                items = data.get("data", data if isinstance(data, list) else [])
                ids = {it.get("id") for it in items if isinstance(it, dict) and it.get("id")}
                ids = ids or None
            else:
                print(f"[LLM Router] {provider} model list → HTTP {r.status_code}")
        except Exception as e:
            print(f"[LLM Router] {provider} model list failed: {e}")
    ttl = _envint("LLM_DISCOVERY_TTL", 6 * 3600) if ids else 300
    with _DISCOVERY_LOCK:
        _DISCOVERY[provider] = (now + ttl, ids)
    return ids


def forget_model_list(provider):
    with _DISCOVERY_LOCK:
        _DISCOVERY.pop(provider, None)


def resolve_models(provider, tier, limit=None, allow_network=True):
    """Concrete model ids to try on `provider` for `tier`, best first."""
    limit = limit or _envint("LLM_MAX_MODELS_PER_PROVIDER", 2)
    prefs = model_prefs(provider, tier)
    if not prefs:
        return []
    # Known providers' /models lists are authoritative, so exact ids missing
    # from them are skipped. A custom server's list may not be (some don't
    # implement /models properly), so there it's only used for ~patterns.
    has_pattern = any(p.startswith("~") for p in prefs)
    authoritative = provider in ("nvidia", "openrouter", "groq", "cerebras")
    available = None
    if (has_pattern or authoritative) and provider_info(provider)["kind"] == "openai":
        available = _list_models(provider, allow_network)
    filter_exact = authoritative and available is not None
    flt = _FUZZY_FILTER.get(provider, lambda _mid: True)
    out = []
    for p in prefs:
        if len(out) >= limit:
            break
        if p.startswith("~"):
            if not available:
                continue  # can't resolve a pattern without the live list
            frag = _norm(p[1:])
            matches = sorted((mid for mid in available
                              if frag in _norm(mid) and not _NON_CHAT_RE.search(mid) and flt(mid)),
                             reverse=True)  # reverse-lexicographic ≈ newest version first
            for mid in matches:
                if mid not in out:
                    out.append(mid)
                    break
        else:
            if filter_exact and p not in available:
                continue  # provider doesn't serve it (retired/renamed) — don't burn a 404
            if p not in out:
                out.append(p)
    return out


def is_vision_model(provider, model):
    return bool(provider_info(provider).get("vision")) or bool(_VISION_ID_RE.search(model or ""))


# ════════════════════════════════════════════════════════════════════════════
# Cooldowns (rate limits / bad keys / missing models) + learned limits
# ════════════════════════════════════════════════════════════════════════════
_COOLDOWN = {}            # (provider, key_idx, model|"*") -> until_ts
_COOLDOWN_REASON = {}
_LEARNED_TPM = {}         # (provider, model) -> tokens/minute limit from headers
_STATE_LOCK = threading.Lock()
_RR = {}                  # provider -> round-robin counter for key rotation


def _cool(provider, key_idx, model, seconds, reason):
    seconds = max(5, min(int(seconds), 6 * 3600))
    k = (provider, key_idx, model or "*")
    with _STATE_LOCK:
        until = time.time() + seconds
        if until > _COOLDOWN.get(k, 0):
            _COOLDOWN[k] = until
            _COOLDOWN_REASON[k] = reason
    print(f"[LLM Router] cooldown {provider}#{key_idx} {model or '*'} for {seconds}s — {reason}")


def _cooling(provider, key_idx, model):
    now = time.time()
    with _STATE_LOCK:
        return (_COOLDOWN.get((provider, key_idx, model), 0) > now or
                _COOLDOWN.get((provider, key_idx, "*"), 0) > now)


def _parse_duration(s):
    """'41s' / '1m30.5s' / '2.5' / '120ms' → seconds (float) or None."""
    if s is None:
        return None
    s = str(s).strip()
    try:
        return float(s)
    except ValueError:
        pass
    total, found = 0.0, False
    for num, unit in re.findall(r"([\d.]+)\s*(ms|h|m|s)", s):
        found = True
        n = float(num)
        total += {"ms": n / 1000, "h": n * 3600, "m": n * 60, "s": n}[unit]
    return total if found else None


_DAILY_QUOTA_RE = re.compile(r"(per.?day|perday|RPD|TPD|daily|free-models-per-day|quota.*day)", re.I)


def _retry_after_seconds(headers, body):
    headers = headers or {}
    for h in ("retry-after", "x-ratelimit-reset-requests", "x-ratelimit-reset-tokens"):
        v = _parse_duration(headers.get(h))
        if v:
            return v
    # JSON ("retryDelay": "41s") or the google-genai SDK's dict repr ('retryDelay': '41s')
    m = re.search(r"""["']retryDelay["']\s*:\s*["']([^"']+)["']""", body or "") or \
        re.search(r"try again in ([\d.]+\s*(?:ms|h|m|s)(?:[\d.]+\s*(?:ms|s))?)", body or "", re.I) or \
        re.search(r"retry in ([\d.]+)\s*s", body or "", re.I)
    if m:
        return _parse_duration(m.group(1))
    return None


class ProviderError(Exception):
    """A failed attempt. `kind` decides what the router does next."""
    def __init__(self, kind, message, status=None):
        super().__init__(message)
        self.kind = kind          # rate_limit | auth | not_found | too_large | bad_request | transient
        self.status = status


def _classify(status, body, headers=None):
    text = (body or "")[:2000]
    low = text.lower()
    if status == 429 or "resource_exhausted" in low or "rate limit" in low or "rate_limit" in low:
        return "rate_limit"
    if status == 413 or "too large" in low or "context length" in low or "context_length" in low \
            or "maximum context" in low or "reduce the length" in low or "too many tokens" in low:
        return "too_large"
    if status in (401, 402, 403) or "permission_denied" in low or "billing" in low or "api key not valid" in low \
            or "invalid api key" in low or "unauthorized" in low or "insufficient credit" in low \
            or "insufficient_quota" in low or "payment required" in low:
        return "auth"
    if status == 404 or "model_not_found" in low or "does not exist" in low or "decommissioned" in low \
            or "not found for api version" in low or "no endpoints found" in low or "unknown model" in low:
        return "not_found"
    if status in (400, 422):
        return "bad_request"
    return "transient"


def _handle_failure(provider, key_idx, model, err, headers=None, body=""):
    """Apply the right cooldown for a failed attempt."""
    from services.llm_service import record_model_result
    kind = err.kind
    if kind == "rate_limit":
        wait = _retry_after_seconds(headers, body)
        daily = bool(_DAILY_QUOTA_RE.search(body or ""))
        if daily:
            wait = max(wait or 0, _envint("LLM_DAILY_QUOTA_COOLDOWN", 3600))
        # OpenRouter's free cap is per account, not per model.
        scope = "*" if (provider == "openrouter" and daily) else model
        _cool(provider, key_idx, scope, wait or 60, f"rate limited{' (daily quota)' if daily else ''}")
        m = re.search(r"Limit\s+(\d+),\s*Requested", body or "")
        if m and "tokens per minute" in (body or "").lower():
            with _STATE_LOCK:
                _LEARNED_TPM[(provider, model)] = int(m.group(1))
    elif kind == "auth":
        _cool(provider, key_idx, "*", _envint("LLM_AUTH_COOLDOWN", 1800),
              f"auth/billing error: {str(err)[:120]}")
    elif kind == "not_found":
        _cool(provider, key_idx, model, 6 * 3600, f"model unavailable: {str(err)[:120]}")
        forget_model_list(provider)
    elif kind == "too_large":
        m = re.search(r"Limit\s+(\d+),\s*Requested", body or "")
        if m and "tokens per minute" in (body or "").lower():
            with _STATE_LOCK:
                _LEARNED_TPM[(provider, model)] = int(m.group(1))
    elif kind == "transient":
        record_model_result(f"{provider}:{model}", False, error=err)


def _learn_from_headers(provider, model, headers):
    try:
        v = headers.get("x-ratelimit-limit-tokens")
        if v:
            with _STATE_LOCK:
                _LEARNED_TPM[(provider, model)] = int(float(v))
    except Exception:
        pass


def _tpm_limit(provider, model):
    with _STATE_LOCK:
        learned = _LEARNED_TPM.get((provider, model))
    if learned:
        return learned
    if provider == "groq":
        return _envint("GROQ_TPM_LIMIT", 8000) or None   # free plan; 0 disables
    if provider == "cerebras":
        return _envint("CEREBRAS_TPM_LIMIT", 0) or None
    return None


# ════════════════════════════════════════════════════════════════════════════
# Request shaping
# ════════════════════════════════════════════════════════════════════════════
def has_images(messages):
    for m in messages or []:
        c = m.get("content") if isinstance(m, dict) else None
        if isinstance(c, list) and any(isinstance(p, dict) and p.get("type") == "image_url" for p in c):
            return True
    return False


def estimate_tokens(messages, tools=None, with_images=True):
    chars, images = 0, 0
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        c = m.get("content")
        if isinstance(c, str):
            chars += len(c)
        elif isinstance(c, list):
            for p in c:
                if isinstance(p, dict):
                    if p.get("type") == "text":
                        chars += len(p.get("text") or "")
                    elif p.get("type") == "image_url":
                        images += 1
        if m.get("tool_calls"):
            chars += len(json.dumps(m["tool_calls"], default=str))
        chars += 16
    if tools:
        chars += len(json.dumps(tools, default=str))
    # ~3.5 chars/token for mixed English/code; deliberately a bit pessimistic.
    return int(chars / 3.5) + (1100 * images if with_images else 0)


_IMAGE_NOTE = ("[An image was attached, but the model answering right now can't view images. "
               "Say so briefly and answer from the text alone.]")


def to_openai_messages(messages, vision_ok):
    """Normalise app messages into a strict OpenAI chat payload. Drops any
    extra keys chat history carries (timestamps, ids, reasoning…), which
    stricter providers reject with a 400."""
    out = []
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role == "function":
            role = "tool"
        if role not in ("system", "user", "assistant", "tool"):
            continue
        content = m.get("content")
        if isinstance(content, list):
            texts, parts, had_image = [], [], False
            for p in content:
                if not isinstance(p, dict):
                    continue
                if p.get("type") == "text":
                    texts.append(p.get("text") or "")
                    parts.append({"type": "text", "text": p.get("text") or ""})
                elif p.get("type") == "image_url":
                    had_image = True
                    url = (p.get("image_url") or {}).get("url") if isinstance(p.get("image_url"), dict) else p.get("image_url")
                    if url:
                        parts.append({"type": "image_url", "image_url": {"url": url}})
            if role == "user" and vision_ok and had_image:
                content = parts
            else:
                content = "\n".join(t for t in texts if t)
                if had_image:
                    content = (content + "\n\n" if content else "") + _IMAGE_NOTE
        elif content is not None and not isinstance(content, str):
            content = json.dumps(content, default=str)

        entry = {"role": role}
        if role == "assistant" and m.get("tool_calls"):
            calls = []
            for i, tc in enumerate(m["tool_calls"]):
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") or {}
                args = fn.get("arguments", "")
                if not isinstance(args, str):
                    args = json.dumps(args, default=str)
                calls.append({"id": tc.get("id") or f"call_{i}", "type": "function",
                              "function": {"name": fn.get("name") or "", "arguments": args or "{}"}})
            entry["tool_calls"] = calls
            entry["content"] = content or None
        elif role == "tool":
            entry["tool_call_id"] = m.get("tool_call_id") or "call_0"
            entry["content"] = content if isinstance(content, str) else ""
            if m.get("name"):
                entry["name"] = m["name"]
        else:
            entry["content"] = content if content is not None else ""
            if role == "assistant" and not entry["content"]:
                continue  # empty assistant turns 400 on several providers
        out.append(entry)
    return out


def _apply_reasoning(provider, model, payload, max_thinking, show_thinking, reasoning_budget, reasoning_effort):
    """Each provider/model family spells 'think harder' / 'don't think'
    differently. Unknown params are stripped and retried on a 400, so a
    wrong guess here costs one round trip, never a failed answer."""
    mid = (model or "").lower()
    if "gpt-oss" in mid and provider in ("groq", "cerebras", "nvidia", "openrouter", "custom"):
        if provider == "openrouter":
            payload["reasoning"] = {"effort": "high" if max_thinking else "low", "exclude": not show_thinking}
        else:
            payload["reasoning_effort"] = reasoning_effort if reasoning_effort in ("low", "medium", "high") \
                else ("high" if max_thinking else "low")
            if provider == "groq":
                payload["include_reasoning"] = bool(show_thinking)
        return
    if provider == "groq" and "qwen" in mid:
        payload["reasoning_effort"] = "default" if max_thinking else "none"
        payload["reasoning_format"] = "parsed" if show_thinking else "hidden"
        return
    if provider == "nvidia":
        # Ported from the pre-Vertex NVIDIA NIM integration, where these were
        # verified against each family's chat template.
        if mid.startswith("z-ai/glm") or mid.startswith("nvidia/nemotron"):
            payload["chat_template_kwargs"] = {"enable_thinking": bool(max_thinking)}
            if mid.startswith("z-ai/glm"):
                payload["chat_template_kwargs"]["clear_thinking"] = False
            if max_thinking and mid.startswith("nvidia/nemotron"):
                payload["reasoning_budget"] = reasoning_budget if (reasoning_budget and reasoning_budget > 0) else 16384
        elif mid.startswith("deepseek-ai/deepseek"):
            payload["chat_template_kwargs"] = {"thinking": bool(max_thinking)}
            if max_thinking:
                payload["reasoning_effort"] = reasoning_effort or "high"
        elif "qwen3" in mid:
            payload["chat_template_kwargs"] = {"enable_thinking": bool(max_thinking)}
        return
    if provider == "openrouter":
        if max_thinking:
            payload["reasoning"] = {"effort": "high", "exclude": not show_thinking}
        elif not show_thinking:
            payload["reasoning"] = {"exclude": True}
        return
    if provider == "cerebras" and "qwen" in mid and not max_thinking:
        payload["reasoning_effort"] = "none"


_OPTIONAL_KEYS = ("reasoning_effort", "include_reasoning", "reasoning_format", "reasoning",
                  "chat_template_kwargs", "reasoning_budget", "top_p", "response_format",
                  "stream_options", "parallel_tool_calls")


# ════════════════════════════════════════════════════════════════════════════
# Inline <think>…</think> splitter (Qwen / DeepSeek-style reasoning in content)
# ════════════════════════════════════════════════════════════════════════════
class ThinkTagSplitter:
    OPEN, CLOSE = "<think>", "</think>"

    def __init__(self):
        self.state = "start"   # start → (thinking →) content
        self.buf = ""

    def feed(self, text):
        """Yields ('thinking'|'content', text) pieces."""
        self.buf += text
        while self.buf:
            if self.state == "start":
                s = self.buf.lstrip()
                if s.startswith(self.OPEN):
                    self.buf = s[len(self.OPEN):]
                    self.state = "thinking"
                elif self.OPEN.startswith(s):
                    return  # could still become "<think>" — wait for more
                else:
                    self.state = "content"
            elif self.state == "thinking":
                i = self.buf.find(self.CLOSE)
                if i >= 0:
                    if i:
                        yield ("thinking", self.buf[:i])
                    self.buf = self.buf[i + len(self.CLOSE):].lstrip("\n")
                    self.state = "content"
                else:
                    keep = len(self.CLOSE) - 1   # a split "</thi" may be at the end
                    if len(self.buf) > keep:
                        yield ("thinking", self.buf[:-keep])
                        self.buf = self.buf[-keep:]
                    return
            else:
                yield ("content", self.buf)
                self.buf = ""

    def flush(self):
        if self.buf:
            yield ("thinking" if self.state == "thinking" else "content", self.buf)
            self.buf = ""


def strip_think_tags(text):
    if not text:
        return text
    return re.sub(r"^\s*<think>.*?</think>\s*", "", text, flags=re.S)


# ════════════════════════════════════════════════════════════════════════════
# OpenAI-compatible transport
# ════════════════════════════════════════════════════════════════════════════
_HTTP = None


def _session():
    global _HTTP
    if _HTTP is None:
        from services.llm_service import _make_pooled_session
        _HTTP = _make_pooled_session()
    return _HTTP


def _headers(provider, key, stream):
    h = {"Authorization": f"Bearer {key}", "Content-Type": "application/json", "Connection": "keep-alive"}
    if stream:
        h["Accept"] = "text/event-stream"
        h["Accept-Encoding"] = "identity"   # no gzip buffering of SSE tokens
    if provider == "openrouter":
        # Optional attribution headers for OpenRouter's app rankings.
        site = os.environ.get("PUBLIC_BASE_URL", "").strip()
        if site:
            h["HTTP-Referer"] = site
        h["X-Title"] = "Kautilya AI"
    return h


def _post(provider, key, payload, stream, timeout):
    """POST /chat/completions; on a 400 retry once with only the core
    params (drops the reasoning/sampling extras some models reject)."""
    url = f"{provider_info(provider)['base_url']}/chat/completions"
    resp = _session().post(url, headers=_headers(provider, key, stream), json=payload,
                           timeout=timeout, stream=stream)
    if resp.status_code in (400, 422) and any(k in payload for k in _OPTIONAL_KEYS):
        body = resp.text[:2000]
        if _classify(resp.status_code, body) == "bad_request":
            slim = {k: v for k, v in payload.items() if k not in _OPTIONAL_KEYS}
            print(f"[LLM Router] {provider}:{payload.get('model')} 400 → retrying without extras ({body[:160]})")
            resp = _session().post(url, headers=_headers(provider, key, stream), json=slim,
                                   timeout=timeout, stream=stream)
    return resp


def openai_stream(provider, key, payload, show_thinking, timeout):
    """Generator of app events from an OpenAI-compatible SSE stream.
    Raises ProviderError for an HTTP failure (before anything is yielded)."""
    resp = _post(provider, key, payload, True, timeout)
    if resp.status_code != 200:
        body = resp.text[:3000]
        err = ProviderError(_classify(resp.status_code, body), f"HTTP {resp.status_code}: {body[:300]}",
                            resp.status_code)
        err.headers, err.body = dict(resp.headers), body
        resp.close()
        raise err
    _learn_from_headers(provider, payload.get("model"), resp.headers)

    def gen():
        splitter = ThinkTagSplitter()
        thinking_active = False
        tool_slots = {}
        finish = None
        try:
            for raw in resp.iter_lines():
                if not raw:
                    continue
                line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
                if line.startswith(":") or not line.startswith("data:"):
                    continue          # SSE comments / keep-alives
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    obj = json.loads(data)
                except ValueError:
                    continue
                if obj.get("error"):
                    e = obj["error"]
                    msg = e.get("message") if isinstance(e, dict) else str(e)
                    code = e.get("code") if isinstance(e, dict) else None
                    err = ProviderError(_classify(code if isinstance(code, int) else None, json.dumps(e)),
                                        f"stream error: {msg}", code if isinstance(code, int) else None)
                    err.headers, err.body = {}, json.dumps(e)
                    raise err
                choices = obj.get("choices") or []
                if not choices:
                    continue
                ch = choices[0] or {}
                delta = ch.get("delta") or {}
                if ch.get("finish_reason"):
                    finish = ch["finish_reason"]

                reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                if isinstance(reasoning, str) and reasoning:
                    if show_thinking:
                        thinking_active = True
                        yield {"thinking": reasoning}

                for tc in delta.get("tool_calls") or []:
                    if not isinstance(tc, dict):
                        continue
                    idx = tc.get("index", len(tool_slots))
                    slot = tool_slots.setdefault(idx, {"index": idx, "id": None, "type": "function",
                                                       "function": {"name": "", "arguments": ""}})
                    if tc.get("id"):
                        slot["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        slot["function"]["name"] = fn["name"]
                    a = fn.get("arguments")
                    if a is not None:
                        slot["function"]["arguments"] += a if isinstance(a, str) else json.dumps(a)

                content = delta.get("content")
                if isinstance(content, str) and content:
                    for kind, piece in splitter.feed(content):
                        if kind == "thinking":
                            if show_thinking and piece:
                                thinking_active = True
                                yield {"thinking": piece}
                        elif piece:
                            if thinking_active:
                                yield {"thinking_done": True}
                                thinking_active = False
                            yield {"chunk": piece}
            for kind, piece in splitter.flush():
                if kind == "thinking":
                    if show_thinking and piece:
                        thinking_active = True
                        yield {"thinking": piece}
                elif piece:
                    if thinking_active:
                        yield {"thinking_done": True}
                        thinking_active = False
                    yield {"chunk": piece}
            if thinking_active:
                yield {"thinking_done": True}
            # Tool calls are emitted whole, one event per call — the same
            # contract the Gemini path has always had.
            for idx in sorted(tool_slots):
                s = tool_slots[idx]
                if not s["function"]["name"]:
                    continue
                s["id"] = s["id"] or f"call_{uuid.uuid4().hex[:24]}"
                s["function"]["arguments"] = s["function"]["arguments"] or "{}"
                yield {"tool_calls": [s]}
            if finish == "length":
                yield {"_finish_reason": "length"}
        finally:
            resp.close()
    return gen()


def openai_complete(provider, key, payload, timeout):
    """Non-streaming call → answer text ('' if the model returned nothing)."""
    resp = _post(provider, key, payload, False, timeout)
    if resp.status_code != 200:
        body = resp.text[:3000]
        err = ProviderError(_classify(resp.status_code, body), f"HTTP {resp.status_code}: {body[:300]}",
                            resp.status_code)
        err.headers, err.body = dict(resp.headers), body
        raise err
    _learn_from_headers(provider, payload.get("model"), resp.headers)
    data = resp.json()
    if data.get("error"):
        e = data["error"]
        err = ProviderError(_classify(None, json.dumps(e)), f"error: {e}")
        err.headers, err.body = {}, json.dumps(e)
        raise err
    msg = ((data.get("choices") or [{}])[0] or {}).get("message") or {}
    return strip_think_tags(msg.get("content") or "")


# ════════════════════════════════════════════════════════════════════════════
# Candidate planning
# ════════════════════════════════════════════════════════════════════════════
def plan_candidates(model, messages, tools=None):
    """Ordered list of dicts {provider, model, key, key_idx, vision} to try."""
    reg = registry()
    pinned_provider, pinned_model = split_pinned(model)
    tier = tier_for_model(pinned_model if pinned_provider else model)
    explicit_gemini = (model or "").strip().lower().startswith("gemini-") and not pinned_provider

    providers_models = []
    if pinned_provider and pinned_provider in reg:
        providers_models.append((pinned_provider, [pinned_model]))
    for p in chain_for_tier(tier):
        if p == "vertex" and explicit_gemini:
            models = [model.strip()]        # a caller asked for a specific Gemini id
        else:
            models = resolve_models(p, tier)
        providers_models.append((p, models))

    needs_vision = has_images(messages)
    cands, seen = [], set()
    for p, models in providers_models:
        keys = reg.get(p, {}).get("keys", [])
        if not keys:
            continue
        with _STATE_LOCK:
            start = _RR.get(p, 0)
            _RR[p] = start + 1
        for mid in models:
            for j in range(len(keys)):
                ki = (start + j) % len(keys)
                if (p, mid, ki) in seen:
                    continue
                seen.add((p, mid, ki))
                cands.append({"provider": p, "model": mid, "key": keys[ki], "key_idx": ki,
                              "vision": is_vision_model(p, mid), "tier": tier})
    if needs_vision:
        # Models that can see the image go first; text-only ones stay as a
        # last resort (the image is replaced by a short note for them).
        cands = [c for c in cands if c["vision"]] + [c for c in cands if not c["vision"]]
    return tier, cands


# Models that always spend hidden reasoning tokens out of max_tokens, even
# with reasoning turned down — a 20-token title request would come back empty.
_ALWAYS_REASONS_RE = re.compile(r"(gpt-oss|kimi-k|minimax|qwen3|-r1\b|reason|think)", re.I)


def fit_max_tokens(cand, est_prompt, requested):
    """Clamp the output budget to what this provider/model can accept.
    Returns None when the request can't fit at all (skip this candidate)."""
    info = provider_info(cand["provider"])
    wanted = int(requested or 4096)
    if info["kind"] == "openai" and _ALWAYS_REASONS_RE.search(cand["model"] or ""):
        wanted = max(wanted + 512, 1024)   # headroom for the reasoning pass
    budget = min(wanted, info["max_output"])
    floor = min(256, wanted)
    room = info["context"] - est_prompt - 256
    if room < floor:
        return None
    budget = min(budget, room)
    tpm = _tpm_limit(cand["provider"], cand["model"])
    if tpm:
        room = tpm - est_prompt - 128
        if room < floor:
            return None
        budget = min(budget, room)
    return max(1, budget)


def build_openai_payload(cand, messages, *, temperature, top_p, max_tokens, tools, tool_choice,
                         stream, json_mode, max_thinking, show_thinking, reasoning_budget, reasoning_effort):
    payload = {
        "model": cand["model"],
        "messages": to_openai_messages(messages, cand["vision"]),
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": stream,
    }
    if top_p is not None and top_p < 1.0:
        payload["top_p"] = top_p
    if tools:
        payload["tools"] = tools
        if tool_choice:
            payload["tool_choice"] = tool_choice
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    _apply_reasoning(cand["provider"], cand["model"], payload, max_thinking, show_thinking,
                     reasoning_budget, reasoning_effort)
    return payload


def note_success(cand, latency_ms):
    from services.llm_service import record_model_result
    record_model_result(f"{cand['provider']}:{cand['model']}", True, latency_ms=latency_ms)


def note_failure(cand, err):
    _handle_failure(cand["provider"], cand["key_idx"], cand["model"], err,
                    getattr(err, "headers", None), getattr(err, "body", "") or str(err))


def candidate_available(cand):
    from services.llm_service import model_circuit_open
    if _cooling(cand["provider"], cand["key_idx"], cand["model"]):
        return False
    return not model_circuit_open(f"{cand['provider']}:{cand['model']}")


# ════════════════════════════════════════════════════════════════════════════
# Status / diagnostics
# ════════════════════════════════════════════════════════════════════════════
def status_snapshot(resolve=True):
    reg = registry()
    now = time.time()
    with _STATE_LOCK:
        cooldowns = [
            {"provider": p, "key": ki, "model": m, "remaining_s": round(u - now),
             "reason": _COOLDOWN_REASON.get((p, ki, m))}
            for (p, ki, m), u in _COOLDOWN.items() if u > now
        ]
        learned = {f"{p}:{m}": v for (p, m), v in _LEARNED_TPM.items()}
    tiers = {}
    for t in TIERS:
        tiers[t] = [{"provider": p, "models": resolve_models(p, t) if resolve else model_prefs(p, t)}
                    for p in chain_for_tier(t)]
    return {
        "enabled": {p: len(v["keys"]) for p, v in reg.items()},
        "tiers": tiers,
        "cooldowns": cooldowns,
        "learned_tpm_limits": learned,
    }


def voice_llm_targets():
    """Ordered (kind, settings) for the LiveKit voice pipeline's LLM — the
    lowest-latency configured providers first. kind is 'vertex', 'gemini'
    (google plugin with an API key) or 'openai' (OpenAI-compatible)."""
    reg = registry()
    out = []
    if "vertex" in reg:
        out.append(("vertex", {"model": (model_prefs("vertex", "fast") or ["gemini-3.5-flash-lite"])[0]}))
    if "groq" in reg:
        out.append(("openai", {"provider": "groq", "base_url": provider_info("groq")["base_url"],
                               "api_key": reg["groq"]["keys"][0],
                               "model": os.environ.get("VOICE_LLM_GROQ_MODEL", "openai/gpt-oss-20b")}))
    if "gemini" in reg:
        out.append(("gemini", {"api_key": reg["gemini"]["keys"][0],
                               "model": (model_prefs("gemini", "fast") or ["gemini-3.5-flash-lite"])[0]}))
    for p in ("cerebras", "nvidia", "openrouter", "custom"):
        if p in reg:
            # No network here: this runs inside LiveKit's async entrypoint.
            models = resolve_models(p, "fast", limit=1, allow_network=False)
            if models:
                out.append(("openai", {"provider": p, "base_url": provider_info(p)["base_url"],
                                       "api_key": reg[p]["keys"][0], "model": models[0]}))
    return out


# ════════════════════════════════════════════════════════════════════════════
# CLI: python -m services.llm_providers [--test]
# ════════════════════════════════════════════════════════════════════════════
if __name__ == "__main__":
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except Exception:
        pass
    snap = status_snapshot()
    print(json.dumps({k: snap[k] for k in ("enabled", "tiers")}, indent=2))
    if "--test" in sys.argv:
        from services.llm_service import call_vertex_gemini
        for t in TIERS:
            t0 = time.time()
            out = call_vertex_gemini([{"role": "user", "content": "Reply with exactly: OK"}],
                                     model=f"kautilya-{t}", stream=False, max_tokens=64, temperature=0)
            print(f"{t:>6}: {round((time.time() - t0) * 1000):>6} ms → {out!r}")
        print(json.dumps(status_snapshot(resolve=False)["cooldowns"], indent=2))
