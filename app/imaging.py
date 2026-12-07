"""上传照片的类型识别、落盘与缩略图生成。

不信任客户端扩展名：按魔数识别 JPEG/PNG/GIF/WEBP；缩略图在 Pillow
可用时生成，不可用时优雅降级为直接使用原图。
"""

from __future__ import annotations

import io
import secrets
from pathlib import Path

from flask import current_app

try:  # Pillow 是 requirements 中的依赖；缺失时仍可运行（无缩略图）
    from PIL import Image, UnidentifiedImageError
    _HAS_PIL = True
except Exception:  # pragma: no cover - 降级路径
    _HAS_PIL = False

# 魔数 -> 规范扩展名 / content type
_MAGIC = (
    (b"\xff\xd8\xff", "jpg", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "png", "image/png"),
    (b"GIF87a", "gif", "image/gif"),
    (b"GIF89a", "gif", "image/gif"),
)


def sniff_image(data: bytes) -> tuple[str, str] | None:
    for magic, ext, ctype in _MAGIC:
        if data.startswith(magic):
            return ext, ctype
    # WEBP: RIFF????WEBP
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp", "image/webp"
    return None


def safe_original_name(name: str) -> str:
    """保留中文等字符的文件名展示用名，去掉路径与控制字符。"""
    name = Path(name or "photo").name
    name = "".join(ch for ch in name if ord(ch) >= 32 and ch not in '\\/')
    return name.strip()[:180] or "photo"


def _dirs() -> tuple[Path, Path]:
    data_dir = Path(current_app.config["DATA_DIR"])
    upload_dir = data_dir / "uploads"
    thumb_dir = data_dir / "thumbs"
    upload_dir.mkdir(parents=True, exist_ok=True)
    thumb_dir.mkdir(parents=True, exist_ok=True)
    return upload_dir, thumb_dir


def save_photo(data: bytes, original_name: str) -> dict[str, str | int | None]:
    """校验并保存一张照片，返回存储信息。失败抛 ValueError。"""
    if not data:
        raise ValueError("照片内容为空")
    if len(data) > current_app.config["MAX_FILE_BYTES"]:
        raise ValueError(
            f"单张照片超过 {current_app.config['MAX_FILE_MB']}MB 限制"
        )
    detected = sniff_image(data)
    if detected is None:
        raise ValueError("仅支持 JPEG / PNG / GIF / WEBP 图片文件")
    ext, content_type = detected

    upload_dir, thumb_dir = _dirs()
    stem = secrets.token_hex(16)
    stored_name = f"{stem}.{ext}"
    (upload_dir / stored_name).write_bytes(data)

    thumb_name: str | None = None
    if _HAS_PIL:
        try:
            with Image.open(io.BytesIO(data)) as im:
                # 手机照片常带 EXIF 方向标记；先按标记旋转，避免缩略图方向错误
                try:
                    from PIL import ImageOps
                    im = ImageOps.exif_transpose(im)
                except Exception:
                    pass
                im = im.convert("RGB") if im.mode in ("P", "RGBA", "LA") else im
                im.thumbnail((480, 480))
                thumb_name = f"{stem}.jpg"
                im.save(thumb_dir / thumb_name, "JPEG", quality=82, optimize=True)
        except (UnidentifiedImageError, OSError, ValueError):
            # 缩略图失败不影响原图入库
            thumb_name = None

    return {
        "stored_name": stored_name,
        "thumb_name": thumb_name,
        "original_name": safe_original_name(original_name),
        "content_type": content_type,
        "size": len(data),
    }


def delete_photo_files(stored_name: str, thumb_name: str | None) -> None:
    data_dir = Path(current_app.config["DATA_DIR"])
    for path in (data_dir / "uploads" / stored_name,
                data_dir / "thumbs" / (thumb_name or "")):
        try:
            if path and path.exists():
                path.unlink()
        except OSError:
            pass
