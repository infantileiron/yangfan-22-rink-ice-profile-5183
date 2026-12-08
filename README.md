# 霜梧冰场·夜班刮冰区段复核

把双测头冰面网格的有符号高差转成高点刮冰、低洼补冰和重测交接单。

霜梧社区冰场夜班整冰组 · 8 人，轮值维护一块训练冰面。末场训练结束后，测量员沿板墙基准线走双测头测量车，按条带和格号记下两路高差。班组在电子表格圈出高点，再逐格检查能否合并为一条刮冰区段。

- 高差同时有正值和负值，规则性积冰使正尾很长，原始值的标准差容易被少数高点放大。
- 两路读数严重不一致的格子会被平均值掩盖，临近的低洼也容易被混进长刮程。
- 候选点、重测点和已经签发的区段共用一份表，交接时需要重新拼接可以下发的连续格。

**上游** 导入同一基准标高下的三轮历史拟合、两轮独立留出和今夜待排测次。每行记录条带、沿行进方向的格号和双测头带符号高差。

**下游** 复核员按建议选中样点签发，模拟整冰班组消费按连续格合并的已签刮程和三类复核名单。

## 业务接口

| 模块 | 接口 |
|---|---|
| 双测头冰面网格 | `GET /api/datasets` 查询，`POST /api/datasets` 按内容哈希登记 CSV |
| 刮冰排程单 | `POST /api/runs` 提交异步计算，`GET /api/runs/{id}` 读取状态、结果和指标 |
| 条带测格建议 | `GET /api/domain/scraper-shift/{run_id}` 提供下游结构化数据，`GET /api/runs/{id}/csv` 导出明细 |
| 整冰交接 | `POST /api/runs/{id}/review` 复核签发，`GET /api/runs/{id}/handoff.csv` 导出已签发项目 |
| 审计 | `GET /api/audit` 读取导入、计算、签发、退回记录 |

## 模型与输入

**仅训练测次拟合 Yeo–Johnson，并按连续网格规划刮程**

先隔离两测头高差之差大于 0.25 mm 的不一致格。用三轮可信历史双测值均值拟合 Yeo–Johnson 最大似然幂参数及变换空间均值、尺度，用独立测次比较原始和变换后的留出偏度。可信待排点同时超过正向标准化阈值和 0.35 mm 高差才建议刮冰；达到 -0.55 mm 的低洼独立分流，无法以平均值代替实地复核。按同测次、同条带和相邻整数格合并刮程；每段签发只覆盖被勾选的格。

| CSV 字段 | 含义 | 格式 |
|---|---|---|
| `sample_id` | 测格流水号 | text |
| `split` | 测次用途 | 拟合 / 留出 / 待排程 |
| `scan_id` | 测次编号 | text |
| `strip` | 条带 | 东侧 / 中线 / 西侧 |
| `cell` | 沿条带格号 | 1–120 |
| `delta_mm` | 主测头高差（mm） | -15–15 |
| `repeat_mm` | 副测头高差（mm） | -15–15 |

运行参数 `scrape_z` 默认 1.55，范围 0.25–4。可信测量平均高差至少 0.35 mm，且在训练变换尺度上的正向分数达到阈值，才进入模拟刮程。

数据不足或输入口径不成立时，任务返回 `failed` 及诊断信息。演示使用固定种子；可用数据版本 SHA-256、运行参数与依赖版本复现。

## 启动

```bash
cp .env.example .env
docker compose up -d --build --wait
curl -fsS http://127.0.0.1:19501/healthz
```

API `http://127.0.0.1:19501`，OpenAPI 入口 `/docs`，数据库端口 `18001`（loopback）。
网关、FastAPI、计算 worker、MySQL 8、Redis 均由 Compose 管理。SQLAlchemy 负责持久化，scikit-learn/NumPy 与 SciPy 用于计算。

默认演示账号的邮箱为 `analyst@demo.local`、`reviewer@demo.local` 和 `viewer@demo.local`，统一密码 `Yangfan-demo-2026`。

| 角色 | 权限 |
|---|---|
| 分析员 `analyst` | 导入 CSV、提交计算、读取结果与导出 |
| 复核员 `reviewer` | 检查业务结果、签发或退回复核 |
| 观察员 `viewer` | 读取数据、计算、交接与审计 |

```bash
curl -fsS http://127.0.0.1:19501/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"email":"analyst@demo.local","password":"Yangfan-demo-2026"}'
```

携带返回的 `token`，以 `Authorization: Bearer <token>` 访问业务接口。

## 演示班次

种子数据 `霜梧_训练冰场夜班双测_2026-11-29.csv` 的文件可从数据版本接口导出。

1. 21:10 末场离冰，夜班长导出霜梧_训练冰场夜班双测_2026-11-29.csv。
2. 21:18 分析员按测次号确认 144 个拟合格、96 个独立留出格和 15 个今晚待排格。
3. 21:24 使用 1.55 的变换阈值提交夜班排程。
4. 21:27 核对东侧 2、3 两格合为一段，5 格前的 4 格低洼保留为间隔。
5. 21:31 把中线 2 格的双测头偏差交回测量员，领取东侧低洼补冰单。
6. 21:36 复核员勾选东侧 2、3 两格，签发后在同一刮程端点核对已签范围。

## 21:40 混批单位对齐交付（新扫描车千倍高差事故）

新扫描车批次的高度约为旧表的 **1000 倍**（设备实际输出微米级计数，CSV 表头仍写 `delta_mm`）。旧表与新批混排后，同一「条带 + 格号」会得到相差千倍的高低点，朴素阈值会把同一冰面切成互相矛盾的刮程与补测点。为此新增独立的批量交付子系统 `backend/src/business/delivery/`，在不改变既有 `/api/runs` Yeo–Johnson 流程的前提下，提供「物理量对齐后分流」的夜班交付链路。

**单位核实（不盲信表头）**

1. 表头/显式声明口径先过物理量程闸门（≥99% 读数落在 ±15 mm，沿用 `profile.json` 口径）；旧表由此成为已核实 mm 基准；
2. 表头口径被数据否定的批次，在候选因子 `1 / 1e-3 / 1000 / 1e-2 / 1e-6`（原始值→mm）中选择能让读数回到量程、并与已核实基准**同条带同格对齐**的因子：≥3 个重合格、中位残差 ≤0.5 mm、符号一致 ≥90%、换算量级比 0.5–2（防止 `1e-6` 把值压成近零的伪候选）；
3. 只有量程巧合、缺少同格对齐证据的批次判定为 `单位待核实`，其格点只进入补测清单，**绝不进入已确认刮程段**；
4. 跨批次对齐只比较同一班次口径（`split=待排程`）的当前测格；历史拟合/留出测次仍只用于 Yeo–Johnson 标定。

**对齐、分流与连续段**：同一 `(条带, 格号)` 的多次测次取稳健中位得到对齐高差与中位双测头差；阈值与既有规则完全一致（双测头差 >0.25 mm → 重测；≤ -0.55 mm → 低洼补冰；≥0.35 mm 且变换 z ≥ `scrape_z` → 计划刮冰；≥0.85 mm 未过 z → 高点复核），另加同格离散度闸门（q90–q10 >1 mm 或极差 >2 mm → 一致性复核）。刮冰格按同条带相邻整数格合并为稳定段号（如 `SG-E-01` = 东侧 2–3），并执行段/格一致性校验：段成员恰为全部刮冰格、区间连续、隔离格不泄漏、明细 `segment_id` 与段汇总一一对应。

**重试与幂等**：批次按行流式解析，单行错误进 `line_errors` 不拖垮批次；表头/读取级致命失败按 `--retries`（默认 3）重新读取源（模拟最后一批写入未完成时重试成功）。JSON 交接台账（`交接台账.json`）按批次内容 SHA-256 登记，按 `cell_key` 对已确认格去重：重复签发只产生 `existing_keys`，交接 CSV 每格一行；补测复核读数写入台账后在下次交付对齐时回流，待补格始终可复核。个别批次失败或单位不明时，其余格照常产出交付物，交接不停车。

**一键验收（固定种子，44 项断言）**

```bash
bash /workspace/run_acceptance.sh
# 等价于：cd backend && python -m scripts.acceptance_delivery
```

脚本生成事故夹具（旧表=种子 255 行 mm；新批=今夜 15 格 ×1000 重扫；4 行单位不明批）与 **恰好 5,000 行 / 60 个测次 / 6 个批次** 的压力夹具（前 3 批 mm、后 3 批千倍），完成 CLI 交付、叙事断言、重复签发幂等、最后一批失败重试、补测闭环，并在子进程中测量性能。本次环境实测：5000×60 单次分析约 **40 ms**、子进程墙钟约 **0.08 s**、峰值 RSS 约 **27 MiB**（门限 2 s / 300 MiB）；结果写入 `deliverables/验收报告.json`（`all_passed=true`）。

**交付物**（`/workspace/deliverables/`，UTF-8 BOM，Excel 可直接打开）

| 文件 | 内容 |
|---|---|
| `刮程_可签发.csv` | 段级可签发刮程：段号、条带、起止格、成员键、峰值、z、各批次单位核实证据、状态 |
| `分格结论明细.csv` | 每格对齐均值、双测头差、离散度、z、观测/测次/批次数、决策、段号、确认标记 |
| `补测清单.csv` | 单位未核实、双测头不一致、同格冲突、低洼补冰、高点复核、批次失败/异常行，含原始值与候选换算因子 |
| `刮程_已签发交接.csv` | 复核员签发后的逐格交接（复核人、时间、备注），按台账幂等生成 |
| `交接报告.json` / `交接台账.json` | 全量报告（单位结论、重试日志、性能、一致性校验）与幂等台账 |
| `input_batches/`、`验收夹具_5000x60/` | 事故与压力夹具原始 CSV 和批次清单，可重放 |

**CLI**

```bash
cd /workspace/backend
python -m src.business.delivery.cli run \
  --input /workspace/deliverables/input_batches \
  --out /workspace/deliverables \
  --ledger /workspace/deliverables/交接台账.json \
  --manifest /workspace/deliverables/input_batches/批次清单.json \
  --approve '东侧#2,东侧#3' --reviewer reviewer@demo.local
python -m src.business.delivery.cli recheck \
  --ledger /workspace/deliverables/交接台账.json --key 西侧#18 --csv 补测读数.csv
python -m pytest tests/ -q   # 10 个单元/回归测试
```

**HTTP 接口**（沿用 `/api` 前缀与 JWT 角色：分析员提交/复核补测，复核员签发，观察员只读）

- `POST /api/delivery/runs`：提交 `{name?, scrape_z, batches:[{name, csv, batch_id?, unit?, canonical?}], approve?[], note?}`，同步返回报告并落盘；
- `GET /api/delivery/runs`、`GET /api/delivery/runs/{id}`：列表/报告；
- `POST /api/delivery/runs/{id}/sign`（reviewer）：`{keys:[cell_key...], note}` 幂等签发；
- `POST /api/delivery/runs/{id}/recheck`（analyst）：`{key, csv, unit?}` 待补格复核回流；
- `GET /api/delivery/runs/{id}/ledger`：台账；
- `GET /api/delivery/runs/{id}/scrape.csv|detail.csv|remeasure.csv|handoff.csv`：导出四类 CSV。

运行时状态目录由 `DELIVERY_HOME` 控制（缺省 `$ARTIFACTS_DIR/delivery` 或 `/tmp/delivery-home`）。

## 维护

- 在容器内重播 seed，执行 `docker compose exec -T backend python -m scripts.seed_demo`。同内容只登记一次。
- 本地开发可安装 `backend/requirements.txt`，进入 `backend/` 后为 API 与 worker 设置相同的数据库和 Redis 连接，再分别运行 `uvicorn src.main:app` 和 `python -m src.worker`。
- `backend/src/business` 存放数据生成、核心算法和业务交接，`models/routes/services` 管理存储、认证、任务和复核，`scripts/seed_demo.py` 与 `migrations` 负责初始化。
- `BACKEND_PORT`、`DB_PORT` 控制本机端口，`SEED_DEMO` 控制启动演示数据，`DB_PASSWORD` 和 `JWT_SECRET` 配置连接与签名。部署时使用独立签名密钥及数据库密码，并关闭演示数据。
- `Role`、`Stage`、`Decision` 位于 `src/constants/workflow.py`，用于 JWT、运行响应和复核接口。
- 停止本项目用 `docker compose down`，保留数据库与计算产物命名卷。

本项目采用 MIT 许可，详见 LICENSE。
