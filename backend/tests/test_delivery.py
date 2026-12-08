"""批量单位对齐交付子系统的验收测试。

运行（在 backend/ 目录）：python -m pytest tests/ -q
"""

from __future__ import annotations

import csv
import json
import resource
import time
from pathlib import Path

import pytest

from src.business.delivery import (
    BatchSource,
    DeliveryLedger,
    run_delivery,
    recheck_cell,
)
from src.business.delivery.batches import BatchParseError, parse_batch
from src.utils.csv_data import render_csv

COLUMNS = ["sample_id", "split", "scan_id", "strip", "cell", "delta_mm", "repeat_mm"]


def make_row(sample, scan, strip, cell, delta, repeat, split="待排程"):
    return {
        "sample_id": sample,
        "split": split,
        "scan_id": scan,
        "strip": strip,
        "cell": cell,
        "delta_mm": delta,
        "repeat_mm": repeat,
    }


def to_csv(rows):
    return render_csv(rows, COLUMNS)


NIGHT_MM = [
    make_row("SW-N-E02", "SW-1129-N", "东侧", 2, 1.92, 1.90),
    make_row("SW-N-E03", "SW-1129-N", "东侧", 3, 1.55, 1.60),
    make_row("SW-N-E04", "SW-1129-N", "东侧", 4, -0.83, -0.81),
    make_row("SW-N-E05", "SW-1129-N", "东侧", 5, 2.10, 2.06),
    make_row("SW-N-M02", "SW-1129-N", "中线", 2, 1.20, 0.46),
    make_row("SW-N-W01", "SW-1129-N", "西侧", 1, 0.03, 0.05),
]

NIGHT_SCALED = [
    make_row("SW-NEW-E02", "SW-1208-N", "东侧", 2, 1920.0, 1900.0),
    make_row("SW-NEW-E03", "SW-1208-N", "东侧", 3, 1550.0, 1600.0),
    make_row("SW-NEW-E04", "SW-1208-N", "东侧", 4, -830.0, -810.0),
    make_row("SW-NEW-E05", "SW-1208-N", "东侧", 5, 2100.0, 2060.0),
    make_row("SW-NEW-M02", "SW-1208-N", "中线", 2, 1200.0, 460.0),
    make_row("SW-NEW-W01", "SW-1208-N", "西侧", 1, 30.0, 50.0),
]

UNKNOWN_ROWS = [
    make_row("SW-UNK-W17", "SW-UNKNOWN", "西侧", 17, 7123.0, -6891.0),
    make_row("SW-UNK-W18", "SW-UNKNOWN", "西侧", 18, 5400.0, 5500.0),
]


def run_incident(tmp_path, *, approve=("东侧#2", "东侧#3"), ledger_name="ledger.json"):
    out = tmp_path / "out"
    ledger = tmp_path / ledger_name
    report = run_delivery(
        [
            BatchSource("OLD", "旧表", csv_text=to_csv(NIGHT_MM)),
            BatchSource("NEW", "新批千倍", csv_text=to_csv(NIGHT_SCALED)),
            BatchSource("UNK", "不明单位", csv_text=to_csv(UNKNOWN_ROWS)),
        ],
        out_dir=out,
        ledger_path=ledger,
        approve_keys=list(approve),
    )
    return report, out, ledger


def test_thousand_times_batch_aligned_by_physical_quantity(tmp_path):
    report, _, _ = run_incident(tmp_path, approve=())
    verdict = report["unit_verdicts"]["NEW"]
    assert verdict["verified"] is True
    assert abs(verdict["scale_to_mm"] - 0.001) < 1e-12
    assert verdict["evidence"] == "cross_alignment"
    assert verdict["alignment_residual_mm"] < 0.05
    assert verdict["magnitude_ratio"] == pytest.approx(1.0, abs=0.05)
    # 表头自称 mm 的千倍批在 f=1 口径下量程通过率为 0。
    f1 = next(c for c in verdict["candidates"] if c["scale_to_mm"] == 1.0)
    assert f1["envelope_fraction"] == 0.0


def test_unverified_unit_never_enters_confirmed_segments(tmp_path):
    report, out, _ = run_incident(tmp_path)
    unk = report["unit_verdicts"]["UNK"]
    assert unk["verified"] is False
    segment_keys = {key for seg in report["segments"] for key in seg["cell_keys"]}
    assert {"西侧#17", "西侧#18"}.isdisjoint(segment_keys)
    cell_keys = {row["cell_key"] for row in report["cell_rows"]}
    assert "西侧#17" not in cell_keys and "西侧#18" not in cell_keys
    queue_keys = {item["cell_key"] for item in report["queue_items"] if item["reason_code"] == "单位待核实"}
    assert {"西侧#17", "西侧#18"} <= queue_keys
    handoff = list(csv.DictReader(open(out / "刮程_已签发交接.csv", encoding="utf-8-sig")))
    assert {row["cell_key"] for row in handoff} == {"东侧#2", "东侧#3"}


def test_narrative_routing_and_contiguous_segments(tmp_path):
    report, _, _ = run_incident(tmp_path)
    by_key = {row["cell_key"]: row for row in report["cell_rows"]}
    assert by_key["东侧#2"]["decision"] == "计划刮冰"
    assert by_key["东侧#3"]["decision"] == "计划刮冰"
    assert by_key["东侧#4"]["decision"] == "低洼补冰"
    assert by_key["东侧#5"]["decision"] == "计划刮冰"
    assert by_key["中线#2"]["decision"] == "重测网格"
    assert by_key["中线#2"]["gauge_difference_mm"] >= 0.25
    assert by_key["西侧#1"]["decision"] == "常规巡检"
    east = [s for s in report["segments"] if s["strip"] == "东侧"]
    assert [(s["from_cell"], s["through_cell"], s["cell_keys"]) for s in east] == [
        (2, 3, ["东侧#2", "东侧#3"]),
        (5, 5, ["东侧#5"]),
    ]
    assert report["consistent"] is True
    assert all(check["ok"] for check in report["consistency_checks"])


def test_failed_last_batch_retries_then_succeeds():
    good = to_csv(NIGHT_MM + NIGHT_SCALED)

    class FlakyReader:
        def __init__(self):
            self.calls = 0

        def __call__(self, source):
            self.calls += 1
            if self.calls == 1:
                raise BatchParseError("最后一批写入未完成")
            return good

    source = BatchSource("LAST", "最后一批", reader=FlakyReader())
    parsed = parse_batch(source, max_attempts=3, backoff_seconds=0)
    assert parsed.status == "ok"
    assert parsed.attempts == 2
    assert len(parsed.rows) == len(NIGHT_MM) + len(NIGHT_SCALED)
    assert parsed.events[0]["ok"] is False and parsed.events[1]["ok"] is True


def test_failed_batch_does_not_block_handoff(tmp_path):
    good_source = BatchSource("GOOD", "正常批", csv_text=to_csv(NIGHT_MM))
    bad_source = BatchSource("BAD", "坏批次", csv_text="wrong,header\n1,2\n")
    report = run_delivery([good_source, bad_source], out_dir=tmp_path / "out",
                          ledger_path=tmp_path / "ledger.json")
    assert report["inputs"]["failed_batches"] == 1
    assert report["consistent"] is True
    assert any(item["reason_code"] == "BATCH_FAILED" for item in report["queue_items"])
    assert any(row["cell_key"] == "东侧#2" and row["decision"] == "计划刮冰" for row in report["cell_rows"])


def test_confirm_is_idempotent_and_handoff_has_no_duplicates(tmp_path):
    ledger = tmp_path / "ledger.json"
    sources = [
        BatchSource("OLD", "旧表", csv_text=to_csv(NIGHT_MM)),
        BatchSource("NEW", "新批", csv_text=to_csv(NIGHT_SCALED)),
    ]
    first = run_delivery(sources, out_dir=tmp_path / "out1", ledger_path=ledger,
                         approve_keys=["东侧#2", "东侧#3"], reviewer="reviewer@demo.local")
    assert first["signing"]["new_keys"] == ["东侧#2", "东侧#3"]
    second = run_delivery(sources, out_dir=tmp_path / "out2", ledger_path=ledger,
                         approve_keys=["东侧#2", "东侧#3"], reviewer="reviewer@demo.local")
    assert second["signing"]["new_keys"] == []
    assert set(second["signing"]["existing_keys"]) == {"东侧#2", "东侧#3"}
    ledger_data = json.loads(ledger.read_text(encoding="utf-8"))
    assert set(ledger_data["confirmed"]) == {"东侧#2", "东侧#3"}
    handoff = list(csv.DictReader(open(tmp_path / "out2" / "刮程_已签发交接.csv", encoding="utf-8-sig")))
    keys = [row["cell_key"] for row in handoff]
    assert keys == ["东侧#2", "东侧#3"] and len(set(keys)) == 2


def test_pending_cell_recheck_flows_back_into_signable(tmp_path):
    ledger = tmp_path / "ledger.json"
    sources = [
        BatchSource("REF", "基准", csv_text=to_csv([
            make_row("REF-E2", "SW-REF", "东侧", 2, 1.92, 1.90),
            make_row("REF-E3", "SW-REF", "东侧", 3, 1.55, 1.60),
        ])),
        BatchSource("BAD", "不明批", csv_text=to_csv([
            make_row("BAD-W18", "SW-BAD", "西侧", 18, 9100.0, -8800.0),
        ])),
    ]
    first = run_delivery(sources, out_dir=tmp_path / "out", ledger_path=ledger)
    assert "西侧#18" in first["queue_groups"].get("补测-单位未核实", [])

    recheck_csv = to_csv([make_row("RC-W18", "SW-RC", "西侧", 18, 2.21, 2.18, split="补测")])
    result = recheck_cell(DeliveryLedger.load_or_create(ledger), "西侧#18", recheck_csv)
    assert result["verdict"]["decision"] == "计划刮冰"
    ledger_data = json.loads(ledger.read_text(encoding="utf-8"))
    assert ledger_data["pending"]["西侧#18"]["status"] == "已复核-转刮程候选"

    final = run_delivery(sources, out_dir=tmp_path / "out2", ledger_path=ledger,
                         approve_keys=["东侧#2", "东侧#3", "西侧#18"])
    handoff = list(csv.DictReader(open(tmp_path / "out2" / "刮程_已签发交接.csv", encoding="utf-8-sig")))
    assert [row["cell_key"] for row in handoff] == ["东侧#2", "东侧#3", "西侧#18"]
    assert final["consistent"]


def _build_scale_batches():
    """6 个批次 × 10 测次，共 5,000 行 / 60 测次；前 3 批 mm，后 3 批原始值千倍。"""
    batches = []
    total = 0
    for batch in range(6):
        raw_scale = 1.0 if batch < 3 else 1000.0
        rows = []
        for scan_offset in range(10):
            scan_index = batch * 10 + scan_offset
            scan_id = f"SW-B{scan_index:02d}"
            for strip in ("东侧", "中线", "西侧"):
                max_cell = 28 if (strip != "西侧" or scan_index < 20) else 27
                for cell in range(1, max_cell + 1):
                    truth = 0.2 + 1.6 * ((cell % 7) / 7.0)
                    primary = truth + 0.02
                    secondary = truth - 0.02
                    if strip == "中线" and cell == 12:
                        secondary = primary + 0.75
                    rows.append(make_row(
                        f"ST-{scan_index:02d}-{strip}{cell}", scan_id, strip, cell,
                        round(primary * raw_scale, 3 if raw_scale == 1 else 1),
                        round(secondary * raw_scale, 3 if raw_scale == 1 else 1),
                    ))
        total += len(rows)
        batches.append(rows)
    assert total == 5000, total
    return batches


def test_scale_5000_cells_60_passes_2s_and_300mib(tmp_path):
    batches = _build_scale_batches()
    sources = [
        BatchSource(f"B{idx + 1:02d}", f"批次{idx + 1}", csv_text=to_csv(rows))
        for idx, rows in enumerate(batches)
    ]
    started = time.perf_counter()
    report = run_delivery(sources, out_dir=tmp_path / "out", ledger_path=tmp_path / "ledger.json")
    wall_ms = (time.perf_counter() - started) * 1000
    assert report["inputs"]["total_rows"] == 5000
    assert report["inputs"]["scan_count"] == 60
    assert report["performance"]["total_elapsed_ms"] <= 2000
    assert wall_ms <= 2000
    rss_mib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    assert rss_mib <= 300, f"process peak RSS {rss_mib:.1f} MiB"
    aligned = [
        bid for bid, v in report["unit_verdicts"].items()
        if v["verified"] and v["evidence"] == "cross_alignment" and abs(v["scale_to_mm"] - 0.001) < 1e-12
    ]
    assert len(aligned) == 3
    assert report["consistent"]


def test_cli_run_entrypoint(tmp_path, monkeypatch):
    from src.business.delivery.cli import main

    data_dir = tmp_path / "batches"
    data_dir.mkdir()
    (data_dir / "incident.csv").write_text(to_csv(NIGHT_MM), encoding="utf-8")
    out = tmp_path / "out"
    ledger = tmp_path / "ledger.json"
    rc = main([
        "run", "--input", str(data_dir), "--out", str(out), "--ledger", str(ledger),
        "--approve", "东侧#2,东侧#3",
    ])
    assert rc == 0
    assert (out / "刮程_可签发.csv").is_file()
    assert (out / "补测清单.csv").is_file()
    assert (out / "刮程_已签发交接.csv").is_file()
    ledger_data = json.loads(ledger.read_text(encoding="utf-8"))
    assert set(ledger_data["confirmed"]) == {"东侧#2", "东侧#3"}
    handoff = list(csv.DictReader(open(out / "刮程_已签发交接.csv", encoding="utf-8-sig")))
    assert [row["cell_key"] for row in handoff] == ["东侧#2", "东侧#3"]


def test_legacy_demo_analysis_profile_assertions_still_hold():
    """回归：原有 Yeo–Johnson 分析与 profile.json 的 7 条断言保持不变。"""
    from src.business.algorithm import analyze
    from src.business.demo import demo_rows
    from src.business.profile import PROFILE
    from src.utils.csv_data import parse_csv

    columns = PROFILE["columns"]
    rows = parse_csv(render_csv(demo_rows(), [c["key"] for c in columns]), columns)
    result = analyze(rows, 1.55)
    by_sample = {row["sample_id"]: row for row in result["rows"]}
    assert by_sample["SW-N-E02"]["decision"] == "计划刮冰"
    assert by_sample["SW-N-E03"]["decision"] == "计划刮冰"
    assert by_sample["SW-N-E04"]["decision"] == "低洼补冰"
    assert by_sample["SW-N-E05"]["decision"] == "计划刮冰"
    assert by_sample["SW-N-M02"]["decision"] == "重测网格"
    assert by_sample["SW-N-M02"]["gauge_difference_mm"] >= 0.25
    assert by_sample["SW-N-W01"]["decision"] == "常规巡检"
