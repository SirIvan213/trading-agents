# Scheduling `run_day` with Windows Task Scheduler

`pipeline.run_day` runs one trading day of decisions. CLAUDE.md rule 6 pre-approves its billed
calls (Claude, FMP, Alpha Vantage) only when **this task**, the one Ivan sets up, launches it,
with `paper: true` and all four daily caps enforced. Clicking **Run** on this task yourself
after a failure (a crash, a held day, a refusal to start you have fixed, or run_day's own stop
of new decisions on a Claude API failure: after an account failure, once you have fixed its
cause, such as with a new key or restored credit, and after repeated other API errors that were
all timeouts, 5xx, overloaded or a hanging API, once the outage has passed and
`.venv\Scripts\python.exe -m pipeline.check_anthropic` said "accepted" just before the start;
not a stop you or a deadline asked for, such as **End task** or the task's time limits, and not
another run_day already running), or after a reboot you did not make (a power cut, for example),
counts as the task too: it starts with the same flags, through the same start-of-day broker
check, under the same daily caps. Typing
`python -m pipeline.run_day --scheduled` yourself does not. A Claude Code session never creates
or changes this task, and never starts `run_day`.

**Running on a Linux server instead** (unattended, for travel): see
[server_setup.md](server_setup.md). Exactly one runner on any day: disable both tasks here
before the server's timers are enabled, and switch only between trading days.

Times below are **Pacific**, the PC's clock. New York and Pacific change to and from daylight
time on the same dates, so 6:30 AM Pacific is always 9:30 AM New York.

## Before the first run

1. Copy `config\run_day.example.json` to `config\run_day.json` and set `universe` to your
   symbols. Leave the caps as they are: a cap above CLAUDE.md's value is refused, and raising
   one needs Ivan's explicit approval.
2. Check `config\limits.json` has `"paper": true` (run_day refuses otherwise), and
   `"market_data_feed": "sip"` (or no such key, which means `sip`). See "Market data feed".
3. Check `.env` has the keys (`ANTHROPIC_API_KEY`, Alpaca, FMP, Alpha Vantage, SEC user agent;
   see `.env.example`).
4. Dry run from a terminal in the repo folder. It prints the day's plan and calls nothing:

   ```
   .venv\Scripts\python.exe -m pipeline.run_day
   ```

## Market data feed

`market_data_feed` in `config\limits.json` chooses the Alpaca market data that run_day, the
analysts and the probe read: the scan's snapshots, the order's live quote (which sets the
slippage allowance and the entry limit), and the bars behind the stops and targets.

- `"sip"` (the default): the consolidated tape, real time, from the Algo Trader Plus
  subscription (flat fee, no per-call charge). The paper keys must be ones generated after
  subscribing.
- `"iex"`: the IEX exchange alone, free. Still allowed, but its volume is a few percent of the
  tape and its quotes are wider.

run_day reads the setting once, at start. A change takes effect at the next run.

If Alpaca refuses SIP (the subscription lapsed, or the keys are not entitled to it), nothing
falls back to IEX. The scan finds no candidates, any order is refused for having no quote, and
run_day raises one alert saying the SIP subscription may have lapsed. To check the keys, run
this during market hours. It makes one free request and prints only whether SIP was allowed
and how old the quote is:

```
.venv\Scripts\python.exe -m pipeline.check_sip
```

Exit 0 means real-time SIP. Exit 5 means refused. Exit 4 means allowed but real time not
confirmed (outside the session, or a delayed quote).

Every `run_day_scan` journal entry records the `feed` it read and, per criterion, how many
symbols failed it (`rejected_by_reason`), and how many failed that criterion alone
(`only_failure`). A day with no candidates says why there.

## Keep the PC awake

The PC must not sleep while the task runs (6:30 AM to 1:30 PM Pacific on weekdays). A sleeping
PC stops the decision loop, leaves tickets unanswered, and stops the flat-by: positions would
stay open with no one watching them.

- **Settings, System, Power**: set "When plugged in, put my device to sleep after" to
  **Never** (at least on trading days).
- Leave the PC plugged in and signed in. The task runs only while you are signed in, so its
  console window is visible: that window is where you approve tickets.

## Create the task

Open **Task Scheduler**, then **Create Task...** (not "Create Basic Task").

**General**
- Name: `trading-agents run_day`
- **Run only when user is logged on** (so the console window is visible for approvals).
- Leave "Run with highest privileges" unchecked.

**Triggers**: New...
- Begin the task: **On a schedule**, **Weekly**, start **6:30:00 AM**.
- Recur every 1 week on **Monday, Tuesday, Wednesday, Thursday, Friday**.
- Check **Stop task if it runs longer than**, and type **7 hours** (6:30 AM to 1:30 PM Pacific,
  which is 1:30 PM to 4:30 PM New York: after the close).
- Enabled: checked.

`run_day` itself waits for the 9:40 AM New York scan (6:40 AM Pacific), makes no decisions
after the day's entry end (12:30 PM New York, 9:30 AM Pacific, on an early close), and exits on
a weekend or market holiday, so the weekday trigger does not need a holiday list. With
`--send`, it keeps running after the entry window until the paper account is flat or the
market closes (4:00 PM New York, 1:00 PM Pacific; 1:00 PM New York on an early close), so the
7 hours always cover it.

**Actions**: New...
- Action: **Start a program**.
- Program/script: `C:\Users\ivanp\trading-agents\.venv\Scripts\python.exe`
- Add arguments: `-m pipeline.run_day --scheduled --send`
- Start in: `C:\Users\ivanp\trading-agents`

Only the task passes `--scheduled`. `--send` lets approved orders reach the Alpaca **paper**
account. It is accepted only while the reconciler (#155) and the flat-by job (#135) are both
in the code (`RUN_DAY_READY`). Without `--send`, run_day decides and journals each approval
as "approved, not sent".

**Conditions**
- Check **Start the task only if the computer is on AC power** for a moment, uncheck **Stop if
  the computer switches to battery power** under it, then uncheck **Start the task only if the
  computer is on AC power**. Unchecking only the first box greys out the second but keeps its
  value, and Task Scheduler still applies it: on 2026-12-09 a one-second loss of AC power at
  14:36 New York made Task Scheduler kill run_day mid-day (Last Run Result 0x8007042B, the
  console window gone, no error logged). Check it from PowerShell; both must say `False`:

  ```powershell
  Get-ScheduledTask -TaskName 'trading-agents run_day' | ForEach-Object { $_.Settings } |
    Select-Object DisallowStartIfOnBatteries, StopIfGoingOnBatteries
  ```

  To fix a task that says `True` (do the same for `trading-agents flatten backstop`):

  ```powershell
  $t = Get-ScheduledTask -TaskName 'trading-agents run_day'
  $t.Settings.StopIfGoingOnBatteries = $false
  Set-ScheduledTask -InputObject $t
  ```

  If `Set-ScheduledTask` is refused, run PowerShell as administrator. A task set to run whether
  you are logged on or not also needs `-User` and `-Password`; the task here runs only when you
  are logged on.
- Check **Wake the computer to run this task**.

**Settings**
- Check **Allow task to be run on demand**.
- Check **Stop the task if it runs longer than: 8 hours** (a backstop to the trigger's 7).
- **If the task is already running, then the following rule applies: Do not start a new
  instance.** (run_day also has its own single-instance lock.) So **Run** does nothing while
  run_day still runs. After it stops new decisions on a Claude API failure, it keeps watching
  until the account is flat or the market closes: wait until the task is no longer Running
  before you click **Run** (see the server guide's "After a Claude API stop", which applies
  here too). On this PC, in PowerShell from the repo folder, check the classes with
  `Select-String '"run_day_api_failure"' journal\decisions.jsonl | Select-Object -Last 3`
  and the key with `.venv\Scripts\python.exe -m pipeline.check_anthropic`.

## While it runs

- **Approving a ticket** (`"approval_mode": "manual"`, the default). The console shows each
  order ticket, rings the bell, and says by when to answer. Type `yes` and Enter to approve.
  Anything else, or no answer before the plan expires, is declined. A `yes` typed before the
  ticket appears never counts. Type only after the ticket appears: characters typed earlier without Enter can stay in
  the console's line and be sent by your next Enter.
- **Heartbeat.** `journal\state\run_day.heartbeat.json` is rewritten at least every 30 seconds,
  with the phase and the day's counts. A stale heartbeat means run_day stopped.
- **Daily budget.** `journal\state\budget-YYYY-MM-DD.json` holds the day's counts (decisions,
  tokens, FMP requests, Alpha Vantage calls). Never edit or delete it: a budget file that is
  missing or unreadable after the day started closes the day (no more decisions).
- **Alerts.** An `ALERT:` line in the console and a `run_day_alert` entry in the journal
  (`reconcile_alert` for the reconciler's), and a phone notification when it is set up (see
  "Phone notifications").
- **Log file.** Everything the console shows is also written to
  `journal\logs\run_day-YYYY-MM-DD.log` (the New York date run_day started), each line
  stamped with its New York time and scrubbed like the phone notifications (no keys, URLs,
  paths, account or order ids). The last 14 days of logs, today's included, are kept:
  older ones are deleted when run_day starts. A
  native crash leaves Python's faulthandler traceback there (those lines show file paths). An
  unhandled exception is logged in full and sends an urgent phone notification before
  run_day exits. Each run starts with `=== run_day started` and ends with `=== run_day exits
  with code N`: a log that stops without the exit line means the process was killed from
  outside (Task Scheduler, a closed console window), which nothing inside it can catch. The
  log only watches: nothing in run_day reads it, and a log that cannot be written changes
  nothing.

## Phone notifications

run_day can send notifications to your phone through [ntfy](https://ntfy.sh). It is free and
needs no account. Notifications are best effort: a background thread sends them, and nothing
that trades waits for it. A slow, failing or unreachable ntfy never delays or changes a
decision, an approval, the reconciler or the flat-by. A failed send is logged in the console
and dropped, with no retry.

**Setup (once)**

1. Install the ntfy app on your phone (Android or iOS).
2. Make a long random topic name. Anyone who knows it can read your notifications, so treat
   it like a password. Generate one in the repo folder (43 random characters):

   ```
   .venv\Scripts\python.exe -c "import secrets; print(secrets.token_urlsafe(32))"
   ```

   It must be 20 to 64 characters, using only letters, digits, `_` and `-`. A shorter topic,
   or one with other characters, is refused and notifications stay off.
3. In the app, subscribe to that topic on the default server (`ntfy.sh`).
4. Put the topic in `.env` (never in a config file, a commit or a chat):

   ```
   NTFY_TOPIC=your-long-random-topic
   ```

5. Send a test message from a terminal in the repo folder:

   ```
   .venv\Scripts\python.exe -m pipeline.notify --test
   ```

   Exit code 0 means it was sent; check the phone. 1 means the send failed (the reason is
   printed, never the topic). 2 means `NTFY_TOPIC` is missing or refused.

When run_day starts it prints `phone notifications on (ntfy)`, or why they are off. No topic,
or a refused one, never stops the day.

**What is sent**

- **High priority** for every alert, the ones the console shows with `ALERT:`. These include:
  - any reconcile block;
  - a held day;
  - a refused SIP request;
  - run_day exiting with a position or an order still open;
  - a journal entry that cannot be written;
  - a refusal to start.

  Alerts that say **MANUAL ACTION NEEDED** are sent as **urgent**.
- **Normal priority** for:
  - each BUY ticket when it is asked (manual mode), with its answer deadline;
  - each ticket's answer: approved by `ivan` or by `auto_paper` with the order's quantity,
    limit, stop and target, or declined, or refused at the re-check;
  - fills;
  - closes, with their realized P&L.
- **The daily summary** when run_day ends:
  - decisions;
  - BUY, PASS and skip counts;
  - trades;
  - the realized P&L of each closed trade and their total;
  - tokens used;
  - open blocks.

An alert repeated every reconcile pass is sent at most once every 5 minutes. The console and
the journal still show every repeat. Messages never contain keys, the topic, account numbers,
order ids or file paths: those are removed before sending. For the full ticket, approve in
the console as usual. The phone only tells you a ticket is waiting.

**What it cannot tell you.** run_day cannot report its own death: if the process is killed or
the PC sleeps, no notification comes. Watch the heartbeat (above) or the UI's Live page.

### The watchdog (`python -m pipeline.watchdog`)

A separate, short process for the Linux server, where its own timer runs it every 2 minutes
on weekdays. (On Windows its plain read of the heartbeat could briefly block run_day's
rewrite, so it is not meant to run there.) It is read only: it makes no broker call and no
billed call, takes no lock and writes no journal entry. It reads run_day's heartbeat once per
run. From the scan time to the close of a session day, it sends an urgent notification when:
- there is no heartbeat from today ("run_day is not running"), or it cannot be read;
- the heartbeat is more than 90 seconds old ("run_day may have died");
- run_day was stopped (phase `stopped`). With `config/STOP` set, this is sent once at high
  priority instead, since you stopped it yourself;
- with a broker, the reconciler has not completed a pass for 2 minutes. It does not alert
  while a pass is under way (a flat-by pass waits for its fills; up to 5 minutes), or in the
  first 2 minutes after run_day (re)started;
- run_day's main thread looks hung ("run_day's main thread looks hung"): its background
  heartbeat is fresh, but the main thread has not moved for longer than its current step
  may take. run_day writes that bound with each step: a wait about 2.5 minutes (it moves
  every 30 seconds, so a wait between cycles never alerts), the start of the day 10 minutes,
  a scan 5 minutes plus 5 seconds per symbol of the universe, a decision `max_plan_age_s`
  plus 30 minutes, a round of watching until flat 15 minutes, and 2 minutes after new
  entries stop. The watchdog never accepts more than an hour. When the message says the
  reconciler is current, it still follows fills and closes and flattens at the flat-by;
  stop and restart run_day only after checking the account.

It stays quiet outside that window, on a holiday, and once run_day's day has ended. It sends
a problem again at most every 15 minutes (it remembers in `journal/state/watchdog.json`).
After a problem it sends one more notification:
- "run_day looks healthy again" (normal) when run_day's heartbeat is fresh again;
- "run_day ended its day after a problem" (high) when run_day has ended its day since (held,
  an error, a cap). Read its last alert: nothing is watching the account now;
- "problem never cleared" (high) when the close came first. Check that the account is flat.

On Linux it also warns, at most hourly, when the server's clock is not synchronized, and
daily when the market calendar does not cover the year.

**healthchecks.io (optional).** Set `HEALTHCHECKS_URL` in `.env` to a check's ping URL
(`https://hc-ping.com/<uuid>`). Every run then pings it with an empty GET, which carries no
data:
- a success ping when nothing is wrong;
- a fail ping when run_day looks dead, stopped or not started, or its reconciler is stale
  (and once at the close if that was never cleared).

healthchecks.io's "up" email after a close is not an all-clear: it only means the server is
alive. The phone's last watchdog notification says how the problem ended.

A `HEALTHCHECKS_URL` that is not a healthchecks.io ping URL is refused. The pings are then
off, but notifications still go out, plus one hourly notification saying it was refused.

If the server itself goes down, the pings stop and healthchecks.io notifies you; nothing on
the server can. Give the check a cron schedule matching the watchdog's timer
(`*/2 9-16 * * 1-5`, time zone `America/New_York`) and a grace time of 10 minutes. The
server guide sets this up.

| Command | What it does |
|---|---|
| `python -m pipeline.watchdog` | One check (what the timer runs). Always exits 0. |
| `python -m pipeline.watchdog --test` | One test notification and one success ping. 0 sent, 1 failed, 2 nothing configured or a refused `HEALTHCHECKS_URL`. |
| `python -m pipeline.watchdog --unit-failed NAME` | For systemd's `OnFailure=`: an urgent "unit failed" notification and a fail ping. |

Neither the topic nor the ping URL is ever printed.

## Automatic approval on paper (`auto_paper`)

By default (`"approval_mode": "manual"`) every ticket waits for you to type `yes`. With
`"approval_mode": "auto_paper"` in `config\limits.json`, run_day answers its own tickets on the
**paper** account (#285).

**What changes:** only who answers. The console still prints each ticket, followed by
`auto_paper: yes (no human asked; Alpaca PAPER account only)`. The journal keeps the ticket
text, and the approved entry records `"approved_by": "auto_paper"` (`"ivan"` when you typed
yes). The `run_day_start` entry records the mode.

**What does not change:** everything else. That includes the plan expiry and the re-check
after the answer (event gate, risk_check, quote age, a changed plan), the check before the
send, every limit and daily cap, the reconciler, its blocks, and the flat-by. A ticket
refused there is refused the same way in both modes.

**Paper only.** `auto_paper` with `"paper": false` is an invalid limits config, so nothing
starts. run_day has no `--live` flag; passing one is refused (exit 2) before anything runs,
in either mode.

**Turn it on:** set `"approval_mode": "auto_paper"` in `config\limits.json` (with
`"paper": true`). It applies from the next time run_day starts: a run that started in
`manual` never auto-approves.

**Turn it off:** set `"approval_mode": "manual"`. The limits are read again at every ticket, so
the next ticket waits for your `yes` in the console, even in a run that started in
`auto_paper`. Setting it back to `"auto_paper"` in that same run resumes automatic answers.
(A config that cannot be read at that moment approves nothing; its journal entry is a
`declined` with `"approval_mode": "auto_paper"`, never a human's no.)

**Stop all new entries:** the STOP file (`config\STOP`) or `"trading_enabled": false`, the
kill switch, works in both modes,
on the ticket showing now too: it is refused at the re-check after the answer. See "Stop everything" in the checklist below.

## The paper account is dedicated to this project

The Alpaca **paper** account belongs to this project alone. **Never place, change or cancel
an order in it by hand** (except when an alert below asks you to). The reconciler relies on
that: an order or position it cannot trace to the journal is an **orphan**, and an order it
cannot read is **unreadable**. Both block new entries; an orphan is also flattened. For the
same reason, never run the paper probe (`python -m pipeline.probe_broker --live`) while run_day
is running: its orders would be flattened as orphans.

## The reconciler and its blocks

With `--send`, the reconciler (`pipeline/reconcile.py`) runs inside run_day every 15 seconds
and before each decision. It records fills and closes, cancels an
entry still unfilled after 60 seconds, and makes sure every position has a working stop for
all of its shares. A position without one is flattened at market and alerted. Its last pass
time is in the heartbeat (`reconciled_at`). If that is more than 45 seconds old, or the
reconciler stopped, run_day starts no decision and sends nothing until it recovers.

**Check what it sees, without acting** (works with the market closed; it never sends,
cancels or closes anything, and writes nothing):

```
.venv\Scripts\python.exe -m pipeline.reconcile --check
```

`--check` and `--once` (one acting pass, run by hand) have no start-of-day broker check. So
anything at the broker that no order sent today explains counts as an earlier day's: they
block it and alert, and never close or cancel it. Inside run_day, the start-of-day check has
already held the day for anything like that. So run_day's own reconciler treats something
untraceable that turns up during the day as an orphan, and flattens it.

**Blocks.** When the reconciler finds something it cannot square, it writes a block and
alerts, and **no new entry is allowed until you resolve every block**:

| Kind | What it means |
|---|---|
| `conflict` | The broker reported something the journal refuses (a fill after a close, an order the journal calls rejected that the broker holds ...). |
| `unreadable_order` | An open order the broker client cannot read (for example, one placed by hand). Nothing acts on it. |
| `orphan` | A position or order that is not in the journal. During the session it is flattened, except in a symbol an earlier day's order may hold. |
| `unprotected` | A position without a working stop for all its shares. During the session it is flattened, except an earlier day's position: that is never closed automatically (check it in the dashboard). A partial fill whose stop and take-profit Alpaca cancelled with the unfilled rest is flattened with an alert and blocks only if that close is not confirmed (closed at Alpaca and recorded with matching quantities within 60 s, or by the end of the last pass). Cancelling a partly filled entry by hand in the dashboard looks the same to it. Key `outside-session:SYMBOL`: something the reconciler would have cancelled or closed outside the market session (below); nothing was sent. |
| `fill_above_limit` | An entry filled above its limit price. |

List the open blocks, check the Alpaca paper dashboard, fix the cause, then resolve each one
with a note saying what you did:

```
.venv\Scripts\python.exe -m journal.resolve
.venv\Scripts\python.exe -m journal.resolve rb-1a2b3c4d --note "cancelled the stray order by hand"
```

If the cause is still there, the next pass blocks again.

**Manual action needed.** If an open order in a symbol cannot be read, it could be a close
that is already working, so the reconciler skips closing that symbol and alerts on every pass.
If that lasts 60 seconds, or reaches the flat-by time, the alert says **MANUAL ACTION NEEDED**:
in the Alpaca paper dashboard, cancel that symbol's orders and close the position.

## The flat-by and the end of the day

Nothing is held overnight. Each day has a **flat-by** time from the NYSE calendar:

- **3:55 PM New York** (12:55 PM Pacific) on a normal day;
- **12:55 PM New York** (9:55 AM Pacific) on an early close (13:00), for example the day after
  Thanksgiving or Christmas Eve.

From the flat-by on, no order is sent. Every reconcile pass, every 15 seconds:

1. cancels each of today's entries that is still working, and confirms it is gone;
2. for each of today's positions: cancels its stop and take-profit, confirms they are gone,
   closes the position at market, and checks the close again after any unclear reply (it
   never sends a second close blindly).

A symbol that is not flat yet alerts on every pass. After 60 seconds the alert says
**MANUAL ACTION NEEDED** in the Alpaca paper dashboard. If the account is still not flat
3 minutes before the close, run_day alerts again.

After the entry window, run_day keeps the reconciler running until the account is flat (no
position, no open order) or the market closes, then makes one last pass and exits. If it exits
with anything still open, it alerts: close it in the dashboard. Tomorrow it would be an
earlier day's position (below).

**A position from an earlier day is never closed automatically** (decision 8). At the start of
the day, run_day checks the journal and the broker. If it finds an order sent on an earlier
day that may still hold shares, or a position or open order at the broker that no order sent
today explains, it:

- writes a block, which works as a kill switch: no new entry until you resolve it;
- alerts;
- exits with code 5 (held), with no decisions that day.

The broker check matches **by order, never by symbol** (#257). An open order counts as
today's only if it is an order sent today or one of its bracket legs. A position counts as
today's only up to the shares today's filled entries still hold, by the broker's own record.
So a leftover in a symbol that was also traded today holds the day like any other, on a
restart too, and a position larger than today's fills explain holds it in full. A close
the reconciler placed (at the flat-by, or for an orphan or unprotected position) that is still
working when run_day restarts holds the day as well, since nothing records its id.

The same happens if the broker cannot be checked. Check the dashboard, close or cancel what is
there by hand, then resolve the block with `journal.resolve`.

### Look, or flatten by hand

Neither command uses a billed API. The Alpaca paper API is free.

```
.venv\Scripts\python.exe -m pipeline.flatten --check
.venv\Scripts\python.exe -m pipeline.flatten --now
```

- `--check` is read only: it prints today's flat-by time and what `--now` would cancel and
  close. It works while run_day runs.
- `--now` flattens today's positions immediately, repeating every 15 seconds until they are
  flat or the market closes.
- `--now` only closes what an order sent today explains. A position or order that no order
  sent today explains counts as an earlier day's, so `--now` blocks it, alerts and leaves it
  alone. So does an open order it cannot read. Close those in the dashboard yourself.
- `--now` matches **by order, never by symbol**, as run_day's start-of-day check does (#265).
  An open order is today's only if it is an order sent today, one of its bracket legs, or a
  close this `--now` run placed itself. A position is today's only if it is long and no larger
  than what today's filled entries still hold. A symbol that holds anything else, even beside
  a trade of today's, is blocked and alerted, and `--now` closes and cancels nothing in it,
  today's shares included: close that symbol in the dashboard. A close still working from
  another run (run_day's flat-by, say) cannot be told apart from a stray order, so it holds
  its symbol too. run_day's held alert names such symbols.
- `--now` refuses while run_day is running and watching (exit 4), because run_day flattens
  at the flat-by itself. To get out earlier, stop run_day first. If run_day is hung (no
  reconcile pass in the last 2 minutes), `--now` acts anyway.
- `--now` refuses outside the session (exit 5), and when the calendar does not cover the
  year. It does this before any broker call.

**Outside the market session nothing cancels or closes anything.** That covers:
- before 9:30 AM New York;
- at or after the close (4:00 PM, or 1:00 PM on an early close);
- weekends and holidays;
- a year the calendar does not cover.

It applies to every path: run_day's reconciler (its first passes if started early, and its
last pass), `pipeline.reconcile --once`, and `pipeline.flatten --now`. Before the open, every
position is an earlier day's (decision 8). After the close, a market close would fill at the
next open with nobody deciding.

Whatever the reconciler would have cancelled or closed gets a block (`outside-session:SYMBOL`)
and an alert, MANUAL ACTION NEEDED, repeated on every pass. Check the Alpaca paper dashboard,
deal with it during the session, then resolve the block.

| `--now` exit code | Meaning |
|---|---|
| 0 | Flat: no position and no open order. |
| 1 | Not flat: something is left (an earlier day's position, or the market closed first). Check the dashboard. |
| 2 | Refused: config, `paper`, keys, or the paper account check; or a usage error. |
| 4 | Refused: run_day is running and watching. |
| 5 | Refused: the market is closed. |
| 6 | With `--if-past-flat-by`: today's flat-by has not passed yet. Nothing was done. |

### Optional backstop task

If run_day dies in the afternoon, nothing flattens at the flat-by. You can create a second
task yourself that runs `--now --if-past-flat-by` twice a weekday and acts only after the
flat-by. A Claude Code session never creates or changes it.

- **Create Task...**, name `trading-agents flatten backstop`, **Run only when user is logged
  on**.
- **Triggers**: two Weekly triggers, Monday to Friday, at **9:57:00 AM** and **12:57:00 PM**
  Pacific (12:57 and 3:57 PM New York). Check **Stop task if it runs longer than 10 minutes**.
- **Actions**: Program `C:\Users\ivanp\trading-agents\.venv\Scripts\python.exe`, arguments
  `-m pipeline.flatten --now --if-past-flat-by`, start in `C:\Users\ivanp\trading-agents`.

`--if-past-flat-by` makes `--now` act only once today's flat-by has passed: the configured
`flat_by` (15:55 New York by default), or at most 12:55 on an early close, from the NYSE
calendar. Before that it does nothing, before any broker call, and exits 6. So the 12:57 run
does nothing on a normal day and is the backstop on an early close (`tools/market_calendar.py`,
`EARLY_CLOSES`), with no dates to keep in the task. Keep the 3:57 PM New York trigger after the
configured `flat_by`: with a `flat_by` later than 15:57, that run would exit 6 and the backstop
would never act.

On a normal day its "Last Run Result" is 0x6 at 12:57, then 0x4 (run_day was watching) or 0x0
(already flat) at 15:57. 0x1 means look at the dashboard. On a holiday it is 0x5. On an early
close the 15:57 run comes after the 13:00 close and ends as 0x5, which hides the 12:57 run's
result: check the task's **History** for that run (0x0, 0x4, or 0x1 = look at the dashboard).

## Exit codes

| Code | Meaning |
|---|---|
| 0 | The day ended: the entry window closed, a cap was reached, or there was no session. |
| 2 | Refused to start: config, a cap, limits, `paper`, `approval_mode`, `--send`, or an unknown flag such as `--live`. |
| 3 | Dry run (no `--scheduled`): nothing was called. |
| 4 | Another run_day is already running. |
| 5 | Held: an order from an earlier day may still hold a position, the broker holds a position or order no order sent today explains, or the broker could not be checked. A block was written. Nothing was closed. |
| 6 | Stopped: Ctrl+C, or a stop signal (`systemctl stop` on a server). run_day made its last reconcile pass (or alerted that it may not have completed) and alerted if anything is still open. It no longer watches the account and will not flatten at the flat-by. |

**No console, manual mode.** run_day refuses to start (2) with an alert, MANUAL ACTION NEEDED,
when `approval_mode` is `"manual"` and it has no interactive console to answer tickets in (a
service, such as systemd on a server). Use `"auto_paper"` there. If the limits are switched to
manual during such a run, each ticket is declined at once with an alert. The Task Scheduler
task opens a console, so this never applies to it.

Task Scheduler shows the last exit code as "Last Run Result" (0x0, 0x2 ...).

## First paper day checklist

**The day before**

1. `config\limits.json`: `"paper": true` and `"trading_enabled": true`. run_day refuses
   without `paper: true`. `"market_data_feed"` is `"sip"` or absent (absent means `sip`).
   `"approval_mode"` is `"manual"` or absent (absent means `manual`): approve the first
   paper day yourself, and turn on `auto_paper` later if you choose.
2. `config\run_day.json`: `universe` is your list (check it with
   `python -m pipeline.universe_check`), and the caps are unchanged.
3. `.env` has the Alpaca **paper** keys, plus Anthropic, FMP, Alpha Vantage and the SEC user
   agent. The Alpaca keys are the ones generated after subscribing to Algo Trader Plus, and
   the subscription is active in the Alpaca dashboard.
4. The Task Scheduler task (above):
   - **Run only when user is logged on**, so you see the console;
   - arguments `-m pipeline.run_day --scheduled --send`;
   - weekdays at 6:30 AM Pacific;
   - wake the computer to run it;
   - do not start a new instance.

   Optionally, add the backstop task.
5. The PC is plugged in, set never to sleep, and you are signed in.
6. Optional: phone notifications (see "Phone notifications"). `python -m pipeline.notify
   --test` reaches your phone.
7. In the Alpaca paper dashboard, there is no position and no open order. The account belongs
   to this project alone.

**Before the open** (in a terminal in the repo folder)

```
.venv\Scripts\python.exe -m journal.resolve              # no open blocks
.venv\Scripts\python.exe -m pipeline.reconcile --check   # sees the account, would do nothing
.venv\Scripts\python.exe -m pipeline.flatten --check     # today's flat-by; --now would do nothing
.venv\Scripts\python.exe -m pipeline.run_day             # dry run: the day's plan, calls nothing
.venv\Scripts\python.exe -m pipeline.check_sip           # "SIP: allowed" (exit 4 before 9:30 ET)
```

Right after the open (6:30 AM Pacific), run `python -m pipeline.check_sip` once more. It must
say `real time: yes` (exit 0). Exit 5 (refused) means the scan will find nothing today: check
the subscription and the keys in the Alpaca dashboard.

Start the UI and keep **http://127.0.0.1:8765/#/live** open:
`.venv\Scripts\python.exe -m ui.api` (it only reads, and calls nothing; see `ui/README.md`).

**During the day**

- **Approve** in the run_day console window only. When a ticket appears (with a bell), read
  it and type `yes` and Enter before the deadline it shows. Anything else, or no answer, is
  declined. In `auto_paper` the tickets are answered for you; they still appear in the console.
- **An ALERT line** in the console (also a `run_day_alert` or `reconcile_alert` in the
  journal, on the Live page, and on your phone if notifications are set up) needs a look.
- **"the SIP subscription may have lapsed"**: Alpaca refused SIP. Nothing trades today on
  SIP: the scan is empty and orders are refused. Check the subscription in the Alpaca
  dashboard and run `python -m pipeline.check_sip`. Switching to `"iex"` is your decision; it
  takes effect only when run_day starts again.
- **No candidates all day**: the latest `run_day_scan` entries in the journal show the feed and
  which criteria rejected the symbols (`rejected_by_reason`, and `only_failure` for near
  misses).
- **A block** stops every new entry. Run `python -m journal.resolve` to see it, then check
  the Alpaca paper dashboard and fix the cause (cancel the stray order, close the position).
  Then resolve it with a note:
  `python -m journal.resolve rb-1a2b3c4d --note "what you checked and did"`.
  See "The reconciler and its blocks" above.
- **MANUAL ACTION NEEDED**: in the Alpaca paper dashboard, cancel that symbol's orders and
  close its position.
- **At the flat-by** (12:55 PM Pacific, 9:55 AM on an early close), run_day flattens today's
  positions and exits once the account is flat. Check the dashboard after it exits: no
  position, no open order.

**Stop everything (the kill switch)**

1. **Stop new orders:** create an empty file named `STOP` in the `config` folder
   (`config\STOP`; on a server, `touch config/STOP`). Or set `"trading_enabled": false` in
   `config\limits.json`: both work the same way. The STOP file is the safer one from a phone,
   because it cannot leave `limits.json` half edited, and its contents are never read. The
   name is exactly `STOP`, in capitals (`stop` does nothing on Linux).
   - risk_check refuses every order, from the next decision on and at the send.
   - It also stops `auto_paper`: a new decision's order is refused before any answer, and a
     ticket already showing is answered but refused at the re-check. No order is approved.
   - run_day starts no new decision while it is set, and alerts once. A decision already
     under way finishes (spending its tokens) and is refused at its ticket. The reconciler
     keeps watching and still flattens at the flat-by, and `pipeline.flatten --now` still
     closes. It does not cover `pipeline.probe_broker --live`, which never goes through
     risk_check.
   - To keep trading but approve by hand again, set `"approval_mode": "manual"` instead.
2. **Stop run_day:** press Ctrl+C in its window, or End the task in Task Scheduler. Ctrl+C
   lets it make a last reconcile pass and alert if anything is still open, then it alerts that
   it stopped, journals `run_day_end` and exits 6. End task kills it without that last pass.
   A stopped run_day flattens nothing at the flat-by.
3. **Close what is open,** right away: run `python -m pipeline.flatten --now` while the
   market is open, or close it in the Alpaca paper dashboard. Nothing is held overnight on
   purpose, so make sure the account is flat.
4. Before the next day, delete `config\STOP` (or set `"trading_enabled": true` again) and
   resolve any open block. Deleting STOP during the day lets run_day's decisions resume at
   its next cycle, with a notification.
