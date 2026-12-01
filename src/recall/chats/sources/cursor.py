"""Cursor, which its vendor now calls Grok Build, keeps chats in three places.

* Agent transcripts: ~/.cursor/projects/<path-slug>/agent-transcripts/<id>/<id>.jsonl
* Older composer chats: rows in the global state.vscdb (cursorDiskKV), with a
  composerData:<id> header and one bubbleId:<id>:<bubble> row per message.
* The agent host daemon's store (Cursor 3.32 and later, HOST below): sessions/<id>/meta.json with the
  title, times and workspace folders, sessions/<id>/session.sqlite with the conversation, a second
  projects/<path-slug>/agent-transcripts tree, and data.sqlite, which says which session started which.
  In session.sqlite, cursorDiskKV rows `agentHost:prompt:<n>` hold 32-byte blob ids in order and
  `agentKv:blob:<hex>` holds each message as JSON: a role (user, assistant, tool) and its content, a
  string or a list of parts (text, tool-call, tool-result, reasoning, image).

All three share composer ids, and the daemon began by copying the chats of the first two into its own
store, so one chat can be in all of them. It is indexed once, as cursor:<id>: a transcript is read from
the daemon's tree only where its file has grown past ~/.cursor's, and a daemon session only when no
older copy is as new (_covered).
The database also supplies titles and timestamps for transcripts. Every file is opened read-only and
none is ever written.
"""

import contextlib
import glob
import json
import os
import re
import sqlite3
from functools import cache, lru_cache
from urllib.parse import unquote

from ... import roots as harness
from ..errors import Calls, ToolError, position, signature
from ..transcript import Session, clean_assistant_text, clean_user_text
from . import Incomplete, Item, append, iso_ts, open_ro, read_jsonl, table_names, text_blocks

CHAT_SCHEMA = "2026-12-01 the agent host daemon's sessions and transcripts are read, one copy per chat"

PROJECTS = os.path.expanduser("~/.cursor/projects")  # one folder for every Cursor build (roots.py)
USER_DIR = os.path.expanduser("~/Library/Application Support/Cursor/User")  # the default build's
STATE_DB = os.path.join(USER_DIR, "globalStorage", "state.vscdb")
HOST = harness.cursor_host_dir()  # the agent host daemon's folder
HOST_PROJECTS = os.path.join(HOST, "projects")
HOST_SESSIONS = os.path.join(HOST, "sessions")
# A daemon session and an older copy of the chat count as equally new within this many seconds: the
# stores stamp one turn at slightly different moments.
SAME_MOMENT = 120


def _state_db(root) -> str:
    return os.path.join(root.data, "globalStorage", "state.vscdb")


def _builds(roots) -> list[tuple[str, str]]:
    """(root name, state.vscdb) for each Cursor build with a chat database, the default build first."""
    if roots is None:
        return [("cursor", STATE_DB)]
    return [(r.name, _state_db(r)) for r in roots if r.data and os.path.exists(_state_db(r))]


@lru_cache(maxsize=8)
def _db(state_db: str = STATE_DB) -> sqlite3.Connection | None:
    if not os.path.exists(state_db):
        return None
    try:
        return sqlite3.connect(f"file:{state_db}?mode=ro", uri=True, check_same_thread=False)
    except sqlite3.Error:
        return None


def _kv(key: str, state_db: str = STATE_DB):
    con = _db(state_db)
    if con is None:
        return None
    row = con.execute("select value from cursorDiskKV where key=?", (key,)).fetchone()
    if not row or row[0] is None:
        return None
    try:
        return json.loads(row[0])
    except (json.JSONDecodeError, TypeError):
        return None


def _norm(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-")


@cache
def slug_to_path(slug: str, parent: str = "/") -> str | None:
    """Reverse Cursor's path slug (separators and punctuation became '-') against the disk."""
    try:
        children = os.listdir(parent)
    except OSError:
        return None
    for child in sorted(children, key=len, reverse=True):
        n = _norm(child)
        full = os.path.join(parent, child)
        if slug == n:
            return full
        if slug.startswith(n + "-") and os.path.isdir(full):
            found = slug_to_path(slug[len(n) + 1 :], full)
            if found:
                return found
    return None


@lru_cache(maxsize=8)
def _workspace_folders(user_dir: str = USER_DIR) -> dict[str, str]:
    """composer id -> workspace folder, from each workspace's own state db."""
    out = {}
    for ws in glob.glob(os.path.join(user_dir, "workspaceStorage", "*")):
        try:
            with open(os.path.join(ws, "workspace.json")) as f:
                meta = json.load(f)
            folder = meta.get("folder") or meta.get("workspace") or ""
            con = sqlite3.connect(f"file:{os.path.join(ws, 'state.vscdb')}?mode=ro", uri=True)
            row = con.execute("select value from ItemTable where key='composer.composerData'").fetchone()
            con.close()
        except (OSError, json.JSONDecodeError, sqlite3.Error):
            continue
        folder = unquote(folder.removeprefix("file://"))
        for c in json.loads(row[0]).get("allComposers", []) if row else []:
            if c.get("composerId"):
                out[c["composerId"]] = folder
    return out


def composer_folder(cid: str, state_db: str = STATE_DB) -> str | None:
    """The folder a Cursor chat ran in. The workspace's own list misses most chats, so then: the
    folder its transcript sits under (a subagent's under its parent's), the folder the chat
    records itself, and for a subagent or side chat that has neither, its parent's, up a chain
    of nested subagents. A transcript folder that no longer exists is the last resort."""
    return _real_folder(cid, state_db) or _transcript_slugs().get(cid)


@cache
def _real_folder(cid: str, state_db: str = STATE_DB, depth: int = 0) -> str | None:
    folders = _workspace_folders(os.path.dirname(os.path.dirname(state_db)))  # the build's own workspaces
    if cid in folders:
        return folders[cid]
    slug = _transcript_slugs().get(cid)
    recorded, parent = _brief(cid, state_db)
    found = (slug and slug_to_path(slug)) or recorded
    if not found and parent and depth < 8:
        found = _real_folder(parent, state_db, depth + 1)  # a parent's dead slug must not stop the climb
    return found


def _fresh() -> None:
    """Forget what earlier runs learned about folders: the MCP server indexes in-process, so
    workspaces, transcripts and chats added since must be seen."""
    for cached in (_workspace_folders, _transcript_slugs, _real_folder, _transcript_files, _host_parents):
        cached.cache_clear()


def _brief(cid: str, state_db: str = STATE_DB) -> tuple[str | None, str | None]:
    """A chat's recorded folder and its parent chat, without parsing the whole record."""
    con = _db(state_db)
    row = (
        con.execute(
            "select json_extract(value, '$.workspaceIdentifier.uri.fsPath'),"
            " json_extract(value, '$.subagentInfo.parentComposerId')"
            " from cursorDiskKV where key = ? and json_valid(value)",
            (f"composerData:{cid}",),
        ).fetchone()
        if con is not None
        else None
    )
    return (row[0] or None, row[1] or None) if row else (None, None)


@lru_cache(maxsize=1)
def _transcript_slugs() -> dict[str, str]:
    """composer id -> the project slug its transcript sits under, subagents' included."""
    out = {}
    for pattern in (("*.jsonl",), ("subagents", "*.jsonl")):
        for projects in (PROJECTS, HOST_PROJECTS):
            for path in glob.glob(os.path.join(projects, "*", "agent-transcripts", "*", *pattern)):
                out.setdefault(os.path.basename(path)[:-6], _slug(path))
    return out


def _slug(path: str) -> str:
    """The project slug a transcript sits under, in either tree."""
    parts = path.split(os.sep)
    for i in range(len(parts) - 1, 0, -1):
        if parts[i] == "agent-transcripts":
            return parts[i - 1]
    return ""


def _spawned(header: dict) -> bool:
    """A helper chat an agent spawned (explore and the like), not a person typing. A side
    chat is also recorded as a subagent, but the person types in it."""
    info = header.get("subagentInfo") or {}
    return bool(info) and info.get("subagentTypeName") != "side-chat" and not info.get("sideChatSeedTurnCount")


def detect(roots=None) -> int | None:
    builds = _builds(roots)
    if not (os.path.isdir(PROJECTS) or builds or os.path.isdir(HOST_SESSIONS)):
        return None
    paths = _transcript_paths()
    n = len(paths)
    if not builds:  # no chat database: the daemon's sessions are the only other count there is
        have = {os.path.basename(p)[:-6] for p in paths}
        n += sum(1 for name in _host_sessions() if name not in have)
    for _, state_db in builds:
        con = _db(state_db)
        if con is not None:
            with contextlib.suppress(sqlite3.Error):
                n += con.execute(
                    "select count(*) from cursorDiskKV where key >= 'composerData:' and key < 'composerData;'"
                ).fetchone()[0]
    return n


def transcript_globs(*tail: str) -> list[str]:
    """The glob for chat transcripts in each tree that holds them; `tail` replaces the file part."""
    tail = tail or ("*.jsonl",)
    return [os.path.join(p, "*", "agent-transcripts", "*", *tail) for p in (PROJECTS, HOST_PROJECTS)]


@lru_cache(maxsize=1)
def _transcript_files() -> tuple[tuple[str, ...], dict[str, str]]:
    """Every transcript to read, and composer id -> the chat's largest transcript (the one that went on
    being written). Cursor writes a chat's transcript under each project folder it was opened in, and all
    of those are read, as they always were. The daemon's tree began as a copy of ~/.cursor's, so a file
    there is read only where ~/.cursor's file for the same project and chat is smaller, or missing."""
    paths: list[str] = []
    largest: dict[str, tuple[int, str]] = {}
    known: dict[tuple[str, str], int] = {}
    for projects in (PROJECTS, HOST_PROJECTS):
        for path in glob.glob(os.path.join(projects, "*", "agent-transcripts", "*", "*.jsonl")):
            cid = os.path.basename(path)[:-6]
            try:
                size = os.path.getsize(path)
            except OSError:  # deleted since the listing
                continue
            at = (_slug(path), cid)
            if projects == PROJECTS:
                known[at] = size
            elif known.get(at, -1) >= size:
                continue
            paths.append(path)
            if cid not in largest or size > largest[cid][0]:
                largest[cid] = (size, path)
    return tuple(paths), {cid: path for cid, (_, path) in largest.items()}


def _transcripts() -> dict[str, str]:
    return _transcript_files()[1]


def _transcript_paths():
    return list(_transcript_files()[0])


def transcript_items(roots=None):
    _fresh()
    builds = _builds(roots)
    if roots is not None and not roots:
        return
    for path in _transcript_paths():
        try:
            st = os.stat(path)
        except OSError:  # deleted since the listing; the index and the archive keep its chat
            continue
        yield Item(path, f"{st.st_mtime_ns}:{st.st_size}", lambda p=path, b=builds: load_transcript(p, b))


def load_transcript(path: str, builds: list[tuple[str, str]] | None = None, errors: bool = True) -> Session | None:
    """Transcripts of every build share one folder; the build whose database knows the chat owns it.
    errors=False skips the tool errors, whose bubbles are read from that database: a caller that only
    wants the words (the status line, a hook) should not pay for them."""
    cid = os.path.basename(path)[:-6]
    slug = _slug(path)
    s = Session("cursor", cid, path)
    header, owner, owner_db = {}, None, (builds or [("cursor", STATE_DB)])[0][1]
    for name, state_db in builds or [("cursor", STATE_DB)]:
        header = _kv(f"composerData:{cid}", state_db) or {}
        if header:
            owner, owner_db = name, state_db
            break
    s.root = owner or (builds[0][0] if builds else "cursor")
    # A chat made since the daemon took over has no row in any build's database, and one carried on
    # there is no longer updated in it: the daemon's own record of the session says when it was.
    daemon = path.startswith(HOST_PROJECTS + os.sep)
    meta = _host_meta(os.path.join(HOST_SESSIONS, cid)) if daemon or not header else {}
    s.project = composer_folder(cid, owner_db) or _host_folder(meta) or slug_to_path(slug) or slug
    s.title = header.get("name") or meta.get("title") or None
    if _spawned(header):
        s.origin = "subagent"
    elif not header and (parent := _host_parents().get(cid)):
        s.origin, s.parent = "subagent", f"cursor:{parent}"
    st = os.stat(path)
    s.started_at = (
        iso_ts(header.get("createdAt")) or iso_ts(meta.get("createdAtMs")) or getattr(st, "st_birthtime", st.st_mtime)
    )  # Linux has no birth time
    s.updated_at = iso_ts(header.get("lastUpdatedAt")) or st.st_mtime
    if daemon:
        s.updated_at = max(s.updated_at, iso_ts(meta.get("updatedAtMs")) or st.st_mtime)
    for d in read_jsonl(path):
        role = d.get("role")
        if role not in ("user", "assistant"):
            continue
        text = text_blocks((d.get("message") or {}).get("content"), ("text",))
        if role == "user":
            text = clean_user_text(text)
        append(s.messages, role, text, None)
    # Not skipped when the transcript has no tool_use block: 86 of 166 such chats on the live copy still
    # have failed calls in the database (297 errors), which the transcript did not record.
    if errors:
        s.tool_errors = _transcript_errors(cid, header, s.messages, owner_db)
    return s


# --- the agent host daemon's store ----------------------------------------------------------


def _host_sessions() -> list[str]:
    try:
        return [e.name for e in os.scandir(HOST_SESSIONS) if e.is_dir()]
    except OSError:
        return []


def _host_meta(folder: str) -> dict:
    try:
        with open(os.path.join(folder, "meta.json"), encoding="utf-8") as f:
            meta = json.load(f)
    except (OSError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def _host_folder(meta: dict) -> str | None:
    folders = meta.get("workspacePaths")
    return folders[0] if isinstance(folders, list) and folders and isinstance(folders[0], str) else None


@lru_cache(maxsize=1)
def _host_parents() -> dict[str, str]:
    """session id -> the session that started it, from the daemon's own database: a row
    `agentHostDaemon:subagentChild:<parent>:<tool call>` holds the child's id."""
    con = open_ro(os.path.join(HOST, "data.sqlite")) if os.path.exists(os.path.join(HOST, "data.sqlite")) else None
    if con is None:
        return {}
    out = {}
    prefix = "agentHostDaemon:subagentChild:"
    with contextlib.suppress(sqlite3.Error), contextlib.closing(con):
        for key, value in con.execute(
            "select key, value from ItemTable where key >= ? and key < ?", (prefix, prefix[:-1] + ";")
        ).fetchall():
            child = _json_value(value)
            parent = key[len(prefix) :].split(":", 1)[0]
            if isinstance(child, str) and child and parent and child != parent:
                out[child] = parent
    return out


def _json_value(value):
    """A value of the daemon's tables, which stores its JSON as a blob."""
    if isinstance(value, bytes):
        try:
            value = value.decode("utf-8")
        except UnicodeDecodeError:
            return None
    try:
        return json.loads(value) if isinstance(value, str) else None
    except ValueError:
        return None


_HAS_CONVERSATION = (
    "select 1 from cursorDiskKV where key = ? and case when json_valid(value) then json_type(value) = 'object'"
    " and (json_array_length(value, '$.conversation') > 0"
    " or json_array_length(value, '$.fullConversationHeadersOnly') > 0) end"
)


def _covered(cid: str, meta: dict, updated: float, copied_at: float, builds: list[tuple[str, str]]) -> bool:
    """Whether an older store already gives the index this chat as the daemon holds it.

    Its transcript is as new as the session. Or the daemon copied the session from Cursor's own
    stores (origin "migrated-...") and nothing has been said in it since (it was last updated well
    before its meta.json was written), and the chat it was copied from is still there to be read:
    a transcript, or a composer with a conversation in a build's database."""
    path = _transcripts().get(cid)
    try:
        written = os.path.getmtime(path) if path else None
    except OSError:
        written = None
    if written is not None and written >= updated - SAME_MOMENT:
        return True
    if not str(meta.get("origin") or "").startswith("migrated") or updated >= copied_at - SAME_MOMENT:
        return False
    if written is not None:
        return True
    for _, state_db in builds:
        con = _db(state_db)
        with contextlib.suppress(sqlite3.Error):
            if con is not None and con.execute(_HAS_CONVERSATION, (f"composerData:{cid}",)).fetchone():
                return True
    return False


def host_items(roots=None):
    """One item per daemon session. Its fingerprint is three stats, so a session that has not changed
    costs nothing more; one that has is opened only if no older copy covers it (load_host)."""
    if roots is not None and not roots:
        return
    _fresh()
    builds = _builds(roots)
    for name in _host_sessions():
        folder = os.path.join(HOST_SESSIONS, name)
        db = os.path.join(folder, "session.sqlite")
        stamps = []
        for path in (db, db + "-wal", os.path.join(folder, "meta.json")):
            try:
                st = os.stat(path)
                stamps.append(f"{st.st_mtime_ns}:{st.st_size}")
            except OSError:
                stamps.append("")
        if stamps[0] and stamps[2]:  # a session still being created has one of the two
            yield Item(db, "|".join(stamps), lambda f=folder, b=builds: load_host(f, b))


_PROMPT = (
    "select b.value from cursorDiskKV p join cursorDiskKV b on b.key = 'agentKv:blob:' || lower(hex(p.value))"
    " where p.key >= 'agentHost:prompt:' and p.key < 'agentHost:prompt;' order by p.key"
)


def load_host(folder: str, builds: list[tuple[str, str]] | None = None) -> Session | None:
    """A daemon session, or None when an older store holds the same chat (see _covered). Only the
    words are read: a tool result here does not say whether its call failed."""
    builds = [("cursor", STATE_DB)] if builds is None else builds
    cid = os.path.basename(folder)
    meta = _host_meta(folder)
    db = os.path.join(folder, "session.sqlite")
    try:
        copied_at = os.path.getmtime(os.path.join(folder, "meta.json"))
    except OSError:
        return None
    created = iso_ts(meta.get("createdAtMs"))
    updated = iso_ts(meta.get("updatedAtMs")) or created or copied_at
    if _covered(cid, meta, updated, copied_at, builds):
        return None
    con = open_ro(db)
    if con is None:
        raise sqlite3.OperationalError(f"cannot open {db}")
    with contextlib.closing(con):  # closed before anything else is read: no lock outlives the query
        if "cursorDiskKV" not in table_names(con):
            return None  # a session the daemon has only begun to create; its file changes when it has
        rows = con.execute(_PROMPT).fetchall()
    # "#": a database-backed copy, like a composer's (archive.kind), which it reads the same as. A
    # transcript words the assistant's turns differently, so the two are never merged into one chat.
    s = Session("cursor", cid, f"{db}#agentHost")
    header, owner, owner_db = {}, None, None
    for name, state_db in builds:
        header = _kv(f"composerData:{cid}", state_db) or {}
        if header:
            owner, owner_db = name, state_db
            break
    s.root = owner or (builds[0][0] if builds else "cursor")
    s.title = meta.get("title") or header.get("name") or None
    # A chat the builds' databases know keeps the folder it was indexed under before.
    s.project = (composer_folder(cid, owner_db) if owner_db else None) or _host_folder(meta)
    s.project = s.project or ((slug := _transcript_slugs().get(cid)) and (slug_to_path(slug) or slug)) or None
    if parent := _host_parents().get(cid):
        s.origin, s.parent = "subagent", f"cursor:{parent}"
    elif _spawned(header):
        s.origin = "subagent"
    s.started_at = created or updated
    s.updated_at = updated
    for (value,) in rows:
        d = _json_value(value)
        role = d.get("role") if isinstance(d, dict) else None
        if role not in ("user", "assistant"):
            continue
        text = text_blocks(d.get("content"), ("text",))
        text = _host_said(text) if role == "user" else clean_assistant_text(_THINK.sub("", text))
        append(s.messages, role, text, None)
    return s


# The daemon stores what the model was sent. A person's words are inside <user_query>; a user turn
# without one is the harness's (context blocks, reminders, a summary after compaction) or, in a
# subagent, the task its parent wrote after such blocks.
_HOST_BLOCK = re.compile(r"<([a-z]+(?:_[a-z]+)+|timestamp|rules|uuid)(?:\s[^>]*)?>.*?</\1>", re.S)
_HOST_SUMMARY = ("[Previous conversation summary]", "Your conversation was summarized")
_HOST_MCP_NOTE = re.compile(
    r"\AIf the available MCP tools do not fully support what the user asked you to do,"
    r".*?unless the user explicitly asks you to use the browser\.\s*",
    re.S,
)
_THINK = re.compile(r"<think>.*?</think>", re.S)
_REMINDER = re.compile(r"<system_reminder>.*?</system_reminder>", re.S)  # also inside a <user_query>


def _host_said(text: str) -> str:
    if "<user_query>" not in text:
        text = _HOST_MCP_NOTE.sub("", _HOST_BLOCK.sub("", text).strip())
        if text.startswith(_HOST_SUMMARY):
            return ""
    return _REMINDER.sub("", clean_user_text(text)).strip()


def database_files(roots=None) -> list[str]:
    """Each build's chat database and its write-ahead log: what legacy_items reads."""
    return [f for _, state_db in _builds(roots) for f in (state_db, f"{state_db}-wal")]


def legacy_items(roots=None):
    _fresh()
    have_transcript = {os.path.basename(p)[:-6] for p in _transcript_paths()}
    unlisted = []
    for name, state_db in _builds(roots):
        con = _db(state_db)
        if con is None:
            continue
        # SQLite reads the few fields a fingerprint needs, so an unchanged chat never becomes
        # Python objects. Parsing every header in Python took seconds and over 100 MB. All rows are
        # fetched first: a query left open while chats load holds a read on Cursor's database the
        # whole time, and its write-ahead log cannot be folded back meanwhile.
        try:
            rows = con.execute(
                "select key, coalesce(nullif(json_extract(value, '$.lastUpdatedAt'), 0),"
                " nullif(json_extract(value, '$.createdAt'), 0), length(value))"
                " from cursorDiskKV where key >= 'composerData:' and key < 'composerData;'"
                " and case when json_valid(value) then json_type(value) = 'object'"
                " and (json_array_length(value, '$.conversation') > 0"
                " or json_array_length(value, '$.fullConversationHeadersOnly') > 0) end"
            ).fetchall()
        except sqlite3.Error as e:  # a damaged or busy database: the other builds are still read
            unlisted.append(f"{state_db} ({e})")
            continue
        for key, fp in rows:
            cid = key.split(":", 1)[1]
            if cid not in have_transcript:
                yield Item(f"{state_db}#{key}", str(fp), lambda c=cid, d=state_db, n=name: load_legacy(c, d, n))
    if unlisted:
        raise Incomplete(f"could not list the chats in {', '.join(unlisted)}")


def load_legacy(cid: str, state_db: str = STATE_DB, root: str | None = None) -> Session | None:
    row = _db(state_db).execute("select value from cursorDiskKV where key = ?", (f"composerData:{cid}",)).fetchone()
    header = json.loads(row[0]) if row and row[0] else None
    if not isinstance(header, dict):
        return None
    s = Session("cursor", cid, f"{state_db}#composerData:{cid}")
    s.root = root
    s.title = header.get("name")
    s.project = composer_folder(cid, state_db)
    if _spawned(header):
        s.origin = "subagent"
    s.started_at = iso_ts(header.get("createdAt"))
    s.updated_at = iso_ts(header.get("lastUpdatedAt")) or s.started_at
    bubbles = header.get("conversation")
    if not bubbles:
        order = [h.get("bubbleId") for h in header.get("fullConversationHeadersOnly") or []]
        rows = _db(state_db).execute(
            "select key, value from cursorDiskKV where key >= ? and key < ?",
            (f"bubbleId:{cid}:", f"bubbleId:{cid};"),
        )
        by_id = {}
        for key, value in rows:
            with contextlib.suppress(json.JSONDecodeError, TypeError):
                by_id[key.rsplit(":", 1)[1]] = json.loads(value)
        bubbles = [(b, by_id[b]) for b in order if b in by_id]
    else:
        bubbles = [((b.get("bubbleId") if isinstance(b, dict) else None) or f"#{i}", b) for i, b in enumerate(bubbles)]
    calls = Calls()
    for bubble_id, b in bubbles:
        if not isinstance(b, dict):
            continue
        role = {1: "user", 2: "assistant"}.get(b.get("type"))
        text = (b.get("text") or "").strip()
        if role == "user":
            text = clean_user_text(text)
        if role:
            append(s.messages, role, text, iso_ts(b.get("createdAt")))
        if isinstance(b.get("toolFormerData"), dict) and (call := _call(b["toolFormerData"])):
            name, args, failure = call
            calls.add(*position(s.messages), iso_ts(b.get("createdAt")), name, args, bubble_id, failure)
    s.tool_errors = calls.errors()
    return s


def _call(tool: dict):
    """(tool, arguments, failure) for a finished call in a bubble's toolFormerData: failure is
    its redacted error signature (status "error", or a terminal command that exited non-zero),
    or None when it succeeded. None for a call that never finished."""
    name, status = tool.get("name") or "", tool.get("status")
    if not name or status not in ("completed", "error"):
        return None
    code = output = None
    if name.startswith("run_terminal") and status == "completed":
        result = _json(tool.get("result"))
        if isinstance(result, dict):
            code, output = result.get("exitCode"), result.get("output")
    args = _json(tool.get("rawArgs")) or _json(tool.get("params")) or {}
    return name, args, _failure(status, tool.get("error"), code, output)


def _failure(status, error, code, output) -> str | None:
    if status == "error":
        error = _json(error)
        message = (
            (error.get("modelVisibleErrorMessage") or error.get("clientVisibleErrorMessage"))
            if isinstance(error, dict)
            else str(error or "")
        )
        return signature(message or "") or "error"
    if code not in (None, 0):
        return signature(str(output or "")) or f"exit code {code}"
    return None


# What the database says about a chat's bubbles, for a transcript that records calls but not their
# results. SQLite pulls out only what is needed: tool bubbles (the prefilter skips the others), and
# for a terminal command its exit code, with the output only when that is not zero.
_TOOL_BUBBLES = """
select bid, created, name, status, error, code, case when code is not null and code != 0 then output end, raw, params
from (
  select *, case when json_valid(res) then json_extract(res, '$.exitCode') end code,
            case when json_valid(res) then json_extract(res, '$.output') end output
  from (
    select substr(key, ?) bid, json_extract(value, '$.createdAt') created,
           json_extract(value, '$.toolFormerData.name') name, json_extract(value, '$.toolFormerData.status') status,
           json_extract(value, '$.toolFormerData.error') error,
           case when json_extract(value, '$.toolFormerData.name') like 'run_terminal%'
                then json_extract(value, '$.toolFormerData.result') end res,
           json_extract(value, '$.toolFormerData.rawArgs') raw, json_extract(value, '$.toolFormerData.params') params
    from cursorDiskKV
    where key >= ? and key < ? and value like '%toolFormerData%' and json_valid(value)
  )
)"""
_TEXT_BUBBLES = """
select substr(key, ?), json_extract(value, '$.type'), json_extract(value, '$.text'),
       json_extract(value, '$.createdAt')
from cursorDiskKV
where key >= ? and key < ? and value not like '%toolFormerData%' and json_valid(value)
  and json_extract(value, '$.type') in (1, 2) and json_extract(value, '$.text') is not null"""


def _collapse(text: str) -> str:
    return " ".join(text.split())


def _transcript_errors(cid: str, header: dict, messages: list, state_db: str = STATE_DB) -> list[ToolError]:
    """Failed calls of a chat read from its transcript, which records calls but not their
    results: the results are in the chat's bubbles in the database. A bubble is tied to a
    transcript message by the words of the text bubble before it: the one message that holds
    them. Where no message, or more than one, does, the call is not placed (at=None)."""
    con = _db(state_db)
    if con is None or not messages:
        return []
    order = {h.get("bubbleId"): i for i, h in enumerate(header.get("fullConversationHeadersOnly") or [])}
    args = (len(f"bubbleId:{cid}:") + 1, f"bubbleId:{cid}:", f"bubbleId:{cid};")
    try:
        tools = con.execute(_TOOL_BUBBLES, args).fetchall()
        if not any(r[3] == "error" or (r[5] not in (None, 0)) for r in tools):
            return []  # no failure: the text bubbles that would place one are not read
        texts = con.execute(_TEXT_BUBBLES, args).fetchall()
    except sqlite3.Error:
        return []

    # The header lists only some of a long chat's bubbles, so the rest are slotted in by the time they
    # were created (the listed ones are in that order 99% of the time); a tie keeps the header's order.
    def when(bid, created):
        return (iso_ts(created) or 0.0, order.get(bid, len(order)))

    rows = [(when(r[0], r[1]), r[0], "tool", r) for r in tools]
    for bid, kind, text, created in texts:
        if kind == 1:
            text = clean_user_text(text)
        if text and text.strip():
            rows.append((when(bid, created), bid, "user" if kind == 1 else "assistant", text))
    rows.sort(key=lambda r: r[0])
    said = [(m.role, _collapse(m.text)) for m in messages]
    # the next assistant text after each row, for what the agent said after a failure
    after: list[str] = [""] * len(rows)
    upcoming = ""
    for i in range(len(rows) - 1, -1, -1):
        after[i] = upcoming
        if rows[i][2] == "assistant":
            upcoming = rows[i][3]
    calls = Calls()
    before: tuple[str, str] | None = None
    placed: dict[tuple[str, str], int | None] = {}  # many calls follow one text bubble
    for i, (_, bid, kind, row) in enumerate(rows):
        if kind != "tool":
            before = (kind, _collapse(row))
            continue
        _, created, name, status, error, code, output, raw, params = row
        if not name or status not in ("completed", "error"):
            continue
        failure = _failure(status, error, code, output)
        at = None
        if before and before[1] and (failure is not None or calls.failed):
            if before not in placed:
                hits = [j for j, (role, text) in enumerate(said) if role == before[0] and before[1] in text]
                placed[before] = hits[0] if len(hits) == 1 else None
            at = placed[before]
        calls.add(at, 0, iso_ts(created), name, _json(raw) or _json(params) or {}, bid, failure, after[i])
    return calls.errors()


def _json(value):
    if isinstance(value, (dict, list)):
        return value
    if not isinstance(value, str) or not value.lstrip().startswith(("{", "[")):
        return None
    try:
        return json.loads(value)
    except ValueError:
        return None
