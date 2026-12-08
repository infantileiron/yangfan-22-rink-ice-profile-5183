"""命令行入口：把混排批次交付为可签发刮程与补测清单。

示例：

    python -m src.business.delivery.cli run \
        --input /workspace/deliverables/input_batches \
        --out /workspace/deliverables \
        --ledger /workspace/deliverables/交接台账.json \
        --approve 东侧#2,东侧#3 --reviewer reviewer@demo.local

    python -m src.business.delivery.cli recheck \
        --ledger /workspace/deliverables/交接台账.json \
        --key 西侧#18 --csv /path/to/remeasure.csv
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .batches import BatchSource, discover_csv_paths
from .ledger import DeliveryLedger
from .pipeline import recheck_cell, run_delivery


def _load_manifest(path: str | None) -> dict[str, dict[str, Any]]:
    if not path:
        return {}
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    entries: dict[str, dict[str, Any]] = {}
    raw_batches = payload.get("batches", payload if isinstance(payload, list) else [])
    if isinstance(raw_batches, dict):
        for name, meta in raw_batches.items():
            entries[name] = meta or {}
    else:
        for item in raw_batches:
            name = item.get("file") or item.get("name")
            if name:
                entries[Path(name).name] = item
    return entries


def _build_sources(inputs: list[str], manifest_path: str | None) -> list[BatchSource]:
    manifest = _load_manifest(manifest_path)
    manifest_dir = Path(manifest_path).resolve().parent if manifest_path else None
    paths = discover_csv_paths(inputs)
    sources: list[BatchSource] = []
    for index, path in enumerate(paths, start=1):
        meta = manifest.get(path.name, {})
        csv_path = path
        if meta.get("file") and manifest_dir and not Path(meta["file"]).is_absolute():
            candidate = manifest_dir / meta["file"]
            if candidate.exists():
                csv_path = candidate
        batch_id = meta.get("batch_id") or Path(meta.get("file", path.name)).stem
        sources.append(
            BatchSource(
                batch_id=str(batch_id),
                name=meta.get("name") or path.name,
                path=csv_path,
                declared_unit=meta.get("unit"),
                canonical=bool(meta.get("canonical", False)),
            )
        )
    return sources


def _parse_keys(value: str | None) -> list[str]:
    if not value:
        return []
    return [part.strip() for part in value.replace("，", ",").split(",") if part.strip()]


def cmd_run(args: argparse.Namespace) -> int:
    sources = _build_sources(args.input, args.manifest)
    if not sources:
        print("未发现任何 CSV 批次。", file=sys.stderr)
        return 2
    report = run_delivery(
        sources,
        out_dir=args.out,
        ledger_path=args.ledger,
        scrape_z=args.scrape_z,
        approve_keys=_parse_keys(args.approve),
        reviewer=args.reviewer,
        note=args.note,
        max_parse_attempts=args.retries,
    )
    summary = {
        "delivery_id": report["delivery_id"],
        "out_dir": str(Path(args.out).resolve()) if args.out else None,
        "artifacts": report["artifacts"],
        "inputs": report["inputs"],
        "performance": report["performance"],
        "segments": [
            {
                "segment_id": s["segment_id"],
                "strip": s["strip"],
                "range": f"{s['from_cell']}-{s['through_cell']}",
                "cells": s["cell_keys"],
            }
            for s in report["segments"]
        ],
        "queue_counts": {category: len(keys) for category, keys in report["queue_groups"].items()},
        "confirmed_keys": report["confirmed_keys"],
        "consistent": report["consistent"],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if report["consistent"] else 3


def cmd_recheck(args: argparse.Namespace) -> int:
    csv_text = Path(args.csv).read_text(encoding="utf-8-sig")
    result = recheck_cell(
        DeliveryLedger.load_or_create(args.ledger),
        args.key,
        csv_text,
        declared_unit=args.unit,
        scrape_z=args.scrape_z,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="delivery-cli", description="夜班混排批次的单位对齐、刮程交付与补测复核。")
    sub = parser.add_subparsers(dest="command", required=True)

    run_parser = sub.add_parser("run", help="解析批次并生成刮程/补测交付物")
    run_parser.add_argument("--input", nargs="+", required=True, help="CSV 文件或包含 CSV 的目录（可多个）")
    run_parser.add_argument("--out", required=True, help="交付物输出目录")
    run_parser.add_argument("--ledger", default=None, help="交接台账 JSON 路径（默认 <out>/交接台账.json）")
    run_parser.add_argument("--manifest", default=None, help="批次清单 JSON（声明 unit/canonical/batch_id）")
    run_parser.add_argument("--scrape-z", type=float, default=1.55, help="Yeo–Johnson 正向阈值（默认 1.55）")
    run_parser.add_argument("--approve", default=None, help="本次签发的 cell_key，逗号分隔，如 东侧#2,东侧#3")
    run_parser.add_argument("--reviewer", default="夜班复核员", help="签发人")
    run_parser.add_argument("--note", default="21:40 班次交付：勾选同条带连续刮程格。", help="签发备注")
    run_parser.add_argument("--retries", type=int, default=3, help="批次解析失败重试次数（默认 3）")
    run_parser.set_defaults(func=cmd_run)

    recheck_parser = sub.add_parser("recheck", help="对补测清单中的格提交新读数并复核")
    recheck_parser.add_argument("--ledger", required=True, help="交接台账 JSON 路径")
    recheck_parser.add_argument("--key", required=True, help="cell_key，如 西侧#18")
    recheck_parser.add_argument("--csv", required=True, help="补测读数 CSV（标准表头，单位 mm）")
    recheck_parser.add_argument("--unit", default="mm", help="补测 CSV 的单位口径（默认 mm）")
    recheck_parser.add_argument("--scrape-z", type=float, default=1.55)
    recheck_parser.set_defaults(func=cmd_recheck)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
