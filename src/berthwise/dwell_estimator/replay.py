"""滞港估计的逐时点回放（占泊预测回看）。

每个回放截面独立重建当时可见的信息集：

* 结案与签报按 cutoff 重新对账，晚于 cutoff 收到的签报不可见；
* 近邻模型只拟合 cutoff 前实际结案、且对账后允许入样的航次；
* 对随后观察窗内结案的航次冻结当时的预测，后续再收到的签报不能改写这些预测；
* 若同时重算靠泊，作业时长只能采用当班冻结预测的上界，不读取任何后续信息。
"""

from dataclasses import dataclass
from math import ceil

from .neighbors import learn, predict_dwell
from .signoff import reconcile, learning_rows
from ..berth_assignment.contracts import AssignmentRequest
from ..berth_assignment.planner import book


@dataclass(frozen=True, slots=True)
class ReplayPrediction:
    cutoff: int
    call: str
    line: str
    expected: float
    high: float
    support: int
    manual: bool
    neighbors: tuple[str, ...]
    observed_duration: int
    covered: bool
    slip: float
    basis: str


@dataclass(frozen=True, slots=True)
class ReplaySnapshot:
    cutoff: int
    horizon: int
    training_size: int
    corrected: int
    excluded: int
    pending: int
    predictions: tuple[ReplayPrediction, ...]
    ledger_evidence: tuple[dict, ...]


def _holdout(ledger, horizon: int):
    return tuple(
        row for row in ledger.rows
        if row.usable and ledger.cutoff <= row.call.closed < horizon
    )


def replay_cutoff(closures, notes, cutoff: int, horizon: int, k: int = 7,
                  distance_limit: float = 8.0) -> ReplaySnapshot:
    if not 0 < cutoff < horizon:
        raise ValueError("回放观察时段无效")
    ledger = reconcile(closures, notes, cutoff)
    training = tuple(row.as_record() for row in learning_rows(ledger))
    if not training:
        raise ValueError("回放训练窗无可用结案航次")
    model = learn(training, cutoff, count=k, distance_limit=distance_limit)
    predictions = []
    for sample in sorted(_holdout(ledger, horizon), key=lambda item: (item.call.closed, item.call.call)):
        row = sample.call
        guess = predict_dwell(model, row.line, row.boxes, row.reefer, row.draft,
                              row.cranes, row.yard)
        predictions.append(ReplayPrediction(
            cutoff=cutoff,
            call=row.call,
            line=row.line,
            expected=guess.expected,
            high=guess.high,
            support=guess.support,
            manual=guess.manual,
            neighbors=guess.neighbors,
            observed_duration=row.duration,
            covered=row.duration <= guess.high,
            slip=max(0.0, row.duration - guess.high),
            basis=sample.state,
        ))
    corrected = sum(row.state == "签报更正" for row in ledger.rows)
    pending = sum(row.state == "签报未签" for row in ledger.rows)
    return ReplaySnapshot(
        cutoff=cutoff,
        horizon=horizon,
        training_size=len(model.references),
        corrected=corrected,
        excluded=len(ledger.exclusions),
        pending=pending,
        predictions=tuple(predictions),
        ledger_evidence=ledger.evidence(),
    )


def replay_history(closures, notes, windows, k=7) -> tuple[ReplaySnapshot, ...]:
    """按多个历史截面回放；窗口由调用方给出 (cutoff, horizon) 序列。"""
    snapshots = []
    for cutoff, horizon in windows:
        snapshots.append(replay_cutoff(closures, notes, cutoff, horizon, k=k))
    return tuple(snapshots)


def replay_assignment_requests(snapshot: ReplaySnapshot, fleet, tide_windows) -> tuple[AssignmentRequest, ...]:
    """用当班冻结预测的上界构造靠泊请求，供重算靠泊使用。

    fleet 中的船与回放预测按航次键对齐；找不到当班预测的船不构造请求。
    """
    frozen = {item.call: item for item in snapshot.predictions}
    requests = []
    for ship in fleet:
        guess = frozen.get(ship.call)
        if guess is None:
            continue
        breakdown = tide_windows.get(ship.call, ())
        crane_count = max((item.cranes for item in breakdown), default=2)
        requests.append(AssignmentRequest(
            ship.call,
            ship.eta,
            ceil(guess.high),
            ship.perishable,
            False,
            guess.manual,
            tuple(breakdown),
            crane_count,
            90 if ship.perishable > 25 else 150,
        ))
    return tuple(requests)


def replay_berth_plan(snapshot: ReplaySnapshot, fleet, tide_windows, capacity: int):
    """重算靠泊：时长严格取当班预测上界，禁止使用晚到签报或重训结果。"""
    requests = replay_assignment_requests(snapshot, fleet, tide_windows)
    return book(requests, capacity), requests
