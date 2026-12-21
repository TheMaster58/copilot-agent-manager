# Copilot CLI compatibility notes (CLI-0)

> **Planning notes, not a feature.** These are research notes for a possible future backend that
> would drive the GitHub Copilot CLI instead of the Copilot SDK. Nothing described here is part of
> the library today; cam runs agents through the Copilot SDK only. The open questions below are
> still unanswered.

Pinned version: **@github/copilot 1.0.128** (latest on npm on 2026-12-17).

These notes come in two parts. "Checked" items were read from the 1.0.128 CLI's own `--help` and
`copilot help <topic>` pages, or seen in signed-out runs of `scripts/cli_spike/run_spike.py`
(no token, no premium requests). "Open" items need the live spike run (`scenarios: core`, then
`all`) and are filled in from the recorded fixtures in `tests/fixtures/cli/`.

## Checked on 1.0.128

### Install and version
- `npm install -g @github/copilot@<version>` installs a binary that can download newer builds of
  itself. Pass `--no-auto-update` on every run, and set `COPILOT_AUTO_UPDATE=false` too (it is
  already the default when `CI` is set). Otherwise the pinned version is not the version that runs.
- `copilot --version` prints `GitHub Copilot CLI 1.0.128.`; the backend should read it once at
  start and refuse versions outside a tested range.

### Exit and output
- A failed run prints exactly one JSONL line on stdout and exits 1:
  `{"type":"result","exitCode":1,"sessionId":…,"usage":{"premiumRequests":0,"totalApiDurationMs":0,"sessionDurationMs":…,"codeChanges":{…}}}`.
  The human error ("No authentication information found.") goes to stderr only. So the backend
  must read the `result` line for the exit code and keep stderr for the error text.
- `--usage-output-file <file>` writes a JSON summary at the end of every run, even a failed one:
  `totalNanoAiu` (10^9 = 1 AI credit), `totalPremiumRequestCost`, `modelMetrics`,
  `agentMetrics` (`main` plus one entry per sub-agent), token counts. **Use this file for
  `usage_records`**, not a stdout line. It answers most of the plan's "which line carries usage?".
- Billing is now "AI credits"; accounts on the legacy platform (Copilot Free included) still see
  premium requests: one per prompt times the model's multiplier. Sub-agent calls count toward AI
  credits but not as extra prompts. `--max-ai-credits` (minimum 30) can cap a run.

### Per-run folder (COPILOT_HOME)
- Even a signed-out run writes into COPILOT_HOME: `config.json`, `settings.json.lock`, `logs/` (unless `--log-dir` points elsewhere),
  and `session-state/<id>/` (`workspace.yaml`, `checkpoints/`, `files/`, later `events.jsonl`,
  `plan.md`, `session.db`). The folder is not read-only scratch.
- **Resume needs the session state.** `--session-id <id>` either names a new session or resumes
  `$COPILOT_HOME/session-state/<id>/`. The plan deletes the run folder after a run, so resume
  would break. Change: keep `home/session-state/` per session (or move it under a long-lived
  per-session home) and only delete it when the session is closed.
- The real `~` must stay out of a run. The spike sets `HOME` to an empty folder inside the run
  as well as `COPILOT_HOME`.

### Agents
- Profiles are found in `$COPILOT_HOME/agents`, in the start folder and **its parent folders**
  (`.github/agents`, `.claude/agents`), and in `--add-dir` folders. Personal (COPILOT_HOME)
  profiles win over project ones. Change: create run folders **outside any repository**, or a
  repo's own `.github/agents` leaks into runs.
- Frontmatter fields 1.0.128 knows: `description` (required), `name`, `tools`, `model`,
  `mcp-servers`, `skills`, `hooks`, `disable-model-invocation`, `user-invocable`,
  `reasoning-effort`, `model-policy`, `include-custom-instructions`, `strict-tools-list`,
  `deferred-tool-loading`, `github`, `infer`. `mcp-servers` per profile is worth a look for
  CLI-2: it may replace one shared mcp-config.json.
- `subagents.maxDepth` and `subagents.maxConcurrency` are ignored on plans without usage-based
  billing, so on Copilot Free the backend cannot limit nesting through settings.

### Skills
- Skills load from `$COPILOT_HOME/skills` (seen in `skill list --json`, source
  `personal-copilot`) and from the work folder's `.github/skills`, `.agents/skills` and
  `.claude/skills` (source `project`), even without `--add-dir`. **This answers the plan's
  question: yes, COPILOT_HOME/skills works.**
- The CLI also ships built-in skills (`customize-cloud-agent`, `github-pr-media`, `pr-stack`).
  Change: write `disabledSkills` into `home/settings.json` so only the profile's skills exist.

### MCP
- User config is `$COPILOT_HOME/mcp-config.json` (JSONC). `--additional-mcp-config` adds more per
  run. Workspace files (`.mcp.json`, `.github/mcp.json`) load only in a trusted folder, and a
  `-p` run in an untrusted folder skips them and workspace hooks; `--trust-folder` exists.
- `--disable-builtin-mcps` turns off `github-mcp-server` and `githubiq`; a built-in
  `computer-use` server is listed as disabled already.
- `mcp get` shows our env entry unchanged as `${CAM_SECRET_1}`, so expansion (if any) happens
  when the server starts. Whether it expands is open (below).
- **`--secret-env-vars` removes the named variables from shell and MCP server environments.**
  The plan uses `--secret-env-vars CAM_SECRET_n` *and* `${CAM_SECRET_n}` in mcp-config.json. If
  `${VAR}` reads the stripped environment, the server gets an empty value. The spike runs both
  ways (`mcp-call` without the flag, `mcp-secret-env` with it). The help also says masking is
  partial: a value that reaches a tool result still goes to the model and the saved history.

### Permissions
- Rule syntax: `server(tool)` for MCP tools (`issues(get_issue)`), plus `shell(cmd:*)`,
  `write(path)`, `read(path)`, `url(...)`, `memory`. Deny rules win over everything.
- In `-p` mode a tool call that would need a prompt is denied, not hung.

### ACP (CLI-6)
- The command is **`copilot --acp`** (`--stdio` is accepted but not documented). The initialize
  handshake works signed out and reports `loadSession: true`, MCP over `http` and `sse`,
  session `close` and `list`, auth method `copilot-login`, and steering in `_meta`. A client can
  declare `interactive: false`. Change the plan's command line for CLI-6 to `--acp`.

## Open: answered by the live run

| # | Question | Scenario(s) |
|---|---|---|
| Q1 | Event types and fields on stdout with `--output-format json` | plain, subagent, mcp-call, denied-tool, skills, error-model, stream-on |
| Q2 | Is a profile's `tools:` list honoured under COPILOT_HOME/agents? | subagent, profile-tool-pin |
| Q3 | Is `${VAR}` expanded in mcp-config.json? | mcp-call, mcp-secret-env |
| Q4 | MCP tool name: `server(tool)` or `server/tool`? | mcp-call, mcp-call-slash |
| Q5 | Do sub-agents run on the run's `--allow-tool`? | subagent-mcp |
| Q6 | Can sub-agents call sub-agents? | subagent, nested-subagent |
| Q7 | Where does usage show up (result line, usage file, events)? | plain |
| Q8 | Which skill folders load in a real run? | skills |
| Q9 | Exit codes for error, denial, interrupt, empty reply | error-model, denied-tool, interrupt, unapproved-shell, empty-response |
| Q10 | Does `--secret-env-vars` break `${VAR}`, and what is masked? | mcp-secret-env |
| Q11 | Start-up time, and two runs at once | plain, parallel-a, parallel-b |
| Q12 | Does resume work, and does it need the same home? | resume, resume-fresh-home |
| Q13 | Is stdout the same as session-state `events.jsonl`? | plain |
| Q14 | Built-in tool names; does `--available-tools` hide delegation? | subagent, subagent-available-tools |

When the run is in, replace each row with the answer and the fixture that shows it, and move the
plan changes it implies into the plan doc.

## Plan changes this suggests
1. Add `--no-auto-update` to the command line and pin the version in CI.
2. Read usage from `--usage-output-file`; keep the `result` line for exit code and session id.
3. Keep `session-state/` for sessions that can be resumed.
4. Create run folders outside any repository.
5. Disable the built-in skills in the run's `settings.json`.
6. Decide between `--secret-env-vars` and `${VAR}` after Q10 (they may not work together).
7. Use `copilot --acp` for CLI-6.
