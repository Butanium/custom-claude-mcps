#!/usr/bin/env python3
"""team-inbox against a real team: a Claude Code lead, a pane teammate, and (when the
binary carries the nested-teammates cli patch) a teammate spawned by that teammate.

Runs each `--binary` in a throwaway config dir against a mock Messages API, so no
tokens are spent. The script:
  lead  -> Agent(name=alice)
  alice -> Agent(name=bob); then SendMessage(team-lead, LT-ALICE-UP)
  bob   -> SendMessage(alice, LT-BOB-UP)   (only when alice's spawn of bob succeeds)
While the team is live, it points team-inbox at the sandbox and checks that
find_member_transcript returns each member's own transcript, teammate_status finds
it, and fetch_unread sees the spawn prompt as delivered. 2.1.332+ team configs
store no spawn prompt, so this is the check that the lookup does not depend on one.

Needs tmux and the cli-patches test harness (`--harness`, default
~/.claude/scripts/cli-patches/tests).

Run: cd mcp/team-inbox && uv run python tests/test_live_team.py --binary <claude binary> [--binary ...] [--in-process]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import inbox_state  # noqa: E402
import member_status  # noqa: E402
import server  # noqa: E402

LEAD_MARK, ALICE_TASK, BOB_TASK = "LT-LEAD-GO", "LT-ALICE-TASK", "LT-BOB-TASK"
ALICE_UP, BOB_UP = "LT-ALICE-UP", "LT-BOB-UP"
NESTED_REFUSED = "Teammates cannot spawn other teammates"
API_KEY = "sk-ant-mock-team-inbox-live"


def script(walk_strings):
    ids = iter(range(10**6))

    def text(content) -> str:
        return "\n".join(walk_strings(content))

    def role(body: dict) -> str:
        first = next((text(m.get("content")) for m in body.get("messages") or [] if m.get("role") == "user"), "")
        for mark, r in ((LEAD_MARK, "lead"), (BOB_TASK, "bob"), (ALICE_TASK, "alice")):
            if mark in first:
                return r
        return "other"

    def call(tool: str, **inp) -> list[dict]:
        return [{"type": "tool_use", "id": f"toolu_lt_{next(ids)}", "name": tool, "input": inp}]

    def last_tool(body: dict) -> str | None:
        ms = body.get("messages") or []
        if len(ms) < 2 or not isinstance(ms[-1].get("content"), list):
            return None
        if not any(isinstance(b, dict) and b.get("type") == "tool_result" for b in ms[-1]["content"]):
            return None
        prev = ms[-2].get("content")
        uses = [b for b in prev if isinstance(b, dict) and b.get("type") == "tool_use"] if isinstance(prev, list) else []
        return uses[-1]["name"] if uses else None

    def reply(body: dict) -> list[dict]:
        r, tool = role(body), last_tool(body)
        answered = any(m.get("role") == "assistant" for m in body.get("messages") or [])
        ok = [{"type": "text", "text": "ok"}]
        if r == "lead" and not answered:
            return call("Agent", name="alice", description="alice probe", prompt=f"{ALICE_TASK}: follow the mock script.")
        if r == "alice" and not answered:
            return call("Agent", name="bob", description="bob probe", prompt=f"{BOB_TASK}: follow the mock script.")
        if r == "alice" and tool == "Agent":
            return call("SendMessage", to="team-lead", message=ALICE_UP, summary="alice up")
        if r == "bob" and not answered:
            return call("SendMessage", to="alice", message=BOB_UP, summary="bob up")
        return ok

    return reply, role


def owner_transcripts(projects: Path, in_process: bool) -> dict[str, list[Path]]:
    """Agent name -> its transcripts, read independently of team-inbox: for pane teammates the
    JSONLs whose rows carry the name, for in-process ones the subagent metas naming it."""
    out: dict[str, list[Path]] = {}
    if in_process:
        for meta in projects.rglob("subagents/agent-*.meta.json"):
            name = json.loads(meta.read_text()).get("name")
            if name:
                out.setdefault(name, []).append(meta.with_name(meta.name.removesuffix(".meta.json") + ".jsonl"))
        return out
    for p in projects.rglob("*.jsonl"):
        names = set()
        for line in p.read_text(errors="replace").splitlines():
            try:
                n = json.loads(line).get("agentName")
            except ValueError:
                continue
            if n:
                names.add(n)
        for n in names:
            out.setdefault(n, []).append(p)
    return out


def run(binary: Path, h, in_process: bool = False) -> tuple[bool, list[str]]:
    reply, role = script(h.walk_strings)
    lines: list[str] = []
    ok = True

    def check(name: str, cond: bool, detail: str = "") -> None:
        nonlocal ok
        ok &= bool(cond)
        lines.append(f"  {'PASS' if cond else 'FAIL'} {name}" + (f" ({detail})" if detail and not cond else ""))

    settings = {"teammateMode": "in-process"} if in_process else {}
    with h.MockMessagesAPI(reply) as mock, h.Sandbox(binary, "team-inbox-live", settings=settings,
                                                     credentials=False) as sb:
        g = json.loads((sb.config / ".claude.json").read_text())
        g["customApiKeyResponses"] = {"approved": [API_KEY[-20:]], "rejected": []}
        (sb.config / ".claude.json").write_text(json.dumps(g))
        sb.start_interactive(["--model", "claude-sonnet-4-5", "--dangerously-skip-permissions"],
                             env={"ANTHROPIC_BASE_URL": mock.url, "ANTHROPIC_API_KEY": API_KEY})
        try:
            sb.send(f"{LEAD_MARK}: run the probe.")
        except RuntimeError:
            pass  # the mock answers instantly; the turn can end before send() sees it working

        def requests(r: str) -> list[str]:
            return ["\n".join(h.walk_strings(b["body"].get("messages"))) for b in list(mock.bodies)
                    if b["path"].split("?")[0].endswith("/v1/messages") and role(b["body"]) == r]

        if not h.wait_for(lambda: any(ALICE_UP in t for t in requests("lead")), timeout=120, step=0.5):
            return False, ["  FAIL alice never reported to the lead"]
        nested = not any(NESTED_REFUSED in t for t in requests("alice"))
        if nested and not h.wait_for(lambda: any(BOB_UP in t for t in requests("alice")), timeout=60, step=0.5):
            check("bob reported to alice", False)
        time.sleep(3)  # let the last rows reach the transcripts

        teams = list((sb.config / "teams").glob("*/config.json"))
        if len(teams) != 1:
            return False, [f"  FAIL expected one live team, found {len(teams)}"]
        team = teams[0].parent.name
        cfg = json.loads(teams[0].read_text())
        members = {m["name"]: m for m in cfg["members"]}
        lines.append(f"  team config: prompt stored = {any('prompt' in m for m in cfg['members'])}, "
                     f"nested spawn = {nested}, backends = {sorted({str(m.get('backendType')) for m in cfg['members']})}")
        inbox_state.TEAMS_ROOT, inbox_state.PROJECTS_ROOT = sb.config / "teams", sb.config / "projects"
        truth = owner_transcripts(sb.config / "projects", in_process)
        report = member_status.member_status_report(team)
        blocks = {b.splitlines()[0].split(" ")[0]: b for b in report.split("\n\n")}
        for name in ["alice"] + (["bob"] if nested else []):
            want = truth.get(name, [])
            got = inbox_state.find_member_transcript(team, name)
            check(f"{name}: transcript found", len(want) == 1 and got == want[0], f"got {got}, want {want}")
            check(f"{name}: teammate_status has its transcript",
                  name in members and "transcript not found" not in blocks.get(name, "transcript not found"),
                  blocks.get(name, "no block"))
            check(f"{name}: fetch_unread sees the spawn prompt delivered",
                  server.fetch_unread(team, name) == "No undelivered messages.", server.fetch_unread(team, name))
        if nested:
            check("bob: teammate_status names the spawner", "spawned by alice" in blocks.get("bob", ""))
        check("team-lead: fetch_unread sees alice's message delivered",
              server.fetch_unread(team, "team-lead") == "No undelivered messages.",
              server.fetch_unread(team, "team-lead"))
    return ok, lines


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("--binary", action="append", required=True, type=Path)
    ap.add_argument("--in-process", action="store_true", help="also run each binary with in-process teammates")
    ap.add_argument("--harness", type=Path, default=Path.home() / ".claude" / "scripts" / "cli-patches" / "tests")
    a = ap.parse_args()
    if not (a.harness / "_harness.py").is_file():
        print(f"SKIP: no cli-patches test harness at {a.harness}")
        return 0
    sys.path.insert(0, str(a.harness))
    import _harness as h

    fails = 0
    for b in a.binary:
        for in_process in (False, True) if a.in_process else (False,):
            ok, lines = run(b.expanduser(), h, in_process)
            print(f"{'PASS' if ok else 'FAIL'} {b}{' (in-process teammates)' if in_process else ''}")
            print("\n".join(lines))
            fails += not ok
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
