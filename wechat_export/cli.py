import argparse
import json
import sys

from .config import load_config
from .refresh import refresh
from .store import Store


def main():
    parser = argparse.ArgumentParser(description="Local WeChat export; no network services")
    parser.add_argument("--config", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    doctor = commands.add_parser("doctor")
    doctor.add_argument("--verify-media", action="store_true")
    doctor.add_argument("--mcp", action="store_true", help="Probe a fresh stdio connection")
    smoke = commands.add_parser("smoke", help="Check a selected group and time range without printing chat content")
    for flag in ("chat", "start", "end"):
        smoke.add_argument("--" + flag, required=True)
    smoke.add_argument("--refresh", action="store_true")
    call = commands.add_parser("read", help="Use a fresh MCP connection when a client has a stale tool list")
    call.add_argument("tool", choices=["status", "get_messages", "list_attachments", "get_attachment"])
    call.add_argument("arguments", nargs="?", default="{}", help="Tool arguments as JSON")
    commands.add_parser("status")
    commands.add_parser("refresh").add_argument("--rescan", action="store_true")
    scan = commands.add_parser("extract-keys")
    scan.add_argument("--pid", type=int, required=True)
    scan.add_argument("--raw", action="store_true", help="Also scan raw salt/key neighborhoods; slower")
    listing = commands.add_parser("list")
    listing.add_argument("--keyword", default="")
    search = commands.add_parser("search")
    search.add_argument("keyword")
    search.add_argument("--limit", type=int, default=30)
    for flag in ("chat", "start", "end", "sender", "kind"):
        search.add_argument("--" + flag, default="")
    export = commands.add_parser("export")
    export.add_argument("--media", action="store_true")
    choose = export.add_mutually_exclusive_group(required=True)
    choose.add_argument("--chat")
    choose.add_argument("--all", action="store_true")
    export.add_argument("--start", default="")
    export.add_argument("--end", default="")
    export.add_argument("--limit", type=int, default=0)
    export.add_argument("--refresh", action="store_true")
    args = parser.parse_args()
    try:
        cfg = load_config(args.config)
        if args.command in ("smoke", "read"):
            import asyncio
            from .probe import probe
            result = asyncio.run(probe(args, cfg))
        elif args.command == "doctor":
            import shutil
            result = {"source_exists": cfg["source"].is_dir(), "keys_exist": cfg["keys"].is_file(),
                      "decrypted_exists": cfg["decrypted"].is_dir(),
                      "sqlcipher_available": bool(shutil.which(cfg["sqlcipher"])),
                      "timezone": str(cfg["timezone"])}
            from .archive import status
            report = status(cfg, verify=args.verify_media)
            result["interface"] = report["interface"]
            result["archive"] = {k: v for k, v in report.items() if k not in ("interface", "archive")}
            if args.mcp:
                import asyncio
                from .probe import probe
                result["connection"] = asyncio.run(probe(args, cfg))
        elif args.command == "extract-keys":
            from .keys import extract
            result = extract(cfg, args.pid, args.raw)
        elif args.command == "status":
            from .archive import status
            result = status(cfg)
        elif args.command == "refresh":
            result = refresh(cfg, rescan=args.rescan)
        else:
            if getattr(args, "refresh", False):
                refresh(cfg)
            store = Store(cfg)
            if args.command == "list":
                result = store.chats(args.keyword)
            elif args.command == "search":
                result = store.search(args.keyword, args.limit, args.chat, args.start, args.end, args.sender, args.kind)
                for warning in store.report["warnings"]:
                    print(warning, file=sys.stderr)
            else:
                targets = list(store.locations) if args.all else [args.chat]
                result = [store.export(chat, args.start, args.end, args.limit, args.media) for chat in targets]
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if args.command == "doctor" and args.verify_media and report["media"]["verification"]["invalid"]:
            return 1
    except (Exception, KeyboardInterrupt) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
