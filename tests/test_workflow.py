import asyncio
import hashlib
import hmac
import json
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo
from types import SimpleNamespace

import zstandard

from wechat_export.config import load_config, write_private, expand_user
from wechat_export.keys import candidates, verify
from wechat_export.refresh import refresh, read_keys
from wechat_export.store import Store, date_bound, table_name


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = {"source": self.root / "db_storage", "keys": self.root / "keys.json",
                    "decrypted": self.root / "decrypted", "exports": self.root / "exports",
                    "sqlcipher": "sqlcipher", "timezone": ZoneInfo("Asia/Shanghai")}
        self.chat = "demo-room@chatroom"
        self.stamp = int(datetime(2025, 1, 2, tzinfo=self.cfg["timezone"]).timestamp())
        for i in range(2):
            path = self.cfg["decrypted"] / "message" / f"message_{i}.db"
            path.parent.mkdir(parents=True, exist_ok=True)
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE Name2Id(user_name TEXT)")
                db.executemany("INSERT INTO Name2Id VALUES (?)", [(self.chat,), ("demo-author",)])
                db.execute(f"CREATE TABLE [{table_name(self.chat)}](local_id INTEGER,local_type INTEGER,create_time INTEGER,real_sender_id INTEGER,message_content BLOB)")
                content = "ordinary text" if i == 0 else "compressed needle"
                blob = zstandard.ZstdCompressor().compress(content.encode())
                db.execute(f"INSERT INTO [{table_name(self.chat)}] VALUES (?,?,?,?,?)", (i, 1, self.stamp + i, 2, blob))
        contact = self.cfg["decrypted"] / "contact" / "contact.db"
        contact.parent.mkdir()
        with sqlite3.connect(contact) as db:
            db.execute("CREATE TABLE contact(username TEXT,remark TEXT,nick_name TEXT)")
            db.executemany("INSERT INTO contact VALUES (?,?,?)", [(self.chat, "Demo Room", ""), ("demo-author", "Demo Author", "")])
        (self.cfg["decrypted"] / ".wechat-export-managed").write_text("wechat-export-v1\n")

    def tearDown(self):
        self.tmp.cleanup()

    def add_message(self, kind, content, stamp=None):
        with sqlite3.connect(self.cfg["decrypted"] / "message/message_1.db") as db:
            lid = db.execute(f"SELECT max(local_id)+1 FROM [{table_name(self.chat)}]").fetchone()[0]
            db.execute(f"INSERT INTO [{table_name(self.chat)}] VALUES (?,?,?,?,?)", (lid, kind, stamp if stamp is not None else self.stamp + 2, 2, content))

    def test_cross_shard_search_and_export(self):
        store = Store(self.cfg)
        self.assertEqual(store.chats()[0]["count"], 2)
        self.assertEqual(len(store.search("needle")), 1)
        result = store.export("Demo Room", "2025-01-02", "2025-01-02")
        self.assertEqual(result["count"], 2)
        self.assertIn("Demo Author", Path(result["markdown"]).read_text())
        self.assertEqual(Path(result["json"]).stat().st_mode & 0o777, 0o600)
        self.assertNotEqual(result["json"], store.export(self.chat)["json"])

    def test_reply_and_original_xml_preserved(self):
        xml = "<msg><appmsg><title>reply body</title><refermsg><displayname>Quoted Author</displayname><content>quoted words</content></refermsg></appmsg></msg>"
        self.add_message((57 << 32) | 49, xml)
        record = Store(self.cfg).messages(self.chat)[-1]
        self.assertEqual(record["sender"], "Demo Author")
        self.assertIn("Quoted Author", record["content"])
        self.assertEqual(record["original_content"], xml)

    def test_inclusive_day_and_exact_timestamp(self):
        self.add_message(1, "following day", self.stamp + 86400)
        store = Store(self.cfg)
        self.assertEqual(len(store.messages(self.chat, "2025-01-02", "2025-01-02")), 2)
        self.assertEqual(len(store.messages(self.chat, end="2025-01-02 00:00:00")), 1)
        self.assertEqual(len(store.messages(self.chat, limit=1)), 1)
        with self.assertRaises(ValueError):
            store.messages(self.chat, "2025-01-04", "2025-01-02")

    def test_unknown_chat_and_bad_limit_fail(self):
        store = Store(self.cfg)
        with self.assertRaises(ValueError):
            store.resolve("missing")
        with self.assertRaises(ValueError):
            store.search("text", 0)

    def test_attachment_collision_is_explicit(self):
        self.cfg["attachments"] = self.root / "attachments"
        for folder in ("one", "two"):
            parent = self.cfg["attachments"] / folder
            parent.mkdir(parents=True)
            (parent / "demo.txt").write_text("synthetic")
        self.add_message((6 << 32) | 49, "<msg><appmsg><title>demo.txt</title></appmsg></msg>")
        record = Store(self.cfg).messages(self.chat)[-1]
        self.assertEqual(len(record["attachment_candidates"]), 2)
        self.assertIn("ambiguous", record["content"])

    def test_search_filters_and_same_day_files(self):
        store = Store(self.cfg)
        self.assertEqual(len(store.search("needle", sender="Demo Author", kind="text", chat=self.chat)), 1)
        self.assertFalse(store.search("needle", end="2025-01-02 00:00:00"))
        self.assertFalse(store.search("needle", sender="other"))
        a = store.export(self.chat, end="2025-01-02 00:00:00")
        b = store.export(self.chat, start="2025-01-02 00:00:01")
        self.assertNotEqual(a["markdown"], b["markdown"])
        self.assertIn("ordinary text", Path(a["markdown"]).read_text())
        self.assertIn("compressed needle", Path(b["markdown"]).read_text())

    def test_alias_and_dedup(self):
        self.cfg["aliases"] = {"old title": self.chat}
        store = Store(self.cfg)
        self.assertEqual(store.resolve("old title"), self.chat)
        store.names["other"] = "Demo Room"
        store.locations["other"] = []
        with self.assertRaises(ValueError):
            store.resolve("Demo Room")
        for path in store.dbs:
            with sqlite3.connect(path) as db:
                db.execute(f"ALTER TABLE [{table_name(self.chat)}] ADD COLUMN server_id INTEGER DEFAULT 22")
        self.assertEqual(len(store.messages(self.chat)), 1)

    def test_context_and_text_attachment(self):
        from fastmcp import Client
        from wechat_export.archive import interface_report, status
        from wechat_export.mcp_server import build_server
        root = self.root / "files"
        root.mkdir()
        (root / "demo.txt").write_text("synthetic document")
        self.cfg["attachments"] = root
        self.add_message((6 << 32) | 49, "<msg><appmsg><title>demo.txt</title></appmsg></msg>")
        self.add_message((6 << 32) | 49, "<msg><appmsg><title>missing.pdf</title></appmsg></msg>")

        async def call():
            async with Client(build_server(self.cfg)) as client:
                res = await client.call_tool("list_attachments", {"chat": self.chat})
                key = res.data["items"][0]["key"]
                self.assertEqual(res.data["items"][0]["status_reason"], "来自本地微信文件缓存")
                missing = next(item for item in res.data["items"] if item["status"] == "unavailable")
                self.assertEqual(missing["reason"], "not_cached")
                self.assertNotEqual(key, missing["key"])
                detail = await client.call_tool("get_attachment", {"chat": self.chat, "key": missing["key"]})
                self.assertIn("not_cached", detail.content[0].text)
                result = await client.call_tool("get_attachment", {"chat": self.chat, "key": key,
                                                                   "include_content": True})
                self.assertIn("synthetic document", result.content[0].text)
                ctx = await client.call_tool("get_messages", {"chat": self.chat, "around": key, "context": 1})
                self.assertEqual(len(ctx.data["messages"]), 3)
        asyncio.run(call())
        self.assertEqual(status(self.cfg)["interface"], interface_report())

    def test_status_exposes_partial_snapshot_warning(self):
        (self.cfg["decrypted"] / "refresh.json").write_text(json.dumps({"state": "partial"}))
        from wechat_export.archive import status
        report = status(self.cfg)
        self.assertEqual(report["interface"]["expected_tool_count"], 8)
        self.assertTrue(report["warnings"])

    def test_compressed_group_file_prefix_preserves_original_and_matches_cache(self):
        root = self.root / "files"
        root.mkdir()
        self.cfg["attachments"] = root
        xml = "demo-sender:\n<msg><appmsg><title>demo.txt</title><type>6</type></appmsg></msg>"
        self.add_message((6 << 32) | 49, zstandard.ZstdCompressor().compress(xml.encode()))
        (root / "demo.txt").write_text("example")
        store = Store(self.cfg)
        row = store.messages(self.chat)[-1]
        self.assertEqual(row["original_content"], xml)
        self.assertEqual(row["kind"], "file")
        self.assertEqual(store.files(self.chat, row)[0]["status"], "local")
        row.update(source="archive", archive_id=10, attachment_candidates=[])
        with patch("wechat_export.archive.assets", return_value=[{"role": "file", "status": "missing"}]):
            self.assertEqual(store.files(self.chat, row)[0]["status"], "local")
        self.assertEqual(row["original_content"], xml)

    def test_empty_search_and_export_preserve_coverage_warning(self):
        from fastmcp import Client
        from wechat_export.mcp_server import build_server
        (self.cfg["decrypted"] / "refresh.json").write_text(json.dumps({"state": "partial"}))
        result = Store(self.cfg).export(self.chat, start="2025-01-05")
        self.assertEqual(result["count"], 0)
        self.assertIn("搜索无结果", Path(result["markdown"]).read_text())
        self.assertTrue(json.loads(Path(result["json"]).read_text())["sync"]["warnings"])
        config = self.root / "cli.json"
        config.write_text(json.dumps({k: str(v) for k, v in self.cfg.items()}))
        cli = subprocess.run([sys.executable, "-m", "wechat_export", "--config", str(config),
                              "search", "notpresent"], capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(cli.stdout), [])
        self.assertIn("搜索无结果", cli.stderr)

        async def run():
            async with Client(build_server(self.cfg)) as client:
                result = await client.call_tool("search_messages", {"keyword": "notpresent"})
                self.assertEqual(result.structured_content["result"], [])
                self.assertIn("搜索无结果", result.content[0].text)
        asyncio.run(run())

    def test_cli_can_reconnect_to_missing_read_tools(self):
        config = self.root / "cli.json"
        config.write_text(json.dumps({k: str(v) for k, v in self.cfg.items()}))
        def call(*args):
            cli = subprocess.run([sys.executable, "-m", "wechat_export", "--config", str(config), *args],
                                 capture_output=True, text=True)
            self.assertEqual(cli.returncode, 0, cli.stderr)
            return json.loads(cli.stdout)
        probe = call("doctor", "--mcp")["connection"]
        self.assertTrue(probe["status_matches"])
        self.assertEqual(len(probe["tools"]), 8)
        data = call("read", "get_messages", json.dumps({"chat": self.chat}))
        self.assertEqual(data["count"], 2)

    def test_failed_refresh_keeps_previous_snapshot(self):
        self.cfg["source"].mkdir()
        path = self.cfg["source"] / "message/message_0.db"
        path.parent.mkdir()
        path.write_bytes(b"not an encrypted database")
        self.cfg["keys"].write_text(json.dumps({"message/message_0.db": "11" * 32}))
        with patch("wechat_export.refresh.subprocess.run", return_value=subprocess.CompletedProcess([], 1, "", "secret should never appear")):
            with self.assertRaisesRegex(RuntimeError, "Decryption failed"):
                refresh(self.cfg)
        self.assertEqual(len(Store(self.cfg).messages(self.chat)), 2)

    def test_key_path_traversal_rejected(self):
        self.cfg["keys"].write_text(json.dumps({"../escape.db": "11" * 32}))
        with self.assertRaises(ValueError):
            read_keys(self.cfg["keys"])

    def test_output_ancestor_cannot_replace_source(self):
        self.cfg["decrypted"] = self.root
        with self.assertRaisesRegex(ValueError, "overlap"):
            refresh(self.cfg)
        self.assertTrue(self.root.is_dir())

    def test_unmanaged_output_cannot_be_replaced(self):
        (self.cfg["decrypted"] / ".wechat-export-managed").unlink()
        with self.assertRaisesRegex(ValueError, "not managed"):
            refresh(self.cfg)
        self.assertEqual(len(Store(self.cfg).messages(self.chat)), 2)

    def test_cli_end_to_end(self):
        cfg = {k: str(v) for k, v in self.cfg.items()}
        config = self.root / "config.json"
        config.write_text(json.dumps(cfg))
        output = subprocess.run([sys.executable, "-m", "wechat_export", "--config", str(config), "export", "--all"], capture_output=True, text=True)
        self.assertEqual(output.returncode, 0, output.stderr)
        self.assertEqual(json.loads(output.stdout)[0]["count"], 2)

    def test_mcp_actual_client(self):
        from fastmcp import Client
        from wechat_export.mcp_server import build_server
        async def run():
            async with Client(build_server(self.cfg)) as client:
                names = {tool.name for tool in await client.list_tools()}
                self.assertEqual(names, {"list_chats", "search_messages", "refresh", "export_conversation",
                                         "get_messages", "status", "list_attachments", "get_attachment"})
                result = await client.call_tool("export_conversation", {"chat": self.chat})
                self.assertFalse(result.is_error)
                self.assertIn('"count":2', result.content[0].text.replace(" ", ""))
        asyncio.run(run())

    def test_mcp_stdio_transport(self):
        from fastmcp import Client
        from fastmcp.client.transports import StdioTransport
        config = self.root / "stdio-config.json"
        config.write_text(json.dumps({k: str(v) for k, v in self.cfg.items()}))
        transport = StdioTransport(command=sys.executable,
            args=["-m", "wechat_export.mcp_server", "--config", str(config)])
        async def run():
            async with Client(transport) as client:
                result = await client.call_tool("search_messages", {"keyword": "needle"})
                self.assertFalse(result.is_error)
                self.assertIn("compressed needle", result.content[0].text)
        asyncio.run(run())

    @unittest.skipUnless(shutil.which("sqlcipher"), "SQLCipher CLI is optional for synthetic suite")
    def test_real_sqlcipher_roundtrip(self):
        version = subprocess.run(["sqlcipher", "--version"], capture_output=True, text=True)
        self.cfg["source"].mkdir()
        source = self.cfg["decrypted"] / "message/message_0.db"
        encrypted = self.cfg["source"] / "message/message_0.db"
        encrypted.parent.mkdir()
        key = "37" * 32
        sql = f"ATTACH DATABASE '{encrypted}' AS enc KEY \"x'{key}'\"; SELECT sqlcipher_export('enc'); DETACH DATABASE enc;"
        encrypted_run = subprocess.run(["sqlcipher", str(source)], input=sql, text=True, capture_output=True)
        self.assertEqual(encrypted_run.returncode, 0, encrypted_run.stderr)
        self.cfg["keys"].write_text(json.dumps({"message/message_0.db": key}))
        self.assertEqual(refresh(self.cfg), {"refreshed": 1})
        self.assertEqual(Store(self.cfg).export(self.chat)["count"], 1)


class KeyTest(unittest.TestCase):
    def test_sudo_config_uses_invoking_users_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            account = SimpleNamespace(pw_uid=12345, pw_gid=12346, pw_dir=str(root))
            (root / "config.json").write_text(json.dumps({
                "source": "~/source/db_storage", "keys": "~/state/keys.json",
                "decrypted": "~/state/decrypted", "exports": "~/state/exports",
                "attachments": "~/source/msg/file"}))
            with patch("wechat_export.config.os.geteuid", return_value=0), \
                 patch.dict(os.environ, {"SUDO_UID": "12345"}), \
                 patch("pwd.getpwuid", return_value=account):
                cfg = load_config("~/config.json")
                self.assertEqual(cfg["keys"], root / "state/keys.json")
                self.assertEqual(cfg["source"], root / "source/db_storage")
                self.assertEqual(cfg["attachments"], root / "source/msg/file")

    def test_sudo_handoff_changes_only_new_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = root / "new" / "nested" / "keys.json"
            with patch("wechat_export.config.os.chown") as chown, \
                 patch("wechat_export.config.os.fchown") as fchown:
                write_private(output, "synthetic", owner=(12345, 12346))
                self.assertEqual([call.args[0] for call in chown.call_args_list],
                                 [root / "new", root / "new/nested"])
                self.assertEqual(fchown.call_args.args[1:], (12345, 12346))
                self.assertEqual(output.stat().st_mode & 0o777, 0o600)
                with self.assertRaises(FileExistsError):
                    write_private(output, "replacement", owner=(12345, 12346))
                self.assertEqual(output.read_text(), "synthetic")

    def test_unprivileged_process_ignores_spurious_sudo_uid(self):
        with patch("wechat_export.config.os.geteuid", return_value=12345), \
             patch.dict(os.environ, {"SUDO_UID": "54321"}), \
             patch("wechat_export.config.Path.home", return_value=Path("/synthetic/normal-home")):
            self.assertEqual(expand_user("~/keys.json"), Path("/synthetic/normal-home/keys.json"))

    def test_ascii_and_raw_candidate_verification(self):
        key, salt = bytes(range(32)), bytes(range(16))
        page = salt + bytes((i % 251 for i in range(4016)))
        mac = hashlib.pbkdf2_hmac("sha512", key, bytes(b ^ 0x3A for b in salt), 2, 32)
        page += hmac.new(mac, page[16:] + struct.pack("<I", 1), hashlib.sha512).digest()
        self.assertTrue(verify(key, page))
        self.assertFalse(verify(bytes(32), page))
        self.assertEqual(candidates(b"x'" + key.hex().encode() + salt.hex().encode() + b"'", page), key)
        self.assertEqual(candidates(b"p" * 40 + key + b"p" * 5 + salt, page, raw=True, window=64), key)


if __name__ == "__main__":
    unittest.main()
