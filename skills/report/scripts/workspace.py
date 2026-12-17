"""Discover report folders and read the local Codex task history."""

from collections import defaultdict
from contextlib import closing, nullcontext
from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
import sys
from threading import Lock
from time import monotonic
from urllib.parse import quote


SNAPSHOT_TAG = b'<script id="report-snapshot" type="application/json">'
PROJECT_MARKERS = {".git", ".hg", ".svn", "AGENTS.md", "package.json", "pyproject.toml",
                   "Cargo.toml", "go.mod", "pom.xml", "build.gradle", "build.gradle.kts",
                   "Gemfile", "Package.swift", "composer.json", "requirements.txt"}
SKIP_DIRECTORIES = {".git", ".hg", ".svn", ".venv", ".cache", ".codex", ".npm",
                    ".bun", ".Trash", ".vscode", ".vscode-server", ".vscode-shared",
                    "node_modules", "__pycache__", "site-packages"}
TURN_STATUS = {"task_started": "inProgress", "turn_started": "inProgress",
               "task_complete": "completed", "turn_complete": "completed",
               "turn_aborted": "interrupted", "task_failed": "failed", "turn_failed": "failed"}
ROLLOUT_MARKERS = (b'"user"', b'"user_message"', b'"turn_context"',
                   *(f'"{kind}"'.encode() for kind in TURN_STATUS))


@dataclass(frozen=True)
class ReportSource:
    path: Path
    title: str
    live: bool

    @property
    def url(self):
        return f"/reports/{quote(str(self.path), safe='')}/"


def read_snapshot(path, *, overview=False):
    with path.open("rb") as stream:
        header, tag, payload = stream.read(4096).partition(SNAPSHOT_TAG)
        if tag and (not overview or b'data-stage=""' in header):
            return json.loads((payload + stream.read()).split(b"</script>", 1)[0])
    return None


def report_source(path):
    metadata, index = path / "data/project.json", path / "index.html"
    if metadata.is_file():
        try:
            project = json.loads(metadata.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            project = None
        if isinstance(project, dict) and "title" in project:
            return ReportSource(path, project["title"], True)
    if index.is_file():
        try:
            snapshot = read_snapshot(index, overview=True)
        except (OSError, ValueError):
            snapshot = None
        if snapshot and "project" in snapshot:
            return ReportSource(path, snapshot["project"]["title"], False)
    return None


def scan_projects(roots, known_folders):
    projects, reports = set(), {}
    mac_home = Path.home() if sys.platform == "darwin" else None

    def add_report(path):
        path = path.resolve()
        if path not in reports:
            source = report_source(path)
            if source:
                reports[path] = source
                if path.name == "report":
                    projects.add(path.parent)

    for root in roots:
        for name, dirs, files in os.walk(root):
            folder = Path(name)
            if PROJECT_MARKERS.intersection(files) or PROJECT_MARKERS.intersection(dirs):
                projects.add(folder)
            if "data" in dirs or "index.html" in files:
                add_report(folder)
            dirs[:] = [d for d in dirs if d not in SKIP_DIRECTORIES
                       and (folder != mac_home or d != "Library")]

    for folder in known_folders:
        if folder not in projects and any((folder / marker).exists() for marker in PROJECT_MARKERS):
            projects.add(folder)
        add_report(folder / "report")
    return projects, reports


def database(home, prefix):
    files = (path for path in home.glob(f"{prefix}_*.sqlite") if path.stem.rsplit("_", 1)[1].isdigit())
    path = max(files, key=lambda p: int(p.stem.rsplit("_", 1)[1]), default=None)
    return closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) if path else nullcontext()


def timestamp_ms(value):
    if not value:
        return 0
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1_000)


def json_lines(path):
    if path.is_file():
        with path.open("rb") as stream:
            for line in stream:
                try:
                    yield json.loads(line)
                except ValueError:
                    continue


def task_text(content):
    context = ("<environment_context>", "# AGENTS.md instructions for ", "# Files mentioned by the user", "<skill>")
    parts = [part["text"] for part in content if part["type"] in ("input_text", "text")
             and not part["text"].lstrip().startswith(context)]
    text = "\n".join(parts).strip()
    if not text and any(part["type"] in ("image", "input_image", "localImage") for part in content):
        return "图片附件"
    return text


def request(text, created_at, turn=None, status=None, completed_at=0):
    return {"text": text, "kind": "request", "turn": turn, "status": status,
            "created_at": created_at, "updated_at": max(created_at, completed_at)}


def projected_tasks(home):
    tasks = defaultdict(list)
    offsets = {}
    with database(home, "thread_history") as db:
        if db is not None:
            db.execute("BEGIN")
            offsets = dict(db.execute("SELECT thread_id, next_rollout_byte_offset FROM thread_history_projection_state"))
            for thread, turn, created, status, completed, body in db.execute("""
                SELECT i.thread_id, i.turn_id, i.created_at_ms, t.status, t.completed_at, i.item_json
                FROM thread_items i LEFT JOIN thread_turns t USING (thread_id, turn_id)
                WHERE i.item_type = 'userMessage' ORDER BY i.thread_id, i.rollout_ordinal
            """):
                text = task_text(json.loads(body)["content"])
                if text:
                    tasks[thread].append(request(text, created or 0, turn, status, (completed or 0) * 1_000))
    return tasks, offsets


def rollout_tasks(stream, turn):
    tasks, status = [], {}
    previous_source = None
    while line := stream.readline():
        if not line.endswith(b"\n"):
            break  # The app can be writing the last event while we scan.
        if not any(marker in line for marker in ROLLOUT_MARKERS):
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        event, payload = record["type"], record["payload"]
        kind = payload.get("type")
        if event == "turn_context":
            turn = payload.get("turn_id") or turn
            continue
        elif event == "event_msg" and kind in TURN_STATUS:
            turn = payload.get("turn_id") or turn
            if turn:
                status[turn] = (TURN_STATUS[kind], timestamp_ms(record.get("timestamp")))
            continue
        elif event == "event_msg" and kind == "user_message":
            text = payload.get("message", "").strip()
            if not text and (payload.get("images") or payload.get("local_images")):
                text = "图片附件"
        elif event == "response_item" and kind == "message" and payload.get("role") == "user":
            text = task_text(payload.get("content", []))
        else:
            continue
        if text:
            if previous_source and previous_source != event and tasks[-1]["turn"] == turn and tasks[-1]["text"] == text:
                previous_source = None  # Legacy rollouts record the same request in both forms.
            else:
                tasks.append(request(text, timestamp_ms(record.get("timestamp")), turn))
                previous_source = event
    return tasks, status


class CodexSessions:
    def __init__(self, home):
        self.home = home
        self.rollouts = {}

    def read_rollout(self, path, projected, offsets):
        stat = path.stat()
        with path.open("rb") as stream:
            try:
                header = json.loads(stream.readline())
            except ValueError:
                return None
            if header.get("type") != "session_meta":
                return None
            meta = header["payload"]
            thread = meta["id"]
            start = offsets.get(thread, 0)
            after_projection = stream.tell() <= start <= stat.st_size
            turn = projected[thread][-1]["turn"] if after_projection and projected[thread] else None
            signature = (stat.st_ino, stat.st_mtime_ns, stat.st_size, start, turn)
            cached = self.rollouts.get(path)
            if cached and cached[0] == signature:
                return cached[1]
            if after_projection:
                stream.seek(start)
            tasks, status = rollout_tasks(stream, turn)
        result = meta, tasks, status, after_projection, stat.st_mtime_ns // 1_000_000
        self.rollouts[path] = signature, result
        return result

    def scan(self):
        threads, roots = {}, set()
        with database(self.home, "state") as db:
            if db is not None:
                db.row_factory = sqlite3.Row
                threads = {row["id"]: dict(row) for row in db.execute("SELECT * FROM threads")}
                tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
                if "project_roots" in tables:
                    roots = {Path(row[0]).expanduser().resolve() for row in db.execute("SELECT path FROM project_roots")}

        projected, offsets = projected_tasks(self.home)
        archive = self.home / "archived_sessions"
        indexed_paths = {key: Path(t["rollout_path"]).expanduser().resolve()
                         for key, t in threads.items() if t.get("rollout_path")}
        paths = {p.resolve() for folder in (self.home / "sessions", archive) for p in folder.rglob("*.jsonl")}
        paths.update(path for path in indexed_paths.values() if path.is_file())
        logs = {}
        for path in sorted(paths):
            try:
                result = self.read_rollout(path, projected, offsets)
            except FileNotFoundError:  # A rollout can move to the archive during a scan.
                continue
            if result:
                thread = result[0]["id"]
                rank = (indexed_paths.get(thread) == path, result[-1])
                if thread not in logs or rank > logs[thread][0]:
                    logs[thread] = (rank, archive in path.parents, result)
        self.rollouts = {path: entry for path, entry in self.rollouts.items() if path in paths}

        names = {entry["id"]: entry for entry in json_lines(self.home / "session_index.jsonl")}
        history = defaultdict(list)
        for entry in json_lines(self.home / "history.jsonl"):
            history[entry["session_id"]].append(request(entry["text"], entry["ts"] * 1_000))
        goals = defaultdict(list)
        with database(self.home, "goals") as db:
            if db is not None:
                for thread, text, status, created, updated in db.execute("""
                    SELECT thread_id, objective, status, created_at_ms, updated_at_ms FROM thread_goals
                """):
                    goals[thread].append({"text": text, "kind": "goal", "status": status,
                                          "created_at": created, "updated_at": updated})

        sessions = {}
        for thread in threads.keys() | projected.keys() | logs.keys() | history.keys() | goals.keys():
            indexed = threads.get(thread, {})
            name = names.get(thread, {})
            tasks = projected.get(thread, [])
            meta, archived, modified = {}, indexed.get("archived", False), 0
            if thread in logs:
                _, moved, (meta, messages, statuses, after_projection, modified) = logs[thread]
                archived = archived or moved
                covered = {task["turn"] for task in tasks if task["turn"]}
                tasks = [*tasks, *(msg for msg in messages if after_projection or msg["turn"] not in covered)]
                tasks = [dict(task, status=statuses[task["turn"]][0],
                              updated_at=max(task["updated_at"], statuses[task["turn"]][1]))
                         if task["turn"] in statuses else task for task in tasks]
            if not tasks:
                tasks = history.get(thread, [])
            if not tasks and indexed.get("first_user_message"):
                tasks = [request(indexed["first_user_message"], indexed.get("created_at_ms") or 0)]
            tasks = sorted([*tasks, *goals.get(thread, [])], key=lambda task: task["created_at"])
            if not tasks:
                continue
            title = (indexed.get("name") or name.get("thread_name") or indexed.get("title")
                     or tasks[0]["text"].split("\n", 1)[0][:100])
            cwd = indexed.get("cwd") or meta.get("cwd")
            updated = max(modified, indexed.get("updated_at_ms") or (indexed.get("updated_at") or 0) * 1_000,
                          timestamp_ms(name.get("updated_at")), *(task["updated_at"] for task in tasks))
            sessions[thread] = {"id": thread, "title": title, "path": str(Path(cwd).resolve()) if cwd else None,
                                "archived": bool(archived), "updated_at": updated, "task_count": len(tasks),
                                "tasks": tasks}
        return sessions, roots


class Workspace:
    scan_seconds = 15

    def __init__(self, project, roots=()):
        self.project = project.resolve()
        self.roots = tuple(path.expanduser().resolve() for path in roots)
        self.codex = CodexSessions(Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve())
        self.lock = Lock()
        self.scanned_at = float("-inf")
        self.catalog = None

    def scan(self, *, force=False):
        with self.lock:
            if not force and monotonic() - self.scanned_at < self.scan_seconds:
                return self.catalog
            sessions, registered = self.codex.scan()
            session_folders = {Path(s["path"]) for s in sessions.values() if s["path"]}
            locations = {self.project, *registered, *session_folders}
            known = {parent for path in locations for parent in (path, *path.parents)}
            roots = sorted(set(self.roots) or {Path.home().resolve(), self.project, *registered},
                           key=lambda p: (len(p.parts), str(p)))
            scan_roots = [p for p in roots if not any(parent in p.parents for parent in roots)]
            projects, reports = scan_projects(scan_roots, known)
            projects.update(registered)
            for path in sorted(session_folders, key=lambda p: len(p.parts)):
                if path not in projects and not projects.intersection(path.parents):
                    projects.add(path)

            folders = {}

            def folder_for(path):
                key = str(path)
                anchor = next((root for root in scan_roots if root == path or root in path.parents), Path(path.anchor))
                while str(path) not in folders:
                    parent = str(path.parent) if path != anchor else None
                    folders[str(path)] = {"path": str(path), "parent": parent, "name": path.name or str(path),
                                          "project": path in projects, "reports": [], "sessions": []}
                    if parent is None:
                        break
                    path = path.parent
                return folders[key]

            for path in sorted(projects):
                folder_for(path)
            for path, source in sorted(reports.items()):
                folder = folder_for(path.parent if path.name == "report" else path)
                folder["reports"].append({"title": source.title, "url": source.url, "live": source.live})
            unassigned = []
            for session in sorted(sessions.values(), key=lambda s: (-s["updated_at"], s["id"])):
                summary = {key: value for key, value in session.items() if key != "tasks"}
                group = folder_for(Path(session["path"]))["sessions"] if session["path"] else unassigned
                group.append(summary)

            current = reports.get(self.project / "report")
            view = {"folders": sorted(folders.values(), key=lambda f: f["path"].casefold()), "unassigned": unassigned,
                    "project_count": len(projects), "report_count": len(reports), "session_count": len(sessions),
                    "task_count": sum(s["task_count"] for s in sessions.values()),
                    "current_report": current.url if current else None}
            self.catalog = {"view": view, "sessions": sessions, "reports": {str(p): r for p, r in reports.items()}}
            self.scanned_at = monotonic()
            return self.catalog
