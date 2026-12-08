"""同条带同格的物理量对齐、分流与连续刮程合并。

输入是已经过单位核实并换算到 mm 的观测行（可能来自 60 个测次、多个批次）。
同一 ``(strip, cell)`` 的多次读数先取稳健中位得到该冰格的物理高差，再按
夜班既有业务规则分流；只有 ``计划刮冰`` 的格按同条带相邻整数格合并为段，
并做段/格一致性校验，保证签发范围与建议范围完全一致。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from statistics import median
from typing import Any, Iterable

from .units import GAUGE_LIMIT_MM

# 与 src/business/passes.py 保持同一套业务阈值和决策词汇。
SCRAPE = "计划刮冰"
FILL = "低洼补冰"
RESURVEY = "重测网格"
CHECK_HIGH = "高点复核"
ROUTINE = "常规巡检"
UNIT_PENDING = "单位待核实"
CONFLICT = "一致性复核"

LOW_POINT_MM = -0.55
MIN_SCRAPE_MM = 0.35
VISIBLE_HIGH_MM = 0.85
DEFAULT_SCRAPE_Z = 1.55

# 同格多测次对齐后的离散度闸门（q90-q10 与极差），超过则交一致性复核。
SPREAD_Q90_Q10_MM = 1.0
SPREAD_MAX_MM = 2.0

STRIP_ORDER = {"东侧": 0, "中线": 1, "西侧": 2}
STRIP_CODE = {"东侧": "E", "中线": "M", "西侧": "W"}

# 补测清单的队列分类与顺序。
QUEUE_CATEGORIES: tuple[tuple[str, str], ...] = (
    (UNIT_PENDING, "补测-单位未核实"),
    (RESURVEY, "补测-双测头不一致"),
    (CONFLICT, "复核-同格读数冲突"),
    (FILL, "补冰-低洼"),
    (CHECK_HIGH, "复核-可见高点"),
    ("BATCH_FAILED", "补测-批次解析失败"),
    ("LINE_ERROR", "补测-异常行"),
)
QUEUE_CATEGORY_LABEL = dict(QUEUE_CATEGORIES)

ACTIONABLE_DECISIONS = {UNIT_PENDING, RESURVEY, CONFLICT, FILL, CHECK_HIGH}


@dataclass
class CellAlignment:
    cell_key: str
    strip: str
    cell: int
    means: list[float] = field(default_factory=list)
    gaps: list[float] = field(default_factory=list)
    scan_ids: set[str] = field(default_factory=set)
    batch_ids: set[str] = field(default_factory=set)
    sample_ids: list[str] = field(default_factory=list)
    representative_sample_id: str | None = None
    unit_scales: dict[str, float] = field(default_factory=dict)

    @property
    def aligned_mean_mm(self) -> float:
        return round(median(self.means), 6) if self.means else 0.0

    @property
    def gauge_gap_mm(self) -> float:
        # 用中位双测头差，避免单个测次的表头抖动决定整格命运；
        # 但持续的双测头偏差（如中线 M02 两次读数都差 0.74）仍会被保留。
        return round(median(self.gaps), 6) if self.gaps else 0.0

    @property
    def spread_q90_q10_mm(self) -> float:
        if len(self.means) < 2:
            return 0.0
        ordered = sorted(self.means)
        q90 = ordered[min(len(ordered) - 1, int(round(0.9 * (len(ordered) - 1))))]
        q10 = ordered[max(0, int(round(0.1 * (len(ordered) - 1))))]
        return round(q90 - q10, 6)

    @property
    def spread_max_mm(self) -> float:
        return round(max(self.means) - min(self.means), 6) if len(self.means) >= 2 else 0.0


def align_cells(observations: Iterable[dict[str, Any]], *, prefer_batch: str | None = None) -> dict[str, CellAlignment]:
    """把已换算到 mm 的观测按 ``(条带, 格号)`` 对齐为每格一个物理结论输入。"""
    alignments: dict[str, CellAlignment] = {}
    for obs in observations:
        key = obs["cell_key"]
        alignment = alignments.setdefault(
            key,
            CellAlignment(cell_key=key, strip=obs["strip"], cell=int(obs["cell"])),
        )
        alignment.means.append(float(obs["mean_mm"]))
        alignment.gaps.append(float(obs["gauge_mm"]))
        alignment.scan_ids.add(str(obs["scan_id"]))
        alignment.batch_ids.add(str(obs["batch_id"]))
        alignment.sample_ids.append(str(obs["sample_id"]))
        alignment.unit_scales[str(obs["batch_id"])] = float(obs.get("unit_scale", 1.0))
        if alignment.representative_sample_id is None:
            alignment.representative_sample_id = str(obs["sample_id"])
        if prefer_batch is not None and str(obs["batch_id"]) == prefer_batch:
            alignment.representative_sample_id = str(obs["sample_id"])
    return alignments


def classify_cell(
    alignment: CellAlignment,
    *,
    transformed_z: float | None = None,
    scrape_z: float = DEFAULT_SCRAPE_Z,
) -> tuple[str, str]:
    """返回 ``(决策, 原因)``。阈值与既有 ``assess_cell`` 完全一致，另加对齐闸门。"""
    height = alignment.aligned_mean_mm
    gap = alignment.gauge_gap_mm
    if gap > GAUGE_LIMIT_MM:
        return RESURVEY, f"双测头中位差值 {gap:.3f} mm 超过 {GAUGE_LIMIT_MM:g} mm，不能用均值代替实地复核。"
    if alignment.spread_q90_q10_mm > SPREAD_Q90_Q10_MM or alignment.spread_max_mm > SPREAD_MAX_MM:
        return CONFLICT, (
            f"对齐后同格测次离散过大（q90-q10={alignment.spread_q90_q10_mm:.3f} mm，"
            f"极差={alignment.spread_max_mm:.3f} mm），需现场复核后再分流。"
        )
    if height <= LOW_POINT_MM:
        return FILL, f"对齐高差 {height:.3f} mm 达到低洼阈值 {LOW_POINT_MM:g} mm，独立分流补冰。"
    z_ok = transformed_z is None or transformed_z >= scrape_z
    if height >= MIN_SCRAPE_MM and z_ok:
        if transformed_z is None:
            return SCRAPE, f"对齐均值 {height:.3f} mm ≥ {MIN_SCRAPE_MM:g} mm（无变换模型，按物理阈值放行）。"
        return SCRAPE, f"对齐均值 {height:.3f} mm ≥ {MIN_SCRAPE_MM:g} mm 且 Yeo–Johnson z={transformed_z:.2f} ≥ {scrape_z:g}。"
    if height >= VISIBLE_HIGH_MM:
        return CHECK_HIGH, f"对齐均值 {height:.3f} mm 为可见高点但未同时满足变换阈值，转高点复核。"
    return ROUTINE, f"对齐均值 {height:.3f} mm 未达到刮冰/补冰阈值。"


def build_cell_rows(
    alignments: dict[str, CellAlignment],
    *,
    scores: dict[str, float] | None = None,
    scrape_z: float = DEFAULT_SCRAPE_Z,
    unverified_keys: set[str] | None = None,
) -> list[dict[str, Any]]:
    """生成按物理位置排序的分格结论行；``unverified_keys`` 仅用于标注来源风险。"""
    rows: list[dict[str, Any]] = []
    for key in sorted(alignments, key=lambda k: (STRIP_ORDER[alignments[k].strip], alignments[k].cell)):
        alignment = alignments[key]
        z = None if scores is None else scores.get(key)
        decision, reason = classify_cell(alignment, transformed_z=z, scrape_z=scrape_z)
        rows.append(
            {
                "cell_key": key,
                "strip": alignment.strip,
                "cell": alignment.cell,
                "decision": decision,
                "reason": reason,
                "aligned_mean_mm": alignment.aligned_mean_mm,
                "gauge_difference_mm": alignment.gauge_gap_mm,
                "spread_q90_q10_mm": alignment.spread_q90_q10_mm,
                "spread_max_mm": alignment.spread_max_mm,
                "transformed_z": round(float(z), 4) if z is not None else None,
                "observation_count": len(alignment.means),
                "scan_count": len(alignment.scan_ids),
                "scan_ids": sorted(alignment.scan_ids),
                "batch_count": len(alignment.batch_ids),
                "batch_ids": sorted(alignment.batch_ids),
                "unit_scales": alignment.unit_scales,
                "sample_ids": alignment.sample_ids,
                "representative_sample_id": alignment.representative_sample_id,
                "has_unverified_source": key in (unverified_keys or set()),
                "segment_id": None,
                "confirmed": False,
            }
        )
    return rows


def build_segments(cell_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把 SCRAPE 格按同条带、相邻整数格合并为刮程段。

    用 ``cell - 枚举序号`` 恒定来识别连续区间（与既有 ``scraper_segments``
    相同的无分组陷阱写法），并赋予稳定段号。
    """
    selected = [row for row in cell_rows if row["decision"] == SCRAPE]
    selected.sort(key=lambda row: (STRIP_ORDER[row["strip"]], row["cell"]))
    segments: list[dict[str, Any]] = []
    per_strip_seq: dict[str, int] = {}
    for strip in STRIP_ORDER:
        strip_rows = [row for row in selected if row["strip"] == strip]
        seq = 0
        run: list[dict[str, Any]] = []

        def flush() -> None:
            nonlocal seq, run
            if not run:
                return
            seq += 1
            segment_id = f"SG-{STRIP_CODE[strip]}-{seq:02d}"
            cells = [row["cell"] for row in run]
            peak = max(run, key=lambda row: row["aligned_mean_mm"])
            segments.append(
                {
                    "segment_id": segment_id,
                    "strip": strip,
                    "from_cell": cells[0],
                    "through_cell": cells[-1],
                    "cell_count": len(cells),
                    "cell_keys": [row["cell_key"] for row in run],
                    "representative_samples": {
                        row["cell_key"]: row["representative_sample_id"] for row in run
                    },
                    "sample_ids": [sid for row in run for sid in row["sample_ids"]],
                    "peak_cell": peak["cell"],
                    "peak_cell_key": peak["cell_key"],
                    "peak_mean_mm": peak["aligned_mean_mm"],
                    "min_mean_mm": min(row["aligned_mean_mm"] for row in run),
                    "max_mean_mm": max(row["aligned_mean_mm"] for row in run),
                    "max_transformed_z": max(
                        (row["transformed_z"] for row in run if row["transformed_z"] is not None),
                        default=None,
                    ),
                    "scan_count": max(row["scan_count"] for row in run),
                    "batch_ids": sorted({bid for row in run for bid in row["batch_ids"]}),
                    "status": "待签发",
                }
            )
            for row in run:
                row["segment_id"] = segment_id
            run = []

        for row in strip_rows:
            if run and row["cell"] != run[-1]["cell"] + 1:
                flush()
            run.append(row)
        flush()
    return segments


def consistency_checks(cell_rows: list[dict[str, Any]], segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """段/格一致性校验；任何一项失败都说明分流或合并逻辑被破坏。"""
    checks: list[dict[str, Any]] = []
    scrape_rows = [row for row in cell_rows if row["decision"] == SCRAPE]
    scrape_keys = {row["cell_key"] for row in scrape_rows}
    segment_keys = [key for segment in segments for key in segment["cell_keys"]]

    checks.append(
        {
            "check": "segment_members_equal_scrape_cells",
            "ok": set(segment_keys) == scrape_keys and len(segment_keys) == len(set(segment_keys)),
            "detail": f"刮冰格 {len(scrape_keys)}，段成员 {len(segment_keys)}，去重后 {len(set(segment_keys))}。",
        }
    )
    contiguous_ok = True
    detail_parts: list[str] = []
    for segment in segments:
        cells = segment["cell_keys"]
        expected = [f"{segment['strip']}#{c}" for c in range(segment["from_cell"], segment["through_cell"] + 1)]
        ok = cells == expected and segment["cell_count"] == len(cells) == segment["through_cell"] - segment["from_cell"] + 1
        contiguous_ok = contiguous_ok and ok
        if not ok:
            detail_parts.append(f"{segment['segment_id']} 区间不连续或成员缺失")
    checks.append(
        {
            "check": "segments_contiguous_and_bounded",
            "ok": contiguous_ok,
            "detail": "；".join(detail_parts) or "每段均为同条带相邻整数格且端点一致。",
        }
    )
    quarantine_keys = {
        row["cell_key"]
        for row in cell_rows
        if row["decision"] in ACTIONABLE_DECISIONS or row["decision"] == ROUTINE
    }
    leaked = sorted(set(segment_keys) & quarantine_keys)
    checks.append(
        {
            "check": "quarantine_never_enters_segments",
            "ok": not leaked,
            "detail": f"进入刮程段的非刮冰格：{leaked or '无'}。",
        }
    )
    assigned = {row["cell_key"]: row["segment_id"] for row in cell_rows if row["decision"] == SCRAPE}
    assignment_ok = all(
        assigned.get(key) == segment["segment_id"]
        for segment in segments
        for key in segment["cell_keys"]
    )
    checks.append(
        {
            "check": "cell_segment_assignment_matches",
            "ok": assignment_ok,
            "detail": "分格明细中的 segment_id 与段汇总完全对应。",
        }
    )
    return checks


def assert_consistent(cell_rows: list[dict[str, Any]], segments: list[dict[str, Any]]) -> None:
    failed = [check for check in consistency_checks(cell_rows, segments) if not check["ok"]]
    if failed:
        raise AssertionError("刮程一致性校验失败：" + "; ".join(check["detail"] for check in failed))


def build_queue_items(
    cell_rows: list[dict[str, Any]],
    *,
    batch_issues: list[dict[str, Any]] | None = None,
    unverified_rows: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """汇总统一的补测/补冰/复核清单（按处理顺序稳定排序）。"""
    items: list[dict[str, Any]] = []
    category_rank = {category: idx for idx, (category, _label) in enumerate(QUEUE_CATEGORIES)}

    for row in cell_rows:
        if row["decision"] not in ACTIONABLE_DECISIONS:
            continue
        category = row["decision"]
        items.append(
            {
                "item_id": f"Q-{category_rank[category]}-{row['cell_key']}",
                "category": QUEUE_CATEGORY_LABEL[category],
                "reason_code": category,
                "cell_key": row["cell_key"],
                "strip": row["strip"],
                "cell": row["cell"],
                "scan_id": ",".join(row.get("scan_ids", [])),
                "batch_ids": ",".join(row["batch_ids"]),
                "sample_id": row["representative_sample_id"],
                "raw_delta": "",
                "raw_repeat": "",
                "unit_hint": "",
                "scale_to_mm": "",
                "aligned_mean_mm": row["aligned_mean_mm"],
                "gauge_difference_mm": row["gauge_difference_mm"],
                "detail": row["reason"],
                "status": "待补测",
            }
        )

    for issue in batch_issues or []:
        if issue.get("kind") == "batch_failed":
            items.append(
                {
                    "item_id": f"Q-BATCH-FAIL-{issue['batch_id']}",
                    "category": QUEUE_CATEGORY_LABEL["BATCH_FAILED"],
                    "reason_code": "BATCH_FAILED",
                    "cell_key": f"BATCH:{issue['batch_id']}",
                    "strip": "",
                    "cell": "",
                    "scan_id": "",
                    "batch_ids": issue["batch_id"],
                    "sample_id": "",
                    "raw_delta": "",
                    "raw_repeat": "",
                    "unit_hint": "",
                    "scale_to_mm": "",
                    "aligned_mean_mm": "",
                    "gauge_difference_mm": "",
                    "detail": f"批次 {issue['name']} 重试 {issue.get('attempts')} 次仍解析失败：{issue.get('error')}",
                    "status": "批次失败待重传",
                }
            )
        elif issue.get("kind") == "line_error":
            items.append(
                {
                    "item_id": f"Q-LINE-{issue['batch_id']}-{issue['line']}",
                    "category": QUEUE_CATEGORY_LABEL["LINE_ERROR"],
                    "reason_code": "LINE_ERROR",
                    "cell_key": "",
                    "strip": "",
                    "cell": "",
                    "scan_id": "",
                    "batch_ids": issue["batch_id"],
                    "sample_id": "",
                    "raw_delta": "",
                    "raw_repeat": "",
                    "unit_hint": "",
                    "scale_to_mm": "",
                    "aligned_mean_mm": "",
                    "gauge_difference_mm": "",
                    "detail": f"第 {issue['line']} 行：{issue['reason']}",
                    "status": "异常行待补录",
                }
            )

    for row in unverified_rows or []:
        verdict = row.get("unit_verdict") or {}
        items.append(
            {
                "item_id": f"Q-UNIT-{row['batch_id']}-{row['sample_id']}",
                "category": QUEUE_CATEGORY_LABEL[UNIT_PENDING],
                "reason_code": UNIT_PENDING,
                "cell_key": row["cell_key"],
                "strip": row["strip"],
                "cell": row["cell"],
                "scan_id": row["scan_id"],
                "batch_ids": row["batch_id"],
                "sample_id": row["sample_id"],
                "raw_delta": row["delta_raw"],
                "raw_repeat": row["repeat_raw"],
                "unit_hint": row.get("unit_hint") or "delta_mm/repeat_mm",
                "scale_to_mm": verdict.get("scale_to_mm") or "",
                "aligned_mean_mm": "",
                "gauge_difference_mm": "",
                "detail": verdict.get("reason", "单位未核实，不能进入已确认段。"),
                "status": "单位待核实",
            }
        )

    items.sort(key=lambda item: (category_rank.get(item["reason_code"], 99), item["cell_key"] or item["item_id"]))
    return items


def evaluate_recheck_readings(
    readings: list[dict[str, Any]],
    *,
    scrape_z: float = DEFAULT_SCRAPE_Z,
    scores: dict[str, float] | None = None,
) -> dict[str, Any]:
    """对补测员重新提交的单格读数做一次完整对齐与分流（待补格复核入口）。"""
    alignments = align_cells(readings)
    if len(alignments) != 1:
        raise ValueError("补测复核只接受同一 (条带, 格号) 的读数。")
    key, alignment = next(iter(alignments.items()))
    z = None if scores is None else scores.get(key)
    decision, reason = classify_cell(alignment, transformed_z=z, scrape_z=scrape_z)
    return {
        "cell_key": key,
        "strip": alignment.strip,
        "cell": alignment.cell,
        "decision": decision,
        "reason": reason,
        "aligned_mean_mm": alignment.aligned_mean_mm,
        "gauge_difference_mm": alignment.gauge_gap_mm,
        "spread_max_mm": alignment.spread_max_mm,
        "observation_count": len(alignment.means),
        "sample_ids": alignment.sample_ids,
    }
