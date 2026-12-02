#!/usr/bin/env python3
"""find_member_transcript locates a forked teammate, including a fork of a teammate.

A fork's transcript opens with its spawner's inherited history. When the spawner
is a teammate (nested-teammates cli patch), those inherited rows carry the
spawner's team and agent name, so the fork must not be taken for the spawner's
transcript, and the fork is found by its own rows or through the launcher sidecar
(`teams/<team>/fork-teammates/<name>.json`). A sidecar left by an earlier member of
the same name (transcript last written before the current member joined) is ignored.

Run: cd mcp/team-inbox && uv run python tests/test_fork_teammate_transcript.py
"""
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

TEAM = "forktest-tmp"
WORK = Path(tempfile.mkdtemp(prefix="forktest-"))
CONFIG = Path(tempfile.mkdtemp(prefix="forktest-config-"))

sys.path.insert(0, str(Path(__file__).parent.parent))
import inbox_state  # noqa: E402
from inbox_state import _encode_cwd, find_member_transcript  # noqa: E402

inbox_state.TEAMS_ROOT = CONFIG / "teams"
inbox_state.PROJECTS_ROOT = CONFIG / "projects"
TEAM_DIR = inbox_state.TEAMS_ROOT / TEAM
PROJECT = inbox_state.PROJECTS_ROOT / _encode_cwd(str(WORK))
INHERITED = 120


def row(name: str | None, text: str) -> str:
    r = {"type": "user", "message": {"role": "user", "content": text}}
    if name:
        r |= {"teamName": TEAM, "agentName": name}
    return json.dumps(r) + "\n"


PROJECT.mkdir(parents=True)
alice = PROJECT / "alice-session.jsonl"
alice.write_text("".join(row("alice", f"alice turn {i}") for i in range(INHERITED)))
fork = PROJECT / "fork-session.jsonl"
inherited = "".join(row("alice", f"alice turn {i}") for i in range(INHERITED))
synthetic = row("forky", "<fork-teammate>You are `forky`...</fork-teammate>")
own = row("forky", '<teammate-message teammate_id="alice">\nsummarize the canary\n</teammate-message>')
now = time.time()


def setup(fork_text: str, forky_joined: float, sidecar: bool = True) -> None:
    fork.write_text(fork_text)
    os.utime(alice, (now - 5, now - 5))
    os.utime(fork, (now, now))
    shutil.rmtree(TEAM_DIR, ignore_errors=True)
    (TEAM_DIR / "fork-teammates").mkdir(parents=True)
    (TEAM_DIR / "config.json").write_text(json.dumps({
        "name": TEAM,
        "members": [
            {"name": "team-lead", "agentType": "team-lead", "cwd": str(WORK), "joinedAt": int((now - 60) * 1000)},
            {"name": "alice", "cwd": str(WORK), "tmuxPaneId": "%998", "joinedAt": int((now - 50) * 1000)},
            {"name": "forky", "cwd": str(WORK), "tmuxPaneId": "%999", "spawnedBy": "alice",
             "joinedAt": int(forky_joined * 1000)},
        ],
    }))
    if sidecar:
        (TEAM_DIR / "fork-teammates" / "forky.json").write_text(json.dumps({
            "sessionId": "fork-session", "transcript": str(fork), "forkLine": INHERITED + 1,
        }))


checks = []
try:
    setup(inherited + synthetic + own, now - 2)
    checks.append(("fork found by its own rows", find_member_transcript(TEAM, "forky") == fork))
    checks.append(("spawner not confused with its fork", find_member_transcript(TEAM, "alice") == alice))
    setup(inherited, now - 2)
    checks.append(("fork with no rows of its own yet is not the spawner's",
                   find_member_transcript(TEAM, "alice") == alice))
    setup(inherited + synthetic + own, now - 2, sidecar=False)
    checks.append(("fork found without its sidecar", find_member_transcript(TEAM, "forky") == fork))
    setup(inherited + synthetic + own, now + 60)
    checks.append(("transcript older than the member's join is ignored", find_member_transcript(TEAM, "forky") is None))
finally:
    shutil.rmtree(WORK, ignore_errors=True)
    shutil.rmtree(CONFIG, ignore_errors=True)

fails = 0
for name, ok in checks:
    print(("PASS " if ok else "FAIL ") + name)
    fails += not ok
sys.exit(1 if fails else 0)
