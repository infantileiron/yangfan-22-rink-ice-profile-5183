"""物理量单位核实与跨批次对齐。

夜班混排事故的根因是：扫描车新批的数值约为旧表的 1000 倍（设备实际输出
微米级计数，CSV 表头仍写作 ``delta_mm`` / ``repeat_mm``）。若直接按表头
口径送入阈值，同一 ``(条带, 格号)`` 会在旧表与新批中得到相差千倍的高低点。

本模块的核实原则：

1. 不盲信表头/列名声明的单位，先按冰面高差的物理量程（±15 mm）筛选候选
   换算因子；
2. 表头口径与物理量程自洽的批次（旧表）作为已核实基准；
3. 口径被数据否定的批次，必须与已核实基准中**同条带同格**的读数对齐
   （残差、符号一致、足够多的重合格），才能判定单位已核实；
4. 仅有量程巧合、缺少对齐证据的批次一律判定为 ``unverified``，其格点只能
   进入补测清单，不得进入已确认刮程段。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from statistics import median
from typing import Any, Iterable

CANONICAL_UNIT = "mm"

# 与 src/business/profile.json 中 delta_mm/repeat_mm 的物理口径一致。
HARD_RANGE_MM = 15.0
# 至少这么多比例的读数落在硬量程内，才认为该换算因子物理成立。
ENVELOPE_FRACTION = 0.99
# 双测头差值阈值，沿用业务规则 GAUGE_LIMIT_MM。
GAUGE_LIMIT_MM = 0.25
# 跨批次对齐至少需要的同格重合数。
ALIGN_MIN_KEYS = 3
# 对齐中位残差上限（mm）：两轮测量的正常噪声远小于此。
ALIGN_TOL_MM = 0.5
# 强符号一致比例下限。
SIGN_AGREEMENT = 0.9

# 原始数值 -> 标准 mm 的候选因子。新批“约千倍”对应 1e-3。
CANDIDATE_SCALES: tuple[tuple[float, str], ...] = (
    (1.0, "mm（表头口径）"),
    (1e-3, "µm/0.001 mm（新批约千倍）"),
    (1000.0, "m（米）"),
    (1e-2, "cm（厘米）"),
    (1e-6, "nm（纳米）"),
)

# 可信任的显式单位声明（来自批次清单/复核员录入，而非 CSV 表头）。
DECLARED_SCALE: dict[str, float] = {
    "mm": 1.0,
    "millimeter": 1.0,
    "millimeters": 1.0,
    "毫米": 1.0,
    "m": 1000.0,
    "meter": 1000.0,
    "metre": 1000.0,
    "米": 1000.0,
    "cm": 10.0,
    "centimeter": 10.0,
    "厘米": 10.0,
    "um": 1e-3,
    "μm": 1e-3,
    "µm": 1e-3,
    "micrometer": 1e-3,
    "微米": 1e-3,
    "0.001mm": 1e-3,
    "count": 1e-3,
    "nm": 1e-6,
    "nanometer": 1e-6,
    "纳米": 1e-6,
}


def cell_key(strip: str, cell: int | str) -> str:
    """同条带同格的稳定物理身份键。"""
    return f"{strip}#{int(cell)}"


def _clean_unit(value: str | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip().lower().replace(" ", "")
    return text or None


def declared_scale(unit: str | None) -> float | None:
    text = _clean_unit(unit)
    if text is None:
        return None
    return DECLARED_SCALE.get(text)


def envelope_fraction(values_mm: Iterable[float], bound: float = HARD_RANGE_MM) -> float:
    values = [v for v in values_mm if v is not None and math_finite(v)]
    if not values:
        return 0.0
    inside = sum(1 for v in values if abs(v) <= bound)
    return inside / len(values)


def math_finite(value: float) -> bool:
    import math

    return math.isfinite(value)


def _row_means(raw_rows: list[dict[str, Any]], factor: float) -> dict[str, list[float]]:
    """按 cell_key 汇总每个原始行的双测头均值（换算到 mm）。"""
    grouped: dict[str, list[float]] = {}
    for row in raw_rows:
        delta = row.get("delta_raw")
        repeat = row.get("repeat_raw")
        if not isinstance(delta, (int, float)) or not isinstance(repeat, (int, float)):
            continue
        if not (math_finite(delta) and math_finite(repeat)):
            continue
        key = row["cell_key"]
        grouped.setdefault(key, []).append((float(delta) + float(repeat)) / 2.0 * factor)
    return grouped


def alignment_metrics(
    raw_rows: list[dict[str, Any]],
    factor: float,
    references: dict[str, list[float]] | None,
) -> dict[str, Any]:
    """把候选因子换算后的批次读数与已核实基准按同格对齐。"""
    if not references:
        return {"matched_keys": 0, "residual_mm": None, "sign_agreement": None, "magnitude_ratio": None}
    batch_groups = _row_means(raw_rows, factor)
    residuals: list[float] = []
    sign_hits = 0
    sign_total = 0
    batch_centers: list[float] = []
    ref_centers: list[float] = []
    for key, ref_values in references.items():
        batch_values = batch_groups.get(key)
        if not batch_values or not ref_values:
            continue
        batch_center = median(batch_values)
        ref_center = median(ref_values)
        residuals.append(abs(batch_center - ref_center))
        batch_centers.append(abs(batch_center))
        ref_centers.append(abs(ref_center))
        if abs(ref_center) >= 0.35 or abs(batch_center) >= 0.35:
            sign_total += 1
            if (batch_center > 0) == (ref_center > 0):
                sign_hits += 1
    if not residuals:
        return {"matched_keys": 0, "residual_mm": None, "sign_agreement": None, "magnitude_ratio": None}
    ref_magnitude = median(ref_centers)
    batch_magnitude = median(batch_centers)
    magnitude_ratio = round(batch_magnitude / ref_magnitude, 4) if ref_magnitude > 1e-9 else None
    return {
        "matched_keys": len(residuals),
        "residual_mm": round(median(residuals), 6),
        "sign_agreement": round(sign_hits / sign_total, 4) if sign_total else None,
        "magnitude_ratio": magnitude_ratio,
    }


def evaluate_scales(raw_rows: list[dict[str, Any]], references: dict[str, list[float]] | None = None) -> list[dict[str, Any]]:
    """对全部候选因子计算量程、双测头一致性与对齐指标。"""
    evaluations: list[dict[str, Any]] = []
    for factor, label in CANDIDATE_SCALES:
        scaled: list[float] = []
        gaps: list[float] = []
        for row in raw_rows:
            delta = row.get("delta_raw")
            repeat = row.get("repeat_raw")
            if not isinstance(delta, (int, float)) or not isinstance(repeat, (int, float)):
                continue
            if not (math_finite(delta) and math_finite(repeat)):
                continue
            scaled.extend((float(delta) * factor, float(repeat) * factor))
            gaps.append(abs(float(delta) - float(repeat)) * factor)
        align = alignment_metrics(raw_rows, factor, references)
        evaluations.append(
            {
                "scale_to_mm": factor,
                "unit_label": label,
                "envelope_fraction": round(envelope_fraction(scaled), 6),
                "gauge_fraction": round(
                    sum(1 for g in gaps if g <= GAUGE_LIMIT_MM) / len(gaps), 6
                )
                if gaps
                else 0.0,
                **align,
            }
        )
    return evaluations


@dataclass
class UnitVerdict:
    batch_id: str
    verified: bool
    scale_to_mm: float | None
    unit_label: str
    evidence: str
    reason: str
    raw_unit_hint: str | None = "mm"
    declared_scale: float | None = None
    envelope_fraction: float = 0.0
    gauge_fraction: float = 0.0
    matched_keys: int = 0
    alignment_residual_mm: float | None = None
    sign_agreement: float | None = None
    magnitude_ratio: float | None = None
    candidates: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _candidate_for(evaluation: list[dict[str, Any]], factor: float) -> dict[str, Any] | None:
    for item in evaluation:
        if abs(item["scale_to_mm"] - factor) < 1e-12:
            return item
    return None


def verdict_from_evaluation(
    batch_id: str,
    evaluation: list[dict[str, Any]],
    *,
    declared_unit: str | None = None,
    header_unit: str | None = "mm",
    references: dict[str, list[float]] | None = None,
) -> UnitVerdict:
    """根据候选评估给出单位核实结论。

    判定顺序：显式/表头声明口径若通过物理量程 → 自洽核实；否则在通过量程的
    候选中寻找与已核实基准同格对齐的因子；都不满足则不核实。
    """
    hint = declared_unit or header_unit or "mm"
    decl_factor = declared_scale(declared_unit) if declared_unit else declared_scale(header_unit)

    base = UnitVerdict(
        batch_id=batch_id,
        verified=False,
        scale_to_mm=None,
        unit_label="未确定",
        evidence="none",
        reason="没有可用的数值行。",
        raw_unit_hint=hint,
        declared_scale=decl_factor,
        candidates=evaluation,
    )
    if not evaluation or all(item["envelope_fraction"] <= 0 for item in evaluation):
        return base

    # 1) 声明口径（CSV 列名 _mm 或批次清单显式单位）与物理量程自洽。
    if decl_factor is not None:
        declared_candidate = _candidate_for(evaluation, decl_factor)
        if declared_candidate is not None and declared_candidate["envelope_fraction"] >= ENVELOPE_FRACTION:
            base.verified = True
            base.scale_to_mm = decl_factor
            base.unit_label = declared_candidate["unit_label"]
            base.evidence = "declared_envelope" if declared_unit else "header_envelope"
            base.reason = (
                f"声明单位 {hint} 的换算结果有 {declared_candidate['envelope_fraction']:.2%} 落在 "
                f"±{HARD_RANGE_MM:g} mm 物理量程内，双测头差合格比例 "
                f"{declared_candidate['gauge_fraction']:.2%}。"
            )
            _fill_metrics(base, declared_candidate)
            return base

    # 2) 声明口径被数据否定：找量程成立且能与旧表同格对齐的候选。
    #    对齐要求：重合格足够、中位残差小、符号一致、换算后量级与基准同阶
    #    （量级比 0.5–2），防止 1e-6 这类“把值压成近零”的伪候选钻过闸门。
    envelope_passing = [item for item in evaluation if item["envelope_fraction"] >= ENVELOPE_FRACTION]
    aligned = [
        item
        for item in envelope_passing
        if item["matched_keys"] >= ALIGN_MIN_KEYS
        and item["residual_mm"] is not None
        and item["residual_mm"] <= ALIGN_TOL_MM
        and (item["sign_agreement"] is None or item["sign_agreement"] >= SIGN_AGREEMENT)
        and item.get("magnitude_ratio") is not None
        and 0.5 <= item["magnitude_ratio"] <= 2.0
    ]
    if aligned:
        best = min(
            aligned,
            key=lambda item: (
                item["residual_mm"],
                abs((item.get("magnitude_ratio") or 1.0) - 1.0),
                -item["envelope_fraction"],
            ),
        )
        base.verified = True
        base.scale_to_mm = best["scale_to_mm"]
        base.unit_label = best["unit_label"]
        base.evidence = "cross_alignment"
        base.reason = (
            f"表头/声明口径 {hint} 不成立（量程通过率 "
            f"{(_candidate_for(evaluation, decl_factor) or {}).get('envelope_fraction', 0):.2%}）；"
            f"候选因子 {best['scale_to_mm']:g} 使 {best['envelope_fraction']:.2%} 读数进入量程，"
            f"并与已核实旧表 {best['matched_keys']} 个同条带同格读数对齐"
            f"（中位残差 {best['residual_mm']} mm，符号一致 {best['sign_agreement']}，"
            f"量级比 {best['magnitude_ratio']}）。"
        )
        _fill_metrics(base, best)
        return base

    # 3) 量程巧合但没有对齐证据（或对齐残差过大）：不得核实。
    if envelope_passing:
        best = max(envelope_passing, key=lambda item: item["envelope_fraction"])
        base.scale_to_mm = best["scale_to_mm"]
        base.unit_label = best["unit_label"]
        base.evidence = "envelope_only"
        if references:
            base.reason = (
                f"候选因子 {best['scale_to_mm']:g} 虽使读数进入量程，但与已核实基准的同格对齐"
                f"不满足要求（重合 {best['matched_keys']} 格，残差 {best['residual_mm']}）。"
            )
        else:
            base.reason = (
                f"候选因子 {best['scale_to_mm']:g} 仅通过量程检查，缺少旧表同格物理对齐证据，"
                "单位不能确认。"
            )
        _fill_metrics(base, best)
        return base

    base.reason = "所有候选换算因子都无法让绝大多数读数进入 ±15 mm 物理量程，单位口径不成立。"
    return base


def _fill_metrics(verdict: UnitVerdict, candidate: dict[str, Any]) -> None:
    verdict.envelope_fraction = candidate["envelope_fraction"]
    verdict.gauge_fraction = candidate["gauge_fraction"]
    verdict.matched_keys = candidate["matched_keys"]
    verdict.alignment_residual_mm = candidate["residual_mm"]
    verdict.sign_agreement = candidate["sign_agreement"]
    verdict.magnitude_ratio = candidate.get("magnitude_ratio")


def verify_batch(
    raw_rows: list[dict[str, Any]],
    references: dict[str, list[float]] | None = None,
    *,
    declared_unit: str | None = None,
    header_unit: str | None = "mm",
    batch_id: str = "batch",
) -> UnitVerdict:
    """便捷入口：评估并给出单个批次的单位结论。"""
    evaluation = evaluate_scales(raw_rows, references)
    return verdict_from_evaluation(
        batch_id,
        evaluation,
        declared_unit=declared_unit,
        header_unit=header_unit,
        references=references,
    )


def build_references(verified_rows: list[dict[str, Any]]) -> dict[str, list[float]]:
    """从已核实、已换算到 mm 的观测行构建 ``cell_key -> [均值 mm]`` 基准。"""
    references: dict[str, list[float]] = {}
    for row in verified_rows:
        key = row["cell_key"]
        references.setdefault(key, []).append(float(row["mean_mm"]))
    return references
