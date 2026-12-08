"""交接台账：跨重试/跨运行的幂等状态。

- ``batches``：按 ``batch_id + 内容 SHA-256`` 登记解析结果与单位结论；
- ``confirmed``：已签发确认的物理格，以 ``cell_key`` 为唯一键，重复签发不产生重复；
- ``pending``：补测清单中的格，保留状态与复核历史，待补格随时可复核；
- ``recheck_observations``：补测员新提交且单位已核实的读数，下一次交付对齐时并入。

台账以原子替换写 JSON，便于 CLI、HTTP 与验收脚本共享同一份状态。
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

LEDGER_VERSION = 1


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class DeliveryLedger:
    def __init__(self, path: str | Path | None = None, data: dict[str, Any] | None = None):
        self.path = Path(path) if path else None
        self.data: dict[str, Any] = data or {
            "version": LEDGER_VERSION,
            "created_at": utc_now_iso(),
            "updated_at": utc_now_iso(),
            "batches": {},
            "confirmed": {},
            "pending": {},
            "recheck_observations": {},
            "signatures": [],
        }

    @classmethod
    def load_or_create(cls, path: str | Path | None) -> "DeliveryLedger":
        if path is None:
            return cls()
        path = Path(path)
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                ledger = cls(path, data)
                ledger._migrate()
                return ledger
            except (json.JSONDecodeError, OSError):
                # 台账损坏不应让交接停住：备份后新建，旧文件留痕。
                backup = path.with_suffix(path.suffix + f".broken-{utc_now_iso().replace(':', '')}")
                try:
                    path.rename(backup)
                except OSError:
                    pass
        return cls(path)

    def _migrate(self) -> None:
        for key, default in (
            ("batches", {}),
            ("confirmed", {}),
            ("pending", {}),
            ("recheck_observations", {}),
            ("signatures", []),
        ):
            self.data.setdefault(key, default)
        self.data["version"] = LEDGER_VERSION

    def save(self) -> Path | None:
        if self.path is None:
            return None
        self.data["updated_at"] = utc_now_iso()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.data, ensure_ascii=False, indent=2, allow_nan=False)
        fd, tmp_name = tempfile.mkstemp(prefix=self.path.name + ".", suffix=".tmp", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self.path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return self.path

    # ------------------------------------------------------------------ batches
    def record_batch(self, batch_log: dict[str, Any], verdict: dict[str, Any] | None = None) -> dict[str, Any]:
        batch_id = batch_log["batch_id"]
        sha = batch_log.get("sha256") or ""
        existing = self.data["batches"].get(batch_id)
        record = {
            "batch_id": batch_id,
            "name": batch_log.get("name"),
            "sha256": sha,
            "status": batch_log.get("status"),
            "attempts": batch_log.get("attempts"),
            "row_count": batch_log.get("row_count"),
            "line_error_count": batch_log.get("line_error_count"),
            "error": batch_log.get("error"),
            "unit_verdict": verdict,
            "first_seen_at": (existing or {}).get("first_seen_at", utc_now_iso()),
            "last_seen_at": utc_now_iso(),
            "reingested": bool(existing and existing.get("sha256") == sha and existing.get("status") == "ok"),
        }
        self.data["batches"][batch_id] = record
        return record

    def batch_seen_confirmed(self, batch_id: str, sha: str) -> bool:
        record = self.data["batches"].get(batch_id)
        return bool(record and record.get("sha256") == sha and record.get("status") == "ok")

    # ---------------------------------------------------------------- confirmed
    def confirm_cells(
        self,
        cell_rows: list[dict[str, Any]],
        segments: list[dict[str, Any]],
        keys: list[str],
        *,
        delivery_id: str,
        reviewer: str,
        note: str,
        signed_at: str | None = None,
    ) -> dict[str, Any]:
        """签发勾选格。返回新增/已存在键；同一 cell_key 永远只保留一条确认。"""
        by_key = {row["cell_key"]: row for row in cell_rows}
        segment_by_key = {key: seg["segment_id"] for seg in segments for key in seg["cell_keys"]}
        requested = list(dict.fromkeys(keys))
        invalid = [key for key in requested if key not in by_key or by_key[key]["decision"] != "计划刮冰"]
        if invalid:
            raise ValueError(f"以下格不是可签发的计划刮冰格：{', '.join(invalid)}")

        ts = signed_at or utc_now_iso()
        new_keys: list[str] = []
        existing_keys: list[str] = []
        confirmed_segments: set[str] = set()
        for key in requested:
            row = by_key[key]
            segment_id = segment_by_key.get(key) or row.get("segment_id")
            if key in self.data["confirmed"]:
                existing_keys.append(key)
                self.data["confirmed"][key].update(
                    {
                        "last_signed_at": ts,
                        "reviewer": reviewer,
                        "delivery_id": delivery_id,
                    }
                )
            else:
                new_keys.append(key)
                self.data["confirmed"][key] = {
                    "cell_key": key,
                    "strip": row["strip"],
                    "cell": row["cell"],
                    "segment_id": segment_id,
                    "aligned_mean_mm": row["aligned_mean_mm"],
                    "transformed_z": row.get("transformed_z"),
                    "representative_sample_id": row.get("representative_sample_id"),
                    "delivery_id": delivery_id,
                    "reviewer": reviewer,
                    "signed_at": ts,
                    "note": note,
                }
            if segment_id:
                confirmed_segments.add(segment_id)

        signature = {
            "delivery_id": delivery_id,
            "reviewer": reviewer,
            "note": note,
            "signed_at": ts,
            "keys": requested,
            "new_keys": new_keys,
            "existing_keys": existing_keys,
            "segments": sorted(confirmed_segments),
        }
        self.data["signatures"].append(signature)
        return {"new_keys": new_keys, "existing_keys": existing_keys, "signature": signature}

    def confirmed_keys(self) -> set[str]:
        return set(self.data["confirmed"])

    def signed_rows_for(self, cell_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """按台账确认集合生成已签发交接行（每格一行，天然不重复）。"""
        by_key = {row["cell_key"]: row for row in cell_rows}
        rows: list[dict[str, Any]] = []
        for key in sorted(self.data["confirmed"], key=lambda k: (by_key.get(k, {}).get("strip", ""), by_key.get(k, {}).get("cell", 0))):
            record = self.data["confirmed"][key]
            row = by_key.get(key)
            if row is None:
                # 台账中有确认但本次结果未覆盖（例如换了输入）：仍按台账记录导出。
                rows.append(
                    {
                        "segment_id": record.get("segment_id"),
                        "cell_key": key,
                        "strip": record.get("strip"),
                        "cell": record.get("cell"),
                        "sample_id": record.get("representative_sample_id"),
                        "mean_mm": record.get("aligned_mean_mm"),
                        "gauge_difference_mm": "",
                        "transformed_z": record.get("transformed_z"),
                        "decision": "计划刮冰",
                        "reviewer": record.get("reviewer"),
                        "signed_at": record.get("signed_at"),
                        "review_note": record.get("note"),
                    }
                )
                continue
            rows.append(
                {
                    "segment_id": row["segment_id"],
                    "cell_key": key,
                    "strip": row["strip"],
                    "cell": row["cell"],
                    "sample_id": row["representative_sample_id"],
                    "mean_mm": row["aligned_mean_mm"],
                    "gauge_difference_mm": row["gauge_difference_mm"],
                    "transformed_z": row["transformed_z"],
                    "decision": row["decision"],
                    "reviewer": record.get("reviewer"),
                    "signed_at": record.get("signed_at"),
                    "review_note": record.get("note"),
                }
            )
        return rows

    # ------------------------------------------------------------------ pending
    def upsert_pending(self, items: list[dict[str, Any]]) -> None:
        for item in items:
            key = item.get("cell_key") or item["item_id"]
            current = self.data["pending"].get(key)
            if current is None:
                self.data["pending"][key] = {
                    "key": key,
                    "category": item["category"],
                    "reason_code": item["reason_code"],
                    "strip": item.get("strip", ""),
                    "cell": item.get("cell", ""),
                    "batch_ids": item.get("batch_ids", ""),
                    "sample_id": item.get("sample_id", ""),
                    "detail": item.get("detail", ""),
                    "status": item.get("status", "待补测"),
                    "first_seen_at": utc_now_iso(),
                    "last_seen_at": utc_now_iso(),
                    "history": [],
                }
            else:
                current.update(
                    {
                        "category": item["category"],
                        "reason_code": item["reason_code"],
                        "detail": item.get("detail", current.get("detail", "")),
                        "last_seen_at": utc_now_iso(),
                    }
                )
                # 已复核/已签发的格不被新一轮清单改回“待补测”。
                if current.get("status") not in ("已复核-转刮程候选", "已确认签发"):
                    current["status"] = item.get("status", current.get("status", "待补测"))

    def mark_pending_recheck(self, key: str, verdict: dict[str, Any]) -> dict[str, Any]:
        record = self.data["pending"].setdefault(
            key,
            {
                "key": key,
                "category": "补测-复核",
                "reason_code": "RECHECK",
                "strip": verdict.get("strip", ""),
                "cell": verdict.get("cell", ""),
                "status": "待补测",
                "first_seen_at": utc_now_iso(),
                "history": [],
            },
        )
        record.setdefault("history", []).append(
            {
                "at": utc_now_iso(),
                "decision": verdict["decision"],
                "reason": verdict["reason"],
                "aligned_mean_mm": verdict["aligned_mean_mm"],
                "gauge_difference_mm": verdict["gauge_difference_mm"],
            }
        )
        if verdict["decision"] == "计划刮冰":
            record["status"] = "已复核-转刮程候选"
        elif verdict["decision"] in ("低洼补冰", "重测网格", "一致性复核", "高点复核"):
            record["status"] = f"已复核-{verdict['decision']}"
        else:
            record["status"] = "已复核-常规"
        record["last_recheck"] = verdict
        record["last_seen_at"] = utc_now_iso()
        return record

    def add_recheck_observations(self, key: str, observations: list[dict[str, Any]]) -> None:
        bucket = self.data["recheck_observations"].setdefault(key, [])
        existing = {(obs.get("sample_id"), obs.get("scan_id"), obs.get("line")) for obs in bucket}
        for obs in observations:
            identity = (obs.get("sample_id"), obs.get("scan_id"), obs.get("line"))
            if identity not in existing:
                bucket.append(obs)
                existing.add(identity)

    def pending_keys(self) -> set[str]:
        return set(self.data["pending"])
