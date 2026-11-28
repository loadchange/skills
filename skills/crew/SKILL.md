---
name: crew
description: Run other AI coding agents installed on this machine as named sub-agents, each in its own persistent conversation. Covers Codex, Claude Code, Grok, Antigravity (agy), Gemini, Copilot, Cursor, Kiro, Goose, Qwen and Kimi, plus every agent in the ACP Registry. Hand each one a task, run them in parallel, follow up with each one to revise or negotiate, then integrate the results yourself as the lead. Use when the user wants work delegated to another agent or model ("let codex write the copy", "have grok draw it", "让 agy 去调研", "画画让 grok 干、文案让 codex 干", "你来总控/整合"), wants several agents working at once, or wants a second opinion from a different model.
---

# Crew

You are the **lead**. Each sub-agent is a **named session**: a real conversation inside that agent (a Codex thread, a
Claude Code session, an ACP session). The conversation survives between calls, so you can come back to `writer` an hour
later and it still remembers the brief, its draft, and your last critique. `crew.py` runs as a short process for each
turn. It spawns the agent, resumes the stored session, sends your message, prints the answer, and exits. `--detach` and
`wait` let several agents work in parallel.

The agent knowledge is taken from [t3code](https://github.com/pingdotgg/t3code), which drives all of these agents in
production:
- its built-in drivers: Codex app-server, Claude stream-json, Grok/Antigravity/Kiro/fx over ACP;
- the per-agent quirks it learned;
- the **ACP Registry** it installs agents from.

All of it is in `catalog.json`. `scripts/sync_t3code.py` keeps the catalog in step with upstream.

## Setup

```bash
C=<skill-path>/scripts/crew.py
python3 $C agents            # catalog + registry: ● ready  ◐ installed by crew  ○ installable
python3 $C check             # handshake with every ready agent; no tokens spent
python3 $C check --live      # + a real two-turn chat per agent (a few tokens): proves spawn, session and resume
python3 $C install gemini    # fetch a registry agent (binary / npm / uv), sha256-checked when given
```

Python 3.9+, standard library only; macOS, Linux and Windows. On Windows run `python` (or `py -3`) instead of
`python3`. Agents use their own sign-in. If `check` reports one as signed out, give the user
its login command (`codex login`, `claude auth login`, `grok login`, `agy acp --login`, …) to run once.

## Commands

| Command | What it does |
|---|---|
| `new <agent> -n <name> [--role R] [--mode M] [-d] "task"` | Start a named session and run its first turn |
| `send <name> [-d] "message"` | Follow up in the same conversation |
| `wait [names…]` | Block until background turns finish, then print each answer. With no names it collects everything running or unread |
| `show <name> [--history\|--trace\|--all]` | Latest answer, the whole conversation, or the tool/timing trace |
| `ls` | Sessions on this board: state, turns, native ids. `*` marks an unread result |
| `cancel <name>` | Stop a running turn. The conversation is kept |
| `rm <name>… [--prune-worktree]` | Forget sessions. The agent's own history is untouched |
| `agents [--all] [--refresh]` · `install <agent>` · `check [agent…]` | Discover, install and verify agents |

**Agent names**: catalog names (`codex`, `claude`, `grok`, `agy`, `gemini`, `copilot`, `cursor`, `kiro`, `goose`,
`qwen`, `kimi`, `droid`, `opencode`, `amp`, `cline`, …), any ACP Registry id (`agents --all`), or `acp:'<command>'`
for an ACP agent the registry doesn't list.

**Message input**: pass it as an argument, `-` to read stdin, or `--file F` (repeatable; the files are appended to the
message). Use `--file` to hand one agent's output to another.

**Per-turn flags**:
- `--model`, `--effort`, `--timeout SEC` (default 1800)
- `--json` prints the turn record
- `-q` silences the stderr trace

Changing `--mode`/`--model` on `send` sticks for later turns.

**Session flags (`new`)**:
- `--cwd DIR` sets the agent's working directory (default: current).
- `--role` takes `implementation | research | review | design | test | writing | general` (t3code's delegate roles) or
  free text.
- `--worktree` gives the agent its own git checkout on a `crew/<name>-…` branch.
- `--mode full|edit|read`; see Modes.
- `--install` fetches a missing registry agent first.
- `--replace` overwrites an existing session with the same name.

## Playbook: lead a team

The user says *"Grok does the drawing, agy does the research, codex writes the copy, Claude integrates."*

**1. Split the work and write self-contained briefs.** Sub-agents cannot see your conversation. Each task must say:
- what to produce and why;
- the constraints that matter;
- the exact deliverable format;
- where to save files (absolute paths).

crew adds a short brief on the first turn: who the agent is, that no human is watching, to save deliverables in its
cwd, and to lead its reply with the result.

**2. Launch in parallel and wait.**

```bash
python3 $C new grok -n painter --role design -d \
  "Hero image for 'Crane Coffee', a calm Kyoto-style café: flat vector origami crane, cream + vermilion, 16:9. Save PNGs under $PWD/assets/."
python3 $C new agy -n researcher --role research --mode read -d \
  "Who are the 5 most-loved specialty coffee brands in Japan right now, and what do their taglines have in common? Cite sources."
python3 $C new codex -n writer --role writing -d \
  "Draft landing-page copy for Crane Coffee: headline, 3 benefit lines, CTA. Calm, minimal, no clichés. Write it to $PWD/copy.md."
python3 $C wait                       # prints each answer as it lands
```

**3. Review and negotiate.** Each `send` goes back to the same conversation. Pass work between agents by file, not by
paraphrase:

```bash
python3 $C send writer --file "$PWD/research.md" "Rework the copy using these findings. Keep the headline under 8 words."
python3 $C send painter "Good. Make a 1:1 variant for social, same palette."
```

**4. Integrate it yourself.** Read the files they wrote and resolve any disagreements. Then report to the user, saying
which agent produced what.

Rules of thumb, most of them t3code's own orchestration rules:
- **Use the agent the user named.** If it isn't installed or signed in, say so; don't silently swap in another one.
- **Name sessions by role** (`painter`, `researcher`, `writer`), not by agent, so a second Codex can join as `reviewer`.
- **A fresh review is a new session.** `new claude -n reviewer --role review` with the artifact attached gives you
  independent eyes. `send` back to the author does not.
- **Fix small things yourself** rather than paying for a round trip.
- **Don't poll.** `wait` blocks efficiently. A `wait` that times out (exit 124) leaves the agents working; run it again.
- **Parallelism is per session.** One session runs one turn at a time (you get exit 3 if it's busy), but any number of
  different sessions can run at once.
- **Clean up.** `cancel` work you no longer need. `rm` sessions at the end of a project.

## Choosing agents

| Agent | Reach for it when |
|---|---|
| `grok` | Live X/Twitter and web search; image and video generation (xAI Imagine) |
| `agy` | Google-grounded research, multimodal input, long context, Gemini models |
| `codex` | Precise code edits, refactors, test fixing, tight copy; it can also generate images |
| `claude` | Careful multi-file coding, long-form writing, review, analysis |
| `gemini`, `copilot`, `cursor`, `kiro`, `goose`, `qwen`, `kimi`, `amp`, … | Whatever the user prefers. Every ACP agent works the same way |

## Modes

| `--mode` | Codex | Claude Code | ACP agents |
|---|---|---|---|
| `full` (default) | `danger-full-access`, never asks | `bypassPermissions` | every permission request approved (`allow_once` first) |
| `edit` | `workspace-write` | `acceptEdits` | read, search, fetch and edit approved; execute and other kinds rejected |
| `read` | `read-only` | `dontAsk` + read/web tools only | read, search, think and fetch approved; everything else rejected |

Use `read` for research and review. Use `--worktree` when two agents edit the same repo at once.

ACP agents sometimes ask the user a question through a permission prompt. Nobody is attached to answer it, so crew picks
the first option and reports the question under `[crew] questions it asked`. Elicitation forms are declined.

## What you get back

**stdout** carries the agent's final answer: the last message of the turn, which is the deliverable rather than the
narration. Under it come `[crew]` lines:
- `files changed`: from the protocol plus a before/after scan of the cwd, so shell-written files are caught too;
- `artifacts`: generated media paths;
- `questions it asked`;
- `notes`: rejected tools, a cut-off answer, a session that had to be re-created, an empty reply.

**stderr** carries the live trace: tool calls, approvals, heartbeats, timing.

**Exit codes**:

| Code | Meaning |
|---|---|
| 0 | ok |
| 1 | the turn failed (the error is printed) |
| 2 | usage |
| 3 | session busy |
| 124 | `wait` timed out |

`show <name> --trace` replays the trace. Everything lives under `~/.cache/crew/boards/<board>/<name>/`
(Windows: `%LOCALAPPDATA%\crew\boards\…`; override with `CREW_HOME`):
- `session.json` (state)
- `turns.jsonl` (every prompt and answer)
- `trace.log`
- `wire.log` (raw protocol)

**Boards** namespace sessions. The default board is derived from the current directory, so each project has its own
crew; `--board`/`CREW_BOARD` overrides it.

## Timing

Process start plus session resume costs about 0.5 s for Codex, 1 s for Claude, 1–2 s for Grok, and 3–10 s for agy (it
unpacks a bundle every launch). The real cost is the work itself, from seconds to many minutes. The default limit is
30 min per turn and 60 min per `wait`. Long jobs belong in `-d` + `wait`.

## Windows

- **What crew handles for you:**
  - npm's `.cmd` launchers are unwrapped to the real `.exe`, or to `node <entry>.js`, the way t3code does it.
  - Stopping an agent kills its whole process tree with `taskkill /T`.
  - `cancel` works through a flag file, so it doesn't depend on POSIX signals.
  - Output is always UTF-8, even when the console code page is GBK or cp1252.
  - Prompts read from stdin or `--file` may be UTF-8 or the local code page.
- **`-d` workers** start detached and try to leave the caller's job object. Some harnesses kill every process their
  shell command started anyway. In that case `wait` reports `worker process exited unexpectedly (see …worker.log)`.
  Then run the blocking form (`new`/`send` without `-d`) in the harness's own background mode, and read results with
  `show <name>`.
- **Session names** must be valid Windows file names, so `con`, `nul`, `com1` and the like are rejected.
- **PowerShell**: the same commands work. Only the shell syntax changes:

  ```powershell
  $C = "<skill-path>\scripts\crew.py"
  python $C check --live
  python $C new codex -n writer -d "Write the landing copy to $PWD\copy.md"
  python $C wait
  ```

  crew creates its data directory on first use. Run `check --live` first on a new machine.

## When things go wrong

- **"not signed in" / auth errors.** Give the user the login command shown and let them run it once.
- **A session can't be reopened** (deleted history, a different machine). crew starts a fresh native session, hands
  over the earlier turns as text, and notes it. The conversation carries on.
- **An empty answer.** crew notes how many tool calls failed. `send` the agent a "what happened?".
- **A stuck turn.** Run `cancel <name>`, then `send` again; the native session is kept.
- **agy** may keep working after it says it's done (background commands, scheduled wakes). crew holds the turn open
  until that work settles, as t3code does.

## Keeping up with t3code

```bash
python3 <skill-path>/scripts/sync_t3code.py            # report drift vs a local t3code checkout (~/code/t3code)
python3 <skill-path>/scripts/sync_t3code.py --write    # apply the mechanical updates
```

It reports:
- t3code commits that touched the agent layer since the last sync;
- new drivers and new registry quirks, with the source files to read;
- changed launch args and changed env scrubbing.

New registry agents need no work: they resolve by id at runtime. `references/t3code-map.md` explains how t3code wires
agents and how to port a new one.

## References

- `references/t3code-map.md`: how t3code chains agents (drivers → adapters → protocols → ACP Registry → orchestrator
  MCP), where each piece lives, how it maps onto crew, and a porting checklist.
- `references/protocols.md`: the wire protocols crew speaks (ACP, `codex app-server`, `claude -p stream-json`), for
  debugging with `wire.log` or extending an adapter.
