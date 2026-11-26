import pytest
from types import SimpleNamespace

from berthwise.dwell_estimator.signoff import (
    reconcile, learning_rows, KEPT, CORRECTED, EXCLUDED, PENDING,
)
from berthwise.dwell_estimator.replay import (
    replay_cutoff, replay_history, replay_assignment_requests, replay_berth_plan,
)
from berthwise.tide_slices.contracts import Opening


def closure(i, **changes):
    row = dict(
        call=f"C{i:02d}",
        line="东线" if i % 2 else "西线",
        arrived=10 * i,
        closed=10 * i + 30,
        boxes=200 + 10 * i,
        reefer=0.1 + 0.01 * (i % 5),
        draft=8.0 + 0.2 * (i % 4),
        cranes=2 + i % 2,
        yard=0.4 + 0.02 * (i % 6),
        duration=60 + 5 * i,
        late=bool(i % 3),
    )
    row.update(changes)
    return row


def note(call, *, sequence=1, signed=True, received=0, moored=0, started=None,
         ended=None, departed=None, cranes=2, lifted=300, berth="B1", seal=None):
    started = moored + 5 if started is None else started
    ended = started + 40 if ended is None else ended
    departed = ended + 5 if departed is None else departed
    return dict(
        call=call, berth=berth, sequence=sequence, moored=moored, started=started,
        ended=ended, departed=departed, cranes=cranes, signed=signed,
        lifted=lifted, seal=seal or f"{call}-S{sequence}", received=received,
    )


def history(n=12):
    return [closure(i) for i in range(n)]


def test_unsigned_note_keeps_original_closure_values():
    # 未签签报不构成有效更正，原结案值保留，但标记在途争议且不入样为"更正"。
    rows = history()
    notes = [note("C01", signed=False, received=60, lifted=999, cranes=4,
                  moored=12, started=16, ended=90, departed=96)]
    ledger = reconcile(rows, notes, 250)
    view = next(item for item in ledger.rows if item.call.call == "C01")
    assert view.state == PENDING
    assert view.call.boxes == 210 and view.call.cranes == 3 and view.call.duration == 65
    assert not view.usable
    assert learning_rows(ledger) and all(row.call != "C01" for row in ledger.rows
                                         if row.state == CORRECTED)


def test_same_edition_conflict_excludes_whole_call():
    # 同版互斥签报：整航次剔除，不得任取其一。
    rows = history()
    notes = [
        note("C02", received=70, lifted=300, seal="C02-A", moored=20, ended=80, departed=85),
        note("C02", received=71, lifted=360, seal="C02-B", moored=20, ended=80, departed=85),
    ]
    ledger = reconcile(rows, notes, 250)
    assert all(row.call.call != "C02" for row in ledger.rows)
    fault = next(item for item in ledger.exclusions if item["call"] == "C02")
    assert fault["state"] == EXCLUDED and fault["basis"] == "同版签报冲突"
    assert all(sample.call != "C02" for sample in learning_rows(ledger))


def test_clean_old_closure_without_note_still_enters_sample():
    rows = history()
    ledger = reconcile(rows, [], 250)
    states = {row.call.call: row.state for row in ledger.rows}
    assert set(states.values()) == {KEPT}
    assert len(learning_rows(ledger)) == len(rows)


def test_correction_uses_one_edition_for_all_three_fields():
    # 箱量、岸桥数、实靠至离泊时长必须同版原子更正。
    rows = history()
    notes = [
        note("C03", sequence=1, received=80, lifted=210, cranes=2,
             moored=30, started=34, ended=90, departed=96, seal="C03-V1"),
        note("C03", sequence=2, received=120, lifted=255, cranes=3,
             moored=30, started=34, ended=100, departed=110, seal="C03-V2"),
    ]
    ledger = reconcile(rows, notes, 250)
    view = next(item for item in ledger.rows if item.call.call == "C03")
    assert view.state == CORRECTED and view.sequence == 2
    assert view.call.boxes == 255 and view.call.cranes == 3
    assert view.call.duration == 110 - 30  # 实靠至离泊，同版取值
    # 较早截面只能看到第 1 版。
    early = reconcile(rows, notes, 100)
    early_view = next(item for item in early.rows if item.call.call == "C03")
    assert early_view.sequence == 1 and early_view.call.boxes == 210
    assert early_view.call.duration == 96 - 30


def test_late_note_cannot_rewrite_prediction_made_before_receipt():
    rows = history()
    rows.append(dict(closure(50), call="C50", closed=280, duration=120))
    target = "C11"  # closed = 140
    late = note(target, received=200, lifted=260, cranes=3,
                moored=112, started=116, ended=200, departed=210, seal="C11-LATE")
    early_snapshot = replay_cutoff(rows, [late], 120, 300)
    # 收到前的信息集里签报不可见：预测与无签报基线完全一致。
    baseline = replay_cutoff(rows, [], 120, 300)
    assert early_snapshot.predictions == baseline.predictions
    frozen = next(item for item in early_snapshot.predictions if item.call == target)
    assert frozen.basis == KEPT
    # 签报到达后重新回放：C11 的更正值进入训练窗，改变了 C50 的当班预测；
    # 但旧截面（收到前）的冻结预测保持不变。
    later = replay_cutoff(rows, [late], 250, 400)
    later_baseline = replay_cutoff(rows, [], 250, 400)
    assert later.training_size == later_baseline.training_size
    assert later.predictions != later_baseline.predictions
    ledger_view = next(row for row in later.ledger_evidence if row["call"] == target)
    assert ledger_view["state"] == CORRECTED and ledger_view["boxes"] == 260
    assert early_snapshot.predictions == baseline.predictions


def test_replay_training_set_is_point_in_time_consistent():
    rows = history()
    # C40 在 cutoff=250 之后才结案，250 截面不得进入训练，只能作为观察窗 holdout。
    rows.append(closure(40, call="C40", closed=260, duration=90))
    notes = [note("C05", received=90, lifted=280, moored=50, ended=120, departed=126)]
    snap = replay_cutoff(rows, notes, 250, 400)
    assert snap.training_size == 12  # 仅 12 条历史，C40 被拦在窗外
    assert all(item.cutoff == 250 for item in snap.predictions)
    assert {item.call for item in snap.predictions} == {"C40"}


def test_replay_history_is_order_independent_and_validates_window():
    rows = history()
    windows = ((120, 260), (260, 400))
    forward = replay_history(rows, [], windows)
    # 学习器内部按航次键冻结参考序列，回放预测亦按键排序，打乱台账顺序不改变结果。
    backward = replay_history(sorted(rows, key=lambda row: row["call"], reverse=True), [], windows)
    assert forward == backward
    with pytest.raises(ValueError, match="回放观察时段"):
        replay_cutoff(rows, [], 300, 300)


def test_reassignment_uses_frozen_shift_prediction_high_only():
    import math
    rows = history()
    rows.append(dict(closure(40), call="H01", line="东线", arrived=200, closed=260,
                     boxes=240, duration=80))
    snap = replay_cutoff(rows, [], 150, 400)
    ship = SimpleNamespace(call="H01", eta=300, perishable=10, boxes=240, line="东线")
    opening = Opening("B1", 200, 900, 0.8, 3)
    requests = replay_assignment_requests(snap, [ship], {"H01": (opening,)})
    assert len(requests) == 1
    frozen = next(item for item in snap.predictions if item.call == "H01")
    assert requests[0].expected == math.ceil(frozen.high)
    bookings, _ = replay_berth_plan(snap, [ship], {"H01": (opening,)}, 1)
    booked = next(item for item in bookings if item.call == "H01")
    assert booked.berth == "B1"
    # 排靠计划按 15 分钟粒度向上取整，但取整输入必须是当班预测上界。
    assert booked.sail - booked.moor == 15 * ((math.ceil(frozen.high) + 14) // 15)


def test_late_note_does_not_move_historical_reassignment_high():
    import math
    rows = history()
    rows.append(dict(closure(40), call="H01", line="东线", arrived=200, closed=260,
                     boxes=240, duration=80))
    # 针对某训练航次的晚到签报，收到时点晚于回放截面。
    late = note("C08", received=500, lifted=999, cranes=4,
                moored=80, started=84, ended=220, departed=226, seal="C08-LATE")
    frozen_snap = replay_cutoff(rows, [late], 150, 400)
    clean_snap = replay_cutoff(rows, [], 150, 400)
    ship = SimpleNamespace(call="H01", eta=300, perishable=10, boxes=240, line="东线")
    opening = Opening("B1", 200, 900, 0.8, 3)
    late_plan, late_requests = replay_berth_plan(frozen_snap, [ship], {"H01": (opening,)}, 1)
    clean_plan, clean_requests = replay_berth_plan(clean_snap, [ship], {"H01": (opening,)}, 1)
    # 晚到签报对历史重算完全不可见：请求与泊位计划逐字段一致。
    assert late_requests == clean_requests
    assert late_plan == clean_plan
    high = next(item for item in frozen_snap.predictions if item.call == "H01").high
    assert clean_requests[0].expected == math.ceil(high)


def test_pipeline_learns_on_reconciled_not_raw_closures():
    from berthwise.pipeline import run
    result = run()
    stage = result["stages"][2]
    replay_rows = [row for row in stage["records"] if "training_size" in row]
    assert len(replay_rows) == 2
    assert all(row["excluded"] >= 1 for row in replay_rows)
    ledger_states = {row.get("call"): row.get("state") for row in stage["records"]
                     if row.get("state")}
    assert ledger_states["BAY-207"] == EXCLUDED
    assert ledger_states["BAY-210"] == CORRECTED
    assert ledger_states["BAY-206"] == PENDING
