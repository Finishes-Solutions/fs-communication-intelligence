# Company conversations

## What ships

The ingestion app reads Teams, Dialpad and Fireflies. All sources share email's configured privacy screening, masking and 1,536-dimensional embedding backends. The email classifier also labels eligible new Teams messages, Dialpad messages and calls, and Fireflies meetings. Each approved communication gets its own searchable evidence and revision. The existing email capture, routing and backfill keep their own cursors.

Each company enrollment records the operator, dataset and activation instant T in UTC. Enable all three together for a common T. Re-enabling preserves T. The original message send time, call start or meeting start controls eligibility. The interval from T minus 720 hours up to but excluding T is for search only. An edit or late transcript keeps its original time. A missing body is held until the provider supplies text or an explicit file reference. The live feed rechecks the cutoff, active version, exclusions, connection, provider and reader at delivery. Relay independently checks the original time against T.

## Reading communications

Open **Sources → All sources** to read authorized results across sources. Select Email, Teams, Dialpad or Fireflies to narrow the list. The top search and keyboard shortcut also search across sources. Recent results use the original message time in the reader’s local time zone. A search alternates email and conversation results while preserving each search ranking. Email tools still include the advanced filters and document search.

For Teams, the reader shows sender, time, named chat or team and channel, and the known chat participants whose visible history includes the message. Channel posts show their destination. The roster identifies potential viewers. It does not establish who read the message. **View chat** or **View channel** narrows to the same container while retaining every item-level check. Use **Open in Teams** to see the original under your Microsoft account.

**With attachments** finds messages with named uploads. Select a message to see its surrounding thread, with date dividers and a separate sender and time on each message. A Teams channel thread follows the original post. A Dialpad text conversation uses the provider line and participants. Verified contact names take priority over numbers for display. Names alone never grant access.

### Conversation, Files and Analytics

A shared vCard in a Teams or Dialpad message displays as a contact with a name, organization and labeled phone numbers and email addresses when available. Select a number or address to call or email, or use the adjacent copy button. The contact is separate from the sender. It never grants access or changes a directory entry. The original message stays searchable.

In Teams and Dialpad texts, the three tabs use the same authorized messages. A Teams chat includes its visible history. Channel posts stay within their reply thread. Dialpad texts stay within the provider line and phone number set. Open **Details** for addresses, original message actions and the communication ID. When an older Dialpad text has no name, the reader checks both senders and recipients in the permitted thread. It uses a name only when that number has one unambiguous match. This lookup changes neither stored evidence nor access.

* **Conversation** opens around the selected message. Find matching words, a sender or a filename anywhere in the indexed thread, including earlier pages. Search here uses a case-insensitive text match. For a semantic query, use the main search. Select **Show in conversation** to read around a match and **Back to matches** to resume.
* **Files** lists messages with explicit files in reverse chronological order and lets you search by filename or sender. Each file has its own storage status. Return to its message to check context.
* **Analytics** counts the messages visible to you, active calendar days and files sent. The hourly grid uses your browser time zone. Hover, tap or use the arrow keys for exact counts. The same local hour on a daylight saving fall-back day counts both occurrences. Each sender’s share uses all visible messages in that thread as the denominator. File sends count references, even if two references share a stored copy. A missing transcript, a blocked item or an incomplete import limits what you see.

### Files and transcripts

Each authorized message shows its own stored files. Select a filename or **Preview** to view a copy in the console, or **Download** to save it. **Open in Teams** is a separate link to the original message. The chat body only renders message passages. Attachments, generated summaries and extracted document text are separate. The email file viewer still offers its existing text extraction.

The file worker checks active versions every three minutes. It accepts explicit Teams reference attachments with matching attachment tags, Dialpad MMS media and screened call or meeting transcripts. It ignores pasted URLs, unfurled links and markup inside attachment tags. New conversation files have a 30 MiB cap. A missing copy shows a pending or unavailable state. Check for throttling, changes to the original message, access errors and the size limit. Originals have no malware scan. Keep the source keys and temporary media URLs out of search, logs and links presented to readers.

Each file reference belongs to a communication version. Identical bytes share a SHA-256 key in the existing private evidence store. The reader must still be able to access the active item. File names are searchable. Teams and MMS file contents stay out of the text index. See Microsoft's [attachment schema](https://learn.microsoft.com/en-us/graph/api/resources/chatmessageattachment?view=graph-rest-1.0).

Use **Dialpad → Calls** to search across transcripts and recaps. Inside a call use **Find in transcript** and **Export transcript**. Dialpad recaps arrive separately. When a recap is absent, **Summarize call** uses the screened transcript and saves a searchable AI summary for the active version. Newly processed email, Teams and Dialpad summaries get their own search entries. Existing email summaries require reprocessing to add vectors. Adding a recap does not reissue project signals.

### Shared intelligence

**Intelligence** groups Search, Files, Action items, Risks, Knowledge, Reports and Label review. All seven open across the sources you can read. Use the source tabs to narrow the results. Scoped readers see Sources and permitted Intelligence pages. Label review requires admin access.

**Action items** lists suggested follow-ups and approval requests. The list and the **Reports** CSV exclude bulk and automated requests using the same rules. A proposed recipient or due date needs verification. Open the source record for context. **Email → Email actions by person** retains the mailbox routing and resolution controls. Advanced email search, file browsing, reporting and review remain available through the Email filter. **Email tools** contains Email processing (runs, message states, attachments and failures), the email archive, mailbox settings and unpublished email. **Operations** contains Activity, Overview, Schedule & runs and Costs. **Overview** covers all four sources: records received in the last 24 hours by hour (each chart has its own scale), action items, risks and files found in the last 7 days in the records you can read, and each source's connection state. Console viewers do not see the connection details or the hourly charts.

## Fireflies and duplicates

Fireflies supplies the transcript, overview, short summary, action items and keywords. We index the supplied notes separately from timed speech so that a summary is never quoted as a transcript. All passages go through screening and masking before publication. The first 30 days of history stay search-only. For meetings starting at or after activation, the email classifier uses the screened Fireflies notes. If substantive notes are missing, it uses transcript passages. Requests are grouped within the email input budget. The original recap remains separate and searchable. The classifier can flag risks, propose actions and supply labels for review. A detail missing from the notes may only be found by searching the transcript. Eligible new meetings also supply limited project evidence to Relay. Only the screened transcript can establish an instruction or a resolution. A recap can supply context for review.

Open a meeting and choose **Transcript**, **Notes** or **Analytics**. Search the transcript or select a speaker to read just their turns. The analytics view reports recording length, speaker count, words, speaking time, share of speech and words per minute (WPM). Selecting a name opens that speaker’s turns. The meeting duration includes silence. Talk shares use total speaker time. The reader keeps original timestamps separate from sentence text and reads only the published, screened version.

Fireflies publishes [recording length in minutes](https://docs.fireflies.ai/schema/transcript) and [per-speaker measurements](https://docs.fireflies.ai/schema/meeting-analytics). Speaker duration units can vary. The importer checks duration against word count and WPM or timed captions. When measurements are missing it merges overlapping intervals per speaker, counts words with timestamps and marks estimates. Missing data displays as a dash. Each read requires the current source grant. Stored speaker measurements never grant access or determine the participant roster.

A source ID is unique within its dataset and provider connection. Polling, backfill and webhook retries share this identity. Identical deliveries skip processing. An edit replaces the searchable version. When a meeting changes, only changed embedding inputs need new vectors. Vectors are reused only inside the same dataset, account, meeting start and embedding model.

When different Fireflies IDs have the same start time, title and speaker-labelled transcript, search shows the best matching authorized copy. Each copy keeps its permissions. Direct lookup still checks its own ID. Notes-only meetings, similar wording and recurring meetings with different dates are kept separate. The system does not combine different channels into one private record. Relay checks for repeat work separately.

## Reader access

1. Add the entry role once with `bash scripts/azure/people.sh add READER_UPN scoped` as an Entra administrator. In **People & access → App roles**, assign **App entry** to each additional reader. This allows sign-in without granting content. Directory assignments take effect on token renewal.
2. In **People & access → Source rules**, select a person or create a named reader group and select its members. Groups are local sets of Entra user IDs. Membership is managed in the console. Check **Source coverage** for completed streams and incomplete partitions.
3. Choose a source and add one or more rules. For two mailboxes, choose **Email → Own**, then add **Email → Specific mailbox** with the second primary SMTP address. For a single Teams chat or channel choose the exact listed container. Dialpad lines and Fireflies owners use their own container IDs. A container grants nothing about the members' other conversations.
4. **Only among selected people** is the default for a people rule. The known, nonempty audience must be complete and contained in that rule's addresses. Choose **Any conversation involving a selected person** to include outsiders. Use exact addresses. **Own** checks mailbox ownership for email and the participant roster for other sources. Channel membership alone and mentions do not confer personal read access. Fireflies invitations alone do not grant a meeting. Unresolved identities may reduce coverage.
5. **Risks only** uses the existing risk field settings and starts with counts only. **Everyone in this source** is a separate selection for each source. Review the effective rules before saving. Use a second admin for a change that includes yourself.

Group rules combine. A personal policy replaces inherited and legacy rights, including a legacy Reader.All role. An empty personal policy blocks content. To revoke immediately, save an empty individual policy and then remove app entry. Removing the last group membership leaves no fallback to old broad grants. Existing email users retain legacy behavior until managed. The policy applies to search, IDs, export, files and reports. Reader limits still narrow email. Source exclusions win. Access to a project risk never grants underlying conversation access.

### Access overview, MCP and Activity

**Console pages** (under **Manage**) chooses which pages a viewer or an App entry reader has besides communications and Search. See `docs/DEPLOY_AZURE.md` "Pages per person".

On **People & access → People**, search by name, email, group or mailbox. Filter by role, source, inherited permissions or MCP limits. **Manage** shows the saved rules, group inheritance, role restrictions, exceptions and tool limits for that person. Connect to Microsoft Entra to verify direct role assignments. The directory flags unverified roles when disconnected. **Groups** opens reader or MCP groups. Use the member checkboxes to make changes, then review the complete policy before saving.

Under **MCP limits** choose a reader or group, add data rules and check the allowed tools. A conversation rule accepts the communication ID copied from the reader. Each tool requires both a matching MCP grant and reader access to that item. Tools from one group do not unlock the data from a different group. A personal MCP policy overrides MCP group grants. A reader with no separate MCP policy history keeps existing permissions. Removing the last managed MCP group or saving an empty MCP policy blocks MCP. Grant original downloads, signed-in links, temporary links and email export independently. Treat temporary links as bearer credentials. The server checks scope and current access again when the link is used.

Under **Activity** filter by person, source, access method or action. Open an event to see which records you can still view. Older events may lack provider information.

## Agent tools across sources

AI agents (Claude, ChatGPT, Copilot, AMP) reach the four sources through the same MCP server. `source` is `all` (default), `email`, `teams`, `dialpad` or `fireflies`; every result names its `source`.

| Tool | Teams, Dialpad and Fireflies |
| --- | --- |
| `search_communications` | Search by meaning and words, with `source`, `kind`, `person` (name, address or phone number of a sender or recipient), `department` and `since`/`until`. An empty query lists the newest. |
| `get_thread` | A chat or text conversation around a message (`direction` `before`/`after` pages on), or a whole call or meeting with its notes (`offset` reads on). |
| `list_actionable` | Action items and risks. Always `open`: the resolution check reads email replies only. For a person with a profile, items naming their address are in `possible`, because the per-person check reads email only. |
| `risk_overview`, `conversation_risks` | Counted by source. Never rated, so they are `unrated` in the matrix. `conversation_risks` covers 30 days unless told otherwise, and shows a risk in full only when the reader may also open the record; through a **Risks only** rule it shows the fields chosen for that person. |
| `email_stats` | Counts with `by_source` in every group, and `group_by=source`. Mailbox groups are email only. |
| `find_files` | Files sent in chats and texts, and stored transcripts, by name, sender, project or company. The text inside these files is not indexed. |
| `find_knowledge`, `get_profile` | `conversation_results` and `conversation_activity`: people, properties, companies and meetings, counted at the time of the call. The knowledge base itself still learns from email only. |

Access is the same as everywhere else: the reader's source rules, then the MCP limits of the tool asked, applied before anything is listed or counted (`ci_retrieval.sources`). **A reader with email access only gets nothing from the other sources, and is not told they exist.** To open them, save source rules for the person or a group. An MCP limit that already allows one of these tools for a source now applies to that source too.

Records from before a source was switched on are searchable and count in totals, but were never checked for action items, risks, properties or companies. Each answer says so (`sources_note`).

Long periods in `find_files` are read newest part first. If the time runs out, `email_searched_since` says how far back the email files were read.

**Speed (2026-12-22, dev server, measured from a Mac).** `conversation_risks` timed out because PostgreSQL read the classification of every email to find a few conversations; it now takes about 3 seconds. Migration 0058 looks up call summaries and conversation files by key: one call's transcript took 28 seconds (also in the console), its summaries now 0.1 second. A year of files without search words took 45 seconds and now about 13. `get_profile` checked access rules once per mention and ran over 2 minutes for a reader whose rules allow all email; it now takes 13 to 29 seconds for the properties tried. Tested on synthetic records; how well agents use the combined answers is unmeasured.

## Provisioning

Use the existing database migration runner before updating the app packages. Migration 0041 preserves the earlier Fireflies ledger entry. Migration 0045 adds the company enrollment, publication checkpoint, partition status and reader rules. Migration 0046 adds Fireflies grouping and excludes even older meetings from the live feed. Migrations 0047 through 0049 add keyed retrieval, aggregate import progress and per-version details. Migrations 0050–0053 add source usage, independent polling, indexed recaps, private files and MCP policies. Existing Teams partitions refresh the display metadata on the next import. An unchanged message keeps its version, signal and vectors. Migration 0054 allows live Fireflies evidence from the new signal format. Migration 0058 rewrites the call summary and conversation file views for speed, with the same rows. Apply the additive ConversationDecision migration and regenerate the Prisma client in Relay. Keep the existing email roles, credentials and deployment switches intact.

Configure the ingestion identity and secret references using the names in [the example environment](../config/runtime.example.env). Use distinct account references per dataset. Enable capture and processing only on a prepared installation. The timer and signed push routes also require `CONVERSATION_SYNC=true`. The CLI uses the capture and processing switches directly.

| Source | Setup and coverage checks |
| --- | --- |
| Teams | Set GRAPH_TENANT_ID and a dedicated user-assigned managed identity TEAMS_CLIENT_ID. The existing ingestion identity reads the directory with User.Read.All. The separate Teams identity uses Team.ReadBasic.All, Channel.ReadBasic.All, Chat.Read.All and ChannelMessage.Read.All. Automatic file copying also uses Files.Read.All on the dedicated Teams identity. This gives the identity tenant-wide file read access. The copier follows only explicit message uploads. Verify both [per-user chat export](https://learn.microsoft.com/en-us/graph/api/chats-getallmessages?view=graph-rest-1.0) and [per-team channel export](https://learn.microsoft.com/en-us/graph/api/channel-getallmessages?view=graph-rest-1.0). Compare direct, group, meeting chat, standard, private, shared and reply samples. Tenant boundaries, guest visibility, retention and Graph permissions can limit coverage. Inaccessible partitions retain their earlier checkpoint. |
| Dialpad | Set DIALPAD_ACCOUNT_REF and DIALPAD_API_KEY with company [call list](https://developers.dialpad.com/reference/calllist) and [AI transcript](https://developers.dialpad.com/reference/transcriptsget) access. Configure a company [SMS event subscription](https://developers.dialpad.com/docs/sms-events) with both directions, internal messages, content export for all targets, and JWT signing using DIALPAD_SMS_SECRET. Point it at the ingestion function's dialpad/sms route. Calls without text remain held. Enable the signed recap_summary event and set DIALPAD_SMS_REPORT_ID for the approved historical content report. MMS media is copied separately. The connector does not enable recording or download call audio. |
| Fireflies | Set FIREFLIES_ACCOUNT_REF, FIREFLIES_BACKEND=api and FIREFLIES_API_KEY. Verify the visible [transcripts](https://docs.fireflies.ai/graphql-api/query/transcripts) and owners against the company roster. Configure the [signed V2 webhook](https://docs.fireflies.ai/graphql-api/webhooks-v2) for meeting.transcribed, including resends, at fireflies/meetings with FIREFLIES_WEBHOOK_SECRET. Verify delivery for another owner. Polling also runs without the webhook. |

### Teams only

Use `ci conversations teams enable --actor OPERATOR` for the active dataset. Set `CONVERSATION_SYNC=true` and `TEAMS_HISTORY_ENABLED=true` on ingestion. The history timer tests for pending work every three minutes and stops reading Graph once the original 30-day window is complete. Live polling runs on its own schedule. A retry starts from completed team and account checkpoints. Leave the worker enabled until the history watermark is present. If Graph refuses the roster for a chat, the worker leaves that chat out, continues with other chats, and marks the account incomplete. The same chat can affect multiple accounts. When refused member lists are all that is left, the 30-day import finishes and the watermark's `roster_gaps` counts the accounts affected (2026-12-23; before, it read everything again every three minutes without end). Any other failure is still retried. Check **Overview** or **People & access → Source rules → Source coverage**. Relay's conversation switch controls project evaluation only. Capture and search work without it.

### Run the pilot

Under the intended active dataset, use the following operator commands. Add `--confirm-production` only for an authorized production run. Enable all three once the account settings are present. Start live polling at enrollment. Run the bounded history streams separately so one provider can be retried independently.

```sh
ci conversations all enable --actor OPERATOR
ci conversations teams history
ci conversations dialpad history
ci conversations fireflies history
ci conversations dialpad sms --file /private/approved-messages.jsonl
ci conversations teams status
ci conversations dialpad status
ci conversations fireflies status
```

Each SMS export row is a JSON object with a stable id, original created_date in epoch milliseconds, target object with id and email, contact metadata and text_content. A synthetic example follows.

```json
{"id":"msg-1","created_date":1796342400000,"target":{"id":11,"email":"a@example.org"},"contact":{"email":"b@example.org"},"text_content":"Example message"}
```

The importer accepts only the frozen historical interval. Without an approved body export, report the historical text gap separately. A traffic report or delivery count cannot establish message coverage. Treat missing text, inaccessible partitions or missing roster entries as gaps. Inspect the source status and reconcile expected users and counts before claiming completeness. Do not enable recording as part of capture.

In **Schedule & runs**, set the live interval, local time zone, active hours and weekdays separately for Teams, Dialpad and Fireflies. Default polling is every five minutes. The timer checks for due work once a minute. **Run now** queues one connection. Pausing a schedule leaves signed events, backfill, reconciliation, file copying and directory refresh independent. Email retains its existing schedule. **Costs** separates estimated usage from Azure billing. Billing data can lag the service meters.

Use `ci conversations PROVIDER live` for a manual poll or `ci conversations PROVIDER reconcile` to re-read the latest 30 days, including late transcripts and edits. Reconciliation preserves original time eligibility. An explicit Teams deletion withdraws the record. A provider's omission from a page does not imply deletion. Use exclusions for other withdrawals. Set `CONVERSATION_SYNC=false` to stop timer and webhook processing. Use `ci conversations all disable --actor OPERATOR` to suspend publication and capture without resetting T.

### Import a longer history once

The first import covers the 30 days before activation. To go further back, run `ci conversations all backfill --days 60 --actor OPERATOR` (31 to 365 days before now, once per source; needs migration 0056). It records the request. The ingestion timers `teams_backfill`, `dialpad_backfill` and `fireflies_backfill` then import the earlier part in resumable steps and stop. These records are screened, masked and embedded for search only: no labels, action items, risks or Relay signals. Dialpad exports texts and calls separately. Teams reads by last change, so an old message edited recently is included. If Microsoft refuses a chat's member list, that chat stays withheld, the import finishes, and the watermark's `roster_gaps` counts the accounts affected.

Matthew requested 60 days on 2026-12-21, back to 2026-10-23 02:12 UTC.

### Older Fireflies meetings for one reader

`ci conversations fireflies archive --days N --actor OPERATOR --reader OBJECT_ID` imports Fireflies meetings from before the current history (31 to 1095 days, once; needs migration 0061 and a finished backfill). The start of the current history becomes the source's `private_before`, and `private_to` is the one Entra account that may read older meetings. The limit is set in the same statement as the longer history and is part of the shared access check, so it holds for the console, AI tools, counts, files and names, and also for readers with an "all Fireflies" rule. It grants nothing by itself: the reader still needs a Fireflies source rule. A host does not see their own archived meetings here either.

The `fireflies_backfill` timer imports 14 days at a time, for search only, and stops at the boundary (stream `backfill-private`). Only meetings the API key's account can open are found. A meeting whose host has no Fireflies seat is kept under `host:<address>`; ordinary imports still leave those out. A meeting that closes between listing and reading is skipped.

Matthew requested this on 2026-12-23 for meetings back to February 2025. Fireflies privacy settings do not change copies already imported here.

### Dialpad departments

A call or text through a department, office or call center line keeps that line's name in `details.department`, including a call that a person answered after it rang the department. Rows show it as "via" the department, the Dialpad page filters by it (shareable as `department=`), and `search_communications` takes `department` with the exact name. It is a display and search field only: it never grants access. Texts sent from a person's own number have none, even if that person belongs to a department. `ci conversations dialpad departments` fills it in for records stored before 2026-12-21. It reads the call list and text export again but no transcript, and makes no AI call.

### Phones and AI notes

At 900 pixels or narrower the console uses a bottom tab bar, and tables become cards at 700 pixels. An opened message fills the screen, and the device's Back returns to the same place in the list. Fireflies notes and AI recaps are Markdown. The console builds headings, lists, bold text and web links from them and never inserts them as HTML.

### Profile photos

Staff show with their Microsoft 365 profile photo beside email, Teams messages and Dialpad calls and texts. People without one, and everyone outside the company, keep their initials. The ingestion app's `profile_photos` timer checks hourly and reads Graph once a day with the `User.Read.All` permission it already holds, keeping one small image per account (`profile_photos`, at most 100 KB). A match needs the exact email address or alias, or a Dialpad number that belongs to one person only; a name never matches. `POST /api/photos` returns photos only for the addresses asked, to people who can open the console or the read-only page. A photo is display only and grants nothing.

### Relay handoff

**Use the built-in worker for project risk decisions.** The separate Communication Intelligence connection under Connections supports local rules and searches. The built-in listener reuses the email worker's signed-in MCP connection. Do not paste a provider key or the MCP URL into that form.

1. Deploy the updated search, admin, ingestion and Relay worker builds with their migrations. Use the same worker and ledger that already process email. Leave the new listener off during setup.
2. In Communication Intelligence, open **People & access → Source rules** and select the account signed in to Relay. Include every email grant it still needs in the same policy. Choose **Project signals only (Relay)** separately for Teams, Dialpad and Fireflies. If the worker has MCP limits, include the same sources and the **Read live Relay signals** tool. These rules let the worker fetch live project facts without permission to search private text or read history. Assign Fireflies reading rights separately to people who need meeting search.
3. If Relay already has a working email reader role, keep it. For a new account, assign App entry as described above and sign in. For a local worker, use the Entra settings in Relay's example environment and run `npm run signin` in the Relay folder. A mock AMP endpoint cannot match your actual projects.
4. In the **hosted worker's app settings**, set `RELAY_CONVERSATIONS=shadow` and restart the worker. Local development uses the same variable in Relay's .env file. Keep the risk listener active and confirm the global pause is off. Shadow applies to this listener only. It leaves existing email modes in place.
5. Check **Relay → Triage → Conversation reviews** after a qualifying new Teams post, Dialpad message or call, or Fireflies meeting. Check the source coverage panel and worker log if none arrive. Verify that the pilot produced no AMP write. An old meeting or a duplicate owner copy should produce no new decision.

Relay reads `list_project_signals`; the tools agents use are under **Agent tools across sources**. The ordered feed contains a version ID, original time, activation time, project hints, topic tags, risk or change-order numbers and a direction, update, resolution or review signal. The transcript, amounts, contact details and file links stay out of AMP.

The default is off. Shadow advances its own ledger so pilot events are not replayed when writing starts. After the pilot, writing requires RELAY_CONVERSATIONS=writing, the existing risk listener in writing mode, integration authentication, unpaused writes and an active AMP integration. AMP's review setting controls whether confirmation lands on the register or in proposals.

For a review, copy the communication ID from Relay and paste it into the Communications search box with the default source selected. The server rechecks the reviewer's own access. A reviewer without a grant can see the project risk and request verification from someone with access.

### One risk across sources

The shared Risks page lists authorized findings. AMP owns the project register. Several findings can refer to a single AMP risk. Relay checks the project, live register, existing creation receipts, pending raises and proposals. An exact project and risk number or a unique matching change order can identify the record. Two orders on one project, conflicting references and loose trade matches need review. New evidence can append a note without changing the risk score or replacing its description. An email that follows a conversation can also match the existing risk.

For a new call, chat or meeting, automatic closure requires a clear statement identifying the resolved risk or approved order, a single project code, a live risk and proof in Relay that it raised that record. A reference such as AQ-123 R-12 is scoped to its project. An approval gap also requires an exact approved order in AMP with an approval time. Work completion alone cannot establish approval. Check the latest risk activity and active version before confirming. The listener sends human-created risks, unclear or stale evidence, unmatched approvals and conflicts to review. The email listener retains its existing judge and checks approval for risks created from work instructions.

The pilot uses shadow mode. No automatic change order, approval or accounting entry is issued. Financial amounts need independent supporting records. Marking a conversation reviewed only updates the Relay ledger.
