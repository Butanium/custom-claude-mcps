#!/usr/bin/env python3
"""A teammate spawned by another teammate (`spawnedBy`, nested-teammates cli patch).

Its transcript is found by the team and agent name its rows carry, even though
its spawn prompt came from the spawner and 2.1.332+ configs store no prompt; a
same-named agent of another team and an earlier same-named member are skipped.
Its `--parent-session-id` is the spawner's session, so it must not count as one
of the lead's session ids; and the status row names the spawner.

Run: cd mcp/team-inbox && uv run python tests/test_nested_teammate.py
"""
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

TEAM = "nestedtest-tmp"
WORK = Path(tempfile.mkdtemp(prefix="nestedtest-"))
CONFIG = Path(tempfile.mkdtemp(prefix="nestedtest-config-"))

sys.path.insert(0, str(Path(__file__).parent.parent))
import inbox_state  # noqa: E402
from inbox_state import _encode_cwd, find_member_transcript  # noqa: E402
from member_status import _lead_session_ids, member_status_report  # noqa: E402

inbox_state.TEAMS_ROOT = CONFIG / "teams"
inbox_state.PROJECTS_ROOT = CONFIG / "projects"
TEAM_DIR = inbox_state.TEAMS_ROOT / TEAM
LEAD_SID, ALICE_SID = "00000000-0000-0000-0000-00000000aaaa", "00000000-0000-0000-0000-00000000bbbb"


def message(team: str, name: str, sender: str, text: str) -> str:
    return json.dumps({"type": "user", "teamName": team, "agentName": name, "message": {"role": "user", "content":
        f'<teammate-message teammate_id="{sender}">\n{text}\n</teammate-message>'}}) + "\n"


now = time.time()
project = inbox_state.PROJECTS_ROOT / _encode_cwd(str(WORK))
project.mkdir(parents=True)
(project / "bob.jsonl").write_text(message(TEAM, "bob", "alice", "count the files"))
(project / "other-team.jsonl").write_text(message("another-team", "bob", "team-lead", "count the files"))
old = project / "earlier-bob.jsonl"
old.write_text(message(TEAM, "bob", "alice", "an earlier task"))
os.utime(old, (now - 3600, now - 3600))
os.utime(project / "bob.jsonl", (now - 5, now - 5))

(TEAM_DIR / "inboxes").mkdir(parents=True)
config = {
    "name": TEAM, "leadSessionId": LEAD_SID,
    "members": [
        {"name": "team-lead", "agentType": "team-lead", "cwd": str(WORK), "model": "opus"},
        {"name": "alice", "model": "opus", "cwd": str(WORK), "tmuxPaneId": "%998"},
        {"name": "bob", "model": "opus", "cwd": str(WORK), "tmuxPaneId": "%999", "spawnedBy": "alice",
         "joinedAt": int((now - 10) * 1000)},
    ],
}
(TEAM_DIR / "config.json").write_text(json.dumps(config))
try:
    found = find_member_transcript(TEAM, "bob")
    sids = _lead_session_ids(config, {"alice": {"parent_session_id": LEAD_SID},
                                      "bob": {"parent_session_id": ALICE_SID}})
    report = member_status_report(TEAM, member="bob")
finally:
    shutil.rmtree(WORK, ignore_errors=True)
    shutil.rmtree(CONFIG, ignore_errors=True)

checks = [
    ("transcript matched on team and name, skipping another team's bob and an earlier bob",
     found == project / "bob.jsonl"),
    ("spawner's session id is not a lead session id", sids == [LEAD_SID]),
    ("status row names the spawner", "spawned by alice" in report.splitlines()[0]),
]
fails = 0
for name, ok in checks:
    print(("PASS " if ok else "FAIL ") + name)
    fails += not ok
sys.exit(1 if fails else 0)
