import hashlib
import json
import os
import shutil
import tempfile
import html
from functools import cached_property
import re
import sqlite3
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, time, timedelta
from pathlib import Path

from .config import write_private, private_dir
from .attachments import local_files, archived_path


ATTACHMENT_STATUS_REASONS = {
    "stored": "已登记归档，读取时校验 SHA-256",
    "local": "来自本地微信文件缓存",
    "missing": "归档时未找到原件，无法判断是否已过期或下载失败",
    "pending": "等待本地媒体处理，可能缺少解码条件",
    "expired": "来源明确报告文件已过期",
    "download_failed": "来源明确报告下载失败",
    "not_cached": "本地文件缓存中未找到匹配的原件",
    "invalid": "归档文件缺失或未通过完整性校验",
    "unavailable": "当前消息没有可定位的本地附件",
    "ambiguous": "找到多个候选文件，未自动选择以避免读错文件",
    "on_demand": "媒体来自快照，读取时需要按会话创建临时媒体库",
    "use media export for the local file": "需要带 media=true 导出后读取本地媒体文件",
}


def attachment_status_reason(status):
    return ATTACHMENT_STATUS_REASONS.get(status, "附件状态由本地归档引擎返回")


def connect(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)


def table_name(username):
    return "Msg_" + hashlib.md5(username.encode()).hexdigest()


def date_bound(value, timezone, end=False):
    if not value:
        return None
    dt = datetime.fromisoformat(value)
    if len(value) == 10 and end:
        dt = datetime.combine(dt.date() + timedelta(days=1), time())
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone)
    return dt.timestamp()


def decode(raw):
    if raw is None:
        return None, ""
    data = raw.encode() if isinstance(raw, str) else bytes(raw)
    sender = None
    prefix = re.match(rb"^([A-Za-z0-9_@.-]+):\n", data)
    if prefix:
        sender = prefix[1].decode()
        data = data[prefix.end():]
    if data.startswith(b"\x28\xb5\x2f\xfd"):
        import zstandard
        with zstandard.ZstdDecompressor().stream_reader(data) as reader:
            data = reader.read(16 * 1024 * 1024 + 1)
        if len(data) > 16 * 1024 * 1024:
            raise ValueError("Message exceeds decompression limit")
    return sender, data.decode("utf-8", errors="replace")


def app_xml(text):
    # Some group senders are inside the compressed payload. Parse a copy.
    return ET.fromstring(re.sub(r"^[A-Za-z0-9_@.-]+:\r?\n(?=\s*<)", "", text))


def render_content(kind, text):
    real, subtype = kind & 0xFFFFFFFF, kind >> 32
    if real == 1:
        return text
    if real == 49:
        try:
            node = app_xml(text)
        except ET.ParseError:
            return "[app message: unreadable XML] " + text
        def tag(name):
            return node.findtext(".//" + name, default="")
        embedded_type = tag("type")
        subtype = subtype or (int(embedded_type) if embedded_type.isdigit() else 0)
        title = tag("title")
        if subtype == 57:
            return f"[reply to {tag('displayname')}: {tag('content')}] {title}"
        if subtype == 6:
            return f"[file metadata only] {title} ({tag('totallen')} bytes)"
        if subtype in (4, 5, 51, 63):
            return f"[link/share] {title} {tag('des')} {tag('url')}".strip()
        if subtype == 19:
            return f"[forwarded conversation] {title}"
        if subtype in (33, 36):
            return f"[mini app] {title}"
        return f"[app:{subtype}] {title}"
    label = {3: "image", 34: "voice", 42: "contact card", 43: "video",
             47: "sticker", 48: "location", 50: "call", 10000: "system",
             10002: "recall"}.get(real, f"type:{real}")
    if real in (10000, 10002):
        return f"[{label}] " + re.sub(r"<[^>]*>", "", text)
    return f"[{label}; media not extracted]"


class Store:
    def __init__(self, cfg):
        self.cfg = cfg
        self.temporary = {}
        self.temp_cfg = None
        self.archive = set()
        self.cache = cfg["decrypted"]
        from . import archive
        self.report = archive.sync_report(cfg)
        self.aliases = cfg.get("aliases", {})
        if cfg.get("archive"):
            archive.check_scope(cfg)
            self.archive = archive.allowed(cfg)
            self.cache = archive.plain(cfg)
        shards = archive._shards(cfg["decrypted"])
        if self.archive:
            shards.update(archive._shards(self.cache))
        self.dbs = sorted(shards.values())
        if self.archive:
            current = {p.name for p in self.dbs if self.cache in p.parents}
            if self.report["state"] == "ok" and (set(shards) != current or
                    set(self.report.get("snapshot_shards", [])) != current or not current):
                self.report.update(state="partial", warnings=[archive.COVERAGE_WARNING])
        if not self.dbs and not self.archive:
            raise ValueError("No message databases; run refresh or configure decrypted")
        self.names = {}
        contact = self.cache / "contact" / "contact.db"
        if not contact.is_file():
            contact = cfg["decrypted"] / "contact" / "contact.db"
        if contact.is_file():
            with connect(contact) as db:
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                for table in ("contact", "stranger"):
                    if table in tables:
                        for user, remark, nick in db.execute(f"SELECT username,remark,nick_name FROM {table}"):
                            self.names.setdefault(user, remark or nick or user)
        self.locations = {}
        for path in self.dbs:
            with connect(path) as db:
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "Name2Id" not in tables:
                    raise ValueError("Unsupported message schema: missing Name2Id")
                for (user,) in db.execute("SELECT user_name FROM Name2Id WHERE user_name != ''"):
                    if table_name(user) in tables:
                        self.locations.setdefault(user, []).append(path)

        if self.archive:
            with connect(archive.archive_db(cfg)) as db:
                for user, name in db.execute("SELECT chat,display_name FROM v_chats"):
                    if user in self.archive:
                        self.locations.setdefault(user, [])
                        self.names[user] = name
            for user in self.archive:
                # ChatVault already indexes its own snapshots. Keep legacy-only shards.
                self.locations[user] = [p for p in self.locations.get(user, []) if self.cache not in p.parents]

    @cached_property
    def attachments(self):
        index = {}
        root = self.cfg.get("attachments")
        if root:
            for path in root.rglob("*"):
                if path.is_file() and not path.is_symlink() and root.resolve() in path.resolve().parents:
                    index.setdefault(path.name, []).append(str(path))
        return index

    def chats(self, keyword=""):
        result = []
        stats = {}
        if self.archive:
            from .archive import archive_db
            with connect(archive_db(self.cfg)) as db:
                stats = {u: (n, t) for u, n, t in db.execute("SELECT chat,message_count,last_time FROM v_chats")}
        for user, paths in self.locations.items():
            name = self.names.get(user, user)
            labels = [name, user] + [a for a, u in self.aliases.items() if u == user]
            if not any(keyword.casefold() in label.casefold() for label in labels):
                continue
            count, latest = stats.get(user, (0, 0))
            for path in paths:
                with connect(path) as db:
                    n, stamp = db.execute(f"SELECT count(*),max(create_time) FROM [{table_name(user)}]").fetchone()
                    count += n
                    latest = max(latest, stamp or 0)
            result.append({"username": user, "name": name, "count": count, "archived": user in self.archive,
                           "latest": datetime.fromtimestamp(latest, self.cfg["timezone"]).isoformat() if latest else None})
        return sorted(result, key=lambda c: c["latest"] or "", reverse=True)

    def resolve(self, query):
        if query in self.locations:
            return query
        exact = [u for u in self.locations if self.names.get(u, u).casefold() == query.casefold()]
        exact.extend(u for alias, u in self.aliases.items() if alias.casefold() == query.casefold()
                     and u in self.locations and u not in exact)
        candidates = exact or [c["username"] for c in self.chats(query)]
        if len(candidates) != 1:
            raise ValueError("Chat is missing or ambiguous; list chats and use an exact username")
        return candidates[0]

    def messages(self, user, start="", end="", limit=0, keyword="", sender="", kind=""):
        if limit < 0:
            raise ValueError("limit must be nonnegative")
        begin = date_bound(start, self.cfg["timezone"])
        finish = date_bound(end, self.cfg["timezone"], end=True)
        if begin is not None and finish is not None and (begin > finish or (begin == finish and len(end) == 10)):
            raise ValueError("start must precede end")
        # Date-only end includes the whole day; explicit timestamps are inclusive.
        where, params = [], []
        if begin is not None:
            where.append("m.create_time >= ?")
            params.append(begin)
        if finish is not None:
            where.append("m.create_time " + ("<" if len(end) == 10 else "<=") + " ?")
            params.append(finish)
        records = []
        if user in self.archive:
            from .archive import records as archived
            upper = finish - 1 if finish and len(end) == 10 else finish
            records.extend(archived(self.cfg, user, begin, upper, keyword))
        for path in self.locations[user]:
            with connect(path) as db:
                cols = {r[1] for r in db.execute(f"PRAGMA table_info([{table_name(user)}])")}
                sid = "m.server_id" if "server_id" in cols else "NULL"
                query = (f"SELECT m.local_id,m.local_type,m.create_time,m.message_content,n.user_name,{sid} "
                         f"FROM [{table_name(user)}] m LEFT JOIN Name2Id n ON n.rowid=m.real_sender_id")
                if where:
                    query += " WHERE " + " AND ".join(where)
                for ident, msg_type, stamp, raw, author, server_id in db.execute(query, params):
                    prefix, content = decode(raw)
                    author = author or prefix or "unknown"
                    body = render_content(msg_type, content)
                    files = []
                    category = {1:"text", 3:"image", 34:"voice", 43:"video", 47:"sticker",
                                10000:"system", 10002:"recall"}.get(msg_type & 0xFFFFFFFF, "other")
                    if msg_type & 0xFFFFFFFF == 49:
                        try:
                            node = app_xml(content)
                            title = node.findtext(".//title", default="")
                            if msg_type >> 32 == 6 or node.findtext(".//type") == "6":
                                category = "file"
                                files = local_files(self.attachments, title, node.findtext(".//totallen") or "",
                                                    node.findtext(".//md5") or "")
                                if len(files) == 1:
                                    body += " [local file] " + files[0]
                                elif files:
                                    body += f" [ambiguous: {len(files)} local files; see JSON candidates]"
                            else:
                                category = "quote" if msg_type >> 32 == 57 or node.findtext(".//type") == "57" else "link"
                        except ET.ParseError:
                            pass
                    records.append({"id": ident, "shard": path.name, "timestamp": stamp,
                                    "sender": self.names.get(author, author), "sender_id": author,
                                    "server_id": str(server_id or ""), "kind": category,
                                    "key": f"{path.name}:{ident}", "source": "legacy_cache" if self.archive and
                                    self.cache not in path.parents else "snapshot",
                                    "type": msg_type, "content": body, "original_content": content,
                                    "attachment_candidates": files})
        seen, result = set(), []
        for row in records:
            sid = row["server_id"]
            if sid and sid in seen:
                continue
            if sid:
                seen.add(sid)
            if sender and sender.casefold() not in (row["sender"].casefold(), row["sender_id"].casefold()):
                continue
            if kind and row["kind"] != kind:
                continue
            if keyword and keyword.casefold() not in row["content"].casefold():
                continue
            result.append(row)
        result.sort(key=lambda r: (r["timestamp"] or 0, r["shard"], r["id"] or 0))
        return result[-limit:] if limit else result

    def search(self, keyword, limit=30, chat="", start="", end="", sender="", kind=""):
        if not keyword or limit < 1:
            raise ValueError("keyword must be nonempty and limit positive")
        hits = []
        for user in ([self.resolve(chat)] if chat else self.locations):
            for row in self.messages(user, start, end, limit, keyword, sender, kind):
                hits.append({"chat": user, **row})
        return sorted(hits, key=lambda r: r["timestamp"] or 0, reverse=True)[:limit]

    def lookup(self, user, key):
        if key.startswith("vault:") and user in self.archive:
            from .archive import archive_db
            with connect(archive_db(self.cfg)) as db:
                match = db.execute("SELECT time FROM v_messages WHERE chat=? AND id=?", (user, int(key[6:]))).fetchone()
            if not match:
                raise ValueError("No attachment for this chat")
            stamp = datetime.fromtimestamp(match[0], self.cfg["timezone"]).isoformat()
            rows = self.messages(user, stamp, stamp)
        else:
            rows = self.messages(user)
        for row in rows:
            if row["key"] == key:
                return row
        raise ValueError("Message not found in this chat")

    def stage_media(self, user, rows, workspace):
        if self.archive and user not in self.archive:
            from .archive import temporary_media
            self.temporary = temporary_media(self.cfg, user, rows, workspace)
            self.temp_cfg = dict(self.cfg, archive=(Path(workspace) / "transient").resolve())

    def files(self, user, row):
        items = self._files(user, row)
        for item in items:
            reason = item["status"]
            if (row["kind"] == "file" and reason in ("missing", "unavailable")
                    and self.cfg.get("attachments") and self.cfg["attachments"].is_dir()
                    and (row["source"] != "archive" or row.get("file_checked"))):
                reason = "not_cached"
            item.update(reason=reason, status_reason=attachment_status_reason(reason))
        return items

    def _files(self, user, row):
        if self.temporary.get(row["key"]):
            return self.temporary[row["key"]]
        if "archive_id" in row:
            from .archive import assets
            items = assets(self.cfg, user, row)
            if row["kind"] == "file" and not any(i["status"] == "stored" for i in items):
                try:
                    node = app_xml(row["original_content"])
                except ET.ParseError:
                    return items or [{"role": "file", "status": "missing"}]
                title = node.findtext(".//title") or ""
                row["file_checked"] = bool(title)
                row["attachment_candidates"] = local_files(
                    self.attachments, title, node.findtext(".//totallen") or "", node.findtext(".//md5") or "")
                if not row["attachment_candidates"]:
                    return items or [{"role": "file", "status": "missing", "filename": title}]
            elif items:
                return items
        if row["kind"] not in ("image", "file", "video", "voice", "sticker"):
            return []
        if row["source"] == "snapshot" and self.archive and row["kind"] in ("image", "voice", "video") and not self.temp_cfg:
            return [{"role": row["kind"], "status": "on_demand"}]
        paths = row["attachment_candidates"]
        state = "ambiguous" if len(paths) > 1 else "local" if paths else "unavailable"
        return [{"role": row["kind"], "status": state, "filename": Path(paths[0]).name if paths else ""}]

    def file_path(self, row, item):
        if item["status"] == "stored":
            return archived_path(self.cfg if "archive_id" in row else self.temp_cfg, item)
        if item["status"] == "local":
            path = Path(row["attachment_candidates"][0])
            if not path.is_symlink() and self.cfg["attachments"].resolve() in path.resolve().parents:
                return path
        raise ValueError("Attachment is unavailable, ambiguous or missing")

    def export(self, chat, start="", end="", limit=0, media=False):
        user = self.resolve(chat)
        records = self.messages(user, start, end, limit)
        lines = ["# " + escape(self.names.get(user, user)), "", f"Messages: {len(records)}",
                 "Timezone: " + str(self.cfg["timezone"]), ""]
        if self.report.get("state") in ("partial", "unknown", "failed"):
            lines.extend(["**Incomplete coverage. Check status before inferring missing history.**", ""])
            for warning in self.report["warnings"]:
                lines.extend(["> " + escape(warning), ""])
        root = private_dir(self.cfg["exports"])
        span = "_".join(re.sub(r"\D", "", s) or "open" for s in (start, end))
        stem = table_name(user) + "_" + span + "_" + uuid.uuid4().hex[:12]
        dest = root / stem
        copied = 0
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            staging = private_dir(Path(tmp) / "export")
            if media:
                self.stage_media(user, records, tmp)
            for row in records:
                stamp = datetime.fromtimestamp(row["timestamp"], self.cfg["timezone"]).isoformat()
                lines += [f"## {stamp} | {escape(row['sender'])}", "",
                          *["> " + escape(line) for line in row["content"].splitlines()], ""]
                if not media:
                    continue
                row["attachments"] = self.files(user, row)
                for item in row["attachments"]:
                    if item["status"] not in ("stored", "local"):
                        lines.extend([f"[{item['role']} · {item['status']}] " + item["status_reason"], ""])
                        continue
                    source = self.file_path(row, item)
                    copied += 1
                    ext = source.suffix.lower()
                    ext = ext if re.fullmatch(r"\.[a-z0-9]{1,10}", ext) else ".bin"
                    rel = f"media/{copied:05d}{ext}"
                    private_dir(staging / "media")
                    shutil.copyfile(source, staging / rel)
                    os.chmod(staging / rel, 0o600)
                    item["exported"] = rel
                    image = item["role"] in ("image", "thumb") and ext in (".jpg", ".png", ".jpeg", ".webp", ".gif")
                    lines.extend([("!" if image else "") + f"[{item['role']}]({rel})", ""])
            write_private(staging / "messages.md", "\n".join(lines))
            write_private(staging / "messages.json", json.dumps(
                {"chat": user, "start": start, "end": end, "sync": self.report, "messages": records},
                ensure_ascii=False, indent=2))
            staging.rename(dest)
        return {"count": len(records), "markdown": str(dest / "messages.md"), "json": str(dest / "messages.json"),
                "copied": copied, "sync": self.report, "latest": records[-1]["timestamp"] if records else None}


def escape(value):
    return re.sub(r"([\\!\[\]\x60*_])", r"\\\1", html.escape(value, quote=False))
