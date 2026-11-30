"""对花裁料规划核心（纯函数，不碰数据库）。

业务规则
========
* 花距 ``pattern_repeat``：壁纸花纹重复周期，整厘米。
* 花位用 0~R-1 的余数表示：沿卷的顺裁方向每前进 1 cm，花位 +1（模 R）。
* 第 i 幅（i 从 0 起）顶端花位::

      top[0] = first_top
      top[i] = (top[i-1] + offset) % R      (i >= 1)

  其中 offset 是相邻两幅的错花量。
* 一卷从断口（当前花位 = break_position，剩余长度 = remaining）顺裁。
  若下一幅要的顶端花位是 t，则剪掉的料头::

      head = (t - break_position) % R        # 0..R-1，保证对花
  再裁下该幅净长 net，裁完后断口花位变为 t，继续顺裁下一幅。
* 每幅耗料 = head + net；一卷耗料 = 各幅耗料之和；总耗长 = 各卷耗料之和。
  对花剪掉的料头计入耗料。
* 一卷裁若干幅的顺序按“裁切顺序”排列；对固定的幅序，逐幅贪心取最小料头
  即为该序下的最优解（多加整花距只会更费料且不改变花位状态）。

求解
====
幅数 n <= 7、卷数 r <= 3。DFS 中每幅新面板可插入任意一卷的任意位置，
覆盖全部“卷分配 + 卷内裁切顺序”组合，叶子数 ∏(3k+3)（r=3, n=7 时
含剪枝前 181440 个插入节点）；每次插入后对该卷重算可行性并剪枝，
最大算例实测约 0.4s。选总耗长最小的方案；并列时再按用卷数、
按卷号排列的幅序取确定性次序。
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Roll:
    """一卷同款余卷。"""

    roll_id: int
    remaining: int          # 剩余长度（整厘米）
    break_position: int     # 断口花位，0..R-1
    version: int = 0        # 扣料版本号，仅 API 层使用


@dataclass(frozen=True)
class CutStep:
    """一次裁切动作。"""

    panel_index: int        # 第几幅，从 1 开始（师傅视角）
    top_position: int       # 该幅顶端花位 0..R-1
    head_trim: int          # 本次剪掉的料头（整厘米）
    net_length: int        # 该幅净长
    consumed: int           # 本次耗料 = head_trim + net_length


@dataclass(frozen=True)
class RollPlan:
    """一卷上的裁单。"""

    roll_id: int
    cuts: list[CutStep]
    total_consumed: int     # 本卷总耗料（含料头）
    remaining_after: int    # 裁完后剩余长度
    break_position_after: int  # 裁完后新断口花位 0..R-1
    total_head_trim: int


@dataclass(frozen=True)
class Plan:
    """完整裁单。"""

    panel_top_positions: list[int]
    roll_plans: list[RollPlan]
    total_consumed: int
    total_head_trim: int
    total_net: int


def panel_top_positions(pattern_repeat: int, first_top: int, offset: int, n: int) -> list[int]:
    """计算从左到右各幅的顶端花位。"""
    tops: list[int] = []
    pos = first_top % pattern_repeat
    for _ in range(n):
        tops.append(pos)
        pos = (pos + offset) % pattern_repeat
    return tops


def find_best_plan(
    rolls: list[Roll],
    net_lengths: list[int],
    pattern_repeat: int,
    first_top: int,
    offset: int,
) -> Plan | None:
    """求总耗长最少的裁单；配不齐返回 ``None``。

    :param rolls: 可用余卷（至多 3 卷，调用方保证）
    :param net_lengths: 从左到右各幅净长（至多 7 幅，整厘米）
    :param pattern_repeat: 花距 R（整厘米）
    :param first_top: 首幅顶端花位
    :param offset: 相邻两幅错花量
    """
    if not rolls or not net_lengths:
        return None

    n = len(net_lengths)
    r = len(rolls)
    tops = panel_top_positions(pattern_repeat, first_top, offset, n)

    # sequences[ri]：该卷当前的幅号序列（1 起）；每幅新面板可插入任意卷的任意位置，
    # 从而枚举全部“卷分配 + 卷内裁切顺序”。
    sequences: list[list[int]] = [[] for _ in range(r)]
    initial_pos = [roll.break_position % pattern_repeat for roll in rolls]
    initial_remaining = [roll.remaining for roll in rolls]

    def evaluate(seq: list[int], roll_idx: int) -> tuple[int, int, int] | None:
        """按给定幅序在指定卷上完整模拟，返回 (耗料, 料头合计, 裁后花位)；料不够 None。"""
        pos = initial_pos[roll_idx]
        consumed = 0
        head_total = 0
        for panel_no in seq:
            top = tops[panel_no - 1]
            head = (top - pos) % pattern_repeat
            step = head + net_lengths[panel_no - 1]
            consumed += step
            if consumed > initial_remaining[roll_idx]:
                return None
            head_total += head
            pos = top
        return consumed, head_total, pos

    best: tuple[int, int, tuple, list[list[int]]] | None = None

    def seq_key() -> tuple:
        key: list[tuple[int, tuple[int, ...]]] = []
        for ri, seq in enumerate(sequences):
            if seq:
                key.append((rolls[ri].roll_id, tuple(seq)))
        used = sum(1 for seq in sequences if seq)
        return (used, tuple(key))

    def dfs(panel: int) -> None:
        nonlocal best
        if panel == n:
            total_consumed = 0
            total_head = 0
            for ri, seq in enumerate(sequences):
                if not seq:
                    continue
                result = evaluate(seq, ri)
                assert result is not None  # 插入时已保证可行
                total_consumed += result[0]
                total_head += result[1]
            cand = (total_consumed, total_head, seq_key(), [list(s) for s in sequences])
            if best is None or cand[:3] < best[:3]:
                best = cand
            return

        panel_no = panel + 1
        for ri in range(r):
            seq = sequences[ri]
            for pos_idx in range(len(seq) + 1):
                seq.insert(pos_idx, panel_no)
                if evaluate(seq, ri) is not None:
                    dfs(panel + 1)
                seq.pop(pos_idx)

    dfs(0)

    if best is None:
        return None

    total_consumed, total_head, _, final_sequences = best
    roll_plans: list[RollPlan] = []
    for ri, seq in enumerate(final_sequences):
        if not seq:
            continue
        result = evaluate(seq, ri)
        assert result is not None
        roll_consumed, roll_head, end_pos = result
        cuts: list[CutStep] = []
        pos = initial_pos[ri]
        for panel_no in seq:
            top = tops[panel_no - 1]
            net = net_lengths[panel_no - 1]
            head = (top - pos) % pattern_repeat
            cuts.append(
                CutStep(
                    panel_index=panel_no,
                    top_position=top,
                    head_trim=head,
                    net_length=net,
                    consumed=head + net,
                )
            )
            pos = top
        roll_plans.append(
            RollPlan(
                roll_id=rolls[ri].roll_id,
                cuts=cuts,
                total_consumed=roll_consumed,
                remaining_after=initial_remaining[ri] - roll_consumed,
                break_position_after=end_pos,
                total_head_trim=roll_head,
            )
        )

    return Plan(
        panel_top_positions=tops,
        roll_plans=roll_plans,
        total_consumed=total_consumed,
        total_head_trim=total_head,
        total_net=sum(net_lengths),
    )
