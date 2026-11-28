# How t3code chains agents, and how crew maps onto it

crew is a CLI distillation of t3code's provider layer. t3code is a server that drives many agent CLIs behind one
orchestration API. crew keeps the parts a lead agent needs: launch, session continuity, permission policy, result
extraction, and the agent catalog. It drops the UI, usage meters, MCP injection and the database.

Paths below are relative to a t3code checkout. The default checkout is `~/code/t3code`, the one `sync_t3code.py` reads.

## 1. Drivers: one per agent family

`apps/server/src/provider/builtInDrivers.ts` lists every driver:

```ts
BUILT_IN_DRIVERS = [CodexDriver, ClaudeDriver, CursorDriver, GrokDriver, FxDriver, OpenCodeDriver,
                    AntigravityDriver, KiroDriver, PiDriver, MuseDriver, AcpRegistryDriver]
```

Each implements `ProviderDriver` (`packages/provider-core/src/server/driver.ts`):

| Field | What it holds |
|---|---|
| `driverKind` | the driver's id |
| `metadata` | descriptive metadata |
| `configSchema` / `defaultConfig` | binary path, launch args, home dir, … |
| `create(input)` | builds a `ProviderInstance` |

A `ProviderInstance` holds:
- a status `snapshot`: installed, version, auth, models;
- an `orchestrationAdapter`, the part that runs conversations;
- `textGeneration`, `auth` and `usage`.

`ProviderInstanceRegistry` builds instances from settings. One driver can have many instances, such as two Codex homes.

## 2. Adapters: one conversation API, many protocols

`packages/provider-core/src/server/ProviderAdapter.ts` defines `ProviderAdapterV2`. Its methods:
- `openSession`, `ensureThread`, `resumeThread`
- `startTurn`, `steerTurn`, `interruptTurn`
- `respondToRuntimeRequest` (approvals and questions)
- `readThreadSnapshot`, `forkThread`, `rollbackThread`, `compactThread`

Every adapter emits one normalized event stream: `message.updated`, `turn_item.updated`, `runtime_request.updated`,
`plan.updated`, `background_work.updated`, `subagent.updated`, `turn.terminal`, …

Runtime policy is one enum, `RuntimeMode = approval-required | auto-accept-edits | auto | full-access`
(`packages/contracts/src/providerPolicy.ts`). Each adapter maps it onto native knobs. crew's `--mode full|edit|read`
is the same idea, cut down to the three policies that make sense when no human is attached.

| Family | t3code implementation | Wire | crew adapter |
|---|---|---|---|
| Codex | `apps/server/src/orchestration-v2/Adapters/CodexAdapterV2.ts`, `packages/effect-codex-app-server` | `codex app-server -c thread_unload_delay_secs=0`, JSON-RPC without the `jsonrpc` field | `CodexAdapter` |
| Claude | `Adapters/ClaudeAdapterV2.ts` (Claude Agent SDK) and `textGeneration/ClaudeTextGeneration.ts` (`claude -p`) | stream-json | `ClaudeAdapter` (`claude -p --output-format stream-json`, `--session-id`/`--resume`) |
| ACP | `packages/provider-acp/src/server/AcpSessionRuntime.ts` + `adapter.ts`; flavors in `packages/provider-{grok,kiro,fx}` and `apps/server/src/provider/acp/Antigravity*` | JSON-RPC 2.0 / ACP | `AcpAdapter`, configured per agent by `catalog.json` `acp` blocks |
| Cursor | `packages/provider-cursor` (`@cursor/sdk` in a worker process) | private JSONL | registry `cursor` → `cursor-agent acp` |
| OpenCode | `packages/provider-opencode` (`opencode serve` + HTTP/SSE SDK) | HTTP | registry `opencode` → `opencode acp` |
| Pi | `packages/provider-pi` (`pi --mode rpc`) | custom JSONL | registry `pi-acp` (the ACP bridge) |
| Muse | `packages/provider-muse` (MSP via `@muse-code/sdk`) | MSP | registry `muse-code` → `muse acp` |

crew routes the last four through ACP. Each has an ACP mode in the registry, so one well-tested adapter covers them and
no extra protocol code is needed.

## 3. The ACP Registry: breadth without code

`packages/provider-acp-registry/src/server/AcpRegistrySupport.ts`:

- **Index**: `https://cdn.agentclientprotocol.com/registry/v1/latest/registry.json`, shaped
  `{version, agents:[{id, name, version, description, distribution:{binary?, npx?, uvx?}}]}`.
  - `binary` is keyed by platform (`darwin-aarch64`, `linux-x86_64`, …) as `{archive, cmd, sha256?, args?, env?}`.
  - `npx`/`uvx` are `{package: "<name>@<exact version>", args?, env?}`.
- **Distribution choice** (`resolveAcpRegistryDistribution`): binary, then npx, then uvx.
- **Install**:
  - binary: archive download, sha256 check, extract;
  - npx: `npm install --global <pkg@ver> --prefix <managed dir>`, then run the bin directly (no `npx` per launch);
  - uvx: `uv tool install`.
- **Launch**: `{command, args: dist.args, env: {...host, ...dist.env}}`.

crew does the same in `install_agent()`, under `~/.cache/crew/agents/<id>/<version>/`. A binary already on PATH wins
because it carries the user's sign-in. crew only takes a PATH binary whose name matches the registry's `cmd`, the
agent id, or the package name.

Per-agent quirks live in `packages/provider-acp-registry/src/server/adapter.ts`, which detects agents by registry id or
binary name, and in `*Acp.ts` (claude, copilot, devin, droid, kimi, omp, opencode). Most of them concern t3code's UI
(subagent routing, elicitation forms, MCP transport). crew keeps the behavioural ones in `catalog.json`
`registry_overrides`:
- claude-acp needs `CLAUDE_AGENT_ACP_EXPERIMENTAL_V2=1`;
- Antigravity lingers after `end_turn`;
- Kimi's `end_turn` can hide a failure.

## 4. The orchestrator MCP: t3code's agent-to-agent layer

`packages/contracts/src/orchestratorMcp.ts` and `packages/provider-core/src/server/orchestrationInstructions.ts`
expose tools to the agents themselves, so one agent can delegate to another provider:

| t3code tool | crew equivalent |
|---|---|
| `orchestrator_capabilities` | `crew.py agents` / `check` |
| `delegate_task {task, target{providerInstanceId, model, options}, role, isolation, mode}` | `crew.py new <agent> --role … [--worktree] [-d]` |
| `delegate_task` `mode: "async"` / `"wait"` | `-d` + `wait` / blocking `new` |
| `isolation: "worktree"` | `--worktree` |
| `t3_thread_send` | `crew.py send` |
| `t3_thread_read` | `crew.py show --history` |
| `t3_thread_wait` / completion wake | `crew.py wait` |
| `task_cancel` / `t3_thread_interrupt` | `crew.py cancel` |
| `t3_thread_list` | `crew.py ls` |

The rules t3code gives agents carry over into SKILL.md:
- don't poll a running delegate;
- a new review is a new delegate, not a send;
- never switch provider unasked;
- children do the work themselves and start no sub-agents.

## 5. Behaviour crew copied, and where it came from

| Behaviour | t3code source |
|---|---|
| Codex final text = `agentMessage` with phase `final_answer` (or unset) | `CodexAdapterV2.ts` |
| Codex resume: `excludeTurns`, unarchive on "archived", retry on "active writer" | `CodexAdapterV2.ts` |
| Claude: mint the session id (`--session-id`), resume with `--resume`, "No conversation found" → fresh session + history | `ClaudeAdapterV2.ts` |
| Claude env scrub, so a child doesn't join the parent's session | `Drivers/ClaudeHome.ts` `CLAUDE_HOST_SESSION_VARIABLES` |
| Claude read-only = `dontAsk` + read tools | `ClaudeAdapterV2.ts` permission mapping |
| ACP: no fs/terminal capabilities | `AcpSessionRuntime.ts` |
| ACP permissions: `allow_once` before `allow_always` | `provider-acp/src/server/adapter.ts`, `clientPolicy.ts` |
| ACP: drop replayed history during `session/load` and `_meta.isReplay` | `AcpSessionRuntime.ts`, `runtimeModel.ts` |
| ACP: mode/model/effort via `session/set_config_option` (category `mode`/`model`/`thought_level`), else `session/set_mode` | `AcpSessionRuntime.ts` |
| ACP: authenticate on auth-required, then retry `session/new` | `AcpSessionRuntime.ts` |
| Grok: `session/load` may go unanswered after replay → 2 s idle = loaded | `provider-grok/src/server/acpSupport.ts` |
| Kiro: `acp --agent-engine=v3 --auth-method=cli`, `autopilot=on` for full access | `provider-kiro/src/server/acpSupport.ts` |
| agy: authenticate eagerly, `session/resume` (no replay), private TMPDIR, linger after `end_turn` while background commands run, `interaction_*` permission = question | `apps/server/src/provider/acp/Antigravity*.ts`, `AntigravityAdapterV2.ts` |
| Process groups killed as a tree | `AcpSessionRuntime.ts`, `ClaudeAdapterV2.ts` |
| History handoff when a native session is gone | `ProviderAdapterV2.injectHistory`, handoff budget in `provider-core` |

## 6. Porting checklist: when `sync_t3code.py` reports something new

1. **A new registry agent.** Nothing to do: it resolves by id. Optionally add a short alias in `catalog.json` `agents`
   (`{"registry": "<id>", "summary": "…"}`).
2. **A new registry quirk** (a `registryAgentId === "x"` branch in `provider-acp-registry/.../adapter.ts`). Read the
   branch and its `*Acp.ts`. If it changes behaviour for a headless client, add `registry_overrides["x"]`:
   - launch env → `env`;
   - extra args → `args_append`;
   - session `_meta`, auth method, resume method or mode ids → `acp`;
   - anything a human should know → `notes`.
3. **A new built-in driver.** Open its `driver.ts` and `acpSupport.ts` (or adapter).
   - **If it speaks ACP**, add a catalog entry with `protocol: "acp"`, `bins` (from `settings.ts`
     `makeBinaryPathSetting`), an `args` template, and an `acp` block. Also set `t3code_driver` and `registry` if the
     registry lists it.
   - **If it speaks something else and has no ACP mode**, add an adapter class to `crew.py` next to `CodexAdapter`
     with the same `run(prompt, native_id) -> TurnResult` contract, and a `protocol` name in `ADAPTERS`.
4. **Changed launch args, env scrub or registry URL.** `sync_t3code.py --write` applies these.
5. Run `crew.py check <agent>`, then a two-turn smoke test:
   `new <agent> -n t "Reply with PONG"` and `send t "What did you reply?"`.
   Then commit `catalog.json` with the new stamp.

### `args` template syntax (catalog.json)

```json
"args": ["agent", "--no-leader",
         {"when": "model", "args": ["--model", "{model}"]},
         {"when": "mode=full", "args": ["--always-approve"]},
         "{extra}", "stdio"]
```

- Strings may use `{model}`, `{effort}` and `{cwd}`.
- `{"when": …}` blocks apply when the condition holds: `model`, `effort`, `!model`, `mode=full`, `mode=full|edit`.
- `"{extra}"` is where the user's `--arg` values go. They are appended when it is absent.

### `acp` block keys

| Key | Meaning |
|---|---|
| `session_meta` | `{mode-or-"*": {...}}`, sent as `_meta` on `session/new`, `load` and `resume` |
| `init_meta` | `_meta` on `initialize` |
| `auth_method`, `auth_eager` | `authenticate {methodId}`, sent before `session/new` (eager) or after an auth error |
| `resume` | `auto` (resume, then load), `resume`, or `load` |
| `load_idle_ready` | seconds of silence after replay that count as "loaded" |
| `linger` | keep the process alive after `end_turn` until background tool calls settle |
| `private_tmp` | per-process TMPDIR, deleted afterwards |
| `mode_values` | `{full|edit|read: "<agent mode id>"}`. Otherwise crew matches common ids |
| `config` | `{mode: {configId: value}}`, extra `session/set_config_option` calls per mode |
| `effort_config` | config option id for `--effort` |
| `model_via` | `"flag"` when `--model` is already in `args` (skips ACP model selection) |
| `startup_timeout` | seconds allowed for `initialize` |
