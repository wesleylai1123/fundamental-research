# Investment contracts

## Financial reporting events v1

`financial-research/v1/request.schema.json` and `result.schema.json` define the additive
`FinancialResearchRequestV1` / `FinancialResearchResultV1` worker protocol. The
existing ResearchData contract is unchanged. `scripts/research_data_service.py`
accepts either contract over `--stdio` or `--request FILE --output FILE`.

Every request includes `contract`, `schema_version: "1.0.0"`, `request_id`,
`operation`, `input_hash`, `as_of`, and `payload`. `input_hash` is SHA-256 of the
canonical payload JSON (sorted keys, UTF-8, Unicode preserved, compact comma/colon
separators, no NaN). Result envelopes echo request identity and include `status`
(`succeeded`, `blocked`, `failed`), `result`, `errors`, and `result_hash`. The latter
hashes the **entire response except result_hash**, binding identity and status too.
Invalid envelopes or input hashes raise ValueError (CLI exits 2). Invalid records
produce `blocked` with good records retained, indexed rejection errors, and per
source coverage. A successful normalization does not assert complete market coverage.

Operations:

- `health`: `{}`; returns explicit capabilities and supported official sources.
- `normalize`: `{ "records": [canonical_event_or_official_import], "mode": "historical_replay" }`.
- `sync`: `{ "source_ids": ["twse_monthly_revenue"], "context": { ... }, "mode": "live" }`.

`result` always contains `events`, `sources`, `coverage`, `rejected`, `capabilities`.
The shared `sources` registry contains each original raw document or PDF metadata
reference once, keyed by `raw_sha256`. Text event source metadata uses `raw_text: null`
and opaque `artifact_pointer: "sha256:<hash>"`; PDF references retain their supplied
opaque artifact pointer. For replay, send both `records: result.events`
and `sources: result.sources` to normalize. Standalone canonical inputs may embed
raw evidence directly. Registry content hashes are checked before proofs are used;
the worker never opens artifact pointers as files or fetches reference URLs.
Shared and embedded source entries pass the same metadata/content checks before
registration: public HTTPS hostname, no credentials or fragment, exact RFC3339
retrieval timestamp, at most 4 MiB of UTF-8 text bytes, and a matching content hash.
These checks run even when the hash is already registered. Invalid shared registry
entries reject the request; invalid embedded entries produce indexed record errors
while valid records and evidence remain available.

The aggregate registry budget is **2,000 distinct `raw_sha256` values per request**,
shared across all records and sync sources. `payload.sources` and `result.sources`
each accept at most 2,000 entries, so archives of 2,000 documents support replay.
Embedded source entries, original imports, pointer-only references, and valid sources
retained from rejected records all consume this budget. Repeated hashes consume one
slot. Registration occurs before event ingestion. A new embedded/import source beyond
the budget is not registered and its record is not ingested: the response is `blocked`
with an indexed `SOURCE_CAPACITY_EXCEEDED` error, failed partial coverage, and earlier
valid events/sources retained. Valid sources registered earlier within that rejected
record remain retained and count toward the budget. Oversized or invalid global
`payload.sources` rejects the request before record processing. Clients should batch
larger archives and preserve every blocked/error response; source evidence is never
silently truncated. Independent hard bounds remain 24 MiB per JSON request/result,
depth 32, and 2,000,000 JSON values; exceeding these raises an explicit capacity
`ValueError` (CLI exit 2), without a silently shortened result.
The complete
synthetic canonical input is [synthetic-event.example.json](financial-research/v1/synthetic-event.example.json).
No real issuer data is included in this example. Canonical normalized event keys:

- `kind`: `monthly_revenue`, `quarterly_report`, `annual_report`,
  `investor_conference`, or `preliminary_results`.
- `issuer`: `market` (`TWSE`/`TPEX`), `code`, and either stable `identity` or
  effective `listing_segment: {start,end}`. A ticker alone never identifies an issuer.
- `event_id` and `source_event_id` preserve document/revision identity; `revision`
  carries `kind` (original/amendment/postponement/cancellation) and `supersedes`.
  Preliminary and formal filings retain distinct identities. Across the entire
  normalize request or sync result, repeated event IDs or issuer/kind/period/revision
  source-document identities must describe the same business claims. Exact duplicates
  and acquisition or unrelated snapshot-body refreshes retain one event. Conflicting
  titles, financial values or other business claims quarantine **every** candidate
  for that identity, with indexed source/row errors, retained raw sources, and failed
  partial coverage. Other valid identities remain available. `event_count` counts
  unique events retained from that source record; duplicate candidates add a coverage gap.
- `period: {start,end,label}`, `status` (scheduled/released/cancelled), `title`,
  optional-valued `industry`, and `scheduled: {date,at,certainty}` or null. All
  timestamps require explicit offsets and normalize to UTC; date-only fields are ISO dates.
- `published: {at,date,precision,verified,source_id,locator}` distinguishes precise,
  date-only and unknown publication. Verification requires matching raw source evidence;
  extraction dates and report periods never count as publication evidence.
  The complete decoded locator path must identify an explicit publication field
  (for example `publication`, `published_at`, `published_date`, `公告日期`) or a
  date/time field directly under `publication`/`announcement`/`disclosure`/`release`.
  Nested paths such as `/document/publication/date` remain valid. Ambiguous date
  fields and any path through report-period, extraction, retrieval or snapshot
  metadata are rejected even when the final field happens to say `published_date`.
- `first_seen_at`, `retrieved_at`, `legacy_available_at` (nullable) preserve acquisition
  and pre-existing conservative availability floors.
- `sources`: source ID, HTTPS URL, original content `raw_sha256` (UTF-8 for text), original
  `raw_text` (nullable for pointer-only unverified sources), `media_type`, `retrieved_at`,
  nullable opaque `artifact_pointer`. Payload paths are never opened by the worker.
  Canonical `application/pdf` references preserve the original document byte hash,
  URL and opaque artifact pointer with **only** `raw_text: null`. PDF binary/text
  payloads and parsing are unsupported; page locators (with string `page`) retain
  unverified publication/numeric provenance and never enable trading. Original
  imports still accept only json/csv/html.
- `facts`: metric, nullable finite `value`, `currency`, `unit`, `original` value/currency/unit,
  fact `period`, and `basis` with nature (actual/guidance), period (standalone/ytd),
  scope (consolidated/separate), eps (basic/diluted/not_applicable), assurance
  (preliminary/reviewed/audited), and `accounting_standard` (`TW_IFRS`, `IFRS`,
  `unknown`, or explicit source text). Omitted accounting standard becomes `unknown`;
  downstream models must not mix unknown or differing standards. Missing stays null;
  zero and negative values are retained.
  `proof: {source_id,locator,raw_value,verified}` is checked separately from publication.
  Locators are JSON `pointer`, table `{row,field}`, or unverified `{page,field}`.
  The computed `numeric_verified` and `eligible_for_trading` must not be confused.
- `availability: {historical_at,live_at,selected_at,status,mode}`: historical replay
  uses verified precise publication or next Taipei calendar day 00:00 for date-only
  publication, bounded by the legacy floor. Live additionally uses first_seen_at.
  Unknown or estimated publication stays pending with null availability. `as_of`
  gates trading eligibility without deleting future scheduled events. Actual financial
  periods end before release; guidance may describe future periods. Scheduled and
  cancelled events and guidance are never verified actual trading facts.

Canonical unit conversions are thousand_TWD/million_TWD to TWD and thousand_shares
to shares; TWD/share, percent, ratio remain as stated. Unsupported currency/unit or
inconsistent normalized amounts are rejected. Financial actual EPS requires basic
or diluted basis. This v1 handles TWD financial reporting; it does not infer FX.

Official imports contain `source_id`, `format` (json/csv/html), original `text`,
`raw_sha256`, `url`, `first_seen_at`, `retrieved_at`, and `context`. `context.issuers`
maps company codes to `{identity}` or `{listing_segment}`; caller-supplied basis
fields (`scope`, `currency`, `unit`, `assurance`) must describe the original source.
Each mapping entry contains exactly `identity` or `listing_segment`; reserved or
unknown keys are rejected. Official source market and company code are authoritative.
Source-specific adapters map official header aliases and preserve raw row/field locators.
Raw evidence and metadata belong in ignored `artifacts/`, never committed market data.

Set `context.issuer_codes: ["2330"]` to request a selected issuer scope in sync or
original imports. Rows outside that scope are excluded before identity resolution.
Coverage reports `scope: "selected_issuers"`, `requested_codes`, `missing_codes`,
and `excluded_row_count`. A requested code absent from the source is a blocking
gap. Without this option, `scope: "full_source"` checks every source row and
unmapped legal identities remain explicit row errors. `context.issuers` is still
required for selected codes: sync does not automatically resolve company identity.
Use separate source requests when issuers need different accounting bases or markets.

Bulk source IDs are `twse_monthly_revenue`, `tpex_monthly_revenue`, and
`{twse,tpex}_income_statement_{ci,basi,bd,fh,ins,mim}`. Income statement imports
require explicit `context.basis_period` (standalone/ytd), `scope`, `currency`, `unit`,
and `assurance`. Q4 YTD is an annual report; other statements remain quarterly.
The adapters preserve supported revenue/basic EPS/diluted EPS fields only; unavailable
industry fields must not be synthesized. Monthly and statement snapshot extraction
dates never establish historical publication or first-publication revisions.

The fixed URLs and header aliases were checked against the official
[TWSE metadata](https://openapi.twse.com.tw/v1/swagger.json) and
[TPEX metadata](https://www.tpex.org.tw/openapi/swagger.json). TPEX's actual data
base is `https://www.tpex.org.tw/openapi/v1/`. Network sync uses `requests` with
certificate and hostname verification enabled, fixed registry URLs, public DNS
addresses, no redirects, 4 MiB per response, 3/8-second connect/read timeouts,
15-second streaming deadline per attempt, and at most one retry. Each fetch runs
inside a killable Python subprocess with a
20-second absolute bound covering interpreter startup, every DNS lookup (including
requests' own lookup), all retries, TLS, reads, and parsing. Sync has a shared
30-second work deadline; fetches receive only the remaining budget and conversion
checks that deadline before each row. Completed evidence is retained, incomplete
conversion and unstarted sources return explicit failed/timeout coverage, and no
new work starts after the deadline. This reserves time within the platform client's
45-second process limit for validation, hashes and response serialization. Blocked
resolver calls run only in workers that are killed and reaped, so they cannot keep
the CLI alive after a timeout. `requests` uses its
established CA bundle, avoiding Python 3.14's stricter urllib certificate-profile
interoperability issue observed with these exchanges on Windows. No TLS checks
are disabled. Both `requests` and Windows timezone data are declared in the
minimal worker requirements.

Conference/preliminary bulk sync IDs `{twse,tpex}_{investor_conference,preliminary_results}`
are explicitly unavailable. They block sync only when requested; health always lists
these capabilities gaps. Their MOPS original-import adapters are
`mops_investor_conference` (official `/mops/web/t100sb07_1` tables) and
`mops_preliminary_results` (`/mops/web/t05st01` disclosures), with `context.market`,
`context.period`, and explicit fact basis. Supported original aliases include
`公司代號`/`公司代碼`, `主旨`/`標題`, `發言日期`/`公告日期`/`發布日期`, and
`召開法人說明會日期`/`法人說明會日期`/`召開日期`. ROC dates are accepted only
through these source adapters. Original flat JSON/CSV/HTML tables retain raw evidence.
Document IDs use an official serial (`序號`/`公告序號`/`SourceEventID`) where present,
otherwise explicit publication/scheduled date and time identifiers. A report period,
title, changing numerical value, retrieval time or snapshot hash alone cannot identify
a disclosure document. Missing identifiers or unresolved same-identifier collisions
are rejected explicitly, retaining the original raw source. Different release dates
remain distinct; ordinary snapshot refreshes retain stable business event IDs.
Merged/nested HTML tables are rejected with layout errors. Free-text/PDF financial
claims are retained in raw evidence, not guessed as numerical fields. For corporate
IR documents or unsupported table layouts, supply a canonical event and explicit
numeric/publication locators. Page-only pointers remain unverified. Canonical
reference URLs may identify public corporate IR HTTPS hosts; they are never fetched.
This is a deliberate coverage limitation, not complete historical calendar coverage.

This repository is the canonical owner of `ResearchSignalV1`.

- A signal is point-in-time data: consumers must align on `available_at`, never on the report period alone.
- `lineage.input_snapshot_id` and `lineage.commit_sha` make every signal reproducible.
- `is_estimate` distinguishes inferred attribution from reported facts.
- Breaking changes require a new versioned directory. Do not import Python modules across repositories.

Validate locally:

```bash
pip install "jsonschema>=4.23,<5" "rfc3339-validator==0.1.4"
python contract_tests/validate_contracts.py --report artifacts/contract-compatibility.html
```

`invest_backtest` keeps a consumer snapshot of this schema and consumes JSON artifacts only.

## Monthly revenue research signal export

Export the latest eligible monthly revenue year-over-year observation for each requested company:

```bash
python scripts/export_research_signals.py \
  --input path/to/mops_abf_monthly_revenue_history.csv \
  --snapshot-acquired-at 2026-10-04T00:00:00+00:00 \
  --as-of 2026-10-04T00:00:00+00:00 \
  --commit-sha 0123456789abcdef0123456789abcdef01234567 \
  --output path/to/research-signals.json
```

The default `--stock-ids` are `3037 3189 8046`; pass another list to override them. The command writes a `ResearchSignalV1` JSON array and a sibling `research-signals.manifest.json`. The manifest contains the original CSV's SHA-256, source URLs, publication methods, skipped-row counts, and quality warnings. Both timestamps must include a timezone, and `--as-of` must be at or after acquisition.

Each signal uses the reported monthly `yoy_pct`, the month's calendar start and end, and `available_at = max(published_at, snapshot_acquired_at)`. A past publication date never makes newly acquired historical data available before acquisition. Rows published after `--as-of`, unreviewed rows, and candidate values are excluded. Every requested company must have an eligible row. Signals are ranked by descending YoY, then entity ID. A regulatory-deadline proxy publication time sets `is_estimate: true`, reduces provenance confidence, and adds `PROXY_PUBLICATION_TIME` to the manifest. Confidence describes source timing and provenance, not predictive accuracy. This export makes no forecast or efficacy claim.

`source_url` must be an HTTP(S) URL with a host. `knowledge_time_method` must be `regulatory_deadline_proxy`, `source_reported`, or `actual_publication_time`; unknown methods are rejected instead of being assigned direct-publication confidence.

Output paths are checked before writing. If replacing the manifest fails, the
exporter restores the prior signal file or removes a newly created signal file,
so a failed export does not leave a successful partial pair.

Timestamp inputs require RFC3339 syntax and a valid hour/minute timezone offset.
Signal availability is serialized in UTC. Include the RFC3339 validation
dependency above when checking schema date-time formats.
