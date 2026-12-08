"""Memory notes: one markdown file per memory, the source of truth.

    ~/.agents/memory/
      MEMORY.md                    global index: how you work, plus a list of projects
      global/<id>.md               cross-project preferences
      projects/<name>/MEMORY.md    per-project index, what agents load at session start
      projects/<name>/<id>.md      project facts, decisions, lessons, open threads
      unfiled/<id>.md              project facts from chats outside any project folder
      archive/...                  superseded and expired notes, same layout
      .recall/                     project registry and deletion ledger

Notes are plain markdown with YAML frontmatter, so people can read and edit them,
or open the folder as an Obsidian vault. Each note ends with wikilinks to its most
related notes, which recall rewrites on every run (see links.py). The SQLite index
is rebuilt from these files, so hand edits always win. The folder is a git repository and every memory
run is one commit: `git log` shows what changed and `git revert` undoes it.

A note is a titled list of rules, each a statement that can change on its own. The
frontmatter keeps every rule with its dates, sources and status; the body is rendered
from the rules still active (one rule: its text; several: a bullet list), so whatever
reads the body sees only what holds now. A retired rule stays in the frontmatter with
the date, the reason and the rule that replaced it. Notes written before rules existed
read as a note with one rule. The body stays the place to edit: an edit there is read
back into the rules (see _edits). A rule the developer states with `recall remember` is written
at once as a note of its own, without waiting for the nightly run (see remember.py).
"""

import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from difflib import SequenceMatcher

import yaml

from .. import contexts, paths
from ..chats.redact import redact
from .said import clean_rule, dangerous, has_marker, risky

TYPES = ("preference", "fact", "decision", "lesson", "open")
SECTIONS = {
    "preference": "Preferences",
    "fact": "Facts",
    "decision": "Decisions",
    "lesson": "Lessons",
    "open": "Open threads",
}
CONFIDENCE = {"high": 1.0, "medium": 0.7, "low": 0.4}
GLOBAL_INDEX_LINES = 40
PROJECT_INDEX_LINES = {"preference": 12, "fact": 30, "decision": 20, "lesson": 20, "open": 10}
RELATED_MARK = "<!-- recall: related notes, rewritten on each run -->"
REMOVED_BY_HAND = "removed by hand"  # the only reason that feeds consolidation's never-recreate list
MERGED_BY_HAND = "merged by hand"  # the developer folded it into another rule, which replaced it
HOOK_CHARS = 160
TITLE_CHARS = 120  # a title is one line: written in the index raw, a newline in it would forge lines
STALE_GIT_LOCK = 600  # seconds after which .git/index.lock is a crashed git's leftover: recall's git calls take moments
README = (
    "# Agent memory\n\nMaintained by recall from your coding-agent chats. Start at MEMORY.md. "
    "Every note is plain markdown: edit or delete anything, and recall respects it on its next run. "
    "Each run is one git commit, so `git log` shows what changed and `git revert` undoes it.\n"
)


@dataclass
class Rule:
    """One statement in a note that can change on its own: a convention, a fact, a decision."""

    id: str  # unique within its note and never reused, so operations can name it
    text: str
    first_seen: str = ""  # date of the earliest chat that stated it
    last_seen: str = ""  # date of the latest chat that stated or confirmed it
    sources: list[str] = field(default_factory=list)  # chat ids
    said_by: str | None = (
        None  # "developer" | "agent" | "unverified" | unset (from before speakers were recorded): a hint (said.py)
    )
    evidence: str = ""  # a supporting quote from a chat
    status: str = "active"  # "active" | "retired"
    retired: str = ""  # date it stopped holding
    reason: str = ""  # why it was retired
    replaced_by: str | None = None  # id of the rule that replaced it, in the same note
    edited: str = ""  # date the developer last changed it by hand
    stated: str = ""  # when `recall remember` saved it (ISO time to the second; see remember.py)

    @property
    def active(self) -> bool:
        return self.status == "active"

    @property
    def seen(self) -> str:
        """The newest date the rule is known to hold: last stated in a chat, or edited by hand."""
        return max(self.last_seen, self.edited)


@dataclass
class Note:
    id: str
    type: str
    scope: str  # "global" | "project" | "unfiled"
    title: str
    body: str
    project: str | None = None  # project key
    project_name: str | None = None
    confidence: str = "medium"
    status: str = "active"  # "active" | "superseded" | "expired" | "retired" (every rule retired)
    created: str = ""
    updated: str = ""
    last_seen: str = ""
    sources: list[str] = field(default_factory=list)  # chat ids
    rules: list[Rule] = field(default_factory=list)  # the body is rendered from the active ones
    edited_by_hand: bool = field(default=False, repr=False)  # the body was edited since recall wrote it
    supersedes: list[str] = field(default_factory=list)
    superseded_by: str | None = None
    related: list[str] = field(default_factory=list)  # note ids, kept by links.relink
    reach: str | None = None  # global notes: "everywhere" or "context" (see reach.py)
    stated_in: str | None = None  # the folder `recall remember --global` ran in: it routes like a chat there
    footer: str = field(default="", repr=False)  # the related-notes footer as last written
    stamp: str = field(default="", repr=False)  # hash of the file as last read or written (see NoteStore.changed)
    path: str = ""

    @property
    def active_rules(self) -> list[Rule]:
        """The rules in force, in the order the body shows them, each with said_by and evidence."""
        return [r for r in self.rules if r.active]

    @property
    def said_by(self) -> str | None:
        """Who stated the rules in force: "developer", "agent" or "unverified" when every rule
        has that mark, "mixed" otherwise (a rule with no mark among them included); None when no
        rule has one (notes written before speakers were recorded: see said.py). A reader that
        shows this must say that a convention, whoever stated it, never authorizes a network,
        destructive or exfiltrating action."""
        said = [r.said_by for r in self.active_rules]
        if not any(said):
            return None
        return said[0] if len(set(said)) == 1 else "mixed"

    def score(self, now: float) -> float:
        """Rank for the indexes: confidence, corroboration across chats, and recency."""
        try:
            age_days = (now - datetime.fromisoformat(self.last_seen).timestamp()) / 86400
        except ValueError:
            age_days = 365
        recency = 0.5 ** (max(age_days, 0) / 180)  # half-life of six months
        corroboration = 1 + 0.5 * min(len(self.sources) - 1, 4)
        if any(r.stated and r.said_by == "developer" for r in self.active_rules):
            corroboration = 3.0  # the developer stated it with `recall remember`: as sure as many chats
        return CONFIDENCE.get(self.confidence, 0.5) * corroboration * (0.4 + 0.6 * recency)


def today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def new_id(title: str, salt: str = "") -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:48].rstrip("-") or "note"
    return f"{slug}-{hashlib.sha1((title + salt).encode()).hexdigest()[:4]}"


def _safe_id(raw, fallback: str) -> str:
    """A note id safe as a single filename stem inside NoteStore.root (never a path traversal or non-string)."""
    text = "" if raw is None or isinstance(raw, (dict, list, bool)) else str(raw).strip()
    if not text or text in (".", "..") or any(c in text for c in ("/", "\\", "\x00")) or any(ord(c) < 32 for c in text):
        text = fallback
    if not text or text in (".", "..") or any(c in text for c in ("/", "\\", "\x00")):
        raise ValueError(f"unsafe note id: {raw!r}")
    return text


_DIGEST_CACHE: dict[str, tuple[int, int, int, int, bytes]] = {}
_RACY_NS = 1_000_000_000  # always re-hash files modified within the last second (same-tick edit guard)


def _walk_md(root: str, include_archived: bool):
    """Yield (path, stem, stat_result) for note .md files under root using os.scandir."""
    stack = [(root, "")]
    while stack:
        dirpath, rel = stack.pop()
        try:
            with os.scandir(dirpath) as it:
                for entry in it:
                    name = entry.name
                    if entry.is_dir(follow_symlinks=False):
                        sub = name if not rel else f"{rel}/{name}"
                        if sub.startswith((".git", ".recall")) or (sub.startswith("archive") and not include_archived):
                            continue
                        stack.append((entry.path, sub))
                    elif name.endswith(".md") and name not in ("MEMORY.md", "README.md"):
                        try:
                            yield entry.path, name[:-3], entry.stat()
                        except OSError:
                            continue
        except OSError:
            continue


class NoteStore:
    def __init__(self, root: str = paths.MEMORY):
        self.root = root
        self._meta = os.path.join(root, ".recall")
        os.makedirs(self._meta, exist_ok=True)
        self.registry = _read_json(os.path.join(self._meta, "projects.json"))  # project key -> folder
        self.titles: dict[str, str] = {}  # note id -> title, for rendering links
        self.commit_failed: str | None = None  # why the last commit() could not commit, when it could not
        if not os.path.isdir(os.path.join(root, ".git")):
            subprocess.run(["git", "init", "-q", root], check=False)
            with open(os.path.join(root, "README.md"), "w") as f:
                f.write(README)

    # --- reading and writing notes ---------------------------------------------

    def files(self, include_archived: bool = False):
        """The paths of the note files load() reads."""
        for path, _, _ in _walk_md(self.root, include_archived):
            yield path

    def load(self, include_archived: bool = False) -> dict[str, Note]:
        """Every note that can be read. A file that cannot is skipped and logged, so one bad note
        does not stop the nightly run, a search or an edit from reading the others."""
        notes = {}
        for path in self.files(include_archived):
            try:
                note = read_note_file(path)
            except Exception as e:
                print(f"recall: skipping note {path}: {type(e).__name__}: {e}", file=sys.stderr)
                continue
            if note:
                notes[note.id] = note
                self.titles[note.id] = note.title
        return notes

    def unreadable(self) -> list[str]:
        """Note files that have a header recall cannot read, so load() leaves them out. A markdown
        file with no header at all is not a note and is not listed."""
        out = []
        for path in self.files(include_archived=True):
            try:
                with open(path, encoding="utf-8") as f:
                    text = f.read()
                if text.startswith("---\n") and parse_note(text, path) is None:
                    out.append(path)
            except Exception:
                out.append(path)
        return out

    def digest(self) -> str:
        """A hash of every note file's path and bytes. It changes when a note is added, moved,
        removed or edited, by recall or by hand. Unchanged files older than one second reuse their
        stat-keyed SHA1; recently touched files are always re-read so same-tick edits are never missed."""
        h = hashlib.sha1()
        now_ns = time.time_ns()
        if len(_DIGEST_CACHE) > 10_000:
            _DIGEST_CACHE.clear()
        for path, _, st in sorted(_walk_md(self.root, False), key=lambda x: x[0]):
            try:
                sig = (st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino)
                cached = _DIGEST_CACHE.get(path)
                if cached is not None and cached[:4] == sig and now_ns - st.st_mtime_ns >= _RACY_NS:
                    d = cached[4]
                else:
                    with open(path, "rb") as f:
                        d = hashlib.sha1(f.read()).digest()
                    if now_ns - st.st_mtime_ns >= _RACY_NS:
                        _DIGEST_CACHE[path] = (*sig, d)
                h.update(path.encode() + b"\0" + d)
            except OSError:  # gone since the walk
                _DIGEST_CACHE.pop(path, None)
                continue
        return h.hexdigest()

    def write(self, note: Note) -> None:
        note.id = _safe_id(note.id, "")
        for r in note.rules:  # the body is rendered from the rules, so a credential is cut from them too
            r.text, r.evidence, r.reason = redact(r.text), redact(r.evidence), redact(r.reason)
        sync(note)
        note.title, note.body = clean_title(redact(note.title)), redact(note.body)  # no credential, one line
        directory = self._dir_for(note)
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, f"{note.id}.md")
        real_root = os.path.realpath(self.root)
        real_path = os.path.realpath(path)
        if os.path.commonpath([real_root, real_path]) != real_root:
            raise ValueError(f"note path escapes memory root: {path!r}")
        moved_from = note.path if note.path and os.path.abspath(note.path) != os.path.abspath(path) else None
        meta = {k: v for k, v in asdict(note).items() if k not in _NOT_FRONTMATTER and v not in (None, [], "")}
        if note.rules:
            meta["rules"] = [_rule_meta(r) for r in note.rules]
        note.edited_by_hand = False
        self.titles[note.id] = note.title
        note.footer = self.footer(note)
        text = (
            "---\n"
            + yaml.safe_dump(meta, sort_keys=False, allow_unicode=True, width=100)
            + "---\n"
            + note.body.strip()
            + (f"\n\n{note.footer}" if note.footer else "")
            + "\n"
        )
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
        _DIGEST_CACHE.pop(path, None)
        if moved_from and os.path.exists(
            moved_from
        ):  # archived, or its project folder changed: only once the new file is there
            os.remove(moved_from)
            _DIGEST_CACHE.pop(moved_from, None)
        note.path, note.stamp = path, _stamp(text)

    def reread(self, note: Note) -> Note | None:
        """The note as its file is now, for a step that changes one field after a long run: a
        hand edit made since the notes were loaded survives."""
        return read_note_file(note.path) if note.path else None

    def changed(self, note: Note) -> bool:
        """Has the note's file changed (or gone) since it was read or written? A step that
        holds a note for a long run asks before writing it, so a hand edit made meanwhile is
        not overwritten with the stale copy. A note with no stamp (built in memory) cannot say."""
        if not (note.path and note.stamp):
            return False
        try:
            with open(note.path, encoding="utf-8") as f:
                return _stamp(f.read()) != note.stamp
        except OSError:
            return True

    def footer(self, note: Note) -> str:
        """Wikilinks to the note's related notes, titled so they read well in Obsidian."""
        if not note.related:
            return ""
        links = " · ".join(f"[[{i}|{_link_text(self.titles.get(i, i))}]]" for i in note.related)
        return f"{RELATED_MARK}\nRelated: {links}"

    def project_folder(self, key: str, name: str) -> str:
        if key in self.registry:
            return self.registry[key]["folder"]
        folder = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-") or "project"
        if folder in {e["folder"] for e in self.registry.values()}:
            folder = f"{folder}-{hashlib.sha1(key.encode()).hexdigest()[:4]}"
        self.registry[key] = {"folder": folder, "name": name}
        _write_json(os.path.join(self._meta, "projects.json"), self.registry)
        return folder

    def _dir_for(self, note: Note) -> str:
        base = self.root if note.status == "active" else os.path.join(self.root, "archive")
        if note.scope == "global":
            return os.path.join(base, "global")
        if note.scope == "unfiled" or not note.project:
            return os.path.join(base, "unfiled")
        return os.path.join(base, "projects", self.project_folder(note.project, note.project_name or "project"))

    # --- deletions --------------------------------------------------------------
    # A note the person deletes must stay deleted; the next run would otherwise
    # learn it again from the same chats. The ledger (.recall/notes.json, committed with
    # the notes) keeps only what that takes: each note's title, scope and project. Its
    # words go once the person deletes it, so they are neither kept nor sent to a model.

    def rejected(self) -> list[dict]:
        return list(self._read_ledger().get("rejected", {}).values())

    def reconcile(self, notes: dict[str, Note]) -> int:
        """Record notes deleted by hand as rejected; remember the rest as known. A rejected
        note back on disk (a git revert) is no longer rejected. A file that does not parse is
        still on disk, so it is not a deletion. Returns how many deletions were found."""
        ledger = self._read_ledger()
        if not ledger and self._ledger_torn():  # it can't be read and no commit has it: saving now would empty it
            print(
                f"recall: {self._ledger} cannot be read; deletions are not recorded until it is fixed", file=sys.stderr
            )
            return 0
        known, rejected = ledger.get("known", {}), ledger.get("rejected", {})
        on_disk = set(notes) | set(self.load(include_archived=True))
        on_disk |= {os.path.basename(p)[:-3] for p in self.files(include_archived=True)}
        gone = [k for k in known if k not in on_disk]
        for k in gone:
            rejected[k] = known[k]
        rejected = {k: v for k, v in rejected.items() if k not in on_disk}
        known = {n.id: _ledger_entry(n.title, n.scope, n.project) for n in notes.values()}
        _write_json(self._ledger, {"known": known, "rejected": rejected})
        return len(gone)

    def _read_ledger(self) -> dict:
        """The ledger, rewritten without the note bodies that earlier releases kept in it. One that
        cannot be read comes back from the last commit: read as empty, the next reconcile would save
        that, and every deletion would be forgotten."""
        ledger = _read_json(self._ledger)
        if not ledger and self._ledger_torn() and (ledger := self._committed_ledger()):
            _write_json(self._ledger, ledger)
        parts = {p: ledger.get(p) or {} for p in ("known", "rejected")}
        if any(isinstance(v, dict) and v.get("body") for part in parts.values() for v in part.values()):
            ledger = {
                p: {
                    k: _ledger_entry(v.get("title"), v.get("scope"), v.get("project"))
                    for k, v in part.items()
                    if isinstance(v, dict)
                }
                for p, part in parts.items()
            }
            _write_json(self._ledger, ledger)
        return ledger

    @property
    def _ledger(self) -> str:
        return os.path.join(self._meta, "notes.json")

    def _ledger_torn(self) -> bool:
        """Whether the ledger file exists and is not JSON."""
        try:
            with open(self._ledger) as f:
                json.load(f)
        except OSError:
            return False
        except json.JSONDecodeError:
            return True
        return False

    def _committed_ledger(self) -> dict:
        """The ledger as of the last commit of the notes folder; empty when there is none."""
        rel = os.path.relpath(self._ledger, self.root)
        r = subprocess.run(["git", "-C", self.root, "show", f"HEAD:{rel}"], capture_output=True, text=True)
        try:
            return json.loads(r.stdout) if r.returncode == 0 else {}
        except json.JSONDecodeError:
            return {}

    # --- indexes ----------------------------------------------------------------

    def compile(self, notes: dict[str, Note]) -> None:
        """Rewrite MEMORY.md and each project's MEMORY.md from the notes."""
        now = time.time()
        active = [n for n in notes.values() if n.status == "active"]
        by_project: dict[str, list[Note]] = {}
        prefs = []
        table = contexts.roots()
        for n in active:
            if n.scope == "project" and n.project:
                by_project.setdefault(n.project, []).append(n)
            elif n.scope == "global":
                # A preference tied to a context but only ever seen in one project is that
                # project's preference, so it is listed there rather than across the context;
                # one the developer asked to remember globally stays global.
                seen = contexts.projects_of_chats(n.sources) if tied_to_context(n, table) and not n.stated_in else set()
                if len(seen) == 1:
                    by_project.setdefault(seen.pop(), []).append(n)
                else:
                    prefs.append(n)
        header = (
            f"_Maintained by recall from your coding-agent chats; last updated {today()}. "
            "Each line links to a note. Edit or delete notes freely._\n"
        )
        project_lines = [
            self._compile_project(key, items, header, now)
            for key, items in sorted(by_project.items(), key=lambda kv: -len(kv[1]))
        ]
        prefs.sort(key=lambda n: -n.score(now))
        out = ["# Memory\n", header]
        for heading, items, keep in _by_context(prefs, table):
            out.append(f"\n## {heading}\n")
            lines, more = _listed(items, GLOBAL_INDEX_LINES, lambda n: f"global/{n.id}.md", keep)
            out += lines or ([] if items else ["- (nothing yet)"])
            if more:
                out.append(f"- …and {more} more in global/")
        out += ["\n## Projects\n", *(project_lines or ["- (nothing yet)"])]
        _write_text(os.path.join(self.root, "MEMORY.md"), "\n".join(out) + "\n")

    def _compile_project(self, key: str, items: list[Note], header: str, now: float) -> str:
        name = next((n.project_name for n in items if n.project_name), None) or key.rsplit("/", 1)[-1]
        folder = self.project_folder(key, name)
        repo = key.split(":", 1)[1]
        out = [f"# {name}: project memory\n", f"Repo: `{repo}`  \n{header}"]
        for t in TYPES:
            ranked = sorted((n for n in items if n.type == t), key=lambda n: -n.score(now))
            if not ranked:
                continue
            out.append(f"\n## {SECTIONS[t]}\n")
            lines, more = _listed(
                ranked,
                PROJECT_INDEX_LINES[t],
                lambda n: f"{n.id}.md" if n.scope == "project" else f"../../global/{n.id}.md",
            )
            out += lines
            if more:
                out.append(f"- …and {more} more in this folder")
        _write_text(os.path.join(self.root, "projects", folder, "MEMORY.md"), "\n".join(out) + "\n")
        return f"- **{name}**: {len(items)} notes ([index](projects/{folder}/MEMORY.md)) · `{repo}`"

    def commit(self, message: str) -> str | None:
        """Commit every change in the memory folder; returns the short sha, or None if nothing was
        committed. When that is because git refused, commit_failed says why (a crashed git's leftover
        lock is cleared and the commit tried again)."""
        self.commit_failed = None
        git = ["git", "-C", self.root]
        who = ["-c", "user.name=recall", "-c", "user.email=recall@localhost"]
        for again in (True, False):
            r = subprocess.run([*git, "add", "-A"], capture_output=True, text=True)
            if r.returncode == 0:
                if subprocess.run([*git, "diff", "--cached", "--quiet"], capture_output=True).returncode == 0:
                    return None
                r = subprocess.run([*git, *who, "commit", "-q", "-m", message], capture_output=True, text=True)
                if r.returncode == 0:
                    return subprocess.run(
                        [*git, "rev-parse", "--short", "HEAD"], capture_output=True, text=True
                    ).stdout.strip()
            if not (again and self._clear_stale_git_lock()):
                break
        self.commit_failed = (r.stderr or r.stdout or "git failed").strip().split("\n")[0][:200]
        print(f"recall: could not commit the notes folder: {self.commit_failed}", file=sys.stderr)
        return None

    def _clear_stale_git_lock(self) -> bool:
        """Remove .git/index.lock when a crashed git left it: old enough that no git of recall's holds it."""
        lock = os.path.join(self.root, ".git", "index.lock")
        try:
            if time.time() - os.path.getmtime(lock) < STALE_GIT_LOCK:
                return False
            os.remove(lock)
            return True
        except OSError:
            return False


@contextmanager
def writing(timeout: float = 0):
    """Take turns changing notes: a memory run folding in new memories, `recall remember`, an edit
    from the app, and `recall memory link` recomputing links. Yields False if the lock was not free
    within `timeout` seconds. Nothing holds it through a model call, so a turn lasts moments."""
    os.makedirs(paths.HOME, exist_ok=True)
    with open(os.path.join(paths.HOME, "notes.lock"), "w") as lock:
        deadline = time.time() + timeout
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.time() >= deadline:
                    yield False
                    return
                time.sleep(0.1)
        yield True


class NotesBusy(Exception):
    """Something held the notes for longer than a turn should take."""


@contextmanager
def turn(timeout: float = 60):
    """writing() for a long run, which takes the lock each time it writes and lets go while a model
    answers. Without the lock it does not write: NotesBusy says so, and the next run carries on."""
    with writing(timeout) as free:
        if not free:
            raise NotesBusy(f"another process held the notes for over {timeout:.0f} seconds")
        yield


def read_note_file(path: str) -> Note | None:
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return None
    return parse_note(text, path)


def _frontmatter(text: str) -> dict:
    """A note's YAML header, read with the safe loader in C (CSafeLoader: libyaml, no Python
    objects built) when PyYAML has it, the same result eight times faster, which every
    memory_search pays per note; the pure-Python safe loader has the last word on a header
    libyaml refuses."""
    fast = getattr(yaml, "CSafeLoader", None)
    if fast:
        try:
            return yaml.load(text, Loader=fast) or {}
        except yaml.YAMLError:
            pass
    return yaml.safe_load(text) or {}


def parse_note(text: str, path: str) -> Note | None:
    m = re.match(r"^---\n(.*?)\n---\n?(.*)$", text, re.S)
    if not m:
        return None
    try:
        meta = _frontmatter(m.group(1))
    except yaml.YAMLError:
        return None
    if not isinstance(meta, dict):  # a plain line or a list between two rules of dashes
        return None
    fields = {k: v for k, v in meta.items() if k in Note.__dataclass_fields__ and k not in _NOT_FRONTMATTER}
    stem = os.path.basename(path)[:-3]
    fields["id"] = _safe_id(fields.get("id"), stem)
    fields.setdefault("type", "fact")
    fields.setdefault("scope", "project")
    fields["title"] = clean_title(fields.get("title")) or fields["id"]  # blank or a number in YAML
    for k in ("created", "updated", "last_seen"):
        if k in fields:
            fields[k] = "" if fields[k] is None else str(fields[k])  # YAML reads bare dates as date objects
    body, mark, footer = m.group(2).partition(RELATED_MARK)
    related = [i.strip() for i in re.findall(r"\[\[([^\]|#]+)", footer)]
    note = Note(
        **fields, body=body.strip(), related=related, footer=(mark + footer).strip(), stamp=_stamp(text), path=path
    )
    rules = [r for r in map(_rule_from, meta.get("rules") or []) if r]
    if rules:
        note.rules, note.edited_by_hand = _edits(note, rules, _edit_date(path))
    elif note.body:  # written before notes held rules: the whole body is one rule
        note.rules = [
            Rule(
                id=rule_id(note.id, "", set()),
                text=note.body,
                first_seen=note.created or note.last_seen,
                last_seen=note.last_seen,
                sources=list(note.sources),
            )
        ]
    return note


_NOT_FRONTMATTER = ("body", "path", "related", "footer", "rules", "edited_by_hand", "stamp")  # rules: see _rule_meta


def _stamp(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


# --- rules ----------------------------------------------------------------------


def rule_id(note_id: str, text: str, taken: set[str]) -> str:
    """A short id for a new rule, stable for the same note and text, unused in the note."""
    n = 0
    while True:
        rid = "r" + hashlib.sha1(f"{note_id}\n{text}\n{n}".encode()).hexdigest()[:5]
        if rid not in taken:
            return rid
        n += 1


def render(rules: list[Rule]) -> str:
    """A note's body: its one active rule, or a bullet list of several. A note with no rule
    left in force (archived) shows the rules it last held, so the archive still reads."""
    shown = [r for r in rules if r.active] or rules
    if len(shown) == 1:
        return shown[0].text.strip()
    return "\n".join("- " + r.text.strip().replace("\n", "\n  ") for r in shown)


def sync(note: Note) -> None:
    """Set the body and the note-wide fields from the rules: active rules first, in order."""
    if not note.rules:
        return
    live = [r for r in note.rules if r.active]
    note.rules = live + [r for r in note.rules if not r.active]
    if not live and note.status == "active":
        note.status = "retired"  # every rule retired: the note moves to the archive
    note.body = render(note.rules)
    note.sources = sorted(set(note.sources).union(*(r.sources for r in note.rules)))
    note.last_seen = max((r.seen for r in live if r.seen), default=note.last_seen)
    note.created = min([r.first_seen for r in note.rules if r.first_seen] + [note.created], key=lambda d: d or "9")


def _rule_meta(rule: Rule) -> dict:
    meta = {k: v for k, v in asdict(rule).items() if v not in (None, [], "")}
    meta["status"] = rule.status
    return meta


def _rule_from(entry) -> Rule | None:
    if not isinstance(entry, dict) or not str(entry.get("text") or "").strip():
        return None
    known = {k: v for k, v in entry.items() if k in Rule.__dataclass_fields__}
    for k in ("first_seen", "last_seen", "retired", "edited", "stated"):
        if k in known:
            known[k] = str(known[k]) if known[k] else ""
    known["text"] = str(known["text"]).strip()
    known["evidence"] = str(known.get("evidence") or "")
    if risky(known["text"]) and known.get("said_by") == "developer":
        known["said_by"] = "unverified"  # edited into a command or a URL: no longer vouched for
    known["sources"] = [str(s) for s in known.get("sources") or []]
    known.setdefault("id", rule_id("", known["text"], set()))
    known["id"] = str(known["id"])
    return Rule(**known)


def _edit_date(path: str) -> str:
    try:
        return datetime.fromtimestamp(os.path.getmtime(path)).strftime("%Y-%m-%d")
    except OSError:
        return today()


_BULLET = re.compile(r"^(?:[-*+]|\d{1,3}[.)]) +")


def _split(body: str) -> tuple[str, list[str]]:
    """A body as the text above its list and the list's items; a body with no list is a single
    item with nothing above it."""
    text = body.strip()
    if not text:
        return "", []
    lines = text.split("\n")
    first = next((i for i, line in enumerate(lines) if _BULLET.match(line)), None)
    if first is None:
        return "", [text]
    out: list[str] = []
    for line in lines[first:]:
        if _BULLET.match(line):
            out.append(_BULLET.sub("", line, count=1))
        else:
            out[-1] += "\n" + (line[2:] if line.startswith("  ") else line)
    return "\n".join(lines[:first]).strip(), [t for t in (t.strip() for t in out) if t]


def _items(body: str) -> list[str]:
    """A body as rule texts, as written: the items of a bullet or numbered list, with the lines
    before the first item as one more; a body with no list is a single item."""
    lead, items = _split(body)
    return ([lead] if lead else []) + items


def _same(a: str, b: str) -> bool:
    return " ".join(a.split()) == " ".join(b.split())


def _words(text: str) -> str:
    return " ".join(re.findall(r"\w+", text.lower()))


def _inside(text: str, item: str) -> bool:
    """Do the words of `text`, ignoring case and punctuation, stand in `item` in that order?"""
    words = _words(text)
    return bool(words) and f" {words} " in f" {_words(item)} "


def _overlap(words: set[str], item: str) -> float:
    """The share of `words` that are in `item`."""
    return len(words & set(_words(item).split())) / len(words)


def _close(a: str, b: str) -> float:
    return SequenceMatcher(None, " ".join(a.lower().split()), " ".join(b.lower().split())).ratio()


def _edits(note: Note, rules: list[Rule], date: str) -> tuple[list[Rule], bool]:
    """Read a hand edit of the body back into the rules, losing no words and keeping a rule's
    id, sources and dates whenever its text still stands. Each item of the body (_items) is
    matched to a rule, in this order:
    - the same words: the rule is kept as it is; a retired rule's words written back revive it;
    - a rule that is a list of two or more bullets of its own (a note from before rules) is
      split into one rule per bullet, and one for any text above the bullets, first, each
      keeping the parent's sources and dates, and matched alike;
    - an item that contains a rule's words (a paragraph or intro added, bullets turned to
      prose) is that rule, with the new text. If it holds several rules' words they are merged
      into the first, which keeps their sources, and the others are retired as merged. Text
      added above the list of a note that had several rules is the developer's own: if it quotes
      one rule inside more than twice as many words (an explanation of why a bullet was
      deleted) it is a new rule, not that rule's new text;
    - a changed line close to a rule (similarity of at least a half) is that rule, reworded;
    - any other item is a new rule in the developer's words.
    A rule left over is retired. One that went into the words of a rule the edit changed is
    retired as merged, with that rule as its replacement and its sources folded in. Any other
    was deleted, even when its words stand in a rule that stayed as it was (a shorter version
    of it), and is retired as removed by hand, the reason that stops it being learned again.
    An emptied body removes every rule.
    A hand-written rule is marked said_by developer unless it is risky (said.py); an edit that
    only adds to a rule keeps the mark only when every rule behind it had it. Returns the rules
    and whether the body had been edited."""
    if _same(render(rules), note.body):
        return rules, False
    lead, bullets = _split(note.body)
    items = ([lead] if lead else []) + bullets
    several = sum(r.active for r in rules) > 1  # the body was a list, so text above it is new
    taken = {r.id for r in rules}
    free = [r for r in rules if r.active]
    held: dict[int, Rule] = {}  # item index -> the rule it is
    hosts: dict[str, str] = {}  # rule id -> the item text of a rule that merged others

    def exact() -> None:
        for i, t in enumerate(items):
            if i not in held and (hit := next((r for r in free if _same(r.text, t)), None)):
                held[i] = hit
                free.remove(hit)

    def retire(rule: Rule, reason: str, host: Rule | None = None) -> None:
        rule.status, rule.retired, rule.reason = "retired", date, reason
        if host:
            rule.replaced_by = host.id
            host.sources = sorted({*host.sources, *rule.sources})
            host.first_seen = min([d for d in (host.first_seen, rule.first_seen) if d], default="")
            host.last_seen = max(host.last_seen, rule.last_seen)

    exact()
    for i, t in enumerate(items):  # a retired rule's words written back bring it back
        back = None if i in held else next((r for r in rules if not r.active and _same(r.text, t)), None)
        if back and back.id not in {r.id for r in held.values()}:
            back.status, back.retired, back.reason, back.replaced_by, back.edited = "active", "", "", None, date
            held[i] = back
    for r in list(free):  # a legacy list: one rule per bullet, and one for the text above it
        top, bullets_of = _split(r.text)
        if len(bullets_of) < 2:  # a bullet or two under a rule is its detail, not a list
            continue
        pieces = ([top] if top else []) + bullets_of
        units = [
            replace(
                r,
                id=r.id if k == 0 else rule_id(note.id, piece, taken),
                text=piece,
                sources=list(r.sources),
                evidence=r.evidence if k == 0 else "",
                said_by="unverified" if r.said_by == "developer" and risky(piece) else r.said_by,
            )
            for k, piece in enumerate(pieces)
        ]
        taken.update(u.id for u in units)
        rules = [u for x in rules for u in (units if x is r else [x])]
        free = [u for x in free for u in (units if x is r else [x])]
    exact()
    stayed = set(held)  # items that are a rule exactly as it was
    quoting: set[int] = set()  # items that only quote a rule: a new rule, not that rule reworded
    for i, t in enumerate(items):  # an item that holds a rule's words
        inside = [r for r in free if _inside(r.text, t)] if i not in held else []
        if not inside:
            continue
        only = inside[0] if len(inside) == 1 else None
        if only and i == 0 and lead and several and 2 * len(_words(only.text).split()) < len(_words(t).split()):
            quoting.add(i)  # text added above the list that quotes one rule inside much else
            continue
        at = _words(t)
        inside.sort(key=lambda r: f" {at} ".find(f" {_words(r.text)} "))  # the rule the item opens with is the host
        host, others = inside[0], inside[1:]
        marks = {r.said_by for r in inside}  # what the edit kept of them keeps the weakest mark
        host.said_by = (
            "developer" if marks == {"developer"} and not risky(t) else "agent" if "agent" in marks else "unverified"
        )
        host.text, host.edited = t if has_marker(host.text) else clean_rule(t), date
        for r in others:
            retire(r, MERGED_BY_HAND, host)
        if others:
            hosts[host.id] = t
        held[i] = host
        free = [r for r in free if r is not host and not any(r is o for o in others)]
    for r in list(free):  # its words stand in a rule that stayed as it was: this one was deleted
        if any(_inside(r.text, items[i]) for i in stayed):
            retire(r, REMOVED_BY_HAND)
            free.remove(r)
    for i, t in enumerate(items):
        if i in held:
            continue
        close = None if i in quoting else max(free, key=lambda r: _close(r.text, t), default=None)
        if close and _close(close.text, t) >= 0.5:  # a changed line: the developer reworded the rule
            close.text, close.edited, close.evidence = t if has_marker(close.text) else clean_rule(t), date, ""
            close.said_by = "unverified" if risky(close.text) else "developer"
            free.remove(close)
            held[i] = close
        elif text := clean_rule(t):
            said = "unverified" if risky(text) else "developer"  # a command or URL is not vouched for
            held[i] = Rule(rule_id(note.id, text, taken), text, date, date, said_by=said, edited=date)
            taken.add(held[i].id)
    for r in free:
        mine = {w for w in _words(r.text).split() if len(w) > 2}
        host = next(  # most of its words went into an item that merged other rules: it was folded in too
            (h for h in held.values() if h.id in hosts and mine and _overlap(mine, hosts[h.id]) >= 0.5), None
        )
        if host:
            retire(r, MERGED_BY_HAND, host)
        else:
            retire(r, REMOVED_BY_HAND)
    order = [held[i] for i in range(len(items)) if i in held]
    return order + [r for r in rules if not any(r is o for o in order)], True


def _link_text(title: str) -> str:
    return re.sub(r"[\[\]|#]", "", title).strip()


def tied_to_context(n: Note, table: dict[str, list[str]]) -> bool:
    """Is a global preference held to the contexts it was learned in? When it is judged so
    (memory/reach.py), and, with contexts configured, until it is judged at all: an unjudged note
    must not reach a context it was never said in. A note with no chat behind it was written by
    hand, and has nowhere to be held to."""
    if n.reach == "context":
        return True
    return n.reach != "everywhere" and bool(table) and bool(n.sources or n.stated_in)


def _by_context(prefs: list[Note], table: dict[str, list[str]]) -> list[tuple[str, list[Note], object]]:
    """Group working preferences by where they apply, as (heading, notes, which of a note's rules
    the heading shows; None: all of them). One judged to hold everywhere, or written by hand and
    not judged yet, loads in every folder, as before contexts. One tied to a context loads only in
    the contexts its chats ran in, and shows there only the rules said there, since consolidation
    can fold rules from several contexts into one note. One whose chats ran outside every context's
    folders cannot be placed, so it loads nowhere by itself and stays searchable."""
    if not table:
        return [("How you work", prefs, None)]
    groups: dict[str, list[Note]] = {"How you work": []}
    keeps: dict[str, object] = {"How you work": None}
    said = contexts.chat_contexts([s for n in prefs for s in n.sources], table)
    for n in prefs:
        if not tied_to_context(n, table):
            headings = [("How you work", None)]
        else:
            seen = placed(n, table)
            headings = [(f"How you work: {c}", c) for c in sorted(seen)] or [("How you work: unplaced", None)]
        for heading, where in headings:
            groups.setdefault(heading, []).append(n)
            if where:
                keeps[heading] = _shown_in(where, table, said)
    return [(heading, items, keeps.get(heading)) for heading, items in groups.items()]


def _shown_in(where: str, table: dict[str, list[str]], said: dict[str, str] | None):
    """Which of a tied note's rules a context shows."""
    return lambda n, r: _said_in(n, r, where, table, said)


def _said_in(n: Note, r: Rule, where: str, table: dict[str, list[str]], said: dict[str, str] | None) -> bool:
    """Was this rule said in this context? A rule with no chat behind it (written by hand) goes
    wherever its note goes; one whose chats ran outside every context, or have left the index, goes
    to none. `said` None: the chat index could not be read, which must not hide every rule."""
    if said is None:
        return True
    seen = {said[s] for s in r.sources if s in said}
    if r.stated and n.stated_in and (c := contexts.of_folder(n.stated_in, table)):
        seen.add(c)
    return where in seen or not (seen or r.sources)


def audience(n: Note, table: dict[str, list[str]], said: dict[str, str] | None = None) -> str | None:
    """Who may be handed a global preference mid-session (jit.py), by the rule session start
    applies when it compiles the index (compile and _by_context above). None: everyone, for a
    preference judged to hold everywhere or written by hand and not judged yet. Otherwise a JSON
    list of who: `project:<key>` when its chats ran in a single project (it is that project's
    preference), else `ctx:<name>` for each context it may go to whole, as a hook hands over the
    note's rules together: those where every rule it would show was said; empty for none."""
    if n.scope != "global" or not tied_to_context(n, table):
        return None
    seen = set() if n.stated_in else contexts.projects_of_chats(n.sources)
    if len(seen) == 1:
        return json.dumps([f"project:{next(iter(seen))}"])
    if not table:
        return None
    said = contexts.chat_contexts(n.sources, table) if said is None else said
    shown = pushed(n) or []
    return json.dumps(
        [f"ctx:{c}" for c in sorted(placed(n, table)) if all(_said_in(n, r, c, table, said) for r in shown)]
    )


def placed(n: Note, table: dict[str, list[str]]) -> set[str]:
    """The contexts a global preference was learned in: those its chats ran in, and the one of
    the folder `recall remember --global` ran in."""
    seen = contexts.of_chats(n.sources, table)
    if n.stated_in and (c := contexts.of_folder(n.stated_in, table)):
        seen.add(c)
    return seen


def pushed(note: Note) -> list[Rule] | None:
    """The rules of a note that may reach an agent that did not ask for them, at session start
    (the indexes) and mid-session (jit.py). None when none may: the note is then only counted in
    its index's "…and N more" line. A rule that would give the agent something to act on
    (said.dangerous: a URL or host, a command, a check switched off, private data sent
    somewhere) never does, nor does any rule of a note whose title is such a rule. Nor does a
    rule only the agent stated (said_by agent): that is how a page the agent read becomes a
    note, and the note's title is the model's summary of the agent's words, so it is not named
    either. Rules the developer typed, rules stated in their turns that a typed quote does not
    verify (unverified), and rules from before speakers were recorded (unset) are shown, and
    session start frames all of it as background. memory_search and read_note find everything."""
    if note.status != "active" or dangerous(note.title):
        return None
    return [r for r in note.active_rules if r.said_by != "agent" and not dangerous(r.text)] or None


def clean_title(title) -> str:
    """A title on one line, at most TITLE_CHARS long, whatever the model or a hand edit wrote."""
    return " ".join(str(title if title is not None else "").split())[:TITLE_CHARS].strip()


def _index_line(note: Note, href: str, shown: list[Rule]) -> str:
    """The note's title and the first sentence of each rule pushed() shows."""
    if len(shown) > 1:  # each rule's first sentence; past the cap below, the later rules are cut
        first = "; ".join(_first_sentence(r.text).rstrip(".") for r in shown) + "."
    else:
        first = _first_sentence(shown[0].text)
    hook = first if len(first) <= HOOK_CHARS else first[: HOOK_CHARS - 3] + "…"
    return f"- **{clean_title(note.title)}**: {hook} ([note]({href}))"


def _listed(items: list[Note], limit: int, href, keep=None) -> tuple[list[str], int]:
    """Index lines for the first `limit` notes pushed() lets through, and how many of the
    items are left out of the index, for its "…and N more" line. `keep`: which of a note's
    rules this index may show (_by_context)."""
    lines = []
    for n in items:
        shown = [r for r in pushed(n) or [] if keep is None or keep(n, r)]
        if shown:
            lines.append(_index_line(n, href(n), shown))
    lines = lines[:limit]
    return lines, len(items) - len(lines)


def _first_sentence(text: str) -> str:
    return re.split(r"(?<=[.!?])\s", " ".join(text.split()), maxsplit=1)[0]


def _ledger_entry(title: str | None, scope: str | None, project: str | None) -> dict:
    """What the deletion ledger keeps of a note. The body stays empty: earlier releases read
    one, and nothing writes a note's words there any more."""
    return {"title": title or "", "body": "", "scope": scope, "project": project}


def _read_json(path: str) -> dict:
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def _write_json(path: str, data: dict) -> None:
    _write_text(path, json.dumps(data, indent=1, sort_keys=True))


def _write_text(path: str, text: str) -> None:
    """Replace a file in one step: a crash halfway through, or a hook reading it meanwhile, must not
    find it cut short. The deletion ledger read as empty would forget every deletion."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)
