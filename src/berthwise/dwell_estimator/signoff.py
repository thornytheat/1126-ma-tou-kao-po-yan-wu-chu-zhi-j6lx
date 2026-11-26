"""结案台账与装卸签报的逐时点对账。

规则（业务口径）：

* 每个时点只能看见「收到时间」不晚于该时点的签报，晚到签报不得改写其收到前的预测。
* 没有签报、也没有争议的旧结案值照常入样。
* 同一航次同一版次出现互斥签报时，整航次从训练样本剔除，不得任取其一。
* 只有已签署（signed）的签报才能更正结案；未签签报仅表示在途争议，原结案值保留。
* 箱量、岸桥数、实靠至离泊时长三项更正必须来自同一版有效签报，不允许跨版拼凑。
"""

from collections import defaultdict
from dataclasses import dataclass, replace

from ..turnaround_review.handover_log import MooringNote
from .contracts import CompletedCall

# 对账处置状态。
KEPT = "沿用结案"
CORRECTED = "签报更正"
EXCLUDED = "剔除入样"
PENDING = "签报未签"


@dataclass(frozen=True, slots=True)
class ReconciledCall:
    """一次时点对账后的训练样本视图。"""

    call: CompletedCall
    state: str
    basis: str
    received_at: int | None
    sequence: int | None

    @property
    def usable(self) -> bool:
        return self.state in (KEPT, CORRECTED)


@dataclass(frozen=True, slots=True)
class ReconciliationLedger:
    cutoff: int
    rows: tuple[ReconciledCall, ...]
    exclusions: tuple[dict, ...]

    def evidence(self) -> tuple[dict, ...]:
        output = []
        for row in self.rows:
            output.append({
                "call": row.call.call,
                "line": row.call.line,
                "state": row.state,
                "basis": row.basis,
                "sequence": row.sequence,
                "received_at": row.received_at,
                "closed": row.call.closed,
                "boxes": row.call.boxes,
                "cranes": row.call.cranes,
                "duration": row.call.duration,
            })
        output.extend(self.exclusions)
        return tuple(output)


def parse_notes(raw) -> tuple[MooringNote, ...]:
    return tuple(MooringNote(**record) for record in raw)


def visible_notes(notes, cutoff: int) -> dict[str, list[MooringNote]]:
    """按航次归集 cutoff 时点已收到的签报。"""
    grouped: dict[str, list[MooringNote]] = defaultdict(list)
    for note in notes:
        if note.received_at <= cutoff:
            grouped[note.call].append(note)
    return grouped


def apply_correction(closed: CompletedCall, note: MooringNote) -> CompletedCall:
    """用同一版签报原子更正箱量、岸桥数与实靠至离泊时长。"""
    duration = note.departed - note.moored
    if duration <= 0:
        raise ValueError("签报实靠至离泊时长无效")
    return replace(closed, boxes=note.lifted, cranes=note.cranes, duration=duration)


def reconcile(closures, notes, cutoff: int) -> ReconciliationLedger:
    if type(cutoff) is not int or cutoff < 0:
        raise ValueError("对账时点无效")
    parsed_notes = parse_notes(notes)
    inbox = visible_notes(parsed_notes, cutoff)
    rows: list[ReconciledCall] = []
    exclusions: list[dict] = []
    seen_calls: set[str] = set()
    for record in closures:
        closed = CompletedCall.parse(record)
        if closed.call in seen_calls:
            raise ValueError("结案台账存在重复航次")
        seen_calls.add(closed.call)
        parts = inbox.get(closed.call, [])
        if not parts:
            # 无签报且无争议：旧结案仍可入样。
            rows.append(ReconciledCall(closed, KEPT, "无签报沿用结案", None, None))
            continue
        edition = max(note.sequence for note in parts)
        latest = [note for note in parts if note.sequence == edition]
        seals = {note.seal for note in latest}
        if len(seals) > 1:
            # 同版互斥：整航次剔除，不得顺序覆盖。
            exclusions.append({
                "call": closed.call,
                "line": closed.line,
                "state": EXCLUDED,
                "basis": "同版签报冲突",
                "sequence": edition,
                "received_at": max(note.received_at for note in latest),
                "closed": closed.closed,
                "boxes": None,
                "cranes": None,
                "duration": None,
            })
            continue
        note = latest[0]
        if not note.signed:
            # 未签签报不能更正：原结案值保留，但标记为在途争议。
            rows.append(ReconciledCall(closed, PENDING, f"第{edition}版签报未签",
                                       note.received_at, edition))
            continue
        corrected = apply_correction(closed, note)
        rows.append(ReconciledCall(corrected, CORRECTED, f"第{edition}版签报更正",
                                   note.received_at, edition))
    # 签报指向台账中不存在的航次，单独列示，不进入样本。
    known = seen_calls
    for call, parts in sorted(inbox.items()):
        if call in known:
            continue
        edition = max(note.sequence for note in parts)
        exclusions.append({
            "call": call,
            "line": None,
            "state": EXCLUDED,
            "basis": "签报无对应结案",
            "sequence": edition,
            "received_at": max(note.received_at for note in parts),
            "closed": None,
            "boxes": None,
            "cranes": None,
            "duration": None,
        })
    return ReconciliationLedger(cutoff, tuple(sorted(rows, key=lambda item: item.call.call)),
                                tuple(sorted(exclusions, key=lambda item: (item["call"] or ""))))


def learning_rows(ledger: ReconciliationLedger) -> tuple[CompletedCall, ...]:
    """严格按实际结案时点纳入：仅 cutoff 前结案且对账可用的航次。"""
    return tuple(
        row.call for row in ledger.rows
        if row.usable and row.call.closed < ledger.cutoff
    )
