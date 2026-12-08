"""交付物渲染：可签发刮程、分格明细、补测清单、已签发交接与报告 JSON。"""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from typing import Any, Iterable

SEGMENT_COLUMNS = [
    "segment_id",
    "strip",
    "from_cell",
    "through_cell",
    "cell_count",
    "cell_keys",
    "member_sample_ids",
    "peak_cell_key",
    "peak_mean_mm",
    "min_mean_mm",
    "max_mean_mm",
    "max_transformed_z",
    "scan_count",
    "batch_ids",
    "unit_alignment",
    "status",
]

CELL_COLUMNS = [
    "cell_key",
    "strip",
    "cell",
    "decision",
    "reason",
    "aligned_mean_mm",
    "gauge_difference_mm",
    "spread_q90_q10_mm",
    "spread_max_mm",
    "transformed_z",
    "observation_count",
    "scan_count",
    "scan_ids",
    "batch_count",
    "batch_ids",
    "representative_sample_id",
    "has_unverified_source",
    "segment_id",
    "confirmed",
]

QUEUE_COLUMNS = [
    "item_id",
    "category",
    "reason_code",
    "cell_key",
    "strip",
    "cell",
    "scan_id",
    "batch_ids",
    "sample_id",
    "raw_delta",
    "raw_repeat",
    "unit_hint",
    "scale_to_mm",
    "aligned_mean_mm",
    "gauge_difference_mm",
    "detail",
    "status",
]

HANDOFF_COLUMNS = [
    "segment_id",
    "cell_key",
    "strip",
    "cell",
    "sample_id",
    "mean_mm",
    "gauge_difference_mm",
    "transformed_z",
    "decision",
    "reviewer",
    "signed_at",
    "review_note",
]


def spreadsheet_safe(value: Any) -> Any:
    """防止 CSV 公式注入（与 src.utils.csv_data 同一策略）。"""
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def render_csv(rows: Iterable[dict[str, Any]], columns: list[str]) -> str:
    target = io.StringIO(newline="")
    writer = csv.DictWriter(target, columns, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({key: spreadsheet_safe(_csv_value(row.get(key, ""))) for key in columns})
    return target.getvalue()


def _csv_value(value: Any) -> Any:
    if isinstance(value, (list, tuple, set)):
        return ";".join(str(item) for item in value)
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    if value is None:
        return ""
    if isinstance(value, float):
        return round(value, 6)
    return value


def write_csv(path: str | Path, rows: Iterable[dict[str, Any]], columns: list[str]) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # utf-8-sig 让 Excel 直接打开中文不乱码；换行由 csv 模块的 \r\n 规则处理。
    path.write_text(render_csv(rows, columns), encoding="utf-8-sig", newline="")
    return path


def write_json(path: str | Path, payload: dict[str, Any]) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    return path


def segment_rows_for_export(segments: list[dict[str, Any]], verdicts: dict[str, UnitVerdictLike] | None = None) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for segment in segments:
        evidence = "物理量对齐后核实"
        if verdicts:
            scales = sorted(
                {
                    f"{batch}:{verdict.scale_to_mm:g}({verdict.evidence})"
                    for batch in segment["batch_ids"]
                    if (verdict := verdicts.get(batch)) is not None and verdict.verified
                }
            )
            if scales:
                evidence = "；".join(scales)
        rows.append(
            {
                **segment,
                "member_sample_ids": ";".join(segment.get("sample_ids", [])),
                "unit_alignment": evidence,
            }
        )
    return rows


class UnitVerdictLike:  # 仅用于类型提示，实际传入 UnitVerdict
    scale_to_mm: float | None
    evidence: str
    verified: bool


def handoff_rows_for_export(signed_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [dict(row) for row in signed_rows]
