"""夜班批量交付 HTTP 接口：混排批次对齐、刮程/补测交付、签发与待补格复核。

文件型台账与产物保存在 ``DELIVERY_HOME``（缺省 ``$ARTIFACTS_DIR/delivery``
或 ``/tmp/delivery-home``），与计算 worker 的数据库任务互不阻塞。
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse

from src.business.delivery import BatchSource, recheck_cell, run_delivery
from src.business.delivery.ledger import DeliveryLedger
from src.business.delivery import artifacts
from src.business.delivery.pipeline import new_delivery_id
from src.routes.dependencies import analyst, current_account, reviewer
from src.schemas.delivery import DeliveryRecheckIn, DeliveryRunIn, DeliverySignIn

log = logging.getLogger(__name__)

router = APIRouter(dependencies=[Depends(current_account)])

SCRAPE_FILE = "刮程_可签发.csv"
DETAIL_FILE = "分格结论明细.csv"
QUEUE_FILE = "补测清单.csv"
HANDOFF_FILE = "刮程_已签发交接.csv"
REPORT_FILE = "交接报告.json"


def delivery_home() -> Path:
    root = os.getenv("DELIVERY_HOME") or (Path(os.getenv("ARTIFACTS_DIR", "/tmp")) / "delivery-home")
    return Path(root)


def run_dir(delivery_id: str) -> Path:
    if not delivery_id or "/" in delivery_id or ".." in delivery_id:
        raise HTTPException(400, "非法的交付单编号。")
    return delivery_home() / "runs" / delivery_id


def report_path(delivery_id: str) -> Path:
    return run_dir(delivery_id) / "artifacts" / REPORT_FILE


def ledger_path(delivery_id: str) -> Path:
    return run_dir(delivery_id) / "ledger.json"


def load_report(delivery_id: str) -> dict:
    path = report_path(delivery_id)
    if not path.is_file():
        raise HTTPException(404, "交付单不存在或尚未完成计算。")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise HTTPException(500, "交付报告损坏。") from exc


def audit_best_effort(actor: str, action: str, subject: str) -> None:
    """审计写入失败不应让交付/签发动作失败（认证本身已依赖数据库）。"""
    try:
        from src.config.settings import Session
        from src.services.audit import record

        with Session.begin() as db:
            record(db, actor, action, subject)
    except Exception:  # pragma: no cover - 防御性
        log.exception("delivery audit write failed: %s %s", action, subject)


@router.get("/delivery/runs")
def list_delivery_runs():
    root = delivery_home() / "runs"
    items = []
    if root.is_dir():
        for path in sorted(root.glob(f"*/artifacts/{REPORT_FILE}"), key=lambda p: p.stat().st_mtime, reverse=True)[:100]:
            try:
                report = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                continue
            items.append(
                {
                    "delivery_id": report.get("delivery_id"),
                    "generated_at": report.get("generated_at"),
                    "consistent": report.get("consistent"),
                    "inputs": report.get("inputs"),
                    "segment_count": len(report.get("segments", [])),
                    "queue_counts": {k: len(v) for k, v in report.get("queue_groups", {}).items()},
                    "confirmed_keys": report.get("confirmed_keys", []),
                }
            )
    return {"runs": items}


@router.post("/delivery/runs", status_code=201)
def create_delivery(body: DeliveryRunIn, account=Depends(analyst)):
    delivery_id = new_delivery_id()
    sources = [
        BatchSource(
            batch_id=batch.batch_id or f"{delivery_id[:10]}-batch-{index + 1:02d}",
            name=batch.name,
            csv_text=batch.csv,
            declared_unit=batch.unit,
            canonical=batch.canonical,
        )
        for index, batch in enumerate(body.batches)
    ]
    try:
        report = run_delivery(
            sources,
            out_dir=run_dir(delivery_id) / "artifacts",
            ledger_path=ledger_path(delivery_id),
            scrape_z=body.scrape_z,
            approve_keys=body.approve,
            reviewer=account.email,
            note=body.note or "API 提交的 21:40 班次交付。",
            delivery_id=delivery_id,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    audit_best_effort(account.email, "delivery_run_created", delivery_id)
    return report


@router.get("/delivery/runs/{delivery_id}")
def get_delivery(delivery_id: str):
    return load_report(delivery_id)


@router.post("/delivery/runs/{delivery_id}/sign")
def sign_delivery(delivery_id: str, body: DeliverySignIn, account=Depends(reviewer)):
    report = load_report(delivery_id)
    ledger = DeliveryLedger.load_or_create(ledger_path(delivery_id))
    try:
        result = ledger.confirm_cells(
            report["cell_rows"],
            report["segments"],
            body.keys,
            delivery_id=delivery_id,
            reviewer=account.email,
            note=body.note,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    for key in result["new_keys"] + result["existing_keys"]:
        if key in ledger.data["pending"]:
            ledger.data["pending"][key]["status"] = "已确认签发"
    signed_rows = ledger.signed_rows_for(report["cell_rows"])
    artifacts.write_csv(
        run_dir(delivery_id) / "artifacts" / HANDOFF_FILE,
        signed_rows,
        artifacts.HANDOFF_COLUMNS,
    )
    ledger.save()
    report["signing"] = result
    report["confirmed_keys"] = sorted(ledger.confirmed_keys())
    report["signed_row_count"] = len(signed_rows)
    artifacts.write_json(report_path(delivery_id), report)
    audit_best_effort(account.email, "delivery_signed", delivery_id)
    return {"delivery_id": delivery_id, **result, "signed_row_count": len(signed_rows)}


@router.post("/delivery/runs/{delivery_id}/recheck")
def recheck_delivery_cell(delivery_id: str, body: DeliveryRecheckIn, account=Depends(analyst)):
    load_report(delivery_id)  # 确保交付单存在
    try:
        result = recheck_cell(
            ledger_path(delivery_id),
            body.key,
            body.csv,
            declared_unit=body.unit,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    audit_best_effort(account.email, "delivery_recheck", f"{delivery_id}:{body.key}")
    return result


@router.get("/delivery/runs/{delivery_id}/ledger")
def get_ledger(delivery_id: str):
    path = ledger_path(delivery_id)
    if not path.is_file():
        raise HTTPException(404, "交接台账不存在。")
    return json.loads(path.read_text(encoding="utf-8"))


def _csv_download(delivery_id: str, filename: str, ascii_name: str, missing_status: int = 404):
    path = run_dir(delivery_id) / "artifacts" / filename
    if not path.is_file():
        raise HTTPException(missing_status, f"产物 {filename} 尚未生成。")
    return FileResponse(
        path,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{ascii_name}"'},
    )


@router.get("/delivery/runs/{delivery_id}/scrape.csv")
def download_scrape(delivery_id: str):
    return _csv_download(delivery_id, SCRAPE_FILE, f"{delivery_id}-scrape-routes.csv")


@router.get("/delivery/runs/{delivery_id}/detail.csv")
def download_detail(delivery_id: str):
    return _csv_download(delivery_id, DETAIL_FILE, f"{delivery_id}-cell-detail.csv")


@router.get("/delivery/runs/{delivery_id}/remeasure.csv")
def download_remeasure(delivery_id: str):
    return _csv_download(delivery_id, QUEUE_FILE, f"{delivery_id}-remeasure-list.csv")


@router.get("/delivery/runs/{delivery_id}/handoff.csv")
def download_handoff(delivery_id: str):
    return _csv_download(delivery_id, HANDOFF_FILE, f"{delivery_id}-handoff.csv", missing_status=409)
