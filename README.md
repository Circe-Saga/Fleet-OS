# Fleet OS

**Run a team of coding agents without babysitting them.** Fleet OS gives each agent a task, its
own git worktree and a clear definition of done. It checks the work before anything counts as
finished, and brings you only the decisions that are yours.

![A cheerful toy office under a sign reading "Swarm Refinement: Make no mistakes."](docs/media/office.jpg)

One Python CLI and a SQLite database, with no packages to install. You need Python 3, Git 2.28 or
later and, to run real agents, [Claude Code](https://claude.com/claude-code), signed in. Codex can be
launched too, but that's experimental: hooks, resuming and cost tracking only work with Claude Code.

## Why

Starting five agents is easy. Then one stops halfway, one says "done" without running the tests,
two edit the same file, and you spend the evening typing "continue". Fleet OS handles that part:

| Problem | What Fleet OS does |
|---|---|
| An agent stops, or loses its context | Each session starts from a fresh brief. An agent that tries to stop without a checkpoint is sent back once to write one (a Claude Code hook), so `fleet run` can pick the work up later. |
| "Done!" (it wasn't) | Agents are told to *claim* a result, not to close the task. `fleet verify` re-runs their test command in their worktree and records the result. The Conductor uses that to decide whether the task moves on. |
| Agents overwrite each other | Each worker normally gets its own worktree and branch. Give tasks a `--territory`, and moving one to in progress is refused if it overlaps another already there in the same repo. |
| Everything waits for you | Give a reversible decision a default and an expiry, and the next `tick` after that settles it. An irreversible one always waits. |
| No idea what it's costing | Runs record the session and cost the CLI reports. On a subscription, that cost is an estimate. |

## Try it

Check your copy first. This is free: it uses a simulated agent and a temporary SQLite database.

```bash
git clone https://github.com/Circe-Saga/Fleet-OS.git
cd Fleet-OS
env -u FLEET_PG_TEST python3 -m unittest discover -s tests   # about a minute
env -u FLEET_PG_TEST python3 tests/e2e.py                    # one task from start to finish
```

(`FLEET_PG_TEST` points the tests at a Postgres database and **wipes it**. Only set it to one you can
throw away.)

> [!WARNING]
> Claude Code workers launch with permission prompts bypassed by default, so they can run any command
> without asking. You can tighten that with `--permission-mode` on `spawn` and `run`. Separately,
> `fleet verify` runs the worker's test command in your shell, whatever the mode. Use a container, a VM
> or a machine where that's OK.

Put Fleet-OS next to a repo you want worked on. Swap in that repo's folder name for `your-repo`, and
the number `task add` prints if it isn't 1:

```bash
python3 fleet.py task add --objective "Fix the flaky login test" --kind implement \
    --repo your-repo --done "pytest tests/test_login.py passes 20 times in a row"
python3 fleet.py task set-state --id 1 --state IN_PROGRESS --actor conductor
python3 fleet.py spawn --task 1 --model sonnet --dry-run   # shows the launch flags, launches nothing
```

When you're happy with the flags, launch it. It runs in the background, so run `tick` now and
again to collect results:

```bash
python3 fleet.py spawn --task 1 --model sonnet
python3 fleet.py tick
```

Once the worker has claimed a result, check it:

```bash
python3 fleet.py verify --task 1
```

`tick` writes the decisions waiting for you to `WAITING_ON_YOU.md`, next to your repos. For the full
setup, see [`ADOPTING.md`](ADOPTING.md).

## How it works

```mermaid
flowchart LR
  You -->|tasks, decisions| C[Conductor]
  C -->|brief + worktree| W[Workers]
  W -->|checkpoints, evidence| DB[(fleet.db)]
  DB -->|tick| C
  C -->|re-runs the evidence| G{Verified?}
  G -->|yes| Done
  G -->|no| W
```

- **Workers propose, the Conductor decides.** The Conductor is you, or an agent session following
  [`conductor/PLAYBOOK.md`](conductor/PLAYBOOK.md).
- **The rules that matter are enforced.** Briefs, checkpoints, task states and leases live in hooks and
  CLI checks. The rest are written instructions that the Conductor checks.
- **Nothing is cached that git can answer.**

The reasoning is in [`docs/DESIGN.md`](docs/DESIGN.md).

## Night shift

Your agents hit a usage limit at 9pm, it resets at 12:30, and someone has to type "continue". Give that
job to a small model on your own machine:

```bash
export NIGHT_SHIFT_URL=http://127.0.0.1:8080/v1/chat/completions   # llama.cpp, LM Studio, Ollama, ...
export NIGHT_SHIFT_MODEL=your-model-name
python3 tools/night_shift.py --session fleet --once    # look and report; types nothing
python3 tools/night_shift.py --session fleet --send    # keep watching, and type when a limit resets
```

It watches Claude Code sessions you have open in a tmux session (here, one named `fleet`).

- **It only ever types "continue".** It does that once per pane per reset, at least two minutes after the time
  shown on screen, and only at an empty prompt. It presses Enter only if that is all
  it can then see in the prompt (tmux may hide trailing spaces).
- **It isn't meant to answer for you.** Questions, menus and permission prompts it recognizes are reported and
  left alone.
- **It doubts itself.** Two readings must agree, and the reset time must be the latest one on the screen.
- **It refuses a remote model** unless you pass `--allow-remote-model`. It can't check what your local
  server does, so pick one that runs the model itself. Ollama's `-cloud` models are refused too.
- **To stop it:** press Ctrl-C, or create the pause file whose path it prints when it starts.

> [!NOTE]
> The agent picks up with whatever permissions it already had, and uses your plan's quota. Only
> 12-hour times such as `12:30am` are recognized. Codex panes and the headless workers that `spawn`
> starts aren't covered, and neither is a Claude Code that tmux lists under another name, such as
> `node`. Tested with Muse Glimmer 1.5; try `--once` with yours first.
> It works by reading a screen, so an unusual one can fool it, for example a question it takes for an old
> limit notice. Don't point it at agents you wouldn't let continue.

## Came here from the trailer?

Welcome to the severed floor. The office is real: tasks, worktrees, checkpoints, verified results and
the decision queue are all in this repo. So is the lizard: see [Night shift](#night-shift). The goats
are decorative.

This is the real office, the page we keep open while the agents work. The workers and numbers here are
made up, and the page isn't in this repo yet:

![An office floor plan seen from above, with small workers at desks, walking the corridors, visiting goats and celebrating in a room called Waffle Party](docs/media/office-ui.jpg)

The trailer is a parody. It isn't affiliated with or endorsed by any company or show it nods to.

## Want to make a video?

Fleet OS came out of building **[Saga](https://saga.you)**. Keep recording your life and your work;
Saga finds the stories in it and tells them in your own voice. **[Try it at saga.you →](https://saga.you)**

---

# Reference

## Layout

```
fleet.py                  # the whole CLI (stdlib-only; needs migrations/ beside it; psycopg only for Postgres)
fleet.db                  # THE record (gitignored) — override with FLEET_DB
runs/                     # captured worker result JSON (gitignored)
hooks/                    # SessionStart brief-inject · Stop checkpoint-guard · PreCompact reminder
templates/worker-settings.json   # hook wiring stamped into each worker worktree by `spawn`
profiles/<model>.md       # model gotchas, curated from DISCOVERIES → injected into starters
conductor/PLAYBOOK.md     # the Conductor's tick procedure
conductor/worker-rules.md # generic worker rules (finish protocol · shared-resource gate)
tools/night_shift.py      # types "continue" when a usage limit resets (optional, needs a local model)
tests/                    # unittest suite (fake launcher; scratch git repos; tmp DB)
```

## Role-class agents (any team, not just SWE lanes)

Any agent can carry a standing **role prompt** — `--role-prompt "path[#heading],…"` on `set`
or `spawn` (paths relative to the workspace; `#heading` extracts one section of a shared doc,
so one cabinet file serves nine roles unsplit). In Claude Code, the role text rides the worker's
system prompt on every spawn AND resume, so identity survives compaction; the task brief stays the user
prompt. Leadership conventions (doc-task gates, weekly memo cadence, self-filed tasks):
`conductor/PLAYBOOK.md` §"Role-class agents". Seed your own cabinet and
`python3 fleet.py status` lists the `leadership`-layer agents; address them all at once with
`python3 fleet.py msg --from conductor --to leadership --body "…"`.

## Agent runtime vs product inference (where a model API does and doesn't appear)

The fleet runs agents **through Claude Code** (`claude -p --resume`, headless), using
your existing CLI sign-in, sessions, hooks and permission modes; usage counts against your plan or key.
The Codex launcher is experimental: it ignores `--model` and `--permission-mode`, and its sessions and
usage aren't recorded.
**No direct model API calls, no boto3, no provider credentials anywhere in this repo or its
tests** (grep-verifiable). The Bedrock mentions in `profiles/*.md` are knowledge FOR agents
who write code against a *product* pipeline that happens to call a model API — that's product
inference, a separate layer with its own platform strategy, not how agents run.

## Models

Agents store a model **alias** (`haiku`/`sonnet`/`opus`/`fable`); the `MODELS` registry in
fleet.py resolves real ids at launch, so a new model = one registry line + a
`profiles/<alias>.md`. Track with `fleet models` (registry, per-agent assignment, spend by
model, recent switches) and `fleet report` (spend by model per window). Switch with
`fleet set --slug X --model opus` or mid-conversation via `fleet run --agent X --model opus
--input …` (persists on the agent row, logged as a `model-switch` event). Run rows record
the alias, not the resolved id, so totals can span model versions. Pass `--model` on every `spawn`: without
it the CLI's own default runs, but the
report still credits the agent's stored alias. Escalation policy: `conductor/PLAYBOOK.md` §"Model strategy".

## Kestral (leadership mirror)

One-way, best-effort, Conductor-driven: `fleet kestral-pending` dumps every workstream plus open tasks
and decisions (with the probed mapping hints — 3-status limit, tags for blocked/needs-user, decisions
assigned to the founder); the Conductor drives the Kestral MCP and stores returned ids via
`fleet kestral-mark` so pushes stay idempotent. fleet.db is the record; Kestral is a view;
workers never touch it and its downtime never blocks anything (PLAYBOOK §5b).

## Tests

```bash
env -u FLEET_PG_TEST python3 -m unittest discover -s tests -v   # 106 unit/integration tests (fake launcher, tmp DBs)
env -u FLEET_PG_TEST python3 tests/e2e.py                       # full golden-path e2e, simulated worker (free, CI-safe)
env -u FLEET_PG_TEST python3 tests/e2e.py --live                # same path with a REAL claude worker, permission prompts bypassed (uses your account)
```

The e2e drives the whole loop in a throwaway sandbox: task → spawn (worktree + hooks) →
worker edits code, claims evidence, checkpoints → harvest (cost/session) → verify gate →
review policy → review blocks DONE → clears → decision auto-proceed → tick → founder queue →
retire → events audit. 25 checks; exit 0 = pass.

## Migration from a v1 fleet

The schema upgrades a v1 `fleet.db` in place on first connect (idempotent column adds).
To adopt: copy the old DB here (SQLite `.backup`, never raw `cp` of a live WAL db), or point
`FLEET_DB` at it. A v1 `fleet.py` keeps working against its own DB until cutover; both
understand the same core tables.

## License

MIT. See [`LICENSE`](LICENSE).
