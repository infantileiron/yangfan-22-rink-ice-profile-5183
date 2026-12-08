"""霜梧冰场·夜班批量单位对齐交付子系统。

公共入口：

- :func:`run_delivery`：多批次解析重试 → 单位核实对齐 → 分流 → 连续刮程 →
  台账幂等 → 交付 CSV/JSON；
- :func:`recheck_cell`：待补格的补测复核回流；
- :class:`DeliveryLedger`：跨运行的已确认格/待补格台账；
- :class:`BatchSource`：批次输入（文件/文本/可注入读取器）。
"""

from .batches import BatchParseError, BatchSource, ParsedBatch, parse_batch
from .ledger import DeliveryLedger
from .pipeline import recheck_cell, run_delivery
from .reconcile import (
    CONFLICT,
    FILL,
    RESURVEY,
    ROUTINE,
    SCRAPE,
    UNIT_PENDING,
    CellAlignment,
    align_cells,
    build_segments,
    consistency_checks,
)
from .units import UnitVerdict, cell_key, verify_batch

__all__ = [
    "run_delivery",
    "recheck_cell",
    "DeliveryLedger",
    "BatchSource",
    "ParsedBatch",
    "BatchParseError",
    "parse_batch",
    "CellAlignment",
    "align_cells",
    "build_segments",
    "consistency_checks",
    "UnitVerdict",
    "cell_key",
    "verify_batch",
    "SCRAPE",
    "FILL",
    "RESURVEY",
    "ROUTINE",
    "UNIT_PENDING",
    "CONFLICT",
]
