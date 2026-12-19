"""Check the live stdio catalog and read through a fresh, short-lived connection."""
import json
import sys

from .archive import EXPECTED_MCP_TOOLS, allowed, status
from .store import date_bound


async def probe(args, cfg):
    from fastmcp import Client
    from fastmcp.client.transports import StdioTransport

    for attempt in range(2):
        transport = StdioTransport(command=sys.executable, args=[
            "-m", "wechat_export.mcp_server", "--config", args.config])
        async with Client(transport, timeout=240) as client:
            names = {tool.name for tool in await client.list_tools()}
            missing = set(EXPECTED_MCP_TOOLS) - names
            if missing:
                print("Incomplete MCP catalog: " + ", ".join(sorted(missing)), file=sys.stderr)
                continue
            if args.command == "read":
                params = json.loads(args.arguments)
                if not isinstance(params, dict):
                    raise ValueError("Expected a JSON object")
                result = await client.call_tool(args.tool, params)
                if result.structured_content is not None:
                    return result.structured_content
                if len(result.content) == 1 and result.content[0].type == "text":
                    return json.loads(result.content[0].text)
                return [block.model_dump(mode="json") for block in result.content]
            report = (await client.call_tool("status", {})).data
            if report != status(cfg):
                raise RuntimeError("CLI/MCP status mismatch. Check for a concurrent sync.")
            summary = {"tools": sorted(names), "reconnected": bool(attempt), "status_matches": True}
            if args.command == "smoke":
                summary.update(await _smoke(client, args, cfg))
            return summary
    raise RuntimeError("Incomplete MCP catalog after reconnect. Check the configured command.")


async def _smoke(client, args, cfg):
    start = date_bound(args.start, cfg["timezone"])
    end = date_bound(args.end, cfg["timezone"], end=True)
    if not args.chat or start is None or end is None or start > end or (len(args.end) == 10 and start == end):
        raise ValueError("Specify a group and a valid time range")
    chats = (await client.call_tool("list_chats", {"keyword": args.chat})).structured_content["result"]
    if len(chats) != 1 or not cfg.get("archive") or chats[0]["username"] not in allowed(cfg):
        raise ValueError("Select a unique archived group")
    scope = {"chat": chats[0]["username"], "start": args.start, "end": args.end}
    if args.refresh:
        await client.call_tool("refresh", {})
    context = (await client.call_tool("get_messages", dict(scope, limit=1))).data
    if not context["messages"]:
        raise RuntimeError("No sample messages in the selected interval")
    search = await client.call_tool("search_messages", dict(scope, keyword="__smoke_no_match__", limit=1))
    if context["sync"]["warnings"] and not search.structured_content["result"] and not any(
            "搜索无结果" in getattr(block, "text", "") for block in search.content):
        raise RuntimeError("Missing search coverage warning")
    items = (await client.call_tool("list_attachments", dict(scope, kind="image", limit=10))).data["items"]
    image = next((i for i in items if i["status"] == "stored" and i["role"] == "image"), None)
    if not image:
        raise RuntimeError("Select an interval with an archived image to check attachment reading")
    result = await client.call_tool("get_attachment", {"chat": scope["chat"], "key": image["key"],
                                                       "role": "image", "include_content": True})
    if not any(b.type == "image" and b.data for b in result.content):
        raise RuntimeError("Image preview unavailable")
    return {"refresh_requested": args.refresh, "sync_state": context["sync"]["state"],
            "messages_in_range": context["count"], "search_checked": True, "image_checked": True}
