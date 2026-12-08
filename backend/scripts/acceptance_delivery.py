"""21:40 班次交付验收脚本（可重复运行，固定种子）。

做四件事：

1. 生成夜班混排事故夹具（旧表 mm + 新扫描车 ×1000 批 + 单位不明批），
   通过 CLI 产出 /workspace/deliverables 下的可签发刮程、补测清单、台账；
2. 用同一台账重复签发，验证已确认格不重复；
3. 生成恰好 5,000 行、60 个测次的压力夹具（含新旧两种单位批次与一个
   最后失败批次），子进程计时/测内存，验证 ≤2 s、≤300 MiB 与失败重试；
4. 在临时台账上验证“待补格复核 → 回流 → 签发”闭环。

最后写 /workspace/deliverables/验收报告.json，任一断言失败以非零码退出。

用法（在 backend/ 目录）：python -m scripts.acceptance_delivery
"""

from __future__ import annotations

import csv
import json
import math
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from random import Random

BACKEND_DIR = Path(__file__).resolve().parents[1]
WORKSPACE_DIR = BACKEND_DIR.parent
DELIVERABLES = WORKSPACE_DIR / "deliverables"
INPUT_DIR = DELIVERABLES / "input_batches"
STRESS_DIR = DELIVERABLES / "验收夹具_5000x60"
ACCEPTANCE_REPORT = DELIVERABLES / "验收报告.json"

sys.path.insert(0, str(BACKEND_DIR))

from src.business.delivery import BatchSource, parse_batch, recheck_cell, run_delivery  # noqa: E402
from src.business.delivery.batches import BatchParseError  # noqa: E402
from src.business.demo import demo_rows  # noqa: E402
from src.business.profile import PROFILE  # noqa: E402
from src.utils.csv_data import render_csv  # noqa: E402

CHECKLIST: list[dict] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    CHECKLIST.append({"name": name, "ok": bool(ok), "detail": detail})
    print(f"[{'PASS' if ok else 'FAIL'}] {name} {detail}")
    return bool(ok)


def write_csv_file(path: Path, rows: list[dict], columns: list[str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_csv(rows, columns), encoding="utf-8-sig")
    return path


STD_COLUMNS = [c["key"] for c in PROFILE["columns"]]
STRIP_CODE = {"东侧": "E", "中线": "M", "西侧": "W"}


# --------------------------------------------------------------------------- fixtures
def build_incident_fixture() -> dict[str, Path]:
    """旧表=种子演示数据（255 行 mm）；新批=今夜 15 格的 ×1000 重扫。"""
    INPUT_DIR.mkdir(parents=True, exist_ok=True)
    old_rows = demo_rows()
    old_path = INPUT_DIR / "旧表_霜梧_训练冰场夜班双测_2026-11-29.csv"
    write_csv_file(old_path, old_rows, STD_COLUMNS)

    rng = Random(20261208)
    night = [row for row in old_rows if row["split"] == "待排程"]
    new_rows: list[dict] = []
    for row in night:
        code = STRIP_CODE[row["strip"]]
        # 物理值与旧表一致，仅设备单位变成微米级计数（约千倍），带 ±0.015 mm 噪声。
        d_phys = row["delta_mm"] + rng.gauss(0, 0.015)
        r_phys = row["repeat_mm"] + rng.gauss(0, 0.015)
        new_rows.append(
            {
                "sample_id": f"SW-1208-{code}{row['cell']:02d}",
                "split": "待排程",
                "scan_id": "SW-1208-NEW",
                "strip": row["strip"],
                "cell": row["cell"],
                "delta_mm": round(d_phys * 1000.0, 1),
                "repeat_mm": round(r_phys * 1000.0, 1),
            }
        )
    new_path = INPUT_DIR / "新批_扫描车单位千倍_2026-12-08.csv"
    write_csv_file(new_path, new_rows, STD_COLUMNS)

    unknown_rows = []
    for idx, cell in enumerate(range(17, 21)):
        unknown_rows.append(
            {
                "sample_id": f"SW-UNK-W{cell:02d}",
                "split": "待排程",
                "scan_id": "SW-1208-UNKNOWN",
                "strip": "西侧",
                "cell": cell,
                "delta_mm": round(rng.uniform(-9000, 9000), 1),
                "repeat_mm": round(rng.uniform(-9000, 9000), 1),
            }
        )
    unknown_path = INPUT_DIR / "不明单位_混排待核实_2026-12-08.csv"
    write_csv_file(unknown_path, unknown_rows, STD_COLUMNS)

    manifest = {
        "note": "批次清单：不预设单位，由管线按物理量程与同格对齐自动核实。",
        "batches": [
            {"file": old_path.name, "batch_id": "OLD-TABLE-1129", "name": "旧表（mm 口径）"},
            {"file": new_path.name, "batch_id": "NEW-SCANNER-1208", "name": "扫描车新批（疑似千倍）"},
            {"file": unknown_path.name, "batch_id": "UNKNOWN-UNIT-1208", "name": "单位不明混批"},
        ],
    }
    manifest_path = INPUT_DIR / "批次清单.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"old": old_path, "new": new_path, "unknown": unknown_path, "manifest": manifest_path}


def stress_truth(strip: str, cell: int) -> float:
    """确定性冰面真值：东侧连续高点 + 低洼间隔 + 东段高段；中线有持续双测头偏差格。"""
    if strip == "东侧":
        h = 0.12 + 1.9 * math.exp(-((cell - 3.0) / 1.8) ** 2)
        h -= 1.25 * math.exp(-((cell - 10.0) / 1.2) ** 2)
        h += 1.65 * math.exp(-((cell - 15.0) / 1.3) ** 2)
        return h
    if strip == "中线":
        h = 0.10 + 1.5 * math.exp(-((cell - 12.0) / 2.0) ** 2)
        h -= 1.1 * math.exp(-((cell - 20.0) / 1.1) ** 2)
        return h
    return 0.08 + 1.2 * math.exp(-((cell - 8.0) / 2.4) ** 2) + 0.5 * math.exp(-((cell - 22.0) / 1.6) ** 2)


def build_stress_fixture() -> list[Path]:
    """5,000 行 / 60 测次 / 6 个批次文件；前 3 批 mm，后 3 批 ×1000。"""
    STRESS_DIR.mkdir(parents=True, exist_ok=True)
    rng = Random(500060)
    paths: list[Path] = []
    row_total = 0
    for batch_index in range(6):
        rows: list[dict] = []
        # 旧表为 mm 口径（raw_scale=1）；扫描车新批原始读数约为旧表千倍
        # （raw_scale=1000，即设备输出微米级计数），由管线识别 1e-3 换算回 mm。
        raw_scale = 1.0 if batch_index < 3 else 1000.0
        precision = 3 if raw_scale == 1.0 else 1
        for scan_offset in range(10):
            scan_index = batch_index * 10 + scan_offset
            scan_id = f"SW-B{scan_index:02d}"
            for strip in ("东侧", "中线", "西侧"):
                max_cell = 28 if (strip != "西侧" or scan_index < 20) else 27
                for cell in range(1, max_cell + 1):
                    truth = stress_truth(strip, cell)
                    primary = truth + rng.gauss(0, 0.02)
                    secondary = truth + rng.gauss(0, 0.02)
                    # 中线 12 格在所有测次中双测头持续偏差 0.75 mm → 必须重测。
                    if strip == "中线" and cell == 12:
                        secondary = primary + 0.75
                    rows.append(
                        {
                            "sample_id": f"ST-{scan_index:02d}-{STRIP_CODE[strip]}{cell:02d}",
                            "split": "待排程",
                            "scan_id": scan_id,
                            "strip": strip,
                            "cell": cell,
                            "delta_mm": round(primary * raw_scale, precision),
                            "repeat_mm": round(secondary * raw_scale, precision),
                        }
                    )
        row_total += len(rows)
        path = STRESS_DIR / f"批次{batch_index + 1:02d}_测次{batch_index * 10 + 1:02d}-{batch_index * 10 + 10:02d}_{'mm旧表' if raw_scale == 1.0 else '千倍新批'}.csv"
        write_csv_file(path, rows, STD_COLUMNS)
        paths.append(path)
    assert row_total == 5000, row_total
    return paths


# --------------------------------------------------------------------------- checks
def read_report(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def assert_incident_deliverables(fixture: dict[str, Path]) -> dict:
    report = read_report(DELIVERABLES / "交接报告.json")
    by_key = {row["cell_key"]: row for row in report["cell_rows"]}

    check("事故交付-报告一致", report["consistent"], f"segments={len(report['segments'])}")
    check(
        "新批千倍单位被跨格对齐核实",
        report["unit_verdicts"]["NEW-SCANNER-1208"]["verified"]
        and abs(report["unit_verdicts"]["NEW-SCANNER-1208"]["scale_to_mm"] - 0.001) < 1e-12
        and report["unit_verdicts"]["NEW-SCANNER-1208"]["evidence"] == "cross_alignment",
        json.dumps(report["unit_verdicts"]["NEW-SCANNER-1208"], ensure_ascii=False)[:220],
    )
    check(
        "旧表按表头+量程自洽核实",
        report["unit_verdicts"]["OLD-TABLE-1129"]["verified"]
        and report["unit_verdicts"]["OLD-TABLE-1129"]["scale_to_mm"] == 1.0,
    )
    check(
        "不明单位批次不得核实",
        not report["unit_verdicts"]["UNKNOWN-UNIT-1208"]["verified"],
        report["unit_verdicts"]["UNKNOWN-UNIT-1208"]["reason"][:120],
    )
    expected = {
        "东侧#2": "计划刮冰",
        "东侧#3": "计划刮冰",
        "东侧#4": "低洼补冰",
        "东侧#5": "计划刮冰",
        "中线#2": "重测网格",
        "西侧#1": "常规巡检",
    }
    for key, decision in expected.items():
        check(f"叙事断言-{key}={decision}", by_key.get(key, {}).get("decision") == decision,
              f"actual={by_key.get(key, {}).get('decision')} mean={by_key.get(key, {}).get('aligned_mean_mm')}")
    check("中线2格双测头差≥0.25", by_key["中线#2"]["gauge_difference_mm"] >= 0.25,
          f"gap={by_key['中线#2']['gauge_difference_mm']}")

    east_segments = [s for s in report["segments"] if s["strip"] == "东侧"]
    check(
        "东侧2、3连续合段且4格低洼为间隔",
        len(east_segments) == 2
        and east_segments[0]["segment_id"] == "SG-E-01"
        and east_segments[0]["from_cell"] == 2 and east_segments[0]["through_cell"] == 3
        and east_segments[0]["cell_keys"] == ["东侧#2", "东侧#3"]
        and east_segments[1]["cell_keys"] == ["东侧#5"],
        json.dumps([(s["segment_id"], s["cell_keys"]) for s in east_segments], ensure_ascii=False),
    )
    check("全部一致性校验通过", all(c["ok"] for c in report["consistency_checks"]),
          "; ".join(c["detail"] for c in report["consistency_checks"]))

    # 交付文件存在且内容正确。
    for name in ("刮程_可签发.csv", "补测清单.csv", "刮程_已签发交接.csv", "分格结论明细.csv", "交接台账.json"):
        check(f"交付物存在-{name}", (DELIVERABLES / name).is_file())
    handoff_rows = list(csv.DictReader(open(DELIVERABLES / "刮程_已签发交接.csv", encoding="utf-8-sig")))
    handoff_keys = [row["cell_key"] for row in handoff_rows]
    check("首次签发仅含东侧2、3且不重复", handoff_keys == ["东侧#2", "东侧#3"], str(handoff_keys))
    queue_rows = list(csv.DictReader(open(DELIVERABLES / "补测清单.csv", encoding="utf-8-sig")))
    queue_keys = {row["cell_key"] for row in queue_rows}
    check("补测清单含单位未核实的西侧17-20", {f"西侧#{c}" for c in range(17, 21)} <= queue_keys,
          f"queue keys={sorted(k for k in queue_keys if k)}")
    check("补测清单含中线2双测头偏差与东侧4低洼", {"中线#2", "东侧#4"} <= queue_keys)
    signable = list(csv.DictReader(open(DELIVERABLES / "刮程_可签发.csv", encoding="utf-8-sig")))
    east_signable = [row for row in signable if row["strip"] == "东侧"]
    check("可签发刮程中东侧段数=2（E2-3、E5）", len(east_signable) == 2,
          str([(r["segment_id"], r["strip"], r["cell_keys"]) for r in signable]))
    return report


def run_cli_subprocess(args: list[str], *, timeout: float = 60) -> tuple[int, str, str, float]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(BACKEND_DIR) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    started = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, "-m", "src.business.delivery.cli", *args],
        cwd=str(BACKEND_DIR), env=env, capture_output=True, text=True, timeout=timeout,
    )
    wall = time.perf_counter() - started
    return proc.returncode, proc.stdout, proc.stderr, wall


def check_idempotent_rerun() -> None:
    ledger = DELIVERABLES / "交接台账.json"
    rc, out, err, wall = run_cli_subprocess([
        "run", "--input", str(INPUT_DIR), "--out", str(DELIVERABLES),
        "--ledger", str(ledger), "--manifest", str(INPUT_DIR / "批次清单.json"),
        "--approve", "东侧#2,东侧#3", "--reviewer", "reviewer@demo.local",
        "--note", "21:40 班次交付：勾选同条带连续刮程格。",
    ])
    check("重复签发 CLI 成功", rc == 0, err[-400:] if rc else out[:200])
    report = read_report(DELIVERABLES / "交接报告.json")
    signing = report.get("signing") or {}
    check("重复签发已确认格不新增", signing.get("new_keys") == [] and set(signing.get("existing_keys", [])) == {"东侧#2", "东侧#3"},
          json.dumps(signing, ensure_ascii=False)[:300])
    handoff_rows = list(csv.DictReader(open(DELIVERABLES / "刮程_已签发交接.csv", encoding="utf-8-sig")))
    keys = [row["cell_key"] for row in handoff_rows]
    check("交接 CSV 仍只有两行且键唯一", len(keys) == 2 and len(set(keys)) == 2, str(keys))
    ledger_data = json.loads(ledger.read_text(encoding="utf-8"))
    check("台账 confirmed 恰为 2 格", set(ledger_data["confirmed"]) == {"东侧#2", "东侧#3"})


def check_stress_performance_and_retry(stress_paths: list[Path]) -> dict:
    tmp = Path(tempfile.mkdtemp(prefix="delivery-accept-"))
    perf_out = tmp / "perf_out"
    perf_ledger = tmp / "perf_ledger.json"
    rc, out, err, wall = run_cli_subprocess([
        "run", "--input", str(STRESS_DIR), "--out", str(perf_out),
        "--ledger", str(perf_ledger), "--scrape-z", "1.55",
    ], timeout=30)
    check("5000x60 压力 CLI 成功", rc == 0, err[-500:])
    report = read_report(perf_out / "交接报告.json")
    perf = report["performance"]
    check("压力规模=5000 行/60 测次", report["inputs"]["total_rows"] == 5000 and report["inputs"]["scan_count"] == 60,
          json.dumps(report["inputs"], ensure_ascii=False))
    check("单次分析 ≤ 2 秒", perf["total_elapsed_ms"] <= 2000, f"analysis={perf['total_elapsed_ms']} ms, subprocess wall={wall*1000:.0f} ms")
    check("子进程端到端墙钟 ≤ 2 秒", wall <= 2.0, f"wall={wall:.3f}s")
    check("峰值内存 ≤ 300 MiB", perf["peak_rss_mib"] <= 300, f"peak_rss={perf['peak_rss_mib']} MiB")
    verdicts = report["unit_verdicts"]
    aligned_new = [bid for bid, v in verdicts.items() if v["verified"] and v["evidence"] == "cross_alignment" and abs(v["scale_to_mm"] - 0.001) < 1e-12]
    check("压力后三批千倍数据全部对齐核实", len(aligned_new) == 3, f"aligned={aligned_new}")
    check("压力运行段一致性通过", report["consistent"] and len(report["segments"]) >= 3,
          f"segments={len(report['segments'])}")
    m12 = next((r for r in report["cell_rows"] if r["cell_key"] == "中线#12"), None)
    check("持续双测头偏差格 中线#12 被分流重测", m12 and m12["decision"] == "重测网格" and m12["gauge_difference_mm"] >= 0.25,
          json.dumps(m12, ensure_ascii=False)[:200] if m12 else "missing")

    # 最后一批首次解析失败、重试成功（可注入读取器模拟写入未完成）。
    last_text = stress_paths[-1].read_text(encoding="utf-8-sig")

    class FlakyReader:
        def __init__(self, good: str, fail_times: int = 1):
            self.good = good
            self.fail_times = fail_times
            self.calls = 0

        def __call__(self, source: BatchSource) -> str:
            self.calls += 1
            if self.calls <= self.fail_times:
                raise BatchParseError("模拟最后一批写入未完成：CSV 尾部截断")
            return self.good

    flaky = FlakyReader(last_text)
    retry_sources = [BatchSource(batch_id=p.stem, name=p.name, path=p) for p in stress_paths[:-1]]
    retry_sources.append(BatchSource(batch_id="B06-LAST-FLAKY", name=stress_paths[-1].name, reader=flaky))
    retry_out = tmp / "retry_out"
    retry_ledger = tmp / "retry_ledger.json"
    first_segment_keys = report["segments"][0]["cell_keys"][:2] if report["segments"] else []
    check("重试场景具备可签发段", bool(first_segment_keys), f"segments={len(report['segments'])}")
    t0 = time.perf_counter()
    retry_report = run_delivery(retry_sources, out_dir=retry_out, ledger_path=retry_ledger,
                                approve_keys=first_segment_keys or ["东侧#1", "东侧#2"])
    retry_elapsed = (time.perf_counter() - t0) * 1000
    last_log = retry_report["batches"][-1]
    check("最后一批失败后重试成功", last_log["status"] == "ok" and last_log["attempts"] == 2 and flaky.calls == 2,
          f"attempts={last_log['attempts']} events={last_log['events']}")
    check("重试后 5000 格全部进入分析", retry_report["inputs"]["total_rows"] == 5000,
          f"rows={retry_report['inputs']['total_rows']}")
    check("重试场景分析 ≤ 2 秒", retry_elapsed <= 2000, f"{retry_elapsed:.1f} ms")

    # 幂等：同一台账对已确认格再次签发。
    first_sign = retry_report["signing"]
    rerun_report = run_delivery(retry_sources, out_dir=retry_out, ledger_path=retry_ledger,
                                approve_keys=first_segment_keys or ["东侧#1", "东侧#2"])
    check("重试+重跑后已确认格不重复",
          rerun_report["signing"]["new_keys"] == []
          and set(rerun_report["signing"]["existing_keys"]) == set(first_sign["new_keys"])
          and rerun_report["signed_row_count"] == len(first_sign["new_keys"]),
          f"first_new={first_sign['new_keys']} rerun={rerun_report['signing']}")

    # 待补格复核闭环：单位不明格 → 提交 mm 补测 → 台账回流 → 签发。
    loop_tmp = Path(tempfile.mkdtemp(prefix="delivery-recheck-"))
    ref_csv = (
        "sample_id,split,scan_id,strip,cell,delta_mm,repeat_mm\n"
        "REF-E2,待排程,SW-REF,东侧,2,1.92,1.90\n"
        "REF-E3,待排程,SW-REF,东侧,3,1.55,1.60\n"
    )
    bad_unit_csv = (
        "sample_id,split,scan_id,strip,cell,delta_mm,repeat_mm\n"
        "BAD-W18,待排程,SW-BAD,西侧,18,9100.0,-8800.0\n"
    )
    loop_ledger = loop_tmp / "ledger.json"
    loop_out = loop_tmp / "out"
    loop_report = run_delivery([
        BatchSource("REF", "旧表基准", csv_text=ref_csv),
        BatchSource("BAD", "单位不明批", csv_text=bad_unit_csv),
    ], out_dir=loop_out, ledger_path=loop_ledger)
    check("闭环-不明格进入待补", "西侧#18" in loop_report["queue_groups"].get("补测-单位未核实", []))
    recheck_csv = (
        "sample_id,split,scan_id,strip,cell,delta_mm,repeat_mm\n"
        "RC-W18,补测,SW-RC,西侧,18,2.21,2.18\n"
    )
    rc_result = recheck_cell(loop_ledger, "西侧#18", recheck_csv, declared_unit="mm")
    check("闭环-补测复核判定为刮冰候选", rc_result["verdict"]["decision"] == "计划刮冰",
          json.dumps(rc_result["verdict"], ensure_ascii=False))
    ledger_data = json.loads(loop_ledger.read_text(encoding="utf-8"))
    check("闭环-台账保留复核历史并转候选",
          ledger_data["pending"]["西侧#18"]["status"] == "已复核-转刮程候选"
          and len(ledger_data["pending"]["西侧#18"]["history"]) == 1)
    final_report = run_delivery([
        BatchSource("REF", "旧表基准", csv_text=ref_csv),
        BatchSource("BAD", "单位不明批", csv_text=bad_unit_csv),
    ], out_dir=loop_out, ledger_path=loop_ledger, approve_keys=["东侧#2", "东侧#3", "西侧#18"],
        reviewer="reviewer@demo.local")
    handoff = list(csv.DictReader(open(loop_out / "刮程_已签发交接.csv", encoding="utf-8-sig")))
    hkeys = [r["cell_key"] for r in handoff]
    check("闭环-补测格回流后可签发且旧确认不重复",
          hkeys == ["东侧#2", "东侧#3", "西侧#18"] and len(set(hkeys)) == 3, str(hkeys))

    return {"perf": perf, "wall_s": wall, "retry": last_log["events"], "tmp": str(tmp)}


def main() -> int:
    DELIVERABLES.mkdir(parents=True, exist_ok=True)
    print("== 1. 生成事故夹具并通过 CLI 交付 ==")
    fixture = build_incident_fixture()
    rc, out, err, wall = run_cli_subprocess([
        "run", "--input", str(INPUT_DIR), "--out", str(DELIVERABLES),
        "--ledger", str(DELIVERABLES / "交接台账.json"),
        "--manifest", str(fixture["manifest"]),
        "--approve", "东侧#2,东侧#3", "--reviewer", "reviewer@demo.local",
        "--note", "21:40 班次交付：东侧2、3格连续刮程签发。",
    ])
    print(out[-1200:])
    if rc != 0:
        print(err, file=sys.stderr)
        return 1
    check("CLI 首次交付退出码 0", rc == 0, f"wall={wall:.2f}s")

    print("== 2. 叙事断言 ==")
    assert_incident_deliverables(fixture)

    print("== 3. 重复签发幂等 ==")
    check_idempotent_rerun()

    print("== 4. 5000×60 性能 / 重试 / 补测闭环 ==")
    stress_paths = build_stress_fixture()
    stress_summary = check_stress_performance_and_retry(stress_paths)

    report = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "all_passed": all(item["ok"] for item in CHECKLIST),
        "checks": CHECKLIST,
        "stress": stress_summary,
        "deliverables": {
            "dir": str(DELIVERABLES),
            "files": sorted(p.name for p in DELIVERABLES.glob("*") if p.is_file()),
        },
    }
    ACCEPTANCE_REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n验收报告：{ACCEPTANCE_REPORT}")
    passed = sum(1 for item in CHECKLIST if item["ok"])
    print(f"检查项 {passed}/{len(CHECKLIST)} 通过；all_passed={report['all_passed']}")
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
