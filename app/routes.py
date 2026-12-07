"""HTTP 路由：页面、JSON API、无 JS 表单回退、媒体文件、健康检查。

同一个服务层同时支撑：
* 页面内 JS 调用的 ``/api/*``（JSON，旧页冲突返回 409 + 最新快照）；
* 禁用 JS 时的 ``/ui/*`` 普通表单（flash + 重定向回首页）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from flask import (
    Blueprint, Flask, current_app, flash, g, jsonify, redirect,
    render_template, request, send_from_directory, url_for,
)
from werkzeug.exceptions import RequestEntityTooLarge

from . import services, verification
from .db import connect
from .services import (
    PairNotCompliantError, ServiceError, StaleStateError, ValidationError,
    build_snapshot,
)

bp = Blueprint("main", __name__)


# ------------------------------------------------------------ DB  per request

def db() -> Any:
    if "db_conn" not in g:
        g.db_conn = connect(current_app.config["DATABASE_PATH"])
    return g.db_conn


@bp.teardown_request
def _close_db(exc: BaseException | None) -> None:
    conn = g.pop("db_conn", None)
    if conn is not None:
        conn.close()


# ------------------------------------------------------------ helpers

def _snapshot_json(snapshot: dict[str, Any]) -> str:
    # 防止用户提供的名称中出现 </script> 打断内嵌 JSON
    return (
        json.dumps(snapshot, ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )


def _api_error(exc: ServiceError) -> tuple[Any, int]:
    payload: dict[str, Any] = {"ok": False, "error": exc.code, "message": exc.message}
    if isinstance(exc, StaleStateError):
        payload["current_version"] = exc.current_version
        try:
            payload["snapshot"] = build_snapshot(db())
        except Exception:
            pass
    elif isinstance(exc, PairNotCompliantError):
        payload["details"] = exc.details
    elif isinstance(exc, ValidationError) and exc.details is not None:
        payload["details"] = exc.details
    return jsonify(payload), exc.status


def _invalidated_text(invalidated: list[dict[str, Any]]) -> str:
    if not invalidated:
        return ""
    parts = []
    for item in invalidated:
        if item.get("reason") == "photo_missing":
            parts.append(f"{item['slot']}° 位的确认（照片已不存在）")
        else:
            parts.append(
                f"{item['slot']}° 位（照片角位 {item.get('angle')}°，"
                f"角差 {item.get('diff')}°）"
            )
    return "已解除失效确认：" + "、".join(parts) + "，并已重新排图。"


def _parse_upload_items(req: Any) -> list[dict[str, Any]]:
    """从 multipart 请求中解析 (文件, 读数) 配对。

    支持两种编码：
    * JS/API：重复字段 ``photos``（多文件，按序）+ ``readings``（多读数，按序）；
    * 无 JS 表单：逐行索引字段 ``photo_0/reading_0``、``photo_1/reading_1`` …。
    空行（文件与读数都为空）自动跳过；只填一半则报错。
    """
    items: list[dict[str, Any]] = []

    files = req.files.getlist("photos")
    if files:
        readings = req.form.getlist("readings")
        if len(files) != len(readings):
            raise ValidationError(
                f"照片数量({len(files)})与读数数量({len(readings)})不一致，"
                "每张照片都需要一个整度读数"
            )
        for f, reading in zip(files, readings):
            if not f.filename and not str(reading or "").strip():
                continue
            items.append({"filename": f.filename or "", "data": f.read(), "reading": reading})
        return items

    indices: set[int] = set()
    for key in req.files.keys():
        if key.startswith("photo_") and key[6:].isdigit():
            indices.add(int(key[6:]))
    for key in req.form.keys():
        if key.startswith("reading_") and key[8:].isdigit():
            indices.add(int(key[8:]))
    for i in sorted(indices):
        f = req.files.get(f"photo_{i}")
        reading = req.form.get(f"reading_{i}")
        has_file = f is not None and bool(f.filename)
        has_reading = bool(str(reading or "").strip())
        if not has_file and not has_reading:
            continue
        if not has_file:
            raise ValidationError(f"第 {i + 1} 行填写了读数但未选择照片文件")
        if not has_reading:
            raise ValidationError(f"第 {i + 1} 行选择了照片但未填写度盘整度读数")
        items.append({"filename": f.filename or "", "data": f.read(), "reading": reading})
    return items


# ------------------------------------------------------------ 页面

@bp.get("/healthz")
def healthz() -> Any:
    return jsonify({"status": "ok"})


@bp.get("/")
def index() -> Any:
    snapshot = build_snapshot(db())
    return render_template(
        "index.html",
        snapshot=snapshot,
        snapshot_json=_snapshot_json(snapshot),
    )


# ------------------------------------------------------------ 只读 API

@bp.get("/api/state")
def api_state() -> Any:
    return jsonify({"ok": True, "snapshot": build_snapshot(db())})


# ------------------------------------------------------------ 原片核对

@bp.get("/verify")
def verify_page() -> Any:
    snapshot = build_snapshot(db())
    target = request.args.get("batch_id", "")
    return render_template(
        "verify.html",
        snapshot=snapshot,
        snapshot_json=_snapshot_json(snapshot),
        target_batch=target,
    )


@bp.post("/api/verify")
def api_verify() -> Any:
    data = request.get_json(silent=True) or {}
    try:
        result = verification.verify_against_library(
            db(), data.get("batch_id"), data.get("items")
        )
    except ServiceError as exc:
        return _api_error(exc)
    return jsonify({"ok": True, "result": result})


# ------------------------------------------------------------ 上传

@bp.post("/api/upload")
def api_upload() -> Any:
    conn = db()
    try:
        items = _parse_upload_items(request)
    except ServiceError as exc:
        return _api_error(exc)
    if not items:
        return jsonify({"ok": False, "error": "validation",
                        "message": "没有收到照片文件（字段名应为 photos，或逐行 photo_N）"}), 400
    try:
        _result, added = services.add_photos(
            conn, items,
            batch_id=request.form.get("batch_id") or None,
            new_batch_name=request.form.get("new_batch_name") or None,
            new_ref_reading=request.form.get("new_ref_reading") or None,
            new_direction=request.form.get("new_direction") or None,
        )
    except ServiceError as exc:
        return _api_error(exc)
    snapshot = build_snapshot(conn)
    return jsonify({"ok": True, "added": added, "snapshot": snapshot}), 201


@bp.post("/ui/upload")
def ui_upload() -> Any:
    conn = db()
    try:
        items = _parse_upload_items(request)
        if not items:
            raise ValidationError("请至少为一行选择照片并填写读数")
        _result, added = services.add_photos(
            conn, items,
            batch_id=request.form.get("batch_id") or None,
            new_batch_name=request.form.get("new_batch_name") or None,
            new_ref_reading=request.form.get("new_ref_reading") or None,
            new_direction=request.form.get("new_direction") or None,
        )
        flash(f"已上传 {added} 张照片并完成排图。", "success")
    except ServiceError as exc:
        flash(exc.message, "error")
    return redirect(url_for("main.index"))


# ------------------------------------------------------------ 批次

@bp.post("/api/batches")
def api_create_batch() -> Any:
    data = request.get_json(silent=True) or {}
    try:
        services.create_batch(
            db(),
            name=data.get("name") or "",
            ref_reading=data.get("ref_reading"),
            direction=data.get("direction") or "",
        )
    except ServiceError as exc:
        return _api_error(exc)
    return jsonify({"ok": True, "snapshot": build_snapshot(db())}), 201


@bp.post("/ui/batches")
def ui_create_batch() -> Any:
    try:
        services.create_batch(
            db(),
            name=request.form.get("name") or "",
            ref_reading=request.form.get("ref_reading"),
            direction=request.form.get("direction") or "",
        )
        flash("批次已创建。", "success")
    except ServiceError as exc:
        flash(exc.message, "error")
    return redirect(url_for("main.index"))


@bp.post("/api/batches/<int:batch_id>/calibration")
def api_batch_calibration(batch_id: int) -> Any:
    data = request.get_json(silent=True) or {}
    try:
        _result, invalidated = services.update_batch_calibration(
            db(), batch_id,
            name=data.get("name"),
            ref_reading=data.get("ref_reading"),
            direction=data.get("direction") or "",
        )
    except ServiceError as exc:
        return _api_error(exc)
    return jsonify({"ok": True, "invalidated": invalidated,
                    "message": _invalidated_text(invalidated),
                    "snapshot": build_snapshot(db())})


@bp.post("/ui/batches/<int:batch_id>/calibration")
def ui_batch_calibration(batch_id: int) -> Any:
    try:
        _result, invalidated = services.update_batch_calibration(
            db(), batch_id,
            name=request.form.get("name"),
            ref_reading=request.form.get("ref_reading"),
            direction=request.form.get("direction") or "",
        )
        if invalidated:
            flash("标定已更正。" + _invalidated_text(invalidated), "warning")
        else:
            flash("标定已更正，已按最新标定重新排图；现有确认均仍合规并保留。", "success")
    except ServiceError as exc:
        flash(exc.message, "error")
    return redirect(url_for("main.index"))


# ------------------------------------------------------------ 照片读数 / 删除

@bp.post("/api/photos/<int:photo_id>/reading")
def api_update_reading(photo_id: int) -> Any:
    data = request.get_json(silent=True) or {}
    try:
        _result, invalidated = services.update_photo_reading(
            db(), photo_id, data.get("reading")
        )
    except ServiceError as exc:
        return _api_error(exc)
    return jsonify({"ok": True, "invalidated": invalidated,
                    "message": _invalidated_text(invalidated),
                    "snapshot": build_snapshot(db())})


@bp.post("/ui/photos/<int:photo_id>/reading")
def ui_update_reading(photo_id: int) -> Any:
    try:
        _result, invalidated = services.update_photo_reading(
            db(), photo_id, request.form.get("reading")
        )
        flash("读数已更新并重新排图。" + _invalidated_text(invalidated),
              "warning" if invalidated else "success")
    except ServiceError as exc:
        flash(exc.message, "error")
    return redirect(url_for("main.index"))


@bp.delete("/api/photos/<int:photo_id>")
def api_delete_photo(photo_id: int) -> Any:
    try:
        services.delete_photo(db(), photo_id)
    except ServiceError as exc:
        return _api_error(exc)
    return jsonify({"ok": True, "snapshot": build_snapshot(db())})


@bp.post("/ui/photos/<int:photo_id>/delete")
def ui_delete_photo(photo_id: int) -> Any:
    try:
        services.delete_photo(db(), photo_id)
        flash("照片已删除并重新排图。", "success")
    except ServiceError as exc:
        flash(exc.message, "error")
    return redirect(url_for("main.index"))


# ------------------------------------------------------------ 并列选法

@bp.post("/api/tie-break")
def api_tie_break() -> Any:
    data = request.get_json(silent=True) or {}
    try:
        services.set_tie_break(db(), data.get("mode") or "")
    except ServiceError as exc:
        return _api_error(exc)
    return jsonify({"ok": True, "snapshot": build_snapshot(db())})


@bp.post("/ui/tie-break")
def ui_tie_break() -> Any:
    try:
        services.set_tie_break(db(), request.form.get("mode") or "")
        flash("并列选法已切换并重新排图。", "success")
    except ServiceError as exc:
        flash(exc.message, "error")
    return redirect(url_for("main.index"))


# ------------------------------------------------------------ 确认 / 取消

@bp.post("/api/slots/<int:slot>/confirm")
def api_confirm(slot: int) -> Any:
    data = request.get_json(silent=True) or {}
    try:
        idempotent, _invalidated = services.confirm_pair(
            db(), data.get("base_version"), slot, data.get("photo_id")
        )
    except ServiceError as exc:
        return _api_error(exc)
    return jsonify({"ok": True, "idempotent": idempotent,
                    "snapshot": build_snapshot(db())})


@bp.post("/ui/slots/<int:slot>/confirm")
def ui_confirm(slot: int) -> Any:
    try:
        services.confirm_pair(
            db(), request.form.get("base_version"), slot,
            request.form.get("photo_id"),
        )
        flash(f"{slot}° 角位的配对已确认并固定；其余照片已重新排位。", "success")
    except StaleStateError as exc:
        flash("提交的是旧页面：" + exc.message + "。已保留当前排图并为你刷新。", "error")
    except PairNotCompliantError as exc:
        flash("确认被拒绝：" + exc.message, "error")
    except ServiceError as exc:
        flash(exc.message, "error")
    return redirect(url_for("main.index"))


@bp.post("/api/slots/<int:slot>/unconfirm")
def api_unconfirm(slot: int) -> Any:
    data = request.get_json(silent=True) or {}
    try:
        services.unconfirm_slot(db(), data.get("base_version"), slot)
    except ServiceError as exc:
        return _api_error(exc)
    return jsonify({"ok": True, "snapshot": build_snapshot(db())})


@bp.post("/ui/slots/<int:slot>/unconfirm")
def ui_unconfirm(slot: int) -> Any:
    try:
        services.unconfirm_slot(db(), request.form.get("base_version"), slot)
        flash(f"已解除 {slot}° 角位的确认并重新排图。", "success")
    except StaleStateError as exc:
        flash("提交的是旧页面：" + exc.message + "。已保留当前排图并为你刷新。", "error")
    except ServiceError as exc:
        flash(exc.message, "error")
    return redirect(url_for("main.index"))


# ------------------------------------------------------------ 媒体

@bp.get("/media/uploads/<path:filename>")
def media_uploads(filename: str) -> Any:
    return send_from_directory(Path(current_app.config["DATA_DIR"]) / "uploads", filename)


@bp.get("/media/thumbs/<path:filename>")
def media_thumbs(filename: str) -> Any:
    return send_from_directory(Path(current_app.config["DATA_DIR"]) / "thumbs", filename)


# ------------------------------------------------------------ 错误处理

def register_routes(app: Flask) -> None:
    app.register_blueprint(bp)

    @app.errorhandler(RequestEntityTooLarge)
    def _too_large(_exc: RequestEntityTooLarge) -> Any:
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": "too_large",
                            "message": "上传内容过大（单张限 12MB，总计受限）"}), 413
        flash("上传内容过大：单张照片限 12MB。", "error")
        return redirect(url_for("main.index"))

    @app.errorhandler(404)
    def _not_found(_exc: Any) -> Any:
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": "not_found",
                            "message": "接口或资源不存在"}), 404
        snapshot = build_snapshot(db())
        return render_template("index.html", snapshot=snapshot,
                               snapshot_json=_snapshot_json(snapshot)), 404

    @app.errorhandler(500)
    def _internal_error(exc: Any) -> Any:
        current_app.logger.exception("服务器内部错误: %s", exc)
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": "internal",
                            "message": "服务器内部错误，详情见服务日志"}), 500
        return (
            "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
            "<title>出错了</title></head><body style='font-family:sans-serif;"
            "padding:40px;text-align:center'><h2>页面处理出错</h2>"
            "<p>请返回 <a href='/'>排图页</a> 重试；数据已保存在 SQLite。</p></body></html>"
        ), 500
