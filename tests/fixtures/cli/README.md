# Copilot CLI fixtures

Recorded by `scripts/cli_spike/run_spike.py` through the manual "CLI spike" workflow, then
committed here so CLI backend tests can replay real output without a token.

One folder per scenario:

| File | What it is |
|---|---|
| `events.jsonl` | stdout of `copilot -p … --output-format json` (or of the probe command) |
| `stderr.txt` | stderr |
| `usage.json` | the `--usage-output-file` summary, when written |
| `transcript.md` | the `--share` transcript, when written |
| `session-events.jsonl` | `COPILOT_HOME/session-state/<id>/events.jsonl`, when written |
| `meta.json` | command line, env names, exit code, wall time, the `result` line, event types and their keys, files left in COPILOT_HOME, and where a secret appeared before redaction |

Everything is redacted before it is written: the token and test secrets become `<REDACTED>`,
the run folder `<RUN>`, the Python path `<PYTHON>`, the repo `<REPO>` and the home `<HOME>`.
The runner exits 2 if a secret is still present, and the workflow uploads only this redacted
output (never the raw run folders).

To refresh: run the workflow, download the `cli-spike-<version>-<tier>` artifact, and copy its
`fixtures/<scenario>/` folders here. The plan's CLI-0 needs at least `plain`, `subagent`,
`mcp-call`, `denied-tool` and `error-model`.
