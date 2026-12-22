# Google Health API: access & extraction plan for life-db

Nov 17, 2026 · @Konstantin Kaminskiy

## Bottom line

The only live cloud route to your Google health data is the **Google Health API (v4, `health.googleapis.com`)**, the successor to the Fitbit Web API, which Google scheduled to switch off on November 2, 2026. Google Fit's REST API has no successor and Health Connect is on-device only, so neither fits a server-side pull.

- **What it exposes:** 40 readable data types behind 9 read scopes, plus profile, settings, identity and paired-device endpoints. Four women's-health types are write-only and cannot be read back. Google documents no history-depth limit.
- **The gate:** it is unclear whether Google is admitting new Cloud projects. A "not onboarding new projects" notice was reported as of October 13 and gone by October 29, with no announcement that access reopened. Phase 0 is a 30-minute access check before any code.
- **Recommended auth:** one External OAuth client, all 9 read scopes, app published "In production" but left unverified. Unverified apps are capped at 100 users, which is fine for one person, and Production avoids the 7-day refresh-token expiry that Testing mode imposes.
- **Recommended storage:** raw JSON shards under deterministic `{dataType}/{date}` keys, with a small discoverable index in life-db. Heart rate at 1-second resolution is the volume risk, so shards go to Blob directly rather than through MCP tool calls.
- **Recommended runtime:** a local script for exploration and the backfill. Move to a scheduled Container Apps Job only if you want ongoing sync. Do not build a long-running MCP sync tool.

## Which API reaches your data

Google has replaced its health APIs more than once, so each candidate was checked against current Google documentation. Only the Google Health API fits.

| Candidate | Status (as of Nov 17, 2026) | Reaches your data from a server? | Verdict |
| --- | --- | --- | --- |
| [Google Health API](https://developers.google.com/health) (v4) | Live since March 24, 2026. Described by Google as the next generation of the Fitbit Web API. | Yes. Cloud REST, Google OAuth, account-centric. | **Use this** |
| Fitbit Web API (legacy) | Support ended September 30; Fitbit OAuth endpoints scheduled off November 2. A developer post from the last two weeks reports it switched off. | Was yes, now dead. Tokens did not transfer. | Skip |
| [Health Connect](https://developer.android.com/health-and-fitness/health-connect/comparison-guide) | Available, Android only. | No. On-device, permission-based, no cloud API. Needs a custom Android app. | Fallback only if the cloud API refuses you |
| Google Fit REST API | [Supported only until the end of 2026](https://developer.android.com/health-and-fitness/guides/health-connect/migrate/migration-guide); closed to new developers since May 1, 2024. | No. Google states there is no alternative to the Fit REST API. | Skip |
| Google Takeout | Available. Google Health data can be exported from takeout.google.com. | Manual one-off archive, not an API. | Useful cross-check for history depth |

The Google Health API only returns data that reached your Google account. Per Google, that means Fitbit, Pixel Watch, and other third-party devices and apps that sync into Google Health. Before the first OAuth consent, the account must also be linked to Google Health in its mobile app, otherwise calls fail with `400 ACCOUNT_NOT_LINKED`. I could not tell from your briefing which devices you own, so this is an open question below.

## Access path: OAuth, consent screen, verification

Recommended: publish an External, unverified app "In production" with all 9 read scopes, as a single-user client. Google's [setup page](https://developers.google.com/health/setup) says new clients start unverified, unverified clients are capped at 100 users in both testing and production, and no separate allowlist or approval step is described.

**Setup steps**

1. In Google Cloud, create a dedicated project (Google recommends separate projects per environment) and enable the Google Health API.
2. Create an OAuth 2.0 client of type Web application. Google's codelab uses `https://www.google.com` as the redirect URI and has you copy the code from the address bar. A loopback URI such as `http://localhost:PORT` is the nicer option for a script; Google's Health docs do not show it, so confirm it is accepted.
3. On the consent screen, set User type to External and add yourself as a test user. Add all 9 read scopes under Data Access.
4. In the Google Health mobile app, confirm your Google Account is linked to Google Health.
5. Run the authorization-code flow with `access_type=offline` and `prompt=consent` to get a refresh token. Then call `users.getIdentity` to confirm the account link.
6. Once the flow works in Testing mode, switch Publishing status to In production (see token longevity below).

**Scopes to request** (prefix `https://www.googleapis.com/auth/googlehealth.`): `activity_and_fitness.readonly`, `health_metrics_and_measurements.readonly`, `sleep.readonly`, `nutrition.readonly`, `ecg.readonly`, `irn.readonly`, `location.readonly`, `profile.readonly`, `settings.readonly`. The other 9 scopes are `.writeonly` and add nothing for extraction. Write-only scopes limit reads to data your own app wrote.

**Verification implications**

- Google says [most scopes are restricted](https://developers.google.com/health/app-verification) and must be verified before public release. Verification means OAuth review plus a third-party CASA security assessment, $500 to $4,500, renewed annually.
- None of that applies below 100 users. Expect an "unverified app" warning screen at consent, which you click through once.
- The consent screen asks for support email, privacy policy URL, ToS URL and authorized domain per the [migration data-access page](https://developers.google.com/health/migration/data-access). Whether an unverified personal app can leave these blank is untested here.

**Token longevity**

| Situation | Refresh token behavior | Source |
| --- | --- | --- |
| Testing mode, External | Expires after 7 days. The token response carries `refresh_token_expires_in` (604799 seconds in the codelab). | Google setup page, OAuth docs |
| In production | Generally does not expire unless revoked or unused for about six months. | Google setup page |
| Access token | 1 hour. | Migration data-access page |
| Any mode | Each Google Account holds at most 100 refresh tokens per client ID; the oldest is silently invalidated beyond that. | Google OAuth docs |

**If Production-unverified is refused or blocked**, stay in Testing and treat re-auth as a weekly chore: log `refresh_token_expires_in` on every grant, store the expiry, and use life-db's existing `schedule_notification` to send a Telegram reminder around day 5. The sync code must fail loudly on `invalid_grant`, not retry.

**Secrets:** client ID, client secret and refresh token go in `.env` locally and Key Vault in production, loaded by the integration's own config module so the integration stays lift-and-shiftable.

## Data inventory

The API exposes 44 data types. 40 can be read and 4 are write-only. All data points sit under `GET /v4/users/me/dataTypes/{dataType}/dataPoints` and its sibling methods; the full list comes from the [data types page](https://developers.google.com/health/data-types) and the [REST reference](https://developers.google.com/health/reference/rest). The table below was compiled from those pages through a summarizing fetch, so Phase 2 re-verifies every row by calling it.

Scope key: **AF** = `activity_and_fitness.readonly`, **HM** = `health_metrics_and_measurements.readonly`, **S** = `sleep.readonly`, **N** = `nutrition.readonly`. Record kinds: Interval = a duration, Sample = a point in time, Daily = one summary per day, Session = a discrete event. "Pull via" lists the methods the API offers; the Extraction section says which to use.

| dataType | Scope | Record | Resolution | Pull via | Notes |
| --- | --- | --- | --- | --- | --- |
| steps | AF | Interval | 1 min | list, reconcile, rollUp, dailyRollUp | rollUp max 90 days |
| distance | AF | Interval | 1 min | list, reconcile, rollUp, dailyRollUp |  |
| floors | AF | Interval | 1 min | reconcile, rollUp, dailyRollUp | no `list` |
| altitude | AF | Interval | 1 min | list, reconcile, rollUp, dailyRollUp |  |
| active-energy-burned | AF | Interval | 1 min | list, reconcile, rollUp, dailyRollUp |  |
| total-calories | AF | Interval | 1 min | rollUp, dailyRollUp | no `list`; needs an interval start-time filter; rollUp max 14 days |
| calories-in-heart-rate-zone | AF | Interval | 1 min | rollUp, dailyRollUp | no `list`; rollUp max 14 days |
| time-in-heart-rate-zone | AF | Interval | 1 min | list, reconcile, rollUp, dailyRollUp |  |
| active-minutes | AF | Interval | 1 min | list, reconcile, rollUp, dailyRollUp | rollUp max 14 days |
| active-zone-minutes | AF | Interval | 1 min | list, reconcile, rollUp, dailyRollUp |  |
| activity-level | AF | Interval | n/a | list, reconcile |  |
| sedentary-period | AF | Interval | n/a | list, reconcile, rollUp, dailyRollUp |  |
| swim-lengths-data | AF | Interval | n/a | list, reconcile, rollUp, dailyRollUp |  |
| exercise | AF | Session | n/a | list, get, reconcile | page cap 25; `exportExerciseTcx` per workout |
| daily-vo2-max | AF | Daily | n/a | list, reconcile |  |
| run-vo2-max | AF | Sample | n/a | list, reconcile, rollUp, dailyRollUp |  |
| vo2-max | AF | Sample | n/a | rollUp, dailyRollUp | no `list` |
| heart-rate | HM | Sample | 1 s | list, reconcile, rollUp, dailyRollUp | highest volume; rollUp max 14 days |
| heart-rate-variability | HM | Sample | n/a | list, reconcile |  |
| oxygen-saturation | HM | Sample | 1 min | list, reconcile | invalid minutes filtered, so sparse |
| respiratory-rate-sleep-summary | HM | Sample | n/a | list, reconcile |  |
| weight | HM | Sample | n/a | list, get, reconcile, rollUp, dailyRollUp |  |
| body-fat | HM | Sample | n/a | list, get, reconcile, rollUp, dailyRollUp |  |
| height | HM | Sample | n/a | list, get, reconcile |  |
| blood-glucose | HM | Sample | n/a | list, get, reconcile, rollUp, dailyRollUp |  |
| core-body-temperature | HM | Sample | n/a | list, get, reconcile, rollUp, dailyRollUp |  |
| skin-temperature-sensors | HM | Sample | n/a | list | `v4beta` only; limited devices |
| daily-resting-heart-rate | HM | Daily | n/a | list, reconcile |  |
| daily-heart-rate-variability | HM | Daily | n/a | list, reconcile |  |
| daily-heart-rate-zones | HM | Daily | n/a | list, reconcile |  |
| daily-oxygen-saturation | HM | Daily | n/a | list, reconcile |  |
| daily-respiratory-rate | HM | Daily | n/a | list, reconcile |  |
| daily-sleep-temperature-derivations | HM | Daily | n/a | list, reconcile |  |
| sleep | S | Session | n/a | list, get, reconcile | page cap 25; filter on end time; no `dataSourceFamily` |
| nutrition-log | N | Session | n/a | list, get, reconcile, rollUp, dailyRollUp |  |
| hydration-log | N | Session | n/a | list, get, reconcile, rollUp, dailyRollUp |  |
| food | N | Food | n/a | list, get |  |
| food-measurement-unit | N | Food | n/a | list, get |  |
| electrocardiogram | `ecg.readonly` | Session | n/a | list | limited device list; filter supports only `>=` on start time |
| irregular-rhythm-notification | `irn.readonly` | Session | n/a | list | plus `users.getIrnProfile` |

**Not obtainable by reading:** `menstrual-period`, `moods`, `ovulation-test` and `symptoms` are write-only types behind `reproductive_health`, `mindfulness` and `logged_symptoms` write scopes. There is no read scope for them.

**Non-datapoint endpoints** (all `GET`, no pagination): `users/me/identity` (legacy Fitbit ID plus Google health ID), `users/me/profile` (`profile.readonly`), `users/me/settings` (units and time zone, `settings.readonly`), `users/me/pairedDevices` (devices and `lastSyncTime`), `users/me/irnProfile`. Exercise GPS route data is gated by `location.readonly`, presumably through the TCX export; confirm that in Phase 2.

**Limits and behavior**

| Item | Value |
| --- | --- |
| Per-user rate | 300 requests/min standard (5 QPS). Unverified apps: 2.5 QPS per user, 250 QPS total across 100 users. Plan for about 2 QPS. |
| Per-project rate | 120,000 requests/min and 86.4M requests/day. Irrelevant here. |
| Over limit | `429 Too Many Requests`; back off and retry. |
| `list` page size | Default 1,440, max 10,000. `exercise` and `sleep`: 25 only. Follow `nextPageToken`. |
| `list` ordering | Newest first. No ascending option documented. |
| Filters | Only `>=` and `<`, joined by `AND`. No `OR` except on sleep. Field names are snake\_case (`steps.interval.civil_start_time`); URL paths are kebab-case (`active-zone-minutes`). |
| History depth | Docs state no limit beyond pagination and rate limits. Real depth is whatever your account holds, so check it against Takeout. |
| Freshness | Data appears after a tracker syncs, roughly every 15 minutes when conditions are met. |
| Webhooks | Optional. Need a public HTTPS endpoint; delivery is best-effort. Not needed for this plan. |

Release notes show the surface is still moving: read/write scopes were split on May 26, women's-health types arrived August 17, and `v4beta` appeared October 1. Treat this inventory as a snapshot and re-run the Phase 2 probe whenever you want a fresh view.

## Extraction approach

Pull each data type in fixed time shards, newest first, and write each shard whole and idempotently. A thin `httpx` client is enough; Google ships no Python client, and the community one is not worth a dependency.

**Which method per type**

1. `list` wherever it exists. It returns the stored points themselves and is the closest thing to raw.
2. `reconcile` where `list` does not exist (`floors`). It returns deduplicated interval data across devices and overlapping syncs.
3. `rollUp` or `dailyRollUp` where neither exists (`total-calories`, `calories-in-heart-rate-zone`, `vo2-max`). Use 90-day chunks, or 14-day for the types capped at 14 (`heart-rate`, `active-minutes`, `calories-in-heart-rate-zone`, `total-calories`).
4. Optionally add `dailyRollUp` for every interval type as a small per-day summary layer. It is reconciled and excludes off-wrist periods, and costs about one request per 90 days.
5. Optionally add `reconcile` alongside `list` for the high-volume interval types, but only after Phase 2 shows whether the two differ for your devices.

**Pagination:** request `pageSize=10000` (the reference calls it `pageSize`, the endpoints guide `page_size`; the probe settles which) and loop on `nextPageToken` until it is empty. `exercise` and `sleep` are capped at 25 per page, so a busy month takes several calls.

**Shard boundaries**

| Record kind | Request window | Filter field |
| --- | --- | --- |
| Interval, Sample (intraday) | One civil day | `{type}.interval.civil_start_time` or `{type}.sample_time.civil_time` |
| Daily | One calendar month | `{type}.date` |
| Session (exercise, nutrition, hydration, ECG, IRN) | One calendar month | `exercise.interval.civil_start_time` etc. |
| Sleep | One calendar month | `sleep.interval.civil_end_time` |
| Food catalog, profile, settings, identity, devices | Whole, no window | none |

Use civil time so a day matches your local clock, and record the user's time zone from `users.getSettings` in every shard header. Do not mix physical and civil bounds in one filter; the API rejects that.

**Backfill**

- Walk each type backwards from today, one shard at a time. Stop at a floor date (profile creation date if the profile exposes one, else a fixed early year) or after 12 consecutive empty months.
- Write each shard only after its last page arrives, with a `complete: true` marker. A crash then leaves either a finished shard or none.
- On restart, skip any shard older than 30 days that is already complete. Re-pull everything newer.
- Checkpoint per type (oldest complete shard, newest synced shard) in a small state file next to the data.
- Volume check: heart rate at 1-second resolution could reach 86,400 points per day, about 9 requests per day. Five years of heart rate alone would then be roughly 16,000 requests, or over two hours at 2 QPS. Real devices usually sample less densely; Phase 2 measures it.

**Incremental sync:** every run re-pulls the trailing 14 days for all types, because trackers sync late and `list` results for a day can change after the fact, then adds any new days. Webhooks are optional and not needed at this scale.

**Error handling:** back off on `429` and 5xx with jitter, refresh the access token on `401`, treat `invalid_grant` as a hard stop that notifies you, and log every `400`/`403` reason string (for example `MISSING_OAUTH_SCOPE`, `ACCOUNT_NOT_LINKED`, `INVALID_DATA_POINT_FILTER`). A `403` or `404` for one data type is recorded as "not available for this account" and does not stop the run.

## Raw storage plan

Write shards straight to Blob Storage using life-db's own attachment key layout, and register them on small index documents in a catch-all `health_raw` collection. That keeps the raw data off the MCP tool path during extraction but still readable through the existing `list_attachments` and `get_download_urls` tools afterward.

**Options compared**

| Option | Pros | Cons |
| --- | --- | --- |
| A. Every shard through MCP (`upload_text_attachment`, or `create_upload` + `finalize_upload`) | No new code on the storage side; fully inside life-db's contract. | One or more tool calls per shard, with thousands of shards. A day of 1-minute steps is likely over the 256 KiB text limit (estimate: about 200 bytes per point times 1,440), so the two-step upload applies. Attachment metadata lives on the parent document, so one document per data type would grow without bound against Cosmos's per-item size limit. It is unconfirmed that the upload tools accept a caller-chosen attachment ID, which overwrite-on-rerun needs. |
| **B. Direct Blob writes that mirror the attachment key layout `{collection}/{docId}/{attachmentId}-{filename}`, plus metadata on the parent document, via the server's own storage helper (recommended)** | No per-shard tool round trips. Deterministic keys make reruns overwrite. Existing read tools keep working. Attachments are not embedded, so no embedding cost or schema validation. | Needs a small helper that matches the server's attachment-metadata shape. Phase 0 reads the storage code to confirm that shape is stable. |
| C. Direct Blob in a separate container, index only in life-db | Simplest writer, no coupling to attachment metadata. | Claude cannot read the blobs through existing MCP tools without a new tool. Discoverability suffers. |

If Phase 0 shows the attachment metadata is too entangled with the server to reproduce, fall back to C and add one `health_raw_download_url` tool.

**Layout (B)**

- One index document per (data type, month), with a deterministic ID like `steps:2026-03`. Each holds at most about 31 day-shard attachments, so metadata stays small.
- Attachment ID is the shard date, for example `2026-03-14`; filename is `{dataType}.json.gz` for intraday types (steps, heart-rate and similar) and `{dataType}.json` for Daily, Session and small types. Fixed per type, so reruns hit the same blob key.
- Daily and Session types use one shard per month, so their index document holds a single attachment, with the month (for example \`2026-03\`) as its ID.
- Non-windowed pulls (profile, settings, identity, paired devices, food catalog) go on one `account:snapshot` document, one attachment per pull date.

**Shard file contents:** the API's JSON pages concatenated unmodified under a small header: data type, method used, exact filter or range, time zone, page count, API version (`v4` or `v4beta`), `fetched_at`, and a `complete` flag. Nothing is renamed, flattened or interpreted.

**Minimal index fields** (data, not a schema proposal): `data_type`, `range_start`, `range_end`, `fetched_at`, `bytes`, `point_count`, `method`, `api_version`, `complete`. These are enough to answer "what have I pulled, for when, how big" with `query_documents` and no schema work. No health values go on index documents, because index documents are embedded and searchable.

**Discoverability extras:** one `capabilities` document from the Phase 2 probe (per data type: HTTP status, point count, first and last date seen, bytes per day), and one `run` document per sync with start, end, types attempted and error reasons.

**Idempotency:** rerunning a shard overwrites the same blob key and upserts the same index document. The index entry is written after the blob, so an index entry always points at a complete file.

**Privacy:** health data stays in private containers behind the existing managed identity, and shard files are never embedded or indexed.

## Where it runs

Start with a local script. It is enough for exploration and the whole backfill, needs no new infrastructure, and keeps the OAuth consent flow on a machine with a browser.

| Option | Fit | Notes |
| --- | --- | --- |
| **One-off local script (recommended now)** | Exploration, probe, backfill | Lives in the integration's own module, runs with `uv run`. Reads config from `.env`. Writes to Blob and Cosmos through `DefaultAzureCredential` after `az login`, so you need data-plane roles on both for your own identity. The backfill is resumable, so a laptop sleeping mid-run costs nothing. |
| Scheduled Container Apps Job (later, only if you want ongoing sync) | Daily trailing-14-day refresh | Reuses the existing image and managed identity as a second job resource with a cron trigger. This is a deliberate departure from the event-driven design, but a small one: one extra job, no new service. Reads secrets from Key Vault. Needs the refresh token stored there. |
| On-demand MCP tool | Not recommended for sync | A backfill runs for hours, far past a Web App request's lifetime, and would block the tool call. A cheap alternative is a read-only status tool over the index, or a tool that starts the Job. |

Keep the integration cleanly separable: its own package (for example `server/integrations/google_health/`) with its own config class, its own credentials, a storage helper it receives rather than imports from tool modules, and no dependency on FastMCP. Lifting it into a separate service later then means moving a folder and swapping the storage helper.

## Phased task list

Each phase ends with something you can check. Phases 0 and 1 are the smallest proof that data flows; everything after depends on them.

**Phase 0. Access check (no code to Azure; about 30 minutes)**

- [ ] Create the Cloud project, enable the Google Health API, create the Web application OAuth client, set up the External consent screen in Testing with yourself as test user.
- [ ] Confirm the account is linked in the Google Health mobile app.
- [ ] Run the consent flow by hand (the Google codelab or the OAuth Playground) with the 9 read scopes.
- [ ] Call `users/me/identity`, `users/me/pairedDevices` and one `steps` list by hand.
- [ ] Read the life-db storage service and `tests/test_storage.py` to confirm the attachment key and metadata shape.

* *Exit:* a 200 with real data, or a clear refusal that settles the onboarding question. A refusal triggers the Health Connect fallback conversation.

**Phase 1. One data type, end to end (smallest proof)**

- [ ] Local script: authorization-code flow, refresh-token exchange, `.env` config.
- [ ] Pull one day of `steps` with `list` and pagination.
- [ ] Write it as one gzip shard to Blob and one `steps:YYYY-MM` index document in `health_raw`.
- [ ] Read it back through `list_attachments` and `get_download_urls`.

* *Exit:* a Claude session can find and download that shard using only existing MCP tools.

**Phase 2. Catalog probe**

- [ ] Call every one of the 40 readable types plus the non-datapoint endpoints once each, with a one-day or one-month window.
- [ ] Record HTTP status, reason string, point count, bytes, and first/last date. Settle `pageSize` versus `page_size`, whether `list` and `reconcile` differ, and where `location.readonly` matters.
- [ ] Probe each type's history start with coarse monthly windows going back.
- [ ] Store the result as the `capabilities` document.

* *Exit:* you can see which types your devices actually produce, and how much data a day of each costs.

**Phase 3. Storage layer and idempotent shards**

- [ ] Shard writer with deterministic keys and `complete` markers; trailing-window refresh rule.
- [ ] Rate limiter at about 2 QPS, backoff, token refresh, state file.
- [ ] Index updates for every shard and a `run` document per sync.

**Phase 4. Full backfill**

- [ ] Run all producing types backwards to their history floor, resumable.
- [ ] Compare earliest dates against a one-off Google Takeout export as a depth cross-check.

* *Exit:* the index shows continuous coverage per type back to where the account's data starts.

**Phase 5. Production auth and ongoing sync**

- [ ] Move the app to In production (or add the weekly re-auth routine if that is blocked) and put credentials in Key Vault.
- [ ] Log `refresh_token_expires_in` and schedule a Telegram reminder via `schedule_notification` if still on a 7-day token.
- [ ] Decide: keep running the script by hand, or add the scheduled Container Apps Job.

**Phase 6. Optional extras**

- [ ] `exportExerciseTcx` for each workout.
- [ ] Webhook subscriber on the existing Web App.
- [ ] `dailyRollUp` summary layer for all interval types.

## Open questions and risks

**Questions for you**

- Which devices and apps feed your Google account: Fitbit, Pixel Watch, something else syncing into Google Health? Nothing in the briefing says, and the API returns only what reached your Google account. Phase 0's `pairedDevices` call answers it, but it decides how much of the 40-type list will actually be populated.
- Is the account already a Google Account linked to Google Health, or still a legacy Fitbit login? Secondary sources describe Fitbit logins being moved to Google Accounts this year, and the API will not answer for an unlinked account.
- Do you want ongoing sync, or is a one-time backfill the goal? That decides whether Phase 5 happens at all.

**Risks**

| Risk | Why it matters | Mitigation |
| --- | --- | --- |
| New projects may not be admitted | Google said it was "not onboarding new projects" (reported October 13) and the notice later disappeared without an announcement. Google's setup page currently describes creating a new project with no allowlist. | Phase 0 settles it first. Fallback is Health Connect, which needs an Android app, or a Takeout export. |
| Unverified Production may not work with restricted scopes | Google says most scopes are restricted; the 100-user cap is documented but the exact consent behavior for a personal app is not. | Test in Phase 0. Fallback is Testing mode with a weekly re-auth and a Telegram reminder. CASA verification ($500 to $4,500, annual) is not worth it for one user. |
| Refresh token dies silently | Testing tokens last 7 days; Production tokens die after about six months unused or on revoke. | Log expiry, fail loudly on `invalid_grant`, notify through life-db. |
| Data volume | Heart rate at 1-second resolution could reach tens of MB per day uncompressed. The 200-byte-per-point figure above is an estimate. | Phase 2 measures real bytes per day per type before the backfill commits to a plan. |
| Attachment metadata growth | Metadata sits on the parent document, so unsharded parents could hit Cosmos's item size limit. | One document per (type, month). |
| Doc inconsistencies | The reference says `pageSize`, the endpoints guide says `page_size`; filter field names are snake\_case while paths are kebab-case; `v4beta` carries types `v4` lacks. | The Phase 2 probe settles each; keep the API version in every shard header. |
| Moving surface | Scopes, types and channels changed repeatedly since March 2026. | Re-run the probe periodically; store the granted scope list with each run. |
| Privacy | Health data lands in Cosmos and Blob, and index documents are embedded. | Private containers, managed identity, no values on index documents. |
| Gaps are real | Intraday data exists only after a tracker syncs; SpO2 is filtered and sparse; ECG and skin-temperature sensors work on limited devices only. | Record empty and 403/404 results in the `capabilities` document so absence is visible, not assumed. |

**What this plan could not confirm:** whether the onboarding restriction has truly lifted (only a secondary report says so), whether a loopback redirect URI is accepted, whether the upload tools allow caller-chosen attachment IDs, and what history depth your account holds.

## Sources

Google documentation, opened November 17, 2026, unless noted. The Fit migration guide and the Health Connect comparison were read as search-result excerpts, because the Fit page failed to load directly.

- [Google Health API overview](https://developers.google.com/health)
- [Set up Google Cloud and OAuth](https://developers.google.com/health/setup)
- [Scopes](https://developers.google.com/health/scopes)
- [App verification](https://developers.google.com/health/app-verification)
- [Data types](https://developers.google.com/health/data-types)
- [REST reference](https://developers.google.com/health/reference/rest) and [`dataPoints.list`](https://developers.google.com/health/reference/rest/v4/users.dataTypes.dataPoints/list)
- [Endpoints](https://developers.google.com/health/endpoints), [Filter data](https://developers.google.com/health/filters), [Aggregate data](https://developers.google.com/health/aggregate-data)
- [Quotas and rate limits](https://developers.google.com/health/rate-limits)
- [Webhook subscriptions](https://developers.google.com/health/webhooks)
- [Release notes](https://developers.google.com/health/release-notes)
- [Migration guide](https://developers.google.com/health/migration), [API specifications](https://developers.google.com/health/migration/api-specifications), [Data access and authorization](https://developers.google.com/health/migration/data-access)
- [Make your first API call (codelab)](https://developers.google.com/health/codelabs/make-your-first-api-call)
- [Google OAuth 2.0 token expiration rules](https://developers.google.com/identity/protocols/oauth2)
- [Fit migration guide](https://developer.android.com/health-and-fitness/guides/health-connect/migrate/migration-guide) and [Health Connect comparison](https://developer.android.com/health-and-fitness/health-connect/comparison-guide)
- Secondary: [Sahha on the Fitbit shutdown and the onboarding notice](https://sahha.ai/blog/fitbit-api-sunset-migration/), [a developer's Python write-up](https://dev.to/msavas2544/the-fitbit-web-api-was-switched-off-on-2-november-heres-a-python-path-to-the-google-health-api-38kg). These support only the onboarding-notice timeline and the report that the legacy API is off.
