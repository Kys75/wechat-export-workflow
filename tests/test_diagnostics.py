import asyncio
import hashlib
import json
import sqlite3
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

from wechat_export import archive
from wechat_export.mcp_server import checked_server
from wechat_export.store import table_name


class DiagnosticsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.group = "example@chatroom"
        self.cfg = {"archive": root / "vault", "source": root / "demo/db_storage",
                    "decrypted": root / "old", "timezone": ZoneInfo("Asia/Shanghai"),
                    "archive_chats": [self.group], "backup_target": "test"}
        self.cfg["archive"].mkdir()
        self.media = self.cfg["archive"] / "media"
        self.media.mkdir()
        (self.media / "one").write_bytes(b"original")
        (self.media / "two").write_bytes(b"retained")
        self.report = self.cfg["archive"] / "wechat-status.json"
        self.report.write_text(json.dumps({"state": "partial", "snapshot_shards": ["message_1.db"],
                                          "legacy_cache": ["message_0.db"], "unavailable": ["message_2.db"]}))
        self.db = archive.archive_db(self.cfg)
        with sqlite3.connect(self.db) as db:
            db.executescript("""
                CREATE TABLE sources(platform, account);
                INSERT INTO sources VALUES ('wechat','demo');
                CREATE TABLE sync_scope(mode);
                INSERT INTO sync_scope VALUES ('selected');
                CREATE TABLE sync_scope_chats(chat,mark);
                INSERT INTO sync_scope_chats VALUES ('example@chatroom','include');
                CREATE TABLE sync_scope_kinds(kind);
                CREATE TABLE messages(chat,origin,time);
                INSERT INTO messages VALUES ('example@chatroom','message_1.db',200);
                CREATE TABLE attachments(message_id,role,status,rel_path,sha256);
                INSERT INTO attachments VALUES (2,'file','missing',NULL,NULL),(3,'image','pending',NULL,NULL);
                CREATE TABLE backups(name,dir,config);
            """)
            db.execute("INSERT INTO backups VALUES ('test',?,'sensitive')", (str(root),))
            db.execute("INSERT INTO attachments VALUES (1,'image','stored','media/one',?)",
                       (hashlib.sha256(b"original").hexdigest(),))
        for base, n in [(self.cfg["source"], 1), (self.cfg["source"], 2), (archive.plain(self.cfg), 1)]:
            (base / "message").mkdir(parents=True, exist_ok=True)
            (base / f"message/message_{n}.db").touch()
        old = self.cfg["decrypted"] / "message"
        old.mkdir(parents=True)
        with sqlite3.connect(old / "message_0.db") as db:
            for group, stamp in [(self.group, 100), ("other", 1)]:
                table = table_name(group)
                db.execute(f"CREATE TABLE [{table}](create_time)")
                db.execute(f"INSERT INTO [{table}] VALUES (?)", (stamp,))

    def test_coverage_uses_only_allowed_groups(self):
        data = archive.status(self.cfg)
        old, current, missing = data["coverage"]["shards"]
        self.assertEqual(old["messages"], 1)
        self.assertEqual(old["first"], "1970-01-01T08:01:40+08:00")
        self.assertEqual(current["state"], "snapshot")
        self.assertEqual(data["messages"], 1)
        self.assertIsNone(missing["messages"])
        self.assertIsNone(missing["first"])
        self.assertEqual(data["coverage"]["unavailable"], ["message_2.db"])
        self.assertTrue(data["backup"]["same_filesystem"])
        self.assertNotIn("sensitive", json.dumps(data))
        self.assertNotIn(str(self.db.parent.parent), json.dumps(data))
        self.report.unlink()
        self.assertEqual(archive.status(self.cfg)["last_sync"]["state"], "unknown")

    def test_deep_check_detects_corruption_and_keeps_orphan(self):
        media = archive.status(self.cfg)["media"]
        self.assertNotIn("verification", media)
        self.assertEqual(media["orphaned"], 1)
        verification = archive.status(self.cfg, verify=True)["media"]["verification"]
        self.assertEqual(verification, {"valid": 1, "invalid": 0, "orphan_paths": ["media/two"]})
        (self.media / "one").write_bytes(b"changed")
        self.assertEqual(archive.status(self.cfg, verify=True)["media"]["verification"]["invalid"], 1)
        self.assertEqual((self.media / "two").read_bytes(), b"retained")

    def test_rescan_skips_upgrades_and_records_remaining(self):
        def simulate(args):
            if args[0] == "media":
                with sqlite3.connect(self.db) as db:
                    db.execute("UPDATE attachments SET status='stored' WHERE message_id=2")
            return "3 new,"
        run = Mock(side_effect=simulate)
        with patch.object(archive, "adapter", return_value=nullcontext(run)):
            result = archive.sync(self.cfg, rescan=True)
        calls = [c.args[0] for c in run.call_args_list]
        self.assertIn("--no-media", calls[0])
        self.assertEqual(calls[1], ["media", "sync", "--rescan"])
        self.assertEqual(calls[2], ["backup", "run", "test"])
        self.assertEqual(result["rescan"]["still_unresolved"], 1)
        self.assertEqual(result["rescan"]["remaining"], {"pending": 1})
        self.assertEqual(result["unavailable"], ["message_2.db"])
        self.assertEqual(result["new"], 3)

    def test_retry_error_keeps_previous_coverage(self):
        run = Mock(side_effect=["0 new,", RuntimeError("sensitive")])
        with patch.object(archive, "adapter", return_value=nullcontext(run)):
            with self.assertRaises(RuntimeError):
                archive.sync(self.cfg, rescan=True)
        report = json.loads(self.report.read_text())
        self.assertEqual(report["state"], "failed")
        self.assertEqual(report["unavailable"], ["message_2.db"])
        self.assertEqual(report["rescan"]["state"], "unconfirmed")
        self.assertEqual(report["rescan"]["reason"], "media_failed")
        self.assertNotIn("sensitive", self.report.read_text())

    def test_mcp_reloads_incomplete_catalog_and_refuses_persistent_loss(self):
        incomplete = Mock(get_tools=AsyncMock(return_value=archive.EXPECTED_MCP_TOOLS[:4]))
        complete = Mock(get_tools=AsyncMock(return_value=archive.EXPECTED_MCP_TOOLS))
        with patch("wechat_export.mcp_server.build_server", side_effect=[incomplete, complete]):
            self.assertIs(asyncio.run(checked_server({})), complete)
        with patch("wechat_export.mcp_server.build_server", return_value=incomplete) as build:
            with self.assertRaisesRegex(RuntimeError, "incomplete"):
                asyncio.run(checked_server({}))
            self.assertEqual(build.call_count, 2)
