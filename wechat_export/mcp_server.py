import argparse
import tempfile
from pathlib import Path

from .archive import status as archive_status
from .attachments import picture, preview
from .config import load_config
from .refresh import refresh as refresh_databases
from .store import Store


def brief(row):
    return {k: v for k, v in row.items() if k not in ("original_content", "attachment_candidates", "server_id")}


def build_server(cfg):
    from fastmcp import FastMCP
    mcp = FastMCP("wechat-export")

    @mcp.tool
    def list_chats(keyword: str = "") -> list[dict]:
        """Identify the exact chat by name or alias. Check status before inferring freshness."""
        store = Store(cfg)
        return [dict(row, sync_state=store.report.get("state", "snapshot")) for row in store.chats(keyword)]

    @mcp.tool
    def status() -> dict:
        """Report scoped archive counts, sync time and unavailable shards without message content."""
        return archive_status(cfg)

    @mcp.tool
    def refresh(rescan: bool = False) -> dict:
        """Update snapshots and configured groups. Partial means gaps. Rescan retries missing media."""
        return refresh_databases(cfg, rescan=rescan)

    @mcp.tool
    def search_messages(keyword: str, limit: int = 30, chat: str = "", start: str = "", end: str = "",
                        sender: str = "", kind: str = "") -> list[dict]:
        """Decoded keyword search. Optionally filter by chat, time, sender identity and message kind."""
        store = Store(cfg)
        return [dict(brief(r), sync_state=store.report.get("state", "snapshot"))
                for r in store.search(keyword, limit, chat, start, end, sender, kind)]

    @mcp.tool
    def get_messages(chat: str, start: str = "", end: str = "", limit: int = 50, sender: str = "",
                     kind: str = "", around: str = "", context: int = 5) -> dict:
        """Read without exporting. Use a search result key as around for neighbouring messages."""
        if not 1 <= limit <= 500 or not 0 <= context <= 100:
            raise ValueError("limit 1..500, context 0..100")
        store = Store(cfg)
        user = store.resolve(chat)
        rows = store.messages(user, start, end, sender=sender, kind=kind)
        if around:
            index = next((n for n, m in enumerate(rows) if m["key"] == around), None)
            if index is None:
                raise ValueError("Message not found for the chat and filters")
            rows = rows[max(0, index-context):index+context+1]
        return {"sync": store.report, "count": len(rows),
                "messages": [brief(r) for r in (rows if around else rows[-limit:])]}

    @mcp.tool
    def list_attachments(chat: str, start: str = "", end: str = "", kind: str = "",
                         limit: int = 100) -> dict:
        """List attachment status, message key and role. No attachment contents."""
        if not 1 <= limit <= 500:
            raise ValueError("limit 1..500")
        store = Store(cfg)
        user = store.resolve(chat)
        results = []
        for row in store.messages(user, start, end, kind=kind):
            if row["kind"] not in ("image", "video", "file", "voice", "sticker", "mixed"):
                continue
            for a in store.files(user, row):
                results.append({"key": row["key"], "timestamp": row["timestamp"],
                                **{k: v for k, v in a.items() if k not in ("rel_path", "sha256")}})
        return {"sync": store.report, "count": len(results), "items": results[-limit:]}

    @mcp.tool
    def get_attachment(chat: str, key: str, role: str = "", include_content: bool = False, offset: int = 0):
        """Use a listed key and role. Explicitly request image or PDF, Office and text preview."""
        store = Store(cfg)
        user = store.resolve(chat)
        row = store.lookup(user, key)
        role = role or row["kind"]
        with tempfile.TemporaryDirectory() as workspace:
            if include_content:
                store.stage_media(user, [row], workspace)
            matches = [a for a in store.files(user, row) if a["role"] == role]
            if len(matches) != 1:
                raise ValueError("Use a unique attachment role from list_attachments")
            a = matches[0]
            if a["status"] not in ("stored", "local"):
                return {"role": role, "status": a["status"]}
            path = store.file_path(row, a)
            if include_content and role in ("image", "thumb"):
                return picture(path)
            if store.temporary:
                return {"role": role, "status": "use media export for the local file"}
            result = {"role": role, "status": a["status"], "path": str(path)}
            if include_content and role == "file":
                result.update(preview(path, offset))
            return result

    @mcp.tool
    def export_conversation(chat: str, start: str = "", end: str = "", limit: int = 0,
                            refresh: bool = False, include_text: bool | None = None, media: bool = False) -> dict:
        """Export Markdown and JSON. Set media for local copies. Inspect sync and truncated before use."""
        if refresh:
            refresh_databases(cfg)
        result = Store(cfg).export(chat, start, end, limit, media)
        if include_text or (include_text is None and cfg.get("include_text", False)):
            text = Path(result["markdown"]).read_text(encoding="utf-8")
            result.update(text=text[:120000], truncated=len(text) > 120000)
        return result

    return mcp


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    args = parser.parse_args()
    build_server(load_config(args.config)).run(transport="stdio", show_banner=False)


if __name__ == "__main__":
    main()
