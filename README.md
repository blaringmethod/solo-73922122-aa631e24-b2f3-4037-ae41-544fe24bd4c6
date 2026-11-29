# 杠杆展台换砝码工单服务

两名布展员各自负责杠杆一侧，按录入顺序逐步加减砝码。服务用最少轮次把两侧动作编排成工单，并通过 FastAPI 提供开单、查看当前轮、按轮报完的接口；SQLite 持久化工单与进度。

此外提供**共用料柜**能力：料柜登记至多 4 种整克规格、每种库存至多 12 枚；开单可选择从料柜领用，含加码的轮次必须先**发料**（给每次加码单独配一包、恰好凑足克数）才能报到，整轮配齐才扣料放行，配不齐则报缺料、保留库存。

## 规则落实

- 单位：重量为克，距离为厘米，力矩为克·厘米；力矩按 **左负右正** 计算。
- 左右各至多 20 步，每步为带正负号的克数 + 距支点厘米数（厘米数不能为负）。
- 各侧动作**保持原录入顺序**；一轮可只做一侧，也可以两侧同时安排。
- 同一轮内，两侧动作可以**任意穿插**。因此规划要求：该轮涉及的所有左右前缀组合状态（从起点到每步做完）都落在总重、力矩上下限内。任一状态越界即判该轮不可行。
- 目标为**最少轮数**（DP 求最短路，O(n²m²) 预处理区间最值后判定每个矩形区域）。
- 起始状态越界、或任何编排都无法完成全部动作时返回 **422**，且**不创建工单**。

### 料柜与发料

- 料柜至多登记 **4 种整克规格**，每种规格累计库存至多 **12 枚**；补货违反上限返回 422 且库存不变。
- 开单传 `use_cabinet=true` 表示从料柜领用：全单加码（正克数）**至多 8 次**、加码量必须为**整克**，否则 422 不建单。卸下（负克数）的砝码另放，不动料柜、也不参与配包，且卸下量不要求整克。
- 含加码的轮在发料前处于**待发料**：详情、列表、报完响应都标 `material_status=pending_dispense`、`actions_hidden=true`（steps 返回空、隐藏动作），报到一律拒绝且**不入账**。
- 发料 `POST /work-orders/{id}/dispenses` 填工单号与轮号：给该轮**每次加码单独配一包**，各包按侧（left 先）和步号列出规格与枚数，恰好凑足目标克数、同克数下取**最少枚数**。
- **整轮配齐**才在一个数据库事务里同时扣料、写领料单并放行；任一包配不齐则返回 **409 缺料**（带每包失败原因与当前库存），库存原样保留、该轮继续待发料，补货后可重新发料。
- 配包求解在写事务内基于锁内最新库存重算，配合 `BEGIN IMMEDIATE` 串行化并发发料，**并发也不会超领**。
- 已发料轮重试发料**幂等返回原领料单**（`replayed=true`），即使已经换轮、完工或服务重启，库存也只扣一次（领料单持久化在 SQLite）。
- 不含加码的轮（纯卸下或非料柜工单）为 `not_required`，无需发料、照常报到；其他已放行工单在配包期间仍能正常报完。

## 运行

```bash
docker compose up --build -d
```

- 交互文档：<http://localhost:8000/docs>
- 健康检查：<http://localhost:8000/healthz>
- 数据卷 `bench-data` 保存 SQLite 文件，重启后进度保留。

本地不装 Docker 时也可直接运行：

```bash
pip install -r requirements.txt
DATABASE_PATH=data/workbench.db uvicorn app.main:app --port 8000
```

本地开发环境未安装 Docker，本项目交付物包含 Dockerfile / compose，但未能在本机实际 `docker compose up` 验证；接口与持久化已用 uvicorn + HTTP 实测（见下方自测记录）。

## 接口

### 1. 开单 `POST /work-orders`

```json
{
  "start_weight_g": 1000,
  "start_torque_gcm": 0,
  "weight_min_g": 800,
  "weight_max_g": 1200,
  "torque_min_gcm": -5000,
  "torque_max_gcm": 5000,
  "left":  [{"grams": 100, "distance_cm": 10}, {"grams": -50, "distance_cm": 8}],
  "right": [{"grams": 100, "distance_cm": 10}]
}
```

成功返回 `201` 和工单（含 `id`、`total_rounds`、`current_round`）。无解返回 `422`：

```json
{"detail": {"code": "no_feasible_plan", "message": "..."}}
```

其他错误码：`start_out_of_bounds`（起始状态越界）。参数层面的错误（超 20 步、负距离、上下限倒置等）由 FastAPI 校验，返回标准 `422`。

### 2. 查看 `GET /work-orders/{id}`

**只返回当前轮**，结构如下；`required` 表示该侧本轮有动作、需要报到：

```json
{
  "id": "...",
  "status": "in_progress",
  "use_cabinet": true,
  "total_rounds": 2,
  "current_round": {
    "round_no": 1,
    "total_rounds": 2,
    "material_status": "pending_dispense",
    "actions_hidden": true,
    "left":  {"side": "left",  "required": true,  "reported": false, "steps": []},
    "right": {"side": "right", "required": false, "reported": false, "steps": []}
  }
}
```

`steps[].step_no` 是该侧原录入顺序中的序号；`torque_gcm` 为该步力矩贡献（左负右正）。完工后 `status = completed`、`current_round = null`。

`material_status` 取值：

- `not_required`：非料柜工单，或本轮没有加码（纯卸下），无需发料；
- `pending_dispense`：料柜工单本轮含加码但尚未发料，`actions_hidden=true`、steps 隐藏、报到被拒；
- `dispensed`：本轮已发料放行，动作恢复可见、可正常报到。

### 3. 报到 `POST /work-orders/{id}/reports`

```json
{"round_no": 1, "side": "left"}
```

- 只接受**当前轮**；本轮有动作的侧**全部报完**才推进到下一轮，最后一轮报完即完工。
- 待发料轮（`pending_dispense`）的报到返回 `accepted=false` 并说明"待发料"，**不写入账、不推进**。
- 重报（该侧本轮已报过）：`accepted=true, advanced=false`。
- 迟报（轮号小于当前轮）、提前报（轮号大于当前轮）、报到本轮无动作的侧、完工后再报：`accepted=false, advanced=false`，附 `reason`。
- 响应带完整工单快照，便于直接看下一轮。

### 4. 列表 `GET /work-orders?limit=&offset=`

分页列出工单，字段同上；待发料轮同样带 `material_status` 与隐藏标记。

### 5. 料柜库存 `GET /cabinet`

```json
{"specs": [{"grams": 100, "count": 4}], "spec_kinds": 1,
 "max_spec_kinds": 4, "max_stock_per_spec": 12}
```

### 6. 补货 `POST /cabinet/restocks`

```json
{"items": [{"grams": 100, "count": 4}, {"grams": 50, "count": 6}]}
```

- 规格为正整数克重；同请求内相同规格先合并。登记规格至多 4 种、每种累计库存至多 12 枚。
- 超限返回 422（`code=cabinet_limit_exceeded`），库存不变。成功返回补货后的完整库存。

### 7. 发料 `POST /work-orders/{id}/dispenses`

```json
{"round_no": 1}
```

给该轮每次加码单独配一包。成功 `200`：

```json
{
  "work_order_id": "...",
  "round_no": 1,
  "material_status": "dispensed",
  "replayed": false,
  "requisition_id": "...",
  "packs": [
    {"side": "left", "step_no": 1, "target_grams": 100, "total_pieces": 1,
     "lines": [{"grams": 100, "count": 1}]},
    {"side": "right", "step_no": 1, "target_grams": 70, "total_pieces": 2,
     "lines": [{"grams": 50, "count": 1}, {"grams": 20, "count": 1}]}
  ]
}
```

- 整轮配齐才扣料并写领料单；`replayed=true` 表示重试命中历史领料单、不再扣料。
- 配不齐返回 **409**（`code=insufficient_stock`），`failures` 列出每个配不齐的加码包及原因，`cabinet` 给出未扣减的当前库存；该轮保持待发料。
- 非料柜工单、轮号越界、该轮无加码：返回 422（`code=dispense_not_allowed`）。

## 数据模型（SQLite）

| 表 | 用途 |
| --- | --- |
| `work_orders` | 工单参数（含 `use_cabinet` 标记）、状态、总轮数、当前轮、时间戳 |
| `work_order_steps` | 每步所属侧/序号/轮号/克数/厘米数 |
| `progress_reports` | 每轮每侧报到记录，主键 `(work_order_id, round_no, side)` 天然幂等 |
| `cabinet_stock` | 料柜各整克规格的当前库存，主键为克重，约束 0≤枚数≤12 |
| `requisitions` | 每张领料单（一次成功发料），`(work_order_id, round_no)` 唯一，保证每轮只发一次 |
| `requisition_packs` | 领料单内每个加码包（侧、步号、目标克数、总枚数） |
| `requisition_pack_items` | 每个包内各规格的克重与枚数 |

数值以 TEXT 存储 Decimal，避免浮点误差；接口以字符串返回小数。料柜克重与加码量为整数。旧库启动时自动幂等补 `use_cabinet` 列并建新表。

## 自测记录

- `python3 -m pytest tests -q`：**48 passed**。
  - 原规划器/接口 19 个用例（含 300 组随机用例与朴素 BFS 对拍）全部保留通过，无回归。
  - 新增 `test_pack.py`（13 个）：最少枚数、库存上限、贪心失效回溯、凑不齐诊断、整轮全有或全无、共享库存不超用。
  - 新增 `test_dispense.py`（16 个）：补货 4 种/12 枚上限、开单 8 次/整克校验、待发料隐藏与拒收、配齐扣料、缺料 409 保留库存、补货后重发、幂等回放（含换轮/完工/重启）、两单争料、真实多线程并发不超领、其他已放行工单仍可报完。
- 真实 HTTP 端到端（uvicorn + urllib，多组独立 SQLite 库）：
  - 两张料柜工单争料：A 发料成功扣料，B 同时段发料 409 缺料、库存不动、仍待发料；补货后 B 再发成功。
  - 5 张工单真实线程并发抢只够 1 张的库存：恰好 1 个 200、4 个 409，库存不出现负数、失败单全部保持待发料。
  - 多轮工单逐轮发料、纯卸下轮免发料、换轮/完工/重启后重试均回放原单且库存只扣一次。
  - `/docs` 与 `/openapi.json` 正常，发料接口注册了 200/409/422 响应模型。

## 未完成 / 未验证项

- 本机无 Docker 守护进程，未实际执行 `docker compose up`；Dockerfile / compose 沿用原标准写法（数据卷 `bench-data` 持久化 SQLite，新表随启动自动创建），服务本体已用 uvicorn + 真实 HTTP 实测。
- 未做鉴权与多用户隔离（需求未要求）。
- 未提供前端页面，操作入口为 Swagger `/docs`。
- 配包按"恰好克数、枚数最少"实现；需求未规定枚数相同时的进一步偏好，代码在枚数相同时优先使用更大克重规格以保证结果确定。
