# Running trading-agents on a Linux server

This guide sets up `run_day` to run unattended on a small Ubuntu LTS server, on the Alpaca
**paper** account, so it keeps trading while you travel (#298). Setup takes about an hour
with any VM provider. The Windows guide, [run_day_task_scheduler.md](run_day_task_scheduler.md),
still explains the day itself (the reconciler, blocks, the flat-by, alerts); this guide covers
only what is different on the server.

**Rules that do not change:**

- **Paper only.** `config/limits.json` keeps `"paper": true`. Nothing here adds a live path.
- **One runner on any day.** Either the laptop's Task Scheduler tasks or the server's timers,
  never both, and the switch happens only between trading days (CLAUDE.md rule 6). Each
  machine keeps its own daily budget, so two runners would double every cap, and each would
  flatten the other's trades as orphans.
- **Only you install, enable or start anything on the server.** The unit files in
  `deploy/systemd/` are templates. A Claude Code session never installs, enables, starts,
  restarts or resets them, and no Claude Code session runs on the server.
- **Rule 6 covers the server.** Billed calls are pre-approved when `ta-run-day.timer` starts
  run_day, when systemd restarts it under its policy, or when you start the unit by hand
  (`systemctl --user start ta-run-day.service`) after a failure (a crash, a held day, a
  refusal to start you have fixed, or run_day's own stop of new decisions on a Claude API
  failure: after an account failure, once you have fixed its cause, such as with a new key or
  restored credit, and after repeated other API errors that were all timeouts, 5xx,
  overloaded or a hanging API, once the outage has passed and `pipeline.check_anthropic` said
  "accepted" just before the start; not a stop you or the deadline asked for, and not another
  run_day already running) or after a reboot you did not make, such as the provider's
  maintenance. Every start, scheduled or by hand, goes through the start-of-day broker check.
  Typing `python -m pipeline.run_day --scheduled` yourself is not covered.

**What runs (all times New York):**

| Unit | When | What |
|---|---|---|
| `ta-run-day.timer` | Mon–Fri 09:25 | `pipeline.run_day --scheduled --send`. Restarts only after a crash: at most 3 starts in 2 hours, each through the start-of-day check. |
| `ta-run-day-deadline.timer` | Mon–Fri 16:25 | Stops a run_day that is still running (one that hung). run_day normally ends its own day at the close. |
| `ta-flatten-backstop.timer` | Mon–Fri 12:57 and 15:57 | `pipeline.flatten --now --if-past-flat-by`: acts only once today's flat-by has passed and run_day is not watching. |
| `ta-watchdog.timer` | every 2 min, 09:00–16:58 Mon–Fri | `pipeline.watchdog`: phones you when run_day looks dead, stopped or never started, and pings healthchecks.io. |
| `ta-alert@.service` | when a unit fails | One urgent phone message naming the unit. |
| `ta-ui.service` | always | The read-only UI on 127.0.0.1:8765. |

Holidays and early closes come from the NYSE calendar in code: on Dec 25 and Jan 1 run_day
journals the holiday and exits; on Dec 24 (close 13:00) the flat-by is 12:55 and the 12:57
backstop run covers it.

## Before you start

- A VM provider account (any provider with Ubuntu 24.04 LTS, about $5–12 a month).
- A Tailscale account, with Tailscale on the laptop and the phone.
- On the phone: the Tailscale app, the ntfy app (already subscribed to your topic), and an
  SSH app that can hold a key and forward a port (Termius or Blink).
- An SSH key for the phone (ed25519, with a passphrase) and one for the laptop.
- The PRs of #298 merged on `main`, and the commit you will deploy noted down. Deploy a
  reviewed commit of `main`, never a branch.

## 1. Create the VM (5 min)

Ubuntu 24.04 LTS, 2 GB RAM (1 GB works with the swap from step 4), a US East region, and the
laptop's SSH public key added at creation. Note the public IP.

Log in with the provider's default admin user (often `ubuntu` or `root`). You need an admin
account **other than root** that keeps sudo, because SSH as root is turned off in step 2 and
`trader` never gets sudo. If only `root` exists, create one now and check it logs in with your
key before going on:

```bash
adduser admin && usermod -aG sudo admin       # its password is for the provider console only
mkdir -p /home/admin/.ssh && cp ~/.ssh/authorized_keys /home/admin/.ssh/
chown -R admin:admin /home/admin/.ssh && chmod 700 /home/admin/.ssh
```

If the admin user came with the image (`ubuntu`), give it a password with `sudo passwd ubuntu`.
SSH never accepts passwords (step 2); this one is only for the provider's web console, your
way in if Tailscale or SSH ever fails. **Open the provider's web console now and log in once**
with that user and password, before the firewall goes on.

## 2. Users and SSH (10 min)

```bash
sudo adduser --disabled-password --gecos "" trader
sudo mkdir -p /home/trader/.ssh
sudo nano /home/trader/.ssh/authorized_keys      # paste the laptop's AND the phone's public keys
sudo chown -R trader:trader /home/trader/.ssh
sudo chmod 700 /home/trader/.ssh && sudo chmod 600 /home/trader/.ssh/authorized_keys
sudo loginctl enable-linger trader               # trader's timers run without anyone logged in
```

Keys only, no root login:

```bash
sudo tee /etc/ssh/sshd_config.d/10-hardening.conf >/dev/null <<'EOF'
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
EOF
sudo sshd -t && sudo systemctl reload ssh       # -t checks the config before the reload
```

**Before closing this session**, open a second one from the laptop as `ssh trader@<public IP>`
and check it works. Always log in as `trader` directly when you work with the units:
`systemctl --user` does not work through `sudo -u trader` or `su`.

## 3. Tailscale and the firewall (10 min)

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up                                # open the printed link and approve the server
tailscale ip -4                                  # the server's tailnet address
```

In the Tailscale admin console:

- **Disable key expiry** for the server node, or it drops off the tailnet mid-trip.
- Keep the tailnet to your own devices (the default ACL for a personal tailnet).

From the laptop, `ssh trader@<server's tailnet name>` must work **before** the next step.
Then close every port except over Tailscale:

```bash
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw allow in on tailscale0
sudo ufw enable
```

Check, with the phone's Wi-Fi off (so it is not on your home network):

- the phone's SSH app reaches `trader@<server's tailnet name>` with Tailscale on;
- `ssh trader@<public IP>` from the laptop, with Tailscale **off**, times out.

**Break-glass:** if Tailscale ever fails, the provider's web console still gets you a shell,
with the admin user's password from step 1. Never use `tailscale funnel`.

## 4. System (5 min)

The server's clock stays on UTC; every timer names New York itself.

```bash
timedatectl                                      # "System clock synchronized: yes"
sudo apt update && sudo apt install -y unattended-upgrades python3-venv git
```

Security updates only, rebooting at 07:00 UTC (02:00 New York in winter, 03:00 in summer),
never during the session:

```bash
sudo tee /etc/apt/apt.conf.d/52trading-agents >/dev/null <<'EOF'
Unattended-Upgrade::Automatic-Reboot "true";
Unattended-Upgrade::Automatic-Reboot-Time "07:00";
EOF
apt-config dump APT::Periodic::Unattended-Upgrade   # must say "1"
```

Swap (so run_day is never killed for memory on a 1–2 GB VM) and a cap on the system log:

```bash
swapon --show                                    # skip the next three lines if swap exists
sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile
sudo mkswap /swapfile && sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
sudo mkdir -p /etc/systemd/journald.conf.d
printf '[Journal]\nSystemMaxUse=200M\n' | sudo tee /etc/systemd/journald.conf.d/size.conf
sudo systemctl restart systemd-journald
```

The system log (journald) holds the units' console output. The project's own `journal/`
folder is the record of truth: never rotate, truncate or clean it.

## 5. Code (10 min)

As `trader`:

```bash
cd ~
git clone https://github.com/SirIvan213/trading-agents.git
cd trading-agents
git checkout <the reviewed commit of main>
python3 -m venv .venv
.venv/bin/pip install -e . -r ui/requirements.txt
.venv/bin/pip install -e ".[dev]" && .venv/bin/pytest -q    # optional: exit 0
```

The units expect the repository at `~/trading-agents` and the venv at
`~/trading-agents/.venv`.

**The UI's web pages** (optional; the API works without them): build them on the laptop
(`npm ci && npm run build` in `ui\web`) and copy the result:
`scp -r ui\web\dist trader@<server>:trading-agents/ui/web/`.

## 6. Config and keys (10 min)

**Keys (D3): the server gets its own.** This is the strongest guard against two runners.

- **Alpaca: regenerate the paper keys at the switch-over (step 9), not now.** Regenerating
  them stops the laptop's keys at once. While the laptop is still the runner, that would cut
  its run_day off from the broker mid-day, so its flat-by could not close a position. For
  now, put the laptop's current keys in the server's `.env` only to run the checks below,
  and do not enable the server's units until step 9. After step 9 the laptop's keys no longer
  work, so a forgotten laptop task fails its start-of-day broker check (held, exit 5) before
  any decision or billed call. The keys must be ones generated after subscribing to Algo
  Trader Plus (SIP data).
- **Anthropic:** create a **server-only** API key in its **own workspace** in the Anthropic
  Console, and set a monthly spend limit on that workspace (limits are per workspace), as a
  second line behind run_day's token cap. Disable the laptop's key while you travel.
- FMP, Alpha Vantage and the SEC user agent can stay the same: only one runner uses them on
  any day.

Write `~/trading-agents/.env` from `.env.example`: type it in the SSH app, or write a file for
the server on the laptop and `scp` it over Tailscale. Never copy the laptop's own `.env`: its
Anthropic key is the one you retire. Then:

```bash
chmod 600 ~/trading-agents/.env
```

Besides the keys, set `NTFY_TOPIC` (the same topic your phone follows) and, after step 8,
`HEALTHCHECKS_URL`. Secrets live only in `.env`: never in a unit file, a script or a command
line.

**Config:**

Copy the laptop's own `config\limits.json` and `config\run_day.json` (no secrets in them), so
the server trades with exactly the same limits, universe and caps. From the laptop:
`scp config\limits.json config\run_day.json trader@<server>:trading-agents/config/`. Then on
the server change one thing:

```bash
nano ~/trading-agents/config/limits.json   # "approval_mode": "auto_paper"; check "paper": true
```

`"approval_mode": "auto_paper"` is required on the server: nobody is at a console to type
`yes`, and in manual mode run_day refuses to start (exit 2) and alerts. auto_paper changes only
who answers the ticket; every check, limit and cap still applies (see "Automatic approval on
paper" in the Windows guide).

**Checks** (none of these makes a billed call):

```bash
cd ~/trading-agents
.venv/bin/python -m pipeline.notify --test       # a test message reaches the phone
.venv/bin/python -m pipeline.check_anthropic     # "Claude API key: accepted" (free: lists models)
.venv/bin/python -m pipeline.flatten --check     # today's flat-by; sees the paper account
.venv/bin/python -m pipeline.reconcile --check   # sees the account, would do nothing
.venv/bin/python -m journal.resolve              # no open blocks
.venv/bin/python -m pipeline.run_day             # dry run: the day's plan, exit 3, calls nothing
.venv/bin/python -m pipeline.check_sip           # during market hours: "real time: yes"
.venv/bin/python -m pipeline.check_av_calendar   # after run_day's first scan of the day:
                                                 # "CLEARS the calendar checks" (no request)
```

`pipeline.check_av_calendar` (#385) reads the Alpha Vantage replies run_day already saved in
`journal/cache/` and runs the gate's own calendar checks on them. It makes no request and
writes nothing. It lists each saved reply of the last 35 days (PASS or FAIL, and against which
reference), then whether today's saved reply clears the calendar checks, or which check failed
and why. `--date YYYY-MM-DD` judges an earlier day's saved reply as of its fetch time. Exit 0:
the reply clears. Exit 4: it does not, or nothing is saved yet. A reply that passes these
checks only means the calendar can prove a symbol clear: each ticket still checks the symbol's
own earnings rows, its SEC coverage and halts. The shape checks need an earlier saved reply
from the last 7 days that passed. Copy the server's `journal/cache/av-earnings-*.json` along
when moving runners, or the first days are held to the old rules.

run_day reads the day's Alpha Vantage calendar right after its first scan (#230), at
`scan_time` in `config/run_day.json` (09:50 on the server), even with no candidate, so a reply
is saved on every trading day it scans and the 7-day reference does not run out on a quiet
stretch. A held day, or a start after the entry window, makes no scan and saves no reply
(#404): more than 7 days of those in a row and the first day after is held to the old rules.
That read counts toward the Alpha Vantage cap of 5 like any other; once a valid reply is saved,
the rest of the day reuses it. If the calendar cannot prove any symbol
clear, run_day alerts once ("the earnings calendar cannot prove any symbol clear: ..."), and
every candidate that day is skipped by the event gate before any billed call: journaled as
`skipped`, not a decision. Run `pipeline.check_av_calendar` to see which check failed.

## 7. Units and commands (5 min)

Copy the units (copies, not links: a later `git pull` never changes what is installed until
you copy again) and link the commands:

```bash
mkdir -p ~/.config/systemd/user ~/bin
cp ~/trading-agents/deploy/systemd/* ~/.config/systemd/user/
ln -sf ~/trading-agents/deploy/bin/ta-* ~/bin/
systemctl --user daemon-reload
```

Log out and back in so `~/bin` is on your PATH (`ta-status` should then work).

Check that the UI's memory cap can be enforced (the output must include `memory`):

```bash
cat /sys/fs/cgroup/user.slice/user-$(id -u).slice/user@$(id -u).service/cgroup.controllers
```

**Do not enable anything yet** if the laptop is still the runner for any day before the
switch-over (step 9). When it is time:

```bash
systemctl --user enable --now ta-run-day.timer ta-run-day-deadline.timer \
    ta-flatten-backstop.timer ta-watchdog.timer ta-ui.service
systemctl --user list-timers --all 'ta-*'
```

`list-timers` shows server time (UTC). In winter, 09:25 New York is 14:25 UTC; in summer,
13:25 UTC. To see the next run in New York time:
`TZ=America/New_York systemd-analyze calendar "Mon..Fri 09:25 America/New_York"`.

## 8. healthchecks.io (D4, 5 min)

The watchdog runs on the server, so it cannot tell you the server itself is down.
healthchecks.io can: it expects a ping every 2 minutes and tells you when they stop.

1. Create a free account and a check named `trading-agents`.
2. Schedule: **Cron**, `*/2 9-16 * * 1-5`, time zone **America/New_York**, grace time
   **10 minutes**.
3. Notifications: email (and its phone app if you like). Do not give it your ntfy topic.
4. Copy the check's ping URL (`https://hc-ping.com/...`) into `.env` as `HEALTHCHECKS_URL`.
   It is a secret like the topic.
5. `.venv/bin/python -m pipeline.watchdog --test`: one phone message, and the check turns
   green. Until the watchdog timer is enabled (step 9), **pause** the check in healthchecks.io,
   or it emails "down" 10 minutes after this ping.

What healthchecks sees:
- a success ping on every watchdog run while all is well, holidays included;
- a fail ping as soon as run_day looks dead, stopped or never started, and from `ta-alert@`
  whenever a unit fails. The next healthy watchdog run turns it green again, so a short
  problem can send "down" and then "up";
- silence if the server, its network or the watchdog itself is down.

After a mid-day `ta-flatten-now` (run_day stopped on purpose), the watchdog reports run_day
stopped for the rest of the session: expect fail pings and, at the close, "never cleared".
Pause the check whenever the watchdog timer is disabled. Without `HEALTHCHECKS_URL`, a
crashing watchdog or a dead server is silent.

## 9. Switch-over (5 min, between trading days)

The server becomes the runner; it never overlaps with the laptop.

1. After the laptop's last trading day ends, in Task Scheduler **disable** both
   `trading-agents run_day` and `trading-agents flatten backstop`, and check both show
   *Disabled*.
2. The Alpaca paper dashboard shows no position and no open order.
3. In the Alpaca paper dashboard, **regenerate** the paper keys. Put the new ones in the
   server's `.env` only, then on the server run `pipeline.flatten --check` and
   `pipeline.reconcile --check` again (step 6): they must see the account. During the first
   session, run `pipeline.check_sip` once to confirm the new keys carry SIP data.
4. Optional: copy the laptop's journal **data** to the server, to keep one history in the UI.
   Do it once, with run_day stopped on both machines, and never copy it back. `journal/` is
   also code: copy only the git-ignored data, never the `.py` files:

   ```
   scp journal\decisions.jsonl trader@<server>:trading-agents/journal/
   scp -r journal\state journal\records journal\cache trader@<server>:trading-agents/journal/
   ```

   Then on the server, `git status` must show nothing changed.
5. Unpause the healthchecks.io check, and enable the units (step 7).

**Going back to the laptop** is the same in reverse, also between trading days:
`systemctl --user disable --now ta-run-day.timer ta-run-day-deadline.timer
ta-flatten-backstop.timer ta-watchdog.timer`, pause the healthchecks.io check, move the Alpaca
keys back to the laptop's `.env`, then enable the laptop's tasks.

**Re-enabling a timer later** (after a no-go, or coming back from the laptop) starts its unit at
once for any run it missed, because the run_day and backstop timers are `Persistent`. After the
close that is harmless (run_day ends its day; the backstop exits 5). To avoid it, with the
timers still disabled, clear their memory first, then enable them:
`systemctl --user clean --what=state ta-run-day.timer ta-flatten-backstop.timer`.

## 10. The UI from the phone (5 min)

The UI listens on 127.0.0.1 only. Reach it through the SSH app's port forward: local port
8765 to `127.0.0.1:8765` on the server (Termius: *Port Forwarding*; Blink:
`ssh -L 8765:127.0.0.1:8765 trader@<server>`). Then open `http://127.0.0.1:8765/#/live` in
the phone's browser while the SSH session is open. iOS closes the tunnel when the SSH app has
been in the background for a while; reopen it. (Serving it over Tailscale directly comes
after the trip, #298 PR 9.)

## Emergency commands

All in `~/bin`, over SSH from the phone. The Alpaca paper dashboard stays the last resort.

| Command | What it does |
|---|---|
| `ta-status` | Read only: run_day's heartbeat (age and phase), whether STOP is set, the units, failed units, the timers, `pipeline.flatten --check`, and `pipeline.check_anthropic` (one free request: is the Claude API key accepted). |
| `ta-stop` | Creates `config/STOP`: **no new entries** from the next ticket on, today and every later day until `ta-resume`. run_day keeps reconciling and still flattens at the flat-by. |
| `ta-resume` | Removes `config/STOP`. A running run_day resumes entries at its next cycle; it does not start run_day. |
| `ta-flatten-now` | Asks first (`--yes` skips the question). Then `ta-stop`, then stops run_day (a last reconcile pass), then `pipeline.flatten --now`, and says what the result means: 0 flat, 1 not flat (dashboard), 4 run_day still watching, 5 market closed (dashboard). run_day stays stopped for the day; STOP stays set until `ta-resume`. |

After `ta-flatten-now`, nothing starts run_day again that day unless you start it by hand.
That stop was yours, not a failure or a reboot you did not make (even if systemd marks the
unit failed because the stop took longer than 120 s), so rule 6's standing approval does not
cover starting it again that day: it is a manual run. The same holds after the 16:25
deadline stop.

Logs: `journalctl --user -u ta-run-day.service --since today` (the console output), and the
project journal, `~/trading-agents/journal/decisions.jsonl`. For example, today's starts,
scans and auto approvals:
`grep -E '"run_day_start"|"run_day_scan"|"approved_by": "auto_paper"' ~/trading-agents/journal/decisions.jsonl | tail`.
The UI's Live page shows the same.

## What the phone tells you

- **run_day's own alerts** are the same as on Windows (blocks, MANUAL ACTION NEEDED, the
  not-flat-before-the-close alert, the closes the flat-by makes, the end-of-day summary).
- **"server unit failed: ta-run-day.service"** (`ta-alert@`): it crashed (systemd restarts it
  after 60 s, up to 3 starts in 2 hours), it refused to start (exit 2), another run_day was
  running (4), or the day is held (5). A stop you or the 16:25 deadline asked for that took
  longer than 120 s also sends it; that is not a failure. You get this on top of run_day's
  own alert. Look with `ta-status` and `journalctl --user -u ta-run-day.service --since today`.
- **The Claude API** (run_day's own alerts): an **urgent** "MANUAL ACTION NEEDED" at the first
  Claude call refused for the key or the account (HTTP 401 invalid key, 403 no permission, 402
  out of credit, a spend limit, or the organization on hold). run_day then starts no new
  decision that day; the reconciler and the flat-by keep running. Fix `ANTHROPIC_API_KEY` in
  `.env` (or the account in the Console) and confirm with
  `.venv/bin/python -m pipeline.check_anthropic` (free); after the checks in **After a Claude
  API stop** (below), you may start run_day again the same day. Other API errors (such as
  timeouts, a hanging API, 5xx, overloaded, connection errors, rate limits or rejected
  requests): a high alert when 2 decisions in a row fail that way (at most every 15 minutes),
  and no new decision that day after 3 in a row; **After a Claude API stop** says whether and
  when you may start it again. The end-of-day summary lists those decisions as failed, with
  their failure class, not as PASSes.
- **The watchdog**: "run_day is not running", a stale heartbeat, run_day stopped, or a stale
  reconciler. It repeats at most every 15 minutes, says when it clears, and says at the close
  if it never cleared.
- **healthchecks.io** (email): the pings stopped (the server, its network or the watchdog is
  down), or a fail ping came (a unit failed, or the watchdog found a problem).

**After a failure** (a crash, a held day, a refusal to start you have fixed, or run_day's own
stop of new decisions on a Claude API failure, under the conditions in **After a Claude API
stop** below; not a stop you or the deadline asked for, and not another run_day already
running), **starting run_day again** is your call. After a refusal to start (exit 2), fix its
cause first:
`journalctl --user -u ta-run-day.service --since today` shows why it refused. After exit 4,
another run_day is already running: find it with `ta-status` rather than starting a second.
After a Claude API stop, see **After a Claude API stop** below first.
To start it again:

```bash
systemctl --user reset-failed ta-run-day.service   # needed once the start limit was hit
systemctl --user start ta-run-day.service
```

Every start goes through the start-of-day check: anything at the broker that today's orders do
not explain holds the day (exit 5, an alert, no restart). The daily caps continue where they
were; a restart never resets them.

**After a Claude API stop** (run_day stopped new decisions on a Claude API failure), rule 6
covers starting it again by hand only under these conditions (#347):

- **An account stop** (the urgent alert: an invalid key, no permission, no credit, a spend
  limit, the organization on hold): put a new key in `.env`, restore the credit, raise the
  spend limit or get the hold lifted. Check the key with
  `.venv/bin/python -m pipeline.check_anthropic` (free). It may not see the credit balance or
  the spend limit, so check those in the Console. A start with the cause still there uses one
  more decision and one more symbol (both counted before the first Claude call), then stops
  again at the end of that decision.
- **A stop after 3 failed decisions in a row on other API errors**: covered only when every
  failure in those decisions was a timeout, 5xx, overloaded or a hanging API. Check the last
  three `run_day_api_failure` entries:
  `grep '"run_day_api_failure"' ~/trading-agents/journal/decisions.jsonl | tail -3`. Their
  `classes` (the final failure of each call that still failed after its retry, plus `hanging`
  for calls still waiting when the decision ended) may hold only `timeout`, `server`,
  `overloaded` and `hanging`. Any other class (`connection`, `rate_limited`, `request`,
  `other`) is not covered: a start then is a manual run. A `request` failure (the API
  rejecting the request, such as a retired model) is not an outage, and the free check cannot
  see it.
  The start is covered once the outage has passed, confirmed by
  `.venv/bin/python -m pipeline.check_anthropic` saying `Claude API key: accepted` (exit 0)
  **just before** the start. `ta-status` runs that check as its last step, so a `ta-status`
  just before the start does it. status.anthropic.com may help you judge when. Any other
  answer or exit code (`NOT CONFIRMED`, `NOT CHECKED`, `REFUSED`, or a refusal to run): do not
  start it; a start then is a manual run, not covered by rule 6's standing approval.

Then:

- **Wait until it has ended.** The stopped run_day keeps watching until the account is flat or
  the market closes, and only then exits. While the unit is still active,
  `systemctl --user start ta-run-day.service` does nothing: no error, and no second run_day.
  Start it once `ta-status` shows the unit `inactive` (or `failed`, if the start limit was
  hit) and the heartbeat phase `ended` with today's time, with the two commands under
  **After a failure** above (`reset-failed` clears `failed`).
- **What the new run does.** It continues the day's caps: the failed decisions count toward
  the decision cap and their tokens toward the token cap. The symbols whose decisions failed
  are decided for today and are not tried again. It makes new decisions only before the entry
  end (15:30, or the early-close time), with caps left, STOP not set and `trading_enabled`
  true; otherwise it only reconciles and ends. Each run sends its own end-of-day summary, so
  the first summary is not the day's end.

**A reboot in the middle of the day** (the provider's maintenance, say) stops run_day
through its stop path (exit 6; a hard reset skips even that, with no last reconcile pass),
and nothing starts it again: today's 09:25 has already run. The watchdog says run_day
stopped. systemd records that as a normal stop, not a failure, but rule 6 covers a by-hand
start after a reboot you did not make too: run `systemctl --user start ta-run-day.service`
(no `reset-failed` needed). The start goes through the start-of-day check like any other,
and the caps continue where they were. A reboot you made yourself during the day (never do
one, see the checklist) is not covered.

A server that was down at 09:25 starts run_day as soon as it boots.

## Hardening checklist

- [ ] SSH: keys only (ed25519, a passphrase on the phone's key), no passwords, no root login.
- [ ] Firewall: deny incoming except on `tailscale0`; the public IP refuses port 22.
- [ ] Tailscale: key expiry disabled for the server; the tailnet holds only your devices;
      never `funnel`.
- [ ] `trader` has no sudo; the admin user is used only for system changes.
- [ ] Time: `timedatectl` says synchronized (the watchdog warns if not).
- [ ] `.env` is `chmod 600` and owned by `trader`; no secret in a unit file or a command line.
- [ ] Server-only Anthropic key with a spend limit; new Alpaca paper keys.
- [ ] Security updates automatic, reboot at 07:00 UTC; no deploys or reboots 09:00–16:30 New
      York on trading days.
- [ ] Swap on; journald capped at 200 MB; `journal/` never rotated.
- [ ] Backup: copy the journal data (`journal/*.jsonl`, `journal/state`, `journal/records`)
      to a backup folder on the laptop regularly, over Tailscale, and the provider's snapshots
      if cheap. Never into the laptop's own `journal/` while the server is the runner.
- [ ] Code frozen while you travel: no `git pull`, no unit changes, except an emergency fix.

**An emergency fix** (only between sessions, never 09:00–16:30 New York on a trading day):
`cd ~/trading-agents && git fetch && git checkout <the reviewed fix commit of main>`, then
`.venv/bin/pip install -e . -r ui/requirements.txt`, then copy the units again and
`systemctl --user daemon-reload` (step 7), then `ta-status`.

## Rehearsal and go/no-go (D5)

**Dec 15 and 16, at home, with the server as the only runner** (the laptop's tasks disabled).
Watch from the phone as you would while travelling.

**The go/no-go is on the evening of Dec 16.** It is a **go** only when every item below
passed on at least one of the two days:

1. **Start:** `ta-run-day.timer` started run_day at 09:25 New York (`ta-status`, and a
   `run_day_start` entry in the journal), in `auto_paper`.
2. **The Claude API key:** `ta-status` ends with `Claude API key: accepted`
   (`pipeline.check_anthropic`, exit 0), and the day has no `run_day_api_failure` entry in the
   journal and no "failed" decision in the phone's summary. (Dec 14 and 15 failed exactly here:
   an invalid key, every decision a forced PASS, and no alert.)
3. **Scans:** the scan at `scan_time` (09:50 on the server) and the cycles ran (`run_day_scan`
   entries in the journal), with a `run_day_calendar` entry right after the first scan (#230).
4. **A ticket or a clean empty day:** at least one ticket auto-approved
   (`approved_by: "auto_paper"`) and followed through to its fills, **or** a clean day with
   no candidate and no ALERT.
5. **The flat-by and the summary:** after 15:55, the account is flat (`ta-status`, whose
   `flatten --check` would do nothing, and the Alpaca paper dashboard), and the phone received
   the end-of-day summary. On a day with a position open at 15:55, the phone also received
   its close by the flat-by. There is no separate flat-by message on a day with nothing open.
6. **ta-stop / ta-resume**, during the entry window (09:45–15:30: run_day checks STOP at each
   cycle and before each decision): `ta-stop`, then within one cycle (5 minutes) the phone
   says new entries are stopped and `ta-status` shows STOP set; then `ta-resume`, and within
   one cycle the phone says entries resume.
7. **A deliberate kill** of run_day that both the watchdog and healthchecks.io report. Do it
   **during the entry window** (11:00–14:00 is easiest), while `ta-status` shows the phase
   `waiting for the next cycle`, never `deciding ...`. Later in the day run_day may already
   have ended (once the entries end and the account is flat, it exits), and there is nothing
   left to kill. Run the two commands **within 60 seconds** of each other, or systemd
   restarts run_day itself and the watchdog never sees it down:

   ```bash
   systemctl --user kill --signal=SIGKILL ta-run-day.service   # systemd sees a crash: OnFailure pages
   systemctl --user stop ta-run-day.service                    # cancel the automatic restart
   ```

   Within about 4 minutes: the phone has the "server unit failed" page and the watchdog's
   urgent message, and healthchecks.io shows the check down (it emails you; a watchdog run in
   the first 90 seconds may still send one success ping first). Then start it again by hand
   (`systemctl --user start ta-run-day.service`). The kill is a stop you asked for, not a
   crash, so rule 6's standing approval does not cover this start: it is a manual run, which
   you have approved for the rehearsal days, Dec 15–16, only. It goes through the start-of-day
   check, the watchdog says it looks healthy again, and the check turns green.

Also check once, after the close: `ta-flatten-now --yes` ends with exit 5 (market closed:
nothing was done at the broker), then `ta-resume`, since it set STOP; and
`cd ~/trading-agents && .venv/bin/python -m pipeline.watchdog --test` reaches the phone.

**No-go:** if any item fails and cannot be fixed and re-checked before you leave, nothing
trades while you are away. Make sure the account is flat (`ta-status`, the Alpaca paper
dashboard), then run `ta-stop` and `systemctl --user disable --now ta-run-day.timer
ta-run-day-deadline.timer ta-flatten-backstop.timer ta-watchdog.timer`. The laptop is **not**
turned back on as the runner. Pause the healthchecks.io check, or it emails "down" every
weekday morning while you are away.

**While travelling** (Dec 17–22 and Dec 28–Jan 5): no code is deployed to the server except an
emergency fix. Between the trips (Dec 23–27) the server stays the runner.
