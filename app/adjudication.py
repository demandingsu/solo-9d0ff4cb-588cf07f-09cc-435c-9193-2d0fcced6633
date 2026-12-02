"""领班查询的核心：把全部已生效记录按
``(实际时刻 occurred_us, 登记顺序 reg_seq)`` 排序后回放，得到当前
“哪些展厅还得再巡”的结论。

为什么每次查询都全量回放而不是维护增量状态？
------------------------------------------------
补登会插入一条**实际时刻在过去**、但登记序号很大的门记录。增量状态无法
正确处理“历史中插入一个事件”，而全量回放天然实现需求中的两条重判规则：

* 补登成功后，用补齐的门记录 + 此前收到的**全部**查空记录重新判定；
* 补登失败 / 补登单仍 pending 时，``door_events`` 没有新增行，
  回放结果与原门记录完全一致。

判定规则（与任务描述逐条对应）
--------------------------------
1. 初始：每个厅 ``needs_patrol=True``（待查），每扇门状态为 closed。
2. 查空记录在其逻辑位置上生效，当且仅当该厅所有关联门此刻均为关闭
   （同刻按登记顺序：reg_seq 小的先回放）。生效则该厅本轮查空通过，
   ``needs_patrol=False``。
3. 每条 open 门记录回放后，取该门在“门-厅拓扑图”中所属的连通区域
   （门表记录了每扇门连着哪两个厅，边就是门）。若区域内存在任一仍需
   巡查的厅，则整个连通区域全部标记为需要重巡（粘性标记）。
4. close 门记录只更新门状态，绝不撤销已经产生的复查标记。
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from .timeutil import iso_from_us, now_iso


def recompute(conn) -> dict[str, Any]:
    """基于当前 SQLite 连接中的全部已提交记录计算领班快照。

    该函数只读，不写库；HTTP 查询与补登后的重判都调用它。
    """
    halls = [dict(r) for r in conn.execute("SELECT * FROM halls ORDER BY id")]
    doors = [dict(r) for r in conn.execute("SELECT * FROM doors ORDER BY id")]
    door_events = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM door_events ORDER BY occurred_us, reg_seq, id"
        )
    ]
    check_records = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM check_records ORDER BY occurred_us, reg_seq, id"
        )
    ]
    pending_backfills = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM backfills WHERE status = 'pending' ORDER BY id"
        )
    ]

    hall_by_id: dict[int, dict] = {h["id"]: h for h in halls}
    door_by_id: dict[int, dict] = {d["id"]: d for d in doors}
    doors_by_hall: dict[int, list[dict]] = defaultdict(list)
    for d in doors:
        doors_by_hall[d["hall_a_id"]].append(d)
        doors_by_hall[d["hall_b_id"]].append(d)

    # ---- 门-厅拓扑的静态连通分量（“门连着哪两个厅”构成的图）----
    adjacency: dict[int, set[int]] = defaultdict(set)
    for d in doors:
        adjacency[d["hall_a_id"]].add(d["hall_b_id"])
        adjacency[d["hall_b_id"]].add(d["hall_a_id"])

    component_of: dict[int, set[int]] = {}
    for h in halls:
        start = h["id"]
        if start in component_of:
            continue
        component: set[int] = set()
        stack = [start]
        while stack:
            cur = stack.pop()
            if cur in component:
                continue
            component.add(cur)
            stack.extend(adjacency[cur] - component)
        for hid in component:
            component_of[hid] = component

    # ---- 回放状态 ----
    needs: dict[int, bool] = {h["id"]: True for h in halls}
    ever_cleared: dict[int, bool] = {h["id"]: False for h in halls}
    hall_reasons: dict[int, list[str]] = defaultdict(list)
    for h in halls:
        hall_reasons[h["id"]].append("初始状态：各厅待查，所有门均关闭。")

    door_is_open: dict[int, bool] = {d["id"]: False for d in doors}

    # check_id -> (effective, reason)
    check_verdict: dict[int, tuple[bool, str | None]] = {}
    triggers: list[dict[str, Any]] = []

    # 统一时间线：(实际时刻 us, 全局登记序, 类型, 记录)
    timeline: list[tuple[int, int, str, dict]] = []
    for e in door_events:
        timeline.append((e["occurred_us"], e["reg_seq"], "door", e))
    for c in check_records:
        timeline.append((c["occurred_us"], c["reg_seq"], "check", c))
    timeline.sort(key=lambda item: (item[0], item[1]))

    for occurred_us, _reg_seq, kind, rec in timeline:
        if kind == "door":
            door = door_by_id[rec["door_id"]]
            door_ts = iso_from_us(occurred_us)
            if rec["action"] == "open":
                door_is_open[door["id"]] = True
                component = component_of.get(door["hall_a_id"], {door["hall_a_id"]})
                pending_in_comp = sorted(
                    (hid for hid in component if needs[hid]),
                    key=lambda hid: hall_by_id[hid]["id"],
                )
                comp_codes = [hall_by_id[hid]["code"] for hid in sorted(component)]
                pending_codes = [hall_by_id[hid]["code"] for hid in pending_in_comp]
                trigger = {
                    "door_event_id": rec["id"],
                    "door_code": door["code"],
                    "door_name": door.get("name"),
                    "occurred_at": door_ts,
                    "component_codes": comp_codes,
                    "pending_codes_at_trigger": pending_codes,
                    "flagged_codes": comp_codes if pending_in_comp else [],
                    "fired": bool(pending_in_comp),
                }
                triggers.append(trigger)
                if pending_in_comp:
                    # 规则：区域内还有待查厅 -> 整个连通区域重巡（粘性）。
                    for hid in component:
                        needs[hid] = True
                        hall_reasons[hid].append(
                            f"开门记录 #{rec['id']}（门 {door['code']}，实际时刻 "
                            f"{door_ts}）触发复查：该门所属连通区域 {comp_codes} "
                            f"中仍有待查厅 {pending_codes}，整区标记重巡；"
                            f"之后关门也不撤销。"
                        )
            else:  # close：只改门状态，不清除任何复查标记
                door_is_open[door["id"]] = False
        else:
            hall = hall_by_id[rec["hall_id"]]
            check_ts = iso_from_us(occurred_us)
            open_incident = [
                d for d in doors_by_hall[hall["id"]] if door_is_open[d["id"]]
            ]
            if not open_incident:
                check_verdict[rec["id"]] = (True, None)
                needs[hall["id"]] = False
                ever_cleared[hall["id"]] = True
                hall_reasons[hall["id"]].append(
                    f"查空记录 #{rec['id']}（巡查员 {rec.get('inspector') or '未署名'}，"
                    f"实际时刻 {check_ts}）生效：该厅关联门当时全部关闭，查空通过。"
                )
            else:
                open_codes = [d["code"] for d in open_incident]
                reason = (
                    f"查空时刻该厅仍有门处于开启状态：{', '.join(open_codes)}；"
                    f"按“只有厅门全关时查空才生效”，本条查空不生效。"
                )
                check_verdict[rec["id"]] = (False, reason)

    # ---- 组装展厅视图 ----
    hall_views: list[dict[str, Any]] = []
    for h in halls:
        hid = h["id"]
        if not needs[hid]:
            state, state_label = "clear", "查空已生效，当前无需再巡"
        elif ever_cleared[hid]:
            state, state_label = "awaiting_recheck", "曾查空生效，后被开门事件触发复查"
        else:
            state, state_label = "pending", "初始待查（尚无生效查空）"

        effective_checks = [
            c
            for c in check_records
            if c["hall_id"] == hid and check_verdict.get(c["id"], (False,))[0]
        ]
        last_effective = (
            max(effective_checks, key=lambda c: (c["occurred_us"], c["reg_seq"]))
            if effective_checks
            else None
        )
        hall_views.append(
            {
                "id": hid,
                "code": h["code"],
                "name": h["name"],
                "needs_patrol": needs[hid],
                "state": state,
                "state_label": state_label,
                "reasons": hall_reasons[hid],
                "last_effective_check_id": (
                    last_effective["id"] if last_effective else None
                ),
                "last_effective_check_at": (
                    iso_from_us(last_effective["occurred_us"])
                    if last_effective
                    else None
                ),
                "open_doors_now": [
                    {
                        "id": d["id"],
                        "code": d["code"],
                        "name": d.get("name"),
                    }
                    for d in doors_by_hall[hid]
                    if door_is_open[d["id"]]
                ],
            }
        )

    check_views = [
        {
            "id": c["id"],
            "reg_seq": c["reg_seq"],
            "hall_id": c["hall_id"],
            "hall_code": hall_by_id[c["hall_id"]]["code"],
            "inspector": c.get("inspector"),
            "note": c.get("note"),
            "occurred_at": c["occurred_at"],
            "effective": check_verdict.get(c["id"], (False, "未判定"))[0],
            "reason": check_verdict.get(c["id"], (False, None))[1],
        }
        for c in check_records
    ]

    door_event_views = [
        {
            "id": e["id"],
            "reg_seq": e["reg_seq"],
            "door_id": e["door_id"],
            "door_code": door_by_id[e["door_id"]]["code"],
            "action": e["action"],
            "occurred_at": e["occurred_at"],
            "source": e["source"],
            "backfill_id": e.get("backfill_id"),
            "actor": e.get("actor"),
            "note": e.get("note"),
        }
        for e in door_events
    ]

    door_state_views = [
        {
            "door_id": d["id"],
            "door_code": d["code"],
            "door_name": d.get("name"),
            "hall_a_code": hall_by_id[d["hall_a_id"]]["code"],
            "hall_b_code": hall_by_id[d["hall_b_id"]]["code"],
            "state": "open" if door_is_open[d["id"]] else "closed",
        }
        for d in doors
    ]

    pending_views = [
        {
            "id": b["id"],
            "door_id": b["door_id"],
            "door_code": door_by_id[b["door_id"]]["code"],
            "action": b["action"],
            "occurred_at": b["occurred_at"],
            "status": b["status"],
            "actor": b.get("actor"),
            "note": b.get("note"),
        }
        for b in pending_backfills
    ]

    needs_codes = [h["code"] for h in hall_views if h["needs_patrol"]]

    return {
        "generated_at": now_iso(),
        "ordering_rule": (
            "按记录的实际时刻 occurred_at 升序回放；同一实际时刻按全局登记顺序 "
            "reg_seq 升序（先登记的先判定）。"
        ),
        "adjudication_basis": (
            "领班查询先依据已生效的门记录（door_events）判定；pending 补登单"
            "尚未写入门记录，不影响当前结论。补登 apply 成功后会把历史门记录"
            "插入 door_events，本次快照即按补齐后的门记录与全部查空记录重判。"
        ),
        "halls": hall_views,
        "needs_patrol_codes": needs_codes,
        "needs_patrol_count": len(needs_codes),
        "door_states_now": door_state_views,
        "door_events": door_event_views,
        "checks": check_views,
        "triggers": triggers,
        "pending_backfills": pending_views,
        "counts": {
            "halls": len(halls),
            "doors": len(doors),
            "door_events": len(door_events),
            "check_records": len(check_records),
            "pending_backfills": len(pending_views),
        },
    }
