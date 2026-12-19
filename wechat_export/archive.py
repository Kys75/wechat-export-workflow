"""On-demand access to an explicitly scoped, preconfigured ChatVault."""
from collections import Counter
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

from . import __version__
from .config import write_private
from .store import connect, table_name


EXPECTED_MCP_TOOLS = (
    "list_chats", "search_messages", "refresh", "export_conversation",
    "status", "get_messages", "list_attachments", "get_attachment",
)


def interface_report():
    return {"version": __version__, "expected_tools": list(EXPECTED_MCP_TOOLS),
            "expected_tool_count": len(EXPECTED_MCP_TOOLS)}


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


def _shards(base):
    return {p.name: p for p in (base / "message").glob("message_*.db")
            if re.fullmatch(r"message_\d+\.db", p.name) and p.is_file()}


COVERAGE_WARNING = "消息覆盖可能不完整，搜索无结果不能证明历史上没有相关消息。"


def sync_report(cfg):
    archived = bool(cfg.get("archive"))
    path = cfg["archive"] / "wechat-status.json" if archived else cfg["decrypted"] / "refresh.json"
    report = json.loads(path.read_text()) if path.is_file() else {}
    report.setdefault("state", "snapshot" if not archived and report.get("completed_at") else "unknown")
    if report["state"] == "ok" and (report.get("legacy_cache") or report.get("unavailable")):
        report["state"] = "partial"
    report["warnings"] = []
    if report["state"] not in ("ok", "snapshot"):
        report["warnings"].append(COVERAGE_WARNING)
    return report


def _bounds(path, groups):
    with connect(path) as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        names = ({table_name(u) for u in groups} if groups else
                 {t for t in tables if re.fullmatch(r"Msg_[0-9a-f]{32}", t)})
        rows = [db.execute(f"SELECT count(*),min(create_time),max(create_time) FROM [{t}]").fetchone()
                for t in names & tables]
    return (sum(n for n, _, _ in rows), min((a for _, a, _ in rows if a is not None), default=None),
            max((b for _, _, b in rows if b is not None), default=None))


def _coverage(cfg, report, db=None):
    # Count only the configured groups in archive mode. Keep stale indexed data visible.
    groups = allowed(cfg) if db is not None else None
    indexed = {}
    if db is not None:
        for origin, count, first, last in db.execute(
                "SELECT origin,count(*),min(time),max(time) FROM messages GROUP BY origin"):
            name = Path(origin or "").name
            if re.fullmatch(r"message_\d+\.db", name):
                indexed[name] = (count, first, last)
    snapshots = _shards(plain(cfg) if groups else cfg["decrypted"])
    legacy = _shards(cfg["decrypted"]) if groups else {}
    unavailable = set(report.get("unavailable", []))
    expected = set(report.get("snapshot_shards", [])) | set(report.get("legacy_cache", []))
    names = set(snapshots) | set(legacy) | set(indexed) | unavailable | expected
    rows = []

    def stamp(value):
        return datetime.fromtimestamp(value, cfg["timezone"]).isoformat() if value is not None else None

    for name in sorted(names):
        state = "snapshot" if name in snapshots else "legacy_cache" if name in legacy else "unavailable"
        bounds = indexed.get(name, (None, None, None))
        try:
            if state == "legacy_cache":
                bounds = _bounds(legacy[name], groups)
            elif state == "snapshot" and not groups:
                bounds = _bounds(snapshots[name], None)
            elif state == "snapshot" and name not in indexed:
                bounds = (0, None, None)
        except (sqlite3.Error, OSError):
            state = "unavailable"
        if state == "unavailable" or (name in unavailable and state != "legacy_cache"):
            unavailable.add(name)
            state = "unavailable"
        rows.append({"name": name, "state": state, "messages": bounds[0],
                     "first": stamp(bounds[1]), "last": stamp(bounds[2])})
    changed = groups and set(report.get("snapshot_shards", [])) != set(snapshots)
    if report["state"] in ("ok", "snapshot") and (
            unavailable or changed or not rows or any(r["state"] == "legacy_cache" for r in rows)):
        report.update(state="partial", warnings=[COVERAGE_WARNING])
    return {"state": report["state"], "shards": rows, "unavailable": sorted(unavailable),
            "scope": "archive_groups" if groups else "snapshot",
            "available_first": min((r["first"] for r in rows if r["first"]), default=None),
            "available_last": max((r["last"] for r in rows if r["last"]), default=None)}


def _media_report(cfg, db, verify):
    from .attachments import archived_path
    media = dict(db.execute("SELECT status,count(*) FROM attachments GROUP BY status"))
    media["unresolved"] = [{"status": status, "role": role, "count": count}
        for status, role, count in db.execute(
            "SELECT status,role,count(*) FROM attachments WHERE status!='stored' GROUP BY status,role ORDER BY status,role")]
    known = set()
    checked = invalid = 0
    for rel, sha in db.execute("SELECT DISTINCT rel_path,sha256 FROM attachments WHERE status='stored'"):
        known.add(rel)
        if verify:
            try:
                archived_path(cfg, {"rel_path": rel or "", "sha256": sha})
                checked += 1
            except (OSError, ValueError, RuntimeError):
                invalid += 1
    root = cfg["archive"] / "media"
    if root.is_symlink():
        raise ValueError("Unsafe media directory")
    orphans = [p for p in root.rglob("*") if not p.is_symlink() and p.is_file()
               and p.relative_to(cfg["archive"]).as_posix() not in known]
    media["orphaned"] = len(orphans)
    if verify:
        media["verification"] = {"valid": checked, "invalid": invalid,
                                 "orphan_paths": sorted(p.relative_to(cfg["archive"]).as_posix() for p in orphans)}
    return media


def _backup_report(cfg, db, report):
    result = {"configured": bool(cfg.get("backup_target")), "state": report.get("backup"),
              "same_filesystem": None}
    if result["configured"]:
        row = db.execute("SELECT dir FROM backups WHERE name=?", (cfg["backup_target"],)).fetchone()
        if row:
            try:
                result["same_filesystem"] = Path(row[0]).stat().st_dev == cfg["archive"].stat().st_dev
            except OSError:
                pass
    return result


def status(cfg, verify=False):
    report = sync_report(cfg)
    result = {"archive": bool(cfg.get("archive")), "interface": interface_report(), "last_sync": report}
    if not result["archive"]:
        if verify:
            raise ValueError("Media verification requires an archive")
        result.update(snapshot=report if (cfg["decrypted"] / "refresh.json").is_file() else None,
                      coverage=_coverage(cfg, report), warnings=report["warnings"])
        return result
    check_scope(cfg)
    with connect(archive_db(cfg)) as db:
        media = _media_report(cfg, db, verify)
        backup = _backup_report(cfg, db, report)
        coverage = _coverage(cfg, report, db)
        result.update(groups=len(allowed(cfg)), messages=db.execute("SELECT count(*) FROM messages").fetchone()[0],
                      coverage=coverage, media=media, backup=backup, warnings=list(report["warnings"]))
    if report.get("failed_stage"):
        result["warnings"].append("上次同步失败，失败阶段见 last_sync.failed_stage。")
    if media["unresolved"]:
        result["warnings"].append("有附件尚未归档，详见 media.unresolved。")
    if media["orphaned"]:
        result["warnings"].append("发现未被索引引用的媒体，已保留。")
    if media.get("verification", {}).get("invalid"):
        result["warnings"].append("部分媒体文件缺失或未通过 SHA-256 校验。")
    if backup["same_filesystem"]:
        result["warnings"].append("备份和归档在同一文件系统上，无法防范整盘损坏。")
    return result


def sync(cfg, rescan=False):
    import fcntl
    root = cfg["archive"]
    with (root / ".wechat-sync.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        progress = {"stage": "sync"}
        try:
            return _sync_locked(cfg, rescan, progress)
        except Exception:
            failure = sync_report(cfg)
            failure.update(state="failed", failed_at=datetime.now(timezone.utc).isoformat(),
                           rescan_requested=rescan, backup="unknown", new=None)
            failure.pop("warnings", None)
            failure.pop("rescan", None)
            failure["failed_stage"] = progress["stage"]
            if rescan:
                failure["rescan"] = progress.get("rescan", {"state": "unconfirmed",
                                                           "reason": progress["stage"] + "_failed"})
            _write_report(root, failure)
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


def _unresolved(cfg):
    with connect(archive_db(cfg)) as db:
        return {(mid, role): status for mid, role, status in db.execute(
            "SELECT message_id,role,status FROM attachments WHERE status != 'stored'")}


def _sync_locked(cfg, rescan, progress):
    check_scope(cfg)
    root = cfg["archive"]
    with adapter(cfg) as run:
        args = ["sync", "--platform", "wechat", "--no-export", "--no-backup"]
        if rescan:
            args.append("--no-media")
        output = run(args)
        if rescan:
            check_scope(cfg)
            # ChatVault skips stored items unless --upgrade-thumbs is set.
            progress["stage"] = "media"
            before = _unresolved(cfg)
            run(["media", "sync", "--rescan"])
            after = _unresolved(cfg)
            progress["rescan"] = {
                "state": "completed", "previously_unresolved": len(before),
                "still_unresolved": len(before.keys() & after.keys()),
                "remaining": dict(Counter(after.values())),
            }
        check_scope(cfg)
        if cfg.get("backup_target"):
            progress["stage"] = "backup"
            run(["backup", "run", cfg["backup_target"]])
    progress["stage"] = "report"
    failed = sorted(set(re.findall(r"no key for (message/message_\d+\.db)", output)))
    # Check physical coverage too: never mark a stale or missing shard as refreshed.
    shards = set(_shards(cfg["source"]))
    present = set(_shards(plain(cfg)))
    unavailable = sorted((shards - present) | {Path(p).name for p in failed})
    partial = bool(unavailable or not present or not shards or re.search(r"\b[1-9]\d* failed|no key for |\berror:", output, re.I))
    cached = sorted(set(_shards(cfg["decrypted"])) - present)
    report = {"at": datetime.now(timezone.utc).isoformat(), "state": "partial" if partial or cached else "ok",
              "unavailable": unavailable, "legacy_cache": cached, "snapshot_shards": sorted(present),
              "new": int(m[1]) if (m := re.search(r"(\d+) new,", output)) else None,
              "rescan_requested": bool(rescan)}
    if rescan:
        report["rescan"] = progress["rescan"]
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
            """SELECT role,variant,status,filename,ext,size,rel_path,sha256,
                      (SELECT updated_at FROM attachments WHERE id=a.id) AS last_checked
               FROM v_attachments a WHERE chat=? AND message_id=? ORDER BY role""",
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
