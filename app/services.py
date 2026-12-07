"""业务服务层：把数据库、几何、求解器和文件存储串起来。

所有写操作在单个 ``BEGIN IMMEDIATE`` 事务内完成，成功后版本号 +1。
“旧页确认”的核对逻辑集中在 :func:`confirm_pair`：版本令牌 + 最新标定
合规性 + 当前排图配对 + 已确认配对冲突，任一不过即抛异常并回滚，
当前排图原样保留。
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from flask import current_app

from .geometry import (
    DIRECTION_LABELS,
    DIRECTIONS,
    MAX_PHOTOS,
    SLOT_ANGLES,
    TIE_BREAK_LABELS,
    TIE_BREAKS,
    TOLERANCE_DEG,
    circular_distance,
    parse_degree_int,
    photo_angle,
)
from .imaging import delete_photo_files, save_photo
from .solver import PhotoView, SolveResult, solve_arrangement


# ---------------------------------------------------------------- 异常

class ServiceError(Exception):
    code = "error"
    status = 400

    def __init__(self, message: str, *, details: Any = None):
        super().__init__(message)
        self.message = message
        self.details = details


class ValidationError(ServiceError):
    code = "validation"
    status = 400


class NotFoundError(ServiceError):
    code = "not_found"
    status = 404


class StaleStateError(ServiceError):
    """旧页面提交：版本落后或配对已不是当前排图；当前排图保持不变。"""
    code = "stale"
    status = 409

    def __init__(self, current_version: int, message: str = "页面状态已过期"):
        super().__init__(message)
        self.current_version = current_version


class PairNotCompliantError(ServiceError):
    code = "pair_not_compliant"
    status = 422


class ConflictError(ServiceError):
    code = "conflict"
    status = 409


# ---------------------------------------------------------------- 事务

@contextmanager
def write_tx(conn: sqlite3.Connection) -> Iterator[None]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def _bump_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT value FROM meta WHERE key='state_version'").fetchone()
    version = int(row["value"]) + 1 if row else 1
    conn.execute(
        "INSERT INTO meta(key, value) VALUES('state_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(version),),
    )
    return version


def get_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT value FROM meta WHERE key='state_version'").fetchone()
    return int(row["value"]) if row else 1


def get_tie_break(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT value FROM meta WHERE key='tie_break'").fetchone()
    mode = row["value"] if row else TIE_BREAKS[0]
    return mode if mode in TIE_BREAKS else TIE_BREAKS[0]


def _parse_degree(value: Any, field: str = "读数") -> int:
    """geometry 的整数解析失败时转成业务校验异常（HTTP 400）。"""
    try:
        return parse_degree_int(value, field)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc


# ---------------------------------------------------------------- 读取/快照

def _photo_view(row: sqlite3.Row) -> PhotoView:
    return PhotoView(
        id=row["id"],
        batch_id=row["batch_id"],
        batch_name=row["batch_name"],
        reading=row["reading"],
        ref_reading=row["ref_reading"],
        direction=row["direction"],
        original_name=row["original_name"],
        stored_name=row["stored_name"],
        thumb_name=row["thumb_name"],
        content_type=row["content_type"] or "",
        size=row["size"] or 0,
    )


def _fetch_photo_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT p.*, b.name AS batch_name,
               b.ref_reading AS ref_reading, b.direction AS direction
        FROM photos p
        JOIN batches b ON b.id = p.batch_id
        ORDER BY p.id
        """
    ).fetchall()


def photo_public(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    get = row.__getitem__ if isinstance(row, sqlite3.Row) else lambda k: row[k]
    angle = photo_angle(get("reading"), get("ref_reading"), get("direction"))
    thumb = get("thumb_name")
    stored = get("stored_name")
    return {
        "id": get("id"),
        "batch_id": get("batch_id"),
        "batch_name": get("batch_name"),
        "reading": get("reading"),
        "angle": angle,
        "original_name": get("original_name"),
        "content_type": get("content_type") or "",
        "size": get("size") or 0,
        "url": f"/media/uploads/{stored}",
        "thumb_url": f"/media/thumbs/{thumb}" if thumb else f"/media/uploads/{stored}",
    }


def build_snapshot(conn: sqlite3.Connection) -> dict[str, Any]:
    version = get_version(conn)
    tie_break = get_tie_break(conn)
    photo_rows = _fetch_photo_rows(conn)
    photos = [photo_public(r) for r in photo_rows]
    photo_by_id = {p["id"]: p for p in photos}

    batch_rows = conn.execute(
        """
        SELECT b.*, COUNT(p.id) AS photo_count
        FROM batches b LEFT JOIN photos p ON p.batch_id = b.id
        GROUP BY b.id ORDER BY b.id
        """
    ).fetchall()
    batches = [
        {
            "id": r["id"],
            "name": r["name"],
            "ref_reading": r["ref_reading"],
            "direction": r["direction"],
            "direction_label": DIRECTION_LABELS[r["direction"]],
            "photo_count": r["photo_count"],
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }
        for r in batch_rows
    ]

    placement_rows = {
        r["slot_angle"]: r
        for r in conn.execute("SELECT * FROM placements").fetchall()
    }

    slots_out: list[dict[str, Any]] = []
    used_slot_by_photo: dict[int, int] = {}
    for angle in SLOT_ANGLES:
        pr = placement_rows.get(angle)
        pid = pr["photo_id"] if pr is not None else None
        photo = photo_by_id.get(pid) if pid is not None else None
        if photo is not None:
            used_slot_by_photo[photo["id"]] = angle
        diff = circular_distance(photo["angle"], angle) if photo else None
        confirmed = bool(pr is not None and pr["confirmed"] == 1 and photo is not None)
        slots_out.append({
            "angle": angle,
            "photo": photo,
            "diff": diff,
            "confirmed": confirmed,
            "confirmed_at": pr["confirmed_at"] if pr is not None else None,
        })

    missing: list[dict[str, Any]] = []
    for slot in slots_out:
        if slot["photo"] is not None:
            continue
        nearest = None
        best = None
        for p in photos:
            d = circular_distance(p["angle"], slot["angle"])
            if best is None or d < best:
                best = d
                nearest = p
        hint = None
        if nearest is not None and best is not None:
            hint = {
                "photo_id": nearest["id"],
                "original_name": nearest["original_name"],
                "angle": nearest["angle"],
                "diff": best,
                "used_slot": used_slot_by_photo.get(nearest["id"]),
            }
        missing.append({"angle": slot["angle"], "nearest": hint})

    filled = sum(1 for s in slots_out if s["photo"] is not None)
    confirmed_count = sum(1 for s in slots_out if s["confirmed"])
    total_diff = sum(s["diff"] or 0 for s in slots_out)

    return {
        "version": version,
        "tie_break": tie_break,
        "tie_break_labels": dict(TIE_BREAK_LABELS),
        "limits": {
            "max_photos": MAX_PHOTOS,
            "slot_step_deg": 30,
            "slot_angles": list(SLOT_ANGLES),
            "tolerance_deg": TOLERANCE_DEG,
            "slot_count": len(SLOT_ANGLES),
        },
        "batches": batches,
        "photos": photos,
        "slots": slots_out,
        "missing": missing,
        "stats": {
            "photo_count": len(photos),
            "batch_count": len(batches),
            "filled": filled,
            "empty": len(SLOT_ANGLES) - filled,
            "missing_count": len(missing),
            "confirmed_count": confirmed_count,
            "total_diff": total_diff,
            "remaining_photo_capacity": MAX_PHOTOS - len(photos),
        },
    }


# ---------------------------------------------------------------- 重排落库

def _rearrange(conn: sqlite3.Connection) -> SolveResult:
    """按当前库内状态求解并把结果写回 placements；调用方须已在事务中。"""
    mode = get_tie_break(conn)
    photo_rows = _fetch_photo_rows(conn)
    photos = [_photo_view(r) for r in photo_rows]

    placement_rows = conn.execute("SELECT * FROM placements").fetchall()
    current: dict[int, int | None] = {a: None for a in SLOT_ANGLES}
    confirmed: dict[int, int] = {}
    for r in placement_rows:
        angle = r["slot_angle"]
        current[angle] = r["photo_id"]
        if r["confirmed"] == 1 and r["photo_id"] is not None:
            confirmed[angle] = r["photo_id"]

    result = solve_arrangement(
        photos=photos,
        current=current,
        confirmed=confirmed,
        tie_break=mode,
        slots=SLOT_ANGLES,
        tolerance=TOLERANCE_DEG,
    )

    # 解除失效确认（标定/读数变更后不再合规，或照片已不存在）
    for bad in result.invalid_locks:
        conn.execute(
            "UPDATE placements SET confirmed=0, confirmed_at=NULL, "
            "updated_at=datetime('now','localtime') WHERE slot_angle=?",
            (bad["slot"],),
        )

    # 先把全部配对置空再写新结果：重排会让照片在角位之间移动，而
    # placements.photo_id 有 UNIQUE 约束且 SQLite 按语句即时检查，
    # 逐行更新会在“新位置已写、旧位置未清”的中间态撞唯一约束。
    # （SQLite 唯一索引中多个 NULL 互不冲突。）
    conn.execute("UPDATE placements SET photo_id=NULL")
    for angle in SLOT_ANGLES:
        pid = result.assignment.get(angle)
        conn.execute(
            "UPDATE placements SET photo_id=?, "
            "updated_at=datetime('now','localtime') WHERE slot_angle=?",
            (pid, angle),
        )

    _bump_version(conn)
    return result


def rearrange_now(conn: sqlite3.Connection) -> SolveResult:
    with write_tx(conn):
        return _rearrange(conn)


# ---------------------------------------------------------------- 批次

def _validate_direction(direction: str) -> str:
    direction = (direction or "").strip()
    if direction not in DIRECTIONS:
        raise ValidationError("转向必须是 cw（读数增大时顺时针）或 ccw（逆时针）")
    return direction


def _validate_batch_name(name: str, conn: sqlite3.Connection,
                         exclude_id: int | None = None) -> str:
    name = (name or "").strip()
    if not name:
        raise ValidationError("批次名称不能为空")
    if len(name) > 60:
        raise ValidationError("批次名称最长 60 个字符")
    sql = "SELECT id FROM batches WHERE name=?"
    params: list[Any] = [name]
    if exclude_id is not None:
        sql += " AND id<>?"
        params.append(exclude_id)
    if conn.execute(sql, params).fetchone():
        raise ValidationError(f"已存在同名批次：{name}")
    return name


def create_batch(conn: sqlite3.Connection, name: str, ref_reading: Any,
                 direction: str) -> dict[str, Any]:
    ref = _parse_degree(ref_reading, "正对读数")
    direction = _validate_direction(direction)
    with write_tx(conn):
        name = _validate_batch_name(name, conn)
        cur = conn.execute(
            "INSERT INTO batches(name, ref_reading, direction) VALUES(?,?,?)",
            (name, ref, direction),
        )
        batch_id = cur.lastrowid
        _bump_version(conn)
    return {"batch_id": batch_id}


def update_batch_calibration(
    conn: sqlite3.Connection, batch_id: int, name: Any,
    ref_reading: Any, direction: str,
) -> tuple[SolveResult, list[dict[str, Any]]]:
    ref = _parse_degree(ref_reading, "正对读数")
    direction = _validate_direction(direction)
    with write_tx(conn):
        batch = conn.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
        if batch is None:
            raise NotFoundError(f"批次 #{batch_id} 不存在")
        new_name = batch["name"]
        if name is not None and str(name).strip():
            new_name = _validate_batch_name(str(name), conn, exclude_id=batch_id)
        conn.execute(
            "UPDATE batches SET name=?, ref_reading=?, direction=?, "
            "updated_at=datetime('now','localtime') WHERE id=?",
            (new_name, ref, direction, batch_id),
        )
        result = _rearrange(conn)
        invalidated = result.invalid_locks
    return result, invalidated


# ---------------------------------------------------------------- 照片上传

def add_photos(
    conn: sqlite3.Connection,
    items: list[dict[str, Any]],
    *,
    batch_id: Any = None,
    new_batch_name: Any = None,
    new_ref_reading: Any = None,
    new_direction: Any = None,
) -> tuple[SolveResult, int]:
    """items: [{"filename": str, "data": bytes, "reading": str|int}, ...]

    批次二选一：已存在的 ``batch_id``，或提供新批次标定三要素。
    """
    if not items:
        raise ValidationError("没有收到照片文件")
    if len(items) > MAX_PHOTOS:
        raise ValidationError(f"一次最多上传 {MAX_PHOTOS} 张照片")

    # 先在事务外/内做全部参数与文件校验，避免半成品
    parsed: list[tuple[str, int, bytes]] = []
    for i, item in enumerate(items):
        reading = _parse_degree(item.get("reading"), f"第 {i + 1} 张照片读数")
        data = item.get("data") or b""
        if not isinstance(data, (bytes, bytearray)) or not data:
            raise ValidationError(f"第 {i + 1} 张照片文件为空")
        parsed.append((str(item.get("filename") or f"photo_{i+1}"), reading, bytes(data)))

    with write_tx(conn):
        count_row = conn.execute("SELECT COUNT(*) AS c FROM photos").fetchone()
        existing = int(count_row["c"])
        if existing + len(parsed) > MAX_PHOTOS:
            raise ValidationError(
                f"照片总数将达到 {existing + len(parsed)} 张，超过上限 {MAX_PHOTOS}；"
                f"当前已有 {existing} 张，请先删除部分照片"
            )

        if batch_id not in (None, "", "null"):
            try:
                bid = int(batch_id)
            except (TypeError, ValueError):
                raise ValidationError("batch_id 无效")
            batch = conn.execute("SELECT id FROM batches WHERE id=?", (bid,)).fetchone()
            if batch is None:
                raise NotFoundError(f"批次 #{bid} 不存在")
            target_batch_id = bid
        else:
            if not (new_batch_name and str(new_batch_name).strip()):
                raise ValidationError("请选择已有批次，或填写新批次名称")
            ref = _parse_degree(new_ref_reading, "新批次正对读数")
            direction = _validate_direction(new_direction or "")
            name = _validate_batch_name(str(new_batch_name), conn)
            cur = conn.execute(
                "INSERT INTO batches(name, ref_reading, direction) VALUES(?,?,?)",
                (name, ref, direction),
            )
            target_batch_id = int(cur.lastrowid)

        # 落盘（校验魔数/大小/缩略图）；失败则回滚事务并清理已写文件
        saved: list[dict[str, Any]] = []
        written: list[str] = []
        try:
            for filename, reading, data in parsed:
                info = save_photo(data, filename)
                written.append(info["stored_name"])
                saved.append((reading, info))
        except ServiceError:
            for name in written:
                _unlink_upload(name)
            raise
        except ValueError as exc:
            for name in written:
                _unlink_upload(name)
            raise ValidationError(str(exc)) from exc

        for reading, info in saved:
            conn.execute(
                "INSERT INTO photos(batch_id, reading, stored_name, original_name, "
                "content_type, size, thumb_name) VALUES(?,?,?,?,?,?,?)",
                (target_batch_id, reading, info["stored_name"],
                 info["original_name"], info["content_type"], info["size"],
                 info["thumb_name"]),
            )

        result = _rearrange(conn)
        added = len(saved)
    return result, added


def _unlink_upload(stored_name: str) -> None:
    try:
        upload_dir = Path(current_app.config["DATA_DIR"]) / "uploads"
        p = upload_dir / stored_name
        if p.exists():
            p.unlink()
    except Exception:
        pass


def update_photo_reading(conn: sqlite3.Connection, photo_id: int,
                         reading: Any) -> tuple[SolveResult, list[dict[str, Any]]]:
    value = _parse_degree(reading, "度盘读数")
    with write_tx(conn):
        photo = conn.execute("SELECT id FROM photos WHERE id=?", (photo_id,)).fetchone()
        if photo is None:
            raise NotFoundError(f"照片 #{photo_id} 不存在")
        conn.execute("UPDATE photos SET reading=? WHERE id=?", (value, photo_id))
        result = _rearrange(conn)
        return result, result.invalid_locks


def delete_photo(conn: sqlite3.Connection, photo_id: int) -> None:
    with write_tx(conn):
        row = conn.execute("SELECT stored_name, thumb_name FROM photos WHERE id=?",
                           (photo_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"照片 #{photo_id} 不存在")
        # 先清掉该照片可能携带的确认标记，避免残留 confirmed=1 的空角位
        conn.execute(
            "UPDATE placements SET confirmed=0, confirmed_at=NULL WHERE photo_id=?",
            (photo_id,),
        )
        conn.execute("DELETE FROM photos WHERE id=?", (photo_id,))
        _rearrange(conn)
        stored, thumb = row["stored_name"], row["thumb_name"]
    delete_photo_files(stored, thumb)


# ---------------------------------------------------------------- 选法

def set_tie_break(conn: sqlite3.Connection, mode: str) -> SolveResult:
    mode = (mode or "").strip()
    if mode not in TIE_BREAKS:
        raise ValidationError("未知的并列选法")
    with write_tx(conn):
        conn.execute(
            "INSERT INTO meta(key, value) VALUES('tie_break', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (mode,),
        )
        return _rearrange(conn)


# ---------------------------------------------------------------- 确认 / 取消

def confirm_pair(conn: sqlite3.Connection, base_version: Any, slot: int,
                 photo_id: Any) -> tuple[bool, dict[str, Any] | None]:
    """确认一个角位-照片配对。

    核对顺序（任一失败都抛异常且事务回滚，当前排图不变）：
    1. 角位/照片参数合法且存在；
    2. 提交所基于的页面版本 == 最新状态版本（旧页拦截）；
    3. 该角位当前排图确实是所提交的照片（防止旧页配对已被重排移动）；
    4. 按最新批次标定，该配对圆周角差 <= 20°；
    5. 没有其它已确认配对占用同一照片/角位。

    返回 ``(idempotent, invalidated)``。
    """
    if slot not in SLOT_ANGLES:
        raise ValidationError(f"非法角位：{slot}")
    try:
        pid = int(photo_id)
    except (TypeError, ValueError):
        raise ValidationError("photo_id 无效")

    with write_tx(conn):
        current_version = get_version(conn)
        try:
            base = int(base_version)
        except (TypeError, ValueError):
            raise StaleStateError(current_version, "缺少页面版本号，请刷新后再确认")
        if base != current_version:
            raise StaleStateError(current_version)

        row = conn.execute(
            """
            SELECT p.id, p.reading, b.ref_reading, b.direction,
                   pl.photo_id AS placed_photo, pl.confirmed
            FROM photos p
            JOIN batches b ON b.id = p.batch_id
            LEFT JOIN placements pl ON pl.slot_angle = ?
            WHERE p.id=?
            """,
            (slot, pid),
        ).fetchone()
        if row is None:
            raise NotFoundError(f"照片 #{pid} 不存在")

        # 旧页上看到的配对必须仍是当前排图
        if row["placed_photo"] != pid:
            raise StaleStateError(current_version,
                                  "该配对已不在当前排图中，请按最新排图重新确认")

        angle = photo_angle(row["reading"], row["ref_reading"], row["direction"])
        diff = circular_distance(angle, slot)
        if diff > TOLERANCE_DEG:
            raise PairNotCompliantError(
                f"按最新标定，该照片角位 {angle}° 与 {slot}° 角差 {diff}°，"
                f"超过 {TOLERANCE_DEG}°，不能确认",
                details={"angle": angle, "diff": diff, "slot": slot},
            )

        if row["confirmed"] == 1:
            # 同版本下重复确认同一配对：幂等成功
            return True, None

        clash = conn.execute(
            "SELECT slot_angle FROM placements "
            "WHERE photo_id=? AND confirmed=1 AND slot_angle<>?",
            (pid, slot),
        ).fetchone()
        if clash is not None:
            raise ConflictError(
                f"该照片已在 {clash['slot_angle']}° 角位被确认"
            )

        conn.execute(
            "UPDATE placements SET confirmed=1, confirmed_at=datetime('now','localtime'), "
            "updated_at=datetime('now','localtime') WHERE slot_angle=?",
            (slot,),
        )
        result = _rearrange(conn)
        return False, result.invalid_locks


def unconfirm_slot(conn: sqlite3.Connection, base_version: Any,
                   slot: int) -> bool:
    if slot not in SLOT_ANGLES:
        raise ValidationError(f"非法角位：{slot}")
    with write_tx(conn):
        current_version = get_version(conn)
        try:
            base = int(base_version)
        except (TypeError, ValueError):
            raise StaleStateError(current_version, "缺少页面版本号，请刷新后再操作")
        if base != current_version:
            raise StaleStateError(current_version)

        row = conn.execute(
            "SELECT photo_id, confirmed FROM placements WHERE slot_angle=?",
            (slot,),
        ).fetchone()
        if row is None or row["confirmed"] == 0:
            return False
        conn.execute(
            "UPDATE placements SET confirmed=0, confirmed_at=NULL, "
            "updated_at=datetime('now','localtime') WHERE slot_angle=?",
            (slot,),
        )
        _rearrange(conn)
        return True
