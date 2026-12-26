# News Agent

News Agent is an open-source investment-signal aggregator. It collects RSS feeds and built-in sources, removes duplicates with URL rules, application-level BM25 and a pre-LLM decision model, scores the survivors with an LLM, and delivers personalized digests to Feishu, Discord, Telegram, or a custom endpoint.

The product is an **investment researcher**, not a news editor: every signal is expected to carry a sector, related assets, a direction, and a material change worth acting on. See [System Architecture](docs/system-architecture.md) for the implementation contract and its linked architecture documents.

## Runtime modes

There are exactly two modes:

| Mode | Purpose | Database |
|---|---|---|
| `slaver` | Runs locally, collects private sources, and delivers local digests. It can also pull the shared pool from a master and report local-only signals. | SQLite by default |
| `master` | Collects shared sources, serves the public portal and backoffice, and accepts slaver reports over MCP. | PostgreSQL |

Whether a slaver connects to a master is a configuration detail, not a third mode: an empty `server_url` means a fully independent local instance.

## Features

- Collect RSS, Feed pages, Hacker News, Google News, GitHub Trending, and community sources.
- Deduplicate by normalized URL and application-level BM25 before scoring, then re-check before persistence.
- Score investment relevance, assign sectors, extract related assets, and classify direction.
- Return Chinese and English display fields from one scoring call while keeping `assets` and `sectors` stable.
- Retry failed decision and scoring calls every 60 seconds, send a Lark alert every three consecutive failures, and pause processing after nine failures.
- Sync the shared signal pool between master and connected slavers; report through Streamable HTTP MCP.
- Show reporter aliases and reputation (overall and last-10 high-score rates) with complete public history; keep `score < 60` rows hidden and cap each reporter at 100 LLM-scored items per day.
- Mine dated future catalysts locally with `grok-4.3` and web search, store bilingual signals with score 100, and show them in the Future Events channel while reusing normal search, display and delivery.
- Watch one Binance combined `bookTicker` WebSocket for listed US-equity perpetuals plus BTC/ETH, trigger Futu and Grok event research after a one-hour midpoint move above 2%, store only confirmed directional events, and suppress rapid repeats in process memory.
- Browse the public portal, manage sources and preferences, and operate a loopback-only local console.

## Requirements

- macOS, Windows, or Linux
- Python 3.12+
- [uv](https://docs.astral.sh/uv/)
- An API key for a supported OpenAI-compatible or Anthropic-compatible LLM endpoint

News Agent is not yet published as a self-contained PyPI package: `resources/`, `prompts/`, and `alembic/` live beside the source tree. Run it from a checkout or use the installer.

## Install

macOS or Linux:

```bash
curl -fsSL https://raw.githubusercontent.com/huawolf/news-agent/main/scripts/install.sh | bash
```

Windows PowerShell:

```powershell
iwr -useb https://raw.githubusercontent.com/huawolf/news-agent/main/scripts/install.ps1 | iex
```

From a clone, run `./scripts/install.sh` or `powershell -ExecutionPolicy Bypass -File .\scripts\install.ps1`. The installer creates missing `config.json` and `.env` files from the examples, installs locked dependencies, registers the web/MCP service and the independent report worker, and waits for the default local slaver health check at <http://127.0.0.1:12301/api/status>.

The installer upgrades the database before the service is registered, so the same command works on a new machine and on an existing one. To upgrade a database without reinstalling the service, run `uv run python -m src.main migrate`; it applies the pending migrations, creates the backend indexes, imports the defaults and prints the applied revision. The DSN comes from `NEWS_AGENT_DATABASE_URL` or `database.url`, so PostgreSQL and SQLite are upgraded by the same command.

Review both files before the first fetch. The default configuration is a connected slaver with SQLite: it pulls the shared pool from `https://vaneworker.com/news`, reports local-only signals back to it, and requires a manai-pic login before scheduled collection starts. It does not require PostgreSQL. It still needs network access to its enabled sources and an LLM endpoint for scoring; delivery credentials are needed only for enabled push targets, and BrowserWorker is needed only for Feed-page collection.

## Configure

Use `config.json` for runtime behavior. Keep secrets in `.env`; the variable named by `llm.apiKeyName` must match the key stored there.

| Section | Purpose |
|---|---|
| `mode`, `server_url` | Select `master` or `slaver`. The example connects to `https://vaneworker.com/news`; set `server_url` to an empty string for a fully local slaver. |
| `database`, `auth` | Database DSN/schema and manai-pic identity settings. A connected slaver uses `auth.main_url` for login; a standalone slaver does not. |
| `schedule`, `fetch`, `filter` | Fetch enablement/cadence, concurrency/timeouts, and storage-age/score floors. |
| `tokenizer` | Optional jieba user dictionary and extra stopwords. URL/BM25 deduplication and ranking weights are internal defaults. |
| `output_language`, `content_languages` | Primary output language and the additional portal languages. Scoring returns both languages in one call. |
| `llm` | Scoring endpoint, model, protocol, prompts, and batch limits. |
| `failure_control` | Shared decision/scoring retry delay, Lark alert cadence, and pause threshold. |
| `future_signals` | Local daily Grok future-signal job, timezone/cron, lookahead window, and configured asset-area, asset and sector mappings to scan. |
| `price_move_events` | Master-only Binance price subscription, one-hour and re-trigger thresholds, Futu settings, xAI web-search model, and Binance endpoints for price-triggered event discovery. |
| `delivery`, `push` | Cron push schedules, section limits, and Feishu/Discord/Telegram/custom targets. |
| `sync`, `report`, `mcp` | Shared-pool pull window, MCP reporting limits/queues, and server transport settings. |
| `log` | Log retention. |

Start from [config.json.example](config.json.example) and [.env.example](.env.example); the example config is complete and the environment file lists every supported secret. Never commit the active files.

### Environment variables

| Variable | Purpose |
|---|---|
| `NEWS_AGENT_CONFIG` | Override the configuration file path. |
| `NEWS_AGENT_DATA_DIR` | Store the SQLite database and logs outside the project tree. |
| `NEWS_AGENT_DATABASE_URL` | Override `database.url`, including for Alembic. |
| `NEWS_AGENT_MEMBERSHIP_DATABASE_URL` | Optional manai-pic membership lookup DSN. |
| `XAI_API_KEY` | Required when `future_signals.enabled` or master `price_move_events.enabled` is true. Authenticates local `grok-4.3` calendar and price-event research. |
| `NEWS_AGENT_ADMINS` | Phone numbers or emails allowed to administer a master; comma-separated or JSON array. |
| `RSSHUB_BASE` | Override the RSSHub base URL for RSSHub-backed sources. |
| `BrowserWorker_PORT` / `BrowserWorker_LOCK_FILE` | Point Feed-page collection at an existing BrowserWorker daemon. |

Model keys, Feishu/Discord webhook URLs, bot tokens, `GITHUB_TOKEN`, and `JINA_API_KEY` are documented in [.env.example](.env.example). Never commit the active `.env`. Users create their own upload API keys in the settings page. The creating browser keeps a copy for the copy button and can reuse it after a reload; master stores only a SHA-256 hash.

### Master identity

A master verifies manai-pic JWTs for sync, MCP reporting, and administration. Set `auth.main_url` to the identity service and `NEWS_AGENT_ADMINS` to the administrator allowlist. A connected slaver also needs a verified identity; a local-only slaver does not.

## Run

```bash
uv sync --locked
uv run news-agent check
uv run news-agent fetch
uv run news-agent push
uv run news-agent serve
uv run news-agent worker
```

`check` validates the mode, locale, and database settings, then prints the mode, the database URL with its password redacted, and the schema. It does not open a database connection or call the LLM.

`serve` starts the scheduler and the local web/API service on `127.0.0.1:12301` by default. Interactive API documentation is available at <http://127.0.0.1:12301/docs>.

`worker` processes durable MCP report items. The MCP endpoint validates an upload, writes it to `report_queue`, and returns `status: "queued"` immediately. The worker then runs the JEV decision gate, BM25, bilingual LLM scoring, signal persistence and realtime delivery in a separate process. Decision and scoring API failures retry after 60 seconds, send Lark alerts at failures 3, 6 and 9, then pause processing while keeping the current queue item pending. Other queue failures retry with exponential backoff and become `failed` after `report.queue_max_attempts`.

Report receipts and final outcomes are written to the daily `mcp.log` file under `logs/`. Fetch pipelines, price-triggered event research, and their AI retries, alerts and pause transitions are written only to `fetch.log`. `app.log` is reserved for web service and API records. Every file record includes a `pipeline=` label. Each report receipt includes the queue id, verified user, URL, title, source, publication time, assets, processing outcome, direction, score, final score, signal ids and rejection or duplicate reason. The full exception traceback for a failed attempt is stored in `report_queue.last_error`, and the row result records whether the attempt was retried or failed.

Manage the per-user web and worker services with:

```bash
uv run news-agent service status
uv run news-agent service health
uv run news-agent service restart
```

The convenience scripts provide the same lifecycle operations:

```bash
./scripts/install.sh
./scripts/restart.sh
./scripts/uninstall.sh
```

On Windows, use `scripts/install.ps1`, `scripts/restart.ps1`, and `scripts/uninstall.ps1`.

On Linux, especially a long-running EC2 instance, enable lingering so both
per-user services survive logout and start after reboot without an interactive
login:

```bash
sudo loginctl enable-linger "$USER"
```

Uninstall both services without removing configuration, queue history, or news data with `scripts/uninstall.sh` or `scripts/uninstall.ps1`.

### Browser dependency

Only Feed-page collection needs an external BrowserWorker daemon (default port `12321`). RSS, RSSHub-backed signals, Hacker News, Google News, and GitHub Trending do not use a browser. If BrowserWorker is unavailable, the Feed section logs a failure and the rest of the fetch cycle continues.

## Deployment

The local service binds to loopback. A master must run behind a reverse proxy; [deploy/Caddyfile.example](deploy/Caddyfile.example) is one example that mounts the app under `/news` on `vaneworker.com`. It is not a required deployment shape. Keep FastAPI's `/docs`, `/redoc`, and `/openapi.json` restricted on a public master.

## Development

```bash
uv sync --locked
uv run ruff check src alembic
uv build
```

Tests use temporary SQLite databases and do not require live LLM, delivery, or manai-pic credentials.

CI runs Ruff, the JSON seed checks, the package build, and Gitleaks history scanning for accidental credential commits.

Contribution guidelines:

- Keep changes focused and preserve the master/slaver contract.
- Add regression tests for behavior changes and prefer one behavior per test.
- Update the relevant documentation when a config key, API contract, data model, or runtime behavior changes.
- Never commit `.env`, `config.json`, database files, logs, or credentials.
- Write code comments, public documentation, and prompts in English.

## Project layout

| Path | Contents |
|---|---|
| `src/` | Runtime package: API, adapters, pipeline, database, deduplication, delivery, and CLI. |
| `alembic/` | Versioned database migrations. Runs automatically before seed import at startup. |
| `resources/` | Default RSS/sector/adapter/feed seeds and portal assets. |
| `prompts/` | Investment scoring, GitHub scoring, digest, and asset-recognition prompts. |
| `tests/pytest/` | Regression suite using temporary SQLite databases. |
| `scripts/` | macOS/Linux and Windows install/uninstall helpers. |
| `docs/` | Architecture, data model, pipelines, APIs, UI, integrations, and status documents. |

## Documentation

- [System architecture](docs/system-architecture.md)
- [Data model and seeds](docs/data-model-and-seeds.md)
- [Processing and sync](docs/processing-and-sync.md)
- [MCP and HTTP APIs](docs/mcp-and-http-api.md)
- [Web UI](docs/web-ui.md)
- [Integrations and status](docs/integrations-and-status.md)
- [Operator skill](SKILL.md)

## License

This project is licensed under the [MIT License](LICENSE).
