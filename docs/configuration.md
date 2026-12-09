# Configuration

Kautilya is configured entirely through environment variables. Nothing secret lives in the code.

- **Backend:** copy [`backend/.env.example`](../backend/.env.example) to `backend/.env`. `config.py` loads it with `python-dotenv` at startup.
- **Frontend:** copy [`frontend/.env.example`](../frontend/.env.example) to `frontend/.env`. `REACT_APP_*` values are baked in at build time; the others are read by `server.js` at runtime.

Only two backend variables and one chat-model key are required. Everything else turns on a feature, and a missing key disables that feature with a one-line note in the startup log instead of crashing.

> [!WARNING]
> Every `REACT_APP_*` variable ends up in the public JavaScript bundle. Never put a secret there.

---

## Required

| Variable | Description |
|---|---|
| `FLASK_SECRET_KEY` | Signs Flask sessions. Any long random string. |
| `FIREBASE_SERVICE_ACCOUNT_JSON` | Firebase Admin service account, as JSON or a file path. Verifies ID tokens and connects Firestore. (`FIREBASE_SERVICE_ACCOUNT` is accepted as a legacy alias by the workers.) |

Plus **at least one chat-model key** from the next section. `GEMINI_API_KEY`, `GROQ_API_KEY` and `NVIDIA_API_KEY` are all free.

## Chat model routing

Every chat tier is served by `services/llm_providers.py`, which walks an ordered chain of providers and fails over on rate limits (429), bad keys, retired models, oversized requests and outages. A provider is enabled just by setting its key. Each one has its own free quota, so the more you set, the more free requests you get.

| Provider | Variable | Free tier (Dec 2026) | Get a key |
|---|---|---|---|
| Google AI Studio | `GEMINI_API_KEY` (+ `_2`…`_5`) | Gemini Flash and Flash-Lite, per-model daily caps. The only free provider that reads images. | [aistudio.google.com/apikey](https://aistudio.google.com/apikey) |
| Groq | `GROQ_API_KEY` (+ `_BACKUP`, `_3`…`_5`) | 30 req/min, 1,000 req/day, **8K tokens/min** on gpt-oss | [console.groq.com/keys](https://console.groq.com/keys) |
| NVIDIA NIM | `NVIDIA_API_KEY` (+ `_BACKUP`, `_3`…`_5`) | ~40 req/min on large open models (Kimi, GLM, DeepSeek) | [build.nvidia.com](https://build.nvidia.com) |
| OpenRouter | `OPENROUTER_API_KEY` | `:free` models, 20 req/min, 50 req/day (1,000/day after a $10 top-up) | [openrouter.ai/keys](https://openrouter.ai/keys) |
| Cerebras | `CEREBRAS_API_KEY` | $5 trial credit, then paid | [cloud.cerebras.ai](https://cloud.cerebras.ai) |
| Any OpenAI-compatible server | `CUSTOM_LLM_BASE_URL`, `CUSTOM_LLM_API_KEY`, `CUSTOM_LLM_MODELS` | Whatever that server offers: Mistral, GitHub Models, Together, a local Ollama or LM Studio | |
| Vertex AI (paid) | `GOOGLE_VERTEX_CREDENTIALS_JSON`, `VERTEX_PROJECT_ID`, `VERTEX_LOCATION` | None. When set, it is tried first for every tier. `DISABLE_VERTEX=1` turns it off without deleting the secrets. | |

Default order per tier (providers without a key are skipped):

| Tier | Chain | Why |
|---|---|---|
| `kautilya-coder` | Vertex → custom → NVIDIA → Gemini → OpenRouter → Groq → Cerebras | Coder's system prompt is ~11K tokens, more than Groq's free 8K tokens/min |
| `kautilya-pro` | Vertex → custom → NVIDIA → Gemini → OpenRouter → Groq → Cerebras | Same, ~9K tokens |
| `kautilya-daily` | Vertex → custom → Gemini → Groq → NVIDIA → OpenRouter → Cerebras | Gemini sees images; Groq is fastest for short chats |
| `kautilya-fast` | Vertex → custom → Groq → Gemini → Cerebras → NVIDIA → OpenRouter | Lowest latency first |

When a message has an image, models that can see it move to the front. Text-only models further down get a short note in place of the image.

The router also:

- **Reads each provider's live model list** (`GET /models`, cached 6 h). A retired or renamed model is skipped instead of failing, and `~fragment` preferences pick the newest matching model.
- **Honours rate-limit cooldowns**: `Retry-After`, Groq's reset headers and Gemini's `retryDelay`. A daily-quota error benches that model for an hour. A bad key or billing error benches the whole provider for 30 minutes.
- **Fits each request to the provider**: it skips a provider whose context or tokens-per-minute limit can't hold the prompt, and lowers `max_tokens` to what fits.
- **Retries a 400 once without optional parameters** (reasoning and sampling flags that some models reject).

Tuning (all optional):

| Variable | Default | Description |
|---|---|---|
| `LLM_CHAIN_CODER`, `LLM_CHAIN_PRO`, `LLM_CHAIN_DAILY`, `LLM_CHAIN_FAST` | see above | Provider order, e.g. `nvidia,gemini,openrouter` |
| `<PROVIDER>_MODELS_<TIER>` | built in | Model preferences, comma-separated, e.g. `NVIDIA_MODELS_CODER=deepseek-ai/deepseek-v4-flash,~qwen3-coder`. A `~text` entry picks the newest live model whose id contains `text`. |
| `CUSTOM_LLM_MODEL_<TIER>`, `CUSTOM_LLM_VISION`, `CUSTOM_LLM_CONTEXT`, `CUSTOM_LLM_MAX_OUTPUT` | | Per-tier models and limits for the custom server |
| `VERTEX_MODEL_<TIER>` | `gemini-3.1-pro-preview` / `gemini-3.6-flash` / `gemini-3.5-flash-lite` | Vertex model per tier |
| `GROQ_TPM_LIMIT` | `8000` | Groq tokens-per-minute assumed until the API reports the real value. `0` disables the check (paid plans). |
| `LLM_MAX_MODELS_PER_PROVIDER` | `2` | How many models to try on each provider before moving on |
| `LLM_MAX_ATTEMPTS` | `6` | Network attempts per request before giving up |
| `LLM_DAILY_QUOTA_COOLDOWN`, `LLM_AUTH_COOLDOWN` | `3600`, `1800` | Seconds to bench a model after a daily-quota error, or a provider after an auth error |
| `LLM_STREAM_READ_TIMEOUT` | `120` | Longest gap between streamed tokens before failing over |
| `VOICE_LLM_GROQ_MODEL` | `openai/gpt-oss-20b` | Groq model for the voice-agent pipeline |

Any `model` setting below (research, analytics) also accepts a tier (`kautilya-pro`) or a pinned `provider:model`, such as `groq:openai/gpt-oss-120b`.

To check what's live, use `GET /api/health/llm` (enabled providers, the model each tier resolves to, active cooldowns), or from `backend/`:

```bash
python -m services.llm_providers          # show the resolved chains
python -m services.llm_providers --test   # send one prompt through every tier
```

## Other model settings

| Variable | Used for |
|---|---|
| `GROQ_API_KEY` | Also Whisper speech-to-text and the voice-agent LLM |
| `NVIDIA_NIM_API_KEY`, `NVIDIA_NIM_BASE_URL`, `EMBED_MODEL` | Knowledge-base embeddings (default model `baai/bge-m3`) |
| `GEMINI_API_KEY` | Also the vector store and Gemini Live voice |
| `GEMINI_LIVE_MODEL` | Realtime model for voice agents (default `gemini-3.1-flash-live-preview`) |
| `NIM_ANALYTICS_MODEL`, `NIM_ANALYTICS_FALLBACK_MODEL` | Post-call analysis models |
| `RESEARCH_PLANNER_MODEL`, `RESEARCH_SYNTH_MODEL`, `RESEARCH_SYNTH_FALLBACK_MODEL`, `RESEARCH_SYNTH_RETRY_BACKOFF` | Deep Research planner and synthesiser overrides |
| `RESEARCH_SECOND_PASS` | `1` (default) runs a second search round for better recall |
| `RESEARCH_QUERIES_R1`, `RESEARCH_FOLLOWUPS`, `RESEARCH_PER_QUERY`, `RESEARCH_PER_DOMAIN`, `RESEARCH_MAX_SOURCES` | Deep Research breadth: first-round queries, follow-ups, results per query, results per domain, total sources (defaults 6 / 5 / 6 / 3 / 12) |
| `RESEARCH_DOC_CHARS`, `RESEARCH_FETCH_TIMEOUT`, `RESEARCH_DEADLINE_S` | Characters kept per source, per-fetch timeout, overall deadline (defaults 3000 / 7 s / 540 s) |
| `RESEARCH_CONTINUATIONS`, `RESEARCH_SYNTH_TOKENS`, `RESEARCH_SYNTH_RETRIES` | Report length and retry budget (defaults 2 / 12000 / 2) |
| `AGENT_MAX_TURNS_DEFAULT`, `AGENT_MAX_TURNS_CODER` | Maximum tool-chaining turns per answer (defaults 80 / 200) |
| `LLM_CB_FAILURE_THRESHOLD`, `LLM_CB_COOLDOWN_SECONDS` | Circuit breaker: failures before a provider is skipped, and for how long |
| `LLM_MEMCACHE_MAX` | Size of the in-memory response cache (default 500) |
| `TRUTH_LENS` | `1` (default) enables cross-model answer verification |
| `ANSWER_SIZE_CLASSIFIER` | `1` enables an extra call that sizes answers to the question (default off) |

## Search & maps

| Variable | Description |
|---|---|
| `SERPAPI_API_KEY` | Web search for chat and Deep Research |
| `TAVILY_API_KEY` | Second search provider, queried in parallel and merged |
| `OMDB_API_KEY` | Movie lookups |
| `MAPPLS_CLIENT_ID`, `MAPPLS_CLIENT_SECRET` | Mappls (MapmyIndia) REST search and geocoding. Without them, maps fall back to OpenStreetMap. |
| `MAPPLS_MAP_SDK_KEY`, `MAPPLS_REST_KEY`, `MAPPLS_API_KEY` | Browser map SDK key and routing key (both fall back to `MAPPLS_API_KEY`) |

## Kautilya Computer (live browser)

Requires `pip install playwright && python -m playwright install chromium`. The Docker image does this for you.

| Variable | Default | Description |
|---|---|---|
| `BROWSER_MAX_SESSIONS` | `2` | Concurrent browser sessions per worker |
| `BROWSER_SESSION_TTL_S` | `1800` | Idle seconds before a session is closed |

## Voice, TTS & STT

| Variable | Description |
|---|---|
| `SARVAM_API_KEY` | Sarvam TTS/STT for Indian languages |
| `CARTESIA_API_KEY`, `ELEVENLABS_API_KEY` | Hosted TTS providers |
| `REVEALIQ_TTS_URL` | Base URL of your Kokoro TTS engine ([`RevealIQ ASR models/`](../RevealIQ%20ASR%20models)) |
| `STT_SPACE_BASE` | Base URL of your Nemotron STT engine ([`voicerecog/`](../voicerecog)) |
| `REVEALIQ_HF_TOKEN` / `HF_TOKEN` | Bearer token for those engines when hosted as private Hugging Face Spaces |

### LiveKit & telephony

| Variable | Description |
|---|---|
| `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET` | Your LiveKit Cloud (or self-hosted) project |
| `LIVEKIT_SIP_URI` | Your project's **SIP domain**, e.g. `abc123.sip.livekit.cloud`. This is a different host from `LIVEKIT_URL`. |
| `LIVEKIT_OUTBOUND_TRUNK_ID` | Outbound SIP trunk used for campaign and test calls |
| `LIVEKIT_AGENT_NAME` | Worker name for explicit agent dispatch |
| `LIVEKIT_NUM_IDLE` | Warm idle worker processes (default `2`) |
| `LIVEKIT_SIP_DIRECT_DISPATCH` | `true` dispatches inbound SIP calls straight to the named agent |
| `FREE_OUTBOUND_CALL_LIMIT` | Outbound calls allowed on the free tier (default `5`) |
| `WEBHOOK_SECRET` | Shared secret appended to the Vobiz / Exotel answer and events webhook URLs. Set it, or anyone could hit those endpoints. |
| `VOBIZ_MASTER_USER`, `VOBIZ_MASTER_PASS`, `VOBIZ_MASTER_NUMBER` | Master Vobiz account for test calls from Agent Studio |
| `CAMPAIGN_CONCURRENCY`, `CAMPAIGN_GLOBAL_MAX`, `CAMPAIGN_DIAL_PACING`, `CAMPAIGN_POLL_INTERVAL` | Outbound dialer tuning (`campaign_worker.py`) |

## Billing & email

| Variable | Description |
|---|---|
| `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET` | Razorpay API credentials |
| `RAZORPAY_WEBHOOK_SECRET` | Verifies `payment.captured` webhooks |
| `RAZORPAY_PRO_PLAN_ID`, `PRO_PRICE_INR` | Pro plan and its price (default ₹599) |
| `RESEND_API_KEY`, `RESEND_FROM`, `RESEND_MIN_INTERVAL` | Transactional email: welcome and re-engagement mails |
| `APP_URL` | Link used inside emails |
| `EMAIL_TEST_TOKEN` | Protects the email test endpoint |

## Integrations & MCP

| Variable | Description |
|---|---|
| `<PROVIDER>_CLIENT_ID`, `<PROVIDER>_CLIENT_SECRET` | OAuth app per provider, e.g. `HUBSPOT_`, `SALESFORCE_`, `SLACK_`, `GITHUB_`, `NOTION_` |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | One app for Gmail, Calendar, Drive, Sheets, Tasks, Docs, Contacts, YouTube |
| `MICROSOFT_CLIENT_ID`, `MICROSOFT_CLIENT_SECRET` | One app for Outlook, OneDrive, Teams |
| `CENTRAL_DOMAIN` (or `OAUTH_REDIRECT_DOMAIN`) | Public host that receives `/api/integrations/<id>/callback` |
| `MCP_DISABLED` | `true` skips all MCP servers |
| `MCP_ENABLED_SERVERS`, `MCP_SKIP_SERVERS` | Comma-separated allowlist / blocklist of keys from `mcp_config.json` |
| `MCP_SERVER_START_TIMEOUT`, `MCP_INIT_JITTER_MAX` | Startup tuning |

See [integrations.md](integrations.md) for the OAuth callback URLs and MCP setup.

## Firebase web config (optional)

The frontend normally reads its Firebase config from `REACT_APP_FIREBASE_*`. The backend can also serve it at `GET /api/config/firebase`:

| Variable | Description |
|---|---|
| `FIREBASE_PROJECT_ID` | Defaults to the `project_id` in the service account |
| `FIREBASE_AUTH_HOST` | Host proxied for `/__/auth/*` (default `https://<project>.firebaseapp.com`). Needed when your auth domain is your own domain. |
| `FIREBASE_API_KEY`, `FIREBASE_AUTH_DOMAIN`, `FIREBASE_STORAGE_BUCKET`, `FIREBASE_MESSAGING_SENDER_ID`, `FIREBASE_APP_ID` | Web config values |

## Server & admin

| Variable | Default | Description |
|---|---|---|
| `PORT` | `5000` (`app.py`), `7860` (`start.sh`) | Listen port |
| `GUNICORN_WORKERS`, `GUNICORN_THREADS` | `12`, `32` | Concurrency for `start.sh`. SSE streaming is I/O-bound, so threads matter most. |
| `ALLOWED_ORIGINS` | | Extra CORS origins for `/api/*`, comma-separated |
| `PUBLIC_BASE_URL` | auto on HF Spaces | Public URL of the backend, used to build webhook URLs |
| `KAUTILYA_API_KEY` | | Master API key. Authenticates as `admin` on `/api/v1/*` and is **unmetered**. Keep it secret. |
| `ADMIN_SECRET_KEY` | | Protects admin endpoints |
| `KT_FIG_DIR`, `KT_MAX_FIGS` | | Where the code interpreter saves charts, and how many per run |
| `CLAW_PUBLIC_BASE` | | Public URL used when wiring KautilyaClaw Telegram/WhatsApp webhooks |
| `DISABLE_WARMUP`, `WARMUP_INTERVAL_SEC`, `VOICE_SPACE_URL`, `WARMUP_EXTRA_URLS`, `WARMUP_LOCK_PATH` | | Keep-warm pings for sleeping Spaces |

## Tier limits

Message and API limits live in `backend/config.py`:

| Tier | In-app messages | Developer API calls |
|---|---|---|
| Guest | 2 / min, 10 / day | none |
| Free | 5 / min, 30 / day | 10 / min, 100 / day |
| Pro | 20 / min, unlimited / day | 60 / min, 10,000 / day |

Developer API calls beyond the daily cap fall through to pay-as-you-go credits (`DEVELOPER_API_PAYG_PRICE`). Use `backend/manage_user_tier.py` to promote a user to Pro by hand.

---

## Frontend variables

| Variable | When | Description |
|---|---|---|
| `REACT_APP_API_URL` | build | Backend URL. Leave empty when Flask serves the build (same origin). |
| `REACT_APP_FIREBASE_API_KEY`, `_AUTH_DOMAIN`, `_PROJECT_ID`, `_STORAGE_BUCKET`, `_MESSAGING_SENDER_ID`, `_APP_ID`, `_MEASUREMENT_ID` | build | Firebase web app config |
| `REACT_APP_FIREBASE_CONFIG` | build | Alternative: the whole config object as one JSON string |
| `REACT_APP_HF_API_TOKEN` | build | ⛔ **Don't set this in a public build.** It would ship your Hugging Face token to every visitor. Use `HF_TOKEN` with `server.js` instead. |
| `BACKEND_URL` | runtime | Where `server.js` proxies `/api/*` |
| `HF_TOKEN` | runtime | Added server-side as `Authorization` when the backend is a private HF Space |
| `PORT` | runtime | `server.js` listen port (default `8000`) |
