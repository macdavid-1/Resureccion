# Environment variables

Set these in the deployment platform's environment settings (never commit real values):

## Core

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `DATA_DIR` | yes | `./data` | Persistent storage root — must map to the durable bucket |
| `OWNER_USERNAME` | no | `owner` | Single authorized user |
| `OWNER_PASSWORD` | no | — | The login password as plain text — the simplest option: the app derives the scrypt hash at boot. Use this **or** `OWNER_PASSWORD_HASH`; if both are set, `OWNER_PASSWORD` wins |
| `OWNER_PASSWORD_HASH` | **yes**¹ | — | scrypt hash; generate with `python -m app.scripts.set_password` |
| `AUTH_SECRET` | **yes** | — | Long random string for auth session salting |
| `SESSION_TTL_HOURS` | no | `168` | Auth session lifetime |
| `COOKIE_SECURE` | no | `false` | Set `true` when served over HTTPS (custom domain behind TLS) — the session cookie then only travels over https |
| `MAX_SESSIONS` | no | `5` | Concurrent research session cap |
| `MAX_CONCURRENT_SESSIONS` | no | `1` | Research runs executing at once. Keep `1` on a 2-core box |
| `SESSION_SOFT_TIMEOUT_HOURS` | no | `8` | Soft research time budget |
| `SESSION_HARD_TIMEOUT_HOURS` | no | `12` | Hard kill switch for a run |
| `MAX_FOCUS_PIVOTS` | no | `1` | Strategic focus pivots per autonomous run (0 disables): after a full pass where deep research + niche-down + adversarial verification leave zero verified candidates, discovery re-enters on a new focus |
| `TARGET_NICHES` | no | `0` | Default number of verified niches the run must reach (0 = no target). A target stated in the brief or an owner message ("I need 10 niches", "niche target of 12") takes precedence. When verification leaves fewer verified niches than the target after Phase 8, the earlier phases re-open to rediscover more — bounded by `MAX_TARGET_REFILLS` and the session's time budget; verified candidates are never re-verified, rejected niches stay rejected |
| `MAX_TARGET_REFILLS` | no | `2` | Rediscovery rounds per run when the target is unmet (0 disables the target gate) |
| `HEARTBEAT_TIMEOUT_SECONDS` | no | `180` | Consider agent dead after this |
| `CHECKPOINT_INTERVAL_SECONDS` | no | `120` | Periodic checkpoint cadence |
| `PORT` | no | `7860` | HTTP port |
| `LOG_LEVEL` | no | `info` | Uvicorn log level |

¹ Skip `OWNER_PASSWORD_HASH` when `OWNER_PASSWORD` is set. Quote either value
in `.env` if it contains spaces or shell special characters (`$`, backticks):
`OWNER_PASSWORD='my $trong password'`.

## Automatic backups

The live database is crash-safe (WAL + `synchronous=FULL`); snapshots cover
the other half — disk/volume loss and corruption. Every interval the database
is copied with SQLite `VACUUM INTO` (consistent online copy, no downtime),
verified with `PRAGMA quick_check` before it is published, and pruned to the
newest N. See `app/backup.py`; restore steps are in `VPS.md`.

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `BACKUP_ENABLED` | no | `true` | Set `false` to disable snapshots entirely |
| `BACKUP_INTERVAL_HOURS` | no | `24` | Hours between snapshots (min 1) |
| `BACKUP_KEEP` | no | `14` | Snapshots to retain (min 1); older ones are pruned automatically |
| `BACKUP_DIR` | no | `$DATA_DIR/backups` | Where snapshots are written — point this at another mount to keep backups off the data disk |

## Research model (Stage 3 — required for research runs)

The agent reasons, orchestrates, reads screenshots, and emits JSON actions
through an OpenAI-compatible vision LLM. Default: **MiMo-V2.6-Flash on
DeepInfra** (thinking/reasoning model, native vision, 1M context).

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `MODEL_API_KEY` | **yes** (for research) | — | DeepInfra API token (or any OpenAI-compatible key) |
| `MODEL_BASE_URL` | no | `https://api.deepinfra.com/v1/openai` | OpenAI-compatible endpoint |
| `MODEL_NAME` | no | `XiaomiMiMo/MiMo-V2.6-Flash` | Model id at the endpoint |
| `MODEL_MAX_TOKENS` | no | `16384` | Max completion tokens per call. A reasoning model's thinking tokens are billed against this, so a thinking run at high effort needs headroom or the answer gets truncated |
| `MODEL_THINKING` | no | `true` | Ask the reasoning model to think before answering |
| `MODEL_REASONING_EFFORT` | no | `high` | `low` / `medium` / `high`. Any other value is a loud boot error. Providers ignore this on non-reasoning models |
| `MODEL_TEMPERATURE` | no | `0.4` | Sampling temperature |
| `MODEL_TIMEOUT_SECONDS` | no | `180` | HTTP timeout per model call |
| `MODEL_VISION_ENABLED` | no | `true` | Attach latest browser screenshot to each iteration |
| `MODEL_VISION_MAX_BYTES` | no | `400000` | Screenshot size guard for vision input |
| `MODEL_STREAM` | no | `true` | Stream the model response so the owner watches the chain of thought grow live (session → *Chain of thought*). Purely an enhancement: any endpoint that rejects or ignores `stream` falls back to a plain request automatically, and `false` forces that plain request |
| `REPORT_MAX_TOKENS` | no | `16000` | Completion budget for the report-writing call (min 2000). The report is markdown, not JSON, so it gets its own allowance |
| `REPORT_CONTEXT_CHARS` | no | `1200000` | Safety ceiling on the research dossier handed to the report writer — every record arrives whole (nothing is trimmed), and only a dossier larger than this is sampled, with the omission recorded for the model. `0` = no ceiling |
| `CHAT_TIMEOUT_SECONDS` | no | `240` | How long one answer about a delivered report may take before it is stopped and reported as a timeout (the question stays saved, so it can be asked again) |
| `CHAT_MAX_TOKENS` | no | `4000` | Completion budget for one answer in the report conversation |
| `SPEECH_TIMEOUT_SECONDS` | no | `180` | Timeout for one text-to-speech chunk call when an analyst reply is turned into audio (Listen / Download transcript, DeepInfra `XiaomiMiMo/MiMo-V2.5-tts-voicedesign`) |
| `MINI_SESSION_TIMEOUT_SECONDS` | no | `3600` | Wall-clock budget for one mini session (focused live work started from a conversation). It is the only stop besides the owner's cancel — there is no cap on how many mini sessions a conversation may run |
| `MINI_SESSION_MAX_TOKENS` | no | `4000` | Completion budget for one step of a mini session |
| `CHAT_REASONING_EFFORT` | no | `low` | Reasoning effort for answers in a report conversation (overrides `MODEL_REASONING_EFFORT` for those calls only) |
| `MINI_SESSION_REASONING_EFFORT` | no | `medium` | Reasoning effort for mini-session steps (live, tool-using work) |

The model sees the live browser viewport on every iteration (vision ground
truth) plus structured, redacted evidence digests — it never receives raw
HTML, cookies, or credentials.

Chain-of-thought text is written in exactly one place: the session's
`thoughts` rows, visible only to the signed-in owner in the app. It never
enters events, evidence, recordings, exports or reports.

The **report writer** (`app/report_writer.py`) receives those reasoning
excerpts as interpretation context only — the prompt states they are not
evidence, they are never quoted, and any figure that appears only in reasoning
or research notes is removed from the report by the same grounding pass that
removes invented figures.

## Container runtime (Docker / docker-compose)

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `SWAP_ENABLED` | no | `true` | Create + enable a swap file inside the container at boot (needs `--cap-add SYS_ADMIN`; skipped with a warning otherwise) |
| `SWAP_SIZE_MB` | no | `2048` | Swap file size in MB, created at `/swapfile` in the container's writable layer |

See `docker-compose.yml` for the full 2-core / 5 GB sizing (memory/CPU caps,
local-only port, in-container swap), `scripts/host_sleep.sh` /
`scripts/host_awake.sh` for the one-command sleep/awake lifecycle, and
`deploy/nginx-resureccion.conf` for the reverse-proxy block behind
`resurreccion.omnivex-academy.xyz`.

## Research integrity thresholds (Stage 4)

Every threshold is a deliberate quality gate; each documents its rationale in
`app/thresholds.py`. They can only be RAISED via env — the integrity layer
never silently lowers them. If evidence is thin, the correct outcome is
rejection or downgrade, never a lowered bar.

| Variable | Default | Purpose |
|---|---|---|
| `THRESH_MIN_COMPETITORS` | `6` | Distinct competitor ASINs required before the landscape may be judged |
| `THRESH_MIN_REVIEWS` | `8` | Reviews required before a complaint pattern counts as market-wide |
| `THRESH_MIN_REVIEW_PRODUCTS` | `3` | Distinct products reviews must span |
| `THRESH_MIN_SOURCES` | `2` | Independent sources a claim needs before supporting an opportunity |
| `THRESH_MIN_OBSERVATIONS` | `15` | Session-level floor of raw page contact |
| `THRESH_MIN_VERIFICATION_COVERAGE` | `1.0` | Fraction of opportunities requiring a verification record (1.0 = none unverified) |
| `THRESH_MIN_SUPPORTED_RATIO` | `0.6` | Min share of important claims that must cite evidence ids |
| `THRESH_MAX_INFERENCE_RATIO` | `0.5` | Max share of claims that may be pure model inference |
| `THRESH_MIN_SATURATION_SAMPLE` | `4` | Competitors with observable data before a saturation judgment is allowed |
| `THRESH_MIN_CANDIDATE_EVIDENCE` | `4` | Per-candidate evidence floor: distinct evidence records an individual candidate needs before advancing (session totals don't count) |

The integrity pipeline (after Phase 8, before synthesis) runs 12 named
candidate filters, the verification engine, KDP risk screening, the 7 session
quality gates, and adversarial report validation. Every outcome is persisted
to `integrity_assessments` and visible via `GET /api/sessions/{id}/integrity`
— the audit trail of WHY each candidate survived or died. A failing final
report is delivered `PROVISIONAL` with the failures listed in the report
itself, never silently.

## Deep discovery (Stage 5)

Deterministic, model-free layers that run alongside the 9-phase methodology.
They only ORDER and ALLOCATE work (and gather measured inputs): none of them
can override a filter, a quality gate, a KDP risk screen or the verification
engine.

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `CENSUS_ENABLED` | no | `true` | Walk the bestseller/new-release charts and the browse-node tree BEFORE Phase 1, so discovery reasons over a measured map instead of the model's imagination |
| `CENSUS_MAX_CATEGORIES` | no | `12` | Browse nodes visited per marketplace (0 disables the census) |
| `CENSUS_ITEMS_PER_CATEGORY` | no | `20` | Items (rank/price/rating/reviews) captured per node |
| `CENSUS_MAX_MARKETPLACES` | no | `1` | Marketplaces censused — keep `1` on a 2-core box |
| `CENSUS_TIME_BUDGET_SECONDS` | no | `600` | Wall-clock cap for the whole census walk |
| `ADJACENCY_ENABLED` | no | `true` | After competition/demand phases, walk outward from every strong candidate and promote high-headroom neighbours mid-run |
| `ADJACENCY_MAX_NEW` | no | `6` | Neighbours promotable to candidates per adjacency round |
| `ADJACENCY_MIN_WHITESPACE` | no | `0.55` | Measured headroom a neighbour must clear before it becomes a candidate |
| `MEMORY_ENABLED` | no | `true` | Cross-session market memory: verified niches, measured keyword result counts, competitors, near-misses and census stats shared between runs |
| `MEMORY_FRESH_DAYS` | no | `7` | Reuse measurements younger than this as fact; older ones are carried as stale hints the model must cheaply re-verify |
| `MEMORY_MAX_DIGEST` | no | `40` | Memory rows handed to a single run |
| `DIVE_ENABLED` | no | `true` | Finalist deep dive: once the report's candidates are chosen, measure their backend keywords and map both store category trees before the report is written |
| `DIVE_MAX_CANDIDATES` | no | `12` | Report candidates that get the deep dive — default covers synthesis' maximum so every niche the report shows carries its measured keywords and category maps |
| `DIVE_MAX_KEYWORDS` | no | `20` | Backend keywords **accepted** per candidate: phrases are screened (generic roots, noise and drift removed), then verified one by one with a real Books-department search, and refused if they print too much competition — the walk continues until this many pass |
| `DIVE_MAX_COMPETITION` | no | `1000` | Competition ceiling: a measured phrase printing more Amazon results than this is rejected with its real total recorded in the evidence. `0` disables the ceiling |
| `DIVE_MAX_CATEGORIES` | no | `10` | Categories mapped **per store** — the Kindle Store and the Books store are counted separately |
| `DIVE_PRODUCTS_PER_STORE` | no | `6` | Top competitor product pages opened per store to read their real category breadcrumbs |
| `DIVE_AUTOCOMPLETE_QUERIES` | no | `24` | Suggestion queries used to mine candidate keyword phrases (one page load, then same-origin fetches) |
| `DIVE_TIME_BUDGET_SECONDS` | no | `300` | Wall-clock cap per candidate; unmeasured keywords are reported as “not searched”, never as a number |
| `RESEARCH_MIN_HOURS` | no | `3` | Minimum wall-clock research duration. While a session is under it, every phase owes a raised new-evidence floor before it may close, so spare hours become deeper research instead of a 1–2 hour finish. `0` disables depth-raising entirely |
| `DEPTH_EVIDENCE_MULTIPLIER` | no | `2` | How many times its declared new-evidence floor a phase owes while under `RESEARCH_MIN_HOURS` (Phase 1's `8` asks for `16` new records, and the model sees the raised number in its exit gate) |
| `MODEL_CALLS_prompt` / `MODEL_CALLS_keywords` / `MODEL_CALLS_auto` | no | `0` (no ceiling) | An optional per-session model-call ceiling for a mode. Unset means no ceiling at all: the model is never told it has run out of moves, and `SESSION_HARD_TIMEOUT_HOURS` is the only time stop |
| `MODE_ITERATIONS_prompt` / `_keywords` / `_auto` | no | `0` (no cap) | Nine colon-separated integers in phase order (`12:16:24:24:16:12:12:20:12` for example) imposing a per-phase iteration cap for that mode. Unset means a phase runs until its output contract is met |

External (non-Amazon) research actions — `forum_search`, `google_suggest`,
`goodreads_check` — are not env-configurable: the allow-listed hosts live in
`app/actions.py` (Reddit, Goodreads, Google suggestions) and the phases that
may fire them are fixed in `app/methodology.py`. In Phase 1 they are gated to
autonomous runs, from the second iteration onward, and only once Amazon-side
evidence exists.

## Intelligence upgrade (Stage 6)

AI-directed discovery, dated historical intelligence, evidence auditing, the
independent critic, eight-dimension scoring, adaptive investigation and the
persistent watchlist. All of it is additive: it feeds the model measured
context and records what it decided, and it can never override a filter, a
quality gate or the verification engine.

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `DISCOVERY_AI_ENABLED` | no | `true` | AI-directed mapping of Best Sellers and its BSR category charts into subcategories and deeper levels, with the model choosing the next node from the real frontier. Exploring New Releases is the model's own live investigation in Phase 1, not a backend walk |
| `DISCOVERY_MIN_CATEGORIES` | no | `20` | Categories that must actually be measured before the walk may finish (a floor, not a target) |
| `DISCOVERY_MAX_CATEGORIES` | no | `0` | Optional ceiling on measured categories. `0` = no maximum: the walk ends when the frontier or the time budget does |
| `DISCOVERY_MAX_DEPTH` | no | `4` | Subcategory depth the walk may reach (1 = the chart pages only) |
| `DISCOVERY_ITEMS_PER_CATEGORY` | no | `20` | Chart items captured per node (rank, price, rating, reviews) |
| `DISCOVERY_MAX_MARKETPLACES` | no | `1` | Marketplaces explored — keep `1` on a 2-core box |
| `DISCOVERY_TIME_BUDGET_SECONDS` | no | `1800` | Wall-clock cap for the whole exploration |
| `DISCOVERY_MAX_AI_PROMPTS` | no | `10` | Model calls that direct the walk (`0` = deterministic breadth-first only) |
| `EVIDENCE_PROMPT_BUDGET_CHARS` | no | `60000` | Character budget for the repeated EVIDENCE SO FAR prompt section. Newest records stay full while they fit; older or bulky records keep their id and measured summary. The model can call `read_evidence` for one full record. `0` = uncapped (old behaviour) |
| `EVIDENCE_AUDIT_ENABLED` | no | `true` | Audit every claim's cited evidence for relevance, marketplace and claim accuracy before verification reads it; wrong links are removed and the claim drops to unsupported |
| `CRITIC_ENABLED` | no | `true` | Independent critic that challenges the evidence, proposes alternative explanations and tries to disprove promising opportunities. It never browses: its assignments are executed by the researcher's audited action executor |
| `CRITIC_MODEL_NAME` | no | `deepseek-ai/DeepSeek-V4-Flash` | Model family for the critic, deliberately different from the research model. Set it to the provider's exact id |
| `CRITIC_REASONING_EFFORT` | no | `medium` | `low` / `medium` / `high` for the critic's calls |
| `CRITIC_MAX_TOKENS` | no | `3000` | Completion budget for one critic review |
| `CRITIC_ASSIGNMENT_LIMIT` | no | `0` (no ceiling) | Optional budget on the browser assignments the critic may issue per review. `0` lets the critic decide how many checks it needs (each is executed once, through the normal executor, and only for verbs the researcher may run) |
| `SCORING_ENABLED` | no | `true` | Eight-dimension scoring (demand, competition, reader dissatisfaction, improvement, keywords, commercial, risk, research confidence) with measured/estimate/inferred labels |
| `INVESTIGATION_CAPACITY` | no | `6` | Extra research slots allocated per plan to the strongest candidates that still have unresolved questions |
| `INVESTIGATION_MAX_TARGETS` | no | `8` | Candidates the investigation plan ranks per pass |
| `HISTORY_ENABLED` | no | `true` | Dated observations of competitor BSR/reviews/prices, keyword totals and category barriers, one row per subject/metric/day/source (no duplicates, estimates in their own series) |
| `HISTORY_COMPARE_DAYS` | no | `120` | Window used when comparing the latest movement against the previous observation |
| `WATCHLIST_ENABLED` | no | `true` | Persistent watchlist for promising-but-unproven niches, revisited across runs and promoted or discarded on dated evidence |
| `WATCHLIST_REVISIT_DAYS` | no | `14` | When a watching entry becomes due for another review |
| `WATCHLIST_MAX_DIGEST` | no | `12` | Watchlist rows handed to the model in a prompt |
| `OPEN_RESEARCH_ENABLED` | no | `true` | The documented verbs and the per-phase action lists are a **baseline, not a ceiling**: the model may name any research operation it needs (`{"action": "research", "purpose": "…", "args": {"url": …}}`, or any verb carrying a url/query) and the executor will read the public page or run the open-web search. Read-only, URL-policy checked, and its output lands in the same evidence table |
| `OPEN_RESEARCH_MAX_CHARS` | no | `12000` | Readable text captured from an open page (headings, links, tables and numbers are captured alongside) |
| `MAX_ACTIONS_PER_REPLY` | no | `0` (no ceiling) | Optional per-iteration action ceiling. `0` lets the researcher take as many moves in one reply as the work needs; anything outside the phase's usual list must carry a `purpose` to run at all |

## Amazon Ads Manager (fourth mode)

Mode `ads` takes a book ASIN plus a minimum number of independently verified
keywords. It runs the same nine-stage pipeline, keeps its own durable ledger
(book profile, keyword rows, advertising targets, enforcement state) and adds
five action verbs (`ads_profile_book`, `ads_verify_keyword`, `ads_keywords`,
`ads_target`, `ads_exhausted`) to every phase's baseline. The AI may still
invent any other action that contributes to the research.

| Variable | Required | Default | Meaning |
|---|---|---|---|
| `ADS_DEFAULT_MIN_KEYWORDS` | no | `25` | Keyword minimum used only when the dashboard sends none. The owner's own value always wins |
| `ADS_MAX_SEARCHES_PER_KEYWORD` | no | `3` | Safe browser-operation limit: search pages one keyword verification may open before the executor asks for another source. `0` = no limit (an explicit owner choice) |
| `ADS_MAX_KEYWORDS_PER_REPLY` | no | `0` (no ceiling) | Optional cap on keyword records accepted from one reply. `0` lets a reply carry the whole verified batch |
| `MODE_ITERATIONS_ads` | no | profile shape | Optional nine-integer per-phase shape for the ads mode, same syntax as the other modes (`22:16:30:24:26:16:16:24:12`) |

No setting changes the verification standard: a keyword still needs captured
evidence, a relevance judgement, a buyer-intent judgement and a computed
score to be qualified, and the minimum is never met by inventing search
volume.

## Browser infrastructure (Stage 2)

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `BROWSER_ENGINE` | no | `camoufox` | Research browser engine. Resurrección runs **Camoufox only** (anti-detect Firefox: fingerprint spoofing at the C++ layer — canvas/audio/fonts/WebGL/UA coherent, no headless tells, cross-origin CAPTCHA iframes clickable). Any other value — including the retired `chromium` — is a hard boot error, never a silent fallback |
| `CAMOUFOX_HUMANIZE` | no | `false` | Camoufox: humanized cursor movement on interactive pages (owner taps by hand, so usually off) |
| `CAMOUFOX_GEOIP` | no | `false` | Camoufox: derive timezone/locale/geo from the egress IP so the spoof matches the exit network (downloads a GeoIP DB at first launch; needs the `geoip` extra, included in the Dockerfile) |
| `BROWSER_ACTION_PACE` | no | `natural` | Cadence of the model's OWN browser actions (navigate / click / type / press / scroll): `natural` moves the pointer to the element in jittered steps, presses with a pause, types per character, scrolls in steps and lets every navigation settle. `off` (or `fast`) removes every pause — for tests and for an owner who wants raw speed. Amazon fingerprints input cadence as much as the UA, so `off` is a real tell |
| `BROWSER_HEADLESS` | no | `true` | Run the browser headless |
| `BROWSER_LOCALE` | no | `en-US` | Locale the browser presents when `CAMOUFOX_GEOIP` is off. Amazon uses language/clock hints alongside the IP when choosing its storefront, so this keeps the run on the US store even from another country's egress |
| `BROWSER_TIMEZONE` | no | `America/New_York` | Timezone the browser presents when `CAMOUFOX_GEOIP` is off (New York by default) |
| `AMAZON_LOCATION_PIN` | no | `true` | Pin Amazon's delivery location once per browser launch through Amazon's own “Deliver to” dialog, using the researched marketplace's currency. Without it a foreign egress shows NGN prices and “Deliver to Nigeria” on amazon.com |
| `AMAZON_DELIVERY_ZIP` | no | `10001` | Delivery zip used by the pin (10001 = Manhattan, New York). The header must confirm it; a pin that cannot be confirmed is reported in the browser status, never assumed |
| `AMAZON_DELIVERY_MARKET` | no | `us` | Marketplace code the delivery zip belongs to. Multi-marketplace runs keep the once-per-launch pin for this store instead of spending it on whichever store opens first (a US zip is meaningless on amazon.co.uk) |
| `BROWSER_CHANNEL` | no | `chromium` | Playwright channel (chromium engine only); bundled chromium supports extensions headless |
| `BROWSER_NO_SANDBOX` | no | auto | Chromium engine: launch with `--no-sandbox`. Auto-detected: on when running as root or inside a container (HF Spaces/Docker), off locally. Set explicitly to `true`/`false` to override. |
| `BROWSER_EXTRA_ARGS` | no | — | Chromium engine: space/comma-separated extra launch args (deploy-specific tuning) |
| `BROWSER_PROXY` | no | — | Outbound proxy for the research browser: `user:pass@host:port`, or `socks5://user:pass@host:port` for a SOCKS5 exit (your Cloudflare WARP bridge on your own VPS — the supported shape). The scheme is preserved. Strongly recommended on cloud hosts: reCAPTCHA/Amazon silently refuse CAPTCHA challenges from datacenter IPs (including HF Spaces). Validated functionally at launch (real handshake with credentials); a broken proxy is never wired into the browser |
| `RELAY_ENABLED` | no | `false` | Start the owner-device egress relay at boot (Settings → Device Relay can also toggle it at runtime) |
| `RELAY_MODE` | no | `phone_first` | Egress order when the device is offline: `phone_first` (device → proxy → direct), `phone_only` (device only), `direct_only` (never use the device) |
| `RELAY_ALLOW_DIRECT` | no | `true` | When `false`, direct server egress is never used — browser traffic is strictly device-or-proxy only |
| `RELAY_TOKEN` | no | — | Explicit relay bearer token; when unset a strong token is generated once and stored under `DATA_DIR/relay_token` (owner-only permissions, never committed) |
| `BROWSER_IDLE_SHUTDOWN_SECONDS` | no | `300` | Auto-stop the browser after idle to free the 2 cores |
| `BROWSER_KEEPALIVE_SECONDS` | no | `45` | Cadence for the invisible same-origin request sent while the model is thinking, so the egress path is not reaped mid-call. Firefox reaps idle connections after ~115s and Cloudflare fronts after ~400s; 45s sits well inside both. It is real traffic through the real proxy — deliberately **not** cursor motion or scrolling, which produce no network traffic and cannot hold a connection open. `0` disables. A non-integer is a loud boot error, never a silent fallback. |
| `BROWSER_DEFAULT_TIMEOUT_SECONDS` | no | `45` | Playwright default action timeout |
| `BROWSER_NAV_TIMEOUT_SECONDS` | no | `60` | Navigation timeout |
| `BROWSER_MAX_OPEN_PAGES` | no | `4` | Page pool cap (2-core budget) |
| `BROWSER_CONTENT_PROCESSORS` | no | `2` | Firefox content processes (`dom.ipc.processCount`) — the main lever for fitting the engine to the host. Each costs a few hundred MB of RAM: keep `2` on a small box, `3`–`4` on a 4-core/8 GB VPS. Clamped to 1–8 so a typo can never starve or overcommit the browser; a non-integer is a loud boot error. The pm2 profile and deploy script set `2` (2 vCPU / 4 GB box) |
| `BROWSER_USER_AGENT` | no | — | Optional explicit UA override |
| `BROWSER_LOCALE` | no | `en-US` | Browser locale |
| `BROWSER_TIMEZONE` | no | `America/New_York` | Browser timezone |
| `KDSPY_FIREFOX_PATH` | no | `$DATA_DIR/extensions/kdspy-firefox` | Extracted KDSpy Firefox add-on lives here (installed via Settings — one-tap from Mozilla Add-ons or manual XPI upload; loaded natively by the camoufox engine) |
| `KDSPY_AMO_URL` | no | The verified KDSpy v5.13.56 download on addons.mozilla.org | One-tap Firefox add-on install source. Must be an `https://addons.mozilla.org/…​.xpi` URL (enforced in code); a version bump is just a new URL here |
| `KDSPY_MIN_VERSION` | no | — | Optional minimum version enforcement |
| `BOOK_SCOUT_BUNDLED_XPI` | no | `vendor/scrivy-book-scout.xpi` | The AMO-signed package shipped in the repo. Installed automatically on first boot and by Settings → Install add-on, so no account or download is needed (works offline) |
| `BOOK_SCOUT_FIREFOX_PATH` | no | `$DATA_DIR/extensions/scrivy-book-scout` | Where the Scrivy Book Scout add-on is extracted (BSR on Amazon search results), loaded natively beside KDSpy |
| `BOOK_SCOUT_AMO_URL` | no | Scrivy Book Scout 0.1.x on addons.mozilla.org | One-tap install source. Must be an `https://addons.mozilla.org/…​.xpi` URL (enforced in code) |
| `BOOK_SCOUT_EXPECTED_MIN_VERSION` | no | `0.1.0` | Refuse a package below this version (the add-on's DOM contract is what the capture reads) |
| `SUGGESTION_EXPANDER_BUNDLED_XPI` | no | `vendor/amz-suggestion-expander.xpi` | Bundled AMZ Suggestion Expander (official Chrome extension ID `cpeaihkccbeemkfefcapijechkbfjlhb`, v2.1.55, unpacked and patched for Firefox). Hardcoded because it needs no login/account. Installed automatically on boot and loaded by both the incognito research browser and the persistent profile |
| `SUGGESTION_EXPANDER_FIREFOX_PATH` | no | `$DATA_DIR/extensions/amz-suggestion-expander` | Where the extracted AMZ Suggestion Expander add-on lives |
| `SUGGESTION_EXPANDER_EXPECTED_MIN_VERSION` | no | `2.1.55` | Refuse a package below this version |
| `AUTOCOMPLETE_MAX_QUERIES` | no | `24` | Maximum phrases in one queued `autocomplete {queries:[...]}` call |
| `AUTOCOMPLETE_SUGGESTION_TIMEOUT_SECONDS` | no | `25` | How long each typed phrase waits for Amazon's native suggestions and the AMZ Suggestion Expander's expanded columns (Keywords Before / After / Between) to load and stabilise before the screenshot |
| `BROWSER_TYPE_DELAY_MIN_MS` | no | `55` | Minimum per-character typing delay in the real Amazon search box (natural pace) |
| `BROWSER_TYPE_DELAY_MAX_MS` | no | `140` | Maximum per-character typing delay in the real Amazon search box |
| `BROWSER_LOGIN_WINDOW_SECONDS` | no | `900` | Interactive browser session TTL (Amazon sign-in / KDSpy setup from the phone). Hard-capped at 2700s |
| `BROWSER_LOGIN_SECRET` | recommended | — | Shared secret required to open a manual login window (defense in depth on top of owner auth) |

**KDSpy Pro:** the engine loads the **KDSpy Firefox add-on** natively —
one tap in Settings installs it straight from Mozilla Add-ons (or upload the
XPI manually; `.xpi` or `.zip` both accepted), and the browser then opens for
the kdspy.com sign-in so the owner's subscription applies to the persistent
profile. Every research run gets the KDSpy panel without leaving the
anti-detect engine.

**KDSpy data is an estimate, never a verdict.** Figures rendered by the
extension (sales, keyword and competition scores) are third-party estimates:
they are labelled as such in the report, they never satisfy an evidence-
coverage or corroboration requirement, a claim resting only on them counts as
unsupported, and the deterministic demand filter ignores them. Deeper
research has to confirm the same fact on a real page capture before it
carries any weight — that is what `ESTIMATE_KINDS` in `app/claims.py`
enforces.
**Egress with cloudflare-warp (your own VPS as the exit — the supported
shape):** WARP needs root + a TUN device, so it cannot run inside an HF Space
container — run it on the VPS and point `BROWSER_PROXY` at it. Two supported
shapes:

1. `cloudflare-warp` on the VPS in proxy mode (`warp-cli mode proxy`, local
   SOCKS5 on :40000) behind an authenticated SOCKS5 front (3proxy from
   `scripts/vps_proxy_setup.sh`), or a small `wgcf`/`wireguard-go` userspace
   tunnel + SOCKS5 listener. Then set `BROWSER_PROXY=socks5://user:pass@vps:port`.
2. Plain CONNECT proxy on the VPS without WARP (the default
   `scripts/vps_proxy_setup.sh` path) — `BROWSER_PROXY=user:pass@vps:port`.

The launch gate now checks the proxy FUNCTIONALLY (a real CONNECT/SOCKS5
handshake, credentials included) — a proxy whose credentials are wrong or
whose egress is dead is never wired into the browser; the app demotes to
direct egress (or refuses to launch with `RELAY_ALLOW_DIRECT=false`) and
says exactly why in Settings → Browser egress.

What WARP does and does not buy: it hides the HF Space IP and gives you a
Cloudflare egress, and Cloudflare will not reject its own network —
WARP → Cloudflare-fronted sites is fine. But a WARP exit is still a
Cloudflare datacenter IP: it does not carry residential trust with Amazon
(not Cloudflare-fronted). Camoufox covers the fingerprint side; WARP covers
the IP-hiding side.

Both the browser binary and its dependencies are installed by the provided
`Dockerfile` — it is the reference deployment for Hugging Face Spaces (see
the Deployment section in `README.md`). Camoufox is fetched at image build
time (`camoufox fetch`, run as the runtime user).

## Amazon / KDSpy authentication model

- The owner opens a **one-shot login window** (owner session + `X-Login-Secret`
  header required). The persistent Camoufox profile
  (`$DATA_DIR/browser_profiles/kdspy`) keeps cookies/localStorage for sign-in
  and review mining (`read_reviews`).
- All other research runs in a separate **incognito** Camoufox manager
  (`app.state.research_browser`): every launch uses a fresh disposable profile
  directory (`incognito-<random>`) that is deleted on teardown, so research
  leaves no cookies, history or signed-in state behind. Only the `read_reviews`
  action uses the persistent profile.
- Inside an Amazon marketplace the runner moves only by clicking, typing,
  scrolling and using Amazon's real search box. Same-marketplace direct URLs
  are refused; direct URLs remain allowed only to enter a market home once,
  switch to a different marketplace domain, or open a non-Amazon external page.
- Raw Amazon cookies may alternatively be imported once via
  `POST /api/browser/auth/amazon/cookies` (Amazon domains only).
- Credentials/cookies are NEVER stored in the DB, logs, reports, or exports —
  only statuses (authenticated / login_required / captcha_required /
  otp_required / signed_out / error) and diagnostics.
