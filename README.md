# personal finance

Personal finance transaction loaders for two PostgreSQL databases.

- **database**: PostgreSQL — `finance` and `parents_finance`
- **backend**: Python
- **frontend**: Metabase

Both databases use the same two-level taxonomy
(`expense_type` → `categories` → `subcategories`) and the same loader code in
`db/finance_base.py`. They differ only in their taxonomy rows, their merchant
rules and a few database-specific policies. See
[Database schema and rebuild](ddl/README.md).

## setup

```sh
uv sync --frozen --group dev
uv run pre-commit install
```

`--frozen` installs exactly what `uv.lock` pins without re-resolving. CI runs
`uv sync --locked` and `uv run --locked`, which additionally fail if `uv.lock`
has drifted from `pyproject.toml` instead of re-resolving it.

Secrets come from OpenBao on rpi4. `python -m scripts.bao_secret_status` lists
which names OpenBao holds and never prints a value. The OpenBao token stays on
rpi4. A value already exported in the shell wins, so a one-off override still
works.

`env-sample` lists the optional non-secret settings. Copy it to `.env` only if
you need to change one of them. Do not put a secret in `.env`.

## categorizing e-transfers

Categorize pending Interac e-transfers from downloaded statements, one transaction
at a time. Choose an existing category/subcategory for each transfer; the same
recipient can have different purposes. Each answer saves that expense immediately.
Already loaded expenses are skipped. Merchant auto-match rules stay unchanged.

```sh
uv run --frozen python -m scripts.categorize_etransfers --filepath ~/Downloads/ws-debit.csv
# Or use --folder ~/Downloads/wealthsimple/ for overlapping exports.
```

The default statement type is `ws_debit`; `--type` selects another existing loader.
Normal statement filters still apply. Enter the displayed subcategory ID to save,
`s` to skip, or `q` to quit. Rerunning resumes with transfers still pending.
Regular loading reports unmatched e-transfers as `manual_context_required`, with
no research-packet lookup or LLM call.

For an agent, ask: “Categorize my e-transfers from this statement; ask me what
each transaction was for.” The agent should run the read-only queue command:

```sh
uv run --frozen python -m scripts.categorize_etransfers --filepath ~/Downloads/ws-debit.csv --list
```

Its JSON contains `transactions` (ID, date, merchant, signed cost) and live
`choices` (category/subcategory names and IDs). Ask the user about each transaction,
showing its date, recipient, and amount. Map only their explicit answer to a listed
subcategory; clarify ambiguous answers. Never infer purpose from a recipient or
research the transfer. Save each answered transaction with:

```sh
uv run --frozen python -m scripts.categorize_etransfers --filepath ~/Downloads/ws-debit.csv \
  --transaction <transaction_id> --subcategory <subcategory_id>
```

Use the same input arguments throughout. Unanswered transactions stay pending;
repeat `--list` to resume. Reapplying a saved answer reports `duplicate` without
changing its category. This workflow inserts pending expenses; it does not edit
already loaded transactions or create taxonomy entries.

Both databases answer with `--subcategory <subcategory_id>`. For
`parents_finance`, add `--database parents_finance`. It queues the rows held for
manual context: Interac e-transfers and descriptors containing `e-tfr`,
`e-transfer`, `tfr-to`, `tfr-fr`, `tfr to `, `cash with`, `cad draft` or
`draft #`, or a word starting with `chq` or `w/d`. A row that an existing rule
matches is loaded by the rule, not held.

```sh
uv run --frozen python -m scripts.categorize_etransfers --database parents_finance \
  --type td_debit --filepath ~/Downloads/td-debit.csv --list
```

## weekly pipeline reminder

`scripts.pipeline_reminder` counts the days since the pipeline skills last ran
and posts a short reminder to the Discord finance channel through the existing
`DISCORD_ALERT_URL` webhook.

```sh
# record that a pipeline skill ran (the two pipeline skills call this first)
uv run --frozen python -m scripts.pipeline_reminder --record

# print the reminder message without posting it
uv run --frozen python -m scripts.pipeline_reminder --dry-run

# post the reminder
uv run --frozen python -m scripts.pipeline_reminder
```

The run stamp is the git-ignored `.pipeline-last-run.json` at the repository
root. When it is absent, or when the newest saved pipeline artifact (research
packet, review record, gold set, approval record) was modified on a later
calendar day than the stamp, that artifact's modification time gives the last
activity date.

The reminder runs on rpi5 as a user cron job. The crontab entry for `nathan`
runs every Monday at 09:00 (rpi5 local time):

```cron
0 9 * * 1 cd /home/nathan/.local/share/mypersonalfinance-reminder && DISCORD_ALERT_URL=http://127.0.0.1:30007/alert /usr/bin/python3 -m scripts.pipeline_reminder >> /home/nathan/cron-logs/pipeline-reminder.log 2>&1
```

`--record` also copies the resolved state to
`~/.local/share/mypersonalfinance-reminder/.pipeline-last-run.json` on rpi5. If
that sync fails, the run is still recorded locally and a warning is printed.
The rpi5 directory holds `scripts/pipeline_reminder.py`, `scripts/__init__.py`,
`secrets_bao.py`, `utils/repo_paths.py` and `utils/__init__.py` from this
repository. The rpi5 job posts through the local alert bot at
`http://127.0.0.1:30007/alert`, the same route as the Postgres backup cron
script, and does not need `python-dotenv`. After changing any of those files,
copy them to rpi5 again:

```sh
ssh rpi5 'mkdir -p ~/.local/share/mypersonalfinance-reminder/scripts ~/.local/share/mypersonalfinance-reminder/utils'
scp scripts/pipeline_reminder.py scripts/__init__.py rpi5:/home/nathan/.local/share/mypersonalfinance-reminder/scripts/
scp secrets_bao.py rpi5:/home/nathan/.local/share/mypersonalfinance-reminder/
scp utils/repo_paths.py utils/__init__.py rpi5:/home/nathan/.local/share/mypersonalfinance-reminder/utils/
```

## tests and lint

```sh
uv run --frozen python -m unittest discover -s tests -p 'test_*.py'
uv run ruff check
uv run ruff format --check
```

1113 tests, all offline: no database, no network. CI runs the same two gates on
Python 3.13 — `pre-commit` and the full unit suite — so a red test fails the PR.

Note the discovery form. `tests/` is not a package, so
`uv run python -m unittest tests.test_x` fails; use `discover -s tests`.

## testing against a copy of prod

`scripts/local_test_db.py` runs a disposable Postgres 19 container on port 5433
and copies both prod databases into it. It reads prod only: `pg_dump` and
`SELECT count(*)`. It then checks every table's row count against prod.

```sh
uv run --frozen python scripts/local_test_db.py up
```

`up` prints the export line. Run it, then use the copy like prod:

```sh
export POSTGRES_CONNECTION_STRING=postgresql://postgres:postgres@127.0.0.1:5433
uv run --frozen python -m scripts.load_transactions --type ws_debit \
  --filepath ~/Downloads/statement.csv --database finance
```

An exported `POSTGRES_CONNECTION_STRING` wins over OpenBao, so that shell writes
to the copy and not to prod. Open a new shell, or unset the variable, to go back
to prod.

- `down` stops the container and keeps the copy for the next `up`.
- `docker-clean` removes the container and its copy.
- `up` copies prod again only when it creates the container. Run
  `docker-clean` first to refresh a stale copy.
- `up` refuses a copy that failed before the row-count check. Run
  `docker-clean`, then `up`, to copy prod again.

## loading transactions

Load card or bank transactions from files:

```sh
uv run --frozen python -m scripts.load_transactions --type cibc_mc --filepath statement.csv --database finance
uv run --frozen python -m scripts.load_transactions --type cibc_mc --folder statements/ --database finance
```

`--type` comes from the registry in `sources/registry.py`:
`amex`, `amex_annual`, `bmo`, `canadian_tire`, `cibc_mc`, `rbc_cc`, `rogers`,
`simplii_debit`, `simplii_visa`, `td_debit`, `td_visa`, `ws_debit`, `ws_credit`.
`--database` is required and is `finance` or `parents_finance`. Every type
needs `--filepath` or `--folder`.

Load Wealthsimple transactions from a CSV written by the Wealthsimple
downloader (see [downloading Wealthsimple transactions](#downloading-wealthsimple-transactions)):

```sh
uv run --frozen python -m scripts.load_transactions --type ws_debit --filepath ws-debit.csv --database finance
uv run --frozen python -m scripts.load_transactions --type ws_credit --filepath ws-credit.csv --database finance
```

## expense source accounts

Both databases store the account that paid each new expense in
`expenses.source_account`, a nullable `text` column with no default. `NULL`
means unknown; an empty or whitespace-only value is rejected by the database
check. The stored value is a stable account code, never a display label,
filename, card number or empty string.

The import `--type` must be an exact key in `CARD_TYPES` in
`sources/registry.py`. Missing, blank, padded, differently-cased or
unregistered types are rejected before any expense write. Parser selection
still uses the selected type; only the persisted account identity is
normalized:

| Import type | Stored value | Label in `myfinanceweb` |
| --- | --- | --- |
| `amex`, `amex_annual` | `amex` | Amex |
| `ws_debit` | `ws_debit` | Wealthsimple Debit |
| `ws_credit` | `ws_credit` | Wealthsimple Credit |
| `simplii_debit` | `simplii_debit` | Simplii Debit |
| other registered types | registry key | registry description |
| no source (all existing rows) | `NULL` | Unknown |

Existing expenses keep `NULL` permanently. There is no backfill, and a
statement replay never fills a historical row. Splits inherit the source
through `expense_id`; category edits, cost adjustments, comments and capital
flags leave it intact.

Duplicate checks compare the expense key `(date, merchant, cost)` first. For a
known source, an existing row matches when its source is that account or
`NULL`. A historical `NULL` match suppresses a known-source import and leaves
the row `NULL`; `ws_debit` and `ws_credit` can both exist for the same key;
`amex` and `amex_annual` are the same account. The same comparison drives the
processor precheck, database check, manual e-transfer lists/saves and
`scripts/shadow_audit.py`. A lookup with no source must identify a single
expense; otherwise supply the source or an explicit expense ID
(`get_expense_id(..., source=...)` / `expense_id=...`).

The final write is a guarded `INSERT ... SELECT ... WHERE NOT EXISTS` for the
historical `NULL` case plus `ON CONFLICT ... WHERE source_account IS NOT NULL
DO NOTHING RETURNING id` for concurrent known-source races. An outcome is
`INSERTED` only when PostgreSQL returns an id; no row means `DUPLICATE`, and
unrelated database errors propagate. The two partial unique indexes are
created in `ddl/finance/expenses.sql` and `ddl/parents_finance/expenses.sql`
before the old global `(date, merchant, cost)` constraint is dropped.

Manual e-transfer categorization uses the statement's selected `--type` for
its pending list, interactive saves and explicit `--transaction` saves.
`myfinanceweb` in `mykube` shows the Source Account on each transaction, as a
filter and in a grouped Source Accounts card; the labels above map stored
codes, `NULL` is Unknown, and an unmapped code falls back to the raw code.

## database rebuild

`ddl/` rebuilds both databases from scratch: schema, constraints, and taxonomy,
with 0 `expenses` rows. Merchant seed rows are gitignored and regenerated from
live, because this repository is public and those rows name real merchants.

[ddl/README.md](ddl/README.md) has the apply order, the schema-vs-seed split,
the export command, and the rebuild recipe. The short version:

```sh
uv run --frozen python -m scripts.export_ddl_seed --database finance
uv run --frozen python -m scripts.verify_spec_claims   # checks ddl/ against live
```

`verify_spec_claims.py` needs a live connection and `gh`, so it is not in the
unit suite and never runs in CI. Run it before and after editing `ddl/`.

## downloading Amex Canada transactions

The unattended Amex workflow requires macOS and Python 3.12+. The default
Browserbase route requires Browse CLI and `BROWSERBASE_API_KEY`. The BrowserOS
route starts BrowserOS neo when needed, then connects to `BROWSEROS_MCP_URL`
(default `http://127.0.0.1:9010/mcp`). Both routes read `AMEX_USER` and
`AMEX_PASSWORD` from OpenBao; grant Full Disk Access to the
terminal app so `macos-messages` can read the incoming Amex SMS code.

```sh
uv run --frozen python -m scripts.download_amex_transactions \
  --output-dir ~/Downloads/amex \
  --database finance
```

Download the latest statement activity without loading it into PostgreSQL. Use
`--database parents_finance` when that is the intended loader target; the
argument is required only to produce the correct handoff command, because the
downloader never connects to PostgreSQL or runs the loader. The workflow
supports an account with exactly one Amex card. `--months` accepts specific
months as well as `latest`.

`AMEX_BROWSER_BACKEND` comes from OpenBao, where it is set to `browseros`; an
exported value still wins. That route opens a task-owned tab, reuses its authenticated profile
when available, and otherwise fills `AMEX_USER`/`AMEX_PASSWORD`, selects SMS
delivery, reads a recent Amex code through `macos-messages`, and submits it.

After authentication, automation navigates `Statement` → `Export Statement
Data` → `Go to Statement Activity`, dismisses the first-run welcome dialog when
present, opens `Download`, selects CSV, retrieves the session download archive,
moves the single CSV into `--output-dir`, validates it through `AmexStatement`,
and prints the exact `python -m scripts.load_transactions` command. Run that command
separately when ready to load.

Security boundaries:

- Amex credentials are read from OpenBao and entered only into
  the live Amex login form. Recent MFA codes are used only in memory for the
  form; credentials and codes are never printed or passed as CLI arguments.
  `BROWSERBASE_API_KEY` is required only to start the remote session.
- Session state and statement data are used only for this run and may not be
  committed.
- Keep `--output-dir` outside the repository. Existing files are never silently
  overwritten.
- SMS MFA and the Trust Device prompt are handled automatically. CAPTCHA or
  other security challenges may require user action; the tool does not bypass
  Amex controls or use Playwright.

Troubleshooting:

- Missing `BROWSERBASE_API_KEY`: export it before running, e.g. by sourcing the
  shell secrets file that defines it.
- BrowserOS endpoint unavailable: confirm `BROWSEROS_MCP_URL` points at its
  local MCP endpoint. The route starts BrowserOS neo and waits up to 30s.
- `macos-messages` cannot read SMS: grant Full Disk Access to the terminal app
  in macOS System Settings, then rerun.
- Missing download after CSV selection: confirm the session download archive
  contains exactly one CSV, then retry with a fresh session.
- Authentication timeout: rerun and finish login/MFA within five minutes.
- Missing `Statement`, `Export Statement Data`, CSV, or `Download`: Amex likely
  changed the page; stop and update the locators before retrying.
- Existing or stale partial file: choose another output directory or move the
  named file first. The downloader will not overwrite it.
- Parser validation failure: retain the completed export locally and update
  `AmexStatement` for the observed schema; do not load the file first.

Manual authenticated acceptance test:

1. Run the downloader with an empty output directory and the intended database.
2. Complete login/MFA in the live session.
3. Confirm automation opens statement export, selects CSV, and downloads one
   complete file.
4. Confirm the output file parses to exactly `date`, `merchant`, `cost`, and
   `cc_category`.
5. Confirm the printed loader command contains the saved path and selected
   database but is not executed automatically.
6. Run the downloader again with the same statement filename and confirm it
   refuses to overwrite the first file.

## downloading Wealthsimple transactions

The Wealthsimple downloader logs in through BrowserOS neo, the same local
browser the Amex BrowserOS route uses, and scrapes the account's activity page.
It reads `WS_EMAIL`, `WS_PASSWORD`, `WS_TOTP_SECRET`, `WS_DEBIT_LINK` and
`WS_CREDIT_LINK` from OpenBao. `WS_TOTP_SECRET` is the setup key
shown when an authenticator app is added to the Wealthsimple account.

```sh
uv run --frozen python -m scripts.download_wealthsimple_transactions \
  --output-dir ~/Downloads/wealthsimple \
  --database finance \
  --account debit \
  --since 2026-09-01
```

`--account` is `debit` (chequing) or `credit` (credit card). `--since` is the
oldest transaction date to keep; pick a date that overlaps the last load, and the
loader's `(date, merchant, cost)` duplicate check skips rows already loaded. The
downloader writes `ws-<account>-<since>-<today>.csv`, validates it through the
`ws_debit` or `ws_credit` parser, and prints the exact `python -m scripts.load_transactions`
command. It never connects to PostgreSQL or runs the loader.

Login is unattended. After the password, Wealthsimple offers a passkey for about
two minutes; the downloader then clicks `Try another way` and enters a TOTP code
generated from `WS_TOTP_SECRET`. It leaves "Don't ask me for a code for the next
30 days" unticked. A run that starts already logged in skips login entirely.

The activity page lists 50 rows per `Load more` click under date headings. The
downloader clicks `Load more` until it loads a row older than `--since`, then
reads every row's description, type, amount and date heading.

Security boundaries:

- Credentials and TOTP codes are sent only inside BrowserOS fill requests to the
  loopback MCP endpoint, and only after the page is on `wealthsimple.com`. They
  are never printed, logged, or passed as CLI arguments.
- The page reader returns visible activity text only; it never reads cookies,
  storage, or form values.
- Keep `--output-dir` outside the repository. An existing file is never
  overwritten, and a failed run leaves no partial file.

Troubleshooting:

- `interactive security challenge`: Wealthsimple showed a screen other than the
  login form, passkey prompt, or authenticator prompt (for example an SMS or
  CAPTCHA step). Log in once by hand in BrowserOS neo, then rerun.
- `rejected the TOTP code twice`: check `WS_TOTP_SECRET` and the Mac's clock.
- `Reached 200 Load more clicks`: `--since` is further back than the account's
  history goes in 10,000 rows; pick a later date.
- `page changed`: Wealthsimple changed the login or activity page; update the
  bridge in `scripts/wealthsimple_browseros_bridge.py` before retrying.

### registered contributions

Download TFSA, RRSP and FHSA contributions, using the same login:

```sh
uv run --frozen python -m scripts.download_wealthsimple_contributions \
  --output-dir ~/Downloads/wealthsimple
```

It exports the last 12 months of activity for every open and closed TFSA, RRSP
and FHSA account, then compares the deposits with the contribution total Wealthsimple
shows for each plan. It saves `ws-contributions-<today>.csv` only when all match
to the cent, and prints the loader command. It never connects to PostgreSQL.
Deposits outside the dates of Wealthsimple's total, such as last year's TFSA
deposits in January, are kept but not checked, and a warning counts them.

Load the file into `finance`, then read the room left per plan and tax year:

```sh
uv run --frozen python -m scripts.load_registered_contributions \
  --filepath ~/Downloads/wealthsimple/ws-contributions-2030-01-31.csv
```

Loading a file twice adds nothing. If the database holds a contribution that the
file lacks, the loader lists it by id and stops. Either the file is older than the
last load, or a deposit bounced or changed and the listed row must be deleted.
This check starts at the file's first contribution, so it misses an older bad row.

FHSA deposits use the calendar year, including January and February. The loader
keeps earlier FHSA deposits for lifetime tracking. To backfill beyond 12 months,
use a reconciled export covering the entire period through the latest load across
all three plans. The automatic download alone cannot recover older history.

Once a year, enter the room that CRA My Account shows:

```sql
INSERT INTO contribution_room (plan, tax_year, room)
VALUES ('TFSA', 2030, 1000.00), ('RRSP', 2030, 2000.00), ('FHSA', 2030, 8000.00)
ON CONFLICT (plan, tax_year) DO UPDATE SET room = EXCLUDED.room;
```

`contribution_status` shows room, contributed and remaining. TFSA withdrawals are
not subtracted, because they restore room only in the next year's CRA figure.

- `do not match`: a deposit may still be pending, or may have bounced. Try again
  in a few days, then compare the export with Wealthsimple by hand.
- `Unknown ... money movement`: a new kind of deposit, such as a transfer from
  another institution. Decide whether it counts, then update
  `services/registered_contributions.py`.
- `outside its download directory`: `BROWSEROS_DOWNLOAD_DIR` does not match the
  browser's download folder.


## bank downloader safety

The Simplii, TD, Rogers Bank, CIBC and Triangle downloaders share one command
skeleton, `scripts/download_cli.py`, so each applies the same checks. Before it
reads credentials or opens a browser, a run refuses an `--output-dir` inside the
repository, an `--until` earlier than `--since`, and an output file that already
exists. The statement is created readable by you only (`0600`) and is never
overwritten. The raw browser exports are deleted after the merge, and a file the
parser rejects is deleted too. When the browser run fails, each bank prints its
bridge's own error message (`CibcError`, `TriangleError`, `RogersError`,
`TdError`, `SimpliiError`) or a security-challenge message. Every other error
prints only `<bank> browser download failed; ... rerun`; add
`--show-browser-error` to append the raw error, which can include page text. Amex
and Wealthsimple keep their own flow and do not get these checks. Never commit
statement data.

## downloading Simplii transactions

The Simplii downloader signs in to Simplii online banking through BrowserOS neo,
the same local browser the Amex BrowserOS route uses, and exports account activity
from the bank's *Download Transactions* page. It reads `SIMPLII_USER` (the card
number) and `SIMPLII_PASSWORD` from OpenBao, plus an optional
`SIMPLII_ACCOUNT` (the wanted account's last four digits) when several accounts of
that type match. A new BrowserOS tab starts signed out even when another tab is
already signed in, so every run signs in.

```sh
uv run --frozen python -m scripts.download_simplii_transactions \
  --output-dir ~/Downloads/simplii \
  --database finance \
  --account debit \
  --since 2026-09-01
```

`--account` is `visa` (the Cash Back Visa card) or `debit` (chequing). `--since` is
the oldest transaction date to keep and `--until` defaults to today; both are
applied in the export form, which offers an explicit From/To date range. The
downloader selects the account, chooses `All within date range` and
`Spreadsheet (CSV)`, triggers the export, moves the file into `--output-dir`,
validates it through the `simplii_visa` or `simplii_debit` parser, and prints the
exact `python -m scripts.load_transactions` command. It never connects to PostgreSQL or runs the
loader.

That form is the only CSV route: the account detail and Transaction History pages
have no export control. `BROWSEROS_DOWNLOAD_DIR` must point at the browser's own
download directory (usually `~/Downloads`), because BrowserOS saves the export
there under the bank's fixed name `SIMPLII.csv`; the downloader moves it out and
refuses to overwrite an existing file.

Security boundaries:

- Credentials come from OpenBao only, are never printed or passed as CLI arguments,
  and are filled only after the page origin is confirmed to be a `simplii.com`
  host.
- A CAPTCHA or any other screen the bridge cannot complete unattended ends the run
  with an actionable error; nothing is bypassed or retried in a loop.
- Step-up verification (`Verify your identity`) is risk-based. When the offered
  method is a text message and the machine can read it through `macos-messages`,
  the run chooses it and enters the code itself. Otherwise it says which methods
  Simplii is offering and waits, leaving the screen to you; approve the push, take
  the call, or choose the text message and type the code in that tab, and the
  download continues by itself. It never requests a code it cannot read, and it
  gives up when the sign-in timeout closes.
- Output checks are the shared ones in [bank downloader safety](#bank-downloader-safety).

Troubleshooting:

- `requires an interactive security challenge`: Simplii served a CAPTCHA. Sign in
  by hand in BrowserOS neo, then rerun.
- `step-up verification`: expected, not an error. Complete the method the run
  names in the open BrowserOS tab (or pick another one in the dropdown), and the
  download continues when you are signed in. If nobody completes it within the
  sign-in timeout the run exits nonzero with what to do next.
- `lists N debit accounts to download`: more than one account matches the request.
  Set `SIMPLII_ACCOUNT` to the wanted account's last four digits.
- `outside its download directory`: `BROWSEROS_DOWNLOAD_DIR` does not match the
  browser's download folder.
- `page changed`: Simplii changed the form. Update the verified UI facts block at
  the top of `scripts/simplii_browseros_bridge.py` before retrying.
- `did not keep the requested ... selection`: the export form reset mid-run; rerun.

Manual authenticated acceptance test:

1. Run the downloader for `--account debit` into an empty output directory and
   confirm the printed handoff names the `simplii_debit` type.
2. Run it again for `--account visa` and confirm the handoff names `simplii_visa`.
3. Confirm both saved files parse to exactly `date`, `merchant`, `cost`,
   `cc_category`.
4. Confirm a later `--since` yields fewer rows than the earlier run's file.
5. Run the same command again and confirm it refuses to overwrite the file.

## downloading TD transactions

The TD downloader signs in to TD EasyWeb through BrowserOS neo and exports the
joint chequing account or the Cash Back Visa as CSV. It reads `TD_USER` (the
username or access card number) and `TD_PASSWORD` from OpenBao.
When TD asks for two-step verification, the run has the code texted to the number
ending in `TD_VERIFICATION_PHONE_SUFFIX` (its last four digits, from OpenBao) and
reads it from this machine's Messages (the terminal needs Full Disk Access). Any other verification screen is left to a person: the run prints one
notice, posts the same text to the Discord alert bot when `DISCORD_ALERT_URL` is
set, and then waits up to five minutes for the signed-in page.

```sh
uv run --frozen python -m scripts.download_td_transactions \
  --output-dir ~/Downloads/td \
  --database parents_finance \
  --account debit \
  --since 2026-06-06
```

`--account` is `debit` (chequing) or `visa`. `--since` is the oldest transaction
date to keep and `--until` defaults to today. TD keeps about 18 months, so an older
`--since` is refused before anything opens. Chequing is one export of the range set
in the account's date filter. The Visa exports one statement period at a time, so
the run downloads every period that overlaps the range, then merges them. Rows are
kept only when dated inside `--since` to `--until`, because a statement period can
start before `--since`. The downloader validates the file through the `td_debit` or
`td_visa` parser and prints the exact `python -m scripts.load_transactions` command. It never
connects to PostgreSQL or runs the loader.

`td_debit` skips transfers, e-transfers, bill and card payments, ATM and mobile
deposits, payroll deposits and government benefits before loading. The same
parser serves `finance`.

TD saves every export as `accountactivity.csv` in the browser's own download
directory, so `BROWSEROS_DOWNLOAD_DIR` must point at that directory. The bridge
moves each file into a private temporary folder at once, and the downloader
deletes that folder after merging. Output checks are the shared ones in
[bank downloader safety](#bank-downloader-safety).

Security boundaries:

- Credentials come from OpenBao only, are never printed or passed as CLI arguments,
  and are filled only after the page origin is confirmed to be a `td.com` host.
- A CAPTCHA ends the run with an actionable error; nothing is bypassed or retried
  in a loop.
- The run signs out of TD and closes its tab when it finishes.

Troubleshooting:

- `requires an interactive security challenge`: TD showed a CAPTCHA. Sign in by
  hand in BrowserOS neo, then rerun.
- `did not complete sign-in before the timeout`: verification did not finish in
  five minutes. Sign in by hand in BrowserOS neo, then rerun.
- `did not offer a text to the number` or `could not read it`: sign in by hand
  once, then rerun.
- `TD offers a different saved card than TD_USER`: TD remembered another card.
  Sign in by hand once with the right one, then rerun.
- `rejected the login credentials`: check `TD_USER` and `TD_PASSWORD`.
- `did not keep the requested date range`: the filter reset mid-run; rerun.
- `lists N ... accounts`: more than one account matches the request.
- `outside its download directory`: `BROWSEROS_DOWNLOAD_DIR` does not match the
  browser's download folder.
- `page changed` or `Timed out waiting for TD ...`: TD changed a page. Update the
  verified UI facts block at the top of `scripts/td_browseros_bridge.py`.

Manual authenticated acceptance test:

1. Run the downloader for `--account debit` into an empty output directory,
   let it complete any texted code, and confirm the handoff names the `td_debit`
   type.
2. Run it for `--account visa` and confirm the handoff names `td_visa`.
3. Confirm both saved files parse to exactly `date`, `merchant`, `cost`,
   `cc_category`.
4. Confirm a later `--since` yields fewer rows than the earlier run's file.
5. Run the same command again and confirm it refuses to overwrite the file.

## downloading Rogers Bank transactions

The Rogers downloader signs in to Rogers Bank self-serve through BrowserOS neo
and exports the Rogers Red World Elite Mastercard activity as CSV. It reads
`ROGERS_USER` and `ROGERS_PASSWORD` from OpenBao. Rogers' identity
verification offers several delivery options; the run selects the one ending in
`ROGERS_VERIFICATION_PHONE_SUFFIX` (the phone's last four digits, from OpenBao)
and reads the texted code from this machine's Messages app
(`wait_for_sms_code` in `scripts/browser_common.py`), so no one has to relay the
code. The code is never printed or logged.

```sh
uv run --frozen python -m scripts.download_rogers_transactions \
  --output-dir ~/Downloads/rogers \
  --database parents_finance \
  --since 2026-06-06
```

`--since` is the oldest transaction date to keep and `--until` defaults to today.
Rogers offers about 13 statement months, so an older `--since` is refused before
anything opens. There is one card under the login and no `--account` flag; a
login showing several cards is an error. The export is one statement month at a
time from the transactions page, so the run downloads every month that overlaps
the range (including `Current transactions`), then merges them. Rows are kept
only when dated inside `--since` to `--until`, because a statement month can
start before `--since`. The downloader validates the file through the `rogers`
parser and prints the exact `python -m scripts.load_transactions` command. It never connects to
PostgreSQL or runs the loader.

Rogers saves every export as `transactions.csv` in the browser's own download
directory, so `BROWSEROS_DOWNLOAD_DIR` must point at that directory. The bridge
moves each file into a private temporary folder at once, and the downloader
deletes that folder after merging. Output checks are the shared ones in
[bank downloader safety](#bank-downloader-safety).

Security boundaries:

- Credentials and the verification code come from OpenBao and Messages only, are
  never printed or passed as CLI arguments, and are filled only after the page
  origin is confirmed to be a `rogersbank.com` host.
- A CAPTCHA ends the run with an actionable error; nothing is bypassed or retried
  in a loop.
- The run signs out of Rogers Bank and closes its tab when it finishes.

Troubleshooting:

- `requires an interactive security challenge`: Rogers showed a CAPTCHA. Sign in
  by hand in BrowserOS neo, then rerun.
- `did not complete sign-in before the timeout`: sign-in stalled for five
  minutes. Rerun.
- `did not offer the approved verification option`: the identity dialog changed
  its options. Check in BrowserOS neo which option ends in
  `ROGERS_VERIFICATION_PHONE_SUFFIX`.
- `sent a verification code by SMS but this machine could not read it`: Messages
  access is missing or the code did not arrive in three minutes. Check Full Disk
  Access for the terminal, then rerun.
- `rejected the login credentials`: check `ROGERS_USER` and `ROGERS_PASSWORD`.
- `page changed` or `Timed out waiting for Rogers ...`: Rogers changed a page.
  Update the verified UI facts block at the top of
  `scripts/rogers_browseros_bridge.py`.

## CIBC Mastercard transaction download

Secrets are in OpenBao. `BROWSEROS_MCP_URL` is optional; set it in the shell or
`.env`. Keep BrowserOS neo running. `BROWSEROS_DOWNLOAD_DIR` must
match its download directory. Run from an interactive terminal, or from an
agent as described in [Code prompts in agent runs](#code-prompts-in-agent-runs):

```sh
uv run --frozen python -m scripts.download_cibc_transactions \
  --output-dir ~/Downloads/cibc \
  --database parents_finance \
  --since 2026-10-01 --until 2026-10-31
```

`--database` is required (`finance` or `parents_finance`); this workflow uses
`parents_finance`. `--until` defaults to today. Starts before December 11, 2011
are refused. The sole eligible CIBC Mastercard is selected; zero or multiple
cards stop the run rather than guessing.

CIBC automatically sends a push containing a six-digit verification code when
required. One secret-free reminder is attempted through `DISCORD_ALERT_URL`.
Missing or failed delivery is a warning, not a reason to block terminal entry.
Enter the code at the `CIBC verification code:` prompt. Input stays
hidden. The total deadline is 180 seconds, including notification delivery;
invalid formats may be corrected within that deadline. A missing terminal,
timeout, EOF, rejected/expired code, or interruption stops the run. Rerun manually;
there is no automatic resend, SMS/voice fallback, or login retry. Never pass a
code in arguments, environment variables, Discord, or chat; an agent run hands
it to the prompt once, from a private secret file.

The downloader exports one date range as headerless CSV, keeps only rows whose
transaction dates fall within the inclusive range, validates with `cibc_mc`,
and prints a shell-safe manual loader command. Existing payment/refund
exclusions are unchanged. It never opens PostgreSQL or runs the loader.

**Freshness limitation:** CIBC excludes the current day and two previous
business days from CSV downloads. Success does not mean complete coverage
through `--until`; the newest row does not establish an available-through date.
Site-stated history back to 2011 does not prove this card has activity that old.

Output is `cibc-mc-<since>-<until>.csv`, with the checks in
[bank downloader safety](#bank-downloader-safety). Raw exports use a private temporary directory removed after validation.
Only the task-owned tab is closed, with best-effort sign-out on success/failure.
Credentials and codes are filled only on exact HTTPS host `secure.cibc.com`;
exports use `www.cibconline.cibc.com`. Unknown security challenges or changed
controls stop the run. The first production load needs a separate approved
simulation and CIBC-specific overlap/parity check.

## Triangle (Canadian Tire) Mastercard transaction download

`TRIANGLE_USER` and `TRIANGLE_PASSWORD` come from OpenBao. `BROWSEROS_MCP_URL` is
optional; set it in the shell or `.env`. Keep BrowserOS neo running.
`BROWSEROS_DOWNLOAD_DIR` must match its download directory. Run from an
interactive terminal, or from an agent as described in
[Code prompts in agent runs](#code-prompts-in-agent-runs):

```sh
uv run --frozen python -m scripts.download_triangle_transactions \
  --output-dir ~/Downloads/triangle \
  --database parents_finance \
  --since 2026-10-01
```

`--until` defaults to today. The site exports one statement period at a time
(the open "Current" period plus about three past statements), so the downloader
fetches every period whose posting window can hold a transaction in range and
keeps rows whose transaction date falls in the inclusive range, once per `REF`.
A start older than the listed statements logs a warning: those rows are not
available. Pending (unposted) transactions may be missing until they post.

When the site asks to confirm a new sign-in, it emails a code to the contact on
file. Enter it at `Triangle verification code:`; input stays hidden and the
deadline is 180 seconds. A rejected or expired code stops the run without a
resend. A browser the site already trusts skips the code.

Output is `triangle-<since>-<until>.csv`, in the statement layout the
`canadian_tire` parser reads, with the checks in [bank downloader safety](#bank-downloader-safety). `PAYMENT` rows
stay in the file and the parser drops them. Credentials and codes are filled only
on exact HTTPS host `www.ctfs.com`. The run signs out and closes only its own tab.
It never opens PostgreSQL or runs the loader.

### Code prompts in agent runs

The CIBC and Triangle prompts read from a terminal, so an agent gives the
downloader a pseudo-terminal with `script` and feeds the code in through a pipe
that waits for it:

```sh
W=<private scratch dir>; rm -f "$W/ptr"
( for _ in $(seq 240); do [ -s "$W/ptr" ] && { cat "$(cat "$W/ptr")"; echo; sleep 5; break; }; sleep 1; done ) |
  script -q /dev/null uv run --frozen python -m scripts.download_triangle_transactions \
    --since 2026-10-01 --output-dir ~/Downloads/triangle --database parents_finance > "$W/log" 2>&1
```

When the log shows the `verification code:` prompt, the person types the code
into a private secret field the agent host provides (never chat), and the agent
writes that secret file's path into `$W/ptr`. The prompt disables echo, so the
code stays out of the log. Delete `$W/ptr` when the run exits. One code per run:
a rejected or expired code ends it, and the next attempt is a fresh run.

## LLM transaction categorization

Unknown transactions are categorized by an LLM instead of an interactive
prompt, so `scripts.load_transactions` finishes without user input. Existing deterministic matching (card category rules, exact
merchant auto-match, substring auto-match; a `parents_finance` substring rule of
five characters or fewer must match a whole word) always runs first and always wins; a
matched transaction makes no provider request.

### Environment

Non-secret settings:

```sh
LLM_BASE_URL=https://api.singularityapi.dev/v1
TRANSACTION_LLM_MODEL=gpt-6-luna
ENRICHED_TRANSACTION_LLM_MODEL=gpt-6-luna
ENRICHED_TRANSACTION_LLM_BACKUP_MODEL=glm-5.3-flash
ENRICHED_TRANSACTION_LLM_BACKUP_BASE_URL=https://api.cheaperinference.com/v1
TRANSACTION_LLM_TIMEOUT_SECONDS=120
TRANSACTION_LLM_MODE=shadow
```

Two providers are called directly; no local proxy is involved. `LLM_BASE_URL`
and `LLM_API_KEY` serve the primary model. `LLM_API_KEY` holds the value of
`SINGULARITY_API_KEY`. Both API keys come from OpenBao. Never put a key in a
tracked file.

The backup model may sit on a second provider. Point it at its own endpoint with
`ENRICHED_TRANSACTION_LLM_BACKUP_BASE_URL` and
`ENRICHED_TRANSACTION_LLM_BACKUP_API_KEY`; leave both blank to keep the primary
endpoint and key. A backup URL requires its own key: a blank key never falls
back to the primary key. A backup key without a URL keeps the primary URL and
uses that key. The loader uses the backup model when the primary is
unavailable or has no write approval. A backup with the same model ID but a
different URL counts as its own endpoint.

Use OpenAI (`gpt-`) models. Requests to them send no `temperature`, because they
reject `0`; other models are still sent `temperature: 0`.

`ENRICHED_TRANSACTION_LLM_MODEL` governs loading and `--enriched` validation for
both databases; it defaults to `gpt-6-luna`. `TRANSACTION_LLM_MODEL` governs
only unenriched `finance` validation. A missing or empty `LLM_API_KEY` becomes a
`provider_error` on the first LLM call, so deterministic-only runs need no key.

Each endpoint is its own approval identity: one database, one normalized URL and
one exact model. Only trailing slashes and surrounding whitespace are
normalized, so host spelling and port are significant;
`http://127.0.0.1:10102` and `http://localhost:10102` are different identities.
Changing a URL or a model invalidates that endpoint's approval and needs a fresh
three-pass gate:

```sh
uv run --frozen python -m scripts.validate_transaction_llm_gold --database finance --enriched
uv run --frozen python -m scripts.validate_transaction_llm_gold --database finance --enriched --backup
```

The second command validates the backup model on its own endpoint. It needs a
backup model or URL that differs from the primary. Add `--database
parents_finance` for the parents database. Each run writes only its own
endpoint's record in `.transaction-llm-approval.json`, so one gate never
overwrites or stands in for the other.

### Research-first workflow

Both databases answer unknown merchants from frozen, human-approved research
packets. The load path never calls the web. Packets, review decisions and
suggestions are kept per database: pass `--database parents_finance` to the
research, review and load commands (review defaults to `finance`). A merchant
seen by both databases is researched and reviewed once for each. Rows held for
manual context are never researched or sent to the model.

1. Research: `uv run --frozen python -m scripts.research_transaction_merchants --type amex
   --folder ~/Downloads/amex/ --database finance` discovers
   current deterministic unknowns, queries TinyFish once per merchant, and
   writes a pending packet per merchant. Add `--refresh` to re-research a
   merchant whose evidence changed.
2. Review: `python -m scripts.review_transaction_research [--database parents_finance]` lists
   pending packets and records
   `--approve <packet_id>` or `--reject <packet_id> --reason <text>` offline.
   Approval binds the exact `packet_sha256`; a successful refresh returns the
   packet to pending.
3. Load: `uv run --frozen python -m scripts.load_transactions --type amex --folder
   ~/Downloads/amex/ --database finance` consumes only
   approved packets. A `suggest_new` result is recorded for review, never
   inserted.
4. Review suggestions: inspect the private suggestion artifact and decide
   whether to add the proposed category or subcategory yourself.

Run the research and review steps on a schedule you control. A new or changed
packet reaches the load path only after a human approves its exact hash.

### TinyFish research limits and privacy

`scripts.research_transaction_merchants` is the only entry point that reads
`TINYFISH_API_KEY`; it loads that key from OpenBao at startup. Transaction load,
Excel load, cron, and gold validation never read that key and make zero TinyFish
requests, so they run unchanged without it.

- Search timeout 30 seconds; each fetched URL gets its own 150-second budget.
- Requests are paced to stay within 30 requests per minute, and a request is
  retried at most 3 times behind `Retry-After` or bounded backoff.
- A packet is immutable until an explicit `--refresh` succeeds; a failed
  refresh changes nothing. There is no TTL or background refresh.
- TinyFish receives only the derived merchant search term, the fixed research
  purpose, `CA`, and `en`. Amounts, dates, card and account data, the taxonomy,
  and other transactions never leave.
- Packets, evidence, approvals, and suggestions live in git-ignored private
  files under the repository root: `.transaction-web-research/`,
  `.transaction-web-research-approvals.json`, and
  `.transaction-category-suggestions.json`, plus the same three names ending in
  `-parents` for `parents_finance`. Search and fetch content, real
  packets, suggestions, amounts, and keys never enter git, cron output, or
  persistent logs.

### Category suggestions

`suggest_new` is recommendation-only. It records a cited proposal for a
category the live taxonomy does not contain and makes the run `partial`; it
never creates a category or subcategory row, writes an auto-match entry, or
inserts the expense. Both databases propose a category and a subcategory; choosing a
new subcategory's fixed or variable expense type is yours. Applying a
suggestion is a manual decision.

### Cloud trust

`gpt-6-luna` and `glm-5.3-flash` are
cloud models. Merchant names, amounts, and the live category list for the
selected database leave the local network when an unknown transaction is
categorized, and the derived merchant term leaves it during research. Each
request goes directly to the configured provider endpoint, so approval binds
the normalized URL and the exact requested model ID. There is no proxy between
the code and the provider, and no proxy route to trust.

### Shadow mode and write mode

`TRANSACTION_LLM_MODE=shadow` is the default and performs zero LLM-driven
database writes. A validated LLM choice is reported as a `shadow` outcome with
its suggested choice ID; deterministic inserts and deletes behave exactly as
before.

`TRANSACTION_LLM_MODE=write` applies LLM-selected categories, but only after a
per-database approval record exists. An unapproved or stale approval aborts the
run before any database mutation; it is never silently downgraded to shadow.
Even when approved, a write happens only for a context that appears in that
database's approved gold subset **and** whose runtime choice equals the approved
choice. Unseen or mismatched contexts stay `shadow`.

Approval is per database. A `finance` approval never authorizes
`parents_finance` writes, or the reverse.

### Run status and exit codes

Every processed row produces exactly one outcome: `inserted`, `duplicate`,
`ignored`, `deleted`, `shadow`, `suggested`, or `unresolved`. Totals reconcile
against the number of processed rows, and the summary prints each unresolved
merchant, date, and reason.

- `complete`: no `shadow`, `suggested`, or `unresolved` rows; exit code 0.
- `partial`: at least one `shadow`, `suggested`, or `unresolved` row; exit code 0.
- `failed`: a file failed or write approval aborted; exit code 1.

Restricted cron output reports status counts and suggestion IDs only; normalized
merchant names, rationale, citations, and packet bodies stay out of
Discord/persistent logs.

The Excel cron run reports the same status and every outcome count through its
Discord notification.

### Circuit breaker

A provider connection error, authentication failure, unavailable model, or any
non-2xx response opens the run-level circuit immediately. Two consecutive
timeouts or protocol/schema validation failures also open it. Once open, no
further provider calls are made for that run, and remaining unknown rows become
`unresolved` instead of stalling the load. Only a fully validated `select` or
`abstain` resets the failure streak.

Within a run, a validated `select` is cached by full canonical context
(database, normalized merchant, signed amount in minor units, normalized
statement category, live choice list) plus model, prompt version, schema
version, and mode. Abstentions and failures are never cached.

### Gold validation before write mode

Write mode requires a user-approved gold set and three consecutive fully
passing validation runs:

- `.transaction-llm-gold.json` — private, git-ignored, real transaction
  contexts with user-approved expected results.
- `.transaction-llm-approval.json` — private, git-ignored approval record
  holding only identity hashes, pass count, and timestamp. Enriched entries are
  keyed per database, normalized endpoint, and model, so the primary and the
  backup never share a record.
- `tests/fixtures/transaction_llm_gold_synthetic.json` and
  `tests/fixtures/transaction_llm_gold_enriched_synthetic.json` — tracked,
  synthetic data only, used by the automated tests.

Validate the protocol you are approving:

```sh
uv run --frozen python -m scripts.validate_transaction_llm_gold --database finance --enriched
uv run --frozen python -m scripts.validate_transaction_llm_gold --database finance --enriched --backup
uv run --frozen python -m scripts.validate_transaction_llm_gold --database parents_finance --enriched
```

`--backup` validates the backup model on its own endpoint and records that
endpoint's approval. It needs `ENRICHED_TRANSACTION_LLM_BACKUP_MODEL`, so a
one-provider setup runs only the first command.

`parents_finance` has no unenriched validation or approval. Its replay fails any
gold case that is held for manual context or hits an invalid rule mapping.

All private files resolve from the repository root, never the process working
directory, so cron and direct runs agree. Each validation pass builds a fresh
categorizer with an empty cache and reset circuit, and each gold case must cost
exactly one real provider request; a cache replay, an opened circuit, or any
mismatch fails the pass. Validation makes no TinyFish requests.

Enriched approval additionally binds each case's approved research packet hash
plus that packet's schema and query versions, so a successful refresh, a
tampered packet, or an unapproved packet can never satisfy it. Approval is
invalidated whenever the database, base URL, model, prompt bytes,
response-schema bytes, live taxonomy, gold subset, packet hash, or packet
versions change. Unenriched and enriched approvals never authorize each other.

The automated test suite makes no network requests; it drives fake
categorizers only.
