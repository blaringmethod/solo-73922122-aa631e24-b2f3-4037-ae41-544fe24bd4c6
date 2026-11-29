# 杠杆展台换砝码工单服务

两名布展员各自负责杠杆一侧，按录入顺序逐步加减砝码。服务用最少轮次把两侧动作编排成工单，并通过 FastAPI 提供开单、查看当前轮、按轮报完的接口；SQLite 持久化工单与进度。

## 规则落实

- 单位：重量为克，距离为厘米，力矩为克·厘米；力矩按 **左负右正** 计算。
- 左右各至多 20 步，每步为带正负号的克数 + 距支点厘米数（厘米数不能为负）。
- 各侧动作**保持原录入顺序**；一轮可只做一侧，也可以两侧同时安排。
- 同一轮内，两侧动作可以**任意穿插**。因此规划要求：该轮涉及的所有左右前缀组合状态（从起点到每步做完）都落在总重、力矩上下限内。任一状态越界即判该轮不可行。
- 目标为**最少轮数**（DP 求最短路，O(n²m²) 预处理区间最值后判定每个矩形区域）。
- 起始状态越界、或任何编排都无法完成全部动作时返回 **422**，且**不创建工单**。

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
  "total_rounds": 2,
  "current_round": {
    "round_no": 1,
    "total_rounds": 2,
    "left":  {"side": "left",  "required": true,  "reported": false, "steps": [...]},
    "right": {"side": "right", "required": false, "reported": false, "steps": []}
  }
}
```

`steps[].step_no` 是该侧原录入顺序中的序号；`torque_gcm` 为该步力矩贡献（左负右正）。完工后 `status = completed`、`current_round = null`。

### 3. 报到 `POST /work-orders/{id}/reports`

```json
{"round_no": 1, "side": "left"}
```

- 只接受**当前轮**；本轮有动作的侧**全部报完**才推进到下一轮，最后一轮报完即完工。
- 重报（该侧本轮已报过）：`accepted=true, advanced=false`。
- 迟报（轮号小于当前轮）、提前报（轮号大于当前轮）、报到本轮无动作的侧、完工后再报：`accepted=false, advanced=false`，附 `reason`。
- 响应带完整工单快照，便于直接看下一轮。

### 4. 列表 `GET /work-orders?limit=&offset=`

分页列出工单，字段同上。

## 数据模型（SQLite）

| 表 | 用途 |
| --- | --- |
| `work_orders` | 工单参数、状态、总轮数、当前轮、时间戳 |
| `work_order_steps` | 每步所属侧/序号/轮号/克数/厘米数 |
| `progress_reports` | 每轮每侧报到记录，主键 `(work_order_id, round_no, side)` 天然幂等 |

数值以 TEXT 存储 Decimal，避免浮点误差；接口以字符串返回小数。

## 自测记录

- `python3 -m pytest tests -q`：**18 passed**（含 300 组随机用例与朴素 BFS 对拍，验证最少轮数、顺序覆盖、矩形内所有穿插状态合法）。
- 20+20 步全合法场景规划耗时约 0.25s；紧约束无解场景约 0.01s。
- 真实 HTTP 端到端（uvicorn + curl）：开两张工单（两轮、单轮双报）、越界拒绝不建单、重报/迟报不推进、重启进程后进度保留，均符合预期。

## 未完成 / 未验证项

- 本机无 Docker，未实际执行 `docker compose up`；Dockerfile 与 compose 基于标准写法交付，服务本体已本地实测。
- 未做鉴权与多用户隔离（需求未要求）。
- 未提供前端页面，操作入口为 Swagger `/docs`。
