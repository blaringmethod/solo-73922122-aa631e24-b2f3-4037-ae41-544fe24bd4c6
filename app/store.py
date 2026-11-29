"""SQLite 持久化：工单、每步所属轮次、报到进度、料柜库存与领料单。"""

from __future__ import annotations

import os
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .models import MAX_SPEC_KINDS, MAX_STOCK_PER_SPEC
from .pack import PackLine, plan_round_packs
from .planner import Bounds, PlanResult, Step, plan_rounds


SCHEMA = """
CREATE TABLE IF NOT EXISTS work_orders (
    id              TEXT PRIMARY KEY,
    status          TEXT NOT NULL CHECK (status IN ('in_progress', 'completed')),
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    completed_at    TEXT,
    use_cabinet     INTEGER NOT NULL DEFAULT 0,
    start_weight_g  TEXT NOT NULL,
    start_torque_gcm TEXT NOT NULL,
    weight_min_g    TEXT NOT NULL,
    weight_max_g    TEXT NOT NULL,
    torque_min_gcm  TEXT NOT NULL,
    torque_max_gcm  TEXT NOT NULL,
    total_rounds    INTEGER NOT NULL,
    current_round   INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS work_order_steps (
    work_order_id   TEXT NOT NULL REFERENCES work_orders(id) ON DELETE CASCADE,
    side            TEXT NOT NULL CHECK (side IN ('left', 'right')),
    step_no         INTEGER NOT NULL,
    round_no        INTEGER NOT NULL,
    grams           TEXT NOT NULL,
    distance_cm     TEXT NOT NULL,
    PRIMARY KEY (work_order_id, side, step_no)
);

CREATE TABLE IF NOT EXISTS progress_reports (
    work_order_id   TEXT NOT NULL REFERENCES work_orders(id) ON DELETE CASCADE,
    round_no        INTEGER NOT NULL,
    side            TEXT NOT NULL CHECK (side IN ('left', 'right')),
    reported_at     TEXT NOT NULL,
    PRIMARY KEY (work_order_id, round_no, side)
);

CREATE TABLE IF NOT EXISTS cabinet_stock (
    grams           INTEGER PRIMARY KEY CHECK (grams > 0),
    count           INTEGER NOT NULL CHECK (count >= 0 AND count <= 12)
);

CREATE TABLE IF NOT EXISTS requisitions (
    id              TEXT PRIMARY KEY,
    work_order_id   TEXT NOT NULL REFERENCES work_orders(id) ON DELETE CASCADE,
    round_no        INTEGER NOT NULL,
    created_at      TEXT NOT NULL,
    UNIQUE (work_order_id, round_no)
);

CREATE TABLE IF NOT EXISTS requisition_packs (
    id              TEXT PRIMARY KEY,
    requisition_id  TEXT NOT NULL REFERENCES requisitions(id) ON DELETE CASCADE,
    work_order_id   TEXT NOT NULL,
    round_no        INTEGER NOT NULL,
    side            TEXT NOT NULL CHECK (side IN ('left', 'right')),
    step_no         INTEGER NOT NULL,
    target_grams    INTEGER NOT NULL,
    total_pieces    INTEGER NOT NULL,
    sort_order      INTEGER NOT NULL,
    UNIQUE (work_order_id, round_no, side, step_no)
);

CREATE TABLE IF NOT EXISTS requisition_pack_items (
    pack_id         TEXT NOT NULL REFERENCES requisition_packs(id) ON DELETE CASCADE,
    grams           INTEGER NOT NULL,
    count           INTEGER NOT NULL,
    PRIMARY KEY (pack_id, grams)
);
"""

# 旧库（升级前没有料柜列）补列，幂等。
MIGRATIONS = (
    "ALTER TABLE work_orders ADD COLUMN use_cabinet INTEGER NOT NULL DEFAULT 0",
)


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class StoredStep:
    side: str
    step_no: int
    round_no: int
    grams: Decimal
    distance_cm: Decimal

    @property
    def torque_gcm(self) -> Decimal:
        sign = Decimal(-1) if self.side == "left" else Decimal(1)
        return sign * self.grams * self.distance_cm


@dataclass(frozen=True)
class WorkOrderRecord:
    id: str
    status: str
    created_at: str
    updated_at: str
    completed_at: str | None
    use_cabinet: bool
    start_weight_g: Decimal
    start_torque_gcm: Decimal
    weight_min_g: Decimal
    weight_max_g: Decimal
    torque_min_gcm: Decimal
    torque_max_gcm: Decimal
    total_rounds: int
    current_round: int
    steps: tuple[StoredStep, ...]

    @property
    def current_steps(self) -> list[StoredStep]:
        if self.status != "in_progress":
            return []
        return [step for step in self.steps if step.round_no == self.current_round]

    def required_sides_for(self, round_no: int) -> dict[str, list[StoredStep]]:
        result: dict[str, list[StoredStep]] = {"left": [], "right": []}
        for step in self.steps:
            if step.round_no == round_no:
                result[step.side].append(step)
        for steps in result.values():
            steps.sort(key=lambda item: item.step_no)
        return result

    def addition_steps_for(self, round_no: int) -> list[StoredStep]:
        """该轮所有加码（正克数）动作，按侧（left 先）和步号排列。"""

        additions = [
            step
            for step in self.steps
            if step.round_no == round_no and step.grams > 0
        ]
        additions.sort(key=lambda item: (item.side != "left", item.side, item.step_no))
        return additions

    def round_has_addition(self, round_no: int) -> bool:
        return any(
            step.round_no == round_no and step.grams > 0 for step in self.steps
        )


def _to_decimal(raw: str) -> Decimal:
    try:
        return Decimal(raw)
    except (InvalidOperation, TypeError) as exc:  # pragma: no cover - 数据损坏防御
        raise ValueError(f"数据库中的数值无法解析: {raw!r}") from exc


@dataclass(frozen=True)
class StoredPackLine:
    grams: int
    count: int


@dataclass(frozen=True)
class StoredPack:
    side: str
    step_no: int
    target_grams: int
    total_pieces: int
    lines: tuple[StoredPackLine, ...]


@dataclass(frozen=True)
class StoredRequisition:
    requisition_id: str
    work_order_id: str
    round_no: int
    created_at: str
    packs: tuple[StoredPack, ...]


@dataclass(frozen=True)
class DispenseOutcome:
    """发料结果。

    - kind='dispensed': 本次成功配齐并扣料（首次）。
    - kind='replayed': 该轮已发过料，返回原领料单，不再扣料。
    - kind='shortage': 配不齐，failures 给出原因，库存不变、轮保持待发料。
    - kind='rejected': 业务规则不允许（非料柜工单、轮号非法等），reason 说明。
    """

    kind: str
    requisition: StoredRequisition | None = None
    failures: tuple[dict[str, str], ...] = ()
    reason: str | None = None


def _row_to_record(row: sqlite3.Row, step_rows: list[sqlite3.Row]) -> WorkOrderRecord:
    steps = tuple(
        StoredStep(
            side=step["side"],
            step_no=step["step_no"],
            round_no=step["round_no"],
            grams=_to_decimal(step["grams"]),
            distance_cm=_to_decimal(step["distance_cm"]),
        )
        for step in step_rows
    )
    return WorkOrderRecord(
        id=row["id"],
        status=row["status"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        completed_at=row["completed_at"],
        use_cabinet=bool(row["use_cabinet"]),
        start_weight_g=_to_decimal(row["start_weight_g"]),
        start_torque_gcm=_to_decimal(row["start_torque_gcm"]),
        weight_min_g=_to_decimal(row["weight_min_g"]),
        weight_max_g=_to_decimal(row["weight_max_g"]),
        torque_min_gcm=_to_decimal(row["torque_min_gcm"]),
        torque_max_gcm=_to_decimal(row["torque_max_gcm"]),
        total_rounds=row["total_rounds"],
        current_round=row["current_round"],
        steps=steps,
    )


class Store:
    def __init__(self, db_path: str | os.PathLike[str]) -> None:
        self.db_path = str(db_path)
        directory = Path(self.db_path).resolve().parent
        directory.mkdir(parents=True, exist_ok=True)
        self.init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        return conn

    def init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA)
            existing_cols = {
                item["name"]
                for item in conn.execute("PRAGMA table_info(work_orders)").fetchall()
            }
            for statement in MIGRATIONS:
                column = statement.split("ADD COLUMN")[1].split()[0]
                if column not in existing_cols:
                    conn.execute(statement)

    def create_work_order(
        self,
        *,
        start_weight_g: Decimal,
        start_torque_gcm: Decimal,
        weight_min_g: Decimal,
        weight_max_g: Decimal,
        torque_min_gcm: Decimal,
        torque_max_gcm: Decimal,
        left: list[Step],
        right: list[Step],
        plan: PlanResult,
        use_cabinet: bool = False,
    ) -> WorkOrderRecord:
        if not plan.feasible:
            raise ValueError("不能为无解方案创建工单")
        work_order_id = uuid.uuid4().hex
        now = utcnow()
        total_rounds = len(plan.rounds)
        rows: list[tuple] = []
        for round_plan in plan.rounds:
            for offset in range(round_plan.left_count):
                index = round_plan.left_start + offset
                step = left[index]
                rows.append(
                    (work_order_id, "left", index + 1, round_plan.round_no,
                     format(step.grams, "f"), format(step.distance_cm, "f"))
                )
            for offset in range(round_plan.right_count):
                index = round_plan.right_start + offset
                step = right[index]
                rows.append(
                    (work_order_id, "right", index + 1, round_plan.round_no,
                     format(step.grams, "f"), format(step.distance_cm, "f"))
                )
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if total_rounds == 0:
                    # 没有任何动作: 起始状态已校验合法, 直接完工。
                    conn.execute(
                        """
                        INSERT INTO work_orders (
                            id, status, created_at, updated_at, completed_at, use_cabinet,
                            start_weight_g, start_torque_gcm, weight_min_g, weight_max_g,
                            torque_min_gcm, torque_max_gcm, total_rounds, current_round
                        ) VALUES (?, 'completed', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 1)
                        """,
                        (
                            work_order_id, now, now, now, int(use_cabinet),
                            format(start_weight_g, "f"), format(start_torque_gcm, "f"),
                            format(weight_min_g, "f"), format(weight_max_g, "f"),
                            format(torque_min_gcm, "f"), format(torque_max_gcm, "f"),
                        ),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO work_orders (
                            id, status, created_at, updated_at, completed_at, use_cabinet,
                            start_weight_g, start_torque_gcm, weight_min_g, weight_max_g,
                            torque_min_gcm, torque_max_gcm, total_rounds, current_round
                        ) VALUES (?, 'in_progress', ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                        """,
                        (
                            work_order_id, now, now, int(use_cabinet),
                            format(start_weight_g, "f"), format(start_torque_gcm, "f"),
                            format(weight_min_g, "f"), format(weight_max_g, "f"),
                            format(torque_min_gcm, "f"), format(torque_max_gcm, "f"),
                            total_rounds,
                        ),
                    )
                conn.executemany(
                    """
                    INSERT INTO work_order_steps
                        (work_order_id, side, step_no, round_no, grams, distance_cm)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    rows,
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        record = self.get_work_order(work_order_id)
        assert record is not None
        return record

    def get_work_order(self, work_order_id: str) -> WorkOrderRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM work_orders WHERE id = ?", (work_order_id,)
            ).fetchone()
            if row is None:
                return None
            step_rows = conn.execute(
                """
                SELECT * FROM work_order_steps
                WHERE work_order_id = ?
                ORDER BY side, step_no
                """,
                (work_order_id,),
            ).fetchall()
        return _row_to_record(row, step_rows)

    def list_work_orders(self, limit: int = 100, offset: int = 0) -> tuple[list[WorkOrderRecord], int]:
        with self._connect() as conn:
            total = conn.execute("SELECT COUNT(*) AS n FROM work_orders").fetchone()["n"]
            rows = conn.execute(
                "SELECT * FROM work_orders ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
            records = []
            for row in rows:
                step_rows = conn.execute(
                    """
                    SELECT * FROM work_order_steps
                    WHERE work_order_id = ?
                    ORDER BY side, step_no
                    """,
                    (row["id"],),
                ).fetchall()
                records.append(_row_to_record(row, step_rows))
        return records, total

    def get_reports(self, work_order_id: str) -> set[tuple[int, str]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT round_no, side FROM progress_reports WHERE work_order_id = ?",
                (work_order_id,),
            ).fetchall()
        return {(row["round_no"], row["side"]) for row in rows}

    def report(
        self, work_order_id: str, round_no: int, side: str
    ) -> tuple[bool, bool, str | None, WorkOrderRecord | None]:
        """记录一次报到。

        返回 (accepted, advanced, reason, record)。
        - 轮号非当前轮: 不记录、不推进(重报/迟报)。
        - 当前轮但该侧无动作: 不记录。
        - 该侧本轮已报过: 幂等接受, 不重复记录、不推进。
        - 两侧所需动作都报完: 推进到下一轮或完工。
        """
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT * FROM work_orders WHERE id = ?", (work_order_id,)
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    return False, False, "工单不存在", None
                if row["status"] == "completed":
                    conn.execute("ROLLBACK")
                    record = self.get_work_order(work_order_id)
                    return False, False, "工单已完工", record

                current = row["current_round"]
                # 料柜工单的当前轮若含加码且尚未发料：报到一律拒绝、不入账。
                if bool(row["use_cabinet"]) and self._round_has_addition_conn(
                    conn, work_order_id, current
                ) and self._get_requisition_id_conn(
                    conn, work_order_id, current
                ) is None:
                    conn.execute("ROLLBACK")
                    record = self.get_work_order(work_order_id)
                    return (
                        False,
                        False,
                        f"第 {current} 轮待发料，发料放行前不能报到",
                        record,
                    )
                if round_no < current:
                    conn.execute("ROLLBACK")
                    record = self.get_work_order(work_order_id)
                    return False, False, f"第 {round_no} 轮已结束，重报不推进", record
                if round_no > current:
                    conn.execute("ROLLBACK")
                    record = self.get_work_order(work_order_id)
                    return False, False, f"当前是第 {current} 轮，轮号未到不推进", record

                step_rows = conn.execute(
                    "SELECT side FROM work_order_steps WHERE work_order_id = ? AND round_no = ?",
                    (work_order_id, current),
                ).fetchall()
                required = {item["side"] for item in step_rows}
                if side not in required:
                    conn.execute("ROLLBACK")
                    record = self.get_work_order(work_order_id)
                    return False, False, f"第 {current} 轮 {side} 侧没有动作", record

                existing = conn.execute(
                    """
                    SELECT 1 FROM progress_reports
                    WHERE work_order_id = ? AND round_no = ? AND side = ?
                    """,
                    (work_order_id, current, side),
                ).fetchone()
                if existing is not None:
                    conn.execute("ROLLBACK")
                    record = self.get_work_order(work_order_id)
                    return True, False, "本轮该侧已报，重报不推进", record

                now = utcnow()
                conn.execute(
                    """
                    INSERT INTO progress_reports (work_order_id, round_no, side, reported_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (work_order_id, current, side, now),
                )
                reported = {
                    item["side"]
                    for item in conn.execute(
                        "SELECT side FROM progress_reports WHERE work_order_id = ? AND round_no = ?",
                        (work_order_id, current),
                    ).fetchall()
                }
                advanced = False
                if required.issubset(reported):
                    advanced = True
                    if current >= row["total_rounds"]:
                        conn.execute(
                            """
                            UPDATE work_orders
                            SET status = 'completed', completed_at = ?, updated_at = ?
                            WHERE id = ?
                            """,
                            (now, now, work_order_id),
                        )
                    else:
                        conn.execute(
                            "UPDATE work_orders SET current_round = ?, updated_at = ? WHERE id = ?",
                            (current + 1, now, work_order_id),
                        )
                else:
                    conn.execute(
                        "UPDATE work_orders SET updated_at = ? WHERE id = ?",
                        (now, work_order_id),
                    )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

        record = self.get_work_order(work_order_id)
        reason = None if advanced else "已记录，等待本轮其他有动作的侧报到"
        return True, advanced, reason, record

    # ------------------------------------------------------------------
    # 料柜
    # ------------------------------------------------------------------

    def get_cabinet(self) -> dict[int, int]:
        """返回 {规格克重: 库存枚数}，只含库存为正的规格，按克重降序。"""

        with self._connect() as conn:
            rows = conn.execute(
                "SELECT grams, count FROM cabinet_stock WHERE count > 0 ORDER BY grams DESC"
            ).fetchall()
        return {row["grams"]: row["count"] for row in rows}

    def restock(self, items: list[tuple[int, int]]) -> dict[int, int]:
        """补货。items 为 (克重, 枚数) 列表；在一个写事务里校验并落库。

        约束：登记规格至多 4 种、每种累计库存至多 12 枚。违规则回滚并抛
        ``RestockError``，库存不变。
        """

        # 同一请求里相同规格先合并。
        merged: dict[int, int] = {}
        for grams, count in items:
            merged[grams] = merged.get(grams, 0) + count

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing_rows = conn.execute(
                    "SELECT grams, count FROM cabinet_stock"
                ).fetchall()
                existing = {row["grams"]: row["count"] for row in existing_rows}
                kinds = set(existing) | set(merged)
                if len(kinds) > MAX_SPEC_KINDS:
                    raise RestockError(
                        f"料柜至多登记 {MAX_SPEC_KINDS} 种规格，当前已有 "
                        f"{len(existing)} 种，本次新增后将达 {len(kinds)} 种"
                    )
                for grams, add in merged.items():
                    new_count = existing.get(grams, 0) + add
                    if new_count > MAX_STOCK_PER_SPEC:
                        raise RestockError(
                            f"规格 {grams}g 补货后库存为 {new_count} 枚，"
                            f"超过每种至多 {MAX_STOCK_PER_SPEC} 枚的上限"
                        )
                for grams, add in merged.items():
                    conn.execute(
                        """
                        INSERT INTO cabinet_stock (grams, count) VALUES (?, ?)
                        ON CONFLICT(grams) DO UPDATE SET count = count + excluded.count
                        """,
                        (grams, add),
                    )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return self.get_cabinet()

    # ------------------------------------------------------------------
    # 发料
    # ------------------------------------------------------------------

    @staticmethod
    def _round_has_addition_conn(
        conn: sqlite3.Connection, work_order_id: str, round_no: int
    ) -> bool:
        row = conn.execute(
            """
            SELECT grams FROM work_order_steps
            WHERE work_order_id = ? AND round_no = ?
            """,
            (work_order_id, round_no),
        ).fetchall()
        return any(_to_decimal(item["grams"]) > 0 for item in row)

    @staticmethod
    def _get_requisition_id_conn(
        conn: sqlite3.Connection, work_order_id: str, round_no: int
    ) -> str | None:
        row = conn.execute(
            "SELECT id FROM requisitions WHERE work_order_id = ? AND round_no = ?",
            (work_order_id, round_no),
        ).fetchone()
        return row["id"] if row else None

    def get_requisition(
        self, work_order_id: str, round_no: int
    ) -> StoredRequisition | None:
        with self._connect() as conn:
            return self._load_requisition_conn(conn, work_order_id, round_no)

    def _load_requisition_conn(
        self, conn: sqlite3.Connection, work_order_id: str, round_no: int
    ) -> StoredRequisition | None:
        req_row = conn.execute(
            "SELECT * FROM requisitions WHERE work_order_id = ? AND round_no = ?",
            (work_order_id, round_no),
        ).fetchone()
        if req_row is None:
            return None
        pack_rows = conn.execute(
            """
            SELECT * FROM requisition_packs
            WHERE requisition_id = ?
            ORDER BY sort_order
            """,
            (req_row["id"],),
        ).fetchall()
        packs: list[StoredPack] = []
        for pack_row in pack_rows:
            item_rows = conn.execute(
                "SELECT grams, count FROM requisition_pack_items WHERE pack_id = ? ORDER BY grams DESC",
                (pack_row["id"],),
            ).fetchall()
            packs.append(
                StoredPack(
                    side=pack_row["side"],
                    step_no=pack_row["step_no"],
                    target_grams=pack_row["target_grams"],
                    total_pieces=pack_row["total_pieces"],
                    lines=tuple(
                        StoredPackLine(grams=item["grams"], count=item["count"])
                        for item in item_rows
                    ),
                )
            )
        return StoredRequisition(
            requisition_id=req_row["id"],
            work_order_id=work_order_id,
            round_no=round_no,
            created_at=req_row["created_at"],
            packs=tuple(packs),
        )

    def dispensed_rounds(self, work_order_id: str) -> set[int]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT round_no FROM requisitions WHERE work_order_id = ?",
                (work_order_id,),
            ).fetchall()
        return {row["round_no"] for row in rows}

    def dispense(self, work_order_id: str, round_no: int) -> DispenseOutcome:
        """给指定轮发料。整轮配齐才扣料并写领料单，否则缺料回滚。

        并发安全：``BEGIN IMMEDIATE`` 立即拿写锁，配包基于锁内最新库存重算，
        因此并发发料会被串行化，不会超领。已发料轮的重试直接回放原领料单。
        """

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT * FROM work_orders WHERE id = ?", (work_order_id,)
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    return DispenseOutcome(kind="rejected", reason="工单不存在")
                if not bool(row["use_cabinet"]):
                    conn.execute("ROLLBACK")
                    return DispenseOutcome(
                        kind="rejected", reason="该工单未选择从料柜领用，无需发料"
                    )
                total_rounds = row["total_rounds"]
                if round_no < 1 or round_no > total_rounds:
                    conn.execute("ROLLBACK")
                    return DispenseOutcome(
                        kind="rejected",
                        reason=f"轮号 {round_no} 超出范围（共 {total_rounds} 轮）",
                    )
                if not self._round_has_addition_conn(conn, work_order_id, round_no):
                    conn.execute("ROLLBACK")
                    return DispenseOutcome(
                        kind="rejected",
                        reason=f"第 {round_no} 轮没有加码动作，不需要发料",
                    )

                # 已发料：幂等回放，绝不二次扣料。
                existing_id = self._get_requisition_id_conn(
                    conn, work_order_id, round_no
                )
                if existing_id is not None:
                    requisition = self._load_requisition_conn(
                        conn, work_order_id, round_no
                    )
                    conn.execute("ROLLBACK")
                    assert requisition is not None
                    return DispenseOutcome(kind="replayed", requisition=requisition)

                # 锁内读取最新库存与本轮加码目标。
                stock_rows = conn.execute(
                    "SELECT grams, count FROM cabinet_stock WHERE count > 0"
                ).fetchall()
                stock = {item["grams"]: item["count"] for item in stock_rows}
                step_rows_all = conn.execute(
                    """
                    SELECT side, step_no, grams FROM work_order_steps
                    WHERE work_order_id = ? AND round_no = ?
                    """,
                    (work_order_id, round_no),
                ).fetchall()
                step_rows = [
                    item
                    for item in step_rows_all
                    if _to_decimal(item["grams"]) > 0
                ]
                step_rows.sort(
                    key=lambda item: (
                        item["side"] != "left",
                        item["side"],
                        item["step_no"],
                    )
                )
                targets = [int(_to_decimal(item["grams"])) for item in step_rows]

                plans, failures = plan_round_packs(targets, stock)
                if plans is None:
                    conn.execute("ROLLBACK")
                    return DispenseOutcome(
                        kind="shortage", failures=tuple(failures)
                    )

                # 配齐：扣库存 + 写领料单（同一事务，任一失败整体回滚）。
                now = utcnow()
                requisition_id = uuid.uuid4().hex
                conn.execute(
                    """
                    INSERT INTO requisitions (id, work_order_id, round_no, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (requisition_id, work_order_id, round_no, now),
                )
                for order, (step_row, lines) in enumerate(zip(step_rows, plans)):
                    pack_id = uuid.uuid4().hex
                    total_pieces = sum(line.count for line in lines)
                    conn.execute(
                        """
                        INSERT INTO requisition_packs
                            (id, requisition_id, work_order_id, round_no, side,
                             step_no, target_grams, total_pieces, sort_order)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            pack_id,
                            requisition_id,
                            work_order_id,
                            round_no,
                            step_row["side"],
                            step_row["step_no"],
                            int(_to_decimal(step_row["grams"])),
                            total_pieces,
                            order,
                        ),
                    )
                    conn.executemany(
                        """
                        INSERT INTO requisition_pack_items (pack_id, grams, count)
                        VALUES (?, ?, ?)
                        """,
                        [
                            (pack_id, line.grams, line.count)
                            for line in lines
                        ],
                    )
                for line in self._flatten_deduct(plans):
                    conn.execute(
                        "UPDATE cabinet_stock SET count = count - ? WHERE grams = ?",
                        (line.count, line.grams),
                    )
                conn.execute(
                    "UPDATE work_orders SET updated_at = ? WHERE id = ?",
                    (now, work_order_id),
                )
                requisition = self._load_requisition_conn(
                    conn, work_order_id, round_no
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

        assert requisition is not None
        return DispenseOutcome(kind="dispensed", requisition=requisition)

    @staticmethod
    def _flatten_deduct(
        plans: list[tuple[PackLine, ...]],
    ) -> tuple[PackLine, ...]:
        totals: dict[int, int] = {}
        for lines in plans:
            for line in lines:
                totals[line.grams] = totals.get(line.grams, 0) + line.count
        return tuple(
            PackLine(grams=grams, count=count)
            for grams, count in sorted(totals.items(), reverse=True)
        )


class RestockError(Exception):
    """补货违反料柜约束（规格数或单种库存上限）。"""


def build_plan(
    *,
    start_weight_g: Decimal,
    start_torque_gcm: Decimal,
    weight_min_g: Decimal,
    weight_max_g: Decimal,
    torque_min_gcm: Decimal,
    torque_max_gcm: Decimal,
    left: list[Step],
    right: list[Step],
) -> PlanResult:
    bounds = Bounds(weight_min_g, weight_max_g, torque_min_gcm, torque_max_gcm)
    return plan_rounds(start_weight_g, start_torque_gcm, bounds, left, right)
