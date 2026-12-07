"""环拍排图的角度几何与批次标定映射。

约定（页面上也会向摄影师写明）：

* 页内角位角 ``alpha`` 以“展品正对镜头”为 0°，沿**从上方俯视的顺时针方向**
  递增，取值 [0, 360)。
* 固定角位为 ``0, 30, 60, ..., 330``，共 12 个，每 30° 一张。
* 批次标定：``ref_reading`` 是展品正对镜头那一刻度盘上的整度读数；
  ``direction`` 表示“度盘读数增大时，转盘相对俯视的转向”：
    - ``cw``：读数增大 => 俯视顺时针，页内角 ``alpha = (reading - ref) mod 360``
    - ``ccw``：读数增大 => 俯视逆时针，页内角 ``alpha = (ref - reading) mod 360``
* 角差一律取圆周最短距离，且要求 <= ``TOLERANCE_DEG``（20°）。
"""

from __future__ import annotations

from typing import Iterable

SLOT_STEP_DEG = 30
SLOT_ANGLES: tuple[int, ...] = tuple(range(0, 360, SLOT_STEP_DEG))  # 12 个
TOLERANCE_DEG = 20
MAX_PHOTOS = 24

DIRECTION_CW = "cw"
DIRECTION_CCW = "ccw"
DIRECTIONS: tuple[str, ...] = (DIRECTION_CW, DIRECTION_CCW)
DIRECTION_LABELS: dict[str, str] = {
    DIRECTION_CW: "顺时针（俯视）",
    DIRECTION_CCW: "逆时针（俯视）",
}

# 并列选法
TIE_STABILITY = "stability"  # 优先少换图（相对上一版排图）
TIE_ANGLE = "angle"          # 优先总角差最小
TIE_BREAKS: tuple[str, ...] = (TIE_STABILITY, TIE_ANGLE)
TIE_BREAK_LABELS: dict[str, str] = {
    TIE_STABILITY: "优先少换图",
    TIE_ANGLE: "优先减小总角差",
}


def normalize_deg(value: int) -> int:
    """把任意整数度归一化到 [0, 360)。"""
    return int(value) % 360


def circular_distance(a: int, b: int) -> int:
    """两个 [0,360) 角度之间的圆周最短角差（整数度）。"""
    diff = abs((int(a) - int(b)) % 360)
    return min(diff, 360 - diff)


def photo_angle(reading: int, ref_reading: int, direction: str) -> int:
    """按批次标定把度盘读数换算成页内canonical角位角。"""
    delta = normalize_deg(int(reading) - int(ref_reading))
    if direction == DIRECTION_CW:
        return delta
    if direction == DIRECTION_CCW:
        return normalize_deg(-delta)
    raise ValueError(f"未知转向: {direction!r}")


def within_tolerance(angle: int, slot: int, tolerance: int = TOLERANCE_DEG) -> bool:
    return circular_distance(angle, slot) <= tolerance


def eligible_slots(angle: int, tolerance: int = TOLERANCE_DEG,
                   slots: Iterable[int] = SLOT_ANGLES) -> list[int]:
    return [s for s in slots if within_tolerance(angle, s, tolerance)]


def parse_degree_int(value: object, field: str = "读数") -> int:
    """解析“整度读数”：只接受整数写法（含负号），拒绝 12.5 / abc 等。"""
    if isinstance(value, bool):
        raise ValueError(f"{field}必须是整数度")
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if not text:
        raise ValueError(f"{field}不能为空")
    # 严格整数语法：可选符号 + 数字；不接受 12.0、1e2
    if not all(ch.isdigit() for ch in text.lstrip("+-")) or text in ("+", "-"):
        raise ValueError(f"{field}必须是整数度（收到：{text!r}）")
    return int(text)
