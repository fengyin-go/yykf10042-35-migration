#!/usr/bin/env python3
"""航行通告交接签收流程的命令行入口（不依赖 HTTP 服务）。

示例（在 backend/ 目录或任意目录均可）：

    .venv/bin/python scripts/notice_flow_cli.py scenario
    .venv/bin/python scripts/notice_flow_cli.py import /path/to/old_h41.csv --workstation WS-OLD-01
    .venv/bin/python scripts/notice_flow_cli.py migrate-notices /path/to/old_notices.csv
    .venv/bin/python scripts/notice_flow_cli.py archive H41
    .venv/bin/python scripts/notice_flow_cli.py old-entry H41
    .venv/bin/python scripts/notice_flow_cli.py signability H41 V71

数据库由环境变量 WORKBENCH_DB 指定（默认 backend/runtime/workbench.sqlite3）。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

from app.services.notice_flow import run_canonical_scenario, service  # noqa: E402


def _print(value: object) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, default=str))


def _read_csv(path: str) -> str:
    return Path(path).read_text(encoding="utf-8-sig")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="航行通告新旧交接/签收/补核流程 CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("scenario", help="运行 H41/X2/V71 标准场景并打印每步结果")

    p_import = sub.add_parser("import", help="导入固定列 CSV（旧列或新格式）")
    p_import.add_argument("csv_path")
    p_import.add_argument("--format", default="auto", choices=["auto", "old-fixed-csv", "new-scope-basis"])
    p_import.add_argument("--workstation", default="")
    p_import.add_argument("--migrate", action="store_true", help="旧档迁入新格式容器（不补造缺失范围）")
    p_import.add_argument("--auto-accept", action="store_true")

    p_mn = sub.add_parser("migrate-notices", help="批量迁移旧通告档案到新格式容器")
    p_mn.add_argument("csv_path")
    p_mn.add_argument("--workstation", default="迁移批次")

    p_mig = sub.add_parser("migrate-signs", help="从 JSON 文件迁移历史签收记录（去重并同步待办）")
    p_mig.add_argument("json_path")

    p_arc = sub.add_parser("archive", help="查询通告原档与版本链")
    p_arc.add_argument("original_no")

    p_old = sub.add_parser("old-entry", help="旧入口视图：原档/当时采用版本/已受理回执")
    p_old.add_argument("original_no")

    p_sign = sub.add_parser("signability", help="查询船次对通告的签收资格")
    p_sign.add_argument("original_no")
    p_sign.add_argument("voyage_no")

    p_sched = sub.add_parser("scheduling", help="查询待核预约能否先排班")
    p_sched.add_argument("original_no")
    p_sched.add_argument("voyage_no")

    p_accept = sub.add_parser("accept", help="受理交接档案回执")
    p_accept.add_argument("receipt_no")
    p_accept.add_argument("--by", default="值班员")

    p_todos = sub.add_parser("todos", help="列出船次待办")
    p_todos.add_argument("--voyage", default=None)

    args = parser.parse_args(argv)

    if args.cmd == "scenario":
        result = run_canonical_scenario(service)
        for step in result["trace"]:
            print(("PASS" if step["ok"] else "FAIL"), step["step"], "::", step["summary"])
        print("\n" + result["message"])
        return 0 if all(t["ok"] for t in result["trace"]) else 1

    if args.cmd == "import":
        result = service.import_csv({
            "csv": _read_csv(args.csv_path), "format": args.format,
            "workstation": args.workstation, "migrate": args.migrate,
            "auto_accept": args.auto_accept,
        })
        _print(result)
        return 0 if result.get("ok") else 1

    if args.cmd == "migrate-notices":
        _print(service.migrate_notices({
            "csv": _read_csv(args.csv_path), "workstation": args.workstation}))
        return 0

    if args.cmd == "migrate-signs":
        records = json.loads(Path(args.json_path).read_text(encoding="utf-8"))
        _print(service.migrate({"records": records if isinstance(records, list) else records.get("records", [])}))
        return 0

    if args.cmd == "archive":
        _print(service.get_archive(args.original_no))
        return 0

    if args.cmd == "old-entry":
        _print(service.old_entry_view(args.original_no))
        return 0

    if args.cmd == "signability":
        _print(service.signability({"original_no": args.original_no, "voyage_no": args.voyage_no}))
        return 0

    if args.cmd == "scheduling":
        _print(service.scheduling_check({"original_no": args.original_no, "voyage_no": args.voyage_no}))
        return 0

    if args.cmd == "accept":
        _print(service.accept_receipt(args.receipt_no, {"accepted_by": args.by}))
        return 0

    if args.cmd == "todos":
        _print({"items": service.list_todos(voyage_no=args.voyage)})
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
