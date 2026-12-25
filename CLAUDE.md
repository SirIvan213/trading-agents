# trading-agents — project rules for Claude Code

A multi-agent intraday trading research system. LLM agents analyze a stock,
debate it, and propose BUY or PASS (long only). Deterministic code sizes the order,
checks it against hard risk limits, and gets approval before anything reaches a
**paper** trading account: from a human, or, on paper only, from `auto_paper` (rule 1).

## Non-negotiable rules

1. **Paper trading only.** `config/limits.json` ships with `"paper": true`. Never
   change the default, never add a code path that trades live without an
   explicit `--live` flag AND `paper: false` in config.

   **`auto_paper` is paper only.** `approval_mode: "auto_paper"` in
   `config/limits.json` lets `run_day` answer its own order tickets, and only
   `run_day`; every other caller asks a human. It is valid only with `paper: true` and
   never runs with a live flag; `run_day` refuses to start otherwise. It changes only
   who answers: it never bypasses the re-check after the answer, `risk_check` (with
   the kill switch), `check_before_send`, the limits, the daily caps, the reconciler
   or the flat-by. Every auto approval is printed, journaled with its ticket, and
   recorded as `approved_by: "auto_paper"`. `"trading_enabled": false` stops it from
   the next ticket. A ticket already showing is answered yes, then refused at the
   re-check (journaled as `refused_after_approval`), so no order is approved or sent.
   Changing the default from `"manual"`, or making it work with live trading, needs
   Ivan's explicit approval.

2. **Agents never do arithmetic that decides money.** Position size, stops,
   targets and risk verdicts come from functions in `tools/`, never from an LLM.
   Orders are built only through `pipeline/orders.py` from tool-produced
   `ExitPlanRecord`s. Prices, stops, targets and sizes are never parsed from
   analyst or trader text, and analyst or trader `confidence` never reaches
   `size_position`, `risk_check` or the limits passed to them. The model picks
   among tool-produced plans; it never supplies or adjusts a price, stop, target
   or size. Choosing a `reward_multiple` from `plan_exit`'s fixed menu (1, 1.5, 2,
   2.5, 3), at or below the plan's tool-computed `suggested_multiple`, is a choice
   among tool-computed options, like choosing a `plan_id`: the tool computes the
   target, and the model supplies no price.
3. **Never weaken a risk limit to make something pass.** If a test or a trade
   fails `risk_check`, fix the cause. Any diff touching `tools/risk_check.py`,
   `tools/size.py`, broker code, or the paper/live switch must be called out in
   the PR description.
4. **No secrets in code, prompts, logs or tests.** Keys come from environment
   variables (see `.env.example`).
5. **Tests never hit the network.** Every tool is tested against saved fixtures
   in `tests/fixtures/`.
6. **Never make a billed API call (Claude, or any paid data source) without
   Ivan's explicit approval in this session.** Tests and checks use fakes with
   the network blocked.

   **Standing approvals.** There are two: `run_day`'s capped calls, and Alpaca's
   flat-fee market data.

   **`run_day`'s capped calls (Phase 5, #156):** the Claude, FMP and Alpha Vantage
   calls made by `pipeline.run_day` are pre-approved, but only when all of these hold:
   - a scheduler Ivan set up himself launched it: the Windows Task Scheduler task on his
     PC, or the systemd timer `ta-run-day.timer` on his server (#298), including that
     service's own restarts under its configured policy (`Restart=on-failure`, at most
     3 starts in 2 hours, each through the start-of-day check). Ivan starting that
     same task or unit by hand after a failure (a crash, a held day, a refusal to
     start Ivan has fixed, or run_day's own stop of new decisions on a Claude API
     failure under the conditions below; not a stop Ivan or the deadline asked for,
     and not another run_day already running), or after a reboot he did not make (for
     example the provider's maintenance), counts as his scheduler too: Task
     Scheduler's **Run**, or `systemctl --user start ta-run-day.service`. After
     run_day's Claude API stop (#347), such a start counts only: after an account
     failure, once Ivan has fixed its cause, for example with a new key or restored
     credit; after repeated other API errors that were all timeouts, 5xx, overloaded
     or a hanging API, once the outage has passed, confirmed by
     `python -m pipeline.check_anthropic` saying "accepted" just before the start.
     Every start, scheduled or by hand, goes through the start-of-day broker check,
     with the same flags, the same caps and the same machine's daily budget. Typing
     `python -m pipeline.run_day --scheduled` himself does not count. Exactly one of
     the two schedulers is enabled on any New York day.
     Each machine keeps its own daily budget, so the switch between them happens only
     between trading days, never during one;
   - `paper` is `true`;
   - `run_day` enforces all four daily caps in code, and refuses to start if any cap
     is missing or invalid (fail closed):
     - at most 10 decisions per New York day. A decision is one symbol going
       through analysts → debate → Trader, however it ends (early stop, forced PASS,
       failure); retries inside it count toward that same decision. A symbol the
       plan gate passes on before the analysts (#297: `plan_exit` refused every
       setup, so no model is called) is not a decision: it is journaled as a PASS
       with `pre_ai: true` and is not checked again that day. Nor is a symbol
       skipped before the analysts by the SEC reporting check (#170) or by the
       event gate (#230: EVENT or UNKNOWN, so no order could be sent): it is
       journaled as `skipped` and is not checked again that day;
     - at most 600,000 tokens per New York day, counting all tokens across all
       agents: input, output, cache reads and cache writes. Retries count too.
       Ivan set this value (#157); changing it counts as raising a cap;
     - FMP: at most 3 requests per New York day, counting retries and failures,
       shared across processes. Once one succeeds, reuse it for the day. After the
       cap, run without FMP; it is block-only, so its absence never clears anything;
     - Alpha Vantage called at most 5 times per New York day (#174). The count is
       shared across processes: a restarted `run_day` continues the day's count
       instead of starting a new one. Every request counts, including retries and
       failed calls.

   When the decision or token cap is reached, the run stops making decisions for the
   day. Once Alpha Vantage returns a valid calendar, it reuses that for the day.
   run_day asks for it after its first scan of each trading day, even with no
   candidate (#230), within the same 5 calls. When the day's 5 Alpha Vantage calls
   are used, it calls Alpha Vantage no more. If none of them returned a valid
   calendar, the event gate can never say CLEAR, so every candidate is skipped
   before the analysts (not a decision) and `risk_check` blocks every new entry for
   the rest of the day.
   Nothing carries over between days, and the run never raises a cap.

   Nothing else is covered by this approval: smoke scripts, ad hoc or manual runs
   (other than Ivan's by-hand start of the scheduled task or unit after a failure or
   a reboot he did not make, above), new paid sources and raising a cap still need
   Ivan's explicit approval each time. A Claude Code session must never start
   `run_day`, or create, install, enable, change, start, restart or reset its
   scheduled task or its systemd units, under this approval. Claude Code may write
   unit templates and scripts under `deploy/` in a reviewed PR; only Ivan installs
   and enables them. No Claude Code session runs on the server.

   **Alpaca market data (Algo Trader Plus, #271).** Ivan subscribes to Alpaca's Algo
   Trader Plus plan: real-time SIP market data for a flat monthly fee, with no per-call
   charge. Requests on that plan are approved without a daily cap: snapshots, bars,
   quotes and trades on the `sip` (or `iex`) feed. They are approved for
   `pipeline.run_day` and the decision path it runs, for the market-data tools Ivan runs
   (`pipeline.check_sip`, `pipeline.scan_replay`, `pipeline.universe_check`,
   `evals.bars`), and for the market-data requests of `pipeline.probe_broker`. The four
   tools only read, except `universe_check --write`, which backs up
   `config/run_day.json` and then replaces its `universe`, and `evals.bars --fetch`,
   which writes only 1-minute and daily bars for days already over into its git-ignored
   cache (`evals/cache/`). Every other evals tool reads that cache and makes no request.
   The probe's `--live` paper orders are not covered by this approval and stay under the
   normal rules.
   - This approval covers Alpaca market data only. It never covers another paid source
     and never raises a cap. It never lets a Claude Code session start `run_day` or make
     market-data requests that Ivan did not ask for in that session.
   - If the plan's pricing becomes per-call, this approval ends.
   - The data is licensed for Ivan's personal, non-professional use. Real SIP replies are
     never committed to this public repository, and test fixtures are small synthetic
     data shaped like the real replies.

## Layout

```
agents/      orchestrator, analysts, bull, bear, trader (LLM layer)
  prompts/   one system prompt per agent (markdown)
  schemas.py Pydantic models for every agent output
tools/       deterministic tools: data, math, risk, broker
pipeline/    runs one decision end to end; rules-only baseline
journal/     decision log and outcomes
evals/       saved scenarios + scoring
config/      *.example.json only; real config is git-ignored
tests/       pytest + fixtures
ui/          read-only local web UI (separate track): api/ FastAPI, web/ React; tests in ui/tests
```

## UI track (read-only)

A local web UI runs alongside the phases and never blocks them (milestone "UI track",
label `ui`).

- All UI code and its tests live in `ui/`. UI PRs never edit `tools/`, `pipeline/`, `agents/`
  or `journal/`. Data the UI needs that the pipeline does not record is a separate
  Phase 5-side PR.
- The API is GET only and binds 127.0.0.1 only (no host option). It rejects a Host header
  other than 127.0.0.1 or localhost, and makes no network calls.
- `ui/api` never imports `tools.broker`, `pipeline.send`, `pipeline.orders`,
  `pipeline.order_flow`, `pipeline.decide`, `pipeline.run_day`, `pipeline.metering`,
  `tools.scan` (it loads `tools.http`), `agents`, `anthropic`, a network client, or anything
  else that can place, change or approve an order. This holds directly or through other
  project modules, and `ui/api` uses no dynamic imports or code.
- From `pipeline.budget` it imports only `load_run_day_config` and `CEILINGS`, and only by
  `from pipeline.budget import ...`. It never constructs a `DailyBudget`, takes the budget's
  lock, or names either (the static check refuses it).
  `tests/test_ui_readonly.py` (required job) checks this statically and transitively.
  `ui/tests/test_boundaries.py` checks what the import actually loads against an allow-list.
  The transitive check reads the project modules the UI imports (today `journal/log.py`,
  `journal/orders.py` and a few pure `tools/` modules). If a phase PR adds a denied import to
  one of them and fails this check, the fix belongs on the UI side: stop importing that
  module from `ui/api`. Never weaken the check, and never hold back the phase change.
- It never takes the journal's or the budget's lock and never writes under `journal/` or
  `config/`. Files the pipeline replaces or appends to (the journal and the state files) are
  read with `ui/api/readers/shared_open.py`, which shares read, write and delete. The configs,
  which nothing in the pipeline writes, are read by the pipeline's own loaders
  (`tools.config.load_limits`, `pipeline.budget.load_run_day_config`).
- It opens the budget file only through `open_shared`, one read at a time, never held open.
  run_day's state writes (`tools/atomic_write.py`, #213) rename with POSIX semantics, which
  succeeds over an `open_shared` reader. Any other open can block them. So can `open_shared`
  itself when the write falls back to `os.replace`, which fails over any open handle. A budget
  write still blocked after its 0.5 s retry stops the day.
- It never opens the event caches (`journal/cache/`) until a UI PR needs them, and then only
  through `open_shared`. A failed cache write costs another billed, capped fetch.
- Money values are shown as recorded by the journal and the tools. The UI computes nothing
  that decides money. "In short" summaries come from a fixed template over recorded status
  and numbers, never from model text.
- Record and model text render as plain text only. No `dangerouslySetInnerHTML`, no
  `innerHTML`, and no Markdown or HTML rendering (`tests/test_ui_readonly.py`).
- No billed calls. Tests use journal fixtures with the network blocked.
- The page loads and fetches nothing from another origin: no CDN fonts, analytics or
  telemetry. Fonts are bundled locally (`@fontsource`). The server sends a
  Content-Security-Policy allowing `'self'` only, and `tests/test_ui_readonly.py` refuses
  another origin's URL in `ui/web`.
- UI Python dependencies live in `ui/requirements.txt`, pinned, never in the core
  dependencies. The frontend's are pinned in `ui/web/package-lock.json` (Node from
  `ui/web/.nvmrc`). The `ui` CI workflow (`.github/workflows/ui.yml`) is not a required check.

## Conventions

- Python 3.11+, type hints everywhere, standard library first.
- Each tool is a plain function with a docstring and a JSON-serializable
  return value, so it can be registered as a Claude tool later.
- Money is computed in `Decimal` or integer cents; round stops down, never up.
- Times are US/Eastern (`America/New_York`) for anything market-related.
- Run `pytest -q` before saying work is done.
- Judge test runs by pytest's exit code. Never pipe pytest (or ruff) through `tail`, `head`
  or `grep` when deciding whether to commit, push or report success.

## Working with subagents

Specialists live in `.claude/agents/`. Split work by folder so agents don't edit
the same files: tools-engineer → `tools/`, agents-engineer → `agents/`,
qa-engineer → `tests/`, ui-engineer → `ui/`, code-reviewer is read-only.

## Git workflow

- **Never commit to `main`.** Every change goes on a branch.
- **One branch per task**, created from an up-to-date `main`. Don't pile
  unrelated work onto an open PR's branch. Name it `<type>/<short-name>`, e.g.
  `docs/wording-batch`, `fix/entry-error`, `hardening/risk-gate-limits`,
  `gate/phase5-d-event-gate`.
- **Before pushing:** `pytest -q` and `ruff check .` must both pass, on docs-only
  branches too, then run the code-reviewer subagent on the diff and fix any
  blockers it reports. After fixing blockers, run the code-reviewer again, and
  repeat until it reports none.
- **Open the PR with `gh pr create`** against `main`. The description has
  these sections:
  - **Summary**: what changed and why.
  - **Risk-sensitive changes**: anything touching sizing, stops/targets,
    `risk_check`, limits, broker code or the paper/live switch, with the
    lines quoted; say "None" if there are none.
  - **Follow-ups**: known gaps and reviewer suggestions not done in this PR.
  - **Test plan**: commands run and their results.
- **Never merge.** Ivan merges after CI passes: the `test` job (`ruff check .`
  and `pytest -q`) on both ubuntu-latest and windows-latest.
- **Follow-ups become issues.** Right after opening a PR, file each item in its
  Follow-ups section as a GitHub issue with `gh issue create`, labeled
  `before-phase-N` (put it in that phase's milestone), `hardening` or `docs`,
  plus `risk-sensitive` when it touches sizing, stops/targets, `risk_check`,
  limits, broker code or the paper/live switch. List the new issue numbers in
  the PR. A PR that fixes an issue says `Fixes #N` in its description.
  Label a follow-up `before-phase-N` only if it could lose money or corrupt
  data in phase N; everything else is `hardening`. Work that phase N's own
  build will deliver stays in that phase's milestone without the
  `before-phase-N` label, with a comment saying so.
- **Phase gate.** Before starting phase N, check
  `gh issue list --label before-phase-N --state open`. If any are open, fix
  them first or tell Ivan which ones remain.
- **Only the main session changes the repo or GitHub.** Subagents may only run
  read-only git and gh commands (e.g. `git status`, `git diff`, `git log`,
  `git show`, `gh pr view`, `gh pr diff`, `gh pr checks`). Any git or gh command
  that changes the repo locally or on GitHub — including `git add`, `checkout`,
  `switch`, `reset`, `stash`, `commit`, `push`, and `gh api` writes — is the
  main session's job; subagents do their task and report back. The same rule
  is repeated in each `.claude/agents/*.md` prompt, since subagents may not
  see this file.

## Current phase

Phases 1–4 are done: the tools, the three analysts and the parallel
orchestrator, the Bull/Bear debate, and the Trader with the plan ledger, the
approval step and the journal ("approved, not sent"). The Trader is long only:
it BUYs one tool-produced plan by `plan_id`, or PASSes.

**Now: Phase 5, paper trading, is in progress.** Its gate (the open issues labeled
`before-phase-5`) was clear on 2026-11-13. Phase 5 PRs 1–5 are done:
1. journal order lifecycle and day totals (#109, #127, #128, #129);
2. the Alpaca paper broker client (#154, with #136, #138, #139);
3. sending approved orders (#136, #148);
4. reconciling fills and positions (#155, #251);
5. the flat-by job (#135, #256), with run_day watching until flat (#248) and the
   start-of-day broker check (#209).

The scheduler `run_day` (#156, #157, with #141, #131) is built. **Agent orders now reach the
Alpaca paper account** through `python -m pipeline.run_day --scheduled --send`, which only
Ivan's scheduler passes: the Task Scheduler task on his PC or, once set up (#298),
`ta-run-day.service` on his server. Both `pipeline.reconcile` and `pipeline.flatten` declare
`RUN_DAY_READY`.

**In progress: an unattended server (#298),** so Ivan can travel. run_day will run on a
small Ubuntu server under systemd, with exactly one runner enabled on any day (the laptop's
tasks are disabled first). Its PRs for the trip are merged: the headless run_day (#300),
the STOP file (#303), the watchdog (#306), `flatten --now --if-past-flat-by` (#308), the
rule 6 wording (#309), the unit templates (#311), and the setup guide with the go/no-go
criteria (#312, `docs/server_setup.md`). Left: Ivan sets up the server, two rehearsal
days, and the go or no-go on Dec 16. The second-runner check and the UI over Tailscale
come after Dec 22.

Outside the NYSE session (before 09:30 ET, at or after the close, weekends, holidays, an
uncovered year), nothing cancels or closes at the broker. It blocks and alerts instead.
The setup and the first paper day checklist are in `docs/run_day_task_scheduler.md`.

**Left in Phase 5** (milestone "Phase 5"):
- **risk-sensitive:**
  - #262 an end-to-end test of a send after the flat-by;
  - #250 the paper probe's stop-leg size after a partial take-profit fill;
  - #277 run_day reads the limits twice;
  - #318 and #319 the reconciler's `today_only` and `held_by_today` edge cases;
  - #327 a long position with a quantity of 0 or below that the reconciler explains away;
  - #328 a position the broker client cannot read, which holds the day but writes no block.
- **hardening:**
  - the unattended server and its watchdog: #298 (the plan), #299, #302, #305, #317,
    #324, #325, #326, #330;
  - market data on SIP: #275, #276, #278, #279, #313;
  - #252 reconciler alert and block edge cases;
  - #259 the uncovered-year flat-by inconsistency;
  - #260 duplicate blocks under `today_only`;
  - #261 the heartbeat pass stamp;
  - #269 the candidate ranking's relative volume (low priority).

Phone notifications (#207) go through ntfy (`pipeline/notify.py`, `NTFY_TOPIC` in `.env`). They
are best effort and off the trading path: nothing that decides, approves, sends, reconciles or
flattens waits for them.

**UI track** (milestone "UI track", never blocks the phases):
- Phase 5 side: #212 run_day live status for the UI, #231 run_day alerts and early
  no_order entries record run_id, kind and symbol.
- UI work:
  - #219 decision detail and approval card;
  - #220 open position, fills and realized P&L;
  - #249 hide reconciler notes in History, show open blocks on Live run;
  - #244 Live run status polish;
  - #239 a cheap Decision detail lookup;
  - #232 a keyset cursor for `/api/decisions`;
  - #228 pin transitive Python dependencies;
  - #227 the light theme.

The smoke scenarios (`python -m pipeline.smoke_debate --scenario
clean-buy|extended-chase|tsla|red-flag`) still validate the decision path; only Ivan runs
them with `--billed`.
