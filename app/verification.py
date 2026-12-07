"""卡内原片核对。

摄影师从相机卡挑出 1–24 张原片，浏览器只上报**文件名 + 原片 SHA-256**，
不上传照片字节。服务端逐张读取库内**实际存放的原片文件**并计算 SHA-256，
据此判断该原片：

* ``in_batch``    —— 目标批次已有（按内容命中；文件名不同也算认出）；
* ``other_batch`` —— 仅在别批，列出批次；
* ``missing``     —— 库里未找到（包括“已登记但原片读不到”的记录，不能算已有）。

同时检出**同名异图**：库内存在同名文件但内容 SHA-256 不同。

核对是只读短查询 + 逐文件哈希；不持有写事务，因此核对期间上传、删除
照常办理。核对开始时记录 ``state_version``，结束时再读一次：
版本有变即 ``stale=True``（结果过期），前端可沿用已选照片一键再查。
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import Any

from flask import current_app

from .geometry import MAX_PHOTOS
from .imaging import safe_original_name
from .services import NotFoundError, ValidationError, get_version

STATUS_LABELS: dict[str, str] = {
    "in_batch": "本批已有",
    "other_batch": "仅在别批",
    "missing": "库里未找到",
}

_HEX = set("0123456789abcdef")
_CHUNK = 1 << 20


# ---------------------------------------------------------------- 文件哈希

def _stored_path(stored_name: str) -> Path:
    return Path(current_app.config["DATA_DIR"]) / "uploads" / stored_name


def _hash_stored_file(stored_name: str) -> str | None:
    """读取实际存放的原片并计算 SHA-256；文件不存在/不可读返回 None。"""
    try:
        with _stored_path(stored_name).open("rb") as fh:
            digest = hashlib.sha256()
            while True:
                chunk = fh.read(_CHUNK)
                if not chunk:
                    break
                digest.update(chunk)
            return digest.hexdigest()
    except (OSError, ValueError):
        return None


def _stored_file_present(stored_name: str) -> bool:
    try:
        path = _stored_path(stored_name)
        return path.is_file() and path.stat().st_size >= 0
    except (OSError, ValueError):
        return False


# ---------------------------------------------------------------- 入参校验

def _parse_items(raw: Any) -> list[dict[str, str]]:
    if not isinstance(raw, list):
        raise ValidationError("items 必须是 [{\"filename\", \"sha256\"}, …] 数组")
    if not raw:
        raise ValidationError("请至少选择 1 张原片")
    if len(raw) > MAX_PHOTOS:
        raise ValidationError(f"一次最多核对 {MAX_PHOTOS} 张原片")

    items: list[dict[str, str]] = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValidationError(f"第 {i + 1} 张照片的描述格式无效")
        raw_name = str(item.get("filename") or "").strip()
        if not raw_name:
            raise ValidationError(f"第 {i + 1} 张照片缺少文件名")
        filename = safe_original_name(raw_name)
        sha = str(item.get("sha256") or "").strip().lower()
        if len(sha) != 64 or any(ch not in _HEX for ch in sha):
            raise ValidationError(
                f"第 {i + 1} 张照片的 SHA-256 无效（应为 64 位十六进制）"
            )
        items.append({"filename": filename, "sha256": sha})
    return items


def _parse_batch_id(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValidationError("batch_id 无效")


def _name_key(name: str) -> str:
    return name.casefold()


# ---------------------------------------------------------------- 主流程

def verify_against_library(
    conn: sqlite3.Connection, batch_id: Any, raw_items: Any
) -> dict[str, Any]:
    """核对已选原片，返回完整 JSON 结果。异常均为 ``ServiceError`` 子类。"""
    bid = _parse_batch_id(batch_id)
    items = _parse_items(raw_items)

    # 1) 短读快照：版本 + 目标批次 + 全部登记照片（不持长读事务）
    basis_version = get_version(conn)
    batch = conn.execute(
        "SELECT id, name FROM batches WHERE id=?", (bid,)
    ).fetchone()
    if batch is None:
        raise NotFoundError(f"批次 #{bid} 不存在")
    rows = conn.execute(
        """
        SELECT p.id, p.batch_id, p.stored_name, p.original_name,
               b.name AS batch_name
        FROM photos p
        JOIN batches b ON b.id = p.batch_id
        ORDER BY p.id
        """
    ).fetchall()

    # 2) 逐张读取实际存放的原片内容并计算哈希（不占写锁，上传/删除可并行）
    records: list[dict[str, Any]] = []
    for row in rows:
        records.append({
            "photo_id": row["id"],
            "batch_id": row["batch_id"],
            "batch_name": row["batch_name"],
            "original_name": row["original_name"],
            "name_key": _name_key(row["original_name"]),
            "stored_name": row["stored_name"],
            "sha256": _hash_stored_file(row["stored_name"]),
            "unreadable_reason": None,
        })

    # 3) 哈希后复核：登记记录是否仍在库中、原片此刻是否仍可读。
    #    “已登记但原片读不到”的记录一律降级为不可用，不能算作已有。
    current_ids = {
        r["id"] for r in conn.execute("SELECT id FROM photos").fetchall()
    }
    for rec in records:
        if rec["sha256"] is None:
            rec["unreadable_reason"] = rec["unreadable_reason"] or "unreadable"
            continue
        if rec["photo_id"] not in current_ids:
            rec["sha256"] = None
            rec["unreadable_reason"] = "removed_during_verify"
        elif not _stored_file_present(rec["stored_name"]):
            rec["sha256"] = None
            rec["unreadable_reason"] = "unreadable"

    current_version = get_version(conn)
    stale = current_version != basis_version

    # 4) 建索引：可读内容的哈希；同名文件（含读不到的）单独索引
    by_hash: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_name: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in records:
        by_name[rec["name_key"]].append(rec)
        if rec["sha256"] is not None:
            by_hash[rec["sha256"]].append(rec)

    # 5) 逐张核对
    out_items: list[dict[str, Any]] = []
    counts = {"in_batch": 0, "other_batch": 0, "missing": 0}
    renamed_count = 0
    conflict_count = 0

    for item in items:
        sha = item["sha256"]
        filename = item["filename"]
        name_key = _name_key(filename)

        same_name = by_name.get(name_key, [])
        conflicts = [
            r for r in same_name
            if r["sha256"] is not None and r["sha256"] != sha
        ]
        same_name_unreadable = [
            r for r in same_name if r["sha256"] is None
        ]

        hash_matches = by_hash.get(sha, [])
        target_matches = [r for r in hash_matches if r["batch_id"] == bid]
        other_matches = [r for r in hash_matches if r["batch_id"] != bid]

        if target_matches:
            status = "in_batch"
        elif other_matches:
            status = "other_batch"
        else:
            status = "missing"

        renamed = any(
            _name_key(r["original_name"]) != name_key
            for r in (target_matches or other_matches)
        )
        if renamed:
            renamed_count += 1
        if conflicts:
            conflict_count += 1

        matched_records = target_matches + other_matches
        other_batches = [
            {"id": r["batch_id"], "name": r["batch_name"]}
            for r in other_matches
        ]
        # 同一批次可能有多条同哈希记录，去重后展示
        seen_batches: set[int] = set()
        other_batches_unique: list[dict[str, Any]] = []
        for b in other_batches:
            if b["id"] not in seen_batches:
                seen_batches.add(b["id"])
                other_batches_unique.append(b)

        notes: list[str] = []
        if status == "in_batch":
            if renamed:
                notes.append(
                    "按原片内容识别成功；文件名不同（库内为："
                    + "、".join(
                        sorted({r["original_name"] for r in target_matches})
                    )
                    + "）"
                )
            if other_batches_unique:
                notes.append(
                    "同一原片在别批也登记有："
                    + "、".join(b["name"] for b in other_batches_unique)
                )
        elif status == "other_batch":
            notes.append(
                "目标批次没有这张原片；仅在："
                + "、".join(b["name"] for b in other_batches_unique)
            )
            if renamed:
                notes.append("按原片内容识别成功，库内文件名不同")
        else:
            notes.append("库内没有任何可读原片与该 SHA-256 一致")
            if same_name_unreadable:
                notes.append("有同名登记记录，但原片读不到，不能算作已有")

        if conflicts:
            notes.append(
                "同名异图：库内同名文件内容不同（"
                + "；".join(
                    f"{r['batch_name']} · #{r['photo_id']}"
                    for r in conflicts
                )
                + "）"
            )

        counts[status] += 1
        out_items.append({
            "filename": filename,
            "sha256": sha,
            "status": status,
            "status_label": STATUS_LABELS[status],
            "renamed": renamed,
            "matches": [
                {
                    "photo_id": r["photo_id"],
                    "batch_id": r["batch_id"],
                    "batch_name": r["batch_name"],
                    "original_name": r["original_name"],
                    "in_target_batch": r["batch_id"] == bid,
                }
                for r in matched_records
            ],
            "other_batches": other_batches_unique,
            "same_name_conflicts": [
                {
                    "photo_id": r["photo_id"],
                    "batch_id": r["batch_id"],
                    "batch_name": r["batch_name"],
                    "original_name": r["original_name"],
                }
                for r in conflicts
            ],
            "same_name_unreadable": [
                {
                    "photo_id": r["photo_id"],
                    "batch_id": r["batch_id"],
                    "batch_name": r["batch_name"],
                    "original_name": r["original_name"],
                    "reason": r["unreadable_reason"],
                }
                for r in same_name_unreadable
            ],
            "notes": notes,
        })

    unreadable_records = [
        {
            "photo_id": r["photo_id"],
            "batch_id": r["batch_id"],
            "batch_name": r["batch_name"],
            "original_name": r["original_name"],
            "reason": r["unreadable_reason"] or "unreadable",
        }
        for r in records if r["sha256"] is None
    ]

    complete = bool(out_items) and not stale and counts["in_batch"] == len(out_items)

    if stale:
        message = (
            "核对期间库内记录有变动，结果已过期；可沿用已选照片一键再查。"
        )
    elif complete:
        message = f"齐全：{len(out_items)} 张原片均已在「{batch['name']}」核对成功。"
    else:
        message = (
            f"未齐全：本批已有 {counts['in_batch']} 张，仅在别批 "
            f"{counts['other_batch']} 张，库里未找到 {counts['missing']} 张。"
        )

    return {
        "target_batch": {"id": batch["id"], "name": batch["name"]},
        "basis_version": basis_version,
        "current_version": current_version,
        "stale": stale,
        "complete": complete,
        "message": message,
        "counts": {
            "submitted": len(out_items),
            **counts,
            "renamed": renamed_count,
            "same_name_conflict": conflict_count,
            "unreadable_registered": len(unreadable_records),
        },
        "items": out_items,
        "library": {
            "registered": len(records),
            "readable": sum(1 for r in records if r["sha256"] is not None),
            "unreadable": len(unreadable_records),
            "unreadable_records": unreadable_records,
        },
    }
