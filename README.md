# Finance Agent

A personal finance logger as a Telegram bot, built on the
[OpenMinion 0.1 Python SDK](https://github.com/openminion/openminion). You chat with it
like a normal person ("makan siang 25rb", "salary 6m"), and it records your income and
expenses, answers questions, and sends monthly summaries. The bot speaks Indonesian and
English; the user picks the language on first contact.

Built for the Cortensor Hackathon #5. The project targets OpenMinion 0.1.27, verified with offline compatibility tests and restored-state SDK bootstrap/reopen checks. Prior bounded real-model bot/outbox acceptance used 0.1.26 and does not establish real-model acceptance on 0.1.27. Cortensor Portal (gemma4) and a custom OpenAI-compatible development backend are configurable. Live deployment is separate from source updates.

## Demo and Telegram bot

- [Watch the demo on YouTube](https://youtu.be/FBLGsRlKq_Y).
- [Open Daily Financial Agent on Telegram](https://t.me/DailyFinancialAgent_bot).

The hosted bot uses the configured external model provider to interpret financial
messages. Use synthetic examples when trying the demo; do not send credentials or
sensitive financial information. To evaluate with your own isolated state and bot,
follow the setup instructions below.

## Polling and reply responsiveness

A background poller receives Telegram updates; the main thread alone owns SQLite,
financial processing, preview validation and atomic delivery-result acknowledgement.
Each batch is persisted before the next polling offset is acknowledged. Receipt
failures retain the same unacknowledged batch for retry.

The active bot dispatches network-only sends to two bounded daemon slots, with at
most one send per owner in flight. A third independent slot acknowledges callbacks
best-effort; a stalled acknowledgement cannot gate text. Workers capture the real
transport before reply collectors are installed, never access SQLite, and retain
slot/row reservations until main-thread result commit. Send ordinals within an
update still wait for earlier pending/failed sends, including retry backoff; only
callback predecessors are ignored. Existing cross-update retry semantics are
unchanged: a backoff reply does not prevent another update's reply overtaking it.
The eligible scan skips busy owners beyond the first 100 rows (large backlogs can
still cost main-thread SQL/materialization time). Explicit legacy processors retain
synchronous delivery unless async delivery is requested.

Replies to private user messages carry the original incoming `message_id` in
Telegram `reply_parameters`, including processing notices, delayed AI answers,
summary/recent commentary and split chunks. The durable outbox keeps that binding
across delivery retries and restarts, even after the inbox payload is cleared.
`allow_sending_without_reply=true` permits delivery if the original was deleted.
Callback-origin replies do not infer an origin from the bot's button message;
inputs without an explicit valid message ID remain unthreaded.

Deletion previews are revalidated immediately before available dispatch and again
when binding the delivered message on the main thread. Expiry, changed/deleted
targets, or an unusable message ID fail closed with durable clarification, never
renewed authority. A stale button may remain visible remotely but cannot authorize
a deletion. Results are collected before processing new callbacks.

Scheduling waits are 50 ms, not an end-to-end latency guarantee. INFO outbound
metrics contain only method, duration, queue wait from outbox created_at (unknown
for legacy NULL), outcome and error class; no content, chat or capability values.
The callback socket timeout is 3 seconds, independent of long polling. Send timeouts
are deliberately unchanged to avoid increasing ambiguous-send duplicates.

Shutdown stops future dispatch and bounds outbound-worker joins to 200 ms total.
In-flight urllib calls cannot be forcibly cancelled and may finish after local
shutdown; daemon workers never mutate the closed database. Poller/model cleanup
can still exceed a process manager's grace period (its configuration is unchanged).
Financial mutations remain deduplicated; remote acceptance before local result
commit/crash or shutdown retains an at-least-once duplicate-message window.
This change does not alter the AI queue or establish real Telegram latency.

## Read-only optional commentary health

Inspect optional summary/recent jobs separately from the existing foreground monitors:

    PYTHONPATH=src .venv/bin/python -m finance_agent.commentary_health --db /absolute/path/finance.db

The command opens SQLite read-only and reports status counts without snapshots,
routing or user content. Exit codes: 0 for no failed commentary, 1 for failed work,
and 2 for inspection errors, missing commentary tables or legacy schemas. Pending
jobs are reported but not classified as stalled. This command installs no scheduler
or alerts and does not change existing foreground monitor contracts.

## Optional commentary alerts (standalone, opt-in)

Dry-run by default, with no state/lock writes or network calls:

    PYTHONPATH=src .venv/bin/python -m finance_agent.commentary_monitor_cli --db /absolute/path/finance.db

Explicit notification mode requires an existing private state directory, a new
commentary-only state path, and environment variables `FINANCE_MONITOR_BOT_TOKEN`
and `FINANCE_MONITOR_CHAT_ID` (explicit admin destination):

    PYTHONPATH=src .venv/bin/python -m finance_agent.commentary_monitor_cli --db /absolute/path/finance.db --notify --state /private/monitor/commentary.json

`--state` is valid only with `--notify`. Never reuse foreground/pending monitor
state. The strict state schema binds `kind=commentary`, canonical database path
and one last-successfully-notified failed count. Corrupt, old or mismatched state
fails closed. A private 0600 lock serializes inspection, sending and atomic/fsynced
state acknowledgement; DB/sidecar path collisions and direct symlinks are rejected.
Use a trusted private existing directory, not a directory writable by other users.

Only failed-count changes send aggregate alerts, with one recovery after a
successfully sent failure alert. Initial healthy observations, unavailable/legacy
inspection and inspection errors never send recovery. Failed sends leave the
acknowledged count unchanged for retry. Remote acceptance before local state
commit/crash can duplicate a notification (at-least-once delivery). Outputs contain
aggregate status/counts and exception class only, not job payloads or error text.
Exit codes are 0 healthy, 1 failed commentary, 2 configuration/state/inspection/send
errors (including unavailable/legacy schemas). Pending counts do not imply a stall.

This optional CLI installs no schedule, performs no migrations or queue mutations,
and leaves existing foreground/pending scheduled modules and launchers unchanged.
Source and synthetic fake-transport tests do not establish live alert delivery.

## Optional commentary pending-age alerts (standalone, opt-in)

Inspect pending summary/recent commentary independently of failed-job alerts:

    PYTHONPATH=src .venv/bin/python -m finance_agent.commentary_pending_cli --db /absolute/path/finance.db --threshold-seconds 900

The default is read-only dry-run, without state/lock writes or network calls.
Age uses the original inbox receipt time as an explicit proxy, which may
overestimate commentary age; no creation timestamp is fabricated. The inclusive
threshold defaults to 900 seconds. Aggregate fields distinguish old ready work,
old work waiting for retry, and unknown age (missing, invalid or future receipt
times). Done/failed jobs are excluded. Attention is not proof of a stalled worker.

Explicit delivery additionally requires `--notify --state /private/monitor/commentary-pending.json`
and `FINANCE_MONITOR_BOT_TOKEN` plus `FINANCE_MONITOR_CHAT_ID`. Use a new state path
in a trusted private existing directory. Never reuse any other monitor's state.
State binds `kind=commentary_pending_v1`, canonical database and threshold.
Changing the threshold requires a separately reviewed state path/reset.

Only count/class changes send an alert, not continuously increasing age. A
recovery follows only a successfully acknowledged attention alert. Inspection
errors or unavailable/legacy schemas do not clear state or imply recovery.
Failed delivery leaves state unchanged for retry. As with the failure monitor,
remote acceptance before local acknowledgement can duplicate a notification.
Only operational aggregates and exception classes are exposed, never snapshots,
user identities or raw errors. Exit codes: 0 healthy, 1 attention, 2 configuration,
state, inspection or delivery error. No queue mutation, migration, scheduler or
production activation is included. Existing monitors remain unchanged.

## Read-only queue health check

Run with the project interpreter and an explicit existing database path:

    PYTHONPATH=src .venv/bin/python -m finance_agent.queue_health --db /absolute/path/finance.db

The command reports aggregate inbox/outbox status counts only. It never reads message
payloads or raw error messages, performs migrations, retries work or sends notifications.
Exit codes: 0 means no failed work observed, 1 means failed work exists, and 2 means
inspection failed. A missing database is not created. No failed work does not prove
Telegram/provider availability or detect every stalled pending item. Scheduling and
alert delivery are separate operational integrations, not installed by this command.

## Queue monitoring core (not scheduled)

`finance_agent.queue_monitor.check_and_notify(database, state_path, send)` builds on
read-only queue inspection. The caller supplies an existing private state directory
and a synchronous sender that raises on delivery failure. A separate CLI supports
Telegram delivery, but no credentials or cron installation are included.

Read-only default (no transport or monitor state writes):

    PYTHONPATH=src .venv/bin/python -m finance_agent.queue_monitor_cli --db /absolute/path/finance.db

Explicit notification mode requires `--send --state /private/existing/directory/monitor.json`
and environment variables `FINANCE_MONITOR_BOT_TOKEN` and `FINANCE_MONITOR_CHAT_ID`.
The CLI does not load `.env` automatically or reuse a customer chat destination.
Provision credentials through a private service environment, never command arguments.
The Telegram sender requires an accepted response with a message ID before recording
acknowledgement. Exit codes are 0 for no failed work, 1 for failed work (even when
an alert was sent/suppressed), and 2 for configuration, inspection, state or delivery
failure. Dry-run does not preview deduplication state. Real Telegram delivery and
scheduling require separate operational approval.

It alerts when failed inbox/outbox counts change and sends one recovery notice when
both return to zero. Unchanged counts are suppressed; changed item identities with
the same counts are not detected. Inspection errors never masquerade as recovery.
Corrupt or mismatched state fails closed. A private atomic state file acknowledges
successful sends; an advisory lock serializes cooperating monitors. State and lock
paths must not overlap the observed database or its SQLite sidecars. Send failures
retain the previous acknowledgement for retry. A remote acceptance followed by a
local crash can still duplicate an alert. The monitor does not detect all stalled
pending work or establish provider/Telegram availability. Alerts contain aggregate
counts only, not transaction text, owner IDs or raw exception messages.

## Aged pending inspection (not scheduled)

    PYTHONPATH=src .venv/bin/python -m finance_agent.pending_health --db /absolute/path/finance.db --threshold-seconds 900

This standalone read-only inspector reports aggregate pending ages and separates old
ready work, scheduled retry backoff, and work blocked by an earlier pending/failed
item using the application's ordering rules. The inclusive default threshold is
15 minutes, an operational attention threshold rather than proof of a dead worker.
The current adapter deadline is 180 seconds; repeated attempts and legitimate
single-worker backlog can exceed the attention threshold.

New outbox rows store their actual creation timestamp. Startup adds the nullable
column idempotently without backfilling historical rows. Legacy NULL timestamps
use the associated inbox receipt as an explicit proxy, which can overestimate reply
age; unmigrated schemas remain readable. Output reports actual/proxy counts and
mixed age bases. Invalid or future timestamps are unknown age, not healthy. Exit codes: 0 no aged pending,
1 attention required, 2 inspection error. No payloads, identities or raw errors are
printed. The monitor CLI supports explicit `--pending` mode with
`--threshold-seconds 900`; dry-run remains the default. To send, add `--send` and
use a SEPARATE private `--state` file, never the failed-work monitor's state.
The pending state is bound to the database and threshold. Alerts deduplicate counts
and classifications, not ever-increasing age; recovery sends once. Unknown-age
pending rows also require attention. A threshold change requires a new state file
or an explicitly reviewed reset, avoiding a false recovery under a new policy.
This opt-in mode is not enabled in the production schedule. It does not change
retry/discard state and cannot distinguish active inference from a stalled worker.

## How it works

```
Telegram -> durable inbox -> bounded OpenMinion worker
                              -> validated transaction proposal -> SQLite + reply outbox
                              -> grounded financial question    -> reply outbox
```

- **AI-first recording.** Every supported free-text transaction is interpreted by
  OpenMinion. The backend validates the JSON schema, currency, category, amount and
  transaction direction before committing. The local parser validates amount safety;
  it does not select the stored category or provide a recording fallback.
- **Failure handling.** Invalid or ambiguous proposals prompt clarification. Runtime
  failures retain the durable input for bounded retry. No financial write occurs on
  interpretation failure. Model calls run outside SQL transactions.
- **Private runtime defaults.** The bot launcher sets `umask 077` before loading
  configuration or starting Python. New SDK files and directories default to private
  permissions, unless a dependency explicitly overrides them. Existing state requires
  a separate permission audit; this does not encrypt or delete stored history.
- **Minimal application diagnostics.** MCP interpretation diagnostics do not duplicate
  transaction payloads. Agent initialization, answer and callback acknowledgement
  failures log exception class names rather than exception messages. This does not
  redact historical logs or audit third-party SDK telemetry.
- **Grounded answers.** Questions receive backend-computed daily and monthly context.
  Common interrogative prefixes are routed read-only before incidental edit words
  such as `amount`, `category` or `change`. Destructive language remains subject to
  the conservative deletion guard; this does not authorize question-shaped edits.
  Slash edit/delete and onboarding remain deterministic.
  `/recent` (`/terakhir`) first queues the unchanged last 10 transactions, then adds
  AI-selected insights from aggregates of exactly that displayed window. Notes,
  transaction IDs, dates and owner identity are excluded from model context.
  Each currency is aggregated separately; insights never imply monthly/all-history
  totals. Invalid output or model failure leaves the official list available.
  Both read-only insight paths reuse durable snapshots and outbox ordering.
  `/summary` (`/ringkasan`) first queues the unchanged authoritative numeric summary,
  then asks AI to select one or two explanatory fact codes from the same durable
  aggregate snapshot. The backend validates that selection and renders localized
  ID/EN prose; model prose, numbers, unknown fields and duplicate fields are rejected.
  Empty ledgers support an explicit no-recorded-activity insight. Failure or timeout
  leaves the official summary available without recursively calling AI.
  Summary periods use half-open calendar-month boundaries in each user's selected
  IANA timezone, converted to UTC for queries; currencies are never combined or converted.
  `/recent`, daily question context and budget periods use that same preference.
  Select a zone with `/timezone America/New_York`, or search by city with
  `/timezone New York` and confirm a result. `/zonawaktu` is an alias.
  Telegram does not supply a timezone automatically. Onboarding asks after currency;
  existing users remain unset and are prompted before free-text processing or reports.
  Stored transaction instants remain UTC. Daylight saving follows the selected zone.
  Changing timezone changes reporting boundaries, not historical transaction timestamps.
  Internal service callers without a preference use UTC; the bot requests selection
  rather than presenting reports in an assumed zone. Existing durable snapshots keep
  their original reporting period and timezone.
  Only aggregates, currency, explicit month and selected language reach the summary
  model, not notes, owner identity or arbitrary historical category labels.
  Summary/recent snapshots, official outbox chunks and inbox completion commit
  atomically before optional inference. Later same-owner deterministic commands can
  proceed; records, questions, edits and deletes retain their existing owner barriers.
  Commentary has its own durable status, eight-attempt runtime retry/backoff and
  reserved ordinal. Invalid selections finish official-only. Retry/restart never
  rebuilds a snapshot from changed ledger or preferences. Original reply routing is
  retained before inbox redaction. Terminal jobs retain identity but redact snapshot
  and routing. Completed model results survive local commit failure in memory.
  At most one optional job is admitted after each foreground pass. The existing
  single model worker performs no SQL or Telegram calls; a running optional call
  still delays later AI calls (no new model concurrency). Inference can consume
  provider credits and take up to the adapter's 180-second deadline.
  The schema extension is transactional/idempotent and runs only on bot processing,
  never module import or monitor inspection. Legacy routing is backfilled only from
  retained validated private inbox messages; missing routing fails closed and failed
  legacy work stays failed. Production schema activation requires separate approval
  and backup/rollback inspection. The ledger `user_version` remains unchanged.
  Operators can use `queue_cli list --queue commentary`, then explicitly authorized
  `retry`/`discard --queue commentary --id ... --apply` with the existing `--db` option.
  Pending/failed snapshots are never automatically deleted; normal cleanup redacts
  terminal jobs only. Old-schema monitor and existing inbox/outbox inspection remain
  compatible. A crash before completion may repeat
  inference, but not create duplicate outbox rows. Telegram itself has no idempotency
  key: a crash after remote acceptance but before local acknowledgement can still
  redeliver a message (existing at-least-once transport limitation).
  Confirmation buttons and reply retries do not invoke the model again.
- **AI edits (amount/category only).** Use `change #1 to $6.50`,
  `ubah #1 menjadi 25rb`, `change coffee category food`, or
  `ubah terakhir kategori makan`. References are an explicit `#id`, an exact unique
  note (case-insensitive), or `last`/`terakhir` (highest owned sequence). Ambiguity
  requests clarification rather than guessing. One field changes per request.
  English bounded forms also include `please change coffee category to food` and
  `the last amount was wrong, it should be $7`.
  Additional bounded forms include `kategori pentol tadi ganti makanan`,
  `nominal #1 ganti 7rb`, and `yang barusan nominalnya salah, harusnya 7 ribu`.
  `tadi` on a named reference still requires one exact unique note, not a fuzzy
  match; `yang barusan` means the latest owned ledger row and is rechecked before
  completion. Questions, negations and conditionals are conservatively rejected.
  Category input is conservatively limited to one alphabetic word; AI chooses the
  stored category code. Unsupported edit/delete phrases are intercepted before
  recording. This is a bounded grammar, not arbitrary-language coverage.
  The model receives only the scoped target snapshot, never an owner id; the backend
  rechecks status, full snapshot and reference resolution before an atomic edit,
  readback confirmation, outbox enqueue and inbox completion. New amounts must match
  the source exactly in the original transaction currency. `/edit` remains unchanged
  and amount-only.
- **AI deletion requests, never AI deletion execution.** Additional bounded forms include
  `hapus pembelian pentol yang terakhir`, `yang barusan salah, hapus saja`, and
  `tolong hapus transaksi nomor 3`, `please delete transaction number 3`, and
  `the last transaction was wrong, delete it`. These normalize to the same trusted references;
  original wording is retained for safety checks and AI intent validation.
  All forms still require a separate confirmation button before deletion.
  Use `hapus transaksi pentol terakhir`,
  `delete last pentol`, `delete #1`, `hapus terakhir`, or `delete coffee` (exact unique
  case-insensitive note). `last` means highest owned sequence, including for a matching
  note. The backend resolves targets; the model validates intent only using strict
  JSON with no tools, identity or target fields. Negated, question, conditional,
  compound, bulk and ambiguous requests clarify, never record or create a confirmation.
  This deliberately bounded grammar is not arbitrary-language understanding.
  Inference runs outside SQL on the existing bounded worker. Completion rechecks the
  pending inbox, full target snapshot and original reference, then atomically queues
  the existing confirmation capability and completes the inbox. Nothing is deleted
  until the user presses the confirmation button on its delivered preview (amount,
  localized category and note). The single-use capability is bound to user/chat/message,
  expires after five minutes, and rejects a changed target. `/delete` remains supported.
- **Latency and privacy.** Recording, supported edits and deletion intent validation
  consume provider credit and send entry text (plus the selected transaction snapshot for edits) to the configured
  model. The bot sends a processing reply while inference runs. Tests are synthetic;
  model interpretation, Telegram delivery and production deployment need separate approval.

**Money safety.** The database (`db.py`) is the single source of truth. The user is always
identified by the authenticated Telegram `user_id`, never by anything the model produces,
so one user can never read or write another user's data. Every write is read back from the
database before the bot confirms it, so the bot never reports a save it cannot verify.

## Setup

Requirements: Python 3.11+, a Telegram bot token from @BotFather, and credentials for
the selected model backend. Cortensor Portal is the default project target; Portal
and Gemma4 are optional under the hackathon rules. The `lapakvip` backend option
supports the configured custom OpenAI-compatible endpoint.

Use a new private checkout, a separate demo bot and a synthetic ledger for evaluation.
Do not point this checkout at a running bot's database or SDK state. Setup writes the
project's agent configuration; it is not a production upgrade command.

```bash
python3.11 -m venv .venv
source .venv/bin/activate
# Reviewed lock target: CPython 3.11 on Linux x86_64.
pip install --require-hashes --only-binary=:all: -r requirements-linux-py311.lock
pip install --require-hashes --only-binary=:all: -r requirements-build.lock
pip install --no-deps --no-build-isolation -e .
pip check

cp .env.example .env
# edit .env: TELEGRAM_BOT_TOKEN, CORTENSOR_API_KEY
# Keep shell-sourced values quoted where needed. Never paste credentials into logs.

# Private SDK state for this new evaluation checkout only.
umask 077
export HOME="$PWD/.openminion/demo-home"
mkdir -p "$HOME"
export FINANCE_DB="$PWD/demo-finance.db"

# Build the config once in this fresh checkout. The script also registers the
# historical MCP helper; the active finance path uses tool-free SDK turns.
PY="$PWD/.venv/bin/python" bash openminion/setup_agent.sh

bash run_bot.sh
```

## Locked installation and CI

`requirements-linux-py311.lock` pins runtime dependencies and distribution SHA256
hashes for CPython 3.11 on Linux x86_64. `requirements-build.lock` separately pins
the editable-install build tools. The runtime lock pins OpenMinion 0.1.27 and
certifi 2026.11.20; it is not a production upgrade script or a universal lock.
Other platforms/Python versions need separate resolution and verification.

GitHub Actions performs a hash-verified clean install, dependency/import and shell
checks, then a synthetic ledger reopen/ownership smoke check. It does not access
credentials, call models/Telegram, or run the intentionally private test suite.
Local rehearsal is distinct from an observed successful hosted Actions run.

For reviewed lock updates, use uv 0.11.23 `pip compile pyproject.toml` with
`--python-version 3.11 --python-platform x86_64-unknown-linux-gnu --generate-hashes`.
Constrain approved versions with a sanitized `name==version` file, never a raw
freeze containing host-local wheel URLs. Revalidate a genuinely fresh environment
and the private suite before committing an update. Hashes verify distributions,
not vulnerability absence; advisory review remains a separate check.

## Commands

- Send plain text to log a transaction: `kopi 20rb`, `gajian 6jt`, `lunch 25k`
- `/summary` (`/ringkasan`): this month's totals and category breakdown
- `/recent` (`/terakhir`): last 10 transactions
- `/language` (`/bahasa`): change language
- `/currency` (`/matauang`): choose IDR or USD, without converting historical records
- `/edit <id> <amount>` (`/ubah`): edit using the original transaction currency
- `/delete <id>` (`/hapus`): request a single-use deletion confirmation
- `/help`: help

Financial operations are restricted to private chats. Questions are routed before transaction parsing. Negative, multiple or ambiguous amounts are rejected. Transaction identifiers increase per user and are never reused after deletion. Production migration requires a consistent backup, isolated restore verification, and explicit operator approval.

## Reproduce the useful workflow

After setup, use the separate demo bot in a private Telegram chat:

1. Send `/start`, select English, then IDR.
2. Send `coffee 20rb` and wait for the final saved confirmation, not just the processing reply.
3. Send `/recent` and verify the owned transaction is shown as IDR 20,000.
4. Send `/summary` and verify the official monthly expense includes that transaction.
   AI commentary is separate and can fail without removing the numeric summary.
5. Ask `How much did I spend today?` and compare the answer with the synthetic ledger.

Expected outcomes above are acceptance criteria, not a claim that this checkout has
already passed Telegram/model acceptance. A fresh ledger containing only that expense
must report monthly expense 20,000 IDR. Do not send the next financial change before
its predecessor finishes. Inference latency and clarification are possible.

See [FINDINGS.md](FINDINGS.md) for tested workflows, evidence boundaries and limitations.

## Verification and local tests

The maintainer's test suite is intentionally local and is not part of the public
repository. A public clone cannot run `unittest discover -s tests`; use the workflow
above for functional reproduction. Installing the package or passing a dependency
check alone does not demonstrate model inference or Telegram delivery.

Maintainers with the private local suite can run:

```bash
python -m unittest discover -s tests -v
python tests/test_parser.py
python tests/test_db_service.py
```

## OpenMinion building blocks used

- **Runtime** (`openminion.api.APIRuntime`, `submit_turn`, turn-handle `result`):
  a lazily constructed shared runtime, used on the bounded worker for model-backed
  recording, supported edits, deletion-intent validation, questions and insights.
- **Tool-free turn boundary**: the active `FinanceAgent.answer` adapter explicitly
  supplies `allowed_tools=[]`. This expresses the intended restriction; current
  adversarial runtime enforcement still requires a separate acceptance gate.
- **Caller-owned delivery**: `deliver=False` and `caller_handles_delivery=true` leave
  finance replies to the application's durable outbox, not the SDK transport.
- **Sessions**: versioned session keys scope turns by application operation and caller.
  Financial ownership is enforced by the authenticated bot/backend, not session names.
- **Providers**: generated configuration selects Portal/gemma4 or a custom
  OpenAI-compatible backend. Configuration intent alone does not prove the model used.
- **Historical MCP experiment**: setup still registers a read-only stdio interpretation
  helper and policy rule. The current recording path calls `interpretation.interpret`
  through `answer`, not the legacy `FinanceAgent.interpret` MCP method. Do not claim
  current production MCP execution based on the setup script.

See [FINDINGS.md](FINDINGS.md) for version-scoped observations, upstream reports,
limitations and actionable feedback. The source pins OpenMinion 0.1.27; historical
0.1.3/0.1.4 findings do not establish defects in 0.1.27. A newer SDK release is not
required merely to prepare this submission.
