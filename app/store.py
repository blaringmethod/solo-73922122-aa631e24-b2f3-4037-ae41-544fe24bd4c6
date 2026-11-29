"""SQLite 持久化：工单、每步所属轮次、报到进度。"""

from __future__ import annotations

import os
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .planner import Bounds, PlanResult, Step, plan_rounds


SCHEMA = """
CREATE TABLE IF NOT EXISTS work_orders (
    id              TEXT PRIMARY KEY,
    status          TEXT NOT NULL CHECK (status IN ('in_progress', 'completed')),
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    completed_at    TEXT,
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
"""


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


def _to_decimal(raw: str) -> Decimal:
    try:
        return Decimal(raw)
    except (InvalidOperation, TypeError) as exc:  # pragma: no cover - 数据损坏防御
        raise ValueError(f"数据库中的数值无法解析: {raw!r}") from exc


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
                            id, status, created_at, updated_at, completed_at,
                            start_weight_g, start_torque_gcm, weight_min_g, weight_max_g,
                            torque_min_gcm, torque_max_gcm, total_rounds, current_round
                        ) VALUES (?, 'completed', ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 1)
                        """,
                        (
                            work_order_id, now, now, now,
                            format(start_weight_g, "f"), format(start_torque_gcm, "f"),
                            format(weight_min_g, "f"), format(weight_max_g, "f"),
                            format(torque_min_gcm, "f"), format(torque_max_gcm, "f"),
                        ),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO work_orders (
                            id, status, created_at, updated_at, completed_at,
                            start_weight_g, start_torque_gcm, weight_min_g, weight_max_g,
                            torque_min_gcm, torque_max_gcm, total_rounds, current_round
                        ) VALUES (?, 'in_progress', ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, 1)
                        """,
                        (
                            work_order_id, now, now,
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
