#!/usr/bin/env python3
"""A teammate spawned by another teammate (`spawnedBy`, nested-teammates cli patch).

Its spawn prompt arrives from the spawner, not team-lead, so its transcript is
matched on that sender; its `--parent-session-id` is the spawner's session, so
it must not count as one of the lead's session ids; and the status row names
the spawner.

Run: cd mcp/team-inbox && uv run python tests/test_nested_teammate.py
"""
import json
import shutil
import sys
import tempfile
from pathlib import Path

HOME = Path.home()
TEAM = "nestedtest-tmp"
TEAM_DIR = HOME / ".claude" / "teams" / TEAM
WORK = Path(tempfile.mkdtemp(prefix="nestedtest-"))
PROJECTS = Path(tempfile.mkdtemp(prefix="nestedtest-projects-"))

sys.path.insert(0, str(Path(__file__).parent.parent))
import inbox_state  # noqa: E402
from inbox_state import _encode_cwd, find_member_transcript  # noqa: E402
from member_status import _lead_session_ids, member_status_report  # noqa: E402

inbox_state.PROJECTS_ROOT = PROJECTS
LEAD_SID, ALICE_SID = "00000000-0000-0000-0000-00000000aaaa", "00000000-0000-0000-0000-00000000bbbb"


def message(sender: str, text: str) -> str:
    return json.dumps({"type": "user", "message": {"role": "user", "content":
        f'<teammate-message teammate_id="{sender}">\n{text}\n</teammate-message>'}}) + "\n"


project = PROJECTS / _encode_cwd(str(WORK))
project.mkdir(parents=True)
(project / "bob.jsonl").write_text(message("alice", "count the files"))
(project / "decoy.jsonl").write_text(message("team-lead", "count the files"))

shutil.rmtree(TEAM_DIR, ignore_errors=True)
(TEAM_DIR / "inboxes").mkdir(parents=True)
config = {
    "name": TEAM, "leadSessionId": LEAD_SID,
    "members": [
        {"name": "team-lead", "agentType": "team-lead", "cwd": str(WORK), "model": "opus"},
        {"name": "alice", "model": "opus", "cwd": str(WORK), "prompt": "lead alice", "tmuxPaneId": "%998"},
        {"name": "bob", "model": "opus", "cwd": str(WORK), "prompt": "count the files",
         "tmuxPaneId": "%999", "spawnedBy": "alice"},
    ],
}
(TEAM_DIR / "config.json").write_text(json.dumps(config))
try:
    found = find_member_transcript(TEAM, "bob")
    sids = _lead_session_ids(config, {"alice": {"parent_session_id": LEAD_SID},
                                      "bob": {"parent_session_id": ALICE_SID}})
    report = member_status_report(TEAM, member="bob")
finally:
    shutil.rmtree(TEAM_DIR, ignore_errors=True)
    shutil.rmtree(WORK, ignore_errors=True)
    shutil.rmtree(PROJECTS, ignore_errors=True)

checks = [
    ("transcript matched on the spawner's message, not a team-lead decoy", found == project / "bob.jsonl"),
    ("spawner's session id is not a lead session id", sids == [LEAD_SID]),
    ("status row names the spawner", "spawned by alice" in report.splitlines()[0]),
]
fails = 0
for name, ok in checks:
    print(("PASS " if ok else "FAIL ") + name)
    fails += not ok
sys.exit(1 if fails else 0)
