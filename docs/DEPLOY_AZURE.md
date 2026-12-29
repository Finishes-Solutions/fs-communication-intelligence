# Deploy to Azure (dev): Function Apps, GitHub Actions, hosted MCP

This replaces the laptop-certificate route in [RUN_24H_TEST.md](RUN_24H_TEST.md). Mail is read by the **ingestion managed identity** (`id-fs-ci-ingestion-dev`) inside Azure, and the MCP endpoint is hosted, so Claude, ChatGPT and Copilot Studio can reach it with each person's own Microsoft sign-in.

```
Graph (Exchange RBAC) -> func-fs-ci-ing-dev-1026  --(ci_ingest)-->  PostgreSQL psql-fs-ci-dev-1026b
   capture (hourly)        process (every 5 min)                         |
                                                               (ci_search, read-only views)
Claude / ChatGPT / Copilot Studio --Entra sign-in--> func-fs-ci-srch-dev-1026 /mcp
```

Status: every piece is tested against the synthetic tenant, including the hosted endpoint, the Azure Functions adapter, and least-privilege identities on a simulated Azure database. **Nothing has run in Azure, Entra, Exchange or the agent platforms yet.** "Check" lines tell you what success looks like at each step; if one fails, send me the error text (never secrets or email content).

Work in **Azure Cloud Shell → Bash** (portal.azure.com, `>_`). It already has `az`, `git`, `make`, `psql` and `python3`, and it's inside Azure, so it can reach the database once step 3 opens it to Azure services.

Select the subscription that holds the `fs-communication-intelligence` resource group (every script uses the current one):

```bash
az account set --subscription "Finishes 3.0 Azure Subscription" && az group show -n fs-communication-intelligence --query name -o tsv
```

```bash
git clone https://github.com/Finishes-Solutions/fs-communication-intelligence.git && cd fs-communication-intelligence && git checkout matthew/nice-lovelace-4sqyit
```

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh && source ~/.bashrc && uv sync
```

## 1. Mail access for the ingestion identity (start first: up to ~2 hours to apply)

```bash
bash scripts/azure/3-mail-access.sh
```

Check: `Graph User.Read.All -> id-fs-ci-ingestion-dev: ok`, then it prints Exchange PowerShell commands with the IDs filled in. Switch Cloud Shell to **PowerShell** and run them, after tagging any mailbox that must stay out with `CustomAttribute15 = FS-CI-Exclude`. Check: `Test-ServicePrincipalAuthorization` shows `InScope : True`.

If you created the laptop-test app ("FS CI Email Ingestion Test") from RUN_24H_TEST.md, you don't need it now. Delete it and its role assignment (RUN_24H_TEST.md §7).

## 2. Model deployments

In `aoai-fs-ci-dev-1026` → **Go to Azure AI Foundry portal** → **Deployments**: deploy `text-embedding-3-large` (name it exactly that) and a chat model with structured outputs, such as `gpt-4.1-mini`. Note the chat deployment name.

## 3. Function Apps, Azure roles and GitHub connection

```bash
CHAT_DEPLOYMENT=gpt-4.1-mini bash scripts/azure/1-function-apps.sh
```

This creates `func-fs-ci-ing-dev-1026` and `func-fs-ci-srch-dev-1026` (Flex Consumption, Python 3.14) on the existing identities and storage accounts. It sets their app settings with **capture and processing off**, grants each identity only its AI-service and storage roles, adds a PostgreSQL firewall rule for Azure services, and connects GitHub (federated credential + deploy role). It ends by printing six values for GitHub.

If `az functionapp create` rejects a flag or Python 3.14, send me the message. Flex Consumption options change; the fix is usually a one-line edit.

**Security note.** The "Azure services" firewall rule accepts connections from any Azure-hosted source, though each still needs a valid Entra login to this server. It's acceptable for dev. Production uses private networking (ADR-011).

## 4. GitHub: environment and secrets

GitHub → repository → **Settings → Environments → New environment** `development`:
- **Deployment branches:** *Selected branches* → `main`.
- **Environment secrets:** the six values printed in step 3: `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`, `INGESTION_FUNCTION_APP`, `SEARCH_FUNCTION_APP`, `SEARCH_PUBLIC_URL`. They're IDs, not passwords. They're stored as secrets so this public repo's logs mask them.

The deploy workflow (`.github/workflows/deploy-dev.yml`) runs when this branch is merged to `main`, and later from **Actions → Deploy (development) → Run workflow**. GitHub only offers "Run workflow" once the file is on `main`, so the first deployment happens at the merge. Check: the run ends with `OAuth metadata: ok`.

## 5. Database

Create `local/azure-dev.env`. On a Mac with the Azure CLI signed in, `make azure-env` writes it (and leaves an existing one alone). Or by hand (Cloud Shell):

```bash
cat > local/azure-dev.env <<EOF
DEPLOYMENT_ENVIRONMENT=development
DATABASE_AUTH=entra
PGHOST=psql-fs-ci-dev-1026b.postgres.database.azure.com
PGPORT=5432
PGUSER=$(az ad signed-in-user show --query userPrincipalName -o tsv)
PGDATABASE=ci
PGSSLMODE=require
GRAPH_TENANT_ID=$(az account show --query tenantId -o tsv)
AUTH_MODE=entra
EOF
```

Make yourself the server's Entra admin and allow the extensions (both are one-time; the portal equivalents are **Security → Authentication** and **Server parameters → azure.extensions**):

```bash
az postgres flexible-server microsoft-entra-admin create -g fs-communication-intelligence -s psql-fs-ci-dev-1026b --display-name "$(az ad signed-in-user show --query userPrincipalName -o tsv)" --object-id "$(az ad signed-in-user show --query id -o tsv)"
```

```bash
az postgres flexible-server parameter set -g fs-communication-intelligence -s psql-fs-ci-dev-1026b --name azure.extensions --value VECTOR,PGCRYPTO
```

Apply the schema, then create the two identities' database logins:

```bash
make azure-migrate AZ_PSQL=psql && make azure-db-principals AZ_PSQL=psql
```

If Cloud Shell has no `psql`, run these two `make` commands from your Mac instead (Docker running, same `local/azure-dev.env`, without `AZ_PSQL=psql`). Check: `pgvector 0.8.x`, then a table listing `id-fs-ci-ingestion-dev | ci_ingest` and `id-fs-ci-search-dev | ci_search`. Register the tenant:

```bash
alias ci='uv run --env-file local/azure-dev.env ci' && ci tenant init
```

## 6. Search API sign-in (Entra) and who may read

```bash
READERS="matthews@finishessolutions.com chuckc@finishesetc.net" bash scripts/azure/2-search-api-entra.sh
```

This registers the search API (scope `Communications.Search`, app roles `Communications.Reader.All` / `.Own`, assignment required). It gives each address in `READERS` the **Reader.All** role, which means **all enrolled company mail**; use `.Own` in the portal for someone who should only see their own mailbox. It also creates one client app each for Claude, ChatGPT and Copilot Studio, and points the search Function App at the API.

It prints the connector settings and each platform's client ID. It writes **a new client secret per platform** to `~/fs-ci-mcp-client-secrets.txt`, readable only by you, and invalidates the previous secrets. Paste each secret straight into its platform's connector screen, then delete the file. Never paste a secret into chat, email or GitHub; if one leaks, rerun the script to rotate them all. Consent is granted through Microsoft Graph, because `az ad app permission admin-consent` doesn't accept Cloud Shell's sign-in.

## 7. First run: the last 24 hours

The ingestion app checks every 5 minutes whether a capture is due. The schedule lives in the database (table `ops_settings`; change it in the admin console, §12, or with `ci schedule`) and starts **off**. The app settings `CAPTURE_ENABLED` and `PROCESSING_ENABLED` are hard off switches above it. Turn the app switch on:

```bash
az functionapp config appsettings set -g fs-communication-intelligence -n func-fs-ci-ing-dev-1026 --settings CAPTURE_ENABLED=true -o none
```

Ask for one capture of the last 24 hours. It starts at the next 5-minute tick. With nothing approved yet, it only records the mailbox list and refuses to capture:

```bash
ci run-capture --hours 24
```

Wait about 5 minutes, then review every mailbox. Mailboxes outside the Exchange scope show `no_exchange_access`.

```bash
ci scope list
```

Keep anyone out, then approve the rest:

```bash
ci scope exclude someone@finishessolutions.com --reason personal_mailbox
```

```bash
ci scope include --all-enrolled && ci mode show
```

Capture the 24 hours again, and turn processing on (it runs every 5 minutes, up to 8 minutes each time):

```bash
ci run-capture --hours 24 && az functionapp config appsettings set -g fs-communication-intelligence -n func-fs-ci-ing-dev-1026 --settings PROCESSING_ENABLED=true -o none
```

Watch progress (codes and counts only):

```bash
ci stats
```

Logs: portal → `func-fs-ci-ing-dev-1026` → **Monitoring → Logs** or **Log stream**. Each capture and processing pass is also recorded with its counts: `ci runs` lists the latest runs, the processing backlog and failed messages (`ci runs --failed` for failures only), `ci schedule show` says whether a capture is due, and **Schedule & Runs** in the console shows the same and exports it as CSV. Once the cause of a failure is fixed, requeue the failed messages; the process timer picks them up:

```bash
ci process --retry-failed --limit 0
```

Attachments that failed to read (for example before the 2026-10-28 fix that let the reader find its PDF and Excel libraries in Azure) can be read again. This reprocesses their messages with the attachment text included; each one is unsearchable for a few minutes while that happens:

```bash
ci process --retry-attachments --limit 0
```

**Attachments up to 50 MB, and ZIP files opened (2026-11-18).** Attachments up to 50 MB are now read and kept (before: 25 MB; the app setting `ATTACHMENT_MAX_BYTES` changes it). ZIP files are opened and every file inside is read like an attachment, including ZIPs inside ZIPs up to 10 levels deep. A ZIP's text lists each file by its path inside the archive (`[file Invoices/April.pdf]`) and names any it could not read (unsupported type, encrypted, too large, nested too deep), so an email is found by the names of the files in its ZIP too. Limits that stop zip bombs: 300 MB decompressed per ZIP (counted as it is actually unpacked, never from the sizes the ZIP claims), 50 MB per file inside, 2,000 files, 2 GB of memory and 2 minutes. Files inside ZIPs are not malware-scanned, like every attachment. 7z and RAR files are still not opened. Both apply to mail processed from the deploy on: mail processed before keeps its old result (ZIPs unread, files over 25 MB neither read nor kept), and nothing re-reads it automatically (Matthew, 2026-11-18: "only moving forward, not redo past stuff"). If that is ever wanted, this re-reads those ZIPs and files (each of those messages is classified again: one chat call each):

```bash
ci process --retry-zips-and-large --limit 0
```

**Masking (2026-10-28).** Bank, routing, card and government ID numbers and credentials (passwords, one-time codes, API keys, tokens, reset links) are now masked, e.g. `[USBankAccountNumber]` or `[credential]`, before an email is classified, indexed or shown. The email itself stays searchable, flagged for review. Health information is still hidden entirely. Mail processed before this change still has the old outcome (hidden, or indexed unmasked). Once the deploy with masking has finished, reprocess everything under the new rules, then turn processing back on if you paused it:

```bash
ci process --remask --limit 0
```

```bash
ci schedule set --processing-on
```

Each message is unsearchable for a few minutes while it is reprocessed. `SENSITIVE_DATA_POLICY=restrict` on the ingestion app brings back the old rule. The original attachment files kept in Blob Storage are not masked; only the admin console can open them.

**Cost controls (2026-10-28).** Two changes cut the per-email cost of the AI services:

- *Bulk and automated mail is skipped before any paid step.* A message from a no-reply, notifications or alerts address, or with an unsubscribe link (and not a reply or forward), is recorded as not indexed with reason `not_indexed:automated_sender` or `not_indexed:bulk_unsubscribe`. Prompt Shields, masking, classification and embeddings are not called. Mail with a real attachment (not a signature image or logo) is never skipped, because invoices and scans often come from no-reply addresses. Some systems send project content from a no-reply address, e.g. a project-management tool's RFI or change-order notices. List their domains on the ingestion app so they are always processed in full: `BULK_PREFILTER_ALLOW_DOMAINS=example-pm.com,example-sign.net`. `BULK_PREFILTER_ENABLED=false` turns the rule off. `ci stats` lists the skipped mail by sender domain. To process skipped mail in full afterwards (all of it, or one domain), run this; the paid steps then run for those messages:

```bash
ci process --retry-skipped --domain example-pm.com --limit 0
```

- *Prompt Shields reads only what the classifier reads*: the subject, the first 12,000 characters of the body, and the first 3,000 characters of up to 5 attachments. Masking still covers all indexed text. The trade-off: text past those limits is indexed without the prompt-injection check. Agents are already told that returned email text is untrusted. With `SENSITIVE_DATA_POLICY=restrict` the whole text is still screened, because that mode's PII check must see everything indexed.

**Testing switches for the paid checks (2026-10-28).** In the admin console, Schedule & Runs has a *Paid Safety Checks* card with two switches. The same switches are on the command line: `ci schedule set --shield-off --masking-off` (`--shield-on --masking-on` to undo).

- *Prompt-injection check* (Prompt Shields) off: no injection check runs. The classifier still ignores instructions in email text.
- *Masking* (Azure AI Language) off: nothing is masked. Mail that the classifier marks as holding ID, bank or card numbers or credentials is **restricted** (hidden) instead of masked. That label is uncalibrated and catches less than the Language service.

Every message processed with a switch off records it. To redo those messages with the checks on later (the paid steps run again), use:

```bash
ci process --rescreen --limit 0
```

The switches apply only under `SENSITIVE_DATA_POLICY=mask` and are for testing, not production.

If Cloud Shell or your computer can't reach the database (timeout), add its address with `bash scripts/azure/allow-my-ip.sh <name>` (e.g. `matthew-work`); `--list` shows who is allowed and `<name> --remove` takes one away. The script copes with Azure CLI versions that name the firewall arguments differently (`--server-name/--name` or `--name/--rule-name`).

### Backfill further back

A requested capture can reach back up to 93 days. Give a start date (midnight Central time) instead of hours:

```bash
ci run-capture --since 2026-09-01
```

The ingestion app stops a single run after 2 hours. If a large backfill is cut off, request it again: it resumes, because emails already stored are skipped. Keep processing paused (`ci schedule set --processing-off`) while capturing if you want to change settings before the AI runs.

### Backfill a long period (months or years)

A **backfill plan** (migration 0025; Matthew, 2026-11-03: all mail back to 2025-01-01) cuts the period into windows the ingestion app captures one at a time, newest first, so recent history is searchable soonest. Each window is one capture run (`ci runs` shows them with trigger `backfill`); a window the host stopped mid-way goes back to pending and is rerun, and emails already stored are skipped. One plan at a time.

```bash
ci backfill plan --since 2025-01-01 --days 7
```

`--until YYYY-MM-DD` ends the period earlier (the day after the last one); the default is now. `--days` is the window length (1 to 93). Seven-day windows keep a busy mailbox's listing small: the capture reads a window page by page and never holds the whole period in memory.

```bash
ci backfill status
```

shows windows per state, the period still to capture, the running window and the last ten outcomes. `ci backfill cancel` drops the pending windows; `ci backfill retry-failed` requeues failed ones. The app setting `CAPTURE_ENABLED` must be true; the schedule's own on/off switch and active hours do not apply to a plan, and a scheduled or requested capture goes first when one is due. Inside a mailbox, attachment listings are fetched four at a time (Graph's per-mailbox concurrency limit), and `CAPTURE_WORKERS` mailboxes are captured at once.

**A temporary processing worker.** The Function App processes on one instance. For a large backfill, `bash scripts/azure/10-backfill-worker.sh` creates one VM (default `Standard_D16s_v5`, about $0.80 an hour) with the ingestion managed identity attached and runs `PROCS` x `WORKERS` (default 3 x 64) `ci process` loops on it with attachment extraction and original-file storage on, using the same identity, grants and Exchange scope as the app (nothing new is granted; no inbound ports). `--status` shows the processes and log tails, `--stop` deletes the VM and its PostgreSQL firewall rule. The VM opts in to managed identity with `AZURE_MANAGED_IDENTITY=1` (`ci_core.azure_auth`). `REF` picks the branch the VM runs (default `main`).

**Extra processors without VM quota.** When the subscription has no VM cores (2026-11-03: Central US allowed 10 regional and 0 DSv5 cores), `bash scripts/azure/11-extra-processors.sh` builds the ingestion package locally and deploys it to `N` (default 3) more Flex Consumption apps named `<ingestion app>-p1..pN`, with the ingestion identity, storage and settings, capture off and `WORKERS` (96) processing workers each. They work the same queue; `--status` lists them and `--stop` deletes them. Later GitHub deploys update only the main app.

**Scale back down when the backfill is done** (all windows `done` in `ci backfill status`, and `ci runs` shows nothing waiting to be processed). Run as svc_automation:

```bash
bash scripts/azure/11-extra-processors.sh --stop
bash scripts/azure/10-backfill-worker.sh --stop
az functionapp config appsettings set -g fs-communication-intelligence -n func-fs-ci-ing-dev-1026 --settings PROCESSING_WORKERS=4 PROCESSING_MINUTES=8 CAPTURE_WORKERS=6 EMBEDDING_TOKENS_PER_MINUTE=300000 -o none
az functionapp scale config set -g fs-communication-intelligence -n func-fs-ci-ing-dev-1026 --instance-memory 2048
az postgres flexible-server update -g fs-communication-intelligence -n psql-fs-ci-dev-1026b --tier Burstable --sku-name Standard_B2ms
uv run --env-file local/azure-dev.env python -c "import os,psycopg,subprocess; os.environ['PGPASSWORD']=subprocess.check_output(['az','account','get-access-token','--resource-type','oss-rdbms','--query','accessToken','-o','tsv'],text=True).strip(); psycopg.connect(autocommit=True).execute('ALTER DATABASE ci RESET synchronous_commit')"
az postgres flexible-server update -g fs-communication-intelligence -n psql-fs-ci-dev-1026b --performance-tier P10
```

During the 2026-11-03 backfill the disk, not the CPU, became the limit: hundreds of workers waited on `WALWrite` with the 128 GB disk at its baseline 500 IOPS (P10). Two settings fixed it for the run: `synchronous_commit=off`, set with `ALTER DATABASE ci SET` because Azure makes the server parameter read-only (a commit no longer waits for the disk; after a server crash the last fraction of a second of finished work can be lost and those emails are processed again, nothing is corrupted) and the disk's performance tier raised to P40 (7,500 IOPS). Both are undone above; Azure allows lowering the tier only 12 hours after raising it.

The database restarts for a few minutes. Its storage cannot shrink (128 GB stays). Azure OpenAI capacity is a rate limit, billed per token used, so it can stay raised. The paid safety checks stay as they were set for the run; `ci schedule set --shield-on --masking-on` turns them back on (that raises the cost per email).

**How long and how much.** Volume since 2026-09-01 is about 19,000 indexed emails a month across 176 mailboxes, so a backfill to 2025-01-01 is roughly 380,000 emails, less where mailboxes are newer or mail was deleted. Capture is bounded by Microsoft Graph (10,000 requests per 10 minutes and 4 concurrent requests per mailbox): the busiest mailboxes take several hours each, in parallel. Processing is bounded by the Azure OpenAI quotas and `PROCESSING_WORKERS`: at the default 4 workers about 20,000 emails a day; raise the deployments' capacity and the workers for a faster run (see *Processing speed and Azure OpenAI rate limits*). The AI cost does not depend on speed: at the unverified list prices about $0.005 per indexed email with the paid checks off and about $0.012 with masking and Prompt Shields on. Check the Costs page's billed figure per email before a large run.

## 8. Test

- `ci stats`: published, held/rejected by reason, failed codes, label counts, attachment extraction.
- Give your own command-line identity read access once: `ci grant add --me`. Agents use the app roles from step 6 instead.
- `mkdir -p local/out && ci actionable --person chuckc@finishesetc.net --hours 24 --out local/out/chuck.md`. This is real content: keep it out of Git and share deliberately.
- Hand-check about 30 action items and 30 random published messages, and note wrong labels. The thresholds are uncalibrated. The console's **Lab** re-runs any message and explains its routing.
- Connect the agents (§10) and ask the same questions.

## 9. Turn on hourly capture

In the console (**Schedule & Runs**) or from Cloud Shell:

```bash
ci schedule set --on --every 60 --window 2
```

That captures every hour, looking back 2 hours. The overlap is deliberate, and repeats are skipped. Options: `--every 15|30|60|120|240|720|1440`, `--hours 6-20` (active hours, Central time by default), `--weekdays-only`, `--processing-off`. The look-back must cover the interval, or mail between runs would be missed. New mailboxes (new hires) appear as `enrolled` but are **not** captured until approved; run `ci scope include --all-enrolled` (or **Approve all enrolled** in the console) when you add people.

Stop scheduled capture: `ci schedule set --off`. Stop everything at once (search also returns nothing while paused):

```bash
ci mode set paused
```

Hard stop for the timers, whatever the schedule says:

```bash
az functionapp config appsettings set -g fs-communication-intelligence -n func-fs-ci-ing-dev-1026 --settings CAPTURE_ENABLED=false PROCESSING_ENABLED=false -o none
```

### Search speed

Search is hybrid: meaning (vector similarity on the embeddings) plus keywords (PostgreSQL full text), fused with Reciprocal Rank Fusion. Migration 0015 lets the meaning half use the vector index. Before it, every search compared the question with every indexed chunk, so searches slowed as mail was added. Apply it like the others (`python3 db/migrate.py apply`). Until it is applied, search keeps working the old way.

**Lists, counts and filtered search (migration 0031, 2026-11-13).** After the 2025 backfill, AI tools timed out (`email_stats` on the live endpoint did not answer within Claude's 60 seconds) and console pages took seconds. The cause was how the database was read, not the amount of mail alone: every filter (label, property, sender, mailbox) was checked one email at a time through a view, reports built the label list of every published email first, and a search with any filter fell back to comparing the question with every chunk. Migration 0031 adds functions that read the emails of a period at once and rank only the chunks of the emails the reader may see. On 300,000 synthetic emails on a 4-core machine: `email_stats` went from 5 to 73 seconds down to about 1 second for 30 days (3 to 8 seconds for a year or all time), a filtered `search_email` from 5 to 15 seconds down to 1 to 4, an unfiltered one from 3 seconds to 0.1, and the Messages list from 3.9 seconds to 0.3. The answers are the same (`tests/db/test_fast_reads.py` compares them for every kind of reader). These numbers are from synthetic mail on a faster machine than the `B2ms` server; they have not been measured in Azure. Apply the migration, signed in as `svc_automation@`:

```bash
cd ~/fs-communication-intelligence && git pull && make azure-migrate AZ_PSQL=psql
```

It only adds functions (no table changes, a few seconds). The code works before and after: until it is applied, everything keeps using the old, slow way. Still slow after it: counts and lists over all time (several seconds), the Knowledge pages with no period (they read every mention), and anything a reader with reader limits asks without a date, because their limits are checked email by email.

**Keyword search from a small table (migration 0040, 2026-11-19).** Measured on the dev server on 2026-11-18 (E16ds_v5, 4.95 million chunks, vector index preloaded): the meaning half of a search took 0.2 s, but the keyword half did not finish in 120 s for "change order" or "retainage", although finding their 86,763 and 16,016 matching passages took 0.1 and 1.1 s. Ranking the matches reads each passage's keyword data, which was stored out of line in a 39 GB area of the chunks table together with the passage text and embeddings: one scattered disk read per match. A bigger server does not fix that. Migration 0040 keeps a copy of each passage's keyword data in a small table of its own (`ci.chunk_terms`, about 6 GB plus a 3 GB index) that fits in memory, and the keyword half ranks from it once it is built. A term matching more than 20,000 passages is ranked among its newest 20,000 only (`ci.chunk_terms_state.score_limit`); older matches can still come from the meaning half or a narrower period. Until the build finishes, search works as before.

Signed in as `svc_automation@`, from the repository folder:

1. Apply the migration (seconds). It waits at most 30 seconds for processing to let go of the chunks table; if it stops with `lock timeout`, turn processing off (`uv run --env-file local/azure-dev.env ci schedule set --processing-off`), run it again, and turn processing back on (`--processing-on`).

   ```bash
   git pull && make azure-migrate AZ_PSQL=psql
   ```

2. Copy the existing passages and switch keyword search over. It prints progress with an estimate of the time left (expect one to a few hours: it reads the 39 GB area once, in order), then builds the index without blocking processing, checks that no passage is missing and switches over. Processing can keep running. If it is interrupted, run it again: it continues where it stopped.

   ```bash
   uv run --env-file local/azure-dev.env python scripts/keyword_table.py build
   ```

3. Load the table into memory (also after a server restart or resize), then check:

   ```bash
   uv run --env-file local/azure-dev.env python scripts/keyword_table.py prewarm
   ```

   ```bash
   uv run --env-file local/azure-dev.env python scripts/keyword_table.py status
   ```

To switch keyword search back to the chunks table: `python scripts/keyword_table.py off` (and `on` to return). New passages are added to the table as they are written. Only the keyword half of search uses it: reader-limit `term` rules and the Files page's text search still read the chunks table. Tested on the synthetic fixtures (same passages and scores from either table); not yet timed in Azure.

**A tool that takes too long now says so.** Each MCP tool answers `too_slow`, with advice to ask for a shorter period or add a filter, instead of leaving the AI platform to give up at its own limit (about a minute) with no explanation. A tool call has two limits (2026-11-18):

- **50 seconds of database work in all** (`TOOL_BUDGET_SECONDS`). A tool runs several statements. Each one gets what is left of the 50 seconds, and never more than 40. When nothing is left, the next statement is not sent. Before this, the limit was 40 seconds for each statement, so a tool with several slow statements ran far past a minute.
- **55 seconds for everything** (`TOOL_CEILING_SECONDS`): the embedding call, opening a database connection, fetching a file for `get_file`, and the Python work. At 55 seconds the tool answers `too_slow`. The work still running is left to finish on its own; a statement it has open is stopped by the first limit.

Inside one transaction a statement can run up to 1 second past the 50. The limit is set for the transaction only, so nothing stays on a reused connection.

Each tool call also logs its name and time (no arguments): `mcp tool email_stats ok in 812 ms`. The outcome is `ok`, `too_slow` or `error`. In the 7 days to 2026-11-18 these lines, and the `search timings` lines below, never reached Application Insights, while the `mcp request` lines from the same code did. The likely cause: tools run in a worker thread, and the Functions Python worker ties a log line to its request through the running task or, in a thread, through thread-local storage that the code must set (Microsoft, [Logging from background threads](https://learn.microsoft.com/azure/azure-functions/functions-reference-python#logging-from-background-threads), read 2026-11-18). Now the `mcp tool` line is logged outside the thread, and the thread is given the request's invocation id for the lines logged inside it. Tested locally with a stand-in for the worker's storage. **Not verified in Azure:** that the lines now arrive, that the Python 3.14 worker uses this storage, and that the calls that ended at the host's 2-minute limit were inside a tool at all. After the deploy, run the query below. If it returns no rows while tools are in use, the cause is something else.

**Calls that ended at the 2-minute limit (2026-12-15).** They were mostly not tools. Some AI clients open a connection just to listen for messages this server never sends, and the Functions host ends any request after 2 minutes by restarting the worker, which also drops the requests running beside it. In the 7 days to 2026-12-15, 661 of 663 `GET /mcp` requests failed, almost all at that limit, and 189 POSTs failed: 171 at the limit and 18 quickly, every one of those 18 during such a restart. The server now declines listening at once: 405 for a signed-in `GET /mcp`, and "method not found" for `subscriptions/listen` (protocol 2026-07-28), which it no longer advertises. That the 171 POSTs were `subscriptions/listen` is inferred, not logged. To check after a deploy (no new `stuck` rows expected; 405 on GET is normal):

```kusto
requests
| where cloud_RoleName has "srch"
| summarize calls = count(), stuck = countif(duration > 119000), failed = countif(toint(resultCode) >= 499)
    by bin(timestamp, 1h), method = tostring(customDimensions.HttpMethod), resultCode
| order by timestamp desc
```

To see which tools are slow or stopped:

```kusto
traces | where message startswith "mcp tool" | parse message with "mcp tool " tool " " outcome " in " ms:long " ms" | summarize calls = count(), stopped = countif(outcome == "too_slow"), p50 = percentile(ms, 50), p95 = percentile(ms, 95) by tool | order by p95 desc
```

**Console lists load a page at a time.** Messages shows 50 emails and **Load More** adds the next 50; Not Published shows 100 rows, Run History 50, the Risk Feed 50 (then the rest, up to 200) and Action Items 50 of each list (**Show More**: up to 200). The counts and charts on those pages still cover everything.

Check speed and accuracy on your own mail. This prints numbers only:

```bash
ci search-check --samples 20
```

`recall_at_10` is the share of the exact 10 nearest chunks the index also found. Near 1.0 is good. Below about 0.9, tell Claude: the index can be tuned. `index_ms` against `exact_ms` shows the speed-up.

Each search logs its timings to App Insights, with no query text: `search timings ms: embed=… query=… metadata=… coverage=… total=… path=index|scoped` (`scoped`: a grant or filter left too few of the nearest chunks, so the emails in scope were found first; `exact` and `exact_fallback` appear only before migration 0031). In the portal, open `appi-fs-ci-dev` → Logs and run:

```kusto
traces | where message startswith "search timings" | order by timestamp desc | take 50
```

**Stored counts for the Overview and the coverage block (migration 0038, 2026-11-18).** The console Overview counted three whole tables on every load, and every search result's coverage block counted every email (cached 30 minutes per app instance, so the first search on a new instance paid for it). Migration 0038 adds a small table, `ops_counts`, that keeps those counts. The ingestion app asks for a recount on every 5-minute tick of its two timers (and after each backfill window); the database recounts only when a capture or processing run has finished since the last recount and that recount is at least 5 minutes old, so the counts follow a run within about 5 to 10 minutes, the last run of a busy period included. A tick with nothing new counts nothing. A recount has 3 minutes and waits at most 5 seconds for a lock; never more than one a minute. Nothing is written per email.

- **On Email processing (`/pipeline`, called Overview until 2026-12-21):** Published Messages, the failed count, Message States, Labels, Attachments and Failures come from the stored counts, and a line under the heading says when they were taken. Mode, Waiting to Process, the email dates, mailboxes and Recent Runs are still live. A change made without a run (Requeue Failed, a mail rule) shows after the next run that finishes.
- **In search results:** the coverage block is read from the stored counts and read again after a minute. After a mode change the stored coverage is not used until the next recount.
- **Before the first recount, or without the migration,** everything is counted live as before, and the Overview shows no line. The code can be deployed before or after the migration.

Apply it signed in as `svc_automation@` (seconds; it only creates the table):

```bash
cd ~/fs-communication-intelligence && git pull && make azure-migrate AZ_PSQL=psql
```

The counts appear on the first tick after the migration (the table is empty, so the first call always counts). To fill them at once, in `psql` on the database as the migrating login:

```sql
SELECT ci.refresh_ops_counts(changed => true);
SELECT name, refreshed_at FROM ci.ops_counts;
```

The first line answers `t` and the second lists six rows. Later the same line recounts only when the counts are at least a minute old (`changed => true` skips the check for a finished run, nothing else); it answers `f` otherwise. A recount that fails never fails the run: the ingestion log has `counts not refreshed: <error type>` and the old counts stay.

Tested locally on the synthetic fixtures only. Not verified in Azure:

- **How long a recount takes on the real data.** It runs the same six counts the pages ran, at most once per 5 minutes while runs keep finishing instead of once per load; the planning estimate is 8 to 10 seconds added to the tick that recounts, which is a guess until measured. An idle tick only checks `ops_runs` for a finished run.
- **That the migrating login can read the six counting views.** The recount runs as the login that applied the migration. Locally a login with no superuser and read access to the schema is enough. If the `SELECT ci.refresh_ops_counts(changed => true);` above fails with permission denied, the views belong to another login: ask before changing any grant.

**Own copies, short periods and the sender check (migration 0042, 2026-12-15).** `list_actionable` took about 28 seconds from AI tools and sometimes hit its time limit. Measured on the dev server (E8ds_v5, 1.25 million emails), none of it was the amount of mail asked for:

**Knowledge lookups (migration 0043, 2026-12-15).** `find_knowledge` took about 20 seconds for any name, because it read all 4.8 million name mentions first. It now finds the matching entries in a short list of spellings and reads only their mentions. Measured on the dev server (E8ds_v5) from a Mac, in a transaction that was rolled back, with the same results as before: "concrete" 19.0 to 0.6 s, "gracious" 19.0 to 4.9 s, "invoice" 19.4 to 6.2 s, "smith" 20.4 to 11.8 s, "waller" 20.5 to 13.3 s. Adding a kind helps: "waller" among properties takes 7.8 s. Still slow: Knowledge with no search words (the page's first list and the Map). Apply it with `make azure-migrate AZ_PSQL=psql`; it took 2.5 seconds there, waits at most 30 seconds for running processing, and if it stops with a lock timeout nothing has changed: run it again. The code works before and after.

- *The sender check.* The rule that drops automated senders looked the sender up again for every email, 9 to 27 seconds. It now reads the sender the row already has: about 1 second. This part is code only.
- *The Outlook link.* Finding the reader's own copy of each listed email built the published state of every email: 3 seconds on every list, thread and opened email, and more than 40 seconds for a reader whose own mailbox holds copies. `ci.own_copy_links` starts from the listed emails instead: 0.05 seconds.
- *A period with both a start and an end.* For the last 7 days with an end date the database chose a slow plan, 17.4 seconds. `ci.published_window` now finds the emails of a period of up to 31 days first: 1.4 seconds.

The rows are the same as before (compared on the live data in a transaction that was rolled back, and in `tests/db/test_own_copies_and_periods.py`). Apply it, signed in as `svc_automation@` (functions only, a few seconds); until then the code uses the old link lookup:

```bash
git pull && make azure-migrate AZ_PSQL=psql
```

**A list page reads about a page of emails (migration 0039, 2026-11-18).** Since 0031 a list (`list_email`, the console's Messages, the action items and risks of `list_actionable`) read every published email of its period and then kept the newest the reader may see. With no period, that was every email, for page one as for page ten. Migration 0039 adds `ci.published_page`: it hands back only the newest emails, 200 for a normal page (three times the page, at least 200, at most 20,000). Who may read what is still checked in the same database statement, before anything leaves the database, exactly as before. Page N costs the emails up to that page, not the whole period.

Some lists skip this and read the old way from the start, at exactly today's cost: readers who see only risks, readers whose only access is their own mailbox, readers with reader limits, and lists filtered by property or entity. Every other list makes one read of the newest `max(200, 3 x need)` emails (with a mailbox filter and no start date, one per look-back period: 3, 30 and 365 days, then all), and when that does not fill the page it reads the old way. So a narrow list (a rare label, one person's action items) costs today's cost plus at most one read of `max(200, 3 x need)` rows, and the skipped cases cost exactly today's (Cody, 2026-11-18: ship this, measure which narrow lists people use before doing more).

Apply it signed in as `svc_automation@` (seconds; it only adds a function):

```bash
cd ~/fs-communication-intelligence && git pull && make azure-migrate AZ_PSQL=psql
```

The code works before and after: until it is applied, lists read as since 0031. To see what a page costs on the real data, run this read-only check in `psql` on the database after the deploy:

```sql
EXPLAIN (ANALYZE, BUFFERS) SELECT * FROM ci.published_page(NULL, NULL, NULL, NULL, 200);
```

Verified locally on the synthetic fixtures (13 emails): every list gives the same emails, in the same order, with and without the migration and through the old views, for every kind of reader, including with pages shrunk to 2 to 4 emails so that every path runs; a 25-email list asks the database for 200 emails in one statement. Not verified: every timing. The fixtures are too small to time anything, and the date index the function relies on has not been checked on the real data.

**Console page loading.** The console sends its page, script, stylesheet and API replies compressed (about 280 KB of script and styles becomes about 80 KB), and stored files as they are. The page names its script and stylesheet with a version taken from their contents, so the browser keeps them for a year and downloads them again only after a deploy changes them; the page itself is never cached. The label names are kept in the browser from the last visit and refreshed in the background, so a page's data is no longer requested only after the label list arrives. The first visit after a quiet period still waits for the console app to start.

**Reused database connections.** The search app and the console keep up to `DB_POOL_SIZE` (default 4) open database connections per role and lend them to requests one at a time (`ci_core.db.ConnectionPool`), so a request no longer pays for a new connection: a TLS handshake, an Entra token and four setup statements. A connection is replaced after 30 minutes, checked with `SELECT 1` when it sat unused for over a minute, and closed instead of reused when it is broken or left in a transaction. To turn reuse off without a deploy, set the app setting to 0 on the app in question:

```bash
az functionapp config appsettings set -g fs-communication-intelligence -n func-fs-ci-srch-dev-1026 --settings DB_POOL_SIZE=0 -o none
```

Other things that make a search slow:
- **The first search after a quiet period** starts the search app (a cold start, several seconds).
- **Processing running at full speed** competes with search for the embedding quota (a search waits at most 20 seconds) and for the database's CPU.
- **The database tier:** `B2ms` is a burstable tier. Under long processing runs it can use up its CPU credits and slow down, and `B2s` would be slower. Keep `B2ms` or larger while mail is being processed and searched.

**Counts, filtered searches, files and profiles (migration 0060, 2026-12-23).** Measured on the dev server (E8ds_v5) from a Mac, old and new reads in one rolled-back transaction with the same answers: a search within one property over 4 months 23 to 5 s; messages per month over 2 years 35 to 11 s; counts by label, property or domain over 60 days 4 to 8 s down to 3 to 6 s; files of a year by name 6 to 7 s down to 1 to 2 s (a word most files match, like "pdf", 37 to 6 s; the page of files is picked before their emails are counted, because for some accounts the database joined the two lists row by row and ran past the 40 s limit); the profile of a property named in tens of thousands of emails 27 to 31 s down to 14 to 16 s. Profiles of the largest properties and counts over years are therefore still slow. In a profile, the name shown for a related entry is now the spelling used most in the emails it shares with the profile (or the one an administrator set); its other content is unchanged. Functions only: `make azure-migrate`, a few seconds. Without it the code uses the earlier reads. Tried and left out: using the vector index for searches within more than 20,000 emails. It was 4 seconds faster but missed most of the best matches for some questions.

**One MCP server always on (2026-12-23).** Nearly half of the search app's requests on 2026-12-22 reached a server that had just started, and took about 2.5 s instead of 0.05 s. `bash scripts/azure/13-mcp-always-on.sh` keeps one running (about $20 a month at list price); `REMOVE=1` undoes it. It also lets each server answer 8 requests at once (`perInstanceConcurrency`; [Azure's default for Python is one](https://learn.microsoft.com/en-us/azure/azure-functions/functions-concurrency)), because an AI tool that connected with five requests started new servers for most of them. After both, a load test of 8 agents for 2 minutes (84 calls, live, 2026-12-23) had no errors and ran on one server. Bursts still start more servers on demand.

**Routine library lines are not logged (2026-12-23).** `ci_core.logs.quiet` drops the per-request and per-token INFO lines of `httpx` and the Azure SDK, about two thirds of the log volume. Their warnings and errors, and all of this system's own lines, still arrive.

### Load test: many agents at once

`scripts/loadtest/mcp_load.py` (2026-11-18) simulates many AI agents calling the MCP endpoint at once, with a realistic mix of read-only tools (searches and lists most, then one email, action items, counts, risks, files, knowledge), each agent waiting a random "thinking" time between calls. At the end it prints, per tool, how many calls succeeded, failed or were stopped as too slow (40 s), and how long they took (median, 95th and 99th percentile, slowest). It prints no email text. Every call is a real, audited call by the signed-in account on the live database, so start small at a quiet time.

Once, signed in as `svc_automation@`, let the Azure CLI get a token for the search API (it pre-authorizes the CLI for `Communications.Search`; `REMOVE=1` undoes it):

```bash
bash scripts/azure/12-loadtest-cli-access.sh
```

Then, from the repository on the Mac, a small run first:

```bash
uv run python scripts/loadtest/mcp_load.py --agents 10 --minutes 3
```

and, if that is clean, the full one (more than 20 agents needs `--yes`):

```bash
uv run python scripts/loadtest/mcp_load.py --agents 100 --minutes 5 --yes
```

`--think 10` (default) is about one call per agent every 10 seconds; `--think 0` is every agent calling back to back, a worst case. `--csv calls.csv` keeps every call's time, tool, outcome and duration. While it runs, watch the database with the usage check (CPU, connections, IOPS) or in the portal. Medians and p95 of a few seconds with no errors mean the setup holds at that load; `too_slow`, `http_429`/`http_503` or network errors mean the app or the database ran out of capacity. The first calls after a quiet period include the search app's cold start.

**PgBouncer is not used yet.** Azure's built-in PgBouncer pools in transaction mode, where session settings do not carry over between transactions; the apps set the database role (`SET ROLE`), timeouts and `search_path` per connection, so pointing them at port 6432 would lose those settings or let one request run with another's role. Making the connection code transaction-safe comes first, and only if the load test shows connections are the limit. The server's connection limit (`max_connections`) was fixed when the server was created and does not change with a resize.

### Processing speed and Azure OpenAI rate limits

`PROCESSING_WORKERS` (app setting) is how many emails are processed at once, and `PROCESSING_MINUTES` is how long each 5-minute timer run may work. The embedding deployment's tokens-per-minute quota sets the real ceiling: Azure checks it over windows of about 10 seconds, so a few emails with long attachments sent at once get HTTP 429 even when the minute's total would fit.

All workers share one embedding budget, `EMBEDDING_TOKENS_PER_MINUTE` (default 300,000, below the dev deployment's 350K TPM so search queries still get through). After any 429, every worker waits for the service's Retry-After. An email fails only if throttling lasts more than 5 minutes for one request. Search queries wait at most 20 seconds. If you raise the deployment's capacity in the Azure portal, raise the setting to about 85% of it:

```bash
az functionapp config appsettings set -g fs-communication-intelligence -n func-fs-ci-ing-dev-1026 --settings EMBEDDING_TOKENS_PER_MINUTE=300000 -o none
```

More workers than about 16 do not help once embeddings are the limit. Mail that failed before this change: **Requeue failed** in Schedule & Runs (or `ci process --retry-failed`). A retried email is classified again, so the retry costs one more chat call.

**An index for the per-email policy lookups (migration 0037, 2026-11-18).** For every email, processing asks the `policy_decisions` table about that one email version. The table had no index for that, so each question read the whole table: 2.2 million rows and 1.3 million full reads on the dev server on 2026-11-18. Migration 0037 adds the index (`policy_decisions_version`). The code is the same before and after.

Building it blocks writes to that table, which means processing waits; reading and search continue. So do one of these, signed in as `svc_automation@`:

- **Simplest:** in the console's Schedule & Runs, turn processing off and wait for the running pass to end. Apply the migration, then turn processing back on:

```bash
cd ~/fs-communication-intelligence && git pull && make azure-migrate AZ_PSQL=psql
```

- **Without stopping processing:** build the index by hand first, in `psql` on the database. This form does not block writes, and takes longer:

```sql
CREATE INDEX CONCURRENTLY IF NOT EXISTS policy_decisions_version ON ci.policy_decisions (version_id, check_name);
SELECT indisvalid FROM pg_index WHERE indexrelid = 'ci.policy_decisions_version'::regclass;
```

  The second line must answer `t`. If it answers `f`, the build was interrupted: run `DROP INDEX CONCURRENTLY ci.policy_decisions_version;` and build it again. Then apply the migration as above; it finds the index and changes nothing (migration 0027 was applied the same way). The migration checks this itself: if an index of that name is invalid, or is not on `(version_id, check_name)`, it stops with an error and is not recorded as applied (tested locally).

Apply 0037 to the dev database only after it is merged, from a checkout that has it: `db/migrate.py` refuses to run from a checkout that lacks a migration the database already has.

If the migration cannot get its lock within 30 seconds, because a processing transaction is still open, it stops with a lock timeout error and changes nothing. Run it again once processing is off. Not measured: how long the build takes on 2.2 million rows, and how much faster processing gets. To check afterwards that the full reads have stopped, run this twice, some minutes apart while mail is processed; `seq_scan` should stay the same and `idx_scan` should rise:

```sql
SELECT seq_scan, idx_scan FROM pg_stat_user_tables WHERE schemaname = 'ci' AND relname = 'policy_decisions';
```

## 10. Connect Claude, ChatGPT and Copilot Studio

**Quick Connect (sign-in broker, ADR-021).** Run once:

```bash
bash scripts/azure/8-mcp-broker.sh
```

Each platform then needs only the MCP server URL. The person sees "Connect <platform> to FS Communication Intelligence?", continues to the Microsoft 365 sign-in, and is connected. Microsoft still refuses anyone not added with `people.sh`, and sign-ins return only to Claude, ChatGPT or Copilot Studio. The broker's client secret is created straight into Key Vault (`kv-fs-ci-dev-1026`, `mcp-broker-client-secret`) and read by the search app through a Key Vault reference. `--rotate` replaces it, and everyone connected through the broker then signs in again. ChatGPT, Claude and Copilot Studio through the broker were **verified 2026-10-29** (ChatGPT: Authentication OAuth, advanced settings left as they are; Copilot Studio: OAuth 2.0, Dynamic discovery). In Claude's connector dialog choose Authentication **Sign in now** and OAuth client **Register automatically**; the Recommended "Use Claude's published identity" (client ID metadata documents) is not supported by the broker. Claude's warning that some checks were skipped because the server took longer than 5 seconds only means the search app was starting. A Claude connector added earlier with a client ID and secret must be removed and added again with only the URL. ChatGPT and Copilot Studio connections set up manually keep working. To turn the broker off, delete the search app settings `MCP_BROKER_CLIENT_ID` and `MCP_BROKER_CLIENT_SECRET`. Since 2026-11-11 a sign-in finishes only in the browser that confirmed the connection page (a cookie set on Continue is checked when Microsoft returns): a Microsoft link taken from someone else's connection attempt shows "Start connecting again". If a platform ever finishes the sign-in in a different browser than it started it in, connecting fails with that page; **Claude, ChatGPT, Copilot Studio and AMP have not been re-verified since this change.**

**Another platform (AMP).** The broker refuses a return address that is not Claude's, ChatGPT's or Copilot Studio's. The search app setting `MCP_BROKER_EXTRA_REDIRECTS` (comma-separated `https://` addresses; one ending in `/` is a prefix) adds more. For AMP, whose connection form shows its redirect URL:

```bash
az functionapp config appsettings set -g fs-communication-intelligence -n func-fs-ci-srch-dev-1026 --settings MCP_BROKER_EXTRA_REDIRECTS=https://finishesamp-staging-web.azurewebsites.net/api/mcp/oauth/callback,https://amp-staging.finishessolutions.com/api/mcp/oauth/callback,http://localhost:3000/api/mcp/oauth/callback -o none
```

The setting replaces the whole list, so keep every address still in use. `http://localhost:<port>/<path>` is the one address accepted without https: exact, for testing AMP on your own computer, and never in production (Matthew, 2026-12-29). Local AMP needs `APP_URL=http://localhost:3000`. It returns real company email. Remove the address when testing is over.

In AMP (Configuration, Connections, AI tools, New connection): the `/mcp` URL, Sign-in method **Sign in with the system (OAuth)**, scope and client ID left empty. AMP keeps **one sign-in per connection, shared by every agent given its tools**: signed in as `svc_automation@`, those agents read whatever that account may read, and other people's reader limits do not apply to them. Give the tools to named agents only, and put reader limits on the `svc_automation@` address if some mail must stay out. AMP sends its client id and secret in an `Authorization: Basic` header only; the broker accepts that since 2026-11-10 (`BasicClientId`; before, the answer was "Missing client_id"). Since 2026-12-29 every tool is marked read-only, so AMP needs no Allow write for them (a connection made earlier picks this up at its next Check connection). Signing in from AMP staging and using the tools worked on 2026-11-10 (Matthew).

The manual setup below still works, with or without the broker. The console's **Connections** page (under Lab) has these steps for each platform, with every value filled in and a Copy button. Fill it once with `bash scripts/azure/7-connections-page.sh` (it writes the search app's address and each platform's client ID to the console's app settings; IDs only, no secrets). It never shows a client secret: it gives the command that creates a new one for that platform (`az ad app credential reset --append`, so the other platforms' secrets keep working).

All three use the values printed in step 6: **MCP server URL** `https://<search host>/mcp`, the Entra **authorization** and **token** URLs, scope `api://<API id>/Communications.Search offline_access`, and that platform's own **client ID and secret**. Each person signs in as themselves. The server then shows them only what their app role and grants allow, and every call is audited.

| Platform | Where | Notes |
|---|---|---|
| **Claude** (Team/Enterprise) | Admin settings → Connectors → Add custom connector: URL, then Authentication **Sign in now**, OAuth client **Use your own OAuth client** → client ID and secret | Redirect URI registered: `https://claude.ai/api/mcp/auth_callback`. If Claude shows a different callback, add it to the "FS Communications MCP - Claude" app registration. |
| **Copilot Studio** | Agent → **Tools → Add a tool → Model Context Protocol** → OAuth 2.0, *Manual*: authorization URL, token URL, refresh URL (same as token), client ID/secret, scope | After saving, Copilot shows a **redirect URL**; add it to "FS Communications MCP - Copilot Studio" (Entra → App registrations → Authentication). Set the connection to **end-user credentials**, otherwise everyone using the agent searches as the maker. |
| **ChatGPT** (developer mode for custom plugins; in a Business/Enterprise workspace an admin may need to allow it) | Plugins → **Add** → Add custom MCP server: Server URL, Authentication **OAuth** → **Advanced OAuth settings**: registration method **User-Defined OAuth Client**, client ID/secret, token endpoint auth method **client_secret_post**, base scopes `api://<API id>/Communications.Search offline_access`, Auth URL and Token URL (discovered), Registration URL empty, **Resource = `api://<API id>`** (not the server URL), PKCE ticked, **OIDC unticked** | **Verified 2026-10-28.** Each plugin gets its own callback URL (`https://chatgpt.com/connector/oauth/<id>`), shown in the dialog and changed if the plugin is recreated; add it to "FS Communications MCP - ChatGPT" (Entra → App registrations → Authentication, or `az ad app update --web-redirect-uris`, keeping the existing ones) before signing in, or sign-in fails with AADSTS50011. With Resource left as the server URL, sign-in succeeds but ChatGPT never gets a token (Entra refuses the mismatched resource) and shows "We couldn't connect your account". With OIDC on, ChatGPT asks Graph for the profile with a token meant for this API. No OAuth broker is needed. |

The hosted endpoint is written to the MCP standard (Streamable HTTP; OAuth protected-resource metadata at `/.well-known/oauth-protected-resource/mcp`). One known Entra quirk to watch for: some clients send a `resource` parameter that Entra rejects with **AADSTS9010010**. If you see that code, send it to me.

**What the MCP tools do.** Every tool shows only what the signed-in person may read, and every call is audited (IDs and counts, never text).

| Tool | Use it for |
|---|---|
| `search_email` | Finding emails by meaning and keywords, with filters for mailbox, sender, label, property, entity and dates |
| `list_email` | The newest emails matching filters, e.g. a mailbox's mail since a date |
| `list_actionable` | Action items, approvals and project risks from email, Teams, Dialpad and Fireflies; with `person`, that person's (the per-person check tells Chuck Sr. from Chuck Jr.) |
| `get_email` | One email in full, with its people, labels and attachments |
| `get_attachment` | An attachment's extracted text, a page at a time |
| `get_file_links` | Links for up to 25 emails and their stored files (`view_url`, `download_url`), for putting them on a monday.com item's Files column or anywhere else as links; no email text |
| `get_thread` | The whole email thread, chat, text conversation, call or meeting a record belongs to, oldest first |
| `email_stats` | Counts of emails, messages, calls and meetings, action items and risks by source, mailbox, sender, domain, label, property, entity, day, week or month |
| `risk_overview` | Project-risk trends: change from the previous period, top categories, properties, companies and mailboxes, newest risks |
| `find_knowledge` | Look up a property, organization, person (name or address) or term the email has taught the knowledge base (`docs/KNOWLEDGE.md`) |
| `get_profile` | Everything the mail says about one entry: who works where, who has which role on a property, what it owns, related entries, activity and latest emails, each fact with its message and sender support |

The other sources in these tools (2026-12-22): `docs/CONVERSATIONS.md` "Agent tools across sources".

Dates and times (2026-11-18): `search_email`, `list_email`, `email_stats`, `find_files`, `list_actionable` and `risk_overview` take `since` and `until`: a date (`2026-11-18`, that whole day) or a date and time (`2026-11-18T14:30`), in US Central time unless the value ends in `Z` or an offset. `until` is the end: a date includes that whole day, a time stops just before it. So "today since 2 PM" is `since=2026-11-18T14:00`, one day is `since=2026-11-18, until=2026-11-18`, and "everything since Monday" is `since=2026-11-16`. The older `since_date`/`until_date` (date only) still work and now also count days in Central time (before, they counted UTC days, so an evening email fell on the next day). `list_email` reads a long period a page at a time: while `has_more` is true, call again with `until` = the `next_until` it returns (the `offset` paging stops after about 275 emails). A malformed date comes back as `{"error": ...}` the agent can correct.

**Polling by processing time (migration 0035, 2026-11-18).** Every email in `list_email`, `list_actionable`, `get_thread` and `get_email` now has `processed_at`: when it became searchable, often minutes or hours after `received_at`. A service that checks for new mail (the AMP relay) should poll by that time, not by received time, or an email that arrived before its last check but finished processing after it is missed. `list_email(processed_since="2026-11-18T14:00")` lists emails oldest processed first; the answer's `next_cursor` is where to continue: pass `cursor=next_cursor` for the next page and on the next check, even when `has_more` is false. The other filters (mailbox, sender, label, property, received dates) still apply. An email that is processed again (for example after `ci process --remask`) comes again with a newer `processed_at`, so dedupe by `communication_id`. Mail rules that quiet an email, risk ratings and action-item resolutions change an email without reprocessing it, so they do not move it in this order. Apply the migration (signed in as `svc_automation@`) before relying on it; until then the tool answers that it needs migration 0035:

```bash
git checkout main && git pull && make azure-migrate AZ_PSQL=psql
```

**Links and attachments in results.** An Outlook link opens a message only in the mailbox that holds it, so `web_link` is returned only when the signed-in person has the email in their own mailbox (the copy in that mailbox, matched by Internet Message-ID; their sign-in address must equal the mailbox's primary address); otherwise it is empty. Every email in MCP results therefore also carries `view_url`, a read-only page on the admin console (`/read/<id>`). It opens for **console admins only**, after Microsoft sign-in; anyone else sees "Can't open this email". Stored attachments carry `download_url` (the same page with `?file=`, which downloads the original). Attachment files are not malware-scanned yet, so keep downloads to admins. The tool `get_attachment` returns an attachment's full extracted text a page at a time (pass the `attachment_id` that `get_email` lists); the file itself never goes to Copilot, ChatGPT or Claude. The deploy workflow sets the search app's `ADMIN_PUBLIC_URL` from the GitHub secret of the same name; without it, results carry no `view_url`.

**Putting file links on a monday.com board.** This system has no monday.com integration (CLAUDE.md §9); the agent does it in two steps:

1. `get_file_links` returns the links for the emails you mean.
2. The client's own monday.com connector (for example Claude's) writes them to the item, under your monday.com sign-in.

Ask for example: "put the files from the Acme invoice email on the Acme intake item's Files column as links". Points to know:

- **Who can open the links.** They open only for console admins (Matthew, Cody) after Microsoft sign-in. Everyone else on the board sees the link but gets "Can't open this email". This stays so until malware scanning is on and access is widened.
- **Not an official monday.com feature.** monday.com's API documents uploading files to a Files column, not adding links to it. Its own forum reports that a `"fileType": "LINK"` entry with `linkToFile` works but replaces the column's existing entries unless they are sent again, and that some writes made reads of the column fail. Try it on one test item first. If it misbehaves, use a Link column instead (one link per column), or the item's update text.
- **Links only.** The agent must never download a file to upload it to monday.com (the tool says so). Files that were never kept carry `no_link` instead of a link.

**Troubleshooting a connection.** The search app logs every request (method, path, status, whether a token was sent) and why a token was rejected, never the token. Check after a connection attempt:

```bash
az monitor app-insights query -g fs-communication-intelligence --app appi-fs-ci-dev --analytics-query "traces | where timestamp > ago(1h) and (message has 'token rejected' or message has 'mcp request') | project timestamp, message | order by timestamp desc | take 30" --query "tables[0].rows" -o tsv
```

(`-o table` prints nothing for this command; keep `--query "tables[0].rows" -o tsv`.) Only `bearer token: no` lines after you signed in means the client never got a token: look in Entra's sign-in logs, tab **User sign-ins (non-interactive)**. `token rejected: <reason>` means the server refused the token for that reason. `bearer token: yes` with 200 means it works.

### Agents: files and emails without your browser

Matthew (2026-11-18): an agent should find "every contract or set of plans" and work with them without opening links in his browser. Four MCP tools do this, in three ways, so an agent can fall back when its platform refuses one:

| Tool | What the agent gets |
|---|---|
| `find_files` | Attachments, newest first, one row per file: by file name, subject or sender, or by the text inside the files; narrowed by project, company (sender domain), legal entity, sender, mailbox, file type and dates. |
| `export_email` | An email as **Markdown** text (headers, the AI's summary marked as such, the full message, the attachment list), a page at a time; or as a **Word** file inside the answer. |
| `get_attachment` (existing) | An attachment's extracted text, a page at a time. |
| `get_download_links` | **Short-lived links** that download without signing in: every kept original file of up to 25 emails, and each email as `md` or `docx`. |
| `get_file` | One original file **inside the answer** (embedded, base64), up to 4 MB by default (`MCP_INLINE_FILE_MAX_BYTES`); larger files get a link instead. |

What to know before relying on it:
- **Links are bearer secrets.** Anyone holding one can download that single item until it expires (15 minutes by default, `FILE_LINK_MINUTES`, at most 60). Links appear in the AI platform's chat history. Each download is checked again against the grants and reader limits of the person the link was made for, and is audited (`file_link_download`). The link itself is not written to the console's own logs; whether Azure's automatic request logs keep the address (and so the link) is not checked. To end every link at once:

```bash
cd ~/fs-communication-intelligence && set -a && . ./local/azure-dev.env && set +a && PGPASSWORD="$(az account get-access-token --resource-type oss-rdbms --query accessToken -o tsv)" psql -c "SELECT ci.rotate_file_link_key()"
```

  (signed in to Azure as `svc_automation@`, which holds the operator role).
- **Files are not scanned for malware** (Defender for Storage is still required before production). The tools tell the agent to treat files as untrusted and never run them.
- **Platforms differ.** Recent bug reports say Claude.ai custom connectors reject tool answers that carry a binary file such as a PDF ([anthropics/claude-ai-mcp#1086](https://github.com/anthropics/claude-ai-mcp/issues/1086)); OpenAI lists embedded resources as supported in ChatGPT apps ([openai/mcp-extensions](https://github.com/openai/mcp-extensions/blob/main/docs/spec.md)). Not tried from either platform yet. When `get_file` fails, the agent can use `get_download_links`, or `export_email` / `get_attachment` for text. A platform's code sandbox may also block outside downloads.
- **Plans.** Text extraction gets title blocks and notes, not drawings; there is no OCR yet. For drawings the agent needs the original file (`get_file` or a link).
- Email exports are Markdown or Word; PDF is not produced (the agent can convert).

It needs database migration 0033 (the link signing key, made inside the database, so no new secret is shared between the apps). Apply it with `make azure-migrate AZ_PSQL=psql`, signed in as `svc_automation@`. Until then the link tools answer that the migration is missing; `find_files` needs 0032.

## 11. Copilot Studio with Azure AI Search or other tools

- **Don't give Copilot Studio a search index or database of the mail.** Azure AI Search isn't part of this system: PostgreSQL is the search index (L2), and there's no AI Search resource. A direct index or database connection would skip the per-person authorization, exclusions and audit; every agent must go through this MCP endpoint (L8).
- **Other tools: yes.** These include monday.com, SharePoint, Outlook calendar, Teams, Word/Excel output, and Power Automate flows to post a daily digest. Each acts with the signed-in user's own permissions in that system. The agent can combine them, for example: find actions via MCP, check the monday board, draft a report.
- If you later want Azure AI Search (for semantic ranking at higher volume), it goes behind this same API (ADR-012's `SearchBackend`), never handed to agents directly.

## 12. Admin console

A web page at `https://func-fs-ci-adm-dev-1026.azurewebsites.net/` for console admins (you, for now):

- **Overview:** the state and recent activity of email, Teams, Dialpad and Fireflies (`docs/CONVERSATIONS.md`).
- **Email processing** (`/pipeline`; the Overview until 2026-12-21): mode, schedule, backlog, message states and reasons, labels, attachment extraction, failures, and recent runs. Also **Requeue Failed**. Once migration 0038 is applied, the published and failed counts and the charts are as of the last recount, within about 10 minutes of the last capture or processing run, and a line under the heading gives the time (see Search speed, "Stored counts").
- **Schedule & Runs:** how often capture runs, its look-back, active hours, weekdays only, processing on/off, and **Run Capture Now** (look back up to 93 days). Below that, every run with its counts.
- **Connections** (under Lab): how to connect Claude, ChatGPT and Copilot Studio, with the MCP URL, sign-in URLs, scope and each platform's client ID ready to copy (§10). Needs `scripts/azure/7-connections-page.sh` once.
- **Mailboxes:** filter, approve or unapprove, exclude or un-exclude (with a reason), approve all enrolled, change mode, and exclude a person or domain in every mailbox.
- **Search (top bar, ⌘K / Ctrl+K on every page):** one search over the text of emails and the text read from their attached documents, by words and by meaning, in published mail your own grants allow. The top bar and the shortcut open a search box that shows the best matches as you type (the matching passage, with the words marked, and whether it is from the email or a named document), lists pages to jump to, and remembers your last six searches in this browser. Enter opens a result on the **Search** page; ⌘/Ctrl+Enter opens the full list. The Search page adds filters: email text or documents only, mailbox, sender, property, legal entity, label and dates (a period, or from/to days in UTC). A search returns its 25 best matches. The box searches after a short pause in typing, from 3 characters on (Enter searches at once), because every search is a full search on the server; each one is one embedding call (a few tokens) and one audited `search` event, without the search text. A single common word ("invoice") is the slowest kind of search, because the keyword half ranks every passage that contains it (since migration 0040, at most its newest 20,000): two or three words, or a filter, are faster. Timings are logged as `search timings ms` (see Search speed). Documents are searched only where their text could be read (no OCR yet); the files' names are not searched.
- **Messages:** search or list published mail by mailbox, sender, label and date. A message shows the AI summary, action and risk, labels, people, the body, and its **files**: preview (PDF, images, text), download, or the extracted text. Signature images and logos aren't processed or shown: every inline image, and any attached image of 100 KB or less. An **Open in Outlook** button appears only when the email is in your own mailbox, and opens your copy.
- **Action Items:** the same list agents get from `list_actionable`, for any person or window. With a person profile (below), it shows that person's confident items plus a separate **Possible** list, and has a panel to edit profiles.
- **Not Published:** held, restricted, bulk and failed messages, with metadata and reason only, never the subject or text.
- **Labels:** shown by name ("Payment", "Needs Approval") or by stored key (`cat_payment_billing`, `approval_required`); switch with **Labels: Names / Keys** in the sidebar. Hovering a label shows the other form. The choice is remembered in that browser.
- **Risk Analysis:** emails labelled Project Risk in the last 7, 30, 90 or 365 days: count and change against the period before, a chart per day or week, counts by category, property/project, sender company (email domain) and mailbox, how many are also urgent or need approval, and a feed with the AI's one-line risk and the full message. It also shows the risk label's measured precision and recall from Label Review. There is no risk type or severity yet, so nothing is grouped by those.
- **Reports:** pick a dataset (messages, action items, project risks, run history, mailboxes, or label review results), a date range, filters and columns, and optionally group by mailbox, sender, sender company, label, property/project, legal entity, day, week or month. Preview on screen, then export to CSV or Excel (up to 5,000 rows). The action-items dataset is exactly the Action Items list (including the person check when the person has a profile). Templates cover common reports; **Save Report** keeps a report in this browser with its date range relative ("last 30 days"). Reports hold metadata and AI proposals only (subject, sender, mailbox, date, labels, properties, entities, summary, action, risk). **Email bodies and attachment text are never exported.** Every preview and export is written to `audit_events` with the message ids it included. Cells that a spreadsheet could run as a formula are neutralized (subjects are untrusted).
- **Label Review** (formerly Label check): go through emails one at a time (from a person's action items, recent mail, project risks, or a label) and mark each label *Yes* / *No* next to what the AI said, and whether it's really an action item for the person, with a reason when it isn't (someone else's, FYI only, automated, group email, already handled). **Results** shows how often the AI is right per label (precision and recall) and, once a label has 20 checked emails with at least 5 of each answer, the "yes" threshold that would have scored best, plus how often listed action items were really each person's. Suggestions are never applied automatically. A message's **Review Labels** button opens it for review.
- **Communication Lab:** write an email (or start from a sample: invoice, change order, lien notice, failed inspection, newsletter, phishing, SSN, prompt injection), or pick a stored one. It runs the real screening, classifier, policy and routing and stores nothing. It shows a verdict ("Action item", "Project risk", "Restricted"…), each pipeline step, why, the AI proposal, every label against its thresholds, the difference from what was stored, and the message's files. Each run calls Azure OpenAI once.

**Original files.** From the deploy that includes this, processing keeps each attachment's original file (up to 50 MB since 2026-11-18) in the private container `attachments` of `stfscievidev1026`. Each distinct file is stored once, and inline signature images are skipped. Each processing pass also backfills up to 100 files for mail processed earlier. Files are **not malware-scanned** (your decision, 2026-10-28), so open unexpected downloads with care. The console serves a file only when you may read its message; restricted, held and bulk mail never get file access.

Access takes both the delegated scope `Communications.Console` and the app role `Communications.Admin` on the search API registration. Everyone else gets 403. Content goes through the same authorized search as the agents, so the console shows exactly what your Reader role allows. Every change and every lab run is written to `audit_events` (lab runs record the input hash only). The app has its own identity (`id-fs-ci-admin-dev`), with database roles `ci_operator` and `ci_search` and no mailbox access.

**One command does everything**: Azure resources, sign-in, file storage, database changes, GitHub secrets, merging the pull request, waiting for the deploy and checking the result. Run it from Cloud Shell in the repository folder (it asks you to sign in to GitHub once):

```bash
cd ~/fs-communication-intelligence && git fetch origin && git checkout matthew/nice-lovelace-4sqyit && git pull --ff-only origin matthew/nice-lovelace-4sqyit && bash scripts/azure/5-admin-console-live.sh
```

The console is the web page and its API in one Function App (`func-fs-ci-adm-dev-1026`): same address, no separate Azure Static Web Apps resource, and no cross-site setup.

The steps it runs, if you'd rather go one at a time. First see what already exists (this changes nothing):

```bash
CHECK_ONLY=1 bash scripts/azure/4-admin-console.sh
```

Then run it. It creates only what's missing, sets up file storage, applies the database migrations and creates the console's database login:

```bash
CHAT_DEPLOYMENT=gpt-4.1-mini ADMINS="matthews@finishessolutions.com" bash scripts/azure/4-admin-console.sh
```

Add the two secrets it prints (`ADMIN_FUNCTION_APP`, `ADMIN_PUBLIC_URL`) to the GitHub environment `development`, then merge the pull request (or rerun **Deploy (development)**). The migrations (`0005`, `0006`) must be applied **before** the new ingestion code deploys; otherwise the capture and processing timers fail every tick until they are. To add another admin later, rerun the script with their address in `ADMINS`.

### Files page

**Files** (sidebar, under Mail; Matthew, 2026-11-18) lists the attachments of the mail you may read, for console admins and Console Viewers alike:

- **Newest** (the default): one row per file, newest first, 50 at a time with **Load More**. A file sent with several emails, or held in several mailboxes, is listed once, with the newest email it came with and how many emails carry it. Click a file to open its email beside the list, with the preview and download; the download button on each row saves the file directly when the original is stored.
- **Folders**: Projects, Companies (the sender's domain), Legal Entities, Senders, Mailboxes, File Types and Months. Projects and Legal Entities are the names the AI found written in the email, so a file whose email names two projects is in both folders, and one whose email names none is in "No project named". Folder names are as good as the AI's reading of the email; they are not checked.
- **Search** file names, email subjects and senders, or switch to **Text inside the files** to search the text extracted from PDFs, Word and Excel files (scanned images have no text). The period defaults to the last 12 months.

It needs database migration 0032; apply it like the others, signed in as `svc_automation@`:

```bash
cd ~/fs-communication-intelligence && git pull && make azure-migrate AZ_PSQL=psql
```

Until it is applied the page says so; nothing else is affected. Signature images and logos are left out. Search words are not kept in the audit log.

### File previews

**Preview** on any stored file (in Messages, Files, Action Items, Risks and the read-only email page) shows it inside the console instead of downloading it (Matthew, 2026-11-18). On the Files page, clicking a file opens its preview straight away. How each file is shown is decided from its actual bytes, not its name or the sender's claimed type:

| Files | Preview |
|---|---|
| PDF; PNG, JPEG, GIF, WebP, BMP, SVG images; MP3, WAV, OGG, M4A audio; MP4, MOV, WebM video | Shown by the browser itself |
| Excel (.xlsx, .xlsm), CSV, TSV | Tables, the first 300 rows and 40 columns of up to 10 sheets |
| Word (.docx) | Headings, paragraphs and tables |
| PowerPoint (.pptx) | Each slide's text |
| Text, Markdown, JSON, XML, calendar (.ics), logs, saved emails (.eml) | Text |
| HTML | Its readable text (tags and scripts removed; never shown as a web page) |
| Zip | The list of files inside (nothing inside is opened) |
| Anything else (CAD drawings such as .dwg, Outlook .msg, TIFF and HEIC images, old .doc/.xls) | "No preview", plus the extracted text if there is any, and Download |

Office and zip files are read in a separate, time- and memory-limited process, as text extraction does; nothing in a file is run, and nothing from a file is inserted into the page as HTML. Files up to 30 MB can be previewed. Files are still not scanned for malware.

### Costs page

**Costs** in the console shows two figures side by side:

- **Billed:** what Azure charges for the resource group, by service and day. Azure updates it every 8–24 hours.
- **Estimated:** counted as each AI call runs. It covers OpenAI tokens and text records for masking and the prompt-injection check, priced with unit prices you can edit on the page. It is shown per processing run and per 1,000 emails.

The default prices are unverified list prices. Compare the two figures after a day of processing and correct the prices.

To set it up once:

1. Apply database migration 0013 (`db/migrate.py apply`, as for the other migrations).
2. Connect Azure's billed figures. This gives the console's identity the read-only Cost Management Reader role on this resource group only, and tells the console which subscription to read:

   ```bash
   bash scripts/azure/6-cost-dashboard.sh
   ```

A new role can take up to 30 minutes to apply. Until then the page says so.

### Choosing the AI model

The **AI Model** card on the Costs page lists the chat deployments on the Azure OpenAI account and lets you pick the one that classifies email and runs the person check. For each it shows a price, the classification cost per 1,000 emails, and this month's usage.

- **Use This Model** first classifies a synthetic test email; a model that fails is not switched to.
- New mail uses the new model from the next processing run. Mail already processed keeps its labels.
- **Use App Setting** goes back to `AZURE_OPENAI_CHAT_DEPLOYMENT`.
- New models are deployed in the Azure AI Foundry portal first. The embedding model stays text-embedding-3-large.

The list needs migration 0014 and `scripts/azure/6-cost-dashboard.sh`. That script also gives the console read-only access to the Azure OpenAI account. Until then, you can type a deployment name instead.

### Who has access

Run these in Cloud Shell or on a Mac signed in to Azure:

```bash
bash scripts/azure/people.sh list
```

```bash
bash scripts/azure/people.sh add someone@finishessolutions.com
```

`add` grants both the admin console and search from Claude, ChatGPT and Copilot; add `console` or `search` after the address for just one. `remove` takes the same arguments. Both kinds of access show everyone's captured mail, so keep the list short.

**The console's People page** (sidebar **People**) does the same in the browser: who has Console, AI Search, Email & File Links and Risks Only, grant or remove each, and next to each person their reader limits; the reader limits and the person-check profiles are managed on the same page. Changes are made in Microsoft Entra **as the signed-in admin**, with that person's own delegated Microsoft Graph token (kept in the browser tab for its hour); the console's server and identity get no new permission, and each change is in Entra's audit log under the admin's name (and in the console's history as `access_grant`/`access_remove`). Turn it on once for the admins who may change access:

```bash
ADMINS="svc_automation@finishessolutions.com matthews@finishessolutions.com codyv@finishessolutions.com" bash scripts/azure/9-console-people.sh
```

It adds three delegated Graph permissions to the "FS Communications Admin Console" sign-in app (`AppRoleAssignment.ReadWrite.All`, `Application.Read.All`, `User.ReadBasic.All`, the least-privileged set for listing and changing app role assignments) and consents them **for those people only**, not tenant-wide. Entra still refuses a change the admin could not make in the Entra portal: they also need an Entra role such as Cloud Application Administrator. Azure admin and setup at Finishes run as `svc_automation@finishessolutions.com`, so run this script signed in as that account, and make access changes in the console signed in as it too; a personal account without an Entra admin role can view the list but not change it. `REMOVE=1 ADMINS="…"` takes the consent away again. The Email & File Links role is created by the first `people.sh add … files`; the page cannot create roles. Removing your own console access asks you to type `remove`.

**View-only console** (`viewer`, role `Communications.Viewer`; Matthew, 2026-11-18). Two levels of console access:

| | Console Viewer (`viewer`) | Console Admin (`console`) |
|---|---|---|
| Overview, Search, Messages, Action Items, Risk Analysis, Knowledge, Reports (and exports), Connections | Yes, read only | Yes |
| Schedule & Runs (run timing, capture now), Mailboxes & Scope, mail rules, Not Published, requeue | No | Yes |
| Label Review answers, the Lab, Costs and prices, model choice, People and reader limits, knowledge corrections (merge, rename, hide) | No | Yes |

```bash
bash scripts/azure/people.sh add someone@finishessolutions.com viewer
```

```bash
bash scripts/azure/people.sh add someone@finishessolutions.com search
```

**Pages per person** (migration 0059; Matthew, 2026-12-22). A viewer starts with every read-only page. To leave some out, open **People & access → People → Manage** and uncheck them under **Console pages**: Files, Action items, Risks, Knowledge, Reports, Overview, Email processing, Email archive, Connections. Communications and Search are always included. An unchecked page leaves the person's menu, its link says the page is not available, and the console's server refuses its data from the next request on. The same choice applies to people with App entry; console admins always have every page. It limits pages, not records: Email archive shows the same emails as Search, an opened email still shows its AI summary and labels, and the person's AI tools keep their own limits (**MCP limits**).

The first `viewer` add creates the role on the app registration (run it signed in as `svc_automation@`); after that the console's People page can grant it (column **Console Viewer**). Like an admin, a viewer sees the mail their reading role allows: give **AI Search** too (every enrolled mailbox), or the console shows them no mail. That also lets them search from Claude, ChatGPT and Copilot. The People page flags anyone with a console role but no AI Search. Reader limits apply to viewers, and a viewer cannot remove them. Every refusal is made by the console's server (each API call checks the role); the hidden pages and buttons are only a convenience.

**Opening links without the console** (`files`, role `Communications.Files`). Use this for someone who should open the email and file links in MCP results or on a monday board, but not use the console:

```bash
bash scripts/azure/people.sh add chuckc@finishesetc.net files
```

They sign in on the read-only email page (`/read/<id>`) and can read that email and download its files, and nothing else in the console. Opening a link does not ask them to sign in again when the browser is already signed in to Microsoft (for example from connecting the AI platform in that browser): the page signs in silently, and a second link reuses the same sign-in until it expires (about an hour), then renews it silently. They see the Microsoft sign-in only when the browser has no Microsoft session, after they used Sign Out, or when the AI platform opens links in a different browser than the one they signed in with. Apps that open links in their own built-in browser (the ChatGPT app, Teams) are such a browser: it has no Microsoft session of its own, so the page shows Sign In with Microsoft and a **Copy Link** box. Signing in there once is usually remembered by that app's browser for later links; pasting the link into Edge, Chrome or Safari opens it without signing in. A web page cannot make the app open its link in the external browser. Which emails open still follows their search role: with `search`, every enrolled mailbox. The first `add … files` creates the role on the search API registration. Attachment files are not malware-scanned yet (§12), so grant this sparingly.

**Keeping some mail from one person** (reader limits, migration 0024). A limit hides matching mail from one reader in every AI tool, list, count, risk chart, knowledge result and email/file link, in every mailbox, **except emails that reader is on** (sender, to, cc or bcc) or that sit in their own mailbox. It only narrows what their role allows. Add limits in the console (**Mailboxes & Scope**, card **Reader Limits**) or with `ci limit add READER KIND VALUE --reason CODE`:

| Hide by | Value | Hides |
|---|---|---|
| Mailbox | an address | every copy stored in that mailbox |
| Person on the email | an address | every email with that person as sender or recipient |
| Domain | `example.com` | mailboxes and senders/recipients in that domain or its subdomains |
| Words in the email | words | the subject or an AI-found company name contains them, or the body or attachment text has them as a phrase |

The set for Will (2026-11-02: everything except PNS Capital and Chuck's personal or private business, except emails he is on), reader `wille@finishessolutions.com`, reason `private_business`:

| Hide by | Value |
|---|---|
| Mailbox | `chuckc@finishesetc.net` (and each other address of Chuck's) |
| Person on the email | `chuckc@finishesetc.net` (and each other address of Chuck's) |
| Domain | `pns-capital.com` |
| Words in the email | `pns capital` |

Give the reader `search` and `files` (or `viewer` for the console), never `console`: limits apply in the console too, but a console admin can remove their own. Limits are matched by the reader's sign-in address; while any limit exists, a sign-in without an address gets no results at all. "Words in the email" errs toward hiding (a newsletter that mentions PNS Capital is hidden too), and private mail that names no listed mailbox, person, domain or words is **not** hidden: add a limit for it. After adding limits, check with the reader (or `ci search` signed in as them) that a known PNS email is not found.

**Risks only, without links** (`risks`, role `Communications.Reader.Risks`, migration 0029). Use this for an agent or a person whose AI answers should show project risks but never email links, email text or anything else. A common case is an AMP agent whose answers many people see:

```bash
bash scripts/azure/people.sh add svc_amp@finishessolutions.com risks
```

- The account reaches **only published project-risk emails**, from every enrolled mailbox. This is enforced in the one SQL authorization check (`ci_retrieval.search._AUTH`), so no tool or page can widen it.
- Only the MCP tools `risk_overview` and `list_actionable` (risks part only) answer. Every other tool returns `not_available_for_risk_only_access`. The read-only email page refuses it, even with `files`.
- Answers never include `view_url`, `download_url`, `web_link`, email ids, mailbox addresses or email text. The per-mailbox counts are left out too.
- How much of each risk email it shows is chosen per account in the console under **People > Risks Only Details**. Nothing chosen means **counts and charts only** (the default). The choices are date, property, category, AI risk summary, impact & likelihood, sender's company, subject, sender and document names (attachment names and types, no files or text). Presets: Counts only, Summary, Summary + documents, Subject & sender.
- Everyone who sees that account's AI answers sees the chosen details. For a shared AMP agent, that is every AMP user of it.
- **Give it instead of `search`, not with it.** Roles add up, so `search`, `console` or Reader.Own on the same account wins and Risks Only does nothing (the People page flags it). For AMP, that means a separate account (for example `svc_amp@`) holding only `risks`, and reconnecting AMP's MCP connection signed in as it. `svc_automation@` keeps its admin roles for setup.
- Reader limits still apply on top. The first `people.sh add … risks` creates the role on the search API registration; the People page cannot create roles.

**Recurring emails that are not really risks or requests** (mail rules, migration 0030). Some emails read like a risk or a request every time but are not useful as one, for example an automated escalation notice sent from a person's own address. The bulk filter does not catch them (a real address, no unsubscribe link). In the console, **Mailboxes & Scope > Mail Rules**, add a rule:

| Field | Meaning |
|---|---|
| Subject Contains | words in the subject, at least 6 characters, any case; replies and forwards (`RE:`, `FW:`) never match |
| From | optional: only from this address |
| What Happens | **Keep searchable, leave out of risks and action items** (default), or **Do not process at all** |

"Keep searchable" changes stored mail at once and every new matching email before it is published: it stays in search, lists and the knowledge base, but is in no risk list, risk chart, action list or count. Removing the rule restores the AI's original answers. "Do not process at all" applies only to mail processed after the rule is added; such mail is not searchable (`ci process --retry-skipped` processes it in full later). The email's AI summary is not rewritten, so a search result can still show its risk line.

### Activity log

*(Matthew, 2026-12-17; migration 0044.)* The console's **Activity** page (sidebar, console admins only) lists every time someone searched, listed or opened mail: from an AI tool (Claude, ChatGPT, Copilot, AMP), the console, or a download link.

| Column | Meaning |
|---|---|
| Person | Their sign-in address. Entries from before this page was added carry only an ID; they are named once that person makes another call. |
| From | AI Tool, Console or Download Link. Empty for entries from before the page was added. |
| Action | Searched, Opened an email, Read a file's text, and so on. |
| Asked | The search words and filters (the tool's arguments, or the console page's address). Recorded from the day migration 0044 is applied. |
| Returned | How many emails came back. Click the row to list them; you see the ones your own access allows. |

Filter by person, where the call came from, action, dates, or words someone searched for.

What to know:

- **Search words are kept 90 days**, then deleted from the entry (`AUDIT_REQUEST_DAYS` on the search, admin and ingestion apps; 0 turns recording off). Who, when, the action and which emails came back are kept. The ingestion app does the deleting on its timer, so it must be running.
- **Searches made before the migration cannot be recovered.** The entries exist (back to 2026-10-28) without the words.
- **AMP is one sign-in.** Every AMP agent appears as the account AMP signed in with, not as the person who asked.
- **People are told.** The AI tools' connection page and the tool instructions say that calls are recorded and can be reviewed by administrators.
- The log is in PostgreSQL (`audit_events`), not in Application Insights; search words are never written to logs.

Turn it on: apply the migration signed in as `svc_automation@` (`make azure-migrate`); merging to `main` deploys the three apps. Until the migration is applied the page says it is not turned on, and everything else works as before.

**Direct access.** The People page also shows a **Direct Access** card when an account was given reading access in the database (`ci grant add`) instead of by a role. Such an account reads every enrolled mailbox from the AI tools and is in no Microsoft Entra list, so `people.sh list` does not show it. **Remove** ends the grant; anything that signs in as that account (AMP, if it uses it) then returns no mail unless the account also holds a role.

### Action items in two steps, and person profiles

1. **Step 1, the classifier,** tags whether an email asks *someone* to act (`action_required`, `approval_required`). It is told to say no for FYI, newsletters, marketing, automated notifications and requests to a whole group.
2. **Step 2, the person check,** runs for each person with a profile. A separate AI call decides whether the email is really *that person's* action item. It sees the profile (name, addresses, role, and who they are **not**), who the email went to directly and who was only copied. It returns a probability, the person's own action line and a reason. Rules answer first without the AI: no request, possible bulk mail, automated sender, sent by the person, or not sent to them at all.

A person's list (console, MCP `list_actionable`, `ci actionable`) is step 2's confident "yes". Its unsure answers are listed separately as **possible**. Someone without a profile falls back to a simpler rule: named by the classifier, or the email was sent to them alone.

Set up Chuck Sr. once (console: **Action items → People with a person check**, or Cloud Shell). Give every company address of his (one `--address` each; not the `chuckjr` one), and say who he is not:

```bash
ci people set chuck_sr --name "Chuck Sr." --address chuckc@finishesetc.net --not-to-confuse "Chuck Jr., whose email address contains chuckjr. Requests addressed to Chuck Jr. or sent to his chuckjr address are not Chuck Sr.'s, even when the email just says Chuck."
```

Only Chuck Sr. has a list for now; Chuck Jr. has no profile of his own.

Changing a profile only affects mail processed afterwards. To apply it to mail already processed, run `ci process --remask --limit 0` (this re-runs everything, including the classifier).

### Resolved action items

Action items show when they have been dealt with (Matthew, 2026-11-03: "it never shows when an action item has been resolved"). For every published action item (the classifier's `action_required` or `approval_required` = yes) that gets a later email in the same conversation, one small model call reads the original request and up to six replies, newest last, and answers **resolved** (done, approved or refused, signed, sent, paid, answered, or withdrawn), **in progress** (someone took it on or asked a question) or **open** (nothing in the replies settles it), with a one-line reason and the reply that settled or advanced it (`ci_email.resolutions`, `ci_processing.resolution`, migration 0026 `action_resolutions`). The check runs after processing in each run (up to 3 minutes, newest activity first) and again only when a newer reply arrives, until the item is resolved; mailbox copies of one thread share one call. A reply that merely acknowledges is not a resolution. Nothing is read outside the thread: a request settled by phone, in person or in another thread stays open until someone replies in that thread.

- **Console Action Items** has a status selector: *Open and in progress* (default), *Resolved*, *All*. Each item shows a badge with the status, the reason and who replied when.
- **MCP `list_actionable`** returns `status` and `resolution_ai` on each action item and takes `status` (`open` default, `resolved`, `all`), so an agent asked for Chuck's open items does not list what was already approved. The resolving reply is named only when the reader may read it; otherwise only the status is shown.
- **A helper processor without Graph access** (e.g. `ATTACHMENT_EXTRACTION_ENABLED=false ci process --workers 48` on a Mac during a backfill, 2026-11-03) indexes bodies but leaves attachments `not_attempted`. Afterwards `ci process --extract-pending --limit 0` requeues those published messages for the Function App, which reads the files and classifies them again (one more chat call each, since the input changes).
- **`ci resolve --limit 2000`** checks the backlog without the run's time budget, for example after a backfill (each check is one chat call of roughly 1,500 to 4,000 input tokens; resolved items are never re-checked).

Status is an AI reading of the replies, uncalibrated until reviewed. Whether a thread's replies carry the same Graph `conversationId` in every mailbox is not verified; a reply recorded under another id is not seen.

### Properties, projects and legal entities

The classifier also returns the **properties/projects** an email is about (up to 5) and the **legal entities** it names (up to 8: LLCs, LPs, trusts, funds, companies), exactly as written in the email or its attachments, never inferred. They appear in Messages, the Label check, the Lab, and agent results (`properties_ai`, `entities_ai`). Filter by them in **Messages** (Property, Entity boxes) or from agents (`search_email` / `list_email` with `property` or `entity`): a partial, case-insensitive match, so `property=willow` finds "Willow Creek Retail".

**Merging names in Knowledge (migration 0034, 2026-11-18).** Merging one Knowledge entry into another (for example "Stokes Rd" into "Gracious Gardens") now also applies to the Files folders, the Property and Entity filters, Reports and `email_stats` groupings and the Risk page's property charts, for earlier and later mail, at once and at no AI cost (`docs/KNOWLEDGE.md`). Apply the migration, signed in as `svc_automation@`; until then those pages keep using the names as written:

```bash
git checkout main && git pull && make azure-migrate AZ_PSQL=psql
```

Without a list, names appear as each email writes them ("WC Retail", "Willow Creek"). When you have the official lists, add them once; the classifier then prefers the canonical name, and aliases are mapped to it:

```bash
ci names add property "Willow Creek Retail" --alias "WC Retail" --alias "Willow Creek"
```

```bash
ci names add entity "Capital Company LLC"
```

`ci names list` shows them, `ci names remove property "Willow Creek Retail"` removes one. New names apply to mail processed afterwards; `ci process --remask --limit 0` re-runs earlier mail.

**Deploying this change:** it adds tables and columns (migrations `0008` to `0011`). Apply them **before** merging, or the new code fails on every processing run until they exist:

```bash
cd ~/fs-communication-intelligence && git fetch origin && git checkout matthew/nice-lovelace-4sqyit && git pull --ff-only origin matthew/nice-lovelace-4sqyit && make azure-migrate AZ_PSQL=psql && git checkout main
```

Then merge, set up the profile as above, and re-run the processed mail with `ci process --remask --limit 0`.

## Deploys: only what changed

A merge to `main` deploys only the apps its changes affect (`scripts/deploy-plan.sh`):

- Console only (`apps/admin`, `packages/ci_admin`): the admin app.
- `apps/ingestion` or `apps/search`: that app.
- Shared packages, `pyproject.toml`, `uv.lock` or the build script: all three apps.
- Docs, tests, scripts and workflow edits: nothing.

To deploy by hand: GitHub → **Actions** → **Deploy (development)** → **Run workflow**, then pick `all`, `ingestion`, `search` or `admin`. The test workflow (CI) also skips changes that only touch docs or Markdown files.

## What isn't done yet

- Per-folder delta sync and new-mail notifications (the hourly window is the stopgap); deletions and moves after capture aren't tracked.
- REST endpoints (MCP only for now), dead-letter alerts and dashboards, and infrastructure as Bicep (these scripts are the interim).
- monday.com Executive Hub feed.
- OCR and malware scanning for attachments (the extraction and original-file exceptions to L11 still apply).
