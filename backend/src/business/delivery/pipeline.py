"""夜班批量交付编排：解析重试 → 单位核实对齐 → 分流 → 连续段 → 台账 → 交付物。

一次 :func:`run_delivery` 对应 21:40 前的一次交付动作：即使个别批次解析
失败或单位未核实，也会产出可签发刮程与补测清单，交接不停车。
"""

from __future__ import annotations

import resource
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from . import artifacts
from .batches import BatchSource, ParsedBatch, parse_batch
from .ledger import DeliveryLedger
from .reconcile import (
    DEFAULT_SCRAPE_Z,
    align_cells,
    assert_consistent,
    build_cell_rows,
    build_queue_items,
    build_segments,
    consistency_checks,
    evaluate_recheck_readings,
)
from .units import UnitVerdict, build_references, evaluate_scales, verdict_from_evaluation


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def new_delivery_id() -> str:
    return "DL-" + uuid.uuid4().hex[:12].upper()


def peak_rss_mib() -> float:
    # Linux 下 ru_maxrss 单位为 KiB。
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 2)


def _normalize_observation(row: dict[str, Any], verdict: UnitVerdict, *, batch_name: str) -> dict[str, Any]:
    scale = float(verdict.scale_to_mm or 1.0)
    delta = float(row["delta_raw"]) * scale
    repeat = float(row["repeat_raw"]) * scale
    return {
        "sample_id": row["sample_id"],
        "split": row["split"],
        "scan_id": row["scan_id"],
        "strip": row["strip"],
        "cell": row["cell"],
        "cell_key": row["cell_key"],
        "delta_mm": delta,
        "repeat_mm": repeat,
        "mean_mm": (delta + repeat) / 2.0,
        "gauge_mm": abs(delta - repeat),
        "unit_scale": scale,
        "unit_label": verdict.unit_label,
        "unit_evidence": verdict.evidence,
        "batch_id": row.get("batch_id") or row.get("_batch_id") or "unknown",
        "batch_name": batch_name,
        "line": row.get("line"),
    }


def _fit_transform_model(verified_rows: list[dict[str, Any]]) -> tuple[Any, dict[str, Any] | None]:
    """仅用已核实的拟合格拟合 Yeo–Johnson；数据不足或依赖异常时退化为物理阈值。"""
    fit_values = [
        row["mean_mm"]
        for row in verified_rows
        if row["split"] == "拟合" and row["gauge_mm"] <= 0.25
    ]
    if len(fit_values) < 24:
        return None, {"fitted": False, "reason": f"可信拟合格仅 {len(fit_values)} 个（需 24），本次按物理阈值分流。"}
    if max(fit_values) - min(fit_values) <= 1e-6:
        return None, {"fitted": False, "reason": "拟合格高度无变化，无法拟合变换。"}
    try:
        from src.business.transforms import fit_reference

        model = fit_reference(fit_values)
        return model, {"fitted": True, "fit_cells": len(fit_values), "lambda": round(float(model.lambdas_[0]), 5)}
    except Exception as exc:  # 变换模型是增强项，不能让交接停住
        return None, {"fitted": False, "reason": f"Yeo–Johnson 拟合失败，退化为物理阈值：{type(exc).__name__}: {exc}"}


def _score_alignments(
    alignments: dict[str, Any], model: Any
) -> dict[str, float] | None:
    if model is None:
        return None
    from src.business.transforms import transformed_scores

    ordered_keys = sorted(alignments, key=lambda k: ({"东侧": 0, "中线": 1, "西侧": 2}[alignments[k].strip], alignments[k].cell))
    values = [alignments[k].aligned_mean_mm for k in ordered_keys]
    scores = transformed_scores(model, values)
    return dict(zip(ordered_keys, (float(s) for s in scores)))


def run_delivery(
    sources: Sequence[BatchSource],
    *,
    out_dir: str | Path | None = None,
    ledger_path: str | Path | None = None,
    scrape_z: float = DEFAULT_SCRAPE_Z,
    approve_keys: Sequence[str] | None = None,
    reviewer: str = "夜班复核员",
    note: str = "21:40 班次交付：勾选同条带连续刮程格。",
    delivery_id: str | None = None,
    max_parse_attempts: int = 3,
) -> dict[str, Any]:
    """执行一次完整交付分析，返回可 JSON 序列化的报告，并按需写产物与台账。"""
    started = time.perf_counter()
    stage_ms: dict[str, float] = {}

    def mark(name: str, t0: float) -> None:
        stage_ms[name] = round((time.perf_counter() - t0) * 1000.0, 2)

    if not sources:
        raise ValueError("至少需要一个批次。")
    delivery_id = delivery_id or new_delivery_id()
    out_path = Path(out_dir) if out_dir else None
    if out_path is not None:
        out_path.mkdir(parents=True, exist_ok=True)
    ledger = DeliveryLedger.load_or_create(ledger_path if ledger_path is not None else (out_path / "交接台账.json" if out_path else None))

    # 1) 批次解析（含最后一批失败重试） -------------------------------------
    t0 = time.perf_counter()
    parsed_batches: list[ParsedBatch] = [parse_batch(source, max_attempts=max_parse_attempts) for source in sources]
    source_by_id = {source.batch_id: source for source in sources}
    batch_issues: list[dict[str, Any]] = []
    for batch in parsed_batches:
        if batch.status == "failed":
            batch_issues.append(
                {
                    "kind": "batch_failed",
                    "batch_id": batch.batch_id,
                    "name": batch.name,
                    "attempts": batch.attempts,
                    "error": batch.error,
                }
            )
        for line_error in batch.line_errors:
            batch_issues.append({"kind": "line_error", "batch_id": batch.batch_id, **line_error})
    mark("parse_ms", t0)

    # 2) 单位核实：先确立表头/声明自洽的旧表基准，再逐批带同格引用对齐（不动点）
    t0 = time.perf_counter()
    initial_evaluations = {b.batch_id: evaluate_scales(b.rows) for b in parsed_batches if b.status == "ok"}
    verdicts: dict[str, UnitVerdict] = {}
    bootstrap_rows: list[dict[str, Any]] = []
    for batch in parsed_batches:
        if batch.status != "ok":
            continue
        source = source_by_id[batch.batch_id]
        verdict = verdict_from_evaluation(
            batch.batch_id,
            initial_evaluations[batch.batch_id],
            declared_unit=source.declared_unit,
            header_unit="mm",
            references=None,
        )
        if verdict.verified and verdict.evidence in ("header_envelope", "declared_envelope"):
            verdicts[batch.batch_id] = verdict
            for row in batch.rows:
                row["_batch_id"] = batch.batch_id
                bootstrap_rows.append(_normalize_observation(row, verdict, batch_name=batch.name))
    # 跨批次单位对齐只应比较同一班次口径的当前测格（待排程）；历史拟合/留出
    # 测次用于 Yeo–Johnson 标定，其跨夜随机变化不能作为同格物理对齐基准。
    reference_rows = [obs for obs in bootstrap_rows if obs["split"] == "待排程"]
    references = build_references(reference_rows)

    pending_batches = [b for b in parsed_batches if b.status == "ok" and b.batch_id not in verdicts]
    while pending_batches:
        still_pending: list[ParsedBatch] = []
        made_progress = False
        for batch in pending_batches:
            source = source_by_id[batch.batch_id]
            # 每轮用当前已核实基准重新计算对齐指标。
            evaluation = evaluate_scales(batch.rows, references)
            verdict = verdict_from_evaluation(
                batch.batch_id,
                evaluation,
                declared_unit=source.declared_unit,
                header_unit="mm",
                references=references,
            )
            verdicts[batch.batch_id] = verdict
            if verdict.verified and verdict.evidence == "cross_alignment":
                made_progress = True
                for row in batch.rows:
                    row["_batch_id"] = batch.batch_id
                    obs = _normalize_observation(row, verdict, batch_name=batch.name)
                    bootstrap_rows.append(obs)
                    if obs["split"] == "待排程":
                        references.setdefault(obs["cell_key"], []).append(obs["mean_mm"])
            else:
                still_pending.append(batch)
        if not made_progress:
            break
        pending_batches = still_pending

    verified_observations = list(bootstrap_rows)
    unverified_rows: list[dict[str, Any]] = []
    for batch in parsed_batches:
        if batch.status != "ok":
            continue
        verdict = verdicts[batch.batch_id]
        if verdict.verified:
            continue  # 已在上面的基准/对齐流程中归一化
        for row in batch.rows:
            enriched = dict(row)
            enriched["batch_id"] = batch.batch_id
            enriched["unit_verdict"] = verdict.to_dict()
            unverified_rows.append(enriched)
    mark("unit_verification_ms", t0)

    # 3) 台账登记批次（内容哈希幂等） --------------------------------------
    for batch in parsed_batches:
        verdict = verdicts.get(batch.batch_id)
        ledger.record_batch(batch.to_log(), verdict.to_dict() if verdict else None)

    # 4) 拟合变换模型（仅已核实拟合测次），再对齐今晚待排程格 ---------------
    t0 = time.perf_counter()
    model, model_info = _fit_transform_model(verified_observations)

    candidate_observations: list[dict[str, Any]] = [
        obs for obs in verified_observations if obs["split"] == "待排程"
    ]
    # 台账中经补测复核并核实单位的读数并入对齐（待补格可复核后的回流入口）。
    recheck_count = 0
    for key, stored in ledger.data.get("recheck_observations", {}).items():
        for obs in stored:
            candidate_observations.append(
                {
                    **obs,
                    "split": "待排程",
                    "batch_id": obs.get("batch_id") or "recheck-ledger",
                    "mean_mm": float(obs["mean_mm"]),
                    "gauge_mm": float(obs["gauge_mm"]),
                }
            )
            recheck_count += 1

    alignments = align_cells(candidate_observations)
    scores = _score_alignments(alignments, model)
    unverified_keys = {row["cell_key"] for row in unverified_rows}
    cell_rows = build_cell_rows(
        alignments,
        scores=scores,
        scrape_z=scrape_z,
        unverified_keys=unverified_keys,
    )
    segments = build_segments(cell_rows)
    checks = consistency_checks(cell_rows, segments)
    assert_consistent(cell_rows, segments)
    mark("align_classify_ms", t0)

    # 5) 补测清单 + 台账待办 ------------------------------------------------
    t0 = time.perf_counter()
    queue_items = build_queue_items(
        cell_rows,
        batch_issues=batch_issues,
        unverified_rows=unverified_rows,
    )
    ledger.upsert_pending(queue_items)

    # 6) 签发（幂等）与已签发交接行 ----------------------------------------
    signing: dict[str, Any] | None = None
    if approve_keys:
        signing = ledger.confirm_cells(
            cell_rows,
            segments,
            list(approve_keys),
            delivery_id=delivery_id,
            reviewer=reviewer,
            note=note,
        )
        for key in signing["new_keys"] + signing["existing_keys"]:
            if key in ledger.data["pending"]:
                ledger.data["pending"][key]["status"] = "已确认签发"
    signed_rows = ledger.signed_rows_for(cell_rows)
    mark("queue_sign_ms", t0)

    # 7) 渲染交付物 ---------------------------------------------------------
    t0 = time.perf_counter()
    artifact_names: list[str] = []
    if out_path is not None:
        verdict_map = {bid: verdict for bid, verdict in verdicts.items()}
        artifacts.write_csv(out_path / "刮程_可签发.csv", artifacts.segment_rows_for_export(segments, verdict_map), artifacts.SEGMENT_COLUMNS)
        artifacts.write_csv(out_path / "分格结论明细.csv", cell_rows, artifacts.CELL_COLUMNS)
        artifacts.write_csv(out_path / "补测清单.csv", queue_items, artifacts.QUEUE_COLUMNS)
        if signed_rows:
            artifacts.write_csv(out_path / "刮程_已签发交接.csv", artifacts.handoff_rows_for_export(signed_rows), artifacts.HANDOFF_COLUMNS)
            artifact_names.append("刮程_已签发交接.csv")
        ledger_path_saved = ledger.save()
        if ledger_path_saved:
            artifact_names.append(Path(ledger_path_saved).name)
        artifact_names = [
            "刮程_可签发.csv",
            "分格结论明细.csv",
            "补测清单.csv",
        ] + artifact_names
    mark("artifact_ms", t0)

    total_ms = round((time.perf_counter() - started) * 1000.0, 2)
    retry_events = [
        {"batch_id": b.batch_id, "name": b.name, "attempts": b.attempts, "events": b.events}
        for b in parsed_batches
        if b.attempts > 1 or b.status == "failed"
    ]
    queue_groups: dict[str, list[str]] = {}
    for item in queue_items:
        queue_groups.setdefault(item["category"], []).append(item["cell_key"] or item["batch_ids"])

    report: dict[str, Any] = {
        "delivery_id": delivery_id,
        "generated_at": now_iso(),
        "deadline": "21:40",
        "scrape_z": scrape_z,
        "consistent": all(check["ok"] for check in checks),
        "inputs": {
            "batch_count": len(sources),
            "parsed_ok": sum(1 for b in parsed_batches if b.status == "ok"),
            "failed_batches": sum(1 for b in parsed_batches if b.status == "failed"),
            "total_rows": sum(len(b.rows) for b in parsed_batches),
            "line_errors": sum(len(b.line_errors) for b in parsed_batches),
            "scan_count": len({r["scan_id"] for b in parsed_batches for r in b.rows}),
            "physical_cell_count": len(alignments),
            "recheck_observations_merged": recheck_count,
        },
        "performance": {
            "total_elapsed_ms": total_ms,
            **stage_ms,
            "peak_rss_mib": peak_rss_mib(),
            "limit_analysis_ms": 2000,
            "limit_peak_rss_mib": 300,
        },
        "model": model_info,
        "batches": [b.to_log() for b in parsed_batches],
        "unit_verdicts": {bid: verdict.to_dict() for bid, verdict in verdicts.items()},
        "retry_log": retry_events,
        "cell_rows": cell_rows,
        "segments": segments,
        "consistency_checks": checks,
        "queue_groups": queue_groups,
        "queue_items": queue_items,
        "signing": signing,
        "confirmed_keys": sorted(ledger.confirmed_keys()),
        "signed_row_count": len(signed_rows),
        "artifacts": artifact_names,
        "notes": [
            "单位以物理量程 + 同条带同格跨批次对齐核实；未核实批次的格只进补测清单。",
            "刮程段由对齐后的计划刮冰格按同条带相邻整数格合并，签发只覆盖勾选格。",
            "批次解析失败按次数重试；台账按内容哈希与 cell_key 幂等，已确认格不重复。",
            "补测复核读数写入台账后会在下次交付对齐时回流，待补格始终可复核。",
        ],
    }
    if out_path is not None:
        artifacts.write_json(out_path / "交接报告.json", report)
        if ledger.path is not None and ledger.path != (out_path / "交接台账.json"):
            ledger.save()
    return report


def recheck_cell(
    ledger: DeliveryLedger | str | Path,
    key: str,
    csv_text: str,
    *,
    declared_unit: str | None = "mm",
    scrape_z: float = DEFAULT_SCRAPE_Z,
) -> dict[str, Any]:
    """处理一张补测复核 CSV：核实单位 → 对齐单格 → 更新台账待补状态。"""
    ledger_obj = ledger if isinstance(ledger, DeliveryLedger) else DeliveryLedger.load_or_create(ledger)
    source = BatchSource(
        batch_id=f"RECHECK-{key}-{uuid.uuid4().hex[:8]}",
        name=f"补测复核-{key}",
        csv_text=csv_text,
        declared_unit=declared_unit,
    )
    parsed = parse_batch(source, max_attempts=2)
    if parsed.status != "ok":
        raise ValueError(f"补测复核 CSV 解析失败：{parsed.error}")
    verdict = verdict_from_evaluation(
        source.batch_id,
        evaluate_scales(parsed.rows),
        declared_unit=declared_unit,
        header_unit="mm",
        references=None,
    )
    if not verdict.verified:
        raise ValueError(f"补测读数单位未核实，不能作为确认依据：{verdict.reason}")
    observations = [_normalize_observation(row, verdict, batch_name=parsed.name) for row in parsed.rows]
    result = evaluate_recheck_readings(observations, scrape_z=scrape_z)
    stored_obs = [
        {
            "sample_id": obs["sample_id"],
            "scan_id": obs["scan_id"],
            "line": obs.get("line"),
            "cell_key": obs["cell_key"],
            "strip": obs["strip"],
            "cell": obs["cell"],
            "mean_mm": obs["mean_mm"],
            "gauge_mm": obs["gauge_mm"],
            "unit_scale": obs["unit_scale"],
            "batch_id": source.batch_id,
        }
        for obs in observations
    ]
    ledger_obj.add_recheck_observations(key, stored_obs)
    ledger_obj.mark_pending_recheck(key, result)
    ledger_obj.save()
    return {"verdict": result, "unit": verdict.to_dict(), "ledger_path": str(ledger_obj.path) if ledger_obj.path else None}
