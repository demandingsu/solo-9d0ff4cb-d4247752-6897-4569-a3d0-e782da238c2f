"""红黑分片的纯算法核心（不依赖 FastAPI / SQLite）。

坐标约定（与整稿矩形一致，0 起算、半开区间）：
- 原稿画布宽 width、高 height，格坐标 x∈[0,width)、y∈[0,height)。
- 竖直刀沿“列坐标” cx 下刀，去掉第 cx 列这一格宽的切缝；
  水平刀沿“行坐标” cy 下刀，去掉第 cy 行。
- 片区统一表示为 (x0, y0, x1, y1)，覆盖列 x0..x1-1、行 y0..y1-1。
  竖切 cx 后两片为 (x0,y0,cx,y1) 与 (cx+1,y0,x1,y1)；
  横切 cy 后两片为 (x0,y0,x1,cy) 与 (x0,cy+1,x1,y1)。

合法性：一刀只能切“当前片”，切缝在当前片范围内必须红、黑两版都空白。
同一条候选全局切线因此允许在某个片区合法、在另一个片区非法（局部切缝）。

优化目标：全空片立即丢弃（代价 0，且不受上限约束）；其余成品片宽高都不得
超过单片上限。用矩形区间 DP 求“成品片数最少”，片数相同时再取“下刀数最少”
的确定方案。候选横/竖各不超过 12 条，状态数有界，可精确求最优。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

# 不可行代价
_INF = 10**9


# ---------------------------------------------------------------- 位图 / 前缀和

def cell_on(bitmap: bytes, width: int, x: int, y: int) -> bool:
    """读取行优先 MSB-first 位图中的一格。"""
    idx = y * width + x
    return bool(bitmap[idx >> 3] & (0x80 >> (idx & 7)))


def build_ink_prefix(red: bytes, black: bytes, width: int, height: int):
    """构造红黑任一色有墨格的二维前缀和 pref[y+1][x+1]。"""
    pref = [[0] * (width + 1) for _ in range(height + 1)]
    for y in range(height):
        row_sum = 0
        prev = pref[y]
        cur = pref[y + 1]
        base = y * width
        for x in range(width):
            idx = base + x
            mask = 0x80 >> (idx & 7)
            ink = 1 if ((red[idx >> 3] | black[idx >> 3]) & mask) else 0
            row_sum += ink
            cur[x + 1] = prev[x + 1] + row_sum
    return pref


def rect_ink(pref, x0: int, y0: int, x1: int, y1: int) -> int:
    """矩形内红黑合计有墨格数（0 即全空）。"""
    if x0 >= x1 or y0 >= y1:
        return 0
    return pref[y1][x1] - pref[y0][x1] - pref[y1][x0] + pref[y0][x0]


def count_color_cells(bitmap: bytes, width: int, rect: tuple[int, int, int, int]) -> int:
    x0, y0, x1, y1 = rect
    total = 0
    for y in range(y0, y1):
        base = y * width
        for x in range(x0, x1):
            idx = base + x
            if bitmap[idx >> 3] & (0x80 >> (idx & 7)):
                total += 1
    return total


def first_ink_on_seam(red: bytes, black: bytes, width: int,
                      orientation: str, coord: int,
                      rect: tuple[int, int, int, int]) -> Optional[tuple[int, int, str]]:
    """找出切缝段上第一个有墨格及其色版，用于无解原因说明。"""
    x0, y0, x1, y1 = rect
    if orientation == "vertical":
        cx = coord
        for y in range(y0, y1):
            if cell_on(red, width, cx, y):
                return cx, y, "red"
            if cell_on(black, width, cx, y):
                return cx, y, "black"
    else:
        cy = coord
        for x in range(x0, x1):
            if cell_on(red, width, x, cy):
                return x, cy, "red"
            if cell_on(black, width, x, cy):
                return x, cy, "black"
    return None


# ---------------------------------------------------------------- DP 求解

@dataclass
class _Choice:
    orientation: str       # vertical / horizontal
    coord: int
    a: tuple
    b: tuple


class SplitSolver:
    def __init__(self, red: bytes, black: bytes, width: int, height: int,
                 vertical_cuts: list[int], horizontal_cuts: list[int],
                 max_width: int, max_height: int):
        self.red = red
        self.black = black
        self.w = width
        self.h = height
        # 调用方负责排序去重
        self.vcuts = vertical_cuts
        self.hcuts = horizontal_cuts
        self.mw = max_width
        self.mh = max_height
        self.pref = build_ink_prefix(red, black, width, height)
        self.memo: dict[tuple, tuple[int, int]] = {}
        self.choice: dict[tuple, _Choice] = {}

    # -- 基本判定 --
    def ink(self, r: tuple) -> int:
        return rect_ink(self.pref, *r)

    def seam_blank(self, orientation: str, coord: int, r: tuple) -> bool:
        x0, y0, x1, y1 = r
        if orientation == "vertical":
            return rect_ink(self.pref, coord, y0, coord + 1, y1) == 0
        return rect_ink(self.pref, x0, coord, x1, coord + 1) == 0

    def solve(self, x0: int, y0: int, x1: int, y1: int) -> tuple[int, int]:
        """返回 (最少成品片数, 相应最少下刀数)；不可行返回 (_INF, _INF)。"""
        key = (x0, y0, x1, y1)
        cached = self.memo.get(key)
        if cached is not None:
            return cached

        # 退化片（边缘下刀产生的零宽/零高）或全空片：直接丢弃，0 片 0 刀
        if x0 >= x1 or y0 >= y1 or rect_ink(self.pref, x0, y0, x1, y1) == 0:
            self.memo[key] = (0, 0)
            return self.memo[key]

        rw, rh = x1 - x0, y1 - y0
        # 非空且已符合上限：作为成品，不必再切（再切只会增加片数）
        if rw <= self.mw and rh <= self.mh:
            self.memo[key] = (1, 0)
            return self.memo[key]

        best: Optional[tuple[int, int]] = None
        best_choice: Optional[_Choice] = None

        # 先枚举竖刀、再横刀；同代价保留最先遇到的方案，保证结果确定
        for cx in self.vcuts:
            if cx < x0:
                continue
            if cx >= x1:
                break
            if not self.seam_blank("vertical", cx, key):
                continue
            ka = (x0, y0, cx, y1)
            kb = (cx + 1, y0, x1, y1)
            ca, cb = self.solve(*ka), self.solve(*kb)
            if ca[0] >= _INF or cb[0] >= _INF:
                continue
            cand = (ca[0] + cb[0], 1 + ca[1] + cb[1])
            if best is None or cand < best:
                best = cand
                best_choice = _Choice("vertical", cx, ka, kb)

        for cy in self.hcuts:
            if cy < y0:
                continue
            if cy >= y1:
                break
            if not self.seam_blank("horizontal", cy, key):
                continue
            ka = (x0, y0, x1, cy)
            kb = (x0, cy + 1, x1, y1)
            ca, cb = self.solve(*ka), self.solve(*kb)
            if ca[0] >= _INF or cb[0] >= _INF:
                continue
            cand = (ca[0] + cb[0], 1 + ca[1] + cb[1])
            if best is None or cand < best:
                best = cand
                best_choice = _Choice("horizontal", cy, ka, kb)

        if best is None:
            self.memo[key] = (_INF, _INF)
        else:
            self.memo[key] = best
            self.choice[key] = best_choice
        return self.memo[key]

    # -- 重建下刀顺序与成品片 --
    def reconstruct(self):
        root = (0, 0, self.w, self.h)
        pieces_cost = self.solve(*root)
        if pieces_cost[0] >= _INF:
            return None

        cuts: list[dict] = []
        leaves: list[dict] = []

        def rect_dict(r: tuple) -> dict:
            x0, y0, x1, y1 = r
            return {
                "x": x0, "y": y0,
                "x0": x0, "y0": y0, "x1": x1, "y1": y1,
                "width": x1 - x0, "height": y1 - y0,
                "w": x1 - x0, "h": y1 - y0,
            }

        def walk(key: tuple, node_id: str) -> None:
            ch = self.choice.get(key)
            if ch is None:
                # 基础态：非空才是成品片；全空片不收集（丢弃）
                if self.ink(key) > 0:
                    leaves.append({"node_id": node_id, "rect": key})
                return
            order = len(cuts) + 1
            a_empty = self.ink(ch.a) == 0
            b_empty = self.ink(ch.b) == 0
            cuts.append({
                "order": order,
                "node_id": node_id,
                "orientation": ch.orientation,
                "axis": "x" if ch.orientation == "vertical" else "y",
                "seam": ch.coord,
                "coordinate": ch.coord,
                "piece": rect_dict(key),
                "target_piece": rect_dict(key),
                "child_a": {**rect_dict(ch.a), "node_id": f"{node_id}.0",
                            "empty": a_empty, "discarded": a_empty},
                "child_b": {**rect_dict(ch.b), "node_id": f"{node_id}.1",
                            "empty": b_empty, "discarded": b_empty},
            })
            walk(ch.a, f"{node_id}.0")
            walk(ch.b, f"{node_id}.1")

        walk(root, "R")

        pieces: list[dict] = []
        for i, leaf in enumerate(leaves, start=1):
            r = leaf["rect"]
            x0, y0, x1, y1 = r
            pieces.append({
                "piece_no": i,
                "piece_id": f"P{i:02d}",
                "node_id": leaf["node_id"],
                **rect_dict(r),
                "empty": False,
                "red_cells": count_color_cells(self.red, self.w, r),
                "black_cells": count_color_cells(self.black, self.w, r),
            })
        return {"cuts": cuts, "pieces": pieces,
                "piece_count": len(pieces), "cut_count": len(cuts)}

    # -- 无解诊断 --
    def diagnose(self) -> tuple[str, list[str]]:
        root = (0, 0, self.w, self.h)
        blockers: list[str] = []
        deep = self._find_obstruction(root, blockers, depth=0)
        mw, mh = self.mw, self.mh
        head = (
            f"原稿 {self.w}x{self.h} 在候选切缝下无法把所有非空片缩到 "
            f"宽≤{mw}、高≤{mh}。"
        )
        if deep:
            reason = head + " 根本阻碍：" + deep
        else:
            reason = head + " 即使使用全部合法切缝，仍有子片超出上限。"
        if blockers:
            reason += " 详见 blockers。"
        return reason, blockers[:8]

    def _find_obstruction(self, key: tuple, acc: list[str], depth: int) -> Optional[str]:
        if depth > 64:
            return None
        cost = self.solve(*key)
        if cost[0] < _INF:
            return None
        x0, y0, x1, y1 = key
        rw, rh = x1 - x0, y1 - y0
        over = []
        if rw > self.mw:
            over.append(f"宽 {rw}>{self.mw}")
        if rh > self.mh:
            over.append(f"高 {rh}>{self.mh}")

        intersect_v = [c for c in self.vcuts if x0 <= c < x1]
        intersect_h = [c for c in self.hcuts if y0 <= c < y1]

        # 找“空白合法、但至少一个子片仍不可行”的刀，沿它下钻到最终阻碍片
        blank_bad: list[tuple[str, int, list[tuple]]] = []
        blocked_examples: list[str] = []

        for c in intersect_v:
            if not self.seam_blank("vertical", c, key):
                hit = first_ink_on_seam(self.red, self.black, self.w,
                                        "vertical", c, key)
                if hit:
                    px, py, color = hit
                    cname = "红版" if color == "red" else "黑版"
                    blocked_examples.append(
                        f"竖切缝 x={c} 在 ({px},{py}) 被{cname}图文占据，须该段两色全空白"
                    )
                continue
            ka = (x0, y0, c, y1)
            kb = (c + 1, y0, x1, y1)
            bad_kids = [k for k in (ka, kb) if self.solve(*k)[0] >= _INF]
            if bad_kids:
                blank_bad.append(("vertical", c, bad_kids))

        for c in intersect_h:
            if not self.seam_blank("horizontal", c, key):
                hit = first_ink_on_seam(self.red, self.black, self.w,
                                        "horizontal", c, key)
                if hit:
                    px, py, color = hit
                    cname = "红版" if color == "red" else "黑版"
                    blocked_examples.append(
                        f"横切缝 y={c} 在 ({px},{py}) 被{cname}图文占据，须该段两色全空白"
                    )
                continue
            ka = (x0, y0, x1, c)
            kb = (x0, c + 1, x1, y1)
            bad_kids = [k for k in (ka, kb) if self.solve(*k)[0] >= _INF]
            if bad_kids:
                blank_bad.append(("horizontal", c, bad_kids))

        # 沿第一条可行切缝下钻，给出更具体的深层原因
        if blank_bad:
            ori, c, bad_kids = blank_bad[0]
            deeper = self._find_obstruction(bad_kids[0], acc, depth + 1)
            if deeper:
                return deeper

        # 终止阻碍片：没有能通向可行解的刀
        loc = f"片区 x[{x0},{x1}) y[{y0},{y1})（{rw}x{rh}）"
        msg = f"{loc} 超出上限（{'，'.join(over) or '尺寸不符'}），且找不到可完成分片的下刀。"
        if blocked_examples:
            msg += " 候选缝均不空白，例如：" + "；".join(blocked_examples[:3]) + "。"
            acc.extend(blocked_examples)
        elif not intersect_v and not intersect_h:
            msg += " 没有任何经过该片区的候选竖/横切缝。"
        else:
            msg += ("经过该片区的候选缝虽可下刀，但切出的子片仍超过上限，"
                    "需要更密的候选切缝或放宽单片上限。")
        if msg not in acc:
            acc.append(msg)
        return msg


# ---------------------------------------------------------------- 对外入口

def plan_split(*, red_bitmap: bytes, black_bitmap: bytes,
               width: int, height: int,
               max_width: int, max_height: int,
               vertical_cuts: list[int], horizontal_cuts: list[int]) -> dict:
    """计算最优分片方案。

    返回可 JSON 序列化的 dict：feasible=True 时含 cuts/pieces；
    feasible=False 时含 reason/blockers。
    """
    vcuts = sorted(set(int(c) for c in vertical_cuts))
    hcuts = sorted(set(int(c) for c in horizontal_cuts))

    # 整稿两色都无墨：按“全空片丢弃”，0 成品片，视为规则下的平凡可行
    if rect_ink(build_ink_prefix(red_bitmap, black_bitmap, width, height),
                0, 0, width, height) == 0:
        return {
            "feasible": True,
            "empty_manuscript": True,
            "reason": None,
            "note": "红黑两版在该稿件上均无可印格，整稿作为全空片丢弃，无需分片。",
            "max_width": max_width,
            "max_height": max_height,
            "vertical_candidates": vcuts,
            "horizontal_candidates": hcuts,
            "cuts": [],
            "pieces": [],
            "piece_count": 0,
            "cut_count": 0,
        }

    solver = SplitSolver(red_bitmap, black_bitmap, width, height,
                         vcuts, hcuts, max_width, max_height)
    root_cost = solver.solve(0, 0, width, height)
    if root_cost[0] >= _INF:
        reason, blockers = solver.diagnose()
        return {
            "feasible": False,
            "empty_manuscript": False,
            "reason": reason,
            "message": reason,
            "blockers": blockers,
            "max_width": max_width,
            "max_height": max_height,
            "vertical_candidates": vcuts,
            "horizontal_candidates": hcuts,
            "cuts": [],
            "pieces": [],
            "piece_count": 0,
            "cut_count": 0,
        }

    built = solver.reconstruct()
    return {
        "feasible": True,
        "empty_manuscript": False,
        "reason": None,
        "note": None,
        "max_width": max_width,
        "max_height": max_height,
        "vertical_candidates": vcuts,
        "horizontal_candidates": hcuts,
        **built,
    }


# ---------------------------------------------------------------- 清单文本

def render_manifest(meta: dict, plan: dict) -> str:
    """生成 ZIP 内的中文分片清单（标明版号、下刀顺序、成品坐标）。"""
    lines: list[str] = []
    lines.append("丝印工坊 红黑分片清单")
    lines.append("=" * 64)
    lines.append(f"稿件号: {meta['manuscript_id']}    名称: {meta.get('name', '')}")
    lines.append(f"原稿画布: {meta['width']}x{meta['height']}（坐标 0 起算，"
                 "片区为 [x0,x1) 列 × [y0,y1) 行 的半开区间）")
    lines.append(
        "所用色版（同一时刻已签齐的两张当前色版）: "
        f"红版 v{meta['red_version']}，黑版 v{meta['black_version']}"
    )
    lines.append(f"单片上限: 宽≤{plan['max_width']}，高≤{plan['max_height']}")
    lines.append(
        "候选切缝: 竖(列 x)="
        f"{plan['vertical_candidates']}；横(行 y)={plan['horizontal_candidates']}"
    )
    lines.append(f"成品片数: {plan['piece_count']}；下刀数: {plan['cut_count']}")
    if plan.get("note"):
        lines.append(f"说明: {plan['note']}")
    lines.append("")

    lines.append("一、下刀顺序")
    lines.append("-" * 64)
    if not plan["cuts"]:
        lines.append("（无需下刀）")
    for c in plan["cuts"]:
        p = c["piece"]
        orient = "竖切(沿列)" if c["orientation"] == "vertical" else "横切(沿行)"
        seam_axis = "x" if c["orientation"] == "vertical" else "y"
        lines.append(
            f"第 {c['order']} 刀 [{c['node_id']}] {orient} {seam_axis}={c['seam']}："
            f"切片区 x[{p['x0']},{p['x1']}) y[{p['y0']},{p['y1']}) "
            f"({p['width']}x{p['height']})，去掉该格宽切缝"
        )
        a, b = c["child_a"], c["child_b"]
        ea = "，全空丢弃" if a["empty"] else ""
        eb = "，全空丢弃" if b["empty"] else ""
        lines.append(
            f"      -> A {a['node_id']} x[{a['x0']},{a['x1']}) "
            f"y[{a['y0']},{a['y1']}) ({a['width']}x{a['height']}){ea}"
        )
        lines.append(
            f"      -> B {b['node_id']} x[{b['x0']},{b['x1']}) "
            f"y[{b['y0']},{b['y1']}) ({b['width']}x{b['height']}){eb}"
        )
    lines.append("")

    lines.append("二、成品片原稿坐标（按坐标拼回原位；全空片已丢弃）")
    lines.append("-" * 64)
    if not plan["pieces"]:
        lines.append("（无成品片：两色整稿全空，已按全空片丢弃）")
    for p in plan["pieces"]:
        lines.append(
            f"{p['piece_id']}: 原点(x={p['x']}, y={p['y']})，"
            f"区间 x[{p['x0']},{p['x1']}) y[{p['y0']},{p['y1']})，"
            f"尺寸 {p['width']}x{p['height']}；"
            f"红格 {p['red_cells']}、黑格 {p['black_cells']}；"
            f"文件 {p.get('file_red', '')} + {p.get('file_black', '')}"
        )
    lines.append("")
    lines.append("每片均附红版、黑版 PNG 各一张，尺寸与该片一致；"
                 "PNG 中黑=该色可印格、白=空白格。")
    return "\n".join(lines)
