"""Regression tests for nested report discovery and Codex data sources."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/report/scripts"))
from report import page, write_json, write_text
from workspace import Workspace


STAMP = "2026-06-20T12:00:00Z"


def event(kind, **payload):
    return json.dumps({"timestamp": STAMP, "type": kind, "payload": payload}, ensure_ascii=False) + "\n"


def user_message(text):
    return event("response_item", type="message", role="user", content=[{"type": "input_text", "text": text}])


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix="report-workspace-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.projects = self.root / "projects"
        self.codex = self.root / "codex"
        self.codex.mkdir()
        environment = patch.dict(os.environ, {"CODEX_HOME": str(self.codex)})
        environment.start()
        self.addCleanup(environment.stop)
        self.workspace = Workspace(self.projects, [self.projects])

    def test_nested_projects_and_detached_overviews_keep_their_folder_paths(self):
        project = self.projects.joinpath(*(f"level-{i}" for i in range(12)), "实验 #1")
        write_text(project / ".git", "gitdir: elsewhere\n")
        write_text(self.projects / "standalone" / "pyproject.toml", "[project]\nname = 'standalone'\n")
        write_json(project / "report/data/project.json", {"title": "当前实验"})
        archive = project / "2025/归档/复现实验"
        snapshot = {"project": {"title": "旧版实验"}, "stages": [], "updated_at": None}
        write_text(archive / "index.html", page(snapshot))
        write_text(archive / "stages/first/index.html", page(snapshot, "first"))

        catalog = self.workspace.scan()
        view = catalog["view"]
        self.assertEqual(view["project_count"], 2)
        self.assertEqual(view["report_count"], 2)
        folders = {Path(folder["path"]): folder for folder in view["folders"]}
        self.assertEqual(folders[project]["reports"][0]["title"], "当前实验")
        for ancestor in (archive, *archive.parents):
            if ancestor == self.projects:
                self.assertIsNone(folders[ancestor]["parent"])
                break
            self.assertEqual(folders[ancestor]["parent"], str(ancestor.parent))
        self.assertFalse(folders[archive]["reports"][0]["live"])
        self.assertIn("%20%231", folders[archive]["reports"][0]["url"])

        write_text(project / "later" / ".git", "gitdir: elsewhere\n")
        self.assertEqual(self.workspace.scan(force=True)["view"]["project_count"], 3)

    def test_projected_history_and_live_tail_include_user_turns_and_goals(self):
        project = self.projects / "device" / "project"
        rollout = self.codex / "sessions/2026/live.jsonl"
        prefix = (event("session_meta", id="desktop", cwd=str(project))
                  + event("event_msg", type="task_started", turn_id="first") + user_message("已投影的请求"))
        write_text(rollout, prefix)
        with closing(sqlite3.connect(self.codex / "thread_history_1.sqlite")) as db, db:
            db.executescript("""
                CREATE TABLE thread_history_projection_state (thread_id TEXT, next_rollout_byte_offset INTEGER);
                CREATE TABLE thread_turns (thread_id TEXT, turn_id TEXT, status TEXT, completed_at INTEGER);
                CREATE TABLE thread_items (thread_id TEXT, turn_id TEXT, created_at_ms INTEGER, item_json TEXT,
                                           item_type TEXT, rollout_ordinal INTEGER);
            """)
            db.execute("INSERT INTO thread_history_projection_state VALUES ('desktop', ?)", (len(prefix.encode()),))
            for thread in ("desktop", "database-only"):
                body = json.dumps({"content": [{"type": "text", "text": "已投影的请求"}]})
                db.execute("INSERT INTO thread_turns VALUES (?, 'first', 'inProgress', NULL)", (thread,))
                db.execute("INSERT INTO thread_items VALUES (?, 'first', 1781956798000, ?, 'userMessage', 1)",
                           (thread, body))
        with closing(sqlite3.connect(self.codex / "goals_1.sqlite")) as db, db:
            db.execute("""CREATE TABLE thread_goals (thread_id TEXT, objective TEXT, status TEXT,
                                                      created_at_ms INTEGER, updated_at_ms INTEGER)""")
            db.execute("INSERT INTO thread_goals VALUES ('desktop', '完成测试目标', 'active', 1781956799000, 1781956801000)")

        second = user_message("还在写入的请求")
        with rollout.open("a", encoding="utf-8") as stream:
            stream.write(event("event_msg", type="task_complete", turn_id="first")
                         + event("event_msg", type="task_started", turn_id="second") + second[:-4])
        catalog = self.workspace.scan()
        history = catalog["sessions"]["desktop"]["tasks"]
        self.assertEqual([(task["kind"], task["status"]) for task in history],
                         [("request", "completed"), ("goal", "active")])
        self.assertEqual(catalog["view"]["unassigned"][0]["id"], "database-only")
        self.assertNotIn("tasks", catalog["view"]["unassigned"][0])

        with rollout.open("a", encoding="utf-8") as stream:
            stream.write(second[-4:])
        session = self.workspace.scan(force=True)["sessions"]["desktop"]
        self.assertEqual(session["task_count"], 3)
        self.assertEqual(session["tasks"][-1]["text"], "还在写入的请求")
        self.assertEqual(session["tasks"][-1]["status"], "inProgress")

    def test_archived_rollout_merges_legacy_mirrors_and_keeps_real_repeats(self):
        project = self.projects / "repo"
        text = "重复的任务"
        write_text(self.codex / "archived_sessions/old.jsonl",
                   event("session_meta", id="archived", cwd=str(project))
                   + event("event_msg", type="task_started", turn_id="turn")
                   + 2 * (user_message(text) + event("event_msg", type="user_message", message=text))
                   + event("event_msg", type="turn_aborted", turn_id="turn"))
        write_text(self.codex / "session_index.jsonl", json.dumps({"id": "archived", "thread_name": "历史会话"}) + "\n")
        write_text(self.codex / "history.jsonl", json.dumps({"session_id": "cli", "text": "仅存 CLI 历史", "ts": 1}) + "\n")
        catalog = self.workspace.scan()
        archived = catalog["sessions"]["archived"]
        self.assertTrue(archived["archived"])
        self.assertEqual(archived["title"], "历史会话")
        self.assertEqual([(task["text"], task["status"]) for task in archived["tasks"]], [(text, "interrupted")] * 2)
        self.assertEqual(catalog["sessions"]["cli"]["tasks"][0]["text"], "仅存 CLI 历史")


if __name__ == "__main__":
    unittest.main()
