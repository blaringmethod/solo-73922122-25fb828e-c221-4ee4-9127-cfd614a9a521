"""对花规划算法单测：手算对照 + 枚举正确性 + 边界。"""
from app.planner import CutStep, Plan, Roll, RollPlan, find_best_plan, panel_top_positions


def test_panel_top_positions_basic():
    # R=50, 首幅 10, 错花 15：10,25,40,5,20...
    assert panel_top_positions(50, 10, 15, 5) == [10, 25, 40, 5, 20]


def test_panel_top_positions_wrap_to_same_spot():
    # 错花量是花距整数倍 -> 每幅花位相同（绕回原处）
    assert panel_top_positions(50, 7, 50, 4) == [7, 7, 7, 7]


def test_single_roll_head_trim_counts_as_consumption():
    # R=50，断口花位 0；首幅花位 30，净长 100 -> 料头 30，耗料 130
    plan = find_best_plan(
        rolls=[Roll(1, remaining=200, break_position=0)],
        net_lengths=[100],
        pattern_repeat=50,
        first_top=30,
        offset=0,
    )
    assert isinstance(plan, Plan)
    rp = plan.roll_plans[0]
    assert rp.cuts[0].head_trim == 30
    assert rp.total_consumed == 130
    assert rp.remaining_after == 70
    assert rp.break_position_after == 30
    assert plan.total_head_trim == 30


def test_sequential_cuts_on_one_roll():
    # R=50，断口 0；两幅花位 30、45，净长各 100
    # 第一幅：头 30 + 100；第二幅：头 (45-30)%50=15 + 100 -> 总 245
    plan = find_best_plan(
        rolls=[Roll(1, remaining=300, break_position=0)],
        net_lengths=[100, 100],
        pattern_repeat=50,
        first_top=30,
        offset=15,
    )
    rp = plan.roll_plans[0]
    assert [c.head_trim for c in rp.cuts] == [30, 15]
    assert rp.total_consumed == 245
    assert rp.remaining_after == 55
    assert rp.break_position_after == 45


def test_chooses_roll_with_smaller_head_for_min_consumption():
    # R=50，要花位 30 的一幅（净长 100）
    # 卷1 断口 0 -> 头 30；卷2 断口 25 -> 头 5。应选卷2，总耗 105
    plan = find_best_plan(
        rolls=[
            Roll(1, remaining=500, break_position=0),
            Roll(2, remaining=500, break_position=25),
        ],
        net_lengths=[100],
        pattern_repeat=50,
        first_top=30,
        offset=0,
    )
    assert len(plan.roll_plans) == 1
    assert plan.roll_plans[0].roll_id == 2
    assert plan.roll_plans[0].total_consumed == 105


def test_split_across_rolls_when_one_roll_insufficient():
    # R=50，断口都为 0，两幅花位 0（错花 50 绕回），净长 300、300
    # 卷1 余 400 装不下两幅（需 600），分两卷各 300，料头都是 0
    plan = find_best_plan(
        rolls=[Roll(1, 400, 0), Roll(2, 400, 0)],
        net_lengths=[300, 300],
        pattern_repeat=50,
        first_top=0,
        offset=50,
    )
    assert len(plan.roll_plans) == 2
    assert plan.total_consumed == 600
    assert plan.total_head_trim == 0
    assert {rp.roll_id for rp in plan.roll_plans} == {1, 2}


def test_no_feasible_plan_when_too_long():
    # 总净长 800，全部卷只有 500，且零料头也不够 -> 无解
    plan = find_best_plan(
        rolls=[Roll(1, 300, 0), Roll(2, 200, 0)],
        net_lengths=[400, 400],
        pattern_repeat=50,
        first_top=0,
        offset=0,
    )
    assert plan is None


def test_no_feasible_when_head_trim_bloats_consumption():
    # 单幅净长 96，卷余 100；花位需求使料头 =10 -> 需 106 > 100 -> 无解
    plan = find_best_plan(
        rolls=[Roll(1, 100, 0)],
        net_lengths=[96],
        pattern_repeat=50,
        first_top=10,
        offset=0,
    )
    assert plan is None
    # 同条件卷余 106 即可
    plan2 = find_best_plan(
        rolls=[Roll(1, 106, 0)],
        net_lengths=[96],
        pattern_repeat=50,
        first_top=10,
        offset=0,
    )
    assert plan2 is not None and plan2.total_consumed == 106


def test_ordering_inside_roll_affects_head_trim():
    # R=50，断口 0，单卷装两幅：花位 40 和 10，净长各 100
    # 顺序 [40,10]：头 40，再头 (10-40)%50=20 -> 头合计 60
    # 顺序 [10,40]：头 10，再头 30            -> 头合计 40（更优）
    # 幅1 花位 40、幅2 花位 10（offset=20：40->10）
    plan = find_best_plan(
        rolls=[Roll(1, 1000, 0)],
        net_lengths=[100, 100],
        pattern_repeat=50,
        first_top=40,
        offset=20,
    )
    rp = plan.roll_plans[0]
    assert [c.panel_index for c in rp.cuts] == [2, 1]
    assert [c.head_trim for c in rp.cuts] == [10, 30]
    assert rp.total_head_trim == 40
    assert rp.total_consumed == 240


def test_break_position_normalized_via_modulo():
    # 断口花位给 60，R=50，等价于 10；要花位 30 -> 头 20
    plan = find_best_plan(
        rolls=[Roll(1, 200, break_position=60)],
        net_lengths=[100],
        pattern_repeat=50,
        first_top=30,
        offset=0,
    )
    assert plan.roll_plans[0].cuts[0].head_trim == 20


def test_seven_panels_three_rolls_enumeration_performance():
    # 最大规模 7 幅 3 卷，保证快速返回且自洽
    rolls = [Roll(1, 2000, 0), Roll(2, 2000, 17), Roll(3, 2000, 33)]
    nets = [120, 130, 100, 140, 110, 150, 125]
    plan = find_best_plan(rolls, nets, pattern_repeat=64, first_top=5, offset=23)
    assert plan is not None
    # 每幅恰好被裁一次
    seen = sorted(c.panel_index for rp in plan.roll_plans for c in rp.cuts)
    assert seen == list(range(1, 8))
    assert plan.total_consumed == plan.total_net + plan.total_head_trim
    for rp in plan.roll_plans:
        assert rp.total_consumed <= next(r.remaining for r in rolls if r.roll_id == rp.roll_id)
        assert isinstance(rp.cuts[0], CutStep)


def test_deterministic_tie_break():
    # 两卷完全同构，方案并列时结果稳定
    rolls = [Roll(1, 500, 0), Roll(2, 500, 0)]
    p1 = find_best_plan(rolls, [100, 100], 50, 0, 0)
    p2 = find_best_plan(rolls, [100, 100], 50, 0, 0)
    assert [rp.roll_id for rp in p1.roll_plans] == [rp.roll_id for rp in p2.roll_plans]
