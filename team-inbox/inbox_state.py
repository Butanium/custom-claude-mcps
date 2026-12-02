"""Shared logic for resolving inbox delivery state from the recipient's transcript.

Used by both the team-inbox MCP server (`fetch_unread`) and the
`pending_message_guard` PreToolUse hook on `SendMessage`. Stdlib only.

The recipient's JSONL transcript is the source of truth for "what has the
agent actually seen" — far more reliable than the inbox file's `read` flag,
which the harness flips at queue-for-delivery time rather than at actual
delivery time.
"""
from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from pathlib import Path

TEAMS_ROOT = Path.home() / ".claude" / "teams"
PROJECTS_ROOT = Path.home() / ".claude" / "projects"

TEAMMATE_MSG_PATTERN = re.compile(
    r'<teammate-message[^>]*teammate_id="([^"]+)"[^>]*>\n?(.*?)\n?</teammate-message>',
    re.DOTALL,
)


def find_team_config(team_name: str) -> dict | None:
    """Read a team's config.json, or None if missing/unreadable."""
    p = TEAMS_ROOT / team_name / "config.json"
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text())
    except json.JSONDecodeError:
        return None


def find_team_by_lead_session(session_id: str) -> tuple[str | None, dict | None]:
    """Find the team where this session is the lead.

    Returns (team_name, config) on match, (None, None) otherwise.
    """
    if not TEAMS_ROOT.exists():
        return None, None
    for team_dir in TEAMS_ROOT.iterdir():
        if not team_dir.is_dir():
            continue
        cfg_path = team_dir / "config.json"
        if not cfg_path.exists():
            continue
        try:
            cfg = json.loads(cfg_path.read_text())
        except json.JSONDecodeError:
            continue
        if cfg.get("leadSessionId") == session_id:
            return team_dir.name, cfg
    return None, None


def find_transcript(session_id: str) -> Path | None:
    """Locate a session's JSONL transcript by globbing ~/.claude/projects/."""
    for p in PROJECTS_ROOT.rglob(f"{session_id}.jsonl"):
        return p
    return None


def _encode_cwd(cwd: str) -> str:
    """Encode an absolute cwd to the form used as a project dir name.

    Mirrors Claude Code: every non-alphanumeric UTF-16 code unit becomes `-`
    (`/home/user/.claude` -> `-home-user--claude`), and a result over 200
    chars is cut to 200 plus `-<base36 of |Java-style 32-bit hash of cwd|>`.
    """
    units = cwd.encode("utf-16-le")
    codes = [int.from_bytes(units[i:i + 2], "little") for i in range(0, len(units), 2)]
    slug = "".join(chr(c) if chr(c).isascii() and chr(c).isalnum() else "-" for c in codes)
    if len(slug) <= 200:
        return slug
    h = 0
    for c in codes:
        h = ((h << 5) - h + c) & 0xFFFFFFFF
    h = abs(h - (1 << 32) if h >= 1 << 31 else h)
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    b36 = ""
    while True:
        h, r = divmod(h, 36)
        b36 = digits[r] + b36
        if h == 0:
            break
    return f"{slug[:200]}-{b36}"


JOIN_SLACK_S = 10  # a member's transcript is written after its config entry; allow small clock/order slack
TAIL_BYTES = 1 << 20
HEAD_LINES = 50


def _row_owner(entry: dict) -> tuple[str, str] | None:
    team, name = entry.get("teamName"), entry.get("agentName")
    return (team, name) if isinstance(team, str) and team and isinstance(name, str) and name else None


def transcript_owner(path: Path) -> tuple[str, str] | None:
    """(teamName, agentName) of the teammate that last wrote to this transcript.

    Every row a teammate process writes carries its team and agent name; the
    lead's rows carry neither. The last such row names the owner: a fork's
    inherited history names its spawner, a resurrected transcript names the pane
    that resumed it. Reads the last MiB, or the first rows when no row there
    carries a name (a single huge row at the tail)."""
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            f.seek(max(0, size - TAIL_BYTES))
            chunk = f.read()
            lines = chunk.split(b"\n")
            if size > TAIL_BYTES:
                lines = lines[1:]  # partial first line
            for line in reversed(lines):
                if b'"agentName"' not in line:
                    continue
                try:
                    owner = _row_owner(json.loads(line))
                except json.JSONDecodeError:
                    continue
                if owner:
                    return owner
            if size <= TAIL_BYTES:
                return None
            f.seek(0)
            for i, line in enumerate(f):
                if i >= HEAD_LINES:
                    break
                try:
                    owner = _row_owner(json.loads(line))
                except json.JSONDecodeError:
                    continue
                if owner:
                    return owner
    except OSError:
        return None
    return None


def _fork_sidecars(team_name: str) -> dict[str, Path]:
    """Member name -> transcript, from the sidecars the fork-teammate launcher
    writes (`teams/<team>/fork-teammates/<name>.json`). A fork may land in a
    project dir other than its member cwd, so its path is taken from there."""
    out: dict[str, Path] = {}
    for sidecar in (TEAMS_ROOT / team_name / "fork-teammates").glob("*.json"):
        try:
            out[sidecar.stem] = Path(json.loads(sidecar.read_text())["transcript"])
        except (OSError, json.JSONDecodeError, KeyError, TypeError):
            continue
    return out


def find_member_transcript(team_name: str, member_name: str) -> Path | None:
    """Locate a non-lead member's JSONL transcript.

    Candidates are the JSONLs in the project dirs of the member's cwd and the
    lead's cwd, plus the member's fork sidecar, written to since the member
    joined (`joinedAt`, so an earlier member of the same name is skipped). A
    candidate is the member's when its last named row (`transcript_owner`) is
    this team and name; the most recently written one wins. This needs nothing
    from the member entry but cwd and joinedAt: 2.1.332+ no longer stores the
    spawn prompt that older versions of this lookup matched on.

    In-process teammates write under the lead's session dir instead (see
    `_in_process_teammate_transcript`).
    """
    config = find_team_config(team_name)
    if config is None:
        return None
    members = config.get("members", [])
    member = next((m for m in members if m.get("name") == member_name), None)
    if member is None or not member.get("cwd"):
        return None
    joined = member.get("joinedAt")
    since = joined / 1000 - JOIN_SLACK_S if isinstance(joined, (int, float)) else None
    project_dirs = [PROJECTS_ROOT / _encode_cwd(member["cwd"])]
    if member.get("backendType") == "in-process":
        return _in_process_teammate_transcript(project_dirs[0], team_name, member_name, since)
    lead = next((m for m in members if m.get("name") == "team-lead"), None)
    if lead and lead.get("cwd") and lead["cwd"] != member["cwd"]:
        project_dirs.append(PROJECTS_ROOT / _encode_cwd(lead["cwd"]))

    forks = _fork_sidecars(team_name)
    other_forks = {p for n, p in forks.items() if n != member_name}
    paths = {p for d in project_dirs if d.is_dir() for p in d.glob("*.jsonl")}
    if member_name in forks:
        paths.add(forks[member_name])
    hits: list[tuple[float, Path]] = []
    for p in paths - other_forks:
        try:
            mtime = p.stat().st_mtime
        except OSError:
            continue
        if since is not None and mtime < since:
            continue
        if transcript_owner(p) == (team_name, member_name):
            hits.append((mtime, p))
    return max(hits)[1] if hits else None


def _subagent_metas(project_dir: Path, session_ids: list[str] | None = None):
    """(transcript, meta) for each `<session>/subagents/agent-*.jsonl` under
    `project_dir`, restricted to `session_ids` when given."""
    dirs = (
        [project_dir / s / "subagents" for s in session_ids]
        if session_ids is not None
        else project_dir.glob("*/subagents")
    )
    for d in dirs:
        for meta_path in d.glob("agent-*.meta.json"):
            try:
                meta = json.loads(meta_path.read_text())
            except (OSError, json.JSONDecodeError):
                continue
            transcript = meta_path.with_name(meta_path.name.removesuffix(".meta.json") + ".jsonl")
            if isinstance(meta, dict) and transcript.exists():
                yield transcript, meta


def _in_process_teammate_transcript(
    project_dir: Path, team_name: str, member_name: str, since: float | None
) -> Path | None:
    """An in-process teammate writes a subagent-format transcript under the
    lead's session dir, with teamName/name in its .meta.json. The newest one
    written since the member joined wins (a name can be reused in a team)."""
    hits = []
    for t, meta in _subagent_metas(project_dir):
        if meta.get("teamName") != team_name or meta.get("name") != member_name:
            continue
        mtime = t.stat().st_mtime
        if since is None or mtime >= since:
            hits.append((mtime, t))
    return max(hits)[1] if hits else None


def find_named_subagent_transcript(
    project_dir: Path, session_ids: list[str], name: str
) -> tuple[Path, dict] | None:
    """Transcript + meta of a subagent spawned with `name` (Agent tool, no
    team) by one of `session_ids`. Newest wins when a name was reused."""
    hits = [(t, m) for t, m in _subagent_metas(project_dir, session_ids) if m.get("name") == name]
    return max(hits, key=lambda tm: tm[0].stat().st_mtime) if hits else None


def delivered_by_sender(transcript_path: Path | None) -> dict[str, Counter]:
    """Parse a transcript JSONL for delivered <teammate-message> blocks.

    Returns a dict {sender_name: Counter(text -> count)}. Counts handle the
    case where the same teammate sends the same text twice.
    """
    result: dict[str, Counter] = defaultdict(Counter)
    if not transcript_path or not transcript_path.exists():
        return result
    with transcript_path.open() as f:
        for line in f:
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if entry.get("type") != "user":
                continue
            content = entry.get("message", {}).get("content")
            if not isinstance(content, str):
                continue
            if not content.lstrip().startswith("<teammate-message"):
                continue
            for m in TEAMMATE_MSG_PATTERN.finditer(content):
                sender, text = m.group(1), m.group(2)
                result[sender][text] += 1
    return result


def inbox_path(team_name: str, recipient: str) -> Path:
    return TEAMS_ROOT / team_name / "inboxes" / f"{recipient}.json"


def read_inbox(team_name: str, recipient: str) -> list[dict]:
    p = inbox_path(team_name, recipient)
    if not p.exists():
        return []
    try:
        return json.loads(p.read_text())
    except json.JSONDecodeError:
        return []


def is_protocol_message(m: dict) -> bool:
    """True if entry text is a structured protocol payload (JSON dict with `type`).

    Covers harness-emitted notifications (idle_notification, permission_request/
    response) and inter-agent control payloads (shutdown_request/response/
    approved, plan_approval_request/response). These are handled by the harness
    or via pane-level UI affordances, not by the agent reading content — so
    they should not gate the pending-message guard or surface in fetch_unread.
    """
    text = m.get("text", "")
    if not isinstance(text, str):
        return False
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return False
    return isinstance(parsed, dict) and "type" in parsed


def pending_from_paths(
    inbox: list[dict],
    transcript_path: Path | None,
    sender_filter: str | None = None,
    drop_protocol: bool = False,
) -> list[dict]:
    """Inbox entries not yet appearing in `transcript_path`.

    Args:
        inbox: Inbox entries list (already loaded — caller decides where from).
        transcript_path: Path to the recipient's JSONL transcript, or None.
        sender_filter: If set, only return entries whose `from` matches.
            Filtering happens after the delivered-counter is consumed, so
            duplicates from other senders are still accounted for correctly.
        drop_protocol: If True, skip structured protocol payloads (see
            `is_protocol_message`) — they are not user-readable content.
    """
    delivered = delivered_by_sender(transcript_path)
    counters = {s: Counter(c) for s, c in delivered.items()}

    pending: list[dict] = []
    for m in inbox:
        sender = m.get("from", "")
        text = m.get("text", "")
        c = counters.setdefault(sender, Counter())
        if c[text] > 0:
            c[text] -= 1
            continue
        if sender_filter is not None and sender != sender_filter:
            continue
        if drop_protocol and is_protocol_message(m):
            continue
        pending.append(m)
    return pending


def pending_messages(
    team_name: str,
    recipient: str,
    recipient_session_id: str,
    sender_filter: str | None = None,
    drop_protocol: bool = False,
) -> list[dict]:
    """Inbox entries for `recipient` that are not yet in their transcript.

    Convenience wrapper that resolves inbox + transcript from team_name and
    sessionId. For the hook path (which gets `transcript_path` directly from
    its input), prefer `pending_from_paths`.
    """
    return pending_from_paths(
        inbox=read_inbox(team_name, recipient),
        transcript_path=find_transcript(recipient_session_id),
        sender_filter=sender_filter,
        drop_protocol=drop_protocol,
    )
