"""SQLite 持久化层。

表设计
------
``rolls``  同款余卷（最多 3 卷）：剩余长度、断口花位、单调递增的扣料版本号。
``orders`` 裁单主表：状态 created/confirmed/returned，入参快照与方案 JSON。
``order_rolls`` 单据占用卷的出单快照：出单时的 remaining/break_position/version，
确认时逐卷比对当前 version——只要有一卷出单后被扣过料（version 变大，
哪怕花位绕回原处），整单退回，不扣任何料。

所有写操作走进程内写锁 + ``BEGIN IMMEDIATE`` 事务，保证确认/扣料的原子性。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

_DB_PATH = os.environ.get("WALLPAPER_DB_PATH", os.path.join(os.path.dirname(__file__), "wallpaper.db"))
_write_lock = threading.RLock()


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_db_path() -> str:
    return _DB_PATH


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(_DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def db_cursor(commit: bool = False) -> Iterator[sqlite3.Cursor]:
    conn = _connect()
    try:
        cur = conn.cursor()
        if commit:
            cur.execute("BEGIN IMMEDIATE")
        yield cur
        if commit:
            conn.commit()
    except Exception:
        if commit:
            conn.rollback()
        raise
    finally:
        conn.close()


SCHEMA = """
CREATE TABLE IF NOT EXISTS rolls (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    remaining      INTEGER NOT NULL CHECK (remaining >= 0),
    break_position INTEGER NOT NULL CHECK (break_position >= 0),
    version        INTEGER NOT NULL DEFAULT 0 CHECK (version >= 0),
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    id                  TEXT PRIMARY KEY,
    status              TEXT NOT NULL CHECK (status IN ('created', 'confirmed', 'returned')),
    pattern_repeat      INTEGER NOT NULL,
    offset_cm           INTEGER NOT NULL,
    first_top           INTEGER NOT NULL,
    net_lengths         TEXT NOT NULL,
    plan_json           TEXT NOT NULL,
    total_consumed      INTEGER NOT NULL,
    return_reason       TEXT,
    created_at          TEXT NOT NULL,
    confirmed_at        TEXT
);

CREATE TABLE IF NOT EXISTS order_rolls (
    order_id             TEXT NOT NULL REFERENCES orders(id),
    roll_id              INTEGER NOT NULL REFERENCES rolls(id),
    snapshot_remaining   INTEGER NOT NULL,
    snapshot_break_pos   INTEGER NOT NULL,
    snapshot_version     INTEGER NOT NULL,
    consumed             INTEGER NOT NULL,
    new_break_position   INTEGER NOT NULL,
    PRIMARY KEY (order_id, roll_id)
);
"""

MAX_ROLLS = 3


def init_db(seed: bool = True) -> None:
    """建表，可选写入演示用 3 卷余卷（已存在数据则不重复播种）。"""
    with _write_lock, db_cursor(commit=True) as cur:
        cur.executescript(SCHEMA)
        if seed and cur.execute("SELECT COUNT(*) AS c FROM rolls").fetchone()["c"] == 0:
            now = _utcnow()
            # 演示数据：3 卷同款余卷，花距在接口里随单传入
            for remaining, break_pos in ((600, 0), (450, 20), (300, 40)):
                cur.execute(
                    "INSERT INTO rolls (remaining, break_position, version, created_at, updated_at)"
                    " VALUES (?, ?, 0, ?, ?)",
                    (remaining, break_pos, now, now),
                )


def reset_db() -> None:
    """清空全部数据并重新播种（仅演示/测试用）。"""
    with _write_lock, db_cursor(commit=True) as cur:
        cur.executescript("DROP TABLE IF EXISTS order_rolls; DROP TABLE IF EXISTS orders; DROP TABLE IF EXISTS rolls;")
        cur.executescript(SCHEMA)
        now = _utcnow()
        for remaining, break_pos in ((600, 0), (450, 20), (300, 40)):
            cur.execute(
                "INSERT INTO rolls (remaining, break_position, version, created_at, updated_at)"
                " VALUES (?, ?, 0, ?, ?)",
                (remaining, break_pos, now, now),
            )


# ----------------------------- 余卷 ---------------------------------

def list_rolls() -> list[dict[str, Any]]:
    with db_cursor() as cur:
        rows = cur.execute("SELECT * FROM rolls ORDER BY id").fetchall()
        return [dict(r) for r in rows]


def get_roll(cur: sqlite3.Cursor, roll_id: int) -> sqlite3.Row | None:
    return cur.execute("SELECT * FROM rolls WHERE id = ?", (roll_id,)).fetchone()


def create_roll(remaining: int, break_position: int) -> dict[str, Any]:
    with _write_lock, db_cursor(commit=True) as cur:
        count = cur.execute("SELECT COUNT(*) AS c FROM rolls").fetchone()["c"]
        if count >= MAX_ROLLS:
            raise ValueError(f"同款余卷最多 {MAX_ROLLS} 卷，已达上限")
        now = _utcnow()
        cur.execute(
            "INSERT INTO rolls (remaining, break_position, version, created_at, updated_at)"
            " VALUES (?, ?, 0, ?, ?)",
            (remaining, break_position, now, now),
        )
        return dict(get_roll(cur, cur.lastrowid))  # type: ignore[arg-type]


def adjust_roll(roll_id: int, deduct: int, new_break_position: int) -> dict[str, Any]:
    """模拟出单后的外部扣料：扣减长度、改断口花位，version 必然 +1。

    即使新断口花位绕回与原值相同，version 也会变化——确认接口据此识别。
    """
    with _write_lock, db_cursor(commit=True) as cur:
        row = get_roll(cur, roll_id)
        if row is None:
            raise KeyError(f"卷 {roll_id} 不存在")
        if deduct <= 0:
            raise ValueError("扣料长度必须为正整数")
        if deduct > row["remaining"]:
            raise ValueError("扣料长度超过该卷剩余长度")
        now = _utcnow()
        cur.execute(
            "UPDATE rolls SET remaining = remaining - ?, break_position = ?, "
            "version = version + 1, updated_at = ? WHERE id = ?",
            (deduct, new_break_position, now, roll_id),
        )
        return dict(get_roll(cur, roll_id))  # type: ignore[arg-type]


# ----------------------------- 单据 ---------------------------------

def insert_order(
    order_id: str,
    payload: dict[str, Any],
    plan_dicts: list[dict[str, Any]],
    panel_tops: list[int],
) -> None:
    """出单：只写单据与出单快照，不动余卷库存。"""
    now = _utcnow()
    plan_json = json.dumps(
        {"panel_top_positions": panel_tops, "roll_plans": plan_dicts},
        ensure_ascii=False,
    )
    with _write_lock, db_cursor(commit=True) as cur:
        cur.execute(
            "INSERT INTO orders (id, status, pattern_repeat, offset_cm, first_top,"
            " net_lengths, plan_json, total_consumed, created_at)"
            " VALUES (?, 'created', ?, ?, ?, ?, ?, ?, ?)",
            (
                order_id,
                payload["pattern_repeat"],
                payload["offset_cm"],
                payload["first_top"],
                json.dumps(payload["net_lengths"]),
                plan_json,
                sum(p["total_consumed_cm"] for p in plan_dicts),
                now,
            ),
        )
        for p in plan_dicts:
            roll = get_roll(cur, p["roll_id"])
            if roll is None:  # 理论不可能
                raise KeyError(f"卷 {p['roll_id']} 不存在")
            cur.execute(
                "INSERT INTO order_rolls (order_id, roll_id, snapshot_remaining,"
                " snapshot_break_pos, snapshot_version, consumed, new_break_position)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    order_id,
                    p["roll_id"],
                    roll["remaining"],
                    roll["break_position"],
                    roll["version"],
                    p["total_consumed_cm"],
                    p["break_position_after"],
                ),
            )


def get_order(order_id: str) -> dict[str, Any] | None:
    with db_cursor() as cur:
        row = cur.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if row is None:
            return None
        out = dict(row)
        out["net_lengths"] = json.loads(out["net_lengths"])
        out["plan_json"] = json.loads(out["plan_json"])
        out["rolls"] = [
            dict(r)
            for r in cur.execute(
                "SELECT * FROM order_rolls WHERE order_id = ? ORDER BY roll_id", (order_id,)
            ).fetchall()
        ]
        return out


def list_orders() -> list[dict[str, Any]]:
    with db_cursor() as cur:
        rows = cur.execute(
            "SELECT id, status, total_consumed, created_at, confirmed_at, return_reason"
            " FROM orders ORDER BY created_at DESC, id DESC"
        ).fetchall()
        return [dict(r) for r in rows]


class OrderConflict(Exception):
    """确认时发现出单后有卷被扣料，整单退回。"""


def confirm_order(order_id: str) -> dict[str, Any]:
    """凭单号确认：版本校验通过才一并扣料并更新断口花位，否则整单退回。

    整个过程在一个 ``BEGIN IMMEDIATE`` 事务内：要么全部扣减成功，
    要么标记退回（同样落库）、库存分毫不动。
    """
    with _write_lock:
        conn = _connect()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            order = cur.execute(
                "SELECT * FROM orders WHERE id = ?", (order_id,)
            ).fetchone()
            if order is None:
                conn.rollback()
                raise KeyError(f"单号 {order_id} 不存在")
            if order["status"] != "created":
                conn.rollback()
                raise ValueError(
                    f"单号 {order_id} 当前状态为 {order['status']}，不能重复确认"
                )

            snapshots = cur.execute(
                "SELECT * FROM order_rolls WHERE order_id = ? ORDER BY roll_id",
                (order_id,),
            ).fetchall()

            # 逐卷核对：出单后被扣过料（version 变化）即整单退回
            changed: list[dict[str, Any]] = []
            for snap in snapshots:
                roll = get_roll(cur, snap["roll_id"])
                if roll is None:
                    conn.rollback()
                    raise KeyError(f"卷 {snap['roll_id']} 已不存在")
                if roll["version"] != snap["snapshot_version"]:
                    changed.append(
                        {
                            "roll_id": roll["id"],
                            "snapshot_version": snap["snapshot_version"],
                            "current_version": roll["version"],
                            "snapshot_remaining": snap["snapshot_remaining"],
                            "current_remaining": roll["remaining"],
                            "snapshot_break_position": snap["snapshot_break_pos"],
                            "current_break_position": roll["break_position"],
                        }
                    )

            now = _utcnow()
            if changed:
                cur.execute(
                    "UPDATE orders SET status = 'returned', return_reason = ?,"
                    " confirmed_at = ? WHERE id = ?",
                    (
                        "出单后所用卷存在扣料记录，整单退回，未扣减任何库存",
                        now,
                        order_id,
                    ),
                )
                conn.commit()
                raise OrderConflict(json.dumps(changed, ensure_ascii=False))

            # 版本一致：一并扣料、更新断口花位，并递增 version
            for snap in snapshots:
                roll = get_roll(cur, snap["roll_id"])
                assert roll is not None
                if snap["consumed"] > roll["remaining"]:
                    # 版本没变理论上不会出现，防御性检查
                    cur.execute(
                        "UPDATE orders SET status = 'returned', return_reason = ?,"
                        " confirmed_at = ? WHERE id = ?",
                        ("库存长度异常，整单退回", now, order_id),
                    )
                    conn.commit()
                    raise OrderConflict(f"roll {roll['id']} insufficient")
                cur.execute(
                    "UPDATE rolls SET remaining = remaining - ?, break_position = ?,"
                    " version = version + 1, updated_at = ? WHERE id = ?",
                    (snap["consumed"], snap["new_break_position"], now, snap["roll_id"]),
                )
            cur.execute(
                "UPDATE orders SET status = 'confirmed', confirmed_at = ? WHERE id = ?",
                (now, order_id),
            )
            row = cur.execute(
                "SELECT * FROM orders WHERE id = ?", (order_id,)
            ).fetchone()
            out = dict(row)
            out["net_lengths"] = json.loads(out["net_lengths"])
            out["plan_json"] = json.loads(out["plan_json"])
            out["rolls"] = [dict(r) for r in snapshots]
            conn.commit()
            return out
        except OrderConflict:
            raise
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
