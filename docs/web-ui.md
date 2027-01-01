# News Agent - Web UI

> Part of the [system architecture](system-architecture.md). Section numbers are preserved for code cross-references.

## 11. Web UI

### 11.1 Master portal

The anonymous read-only portal is served at `/news/`.

- The top-level channels are Investment Signals, Future Events, and Yield. Investment Signals is the default. Its secondary tabs are Hot, Following, and GitHub Trending. Hot uses the all-signals API; GitHub reads the master cache. Future Events reads `/api/server/future-signals`, filters `signal_type = future`, and orders events by their displayed event date ascending. Date-only events use their calendar day in the viewer's local timezone, while timestamped events use the local event time. The view then groups consecutive events by local date so each day appears once, using the same card layout and daily separators as Investment Signals.
- The portal header includes a GitHub Mark icon linking to `https://github.com/huawolf/news-agent` in a new tab. Its accessible label follows the selected UI language.
- Yield hides signal search, secondary tabs, and the signal list, and shows the snapshot table instead. Returning restores the previous secondary tab. The channel is read-only and omits uploader and timestamp columns.
- The signal list initially shows `final_score > 80` with bullish or bearish direction. The display-settings dialog can change direction, region, and minimum score. Region defaults to all. Display settings are stored in `localStorage`; signed-in users also sync to `user_preference`.
- Only a region subset sends the `regions` parameter. All selected means no region condition. Region-agnostic signals are retained in every region view.
- Secondary filter tabs are underline tabs below the top-level channel. Hot shows All plus enabled sectors. Following shows All plus watched assets with seven-day counts. GitHub hides both groups. Mobile tab rows scroll horizontally without wrapping.
- Narrow screens keep the portal readable without horizontal clipping: signal cards collapse to one column below 480px, long titles and source links wrap, and assets/sector pills wrap instead of forcing the score column wider. Yield rows render as labeled cards below 760px instead of a 920px-wide table.
- Changing a secondary filter or an in-group condition keeps the previous cards visible with a translucent refreshing state until the new result arrives, preventing layout collapse. The root reserves scrollbar space to avoid horizontal shift.
- Full-text search follows the current UI locale. The portal language switch supports `zh` and `en`; requests send the selected `locale`, and untranslated rows fall back to the main language. Language is mirrored to `localStorage['news-agent-language']` and same-origin manai-pic `localStorage.language` (`en` to `en-US`, `zh` to `zh-CN`). A signed-in user's selection is also saved to `user_preference.language`, and later personal Feishu pushes use it. `?lng=zh|en` is kept in the URL for sharing and deep links.
- All, Hot, and Following group and format dates by `first_seen_at` in the browser time zone. Group headings show month/day, relative day, and weekday. Signal time uses `Date.toLocaleString()`.
- Anonymous signals load at most seven days and paginate automatically with `IntersectionObserver` near the list end. There is no Load more button. Signal detail also respects the seven-day window.
- A card header is time, asset name, direction, and reporter, with no source. Manual reports show a clickable `@display_name`; system collection shows a non-clickable System label. Asset names are buttons that fill the search box and search that asset. Clearing the search restores the unfiltered state.
- Source links follow the title and render from `source_urls` as original-source links, potentially multiple. The footer shows a localized region badge only when `region` is set, followed by sector names. Assets are not repeated in the footer.
- The reporter profile opens from `#reporter=<user_id>` and provides refresh-safe navigation. It shows scored total, displayable total, high-score count, overall rate, last-10 rate, and complete public history.

The portal is personalized for a signed-in user. The request carries the same-origin manai-pic token, and the Following tab then shows the user's own list; an anonymous visitor sees the shared `public` list. The first authenticated request copies the public list into the user's account once, after which deleting every item leaves the Following view empty. The shared header shows the public Telegram join link as an icon with a localized accessible label. On master, the backoffice link is created only when `/api/me` returns the boolean `is_admin: true`; a non-admin account has no backoffice link in the page. Every other user sees a gear button in the account menu instead. Master invite links carry `ivcode` plus the current portal path in `redirect`, so a recipient returns to that portal after signing in.

### 11.2 User settings

`/settings` is the signed-in user's own page. It is a public HTML shell: the page loads without a token, but every value it shows comes from an endpoint that requires the caller's JWT, so an anonymous visitor sees only the sign-in hint.

The page reuses the console's form components and has five sections.

The shared console header used by user settings and the backoffice renders its return action as **首页 / Home** two pixels larger than the page title (`21px` on desktop and `20px` on narrow screens).

- **Profile** — the public display name. It writes `user_profile.display_name`, the same field the reporter profile shows, so a user has one public name across the portal and the pushes.
- **Feishu push** — the user's own Feishu group-bot webhook, stored as given in `user_delivery.webhook_url`, plus realtime and scheduled switches. The webhook address is only validated, never echoed back masked: it is the user's own secret. Digest text follows `user_preference.language`.
- **Scheduled push** — the user's timezone, the weekday/time plans and the section caps. The plan rows are the same weekday + `HH:MM` shape the console edits; they are stored on the user's own row.
- **Followed assets** — the user's personal watchlist, copied once from the public list on first authenticated use and then independently maintained with the same paste-to-recognise flow as the console. A `+` button below the list inserts an editable draft row with empty asset code, default stock class, and empty aliases. Moving focus out of an edited row saves that row automatically when its value changed and its asset code is present; moving between fields in the same row does not save, and the row's Save button remains available. Failed saves retain the edited value in the page. Unsaved changes are queued so a later response cannot overwrite another row being edited. Asset codes are canonical `MARKET:SYMBOL` IDs such as `US:NVDA` and `HK:02228`; the placeholder shows a US, Hong Kong, and crypto example. A checkbox beside the heading, **只推送关注资产 / Watchlist signals only**, defaults to off and saves immediately when toggled. When enabled, both realtime and scheduled personal Feishu messages contain only watched-asset signals. While asset recognition is running, the Add button is disabled and shows a spinner until the request succeeds or fails.
- **API keys** — the credentials that authenticate the user's own uploads. A user creates a named key, sees it as the first six characters, `...`, and the last six characters, and can copy it from the copy button beside the masked value. The creation response is kept in that browser's local storage so the same browser can copy it after a reload. The list shows its creation time in UTC down to the second and does not show the last-used summary. The server stores only a hash, so clearing browser storage or using another browser loses the recoverable copy. Keys created before local copy storage was introduced must be deleted and recreated. A key belongs to one user: an upload made with it is attributed to that user, exactly like an upload made with their JWT.

An empty personal list remains empty after its one-time initialization. The schedule and limits start as a copy of the public delivery config, taken once when the user's row is created; later changes to the public config do not reach the user.

### 11.3 Master backoffice

`/backoffice` is a public HTML shell. Its frontend reads the same-origin manai-pic token, calls `/api/me` with Bearer auth, and reveals the console only when `is_admin = true`. Otherwise it shows a login prompt and a login link. There is no JWT paste box on master; that recovery path exists only on slaver through `/api/auth/token`.

The console has Settings and Sources tabs. Settings contains LLM, ranking preferences, watchlist, fetch/push, Feishu, and Telegram. Sources contains separate RSS and Feed lists. RSS supports create, read, update, delete, search, and manual fetch. Feed rows show fixed page URLs and explain that only slavers collect them after RSS through the local BrowserWorker daemon. Feed rows cannot be created, edited, or deleted in the backoffice.

The console's watchlist is the instance-wide one: the shared `public` list on master, the instance list on slaver. It has the same manually editable `+` draft rows and focus-out auto-save behaviour as user settings, allowing changes without invoking the LLM paste parser. A user's personal list belongs to the user's settings page. The Feishu and Telegram panels each carry only a realtime switch and a scheduled switch, so the administrator decides which shared channels react to a new signal and which ones wait for the scheduled digest. Saving either channel derives its internal `enabled` flag from those two switches, preserving the API and delivery pipeline while removing the separate UI gate.

The console router is shared with slaver through `src/api/console.py::build_console_router(guard)`. Master injects admin identity; slaver injects the loopback guard. Master rows use `owner = public`; slaver rows use `user:<id>` or the temporary placeholder.

On narrow screens the console stacks form fields and source/watchlist rows, gives push schedules a two-row layout, enlarges touch targets, and keeps help tooltips inside the viewport. The reporter overlay uses a full-screen panel with three statistics columns at tablet widths and two on phones.

Secrets follow one `.env` rule: a non-empty submitted value replaces the line, an empty value preserves the existing secret, and only an explicit clear action removes it. Treating an empty field as delete would erase `.env` secrets whenever the page is saved without retyping them.

Telegram binding creates a one-time token, renders `https://t.me/<bot>?start=<token>` as an offline SVG QR code, and registers the webhook with a random secret token. The callback checks `X-Telegram-Bot-Api-Secret-Token`, validates the one-time token, writes the Chat ID, clears the token, and confirms in Telegram. The page polls until the Chat ID appears.

The fetch/push panel edits fetch interval in minutes (1-1440), IANA timezone, any number of weekday/time rows, section limits, minimum push score, and topic quota. Times are edited locally and stored as cron. Saving writes `schedule` and `delivery` atomically and rebuilds `fetch` and `push:*` jobs immediately. Invalid times, timezones, intervals, or limits return 400.

Sector management, users, dedup records, energy, and sync-state panels are not currently rendered in the web UI; their `/api/backoffice/*` APIs remain available.

### 11.4 Slaver portal and console

Slaver reuses the master portal markup and visual style against its local database. It reads up to seven days of signals, enabled sectors, the GitHub cache, and any local yield snapshot. Anonymous browsing does not require login.

Following and the local console use the instance watchlist (`owner = user:0`), independent of manai-pic login state. Startup folds legacy watchlist owners into this single list. The shared header always shows the public Telegram join link, the local backoffice link, and a login or registration entry using the local one-time-state callback. After verification, the account menu shows the verified account name, manai-pic account energy, membership, invite link, and logout.

Portal display settings always mirror to browser localStorage. A signed-in user also syncs language, direction, minimum score, and region through local `/api/me/preferences` into `user_preference`. Anonymous use keeps local storage only.

The local console reuses shared markup and the same console endpoints. It does not require login but rejects non-loopback clients and forwarded headers. It supports LLM settings and API key input, watchlist and RSS CRUD, Feishu and Telegram settings and tests, Telegram QR binding, fetch interval, push timezone and schedules, push limits, and natural-language scoring preferences. Feed sources are read-only.

API keys live only in the project-root `.env` and are loaded into the current process. They are never written to `config.json`. The loopback console may receive the key to display it masked and offer a reveal control; save responses and logs do not echo it.

Fetch once invokes the complete slaver orchestration pipeline and shares the scheduler's asyncio lock to prevent overlapping cycles. The console intentionally omits runtime status, manai-pic login status, and shared-signal panels.

The local service uses `http://127.0.0.1:12301` without a gateway prefix. Relative `api/...` paths must work both at the local root and under `/news/`.

---

