"""On-demand access to an explicitly scoped, preconfigured ChatVault."""
from contextlib import contextmanager
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from .config import write_private
from .store import connect


def archive_db(cfg):
    return cfg["archive"] / "vault.sqlite"


def allowed(cfg):
    chats = cfg.get("archive_chats", [])
    if not chats or any(not c.endswith("@chatroom") for c in chats):
        raise ValueError("Set an explicit group-only archive allowlist")
    return set(chats)


def check_scope(cfg):
    with connect(archive_db(cfg)) as db:
        sources = db.execute("SELECT platform, account FROM sources").fetchall()
        modes = db.execute("SELECT mode FROM sync_scope").fetchall()
        groups = {r[0] for r in db.execute("SELECT chat FROM sync_scope_chats WHERE mark='include'")}
        existing = {r[0] for r in db.execute("SELECT DISTINCT chat FROM messages")}
        if (sources != [("wechat", cfg["source"].parent.name)] or modes != [("selected",)]
                or db.execute("SELECT count(*) FROM sync_scope_kinds").fetchone()[0]
                or groups != allowed(cfg) or existing - groups):
            raise ValueError("ChatVault account, history or scope differs from the configured group list")


def plain(cfg):
    return cfg["archive"] / "sources" / "wechat" / cfg["source"].parent.name / "plain"


def status(cfg):
    if not cfg.get("archive"):
        p = cfg["decrypted"] / "refresh.json"
        return {"archive": False, "snapshot": json.loads(p.read_text()) if p.is_file() else None}
    check_scope(cfg)
    report = cfg["archive"] / "wechat-status.json"
    with connect(archive_db(cfg)) as db:
        return {"archive": True, "groups": len(allowed(cfg)),
                "messages": db.execute("SELECT count(*) FROM messages").fetchone()[0],
                "media": dict(db.execute("SELECT status,count(*) FROM attachments GROUP BY status")),
                "last_sync": json.loads(report.read_text()) if report.is_file() else None}


def sync(cfg, rescan=False):
    import fcntl
    root = cfg["archive"]
    with (root / ".wechat-sync.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            return _sync_locked(cfg, rescan)
        except Exception:
            _write_report(root, {"at": datetime.now(timezone.utc).isoformat(), "state": "failed"})
            raise


@contextmanager
def adapter(cfg):
    root = cfg["archive"]
    env = os.environ.copy()
    ffmpeg = shutil.which(cfg.get("ffmpeg", "ffmpeg"))
    if not ffmpeg:
        raise RuntimeError("FFmpeg required for archive sync")
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        shim = Path(tmp) / "ffmpeg"
        write_private(shim, '#!/bin/sh\nexec "$WECHAT_PYTHON" "$WECHAT_FRAME_ADAPTER" "$@"\n')
        shim.chmod(0o700)
        env.update(WECHAT_PYTHON=sys.executable, WECHAT_FRAME_ADAPTER=str(Path(__file__).with_name("frames.py")),
                   WECHAT_REAL_FFMPEG=str(Path(ffmpeg).resolve()), PATH=tmp + os.pathsep + env.get("PATH", ""))
        def run(args):
            prefix = [] if args[0] == "--vault" else ["--vault", str(root)]
            result = subprocess.run([cfg.get("chatvault", "chatvault"), *prefix, *args],
                                    env=env, capture_output=True, text=True, timeout=900)
            if result.returncode:
                raise RuntimeError("ChatVault operation failed. Check local status before using cached data")
            return result.stdout + result.stderr
        yield run


def _sync_locked(cfg, rescan):
    check_scope(cfg)
    root = cfg["archive"]
    with adapter(cfg) as run:
        output = run(["sync", "--platform", "wechat", "--no-export", "--no-backup"])
        if rescan:
            run(["media", "sync", "--rescan", "--upgrade-thumbs"])
        check_scope(cfg)
        if cfg.get("backup_target"):
            run(["backup", "run", cfg["backup_target"]])
    failed = sorted(set(re.findall(r"no key for (message/message_\d+\.db)", output)))
    # Check physical coverage too: never mark a stale or missing shard as refreshed.
    shards = {p.name for p in (cfg["source"] / "message").glob("message_*.db")
              if re.fullmatch(r"message_\d+\.db", p.name)}
    present = {p.name for p in (plain(cfg) / "message").glob("message_*.db")}
    unavailable = sorted((shards - present) | {Path(p).name for p in failed})
    partial = bool(unavailable or not present or not shards or re.search(r"\b[1-9]\d* failed|no key for |\berror:", output, re.I))
    cached = sorted(p.name for p in (cfg["decrypted"] / "message").glob("message_*.db")
                    if re.fullmatch(r"message_\d+\.db", p.name) and p.name not in present)
    report = {"at": datetime.now(timezone.utc).isoformat(), "state": "partial" if partial or cached else "ok",
              "unavailable": unavailable, "legacy_cache": cached, "snapshot_shards": sorted(present),
              "new": int(m[1]) if (m := re.search(r"(\d+) new,", output)) else None}
    report["backup"] = "ok" if cfg.get("backup_target") else "not_configured"
    _write_report(root, report)
    return report


def _write_report(root, report):
    with tempfile.TemporaryDirectory(dir=root) as folder:
        path = Path(folder) / "report"
        write_private(path, json.dumps(report))
        path.replace(root / "wechat-status.json")


def records(cfg, user, begin, end, keyword=""):
    """Use the vault index for long text, and retain short CJK substring queries."""
    query = """SELECT v.id,v.time,v.sender,v.sender_name,v.kind,v.text,v.data,v.recalled,
                      m.server_id,m.type,m.subtype,m.content,m.local_id,m.origin
               FROM v_messages v JOIN messages m ON m.id=v.id WHERE v.chat=?"""
    params = [user]
    if begin is not None:
        query += " AND v.time >= ?"
        params.append(begin)
    if end is not None:
        query += " AND v.time <= ?"
        params.append(end)
    if len(keyword) >= 3 and keyword.isalnum() and (keyword.isascii() or all("\u4e00" <= ch <= "\u9fff" for ch in keyword)):
        query += """ AND (v.id IN (SELECT rowid FROM messages_fts WHERE messages_fts MATCH ?)
                       OR v.kind IN ('quote','link','file'))"""
        params.append('"' + keyword + '"')
    with connect(archive_db(cfg)) as db:
        from .store import decode
        for mid, stamp, uid, sender, kind, body, raw, recalled, sid, typ, sub, blob, lid, origin in db.execute(query, params):
            data = json.loads(raw or "{}")
            ref = data.get("refer") or {}
            if kind == "quote":
                name = ref.get("name") or ref.get("sender") or "unknown"
                body = f"[reply to {name}: {ref.get('text', '')}] {body}"
            if kind == "link" and data.get("url") and data["url"] not in body:
                body += " " + data["url"]
            yield {"id": lid, "shard": Path(origin).name, "timestamp": stamp, "type": typ | (sub << 32),
                   "sender_id": uid, "sender": sender or "system", "kind": kind, "content": body,
                   "server_id": str(sid or ""), "original_content": decode(blob)[1], "key": f"vault:{mid}",
                   "recalled": bool(recalled), "archive_id": mid, "attachment_candidates": [],
                   "source": "archive"}


def assets(cfg, user, row):
    with connect(archive_db(cfg)) as db:
        db.row_factory = sqlite3.Row
        return [dict(a) for a in db.execute(
            """SELECT role,variant,status,filename,ext,size,rel_path,sha256
               FROM v_attachments WHERE chat=? AND message_id=? ORDER BY role""",
            (user, row["archive_id"]))]


def temporary_media(cfg, user, rows, workspace):
    """Resolve just the requested snapshot media in a disposable vault."""
    candidates = [r for r in rows if r["source"] == "snapshot" and r["kind"] in ("image", "voice", "video")]
    if not candidates:
        return {}
    check_scope(cfg)
    account = cfg["source"].parent.name
    keys = plain(cfg).parent / "keys.json"
    tmp_cfg = dict(cfg, archive=Path(workspace) / "transient")
    with adapter(cfg) as run:
        def tool(*args):
            return run(["--vault", str(tmp_cfg["archive"]), *args])
        tool("keys", "import", "--platform", "wechat", "--account", account, str(keys))
        tool("sync", "--catalog", "--platform", "wechat", "--no-media", "--no-export", "--no-backup")
        tool("scope", "preset", "pick")
        tool("scope", "include", "--", user)
        path = archive_db(tmp_cfg)
        with connect(path) as db:
            if (db.execute("SELECT mode FROM sync_scope").fetchall() != [("selected",)]
                    or db.execute("SELECT chat FROM sync_scope_chats WHERE mark='include'").fetchall() != [(user,)]):
                raise ValueError("Cannot isolate requested chat")
        tool("sync", "--platform", "wechat", "--no-media", "--no-export", "--no-backup")
        # This database is private to this request. Only requested media enter the scan.
        with sqlite3.connect(path) as db:
            if db.execute("SELECT 1 FROM messages WHERE chat<>? LIMIT 1", (user,)).fetchone():
                raise ValueError("Unexpected temporary scope")
            ids = {(str(sid or ""), t, lid): mid for mid, sid, t, lid in
                   db.execute("SELECT id,server_id,time,local_id FROM messages")}
            matched = {r["key"]: ids.get((r["server_id"], r["timestamp"], r["id"])) for r in candidates}
            db.execute("CREATE TEMP TABLE requested(id INTEGER PRIMARY KEY)")
            db.executemany("INSERT OR IGNORE INTO requested VALUES(?)", [(v,) for v in matched.values() if v])
            db.execute("""UPDATE parsed SET kind='other' WHERE kind IN ('image','voice','video','file')
                          AND message_id NOT IN (SELECT id FROM requested)""")
        tool("media", "sync")
        return {key: assets(tmp_cfg, user, {"archive_id": mid}) for key, mid in matched.items() if mid}
