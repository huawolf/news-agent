# News Agent - Integrations and Status

> Part of the [system architecture](system-architecture.md). Section numbers are preserved for code cross-references.

## 12. External Integrations and Technology Decisions

### 12.1 External boundaries

- **manai-pic** issues and verifies user JWTs through `/api/v1/user/me`. It is an external identity provider used by a master and by a slaver only when `server_url` is set; a standalone slaver does not depend on it. It is not part of this repository.
- **BrowserWorker** is the local browser daemon used for Feed-page collection and the external yield crawl. Its default port is 12321; `BrowserWorker_PORT` and `BrowserWorker_LOCK_FILE` override it. RSS, RSSHub-backed signals, Hacker News, Google News, and GitHub Trending do not use the browser.
- **Yield crawl:** the external `crawl-yields` manai-worker skill opens one dedicated BrowserWorker tab, calls DefiLlama's same-origin `GET /api/public/yields/earn`, and uploads through `upsert_yield_pools`. Yield observations never enter the signal table, scoring, deduplication, sector assignment, or delivery.
- **manai-worker employees, skills, and launchpad** are not in this repository. Future integrations should call this project's local APIs or MCP tools from that repository.
- **Caddy** is an example deployment file, not a managed component. This repository does not assert production route state.

### 12.2 Technology decisions

| Decision | Choice | Rationale |
|---|---|---|
| ORM and migrations | SQLAlchemy 2.0 and Alembic | One model set for two backends; declarative migration history. |
| Database ownership | Separate configured DSN and schema | Master needs PostgreSQL; slaver defaults to SQLite. Membership lookup uses a separate DSN. |
| Dedup shape | URL plus application-level BM25 | Runs before scoring on both local collection and master reporting. |
| Dedup adjudication | Fully automatic, no review queue | URL or high-threshold BM25 decides; records go to `dedup_duplicate` and logs. |
| Event-level dedup and quality gate | OpenRouter Decisions API with `typesafe/jev-1.16` | Runs before scoring, compares the current batch with the latest 100 high-score titles, and removes duplicates plus aggregate, empty, or non-actionable items. |
| AI outage policy | Shared retry controller with Lark alerts | Decision and scoring failures wait 60 seconds, alert every three failures, and pause processing after nine consecutive failures. Grok future-signal calls use the same thresholds with an independent counter and pause marker. |
| Asset representation | LLM strings, no asset table | Avoids master-data maintenance; the cost is strict spelling rules and normalization. |
| Direction | One enum per signal | Enough for grouping and filtering without a full structured signal schema. |
| Asset spelling | Uppercase English plus deterministic normalization and non-ASCII discard | `assets` is a matching key; multiple spellings would split one entity. |
| Asset language | Always English, independent of output language | Master and slaver must match assets across locales; sectors are copied verbatim for the same reason. |
| Sector assignment | LLM returns exact enabled names; keywords are hints | Enables controlled portal groups; unknown names are filtered before storage. |
| Future sector assignment | Per-asset `future_signals.assets[].sectors` config intersected with enabled names | Future signals are generated without ordinary scoring, so their configured sectors replace the scorer's assignment. |
| Sector seed | Bundled `sectors.seed.json` | First startup is deterministic and reproducible; upgrades only add missing keys. |
| Energy | Recorded but not enforced | The ledger can be enabled later without a schema change. |
| Chinese tokenization | `jieba` exact mode, hard dependency | Handles mixed text; storage-time tokenization keeps queries reproducible. |
| BM25 | Application implementation shared by both modes | Avoids incompatible `ts_rank_cd` and FTS5 scores and extra database extensions. |
| Title weighting | Separate title and content search columns | Title relevance is higher; default weight is 3.0. |
| Fetch cadence | Existing APScheduler; regular fetch every 60 minutes and GitHub Trending daily at 00:00 UTC | Independent triggers keep the repository cache alive when the regular fetch is paused. |
| GitHub Trending | Master-only daily cache job | `schedule.github_trending.enabled` exclusively controls the pipeline. It uses `github_score_batch.md`, reuses adapter and bilingual scoring infrastructure, and remains outside the signal table. |
| Future-signal mining | Local daily xAI Responses API job, default 06:00 | Uses `grok-4.3` with web search, accepts plausible evidence-based paths to roughly a 2% move, writes normal `signal` rows directly, skips ordinary LLM scoring, and uses `event_at` only for the Future Events view. |
| Futu watchlist news | Master-only APScheduler batch, one asset per minute | Snapshots the stock watchlist union, fetches Top 20 with an anonymous Futu session, filters old items with process-memory watermarks, and sends fresh entries through the standard collection pipeline for deterministic dedup, the decision gate, bilingual scoring, persistence and delivery. |
| Price-triggered event research | One Binance combined `bookTicker` WebSocket, exact-mapped Futu first when available, then xAI `grok-4.3` with web search | Covers active Binance US-equity perpetuals plus BTC/ETH, uses best bid/ask midpoints without REST fallback, triggers above a 2% rolling one-hour move, applies an in-memory 2% incremental re-trigger gate during a one-hour cooldown, and stores only score-81-plus directional events through the normal signal path. |
| Push cadence | One delivery queue drained by one worker | Every target is sent one after another; a slow webhook never overlaps another message. |
| Per-user schedule | One per-minute scan instead of one cron job per user | Users sit on different timezones; a scan is simpler than a scheduler entry per person. |
| Push history | `signal_push` and `github_push` keyed by `target_id` | Two channels must not suppress each other's signals. |
| User defaults | The public schedule and limits are copied once, not linked | A user may diverge from the shared setup without a flag to maintain. |
| User webhook | Stored as given, no encryption | It is the user's own secret and the user manages it. |
| Pull/report timing | Same fetch cycle: pull, collect, report | Prevents reporting signals already in the master pool. |
| Incremental pull | `sync_state.last_pulled_at` plus 24-hour cap | Avoids missing late-collected items and avoids scanning the whole pool after long offline periods. |
| Cursor advance | Only after all pages succeed | A partial failure retries the same segment without leaving a hole. |
| Source catalogue | Overlap detection only | Avoids duplicate collection and duplicate signals. |
| GitHub | Master collects and caches; slaver pulls | Avoids every slaver fetching GitHub independently. |
| Sync auth | JWT separate from anonymous portal | The time window is a subset of the full pool; anonymous access would allow bulk scraping and break energy accounting. |
| Report transport | MCP Streamable HTTP in the existing FastAPI app | Machine-to-machine schema and capability discovery with standard Bearer auth. |
| MCP session | Long-lived client context across fetch cycles | Avoids paying handshake cost per batch. |
| MCP mount | `/api` mount with `/mcp` sub-path; session manager in parent lifespan | Avoids 307 redirects and the missing-lifespan failure. |
| MCP auth | ASGI wrapper, handshake validation, no SDK OAuth verifier | A user API key or verified manai-pic JWT identifies the caller; invalid credentials return HTTP 401. |
| MCP body limits | 4 MiB SDK limit; 8 KB per-content truncation on slaver | Item count alone is not enough; transport exceptions cannot be classified as business rejections. |
| Report field policy | Read-only whitelist; unknown fields ignored | One dirty item cannot fail the entire batch; server-derived fields cannot be forged. |
| Visibility | `score >= 60` visible; lower and flagged rows hidden | One table, one lifecycle, partial indexes keep public queries fast. |
| Reporter name | Stable random `display_name`, editable | Never exposes email or phone; no extra source-tracking state. |
| High-score rate | `score >= 60 AND final_score > 80` over all scored rows; recent 10 require a full sample | Matches reader perception and prevents low-quality submissions from inflating a rate. |
| Reporter history | Complete public history, outside the seven-day window | Reputation should not be truncated; hidden rows remain excluded. |
| Daily quota | 100 scored candidates per reporter per quota day | URL duplicates, decision-gate duplicates and low-quality inputs consume no scoring slots. The quota bounds downstream scoring volume. |
| Per-item fault tolerance | One invalid item enters `rejected`; the rest persist | A dirty item must not discard 200 valid signals. |
| Disconnect policy | No pending report queue; abandon gaps older than 24 hours | Simple operation; the cost is that offline-only signals do not reach the shared pool. |
| RSS fetching | ETag and Last-Modified conditional requests | Pure bandwidth and parsing savings; fingerprints persist in `fetch_source`. |
| 304 handling | Skip the source and store no XML | The body is unchanged and parsed items already exist. |
| Conditional-request coverage | Both aiohttp and Nitter requests paths | One path alone would leave the other permanently uncached. |
| Dedup audit fields | Separate `match_level` and `decided_by` | Combining them loses which stage made the decision. |
| Gateway prefix | `/news` stripped by Caddy `handle_path` | One codebase serves both master and local slaver; one rule removes the service. |
| Frontend paths | Relative only | Absolute paths can hit the parent site's SPA fallback and return HTML instead of JSON. |
| Seed timing | Startup after Alembic, before fetch | Schema belongs to Alembic; defaults belong to seed. |
| Seed upgrades | Add missing, never overwrite or delete | Backoffice edits survive upgrades; user-added sources survive. |
| Seed scope | Both modes import the full source set | A local-only slaver still gets a complete catalogue; overlap filtering prevents most duplicate work. |
| Seed failure | Startup fails | Empty sectors or sources produce a deceptively healthy but useless service. |
| Legacy compatibility | No in-place migration | Keeping both paths doubles maintenance cost. |

---

## 13. Implemented Status and Known Limitations

This section is a static repository audit, not a claim that every online environment, third-party service, or operating system has passed acceptance. Deployment and network behavior must be verified in the target environment.

Implemented:

- `master` and `slaver` modes, Alembic schema migrations, startup bootstrap, idempotent seed import, shared SQLAlchemy models, and PostgreSQL/SQLite backend selection. Master requires a DSN; slaver defaults to SQLite.
- One-command schema upgrade for both backends: `python -m src.main migrate` upgrades to head, creates the backend indexes and imports the seed. The installers run it before the service is registered, the reported revision comes from the instance's own schema, and a failure prints a redacted diagnostic instead of a traceback.
- Anonymous portal, JWT-protected master APIs, loopback-only slaver console, time-window sync, MCP Streamable HTTP reporting, UTC storage, and browser-local time display.
- RSS, Feed-page, and built-in signal-adapter collection through the existing fetch scheduler, plus the separate daily GitHub Trending cache job. Both local collection and queued MCP reports run URL/BM25 checks and the JEV decision gate before scoring, then score survivors and recheck before persistence.
- RSS conditional requests, Feed-page cursors, application-level BM25, and database-specific candidate recall.
- Bilingual display fields produced inside the scoring call. Master stores the main locale in `signal` and the complementary locale in `signal_translation`, while GitHub caches both locales directly. Assets and sectors remain language-independent. Legacy translation tables remain readable, but no active pipeline schedules a translation worker.
- Decision and scoring calls share a retry guard. Each failed attempt writes one concise structured `fetch.log` record, sends a Lark alert at failures 3, 6 and 9, and pauses subsequent processing at failure 9 until the service is restarted. Pipeline records are not duplicated into `app.log`, and `audit.log` is no longer written.
- Local `grok-4.3` future-signal mining with web search, prompt duplicate memory, bilingual direct writes, score 100, normal deduplication/search/display/delivery, and the Future Events channel. Grok failures use an independent 60-second retry, Lark alert and pause controller.
- Master-only Binance price-triggered event research: dynamic US-equity perpetual discovery plus BTC/ETH, one combined `bookTicker` WebSocket, rolling one-hour midpoint windows and in-memory cooldowns, exact-mapped Futu reference collection when available, a dedicated latest-event Grok web-search prompt, and normal bilingual signal persistence/delivery for confirmed events only.
- Opt-in Futu watchlist-news batching with a single master scheduler job, one asset per minute, in-memory batch and news cursors, anonymous WAF handling, Top-20 fetching, and full reuse of the standard signal pipeline.
- Reporter aliases, public profiles, overall and last-10 high-score rates, complete public history, the `score >= 60` visibility floor, hidden rows, and a per-reporter daily scoring quota.
- Separate yield intake and a read-only portal channel. Yield rows never mix with signals.
- Responsive portal and console layouts: single-column signal cards on phones, card-style yield rows, wrapping source links, stacked console forms, and viewport-safe reporter/settings overlays.
- Portal language bridging with same-origin manai-pic, `?lng=zh|en`, server-side per-user language persistence, localized personal pushes, report profiles, watchlist counts, and the favicon served from `static/favicon.svg`.
- Multi-user delivery on master: a user settings page with the public display name, a personal Feishu webhook, a personal watchlist copied once from the public list on first authenticated use, personal realtime/scheduled switches, schedule and limits, and an off-by-default watchlist-only switch for both user push triggers. Watchlist reads use an in-process immutable TTL cache with write invalidation. The portal's Following tab and the account menu are personalized. The backoffice link requires the verified boolean admin role, and invite links preserve the master portal as their post-login redirect.
- Market-qualified asset IDs: prompts, configuration normalization, watchlists, signals, MCP reporting, search and Futu adapters share uppercase `MARKET:SYMBOL` identifiers such as `US:NVDA`, `HK:02228`, `CN:600519`, `JP:6806`, `CRYPTO:BTC`, and `COMMODITY:GOLD`. Migration `0029` converts existing rows and merges duplicate watchlist spellings.
- Per-user upload API keys: a user creates, renames, copies and deletes keys in the settings page. The creating browser stores the secret locally for later copying, while master stores only a SHA-256 hash. A key authenticates that user's MCP uploads exactly like their manai-pic JWT. The shared `REPORTER_KEY` is removed; every upload belongs to a named user.
- MCP signal uploads join the latest server batch. The server creates a batch id when the first upload arrives in an empty database and ignores client-supplied batch ids.
- MCP uploads use a Unix timestamp for `published_at` and do not send language or keyword fields. Master scores each item once and directly persists Chinese and English titles, summaries, and keywords. The same bilingual scoring path is used for master-collected signals.

Known limitations:

| Area | Limitation | Impact |
|---|---|---|
| Sync ordering | A slaver still requests the master source directory after a failed shared-pool pull. | The target is to skip the catalogue request when master is unreachable. Directory failure alone falls back to collecting all local sources. |
| Ranking | `watchlist_bonus` exists in the helper but insertion paths do not pass a watchlist. | It does not affect `final_score` today. |
| Deduplication | `dedup_duplicate` has no retention job. | The audit table grows without a configured cleanup policy. |
| Security | Sync and MCP report endpoints have no rate limiting. | A valid token can drive repeated expensive requests; use proxy rate limits until implemented. |
| Security | FastAPI `/docs`, `/redoc`, and `/openapi.json` are enabled by default. | Restrict them at the proxy on a public master. |
| Reporting | Failed reports are not queued. | Signals collected while master is unreachable remain local and are not backfilled automatically. |
| Quota | The daily limit counts scored candidates, not request rate. | Repeated cheap requests are still possible; proxy rate limiting remains necessary. |
| Rewards | Reporter points and pull-spend are not implemented. | Reputation is display-only; balances do not change for high-score reporters or pulls. |
| Packaging | `resources/`, `prompts/`, and `alembic/` are outside the Python wheel package data. | `pip install news-agent` is not a supported self-contained install yet; run from source or the installer. |
| Feed collection | Feed pages depend on the external BrowserWorker daemon. | RSS and built-in adapters continue when it is absent, but the Feed section fails for that cycle. |
| Yield collection | The `crawl-yields` skill depends on BrowserWorker and DefiLlama's page API. | A failed run logs and exits non-zero without retry loops; page API changes may require a skill update. |
| Cross-platform | Install and service lifecycle code exists for macOS, Windows, and Linux. | CI runs on Linux only; native install and recovery need per-platform acceptance runs. |
| External integration | manai-worker employees, skills, and launchpad are not in this repository. | Those integrations remain external/future work. |
| External routing | Caddy is only an example. | The repository does not assert production route state or domain behavior. |
