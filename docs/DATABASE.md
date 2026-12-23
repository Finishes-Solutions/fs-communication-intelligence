# Database Design

Status: schema in [`db/migrations`](../db/migrations): `0001_foundation.sql` (source-neutral), `0002_email.sql` (email extension), then `0003`–`0011` (processing, project risk, operations, attachment originals, signature images, label feedback, action people, properties and entities, longer backfill). CI applies them to PostgreSQL 18 + pgvector 0.8.2 on every pull request and runs the behavior checks in [`db/tests`](../db/tests). They have not been applied to any Azure database.

Related: [Function Apps](FUNCTION_APPS.md) · [Search and Agents](SEARCH_AND_AGENTS.md) · [Email Deduplication](EMAIL_DEDUPLICATION.md)

## 1. Role of the Database

PostgreSQL (Azure Database for PostgreSQL Flexible Server) is authoritative for records, versions, permissions, execution state and audit. **For the first release it is also the search index** (pgvector + full-text search; [ADR-012](ARCHITECTURE_DECISIONS.md#adr-012-postgresql-search-for-the-first-release)). Blob storage holds raw provider payloads. Everything searchable can be rebuilt from Blob + SQL.

Everything lives in schema `ci`. The foundation is source-neutral: email, Teams and any later source share it. Email-only details live in the `email_*` extension tables (§9), and no email-only column is mandatory in the shared tables.

## 2. Entity Overview

```mermaid
erDiagram
  source_connections ||--o{ source_scopes : has
  corpora ||--o{ source_scopes : "captured into"
  corpora ||--o{ access_grants : "readable by"
  source_connections ||--o{ communications : owns
  communications ||--o{ communication_scopes : "reached via"
  source_scopes ||--o{ communication_scopes : ""
  communications ||--o{ communication_versions : revisions
  communications |o--|| communication_versions : "active_version_id"
  communication_versions ||--o{ transcript_segments : ""
  communication_versions ||--o{ chunks : ""
  communication_versions ||--o{ artifacts : ""
  communication_versions ||--o{ policy_decisions : ""
  communications ||--o{ communication_participants : ""
  participants ||--o{ communication_participants : ""
  communications ||--o{ relationships : links
```

| Group | Tables |
|---|---|
| Control | `datasets`, `runtime_config`, `source_connections`, `source_scopes`, `corpora`, `access_grants`, `exclusions`, `schema_migrations` |
| Evidence | `communications`, `communication_scopes`, `communication_versions`, `participants`, `communication_participants`, `artifacts`, `transcript_segments`, `chunks`, `relationships`, `tombstones` |
| Execution | `jobs`, `checkpoints`, `rate_budgets`, `webhook_receipts`, `outbox` |
| Governance | `policy_decisions`, `audit_events` |
| Email extension | `email_mailboxes`, `email_messages`, `email_attachments` |
| Processing (0003) | `version_texts` (body and extracted attachment text), `classification_runs`, `classification_labels`; views `published_texts`, `published_classifications`, `published_email_attachments`, `coverage_counts` |
| Retrieval surface | Views `published_communications`, `published_chunks`, `published_segments`, `published_participants`, `published_email_messages`, `published_email_attachment_coverage` |

## 3. Identity Rules

- **Communication identity:** `(dataset_key, connection_id, native_id)`. `connection_id` fixes the provider and account.
- **Scope is a relationship, not part of identity.** Graph immutable IDs are per-mailbox, so each mailbox copy of an email is its own communication with one `communication_scopes` row, as [ADR-003](ARCHITECTURE_DECISIONS.md#adr-003-an-occurrence-is-distinct-from-a-conversation) requires. Copies are correlated by Internet Message-ID plus a verified content fingerprint and collapsed in results after authorization; permissions are never combined. A source whose items are shared across scopes may link one communication to several scopes.
- **The same item from two sources** (for example a meeting in Teams and in another recorder) is two communications linked by a `relationships` row, with provenance. They are never merged.
- **Datasets:** `test` and `production` rows never mix. A test record is not promoted to production; production capture re-fetches it.

## 4. Versions and the Publication Fence

Each processed source revision, under one processing profile, is a `communication_versions` row:

```
fetched → normalized → screened → embedded → published → superseded
                    ↘ held / rejected (reason code required)
any → failed (retryable via job) · published → withdrawn
```

`profile` records the normalizer, chunker, embedding model/dimensions and policy versions. Changing any of them creates a new version on reprocessing, rather than mutating published rows.

**Publication is one transaction:** set the new version `published`, set the prior active version `superseded`, and point `communications.active_version_id` at the new version. The foreign key is `DEFERRABLE`, so the order inside the transaction doesn't matter. Search reads only `published_*` views, which require the following (a sketch of these filters follows the list):

- `communications.active_version_id = chunk.version_id`, the version state `published` and `lifecycle_state = 'active'`;
- the communication's dataset equals `active_dataset()` (none when paused);
- at least one linked scope is `enrolled`, approved for that dataset, and has no active `scope` exclusion;
- no active `item` exclusion, no participant matching an active `participant_address` or `participant_domain` exclusion, and no tombstone.

**Scopes and exclusions.** `source_scopes.scope_state` records what inventory observed (`packages/ci_email/inventory.py`: reachable user/shared mailbox → `enrolled`, active scope exclusion or room/equipment mailbox → `excluded_by_rule`, Graph 403 → `no_exchange_access`, 404 → `no_mailbox`; `not_approved` is only the default before the first probe) (`enrolled`, `excluded_by_rule`, `not_approved`, `no_exchange_access`, `no_mailbox`, `paused`); ingestion can write it but cannot change the `test_approved`/`production_approved` flags, which are operator decisions. `exclusions` has four kinds: `item`, `scope` (for example a whole mailbox), `participant_address` and `participant_domain` (stored lowercase, without `@`). Exclusions are revocable (`revoked_at`), are checked at capture before content is staged, and are enforced again by the views, so an exclusion added later hides evidence already indexed. Excluding a mailbox does not hide that person's mail in other mailboxes; a participant exclusion does.

Partially written chunks for an unpublished version are therefore never visible. Withdrawal works by inserting a tombstone or exclusion first, which hides the item at once, then purging.

## 5. Durable Jobs

The queue is PostgreSQL, as [ADR-002](ARCHITECTURE_DECISIONS.md#adr-002-sql-is-authoritative-search-is-rebuildable) specifies.

```sql
-- Admit (webhook, reconcile, backfill); duplicates collapse on jobs_open_dedupe
INSERT INTO ci.jobs (dataset_key, config_revision, job_type, dedupe_key, payload, priority)
VALUES ($1, $2, 'email_fetch', $3, $4, $5)
ON CONFLICT DO NOTHING;

-- Claim
WITH next AS (
  SELECT id FROM ci.jobs
  WHERE state = 'queued' AND run_after <= now()
  ORDER BY priority, run_after
  FOR UPDATE SKIP LOCKED LIMIT $1)
UPDATE ci.jobs j SET state = 'leased', lease_owner = $2,
       lease_expires_at = now() + interval '5 minutes', attempts = attempts + 1, updated_at = now()
FROM next WHERE j.id = next.id
RETURNING j.*;

-- Recover expired leases (maintenance)
UPDATE ci.jobs SET state = CASE WHEN attempts >= max_attempts THEN 'dead' ELSE 'queued' END,
       lease_owner = NULL, lease_expires_at = NULL, run_after = now(), updated_at = now()
WHERE state = 'leased' AND lease_expires_at < now();
```

Completion updates `state` only `WHERE id = $1 AND lease_owner = $2`. A worker that lost its lease cannot overwrite another worker's result. Payloads carry identifiers only, never message content.

**Rate budget** (shared across webhook fetches, reconcile and backfill; tested locally):

```sql
UPDATE ci.rate_budgets SET
  window_start = CASE WHEN now() >= window_start + make_interval(secs => window_seconds) THEN now() ELSE window_start END,
  used         = CASE WHEN now() >= window_start + make_interval(secs => window_seconds) THEN 1 ELSE used + 1 END
WHERE connection_id = $1
  AND (now() >= window_start + make_interval(secs => window_seconds)
       OR used + 1 <= max_requests - CASE WHEN $2 = 'backfill' THEN reserve_for_live ELSE 0 END)
RETURNING used;   -- no row returned = wait for the next window
```

## 6. Database Roles

| Role | Used by | Can | Cannot |
|---|---|---|---|
| `ci_ingest` | Ingestion app | Read all; write evidence, email metadata, jobs, checkpoints, budgets, decisions; record observed scope state; append audit | Change mode, scope approvals, reader grants or exclusions |
| `ci_search` | Search app | Read `published_*` views, `access_grants`, `corpora`, `runtime_config`; append audit | Read base tables (`chunks`, `email_messages`, …), so it can never see unpublished, excluded or tombstoned content |
| `ci_operator` | `admin_mode` function and administrators | Manage mode, connections, scopes, corpora, grants, exclusions and budgets; read the audit log (migration 0044) | Read evidence content |
| Migration principal | GitHub migration job | Own the schema | Be used at runtime |

In Azure, each managed identity is created as a database principal with `pgaadauth_create_principal` and then granted membership in its role. The local checks confirm the denials above.

## 7. Where Content Lives

| Data | Location | Why |
|---|---|---|
| Raw Graph message JSON | Private Blob, `raw/email/<dataset>/<mailbox>/<id>/<revision>.json` | Rebuild and audit source; not queried |
| Message metadata | `email_messages`, `email_attachments` (metadata only in E1) | Citations, dedup, coverage |
| Chunk text and embeddings | `chunks.display_text`, `chunks.embedding vector(1536)`, `chunks.tsv` | Search |
| Knowledge base | `kg_entities` (one row per property, organization, person or term), `kg_mentions` and `kg_relations` (per published version), read through `published_kg_mentions` / `published_kg_relations` (`0016_knowledge.sql`, `docs/KNOWLEDGE.md`) | Profiles and facts learned from email, computed per caller from authorized mail |
| Risk ratings | `risk_ratings` (one per published version marked `project_risk`: AI impact, likelihood, reason, input hash, model), read through `published_risk_ratings` (`0017_risk_ratings.sql`) | The Risk page's 3x3 matrix; uncalibrated AI proposals |
| Fast label lookup | `published_labelled(labels, since, until)` (`0021_fast_label_lookup.sql`): a `SECURITY DEFINER` function from the partial index `classification_labels_yes` to the published emails whose latest classification says yes to any of the labels, with the columns the `published_*` views show; authorization is applied by the caller | The Risk page reads it once per load instead of building every email's label lists through `published_classifications` (timed out at about 100,000 emails; 0.6 s for 30 days on the same synthetic data) |
| Fast lists, counts and search | `0031_fast_windows.sql`, `SECURITY DEFINER` functions returning only published, active emails and chunks, as the `published_*` views show them: `published_window(since, until, ids, conversation, in_mailbox, from_address, property_like, entity_like)` (the emails of a period, by id or of one conversation, with the columns `published_labelled` returns, the caller's filters applied before the label lists are built); `published_ids(since, until)` (ids, corpus, date and mailbox only); `published_nearest` / `published_lexical` (the 200 nearest chunks from the vector index and the 200 best keyword matches, each checked against `published_communications` one by one); `published_nearest_in` / `published_lexical_in` (the same ranking, exact, within a list of emails); `published_chunk_rows` (the text of the chunks a search shows). Authorization (`ci_retrieval.search._AUTH`) and filters are applied by the caller before ranking | Filters were an `EXISTS` on a view per email and reports built every email's label lists; joining a few chunks to `published_chunks` evaluated every email. Measured 2026-11-13 on 300,000 synthetic emails (local, 4 cores): `email_stats` 5 to 73 s became 0.8 to 8 s (30 days: about 1 s), `search_email` 3 to 15 s became 0.1 to 4 s, the Messages list 3.9 s became 0.3 s. `tests/db/test_fast_reads.py` checks the answers equal the views' for every kind of reader. Not measured on the Azure server |
| Files page | `published_files(since, until, text_query)` (`0032_files.sql`): a `SECURITY DEFINER` function returning the attachments of published, active emails in a period, without signature images (inline, or skipped by extraction), with the email's date, subject, mailbox, sender and AI property and entity names, a `file_key` (SHA-256, else message and file name) and the short `attachment_id`; with `text_query`, only attachments whose extracted text matches it (full text). Authorization (`_AUTH`) is applied by the caller | The console's Files page (`ci_retrieval.files`): newest files, folders by project, company, legal entity, sender, mailbox, file type or month, search by name or by text inside. About 2 s for a year on the 300,000-email synthetic copy (75,000 attachments); not measured in Azure |
| Agent download links | `file_link_keys` (one row) with `file_link_key()` for `ci_search` and `rotate_file_link_key()` for `ci_operator` (`0033_file_links.sql`); the key is made in the database from two random UUIDs | The search app signs short-lived links (`ci_retrieval.file_links`) and the admin console checks them at `/dl/<link>`, so no secret is shared between the two apps. `ci_search` reading the key adds no reach: it can already read every published email and file; links are re-checked at download against the reader they were made for |
| Policy decisions by version | Index `policy_decisions_version` on `policy_decisions (version_id, check_name)` (`0037_policy_decisions_version.sql`) | Processing asks for one version's decisions for every email (the pre-filter's operator override, requeueing skipped or re-screened mail, the delete before a version is processed again) and deleting a version cascades to them. The table had no index on `version_id`, so each of these read the whole table: 2.2 million rows and 1.3 million sequential scans on the dev server on 2026-11-18. A plain `CREATE INDEX` with a 30-second `lock_timeout`; on a server that is processing mail, see `docs/DEPLOY_AZURE.md` "Processing speed" before applying. Tested on the fixtures (the lookup's plan uses the index); the gain on the real table is not measured |
| Stored counts | `ops_counts` (`0038_ops_counts.sql`): one row per counting view (`versions`, `failures`, `labels`, `extraction`, `originals`, `coverage`) with that view's rows as a JSON array, when they were counted, and for `coverage` the dataset counted. `refresh_ops_counts(min_age, changed)` (`SECURITY DEFINER`, `search_path` ending in `pg_temp`, `lock_timeout` 5 s) recounts all six in one transaction; it returns false without waiting when another session is recounting (an advisory lock), and without counting when the six rows exist, the mode has not changed, and either they are younger than `min_age` (default 5 minutes, never less than 1 minute) or no `ops_runs` row finished after them and `changed` (default false) is not set. `coverage_snapshot` (a `security_barrier` view) shows the coverage row only while it is for the active dataset. `ci_operator` reads the table, `ci_search` reads `coverage_snapshot` only, `ci_ingest` may only call the function | The console Overview and the coverage block of search results counted whole tables on every load (`ops_version_states`, `ops_failures`, `ops_label_counts`, `ops_extraction_counts`, `ops_original_counts`, `coverage_counts`). The ingestion app calls the function on every scheduler and processing tick and after each backfill window, with a 3-minute statement limit; the CLI's `ci capture` and `ci process`, which record no run, pass `changed`. An idle call counts nothing. Nothing writes the table per email. Counts and codes only, no ids and no content. The migration fills nothing: with the table empty, or without the migration, the code reads the live views as before. The six views are unchanged and a later migration that changes one needs no change here. The function runs as the migrating login, which must be able to read the six views (tested locally with a non-superuser; not verified in Azure) |
| Keyword table | `chunk_terms` (`0040_keyword_terms.sql`): one row per chunk with its `tsv` kept in the row (`STORAGE MAIN`, `toast_tuple_target = 8160`), email id, version, whether it is attachment text and the email's date; GIN index `chunk_terms_tsv`; filled by statement triggers on `chunks` and, for chunks that existed before, by `scripts/keyword_table.py build`. `chunk_terms_state` (one row): `ready` (keyword search reads the table), `score_limit` (default 20,000), `copied_through`. `published_lexical` / `published_lexical_in` rank from it when ready | `chunks.tsv` lives in the chunks table's TOAST storage (39 GB on the dev server, with the text and embeddings), so ranking matches read one scattered TOAST entry each: on 2026-11-18 (E16ds_v5, 4.95 million chunks) finding the 16,016 matches for "retainage" took 1.1 s and ranking them did not finish in 120 s. A term with more than `score_limit` matches is ranked among its newest matches only. `tests/db/test_keyword_terms.py` checks the answers equal the chunks table's |
| Own copies and short periods | `own_copy_links(ids, address)` (`0042_own_copies_and_periods.sql`): a `SECURITY DEFINER` function, `ci_search` only, giving for each listed published email the link of the published copy in one mailbox (the signed-in reader's own). It goes listed emails -> Message-IDs -> copies in that mailbox, then checks "published". The same migration makes `published_window` read the ids first (`published_ids`) for a period of up to 31 days with both ends. |
| Knowledge lookup | `kg_spellings` (`0043_knowledge_lookup.sql`): each way an entry was written, once, kept by a statement trigger on `kg_mentions` (a superset: spellings stay after their mentions are deleted; no role reads it). `published_kg_mentions_matching(q, kinds, since)`: `SECURITY DEFINER`, `ci_search` only, the published mentions of every entry whose spelling, address or display name contains `q`; the caller applies grants and the name match. |
| A list page | `published_page(since, until, in_mailbox, from_address, row_limit)` (`0039_published_page.sql`): a `SECURITY DEFINER` function (`search_path` ending in `pg_temp`) that picks the newest `row_limit` (1 to 20,000) published, active emails matching the period, mailbox and sender, newest first, and returns their `published_window` rows (same columns). Authorization (`_AUTH`) and the other filters are applied by the caller in the same statement | Lists (`ci_retrieval.search._listing_rows_paged`) read the newest `max(200, 3 x need)` emails instead of every email of the period, once (once per look-back period with a mailbox filter). When those do not fill the reader's page, the list reads through `published_window` as before: a narrow list (a rare label, one person's action items) costs today's cost plus at most one read of `max(200, 3 x need)` rows. Risk-only readers, readers whose only access is their own mailbox, readers with reader limits and property or entity filters skip the paged read and cost exactly today's (`_paged_skipped`). Same answers in tests on the fixtures; timings not measured |
| Fast knowledge reads | `published_kg_mentions_of(roots, near, kinds, since)`, `published_kg_relations_of(roots)` and `published_label_hits(ids, labels)` (`0022_fast_knowledge.sql`): `SECURITY DEFINER` functions that find an entry's emails through the indexes (new: `communications_active_version`, `kg_entities_root`) and then check those emails against `published_communications`, returning the same rows as `published_kg_mentions`/`published_kg_relations` plus the message identity and sender; authorization is applied by the caller (`ci_retrieval.knowledge`) | Through the views, "mentions of entry X" could not use an index, so each of the 6–10 queries behind one Knowledge page read every mention of every published email. The code falls back to the views until the migration is applied, with the same answers (`test_fast_and_view_paths_agree`) |
| Learning from Label Review | `ops_settings.review_examples` (`0023_learn_from_reviews.sql`, default 6, 0 to 12) and `SELECT` on `label_feedback` for `ci_ingest` | Processing shows the classifier that many reviewed, published emails with the reviewer's answers as examples (`ci_email.review_examples`); thresholds are not changed |
| Backfill plans | `ops_backfill_windows` (`0025_backfill_windows.sql`): a period cut into windows of at most 93 days with states pending, running, done, failed, cancelled; `ops_runs.trigger` gains `backfill` | `ci backfill plan` creates the windows (operator); the ingestion app claims the newest pending one (`FOR UPDATE SKIP LOCKED`), captures it as one run and marks it done; a window whose run was closed as stale goes back to pending. Dates, states, counts and codes only |
| Resolved action items | `action_resolutions` (`0026_action_resolutions.sql`): one row per published action item that got a reply: status resolved / in_progress / open, confidence, reason, the resolving communication, `checked_through` (newest reply seen), input hash, model; view `published_action_resolutions` for `ci_search` | `ci_email.resolutions` checks items whose newest reply is newer than `checked_through` and that are not resolved; `list_actionable` adds `status`/`resolution_ai` and filters by status; the resolving email is named only when the reader may read it. AI proposals |
| Email date range | view `ops_email_range` (`0028_email_date_range.sql`): received date of the oldest and newest stored email in the active dataset (two index lookups on `communications_occurred`), for `ci_operator` | Admin console Overview tiles **Latest Email** / **Oldest Email**; counts every captured mailbox copy, processed or not. Timestamps only |
| Console pages per person | `console_pages` (`0059_console_pages.sql`): per Entra object id, the optional console pages that person may open; no row = every read-only page. `ci_operator` only | The console server checks it on every call that serves an optional page (`ci_admin.pages`); it narrows pages, never which records a person may read |
| Risk-only access | `reader_risk_fields` (`0029_risk_only_access.sql`): per sign-in address, which fields of each risk email a `Communications.Reader.Risks` account is shown (date, property, category, summary, rating, sender_domain, subject, sender, documents); no row = counts only. `ci.risk_fields(reader)` (SECURITY DEFINER) gives `ci_search` the caller's own row only | Risk-only callers are narrowed to published `project_risk` emails in `_AUTH` for every query; `ci_retrieval.risk_access` cuts answers to the chosen fields and never returns links or email text |
| Mail rules | `mail_rules` (`0030_mail_rules.sql`): subject contains + optional sender, effect `quiet` or `skip`; `classification_labels.muted_from` and `action_routes.muted_from` hold the AI's original decision while a quiet rule applies. `ci.apply_mail_rules(version)` (SECURITY DEFINER) mutes matching emails and restores those that no longer match; `ci.mail_rule_for`, `ci.mail_rule_matches` | Quiet: searchable, but not a risk or action item anywhere, because the labels every list reads are set to no. Skip: `ci_email.process` records `not_indexed` / `operator_rule` with no paid call |
| Logs, jobs | Identifiers, counts and reason codes only | Content-free by rule |
| Audit (`audit_events`) | Identifiers, counts and reason codes; since migration 0044 also the caller's address and what was asked (search words and other arguments) | The arguments are emptied after `AUDIT_REQUEST_DAYS` (default 90); readable by `ci_operator` for the console's Activity page |

**Sizing:** company-wide email will reach hundreds of thousands to millions of chunks, at about 6 KB per 1536-dimension embedding. The HNSW index and `hnsw.iterative_scan = relaxed_order` (pgvector 0.8) are what keep permission-filtered queries returning full pages; the search app sets it per session, and an acceptance test lands with the search PR. Size the server from measured pilot volume.

## 8. Retention and Purge

Maintenance purges `superseded` and `withdrawn` versions' chunks, segments and Blobs after a grace period (proposed 7 days, to allow rollback). Tombstones are kept for as long as the source may be replayed or restored. Backups follow the Flexible Server retention setting; deleting live rows does not remove backup copies immediately. Retention periods are open decision D-R1; there is no automatic deletion until they are set.

## 9. How Email and Teams Extend This

- **Email (`0002_email.sql`):** each mailbox copy is a `communications` row (`kind = 'email'`) with an `email_messages` row (mailbox, Internet Message-ID exactly as delivered, conversation, received/sent times, direction, content fingerprint) indexed by `(mailbox_scope_id, received_at)`. `email_mailboxes` holds the inventory (primary SMTP address, recipient type). `email_attachments` holds per-version attachment metadata and its status under `ATTACHMENT_UNSUPPORTED_POLICY`. PDF extraction (E2) adds states and uses `chunks.chunk_kind = 'pdf_page'`.
- **Teams:** `kind = 'chat_message' | 'channel_message' | 'meeting'`, with scopes of `teams_chat`/`teams_channel`, and `chat_context` chunks. Its ACLs probably need per-communication grants rather than one corpus. That is an additive `access_grants` target, planned during Teams discovery.

## 10. Open Items

- Replace `pgcrypto` if the server image provides `gen_random_uuid()` natively (PostgreSQL 13+ does, so it is only kept for safety).
- Confirm pgvector 0.8.2 on the provisioned Azure Flexible Server (the `azure.extensions` allowlist).
- Classification proposals (model, policy version, input hash, per-label probability, decision) arrive with the processing PR as a new migration.

## 11. Migrations

Run `python db/migrate.py status` or `apply` with the standard `PG*` environment variables. Each `NNNN_name.sql` file runs in one transaction together with its `ci.schema_migrations` row, so files must not contain `BEGIN`/`COMMIT`. The runner refuses to continue if an applied file's checksum has changed: never edit an applied migration, add a new one. `python db/run_checks.py` applies everything to a throwaway database for each check file and also tests the ledger; it drops cluster-wide roles, so give it a server of its own. SQL goes to psql on standard input, and `CI_PSQL` can name a psql inside a container (`make migrate` uses the local stack's), so no local psql install is needed. Python database tests (`tests/db`) create and migrate their own `ci_pytest` database.
