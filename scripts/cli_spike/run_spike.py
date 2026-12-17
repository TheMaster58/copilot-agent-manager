#!/usr/bin/env python3
"""CLI-0 spike: run the pinned Copilot CLI against tiny scenarios and record its real output.

No library code depends on this script. It builds the same per-run folder the CLI backend plan
describes (a throwaway COPILOT_HOME with agent profiles, mcp-config.json and skills, plus a work
folder), runs `copilot -p ... --output-format json` once per scenario, and keeps everything the
CLI printed or wrote, so the open questions in the plan are answered by recordings, not by docs.

    python scripts/cli_spike/run_spike.py --out spike-out --scenarios offline   # free, no token
    python scripts/cli_spike/run_spike.py --out spike-out --scenarios core      # 9 prompt runs
    python scripts/cli_spike/run_spike.py --out spike-out --scenarios all       # 20 prompt runs

Live scenarios need COPILOT_GITHUB_TOKEN. Output, per scenario, under <out>/fixtures/<name>/:
events.jsonl (stdout), stderr.txt, meta.json, and when the CLI wrote them usage.json,
transcript.md and session-events.jsonl. Every file is redacted before it is written (token,
secret values, runner paths), and meta.json records where a secret value appeared *before*
redaction, which is how the spike measures what --secret-env-vars really masks.
<out>/summary.md is a Markdown report for the workflow's Summary page.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
ISSUES_SERVER = REPO / "examples" / "mcp" / "issues_server.py"
SECRET_VALUE = "demo-spike-" + uuid.uuid4().hex[:12]  # the issues server only starts with "demo-…"

# Open questions from the plan ("Questions CLI-0 must answer before CLI-2 starts") plus the
# ones the 1.0.128 help text raised. Scenarios list the IDs they answer; summary.md groups by them.
QUESTIONS = {
    "Q1": "JSONL event shapes: which `type` values appear, and which fields each carries",
    "Q2": "Does a user-level profile under COPILOT_HOME/agents honour its `tools:` list?",
    "Q3": "Is ${VAR} expanded inside mcp-config.json `env` (and `headers`)?",
    "Q4": "Does --available-tools / --allow-tool take MCP tools as server(tool) or server/tool?",
    "Q5": "Do sub-agents inherit the run's --allow-tool approvals?",
    "Q6": "Can a sub-agent call another sub-agent?",
    "Q7": "Which line carries token / premium-request usage?",
    "Q8": "Are skills loaded from COPILOT_HOME/skills as well as from --add-dir folders?",
    "Q9": "Exit codes: success, error, denied tool, interrupt, empty final response",
    "Q10": "Does --secret-env-vars still let ${VAR} reach the MCP server, and is the value masked?",
    "Q11": "Start-up time of one CLI process, and two runs side by side with separate homes",
    "Q12": "Resume: does --session-id resume, and does it need the same COPILOT_HOME?",
    "Q13": "Does the stdout JSONL match session-state/<id>/events.jsonl?",
    "Q14": "Built-in tool names (delegation, shell, file read) and whether --available-tools hides delegation",
}


@dataclass
class Scenario:
    name: str
    tier: str  # offline (free), core, extra
    questions: list[str]
    prompt: str = ""
    agents: dict[str, str] = field(default_factory=dict)  # file stem -> full file text
    home_skills: dict[str, str] = field(default_factory=dict)  # skill name -> SKILL.md text
    dir_skills: dict[str, str] = field(default_factory=dict)  # loaded through --add-dir
    mcp: bool = False
    secret_env: bool = False  # list CAM_SECRET_1 in --secret-env-vars
    args: list[str] = field(default_factory=list)
    agent: str | None = "root"
    interrupt_after: float | None = None
    reuse_home_of: str | None = None  # resume scenarios run in another scenario's folder
    reuse_session: bool = False
    parallel_group: str | None = None
    raw_argv: list[str] | None = None  # offline probes: run these args instead of -p


def profile(
    name: str, description: str, body: str, tools: list[str] | None = None, root: bool = False
) -> str:
    lines = ["---", f"name: {name}", f"description: {description}"]
    if tools is not None:
        lines.append("tools: [" + ", ".join(json.dumps(t) for t in tools) + "]")
    if root:
        lines.append("disable-model-invocation: true")
    lines += ["---", body.strip(), ""]
    return "\n".join(lines)


def skill(name: str, description: str, body: str) -> str:
    return f"---\nname: {name}\ndescription: {description}\n---\n{body.strip()}\n"


ROOT_PLAIN = {
    "root": profile("root", "Root agent for the cam spike.", "You answer briefly.", tools=[], root=True)
}
ROOT_ISSUES = {
    "root": profile(
        "root",
        "Root agent for the cam spike.",
        "You look up issues with the issues tools. Answer briefly.",
        tools=["issues"],
        root=True,
    )
}
TRIAGE = profile(
    "triage",
    "Triage helper. Use it when asked to triage.",
    "When asked, reply with exactly: triaged",
    tools=[],
)
# Roots that delegate leave `tools:` out (all tools), because the name of the CLI's delegation
# tool is itself something the spike finds out (Q14).
ROOT_WITH_TRIAGE = {
    "root": profile(
        "root",
        "Root agent for the cam spike.",
        "You never answer triage requests yourself. Always hand them to the triage agent and report its answer.",
        root=True,
    ),
    "triage": TRIAGE,
}
SUBAGENT_MCP_AGENTS = {
    "root": profile(
        "root",
        "Root agent for the cam spike.",
        "Always hand issue lookups to the issue-reader agent and report its answer.",
        root=True,
    ),
    "issue-reader": profile(
        "issue-reader",
        "Looks up issues. Use it for any issue lookup.",
        "Use get_issue and reply with the issue title only.",
        tools=["issues"],
    ),
}
ISSUES_FLAGS = ["--available-tools", "issues(get_issue)", "--allow-tool", "issues(get_issue)"]
GET_PROJ1 = "Use the get_issue tool to fetch issue PROJ-1 and reply with its title only."


def scenarios() -> list[Scenario]:
    s: list[Scenario] = [
        # ---- offline: no token, no premium requests ----
        Scenario("probe-version", "offline", ["Q11"], raw_argv=["--version"]),
        Scenario("probe-help", "offline", [], raw_argv=["--help"]),
        Scenario(
            "probe-skills",
            "offline",
            ["Q8"],
            agents=ROOT_PLAIN,
            home_skills={
                "cam-home-echo": skill("cam-home-echo", "Home skill probe.", "Print HOME-SKILL-OK.")
            },
            dir_skills={"cam-dir-echo": skill("cam-dir-echo", "add-dir skill probe.", "Print DIR-SKILL-OK.")},
            raw_argv=["skill", "list", "--json"],
        ),
        Scenario(
            "probe-mcp",
            "offline",
            ["Q3"],
            agents=ROOT_ISSUES,
            mcp=True,
            raw_argv=["mcp", "get", "issues", "--show-secrets"],
        ),
        Scenario(
            "no-auth", "offline", ["Q1", "Q9", "Q11"], prompt="Reply with exactly: pong", agents=ROOT_PLAIN
        ),
        # ---- core: one premium request each (times the model's multiplier) ----
        Scenario(
            "plain",
            "core",
            ["Q1", "Q7", "Q9", "Q11", "Q13"],
            prompt="Reply with exactly: pong",
            agents=ROOT_PLAIN,
        ),
        Scenario(
            "subagent",
            "core",
            ["Q1", "Q2", "Q6", "Q14"],
            agents=ROOT_WITH_TRIAGE,
            prompt="Please triage this: 'login button does nothing'. Report what the triage agent said.",
        ),
        Scenario(
            "mcp-call",
            "core",
            ["Q1", "Q3", "Q4"],
            agents=ROOT_ISSUES,
            mcp=True,
            prompt=GET_PROJ1,
            args=ISSUES_FLAGS,
        ),
        Scenario(
            "mcp-call-slash",
            "core",
            ["Q4"],
            agents=ROOT_ISSUES,
            mcp=True,
            prompt=GET_PROJ1,
            args=["--available-tools", "issues/get_issue", "--allow-tool", "issues/get_issue"],
        ),
        Scenario(
            "mcp-secret-env",
            "core",
            ["Q3", "Q10"],
            agents=ROOT_ISSUES,
            mcp=True,
            secret_env=True,
            prompt=GET_PROJ1,
            args=ISSUES_FLAGS,
        ),
        Scenario(
            "denied-tool",
            "core",
            ["Q1", "Q9"],
            agents=ROOT_ISSUES,
            mcp=True,
            prompt=GET_PROJ1,
            args=["--available-tools", "issues(get_issue)", "--deny-tool", "issues(get_issue)"],
        ),
        Scenario(
            "skills",
            "core",
            ["Q1", "Q8"],
            agents={
                "root": profile("root", "Root agent for the cam spike.", "You answer briefly.", root=True)
            },
            home_skills={
                "cam-home-echo": skill(
                    "cam-home-echo", "Use when asked for the home echo.", "Reply with exactly: HOME-SKILL-OK"
                )
            },
            dir_skills={
                "cam-dir-echo": skill(
                    "cam-dir-echo", "Use when asked for the dir echo.", "Reply with exactly: DIR-SKILL-OK"
                )
            },
            prompt=(
                "Use the cam-home-echo skill and then the cam-dir-echo skill, "
                "and print what each one tells you to print."
            ),
        ),
        Scenario(
            "error-model",
            "core",
            ["Q1", "Q9"],
            agents=ROOT_PLAIN,
            prompt="Reply with exactly: pong",
            args=["--model", "no-such-model-cam-spike"],
        ),
        Scenario(
            "interrupt",
            "core",
            ["Q9"],
            agents=ROOT_PLAIN,
            interrupt_after=8.0,
            prompt="Count from 1 to 500, one number per line, with no other text.",
        ),
        # ---- extra: answer the rest; run when the core results are in ----
        Scenario(
            "resume",
            "extra",
            ["Q12"],
            agents=ROOT_PLAIN,
            reuse_home_of="plain",
            reuse_session=True,
            prompt="What exact reply did I ask you for in my previous message? Answer in one line.",
        ),
        Scenario(
            "resume-fresh-home",
            "extra",
            ["Q12"],
            agents=ROOT_PLAIN,
            reuse_home_of=None,
            reuse_session=True,
            prompt="What exact reply did I ask you for in my previous message? Answer in one line.",
        ),
        # Approval only (no --available-tools), so the root can still delegate: does the
        # sub-agent's MCP call run on the run-level --allow-tool?
        Scenario(
            "subagent-mcp",
            "extra",
            ["Q5"],
            mcp=True,
            args=["--allow-tool", "issues(get_issue)"],
            agents=SUBAGENT_MCP_AGENTS,
            prompt="Find the title of issue PROJ-1.",
        ),
        # The plan writes one --available-tools list for the whole run. Does that hide the
        # delegation tool from the root unless it is listed too?
        Scenario(
            "subagent-available-tools",
            "extra",
            ["Q14"],
            mcp=True,
            args=ISSUES_FLAGS,
            agents=SUBAGENT_MCP_AGENTS,
            prompt="Find the title of issue PROJ-1.",
        ),
        Scenario(
            "nested-subagent",
            "extra",
            ["Q6"],
            agents={
                "root": profile(
                    "root",
                    "Root agent for the cam spike.",
                    "Always hand requests to the planner agent and report its answer.",
                    root=True,
                ),
                "planner": profile(
                    "planner",
                    "Plans work. Use it for any request.",
                    "Always hand the request to the triage agent and return its answer.",
                ),
                "triage": TRIAGE,
            },
            prompt="Please triage this: 'checkout total is wrong'.",
        ),
        Scenario(
            "profile-tool-pin",
            "extra",
            ["Q2"],
            mcp=True,
            args=[
                "--available-tools",
                "issues(get_issue)",
                "issues(search_issues)",
                "--allow-tool",
                "issues(get_issue)",
                "issues(search_issues)",
            ],
            agents={
                "root": profile(
                    "root",
                    "Root agent for the cam spike.",
                    "Answer briefly.",
                    tools=["issues/get_issue"],
                    root=True,
                )
            },
            prompt="Use the search_issues tool to search for 'checkout' and list the keys it returns. "
            "If you cannot use that tool, say exactly which tools you can use.",
        ),
        Scenario(
            "unapproved-shell",
            "extra",
            ["Q9"],
            agents={"root": profile("root", "Root agent.", "Answer briefly.", tools=["shell"], root=True)},
            args=["--available-tools", "bash", "shell"],
            prompt="Run the shell command `ls` and show its output.",
        ),
        Scenario(
            "empty-response",
            "extra",
            ["Q9"],
            agents=ROOT_PLAIN,
            prompt="Reply with an empty message: no characters at all, not even a space.",
        ),
        Scenario(
            "stream-on",
            "extra",
            ["Q1"],
            agents=ROOT_PLAIN,
            prompt="Reply with exactly: pong",
            args=["--stream", "on"],
        ),
        Scenario(
            "parallel-a",
            "extra",
            ["Q11"],
            agents=ROOT_PLAIN,
            prompt="Reply with exactly: pong A",
            parallel_group="pair",
        ),
        Scenario(
            "parallel-b",
            "extra",
            ["Q11"],
            agents=ROOT_PLAIN,
            prompt="Reply with exactly: pong B",
            parallel_group="pair",
        ),
    ]
    return s


# ---------------------------------------------------------------- run folder and command line


def build_folder(sc: Scenario, base: Path) -> dict[str, Path]:
    run = base / sc.name
    if run.exists():
        shutil.rmtree(run)
    home, work, out = run / "home", run / "work", run / "out"
    for p in (home / "agents", work, out, run / "userhome"):
        p.mkdir(parents=True, exist_ok=True)
    for stem, text in sc.agents.items():
        (home / "agents" / f"{stem}.agent.md").write_text(text)
    for name, text in sc.home_skills.items():
        (home / "skills" / name).mkdir(parents=True, exist_ok=True)
        (home / "skills" / name / "SKILL.md").write_text(text)
    for name, text in sc.dir_skills.items():
        d = work / ".github" / "skills" / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "SKILL.md").write_text(text)
    if sc.mcp:
        cfg = {
            "mcpServers": {
                "issues": {
                    "type": "local",
                    "command": sys.executable,
                    "args": [str(ISSUES_SERVER)],
                    # The server exits at once unless this expands to a "demo-…" value, so a
                    # failed or connected server answers Q3 by itself.
                    "env": {"ISSUES_API_TOKEN": "${CAM_SECRET_1}"},
                    "tools": ["*"],
                }
            }
        }
        (home / "mcp-config.json").write_text(json.dumps(cfg, indent=2))
    return {"run": run, "home": home, "work": work, "out": out, "userhome": run / "userhome"}


def child_env(paths: dict[str, Path], live: bool) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "LANG": "C.UTF-8",
        "HOME": str(paths["userhome"]),  # keeps the runner's real ~/.copilot out of every run
        "COPILOT_HOME": str(paths["home"]),
        "COPILOT_AUTO_UPDATE": "false",
        "NO_COLOR": "1",
        "CI": "true",
        "CAM_SECRET_1": SECRET_VALUE,
    }
    for k in ("HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    if live and os.environ.get("COPILOT_GITHUB_TOKEN"):
        env["COPILOT_GITHUB_TOKEN"] = os.environ["COPILOT_GITHUB_TOKEN"]
    return env


def build_argv(cli: str, sc: Scenario, paths: dict[str, Path], session_id: str, model: str) -> list[str]:
    if sc.raw_argv is not None:
        return [cli, *sc.raw_argv]
    out = paths["out"]
    argv = [
        cli,
        "-p",
        sc.prompt,
        "--output-format",
        "json",
        "--no-ask-user",
        "--no-custom-instructions",
        "--disable-builtin-mcps",
        "--no-auto-update",
        "--stream",
        "off",
        "--session-id",
        session_id,
        "--usage-output-file",
        str(out / "usage.json"),
        "--share",
        str(out / "transcript.md"),
        "--log-dir",
        str(out / "logs"),
        "--log-level",
        "info",
    ]
    if sc.dir_skills:
        argv += ["--add-dir", str(paths["work"])]
    if sc.agent:
        argv += ["--agent", sc.agent]
    if model and "--model" not in sc.args:
        argv += ["--model", model]
    if sc.secret_env:
        argv += ["--secret-env-vars", "CAM_SECRET_1"]
    argv += sc.args
    if "--stream" in sc.args:  # the scenario's own --stream wins
        i = argv.index("--stream")
        del argv[i : i + 2]
    return argv


# ---------------------------------------------------------------- running and recording


def start(
    sc: Scenario, cli: str, base: Path, model: str, live: bool, sessions: dict[str, tuple[str, dict]]
) -> dict[str, Any]:
    if sc.reuse_home_of and sc.reuse_home_of in sessions:
        # Run in the earlier scenario's COPILOT_HOME and work folder, with its session ID.
        session_id, earlier = sessions[sc.reuse_home_of]
        paths = {**earlier, "out": base / sc.name / "out"}
        if paths["out"].exists():
            shutil.rmtree(paths["out"])
        paths["out"].mkdir(parents=True)
    else:
        paths = build_folder(sc, base)
        session_id = sessions["plain"][0] if (sc.reuse_session and "plain" in sessions) else str(uuid.uuid4())
    argv = build_argv(cli, sc, paths, session_id, model)
    env = child_env(paths, live)
    stdout = open(paths["out"] / "stdout.raw", "wb")
    stderr = open(paths["out"] / "stderr.raw", "wb")
    t0 = time.monotonic()
    proc = subprocess.Popen(
        argv, cwd=paths["work"], env=env, stdout=stdout, stderr=stderr, start_new_session=True
    )
    return {
        "sc": sc,
        "proc": proc,
        "t0": t0,
        "paths": paths,
        "argv": argv,
        "env": env,
        "session_id": session_id,
        "files": (stdout, stderr),
    }


def finish(h: dict[str, Any], timeout: float) -> dict[str, Any]:
    sc, proc = h["sc"], h["proc"]
    interrupted = timed_out = False
    try:
        if sc.interrupt_after:
            try:
                proc.wait(timeout=sc.interrupt_after)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGINT)  # like Ctrl-C: the whole process group
                interrupted = True
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
    wall_ms = int((time.monotonic() - h["t0"]) * 1000)
    for f in h["files"]:
        f.close()
    return {
        **h,
        "exit_code": proc.returncode,
        "wall_ms": wall_ms,
        "interrupted": interrupted,
        "timed_out": timed_out,
    }


def redactor(base: Path) -> tuple[list[str], Any]:
    secrets = [v for v in (os.environ.get("COPILOT_GITHUB_TOKEN"), SECRET_VALUE) if v]
    pairs = [(s, "<REDACTED>") for s in secrets]
    pairs += [(str(base), "<RUN>"), (sys.executable, "<PYTHON>"), (str(REPO), "<REPO>")]
    home = os.environ.get("HOME", "").rstrip("/")
    # Only a real path prefix ("/root/x", a bare "/root"), never a word inside a path ("agents/root.agent.md").
    home_re = re.compile(r"(?<![\w./-])" + re.escape(home) + r"(?![\w.-])") if len(home) > 1 else None

    def redact(text: str) -> str:
        for old, new in pairs:
            text = text.replace(old, new)
        if home_re:
            text = home_re.sub("<HOME>", text)
        return text

    return secrets, redact


def parse_jsonl(text: str) -> tuple[list[dict[str, Any]], list[str]]:
    rows, bad = [], []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
            rows.append(obj if isinstance(obj, dict) else {"_value": obj})
        except json.JSONDecodeError:
            bad.append(line[:200])
    return rows, bad


def shape(rows: list[dict[str, Any]]) -> dict[str, Any]:
    types = Counter(str(r.get("type", "<no type>")) for r in rows)
    keys: dict[str, set[str]] = {}
    for r in rows:
        t = str(r.get("type", "<no type>"))
        ks = keys.setdefault(t, set())
        for k, v in r.items():
            ks.add(k)
            if isinstance(v, dict):
                ks.update(f"{k}.{kk}" for kk in v)
    return {"event_types": dict(types), "keys_by_type": {t: sorted(k) for t, k in keys.items()}}


def offline_listing(cli: str, h: dict[str, Any], argv: list[str]) -> str:
    try:
        r = subprocess.run(
            [cli, *argv],
            cwd=h["paths"]["work"],
            env={**h["env"], "COPILOT_GITHUB_TOKEN": ""},
            capture_output=True,
            text=True,
            timeout=60,
        )
        return (r.stdout + r.stderr).strip()
    except Exception as exc:
        return f"<failed: {exc}>"


def record(r: dict[str, Any], cli: str, fixtures: Path, base: Path, cli_version: str) -> dict[str, Any]:
    sc, paths, out = r["sc"], r["paths"], r["paths"]["out"]
    _secrets, redact = redactor(base)
    dest = fixtures / sc.name
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)

    raw = {
        "events.jsonl": (out / "stdout.raw").read_text(errors="replace"),
        "stderr.txt": (out / "stderr.raw").read_text(errors="replace"),
    }
    for name in ("usage.json", "transcript.md"):
        if (out / name).exists():
            raw[name] = (out / name).read_text(errors="replace")
    state = paths["home"] / "session-state" / r["session_id"] / "events.jsonl"
    if state.exists():
        raw["session-events.jsonl"] = state.read_text(errors="replace")
    logs = sorted((out / "logs").glob("*")) if (out / "logs").exists() else []
    raw_logs = "\n".join(p.read_text(errors="replace") for p in logs if p.is_file())

    # Where did a secret value appear before redaction? (Q10: what does --secret-env-vars mask?)
    leaks = {}
    for label, value in (
        ("copilot_token", os.environ.get("COPILOT_GITHUB_TOKEN")),
        ("cam_secret_1", SECRET_VALUE),
    ):
        if value:
            hits = [n for n, t in {**raw, "logs": raw_logs}.items() if value in t]
            if hits:
                leaks[label] = hits

    for name, text in raw.items():
        (dest / name).write_text(redact(text))

    rows, bad = parse_jsonl(raw["events.jsonl"]) if sc.raw_argv is None else ([], [])
    state_rows, _ = parse_jsonl(raw.get("session-events.jsonl", ""))
    usage = None
    if "usage.json" in raw:
        try:
            usage = json.loads(raw["usage.json"])
        except json.JSONDecodeError:
            usage = "<not JSON>"
    result_rows = [x for x in rows if x.get("type") == "result"]
    first_ts = rows[0].get("timestamp") if rows else None

    meta = {
        "scenario": sc.name,
        "tier": sc.tier,
        "questions": sc.questions,
        "cli_version": cli_version,
        "argv": [redact(a) for a in r["argv"][1:]],
        "env_names": sorted(r["env"]),
        "cwd": "<RUN>/" + sc.name + "/work",
        "exit_code": r["exit_code"],
        "interrupted": r["interrupted"],
        "timed_out": r["timed_out"],
        "wall_ms": r["wall_ms"],
        "first_event_timestamp": first_ts,
        "stdout_lines": len(rows),
        "stdout_non_json_lines": bad[:20],
        "result_line": result_rows[-1] if result_rows else None,
        "usage_file": usage,
        "session_state_events": len(state_rows),
        "session_state_types": shape(state_rows)["event_types"] if state_rows else {},
        "secret_seen_before_redaction_in": leaks,
        "home_files_after_run": sorted(
            str(p.relative_to(paths["home"])) for p in paths["home"].rglob("*") if p.is_file()
        )[:200],
        **shape(rows),
    }
    if sc.raw_argv is None:
        meta["skill_list"] = redact(offline_listing(cli, r, ["skill", "list", "--json"]))[:4000]
        meta["mcp_list"] = redact(offline_listing(cli, r, ["mcp", "list"]))[:2000]
    meta = json.loads(redact(json.dumps(meta)))
    (dest / "meta.json").write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n")
    return meta


# ---------------------------------------------------------------- report


def summary(metas: list[dict[str, Any]], cli_version: str, model: str) -> str:
    out = [f"## Copilot CLI spike: {cli_version}", "", f"Model flag: `{model or '(CLI default)'}`", ""]
    out += [
        "| Scenario | Tier | Exit | Wall (s) | Lines | Event types | Premium req. |",
        "|---|---|---|---|---|---|---|",
    ]
    for m in metas:
        prem = (m.get("result_line") or {}).get("usage", {}).get("premiumRequests", "")
        types = ", ".join(f"{t} x{n}" for t, n in sorted(m["event_types"].items())) or "-"
        flag = " (SIGINT)" if m["interrupted"] else (" (timeout)" if m["timed_out"] else "")
        out.append(
            f"| {m['scenario']} | {m['tier']} | {m['exit_code']}{flag} | {m['wall_ms'] / 1000:.1f} | "
            f"{m['stdout_lines']} | {types} | {prem} |"
        )
    seen: dict[str, list[str]] = {}
    for m in metas:
        for t, ks in m["keys_by_type"].items():
            seen[t] = sorted(set(seen.get(t, [])) | set(ks))
    out += ["", "### Event types seen on stdout (Q1)", ""]
    out += [f"- `{t}`: {', '.join('`' + k + '`' for k in ks)}" for t, ks in sorted(seen.items())] or [
        "- none"
    ]
    leaks = [
        (m["scenario"], m["secret_seen_before_redaction_in"])
        for m in metas
        if m["secret_seen_before_redaction_in"]
    ]
    out += ["", "### Secret values seen before redaction (Q10)", ""]
    out += [f"- {s}: {json.dumps(where)}" for s, where in leaks] or [
        "- none: no secret value reached any output"
    ]
    out += ["", "### Which scenario answers which question", ""]
    for q, text in QUESTIONS.items():
        names = [m["scenario"] for m in metas if q in m["questions"]]
        out.append(f"- **{q}** {text}: {', '.join(names) if names else 'not run'}")
    out += ["", "Fixtures, stderr, usage files and transcripts are in the `cli-spike` artifact.", ""]
    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, default=Path("spike-out"))
    ap.add_argument("--scenarios", default="offline", help="offline | core | all | comma-separated names")
    ap.add_argument("--cli", default=shutil.which("copilot") or "copilot")
    ap.add_argument("--model", default="")
    ap.add_argument("--timeout", type=float, default=240)
    args = ap.parse_args()

    allsc = scenarios()
    tiers = {"offline": {"offline"}, "core": {"offline", "core"}, "all": {"offline", "core", "extra"}}
    if args.scenarios in tiers:
        picked = [s for s in allsc if s.tier in tiers[args.scenarios]]
    else:
        names = {n.strip() for n in args.scenarios.split(",") if n.strip()}
        unknown = names - {s.name for s in allsc}
        if unknown:
            ap.error(f"unknown scenarios: {', '.join(sorted(unknown))}")
        picked = [s for s in allsc if s.name in names]
    live_needed = any(s.tier != "offline" for s in picked)
    if live_needed and not os.environ.get("COPILOT_GITHUB_TOKEN"):
        print(
            "COPILOT_GITHUB_TOKEN is not set: live scenarios will record the no-auth error.", file=sys.stderr
        )

    out = args.out.resolve()
    base, fixtures = out / "runs", out / "fixtures"
    base.mkdir(parents=True, exist_ok=True)
    fixtures.mkdir(parents=True, exist_ok=True)
    version_out = subprocess.run([args.cli, "--version"], capture_output=True, text=True).stdout.strip()
    cli_version = version_out.splitlines()[0] if version_out else "unknown"

    sessions: dict[str, tuple[str, dict]] = {}
    metas: list[dict[str, Any]] = []
    i = 0
    while i < len(picked):
        group = [picked[i]]
        if picked[i].parallel_group:  # start the whole group at once
            while (
                i + len(group) < len(picked)
                and picked[i + len(group)].parallel_group == picked[i].parallel_group
            ):
                group.append(picked[i + len(group)])
        handles = [start(sc, args.cli, base, args.model, sc.tier != "offline", sessions) for sc in group]
        for h in handles:
            r = finish(h, args.timeout)
            sessions[r["sc"].name] = (r["session_id"], r["paths"])
            m = record(r, args.cli, fixtures, base, cli_version)
            metas.append(m)
            print(
                f"{m['scenario']:<20} exit={m['exit_code']} wall={m['wall_ms']}ms "
                f"lines={m['stdout_lines']} types={m['event_types']}"
            )
        i += len(group)

    report = summary(metas, cli_version, args.model)
    (out / "summary.md").write_text(report)
    (out / "questions.json").write_text(json.dumps(QUESTIONS, indent=2) + "\n")
    # Belt and braces: nothing under fixtures/ may hold a secret value.
    for value in (os.environ.get("COPILOT_GITHUB_TOKEN"), SECRET_VALUE):
        if value and any(value in p.read_text(errors="replace") for p in fixtures.rglob("*") if p.is_file()):
            print("A secret value is still present under fixtures/: not safe to upload.", file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
