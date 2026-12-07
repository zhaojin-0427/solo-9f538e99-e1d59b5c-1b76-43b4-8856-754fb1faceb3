"""排图求解器。

问题：12 个固定角位（0,30,...,330），至多 24 张照片；每张照片按批次
标定换算出页内角，与角位的圆周角差 <= 20° 才可配对；每张照片、每个角位
至多用一次。已确认且仍合规的配对是“硬锁定”，先摘除，只对剩余照片/角位
求解。

目标（字典序）：
1. 有图角位尽量多（= 二分图最大基数匹配）；
2. 并列时按页面选定的选法：
   - ``stability`` 优先少换图：相对上一版排图，最终落在不同角位的照片数
     最少；再以总角差最小作精细排序；
   - ``angle`` 优先总角差最小；再以换图数最少作精细排序。

实现：把字典序目标编码成整数边权，用逐次最短路的最小费用最大流
（Bellman-Ford 处理残量负边）。图很小（<= 38 个点、<= 288 条候选边、
流量 <= 12），直接实现即可，无需第三方库。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .geometry import (
    SLOT_ANGLES,
    TIE_ANGLE,
    TIE_STABILITY,
    circular_distance,
    photo_angle,
)

# 边权编码用的大权重：保证字典序优先级不被次级目标反超。
# 单条角差 <= 20，总角差 <= 12*20 = 240；换图数 <= 12。
_CHANGE_WEIGHT = 1000   # stability：换 1 个角位的代价 > 任意总角差
_ANGLE_WEIGHT = 100     # angle：总角差 1° 的代价 > 最多 12 次换图


@dataclass(frozen=True)
class PhotoView:
    id: int
    batch_id: int
    batch_name: str
    reading: int
    ref_reading: int
    direction: str
    original_name: str
    stored_name: str
    thumb_name: str | None
    content_type: str
    size: int

    @property
    def angle(self) -> int:
        return photo_angle(self.reading, self.ref_reading, self.direction)


@dataclass
class SolveResult:
    assignment: dict[int, int | None]          # slot_angle -> photo_id（含锁）
    diffs: dict[int, int]                      # slot_angle -> 圆周角差
    locks: dict[int, int]                      # 保留的合规确认 slot -> photo
    invalid_locks: list[dict[str, Any]]        # 已确认但失效的配对
    filled: int
    total_diff: int
    changed_slots: int
    tie_break: str
    # 诊断/调试用
    edge_cost_total: int = 0


@dataclass
class _Edge:
    to: int
    rev: int
    cap: int
    cost: int
    slot: int | None = None
    photo_id: int | None = None
    base_cost: int = 0  # 不含编码权重的原始角差，便于核对


class _MinCostFlow:
    def __init__(self, n: int) -> None:
        self.n = n
        self.graph: list[list[_Edge]] = [[] for _ in range(n)]

    def add_edge(self, u: int, v: int, cap: int, cost: int,
                 slot: int | None = None, photo_id: int | None = None,
                 base_cost: int = 0) -> _Edge:
        forward = _Edge(to=v, rev=len(self.graph[v]), cap=cap, cost=cost,
                        slot=slot, photo_id=photo_id, base_cost=base_cost)
        backward = _Edge(to=u, rev=len(self.graph[u]), cap=0, cost=-cost)
        self.graph[u].append(forward)
        self.graph[v].append(backward)
        return forward

    def min_cost_max_flow(self, source: int, sink: int) -> int:
        """逐次最短增广，返回最大流；边对象上的剩余容量反映最终匹配。"""
        flow = 0
        inf = 10**9
        while True:
            dist = [inf] * self.n
            prev_v = [-1] * self.n
            prev_e = [-1] * self.n
            dist[source] = 0
            # Bellman-Ford（图小，且需要处理残量网络的负边）
            for _ in range(self.n - 1):
                updated = False
                for u in range(self.n):
                    if dist[u] == inf:
                        continue
                    for ei, e in enumerate(self.graph[u]):
                        if e.cap > 0 and dist[e.to] > dist[u] + e.cost:
                            dist[e.to] = dist[u] + e.cost
                            prev_v[e.to] = u
                            prev_e[e.to] = ei
                            updated = True
                if not updated:
                    break
            if dist[sink] == inf:
                break
            # 所有容量均为 1，增广 1 单位
            v = sink
            while v != source:
                u = prev_v[v]
                e = self.graph[u][prev_e[v]]
                e.cap -= 1
                self.graph[v][e.rev].cap += 1
                v = u
            flow += 1
        return flow


def _edge_cost(mode: str, diff: int, changed: bool) -> int:
    if mode == TIE_ANGLE:
        # 主：总角差；次：换图数
        return _ANGLE_WEIGHT * diff + (1 if changed else 0)
    # 默认 stability：主：换图数；次：总角差
    return _CHANGE_WEIGHT * (1 if changed else 0) + diff


def solve_arrangement(
    photos: list[PhotoView],
    current: dict[int, int | None],
    confirmed: dict[int, int],
    tie_break: str = TIE_STABILITY,
    slots: tuple[int, ...] = SLOT_ANGLES,
    tolerance: int = 20,
) -> SolveResult:
    """计算排图。

    :param photos: 全部照片（含标定信息）
    :param current: 上一版排图 ``slot -> photo_id``（用于“少换图”基线）
    :param confirmed: 已确认配对 ``slot -> photo_id``（来自数据库）
    """
    if tie_break not in (TIE_STABILITY, TIE_ANGLE):
        tie_break = TIE_STABILITY

    photo_by_id = {p.id: p for p in photos}

    # ---- 1. 甄别硬锁定：已确认且按最新标定仍合规、照片仍存在 ----
    locks: dict[int, int] = {}
    invalid_locks: list[dict[str, Any]] = []
    for slot in slots:
        pid = confirmed.get(slot)
        if pid is None:
            continue
        photo = photo_by_id.get(pid)
        if photo is None:
            invalid_locks.append({
                "slot": slot, "photo_id": pid, "reason": "photo_missing",
            })
            continue
        diff = circular_distance(photo.angle, slot)
        if diff > tolerance:
            invalid_locks.append({
                "slot": slot, "photo_id": pid, "angle": photo.angle,
                "diff": diff, "reason": "out_of_tolerance",
            })
            continue
        # 同一个照片不能被两个角位确认（数据库 UNIQUE 已保证，这里防御）
        if pid in locks.values():
            invalid_locks.append({
                "slot": slot, "photo_id": pid, "reason": "duplicate_photo",
            })
            continue
        locks[slot] = pid

    lock_photo_ids = set(locks.values())
    lock_slots = set(locks.keys())

    free_photos = [p for p in photos if p.id not in lock_photo_ids]
    free_slots = [s for s in slots if s not in lock_slots]

    # ---- 2. 建流网络 ----
    # 节点编号：source=0；照片 1..P；角位 1+P .. 1+P+S-1；sink 最后
    p_count = len(free_photos)
    s_count = len(free_slots)
    source = 0
    photo_node = {p.id: 1 + i for i, p in enumerate(free_photos)}
    slot_node = {s: 1 + p_count + j for j, s in enumerate(free_slots)}
    sink = 1 + p_count + s_count
    mcf = _MinCostFlow(sink + 1)

    for p in free_photos:
        mcf.add_edge(source, photo_node[p.id], 1, 0)

    candidate_edges: list[tuple[int, int, _Edge]] = []
    for p in free_photos:
        for s in free_slots:
            diff = circular_distance(p.angle, s)
            if diff > tolerance:
                continue
            changed = current.get(s) != p.id
            cost = _edge_cost(tie_break, diff, changed)
            edge = mcf.add_edge(
                photo_node[p.id], slot_node[s], 1, cost,
                slot=s, photo_id=p.id, base_cost=diff,
            )
            candidate_edges.append((p.id, s, edge))

    for s in free_slots:
        mcf.add_edge(slot_node[s], sink, 1, 0)

    # ---- 3. 最大流（= 最多有图角位），费用编码决定并列选法 ----
    mcf.min_cost_max_flow(source, sink)

    # ---- 4. 从最终剩余容量还原匹配 ----
    assignment: dict[int, int | None] = {s: None for s in slots}
    diffs: dict[int, int] = {}

    for s, pid in locks.items():
        assignment[s] = pid
        diffs[s] = circular_distance(photo_by_id[pid].angle, s)

    for pid, s, edge in candidate_edges:
        if edge.cap == 0:  # 正向边 1 容量已被占用
            assignment[s] = pid
            diffs[s] = edge.base_cost

    filled = sum(1 for s in slots if assignment.get(s) is not None)
    total_diff = sum(diffs.values())
    changed_slots = sum(
        1 for s in slots
        if assignment.get(s) is not None and current.get(s) != assignment[s]
    )
    # 注意：相对基线，“原本空着现在填上”的角位也算变化（current.get(s) 为 None），
    # 这符合“少换图/少动排图”的直觉。

    return SolveResult(
        assignment=assignment,
        diffs=diffs,
        locks=locks,
        invalid_locks=invalid_locks,
        filled=filled,
        total_diff=total_diff,
        changed_slots=changed_slots,
        tie_break=tie_break,
    )
