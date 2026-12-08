"""批次 CSV 的健壮解析与失败重试。

每个扫描车导出文件是一个 ``BatchSource``。解析按行流式进行，单行列数/数值
错误被记录为 ``line_errors`` 而不是拖垮整个批次；只有表头缺失、CSV 结构
致命错误或读取失败才会让批次进入 ``failed``，并由 :func:`parse_batch`
按次数重试（最后一批写入未完成时，重试通常能读到完整文件）。

重试与已确认格的幂等由上层 ledger / pipeline 保证：同一批次按内容 SHA-256
登记，同一物理格的确认按 ``cell_key`` 去重。
"""

from __future__ import annotations

import csv
import hashlib
import io
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .units import cell_key

# 标准表头（顺序无关），与 backend/src/business/profile.json 对齐。
REQUIRED_HEADERS = {"scan_id", "strip", "cell", "delta_mm", "repeat_mm"}
OPTIONAL_HEADERS = {"sample_id", "split", "unit", "unit_mm", "batch_unit", "batch_id"}

# 容忍现场导出的别名表头。
HEADER_ALIASES = {
    "sample_id": "sample_id",
    "测格流水号": "sample_id",
    "split": "split",
    "测次用途": "split",
    "scan_id": "scan_id",
    "测次编号": "scan_id",
    "scan": "scan_id",
    "strip": "strip",
    "条带": "strip",
    "cell": "cell",
    "格号": "cell",
    "沿条带格号": "cell",
    "delta_mm": "delta_mm",
    "delta": "delta_mm",
    "主测头高差（mm）": "delta_mm",
    "主测头高差": "delta_mm",
    "repeat_mm": "repeat_mm",
    "repeat": "repeat_mm",
    "副测头高差（mm）": "repeat_mm",
    "副测头高差": "repeat_mm",
    "unit": "unit",
    "unit_mm": "unit",
    "单位": "unit",
}

VALID_STRIPS = ("东侧", "中线", "西侧")
VALID_SPLITS = ("拟合", "留出", "待排程")
DEFAULT_SPLIT = "待排程"


class BatchParseError(ValueError):
    """批次无法解析（表头/结构/读取层面的致命错误）。"""


@dataclass
class BatchSource:
    """一个待导入批次：内联文本、文件路径或可注入的读取器（用于重试测试）。"""

    batch_id: str
    name: str
    csv_text: str | None = None
    path: str | Path | None = None
    declared_unit: str | None = None
    canonical: bool = False
    reader: Callable[["BatchSource"], str] | None = None

    def content_sha256(self, text: str | None = None) -> str:
        payload = text if text is not None else (self.csv_text or "")
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass
class ParsedBatch:
    batch_id: str
    name: str
    sha256: str
    rows: list[dict[str, Any]] = field(default_factory=list)
    line_errors: list[dict[str, Any]] = field(default_factory=list)
    header: list[str] = field(default_factory=list)
    attempts: int = 0
    events: list[dict[str, Any]] = field(default_factory=list)
    status: str = "ok"  # ok | failed
    error: str | None = None
    declared_unit: str | None = None
    canonical: bool = False

    def to_log(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "name": self.name,
            "sha256": self.sha256,
            "status": self.status,
            "attempts": self.attempts,
            "row_count": len(self.rows),
            "line_error_count": len(self.line_errors),
            "error": self.error,
            "declared_unit": self.declared_unit,
            "canonical": self.canonical,
            "events": self.events,
        }


def read_source_text(source: BatchSource) -> str:
    if source.reader is not None:
        return source.reader(source)
    if source.csv_text is not None:
        return source.csv_text
    if source.path is not None:
        path = Path(source.path)
        if not path.is_file():
            raise BatchParseError(f"批次文件不存在：{path}")
        return path.read_text(encoding="utf-8-sig")
    raise BatchParseError(f"批次 {source.batch_id} 没有可读取的 CSV 内容。")


def _normalize_header(raw_header: list[str]) -> list[str]:
    normalized: list[str] = []
    for item in raw_header:
        name = (item or "").strip().lstrip("﻿")
        normalized.append(HEADER_ALIASES.get(name, name))
    return normalized


def _coerce_number(value: str, line: int, field_name: str) -> float:
    text = (value or "").strip()
    if not text:
        raise ValueError(f"第 {line} 行「{field_name}」为空")
    try:
        number = float(text)
    except ValueError as exc:
        raise ValueError(f"第 {line} 行「{field_name}」不是数字：{text!r}") from exc
    if number != number or number in (float("inf"), float("-inf")):
        raise ValueError(f"第 {line} 行「{field_name}」不是有限数字")
    return number


def parse_csv_text(text: str, source: BatchSource) -> ParsedBatch:
    """解析单批 CSV。行级问题进 ``line_errors``，致命问题抛 ``BatchParseError``。"""
    if text is None or not text.strip():
        raise BatchParseError(f"批次 {source.batch_id} 内容为空。")
    reader = csv.reader(io.StringIO(text.lstrip("﻿"), newline=""))
    try:
        raw_header = next(reader)
    except StopIteration as exc:
        raise BatchParseError(f"批次 {source.batch_id} 缺少表头。") from exc
    except csv.Error as exc:
        raise BatchParseError(f"批次 {source.batch_id} CSV 结构错误：{exc}") from exc

    header = _normalize_header(raw_header)
    header_set = set(header)
    missing = REQUIRED_HEADERS - header_set
    if missing:
        raise BatchParseError(
            f"批次 {source.batch_id} 表头缺少必需列：{', '.join(sorted(missing))}；"
            f"实际表头：{', '.join(h for h in header if h)}"
        )
    if len(header) != len(set(header)):
        raise BatchParseError(f"批次 {source.batch_id} 表头存在重复列：{header}")

    batch = ParsedBatch(
        batch_id=source.batch_id,
        name=source.name,
        sha256=source.content_sha256(text),
        header=header,
        declared_unit=source.declared_unit,
        canonical=source.canonical,
    )
    index = {name: i for i, name in enumerate(header)}
    seen_keys: set[tuple[str, str, int]] = set()

    for line_number, record in enumerate(reader, start=2):
        if record is None or (len(record) == 1 and not record[0].strip()):
            continue  # 空行
        if len(record) != len(header):
            batch.line_errors.append(
                {"line": line_number, "reason": "列数与表头不符", "raw": record[:8]}
            )
            continue
        values = {name: record[i].strip() for name, i in index.items()}
        try:
            strip = values["strip"]
            if strip not in VALID_STRIPS:
                raise ValueError(f"条带应为 {' / '.join(VALID_STRIPS)}，实际 {strip!r}")
            cell_value = values["cell"]
            cell_float = _coerce_number(cell_value, line_number, "cell")
            if int(cell_float) != cell_float or not 1 <= int(cell_float) <= 120:
                raise ValueError("格号必须是 1–120 的整数")
            cell = int(cell_float)
            scan_id = values["scan_id"]
            if not scan_id:
                raise ValueError("scan_id 不能为空")
            delta_raw = _coerce_number(values["delta_mm"], line_number, "delta_mm")
            repeat_raw = _coerce_number(values["repeat_mm"], line_number, "repeat_mm")
            split = values.get("split") or DEFAULT_SPLIT
            if split not in VALID_SPLITS:
                split = DEFAULT_SPLIT  # 现场导出的新用途标记统一按今晚待排程处理
            unit_hint = values.get("unit") or source.declared_unit
            sample_id = values.get("sample_id") or f"{source.batch_id}-{scan_id}-{strip}{cell:02d}"
        except ValueError as exc:
            batch.line_errors.append({"line": line_number, "reason": str(exc), "raw": record[:8]})
            continue

        dedup_key = (scan_id, strip, cell)
        if dedup_key in seen_keys:
            batch.line_errors.append(
                {"line": line_number, "reason": f"测次 {scan_id} 的 {strip} {cell} 格重复", "raw": record[:8]}
            )
            continue
        seen_keys.add(dedup_key)

        batch.rows.append(
            {
                "sample_id": sample_id,
                "split": split,
                "scan_id": scan_id,
                "strip": strip,
                "cell": cell,
                "cell_key": cell_key(strip, cell),
                "delta_raw": delta_raw,
                "repeat_raw": repeat_raw,
                "unit_hint": unit_hint,
                "line": line_number,
            }
        )

    if not batch.rows and not batch.line_errors:
        raise BatchParseError(f"批次 {source.batch_id} 没有任何数据行。")
    return batch


def parse_batch(
    source: BatchSource,
    *,
    max_attempts: int = 3,
    backoff_seconds: float = 0.05,
    sleeper: Callable[[float], None] = time.sleep,
    timer: Callable[[], float] = time.perf_counter,
) -> ParsedBatch:
    """解析一个批次，致命失败时重试（默认最多 3 次）。

    最后一批常因测量车仍在写文件而首次解析失败；重试重新读取源（文件或
    注入读取器），成功后返回带 ``attempts`` 与事件日志的结果。
    """
    events: list[dict[str, Any]] = []
    last_error: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        started = timer()
        try:
            text = read_source_text(source)
            parsed = parse_csv_text(text, source)
            parsed.attempts = attempt
            parsed.events = events + [
                {
                    "attempt": attempt,
                    "ok": True,
                    "elapsed_ms": round((timer() - started) * 1000, 3),
                    "rows": len(parsed.rows),
                    "line_errors": len(parsed.line_errors),
                }
            ]
            return parsed
        except (BatchParseError, OSError, csv.Error) as exc:
            last_error = exc
            events.append(
                {
                    "attempt": attempt,
                    "ok": False,
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                    "elapsed_ms": round((timer() - started) * 1000, 3),
                }
            )
            if attempt < max_attempts and backoff_seconds > 0:
                sleeper(backoff_seconds * attempt)
    return ParsedBatch(
        batch_id=source.batch_id,
        name=source.name,
        sha256="",
        attempts=max_attempts,
        events=events,
        status="failed",
        error=str(last_error) if last_error else "解析失败",
        declared_unit=source.declared_unit,
        canonical=source.canonical,
    )


def discover_csv_paths(inputs: list[str | Path]) -> list[Path]:
    """把文件/目录参数展开为排序后的 CSV 路径列表。"""
    paths: list[Path] = []
    for item in inputs:
        path = Path(item)
        if path.is_dir():
            paths.extend(sorted(p for p in path.iterdir() if p.is_file() and p.suffix.lower() == ".csv"))
        elif path.is_file():
            paths.append(path)
        else:
            raise FileNotFoundError(f"输入路径不存在：{path}")
    # 去重并保持稳定顺序。
    unique = {p.resolve(): p for p in paths}
    return [unique[key] for key in sorted(unique)]
