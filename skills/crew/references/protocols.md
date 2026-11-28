# Wire protocols crew speaks

Each one is newline-delimited UTF-8 JSON over the child's stdin/stdout. crew uses binary pipes and does its own
framing, so Windows text mode can't rewrite `\n` as `\r\n`. Stderr is drained and kept as a tail for error
messages. Every child runs in its own process group, so cleanup kills the whole tree: the group on POSIX, `taskkill /T /F` on
Windows. `crew.py cancel` writes a `cancel` flag file in the session directory. The worker polls it, sends the agent's
polite stop (`session/cancel` / `turn/interrupt` / SIGINT), records the turn and exits. If the worker does not exit
within 30 s, cancel kills the worker and the agent tree by pid. The raw traffic of each
turn is appended to `~/.cache/crew/boards/<board>/<name>/wire.log`:
- `>>` sent
- `<<` received
- `!!` stderr

## ACP (Agent Client Protocol)

Agents: grok, agy and every ACP Registry agent. Spec: <https://agentclientprotocol.com>.

```jsonc
>> {"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":1,
     "clientCapabilities":{"fs":{"readTextFile":false,"writeTextFile":false},"terminal":false},
     "clientInfo":{"name":"crew","version":"…"}}}
<< {"result":{"protocolVersion":1,"agentCapabilities":{"loadSession":true,
     "sessionCapabilities":{"resume":{},"list":{}, …}},"authMethods":[{"id":"…"}], "agentInfo":{…}}}
>> {"method":"authenticate","params":{"methodId":"oauth-personal"}}        // agy: always; others: on auth error
>> {"method":"session/new","params":{"cwd":"/abs","mcpServers":[],"_meta":{…}}}   → {"sessionId", "modes"?, "configOptions"?}
>> {"method":"session/resume","params":{"sessionId","cwd","mcpServers":[]}}        // no replay
>> {"method":"session/load","params":{"sessionId","cwd","mcpServers":[]}}          // replays history as session/update
>> {"method":"session/set_config_option","params":{"sessionId","configId":"mode|model|…","value":"…"}}
>> {"method":"session/set_mode","params":{"sessionId","modeId":"…"}}               // when there is no mode config option
>> {"method":"session/prompt","params":{"sessionId","prompt":[{"type":"text","text":"…"}]}}
<< {"method":"session/update","params":{"sessionId","update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"…"}}}}
<< {"method":"session/update","params":{…"update":{"sessionUpdate":"tool_call","toolCallId","title","kind","status","locations":[{"path"}],"rawInput"}}}}
<< {"method":"session/update","params":{…"update":{"sessionUpdate":"tool_call_update","toolCallId","status":"completed|failed","content":[{"type":"diff","path"}],"rawOutput"}}}}
<< {"id":…,"result":{"stopReason":"end_turn|max_tokens|refusal|cancelled","usage"?:{…}}}
>> {"method":"session/cancel","params":{"sessionId"}}                              // notification
```

**Notes:**
- **Session id**: crew sends `session/resume` when the agent advertises `sessionCapabilities.resume`, otherwise
  `session/load` (if `loadSession`). The catalog can force one or the other.
- **Same cwd on reopen**: sessions are stored per cwd, so reopening must pass the original cwd. crew stores it.
- **Replay**: updates that arrive during `session/load`, or that carry `_meta.isReplay`, are ignored.
- **The answer**: the text after the last tool call, that is, the last message segment. Chunks are split into segments
  at tool calls. `show --all` prints every segment.
- **Changed files**: from `locations` and `diff` content on edit-kind tool calls that ended `completed`, plus crew's
  before/after cwd scan.

**Agent → client requests:**
- **`session/request_permission`** carries `{toolCall:{toolCallId, kind, title}, options:[{optionId, kind, name}]}`.
  Reply `{"outcome":{"outcome":"selected","optionId":"…"}}`, or `{"outcome":{"outcome":"cancelled"}}`.
  - Option kinds: `allow_once`, `allow_always`, `reject_once`, `reject_always`.
  - Tool kinds: `read`, `edit`, `delete`, `move`, `search`, `execute`, `think`, `fetch`, `other`.
- **Elicitation** is answered `{"action":"decline"}`.
- **Anything else** gets error `-32601`. Because crew declares no fs or terminal capability, agents use their own tools.

**Agent-specific behaviour:**
- **agy**:
  - It can keep working after `end_turn`, and every reply ends with a `usage_update`. crew lingers while `execute`
    tool calls (non-daemon) or "Run schedule" are open, waits up to 120 s for the wake reply, then waits 3 s of quiet.
  - Questions to the user arrive as permission requests whose `toolCallId` starts with `interaction_`.
  - API errors arrive as ordinary text plus `end_turn`.
- **grok**: `session/load` can stay unanswered after the replay. 2 s of silence counts as loaded.

## Codex — `codex app-server`

JSON-RPC without the `"jsonrpc"` field. Generate the exact schema for the installed version with
`codex app-server generate-json-schema --out DIR`.

```jsonc
>> {"id":1,"method":"initialize","params":{"clientInfo":{"name":"crew","title":"…","version":"…"},
     "capabilities":{"experimentalApi":true,"optOutNotificationMethods":["turn/diff/updated", …]}}}
>> {"method":"initialized"}
>> {"id":2,"method":"thread/start","params":{"cwd":"/abs","approvalPolicy":"never","sandbox":"danger-full-access|workspace-write|read-only","model"?:"…"}}
<< {"id":2,"result":{"thread":{"id":"<thread id>", …},"model":"…"}}
>> {"id":2,"method":"thread/resume","params":{"threadId":"…","excludeTurns":true,"cwd":"…","approvalPolicy":"never","sandbox":"…"}}
>> {"id":3,"method":"turn/start","params":{"threadId","cwd","input":[{"type":"text","text":"…","text_elements":[]}],
     "approvalPolicy":"never","sandboxPolicy":{"type":"dangerFullAccess|workspaceWrite|readOnly"},"effort"?:"…"}}
<< {"method":"item/started","params":{"item":{"type":"commandExecution|fileChange|webSearch|mcpToolCall|imageGeneration|…"},"turnId"}}
<< {"method":"item/agentMessage/delta","params":{"delta":"…","itemId","turnId"}}
<< {"method":"item/completed","params":{"item":{"type":"agentMessage","text":"…","phase":"commentary|final_answer|null"}}}
<< {"method":"item/completed","params":{"item":{"type":"fileChange","changes":[{"path","kind"}],"status":"completed"}}}
<< {"method":"thread/tokenUsage/updated","params":{"tokenUsage":{"total":{…},"last":{…}}}}
<< {"method":"turn/completed","params":{"turn":{"id","status":"completed|interrupted|failed","error"?:{"message"}}}}
>> {"id":9,"method":"turn/interrupt","params":{"threadId","turnId"}}
```

**Notes:**
- **The answer**: the last `agentMessage` whose phase is `final_answer` or unset.
- **Lifetime**: the turn lives inside the app-server process, so crew keeps it alive until `turn/completed`.
- **Server requests**: with `approvalPolicy: "never"` none should arrive. If one does:

| Request | crew's reply |
|---|---|
| `item/commandExecution/requestApproval` | `{"decision":"accept"\|"decline"}` |
| `item/fileChange/requestApproval` | `{"decision":"accept"\|"decline"}` |
| `execCommandApproval` / `applyPatchApproval` | `{"decision":"approved"\|"denied"}` |
| `item/permissions/requestApproval` | `{"permissions":{…},"scope":"turn"}` |
| `item/tool/requestUserInput` | `{"answers":{}}` |
| `mcpServer/elicitation/request` | `{"action":"decline"}` |

- **Resume errors**:
  - "archived": call `thread/unarchive`, then retry.
  - "active writer" / "is closing": a previous process still holds the thread; wait and retry.
  - Anything else: crew re-creates the session with a history handoff.

## Claude Code — `claude -p --output-format stream-json --verbose`

The prompt goes on stdin. Flags:
- `--permission-mode bypassPermissions|acceptEdits|dontAsk`;
- `--allowedTools Read,Glob,Grep,WebSearch,WebFetch,TodoWrite` for read mode;
- `--session-id <uuid>` on the first turn, `--resume <uuid>` after;
- `--model`, `--effort`.

```jsonc
<< {"type":"system","subtype":"init","session_id":"…","model":"…","cwd":"…","permissionMode":"…"}
<< {"type":"assistant","message":{"id":"msg_…","content":[{"type":"text","text":"…"},{"type":"tool_use","id","name":"Write","input":{"file_path":"…"}}]},"parent_tool_use_id":null}
<< {"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"…","is_error":false}]}}
<< {"type":"result","subtype":"success","is_error":false,"result":"<final text>","session_id":"…",
    "total_cost_usd":…,"num_turns":…,"usage":{…},"permission_denials":[…],"terminal_reason":"completed"}
```

**Notes:**
- **Environment**: crew removes `CLAUDECODE`, `CLAUDE_CODE_SESSION_ID` and the rest of t3code's
  `CLAUDE_HOST_SESSION_VARIABLES` from the child's environment. Otherwise a Claude Code started from inside another
  Claude Code joins the parent's session.
- **Same cwd on resume**: sessions are stored under `~/.claude/projects/<encoded cwd>/`, so `--resume` needs the
  original cwd.
- **Lost session**: "No conversation found with session ID" (in `result.errors`) means the session is gone. crew starts
  a new session with the history handed over.
- **Root**: bypass mode is refused as root. Use `--mode edit`.
- **After a cancelled turn**: resuming emits an extra, empty `result` first (`num_turns: 0`, no `terminal_reason`).
  It closes the interrupted turn. crew skips it and waits for the real one.
