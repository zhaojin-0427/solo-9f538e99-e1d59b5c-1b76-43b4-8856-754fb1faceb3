#!/usr/bin/env python3
"""环拍排图台自测脚本。

两种运行方式：
  1) 进程内（默认）：用 Flask test_client + 临时 DATA_DIR，覆盖全部断言；
  2) 真实服务器：先 `docker compose up` 或 gunicorn 启动，再
     `python3 tests/selftest.py --live http://127.0.0.1:8000`。

退出码 0 表示全部通过。
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
import urllib.request
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.geometry import (  # noqa: E402
    circular_distance,
    parse_degree_int,
    photo_angle,
)
from app.solver import PhotoView, solve_arrangement  # noqa: E402

try:
    from PIL import Image  # noqa: E402
    _HAS_PIL = True
except Exception:  # pragma: no cover
    _HAS_PIL = False


# ---------------------------------------------------------------- 测试夹具

def png_bytes(color=(40, 90, 200), label: int = 0) -> bytes:
    """生成一张合法 PNG（有 Pillow 用 Pillow，否则手写最小 PNG）。"""
    if _HAS_PIL:
        im = Image.new("RGB", (72, 54), color)
        # 画一个与 label 相关的简单色块，保证字节不同
        from PIL import ImageDraw
        d = ImageDraw.Draw(im)
        d.rectangle([6 + label % 20, 6, 40, 48], fill=(240, 200, 60))
        d.text((8, 20), str(label), fill=(20, 20, 20))
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        return buf.getvalue()
    # 无 Pillow 时的 1x1 PNG（仍能通过魔数校验）
    import zlib, struct
    raw = b"".join(b"\x00" + bytes(color) for _ in range(1))
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(
            ">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def non_image_bytes() -> bytes:
    return b"this is definitely not an image file content"


# ---------------------------------------------------------------- 适配器

class FlaskAdapter:
    def __init__(self, app):
        self.client = app.test_client()
        self.base = ""

    def _resp(self, resp):
        try:
            payload = resp.get_json()
        except Exception:
            payload = None
        return resp.status_code, payload, resp.data

    def get(self, path):
        return self._resp(self.client.get(path))

    def post_json(self, path, obj):
        return self._resp(self.client.post(path, json=obj))

    def delete(self, path):
        return self._resp(self.client.delete(path))

    def upload(self, path, fields, files):
        data = {}
        for k, v in fields.items():
            data[k] = v if isinstance(v, list) else str(v)
        groups = defaultdict(list)
        for field, name, blob in files:
            groups[field].append((io.BytesIO(blob), name))
        for k, lst in groups.items():
            data[k] = lst if len(lst) > 1 else lst[0]
        resp = self.client.post(path, data=data, content_type="multipart/form-data")
        return self._resp(resp)

    def post_form_redirect(self, path, fields, follow=True):
        resp = self.client.post(path, data=fields, follow_redirects=follow)
        return resp.status_code, resp.data.decode("utf-8", "replace")


class LiveAdapter:
    def __init__(self, base):
        import requests
        self.requests = requests
        self.base = base.rstrip("/")

    def _resp(self, r):
        try:
            payload = r.json()
        except Exception:
            payload = None
        return r.status_code, payload, r.content

    def get(self, path):
        return self._resp(self.requests.get(self.base + path, timeout=60))

    def post_json(self, path, obj):
        return self._resp(self.requests.post(self.base + path, json=obj, timeout=60))

    def delete(self, path):
        return self._resp(self.requests.delete(self.base + path, timeout=60))

    def upload(self, path, fields, files):
        data = []
        for k, v in fields.items():
            if isinstance(v, list):
                for x in v:
                    data.append((k, str(x)))
            else:
                data.append((k, str(v)))
        f = [(field, (name, io.BytesIO(blob), "image/png")) for field, name, blob in files]
        r = self.requests.post(self.base + path, data=data, files=f, timeout=120)
        return self._resp(r)


# ---------------------------------------------------------------- 测试框架

class Suite:
    def __init__(self):
        self.passed = 0
        self.failed = 0
        self.failures = []

    def check(self, name, cond, detail=""):
        if cond:
            self.passed += 1
            print(f"  PASS  {name}")
        else:
            self.failed += 1
            self.failures.append((name, detail))
            print(f"  FAIL  {name}  {detail}")

    def section(self, title):
        print(f"\n=== {title} ===")

    def summarize(self):
        print(f"\n==== 结果：{self.passed} 通过，{self.failed} 失败 ====")
        for name, detail in self.failures:
            print(f"  - {name}: {detail}")
        return self.failed == 0


def snap(adapter):
    st, payload, _ = adapter.get("/api/state")
    assert st == 200 and payload and payload.get("ok"), (st, payload)
    return payload["snapshot"]


def slot(snapshot, angle):
    return next(s for s in snapshot["slots"] if s["angle"] == angle)


def photo_at(snapshot, angle):
    s = slot(snapshot, angle)
    return s["photo"]


def make_photo_view(pid, angle, direction="cw", ref=0, reading=None):
    if reading is None:
        reading = angle if direction == "cw" else (-angle) % 360
    return PhotoView(
        id=pid, batch_id=1, batch_name="B", reading=reading,
        ref_reading=ref, direction=direction, original_name=f"p{pid}.png",
        stored_name=f"p{pid}.png", thumb_name=None, content_type="image/png", size=10,
    )


# ---------------------------------------------------------------- 纯逻辑测试

def test_geometry_and_solver(suite: Suite):
    suite.section("T0 几何映射与求解器纯逻辑")

    suite.check("cw 映射：reading=R0 -> 0°", photo_angle(0, 0, "cw") == 0)
    suite.check("cw 映射：R0=12, reading=100 -> 88°", photo_angle(100, 12, "cw") == 88)
    suite.check("ccw 映射：R0=100, reading=110 -> 350°", photo_angle(110, 100, "ccw") == 350)
    suite.check("ccw 映射：R0=0, reading=30 -> 330°", photo_angle(30, 0, "ccw") == 330)
    suite.check("圆周差 350 vs 0 = 10", circular_distance(350, 0) == 10)
    suite.check("圆周差 10 vs 300 = 70", circular_distance(10, 300) == 70)
    suite.check("整度解析接受负数", parse_degree_int("-5") == -5)
    suite.check("整度解析拒绝小数", _raises(ValueError, lambda: parse_degree_int("12.5")))
    suite.check("整度解析拒绝字母", _raises(ValueError, lambda: parse_degree_int("abc")))

    # 并列选法：同一组两张重叠照片，两种基线/选法给出不同最优
    photos = [make_photo_view(1, 10), make_photo_view(2, 20)]
    cross_current = {0: 2, 30: 1, 60: None, 90: None, 120: None, 150: None,
                     180: None, 210: None, 240: None, 270: None, 300: None, 330: None}
    r_stab = solve_arrangement(photos, cross_current, {}, tie_break="stability",
                               slots=(0, 30))
    suite.check("稳定性：保持上一版交叉配对（0<-p2@20, 30<-p1@10）",
               r_stab.assignment[0] == 2 and r_stab.assignment[30] == 1
               and r_stab.changed_slots == 0 and r_stab.total_diff == 40,
               str(r_stab.assignment))
    r_ang = solve_arrangement(photos, cross_current, {}, tie_break="angle",
                             slots=(0, 30))
    suite.check("角差优先：改为总差 20 的配对（0<-p1@10, 30<-p2@20）",
               r_ang.assignment[0] == 1 and r_ang.assignment[30] == 2
               and r_ang.total_diff == 20, str(r_ang.assignment))

    # 最大基数优先：存在竞争时让唯一覆盖 0° 的照片上岗
    photos2 = [make_photo_view(1, 0), make_photo_view(2, 20), make_photo_view(3, 30)]
    empty_cur = {a: None for a in (0, 30, 60)}
    r_max = solve_arrangement(photos2, empty_cur, {}, tie_break="angle",
                              slots=(0, 30, 60))
    suite.check("最大覆盖：填入 2 位且 p1@0 守 0°、p3@30 守 30°",
               r_max.filled == 2 and r_max.assignment[0] == 1
               and r_max.assignment[30] == 3 and r_max.assignment[60] is None,
               str(r_max.assignment))

    # 锁定合规配对；失效确认被检出
    r_lock = solve_arrangement(photos2, empty_cur, {0: 2}, tie_break="angle",
                               slots=(0, 30, 60))
    suite.check("合规确认被锁定在 0°", r_lock.assignment[0] == 2 and r_lock.locks.get(0) == 2)
    r_bad = solve_arrangement(photos2, empty_cur, {60: 1}, tie_break="angle",
                              slots=(0, 30, 60))
    suite.check("超容差确认进入 invalid_locks",
               len(r_bad.invalid_locks) == 1 and r_bad.invalid_locks[0]["slot"] == 60,
               str(r_bad.invalid_locks))

    # 24 张照片 / 12 角位规模下求解正确且每张只用一次
    many = [make_photo_view(i + 1, (i * 17) % 360) for i in range(24)]
    r_many = solve_arrangement(many, {a: None for a in range(0, 360, 30)}, {},
                               tie_break="angle")
    used = [pid for pid in r_many.assignment.values() if pid is not None]
    suite.check("规模求解：分配数<=12 且照片不重复",
               len(used) == len(set(used)) and len(used) <= 12 and r_many.filled == len(used))
    suite.check("规模求解：所有配对角差<=20", all(d <= 20 for d in r_many.diffs.values()))


def _raises(exc_type, fn):
    try:
        fn()
        return False
    except exc_type:
        return True
    except Exception:
        return False


# ---------------------------------------------------------------- 端到端流程

def test_end_to_end(suite: Suite, ad: FlaskAdapter | LiveAdapter, data_dir: str | None):
    suite.section("T1 初始状态与首页")
    st, payload, raw = ad.get("/") if isinstance(ad, FlaskAdapter) else (None, None, None)
    if isinstance(ad, FlaskAdapter):
        suite.check("GET / 返回 200 且含标题", st == 200 and "环拍排图台" in raw.decode("utf-8"))
        suite.check("首页内嵌快照 JSON", b"snapshot-data" in raw and b"slot-grid" in raw)
    hz, hp, _ = ad.get("/healthz")
    suite.check("healthz 200", hz == 200 and hp and hp.get("status") == "ok", str(hz))

    s0 = snap(ad)
    suite.check("初始版本=1、选法=stability、12 角位",
                s0["version"] == 1 and s0["tie_break"] == "stability"
                and len(s0["slots"]) == 12 and s0["stats"]["photo_count"] == 0,
                json.dumps(s0["stats"], ensure_ascii=False))

    suite.section("T2 新建批次 + 上传 12 张精确对准照片")
    readings = list(range(0, 360, 30))
    files = [("photos", f"ring-{r}.png", png_bytes((30 + r // 3, 80, 200), r)) for r in readings]
    st, payload, _ = ad.upload(
        "/api/upload",
        {"batch_id": "", "new_batch_name": "第一批-原始转盘",
         "new_ref_reading": "0", "new_direction": "cw",
         "readings": [str(r) for r in readings]},
        files,
    )
    suite.check("上传 12 张 -> 201", st == 201 and payload and payload.get("added") == 12,
                f"{st} {payload}")
    s1 = snap(ad)
    suite.check("12 角位全部有图、总角差 0",
                s1["stats"]["filled"] == 12 and s1["stats"]["total_diff"] == 0
                and s1["stats"]["photo_count"] == 12,
                json.dumps(s1["stats"], ensure_ascii=False))
    perfect = all(photo_at(s1, a) and photo_at(s1, a)["reading"] == a
                  and slot(s1, a)["diff"] == 0 for a in range(0, 360, 30))
    suite.check("每个角位恰由同读数照片精确配对", perfect)
    bid = s1["batches"][0]["id"]
    suite.check("批次标定回显正确",
                s1["batches"][0]["ref_reading"] == 0 and s1["batches"][0]["direction"] == "cw")
    p0_id = photo_at(s1, 0)["id"]
    p30_id = photo_at(s1, 30)["id"]

    suite.section("T3 确认配对 + 旧页提交拦截")
    v_upload = s1["version"]  # 上传后的版本
    st, payload, _ = ad.post_json("/api/slots/0/confirm",
                                  {"base_version": v_upload, "photo_id": p0_id})
    suite.check("确认 0° 配对 -> 200", st == 200 and payload.get("ok"), f"{st} {payload}")
    s2 = snap(ad)
    suite.check("0° 已确认锁定、版本递增",
                slot(s2, 0)["confirmed"] is True and s2["version"] == v_upload + 1
                and s2["stats"]["confirmed_count"] == 1, str(s2["version"]))
    v_confirmed = s2["version"]

    # 旧页（上传后版本）提交 30° 确认 -> 必须 409 且不改状态
    st, payload, _ = ad.post_json("/api/slots/30/confirm",
                                  {"base_version": v_upload, "photo_id": p30_id})
    suite.check("旧版本确认 -> 409 stale",
                st == 409 and payload and payload.get("error") == "stale"
                and payload["snapshot"]["version"] == v_confirmed, f"{st} {str(payload)[:200]}")
    s_after = snap(ad)
    suite.check("被拒后当前排图保持不变（0° 仍锁定，30° 未确认，版本不变）",
                slot(s_after, 0)["confirmed"] is True
                and slot(s_after, 30)["confirmed"] is False
                and s_after["version"] == v_confirmed)

    # 同版本但提交的照片并不是该角位当前排图 -> 配对一致性核对失败 -> 409
    st, payload, _ = ad.post_json("/api/slots/120/confirm",
                                   {"base_version": v_confirmed, "photo_id": p0_id})
    suite.check("同版本但配对与当前排图不符 -> 409 mismatch",
                st == 409 and payload and payload.get("error") == "stale",
                f"{st} {str(payload)[:200]}")
    s_after2 = snap(ad)
    suite.check("核对失败后状态未变", s_after2["version"] == v_confirmed
                and s_after2["stats"]["confirmed_count"] == 1
                and slot(s_after2, 120)["confirmed"] is False)

    suite.section("T4 更正批次标定 -> 解除失效确认并重排")
    st, payload, _ = ad.post_json(f"/api/batches/{bid}/calibration",
                                  {"name": "第一批-原始转盘", "ref_reading": 30,
                                   "direction": "cw"})
    suite.check("标定更正 -> 200", st == 200 and payload and payload.get("ok"), f"{st} {payload}")
    inv = payload.get("invalidated") or []
    suite.check("仅 0° 的已确认配对失效（新角位 330°、角差 30°）",
                len(inv) == 1 and inv[0]["slot"] == 0 and inv[0].get("diff") == 30,
                json.dumps(inv, ensure_ascii=False))
    s3 = snap(ad)
    shifted = all(photo_at(s3, a) is not None
                  and photo_at(s3, a)["reading"] == (a + 30) % 360
                  and slot(s3, a)["diff"] == 0 for a in range(0, 360, 30))
    suite.check("重排后整体平移一位且全部 0 角差", shifted,
                json.dumps([(x["angle"], x["photo"]["reading"] if x["photo"] else None, x["diff"])
                            for x in s3["slots"]], ensure_ascii=False))
    suite.check("失效确认已解除（confirmed_count=0）且版本递增",
                s3["stats"]["confirmed_count"] == 0 and s3["version"] == v_confirmed + 1)
    v_cal = s3["version"]

    suite.section("T5 头条场景：标定后旧页确认被核对拒绝、当前排图保留")
    # 新页面 v_cal 上确认 60°（此时 60° 排的是读数 90 的照片）
    p60_id = photo_at(s3, 60)["id"]
    st, payload, _ = ad.post_json("/api/slots/60/confirm",
                                  {"base_version": v_cal, "photo_id": p60_id})
    suite.check("新页面确认 60° -> 200", st == 200 and payload.get("ok"), f"{st} {payload}")
    s4 = snap(ad)
    v_new = s4["version"]
    suite.check("60° 已锁定", slot(s4, 60)["confirmed"] is True and s4["stats"]["confirmed_count"] == 1)

    # 旧页 v_cal 上 90° 排的是读数 120 的照片
    old_p90 = photo_at(s3, 90)["id"]
    st, payload, _ = ad.post_json("/api/slots/90/confirm",
                                  {"base_version": v_cal, "photo_id": old_p90})
    suite.check("旧页（标定后、他人确认前）提交 -> 409",
                st == 409 and payload and payload.get("error") == "stale", f"{st}")
    s5 = snap(ad)
    suite.check("失败后保留当前排图：版本仍为 v_new、60° 仍锁定、90° 未确认",
                s5["version"] == v_new and slot(s5, 60)["confirmed"] is True
                and slot(s5, 90)["confirmed"] is False
                and photo_at(s5, 90)["id"] == old_p90)

    suite.section("T6 并列选法切换与持久化")
    st, payload, _ = ad.post_json("/api/tie-break", {"mode": "angle"})
    suite.check("切换 angle -> 200 且快照回显", st == 200 and payload["snapshot"]["tie_break"] == "angle")
    s6 = snap(ad)
    suite.check("选法已落库（新请求读到 angle）", s6["tie_break"] == "angle")
    st, _, _ = ad.post_json("/api/tie-break", {"mode": "stability"})
    suite.check("切回 stability -> 200", st == 200)
    st, payload, _ = ad.post_json("/api/tie-break", {"mode": "bogus"})
    suite.check("非法选法 -> 400", st == 400 and payload.get("error") == "validation")

    suite.section("T7 上传上限与输入校验")
    # 当前 12 张；再传 13 张 -> 总数 25 拒绝
    extra13 = [("photos", f"x{i}.png", png_bytes((i * 10 % 255, 100, 100), 100 + i))
               for i in range(13)]
    st, payload, _ = ad.upload("/api/upload",
                               {"batch_id": str(bid), "readings": [str(i) for i in range(13)]},
                               extra13)
    suite.check("总数将达 25 -> 400", st == 400 and payload.get("error") == "validation",
                f"{st} {str(payload)[:160]}")
    # 再传 12 张 -> 达到 24
    extra12 = [("photos", f"y{i}.png", png_bytes((100, i * 8 % 255, 100), 200 + i))
               for i in range(12)]
    st, payload, _ = ad.upload("/api/upload",
                                {"batch_id": str(bid),
                                 "readings": [str(200 + i) for i in range(12)]}, extra12)
    suite.check("补传 12 张达到上限 24 -> 201", st == 201 and payload.get("added") == 12,
                f"{st} {str(payload)[:160]}")
    s7 = snap(ad)
    suite.check("照片总数=24、剩余容量=0",
                s7["stats"]["photo_count"] == 24 and s7["stats"]["remaining_photo_capacity"] == 0)
    one = [("photos", "one.png", png_bytes((1, 2, 3), 9))]
    st, payload, _ = ad.upload("/api/upload", {"batch_id": str(bid), "readings": ["1"]}, one)
    suite.check("第 25 张 -> 400", st == 400)
    # 非图片
    st, payload, _ = ad.upload("/api/upload", {"batch_id": str(bid), "readings": ["1"]},
                               [("photos", "bad.txt", non_image_bytes())])
    suite.check("非图片文件 -> 400", st == 400 and payload.get("error") == "validation", str(payload)[:120])
    # 小数读数
    st, payload, _ = ad.upload("/api/upload", {"batch_id": str(bid), "readings": ["12.5"]},
                               [("photos", "z.png", png_bytes())])
    suite.check("小数读数 -> 400", st == 400 and "整数" in payload.get("message", ""), str(payload)[:120])
    # 数量不一致：2 个文件只给 1 个读数 -> 400
    st, payload, _ = ad.upload("/api/upload", {"batch_id": str(bid), "readings": ["1"]},
                               [("photos", "a.png", png_bytes()), ("photos", "b.png", png_bytes())])
    suite.check("文件数与读数数不一致 -> 400", st == 400, f"{st} {str(payload)[:120]}")
    # 单次 25 张（独立新应用在 T9 用 test client 验证；live 模式跳过该重型用例）

    suite.section("T8 照片读数更正、删除与媒体")
    s8 = snap(ad)
    # 标定 R0=30/cw 后，读数 0 的照片换算角为 330°
    p_reading0 = next(p for p in s8["photos"] if p["reading"] == 0)
    cur_slot = next(s["angle"] for s in s8["slots"]
                    if s["photo"] and s["photo"]["id"] == p_reading0["id"])
    suite.check("读数 0 的照片当前在 330°（标定平移结果）", cur_slot == 330, str(cur_slot))
    # 更正其读数为 180：cw/ref30 下 angle=(180-30)%360=150
    st, payload, _ = ad.post_json(f"/api/photos/{p_reading0['id']}/reading", {"reading": 180})
    suite.check("读数更正 -> 200", st == 200 and payload.get("ok"), f"{st} {payload}")
    s8b = snap(ad)
    moved = next(p for p in s8b["photos"] if p["id"] == p_reading0["id"])
    suite.check("换算角位变为 150°", moved["angle"] == 150, str(moved["angle"]))
    # 删除一张照片并确认媒体可访问
    victim = s8b["photos"][0]
    media_st, _, media_raw = ad.get(victim["url"])
    suite.check("原图媒体路由 200 且有字节", media_st == 200 and len(media_raw) > 100, str(media_st))
    thumb_st, _, thumb_raw = ad.get(victim["thumb_url"])
    suite.check("缩略图路由 200", thumb_st == 200 and len(thumb_raw) > 50, str(thumb_st))
    st, payload, _ = ad.delete(f"/api/photos/{victim['id']}")
    suite.check("删除照片 -> 200", st == 200 and payload.get("ok"), f"{st} {payload}")
    s8c = snap(ad)
    suite.check("删除后照片数=23", s8c["stats"]["photo_count"] == 23)
    if data_dir:
        up_dir = Path(data_dir) / "uploads"
        gone = not (up_dir / Path(victim["url"]).name).exists()
        suite.check("原图文件已从磁盘删除", gone)

    suite.section("T9 欠拍场景与边界容差（独立数据集）")
    if isinstance(ad, FlaskAdapter):
        import shutil
        d2 = tempfile.mkdtemp(prefix="ring-selftest-sparse-")
        from app import create_app
        app2 = create_app(data_dir=d2)
        ad2 = FlaskAdapter(app2)
        st, payload, _ = ad2.upload(
            "/api/upload",
            {"batch_id": "", "new_batch_name": "稀疏批", "new_ref_reading": "0",
             "new_direction": "cw", "readings": ["0", "10"]},
            [("photos", "a.png", png_bytes((10, 20, 30), 1)),
             ("photos", "b.png", png_bytes((40, 50, 60), 2))],
        )
        suite.check("稀疏集上传 2 张 -> 201", st == 201, str(payload)[:200])
        s9 = snap(ad2)
        suite.check("最大覆盖=2（p@0 守 0°，p@10 排 30° 且差 20° 边界合规）",
                    s9["stats"]["filled"] == 2
                    and slot(s9, 0)["photo"]["reading"] == 0
                    and slot(s9, 30)["photo"]["reading"] == 10
                    and slot(s9, 30)["diff"] == 20,
                    json.dumps([(x["angle"], x["photo"]["reading"] if x["photo"] else None, x["diff"])
                                for x in s9["slots"]], ensure_ascii=False))
        suite.check("欠拍角位数=10，且 120° 等在列",
                    s9["stats"]["missing_count"] == 10
                    and any(m["angle"] == 120 for m in s9["missing"]))
        suite.check("欠拍提示含最近照片角差",
                    any(m["angle"] == 60 and m["nearest"] and m["nearest"]["diff"] is not None
                        for m in s9["missing"]))
        # 确认边界配对 30° <- p@10（差20）应被接受
        p10 = photo_at(s9, 30)["id"]
        v = s9["version"]
        st, payload, _ = ad2.post_json("/api/slots/30/confirm",
                                       {"base_version": v, "photo_id": p10})
        suite.check("边界角差 20° 的确认通过", st == 200, f"{st} {payload}")
        s9b = snap(ad2)
        suite.check("30° 已锁定", slot(s9b, 30)["confirmed"] is True)
        # 把该照片读数改成 100 -> angle100，与 30° 差 70，确认应失效并解除
        st, payload, _ = ad2.post_json(f"/api/photos/{p10}/reading", {"reading": 100})
        suite.check("读数改远后更新成功且失效确认被列出",
                    st == 200 and any(x["slot"] == 30 for x in payload.get("invalidated", [])),
                    str(payload)[:200])
        s9c = snap(ad2)
        suite.check("30° 确认已解除并重排",
                    slot(s9c, 30)["confirmed"] is False
                    and s9c["stats"]["confirmed_count"] == 0)
        # 25 张单次上限
        big = [("photos", f"big{i}.png", png_bytes((i % 255, 120, 120), i)) for i in range(25)]
        st, payload, _ = ad2.upload("/api/upload",
                                    {"batch_id": str(s9c["batches"][0]["id"]),
                                     "readings": [str(i) for i in range(25)]}, big)
        suite.check("单次 25 张 -> 400", st == 400 and payload.get("error") == "validation")
        shutil.rmtree(d2, ignore_errors=True)
    else:
        suite.check("（live 模式跳过独立稀疏数据集与 25 张用例）", True)

    suite.section("T10 无 JS 表单回退与持久化")
    if isinstance(ad, FlaskAdapter) and data_dir:
        code, html = ad.post_form_redirect("/ui/tie-break", {"mode": "angle"}, follow=True)
        suite.check("/ui/tie-break 表单 -> 跟随重定向后首页选中 angle",
                    code == 200 and ("value=\"angle\" checked" in html
                                     or 'name="mode" value="angle" checked' in html),
                    html[:200])
        # 旧版本表单确认 -> 重定向 + flash 错误，排图不变
        before = snap(ad)["version"]
        code, html = ad.post_form_redirect(
            "/ui/slots/0/confirm",
            {"base_version": "1", "photo_id": str(snap(ad)["photos"][0]["id"])}, follow=True)
        suite.check("旧版表单确认被拒并回显提示", code == 200 and "旧页面" in html)
        after = snap(ad)
        suite.check("表单拒绝后排图版本未变", after["version"] == before)

        # 持久化：用同一 DATA_DIR 新建应用（模拟容器重启）
        from app import create_app
        app3 = create_app(data_dir=data_dir)
        ad3 = FlaskAdapter(app3)
        s_restart = snap(ad3)
        suite.check("重启后照片数/版本/选法持久化",
                    s_restart["stats"]["photo_count"] == 23
                    and s_restart["tie_break"] == "angle"
                    and s_restart["version"] == after["version"]
                    and len(s_restart["slots"]) == 12,
                    json.dumps(s_restart["stats"], ensure_ascii=False))
        db_file = Path(data_dir) / "ring.db"
        suite.check("SQLite 文件存在", db_file.exists() and db_file.stat().st_size > 0)
    else:
        suite.check("（live 模式跳过表单/重启持久化用例）", True)


def test_confirm_compliance_guard(suite: Suite) -> None:
    """白盒：直接把一个超 20° 的配对写进 placements，服务层确认必须拒绝并回滚。"""
    suite.section("T3b 确认核对：最新标定合规性守卫（白盒）")
    import shutil
    d = tempfile.mkdtemp(prefix="ring-guard-")
    try:
        from app import create_app
        from app.db import connect
        from app import services

        app = create_app(data_dir=d)
        ad = FlaskAdapter(app)
        st, payload, _ = ad.upload(
            "/api/upload",
            {"batch_id": "", "new_batch_name": "守卫批", "new_ref_reading": "0",
             "new_direction": "cw", "readings": ["0"]},
            [("photos", "a.png", png_bytes((10, 20, 30), 1))],
        )
        suite.check("守卫用例：上传 1 张 -> 201", st == 201, str(payload)[:160])
        s = snap(ad)
        pid = s["photos"][0]["id"]
        v = s["version"]
        db_path = Path(d) / "ring.db"

        # 篡改排图：把照片从 0° 摘除（避开 photo_id 唯一冲突），挂到 120°（角差 120）
        c1 = connect(db_path)
        c1.execute("UPDATE placements SET photo_id=NULL WHERE slot_angle=0")
        c1.execute("UPDATE placements SET photo_id=? WHERE slot_angle=120", (pid,))
        c1.close()

        c2 = connect(db_path)
        raised = None
        try:
            with app.app_context():
                services.confirm_pair(c2, v, 120, pid)
        except services.PairNotCompliantError as exc:
            raised = exc
        except Exception as exc:  # noqa: BLE001
            raised = exc
        suite.check("不合规配对确认抛出 PairNotCompliantError",
                    isinstance(raised, services.PairNotCompliantError), repr(raised))

        c3 = connect(db_path)
        row = c3.execute("SELECT confirmed FROM placements WHERE slot_angle=120").fetchone()
        suite.check("拒绝后 120° 未被标记确认（事务回滚）", row["confirmed"] == 0)
        c3.close()
        c2.close()

        with app.app_context():
            services.rearrange_now(connect(db_path))
        s2 = snap(ad)
        suite.check("守卫后重排恢复：照片回到 0° 且仅占用一个角位",
                    s2["stats"]["filled"] == 1 and slot(s2, 0)["photo"]
                    and slot(s2, 0)["photo"]["id"] == pid
                    and slot(s2, 120)["photo"] is None,
                    json.dumps([(x["angle"], x["photo"]["id"] if x["photo"] else None)
                                for x in s2["slots"]], ensure_ascii=False))
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _sha(data: bytes) -> str:
    import hashlib
    return hashlib.sha256(data).hexdigest()


def test_card_verification(suite: Suite) -> None:
    """卡内原片核对：独立数据集，走真实 /api/verify 路径。"""
    suite.section("T11 卡内原片核对（本批/别批/未找到/改名/同名异图）")
    import shutil
    d = tempfile.mkdtemp(prefix="ring-verify-")
    try:
        from app import create_app
        app = create_app(data_dir=d)
        ad = FlaskAdapter(app)

        blobs = {
            "a0": png_bytes((10, 80, 210), 1),
            "a30": png_bytes((200, 60, 40), 2),
            "a60": png_bytes((40, 190, 90), 3),
            "b10": png_bytes((90, 40, 170), 4),
        }
        st, payload, _ = ad.upload(
            "/api/upload",
            {"batch_id": "", "new_batch_name": "核对批A", "new_ref_reading": "0",
             "new_direction": "cw", "readings": ["0", "30", "60"]},
            [("photos", "a-0.png", blobs["a0"]),
             ("photos", "a-30.png", blobs["a30"]),
             ("photos", "a-60.png", blobs["a60"])],
        )
        suite.check("核对用例：A 批上传 3 张 -> 201", st == 201, str(payload)[:160])
        st, payload, _ = ad.upload(
            "/api/upload",
            {"batch_id": "", "new_batch_name": "核对批B", "new_ref_reading": "0",
             "new_direction": "cw", "readings": ["10"]},
            [("photos", "b-10.png", blobs["b10"])],
        )
        suite.check("核对用例：B 批上传 1 张 -> 201", st == 201, str(payload)[:160])
        s = snap(ad)
        bid_a = next(b["id"] for b in s["batches"] if b["name"] == "核对批A")

        def verify(items, batch_id=None):
            return ad.post_json("/api/verify", {
                "batch_id": batch_id if batch_id is not None else bid_a,
                "items": items,
            })

        suite.check("GET /verify 页面 200 且含核对表单",
                    ad.get("/verify")[0] == 200
                    and b"verify-form" in ad.get("/verify")[2])
        home = ad.get("/")[2].decode("utf-8")
        suite.check("批次入口：首页批次卡片带 /verify?batch_id= 链接",
                    f"/verify?batch_id={bid_a}" in home)

        # 1) 正常：3 张本批已有 + 1 张别批 + 1 张未找到
        st, payload, _ = verify([
            {"filename": "a-0.png", "sha256": _sha(blobs["a0"])},
            {"filename": "a-30.png", "sha256": _sha(blobs["a30"])},
            {"filename": "a-60.png", "sha256": _sha(blobs["a60"])},
            {"filename": "b-10.png", "sha256": _sha(blobs["b10"])},
            {"filename": "ghost.png", "sha256": "0" * 64},
        ])
        suite.check("核对 -> 200", st == 200 and payload and payload.get("ok"), str(payload)[:160])
        res = payload["result"]
        suite.check("计数：本批3 / 别批1 / 未找到1、未齐全",
                    res["counts"]["in_batch"] == 3
                    and res["counts"]["other_batch"] == 1
                    and res["counts"]["missing"] == 1
                    and res["complete"] is False
                    and res["stale"] is False,
                    json.dumps(res["counts"], ensure_ascii=False))
        by_name = {i["filename"]: i for i in res["items"]}
        suite.check("别批照片列出所在批次名",
                    by_name["b-10.png"]["status"] == "other_batch"
                    and by_name["b-10.png"]["other_batches"][0]["name"] == "核对批B",
                    json.dumps(by_name["b-10.png"]["other_batches"], ensure_ascii=False))
        suite.check("未找到照片状态为 missing",
                    by_name["ghost.png"]["status"] == "missing")

        # 2) 改名仍能认出：文件名不同、内容一致 -> in_batch + renamed
        st, payload, _ = verify([
            {"filename": "renamed-30.png", "sha256": _sha(blobs["a30"])},
        ])
        suite.check("改名识别为已核对的别名", st == 200)
        item = payload["result"]["items"][0]
        suite.check("改名照片仍判为本批已有且标记 renamed",
                    item["status"] == "in_batch" and item["renamed"] is True,
                    json.dumps(item, ensure_ascii=False)[:200])

        # 3) 同名异图：库内有同名 a-0.png 但内容不同；卡上内容命中的是 a-60 的图
        st, payload, _ = verify([
            {"filename": "a-0.png", "sha256": _sha(blobs["a60"])},
        ])
        suite.check("同名异图请求 200", st == 200)
        item = payload["result"]["items"][0]
        suite.check("同名异图被检出并列出冲突记录",
                    len(item["same_name_conflicts"]) >= 1
                    and item["same_name_conflicts"][0]["original_name"] == "a-0.png",
                    json.dumps(item["same_name_conflicts"], ensure_ascii=False))
        suite.check("同名异图仍按内容命中 a-60（本批已有）",
                    item["status"] == "in_batch")

        # 3b) 同名异图 + 内容未登记：库内 a-0.png 内容不同，卡上同名却是未登记内容
        st, payload, _ = verify([
            {"filename": "a-0.png", "sha256": _sha(b"unregistered-content")},
        ])
        item = payload["result"]["items"][0]
        suite.check("同名但内容未登记 -> 未找到 + 同名异图提示",
                    item["status"] == "missing"
                    and len(item["same_name_conflicts"]) >= 1,
                    json.dumps(item, ensure_ascii=False)[:200])

        # 4) 只有每张在目标批次核对成功才齐全
        st, payload, _ = verify([
            {"filename": "a-0.png", "sha256": _sha(blobs["a0"])},
            {"filename": "a-30.png", "sha256": _sha(blobs["a30"])},
            {"filename": "a-60.png", "sha256": _sha(blobs["a60"])},
        ])
        suite.check("3 张全部本批已有 -> complete=True",
                    payload["result"]["complete"] is True
                    and payload["result"]["counts"]["in_batch"] == 3)
        st, payload, _ = verify([
            {"filename": "a-0.png", "sha256": _sha(blobs["a0"])},
            {"filename": "b-10.png", "sha256": _sha(blobs["b10"])},
        ])
        suite.check("混入一张别批 -> 不显示齐全（即使别的都命中）",
                    payload["result"]["complete"] is False)

        # 5) 错批：以 B 批为目标核对 A 批 3 张 -> 全部仅在别批
        s = snap(ad)
        bid_b = next(b["id"] for b in s["batches"] if b["name"] == "核对批B")
        st, payload, _ = verify([
            {"filename": "a-0.png", "sha256": _sha(blobs["a0"])},
            {"filename": "a-30.png", "sha256": _sha(blobs["a30"])},
        ], batch_id=bid_b)
        suite.check("错批：全部 other_batch 且列出核对批A",
                    payload["result"]["counts"]["in_batch"] == 0
                    and payload["result"]["counts"]["other_batch"] == 2
                    and all(b["name"] == "核对批A"
                            for i in payload["result"]["items"]
                            for b in i["other_batches"])
                    and payload["result"]["complete"] is False)

        # 6) 已登记但原片读不到：磁盘文件被删掉后不能算作已有
        s = snap(ad)
        victim = next(p for p in s["photos"] if p["original_name"] == "a-30.png")
        stored = Path(victim["url"]).name
        (Path(d) / "uploads" / stored).unlink()
        st, payload, _ = verify([
            {"filename": "a-30.png", "sha256": _sha(blobs["a30"])},
        ])
        suite.check("原片读不到的登记记录：判为库里未找到",
                    st == 200 and payload["result"]["items"][0]["status"] == "missing",
                    json.dumps(payload["result"]["items"][0], ensure_ascii=False)[:240])
        suite.check("并报告库内读不到记录数",
                    payload["result"]["library"]["unreadable"] == 1
                    and payload["result"]["counts"]["unreadable_registered"] == 1)
        suite.check("读不到时即使其余命中也不齐全",
                    payload["result"]["complete"] is False)
        # 同名异图提示也同样不该把读不到的记录当作内容命中
        st, payload, _ = verify([
            {"filename": "a-30.png", "sha256": "1" * 64},
        ])
        item = payload["result"]["items"][0]
        suite.check("同名但原片读不到时提示 same_name_unreadable",
                    len(item["same_name_unreadable"]) >= 1
                    and item["status"] == "missing",
                    json.dumps(item, ensure_ascii=False)[:200])

        # 7) 核对中删图 -> 结果标 stale，且被删照片不再算已有
        s = snap(ad)
        live = next(p for p in s["photos"] if p["original_name"] == "a-0.png")
        before_version = s["version"]
        # 先成功核对一次作为基线
        st, payload0, _ = verify([
            {"filename": "a-0.png", "sha256": _sha(blobs["a0"])},
        ])
        base_result = payload0["result"]
        suite.check("删图前基线：a-0 本批已有、非过期",
                    base_result["items"][0]["status"] == "in_batch"
                    and base_result["stale"] is False)
        # 模拟“核对正在读取时另一请求删除了该照片”：
        # 服务层在哈希后复核当前库，删除后复核即可看到记录消失
        from app import verification as vmod
        original_hash = vmod._hash_stored_file

        def hash_with_concurrent_delete(stored_name):
            digest = original_hash(stored_name)
            # 第一次读取完成后，模拟另一请求删除照片
            if stored_name and not hash_with_concurrent_delete.done:
                hash_with_concurrent_delete.done = True
                ad.delete(f"/api/photos/{live['id']}")
            return digest
        hash_with_concurrent_delete.done = False

        try:
            with app.app_context():
                from app.db import connect
                c = connect(Path(d) / "ring.db")
                try:
                    orig = vmod._hash_stored_file
                    vmod._hash_stored_file = hash_with_concurrent_delete
                    result = vmod.verify_against_library(c, bid_a, [
                        {"filename": "a-0.png", "sha256": _sha(blobs["a0"])},
                    ])
                finally:
                    vmod._hash_stored_file = orig
                    c.close()
            suite.check("核对中删图：结果被标记过期",
                        result["stale"] is True
                        and result["basis_version"] != result["current_version"],
                        json.dumps({"basis": result["basis_version"],
                                    "current": result["current_version"]}))
            suite.check("核对中删图：被删照片不再判为已有",
                        result["items"][0]["status"] == "missing"
                        and result["complete"] is False,
                        json.dumps(result["items"][0], ensure_ascii=False)[:200])
        finally:
            vmod._hash_stored_file = original_hash

        # 8) 一键再查：沿用同一批已选（同一批 SHA）重核，删除已生效 -> 仍未找到且不再过期
        st, payload, _ = verify([
            {"filename": "a-0.png", "sha256": _sha(blobs["a0"])},
            {"filename": "a-60.png", "sha256": _sha(blobs["a60"])},
        ])
        suite.check("再查：已删照片仍未找到、未删照片本批已有、结果不再过期",
                    st == 200
                    and payload["result"]["stale"] is False
                    and payload["result"]["items"][0]["status"] == "missing"
                    and payload["result"]["items"][1]["status"] == "in_batch"
                    and payload["result"]["complete"] is False,
                    json.dumps(payload["result"]["counts"], ensure_ascii=False))

        # 9) 核对前后上传/删除照常办理：核对期间新增照片后结果过期，再查即计入
        s = snap(ad)
        new_blob = png_bytes((31, 120, 65), 5)
        st, payload, _ = ad.upload(
            "/api/upload",
            {"batch_id": str(bid_a), "readings": ["90"]},
            [("photos", "a-90.png", new_blob)])
        suite.check("核对页可用期间上传照常 201", st == 201, str(payload)[:120])
        st, payload, _ = verify([
            {"filename": "a-90.png", "sha256": _sha(new_blob)},
        ])
        suite.check("新上传照片可被核到本批已有",
                    payload["result"]["items"][0]["status"] == "in_batch"
                    and payload["result"]["stale"] is False)

        # 10) 参数校验
        st, payload, _ = verify([])
        suite.check("空 items -> 400", st == 400 and payload.get("error") == "validation")
        st, payload, _ = verify([{"filename": "x.png", "sha256": "nothex"}])
        suite.check("非法 SHA -> 400", st == 400)
        st, payload, _ = verify([{"filename": "x.png", "sha256": _sha(b"x")}], batch_id=999)
        suite.check("目标批次不存在 -> 404", st == 404 and payload.get("error") == "not_found")
        too_many = [{"filename": f"p{i}.png", "sha256": _sha(bytes([i]))} for i in range(25)]
        st, payload, _ = verify(too_many)
        suite.check("超过 24 张 -> 400", st == 400)
        # 起点地址不泄露原片：服务端接口只读不写入库与磁盘
        s_before = snap(ad)
        verify([{"filename": "a-60.png", "sha256": _sha(blobs["a60"])}])
        s_after = snap(ad)
        suite.check("核对为只读：照片数与版本都不变",
                    s_after["stats"]["photo_count"] == s_before["stats"]["photo_count"]
                    and s_after["version"] == s_before["version"])
    finally:
        shutil.rmtree(d, ignore_errors=True)


def main() -> int:
    live_url = None
    if "--live" in sys.argv:
        i = sys.argv.index("--live")
        live_url = sys.argv[i + 1] if i + 1 < len(sys.argv) else "http://127.0.0.1:8000"

    suite = Suite()
    test_geometry_and_solver(suite)

    if live_url:
        print(f"\n# 真实服务器模式：{live_url}")
        # 等待健康检查
        for _ in range(30):
            try:
                with urllib.request.urlopen(live_url.rstrip("/") + "/healthz", timeout=3) as r:
                    if r.status == 200:
                        break
            except Exception:
                import time; time.sleep(1)
        ad = LiveAdapter(live_url)
        test_end_to_end(suite, ad, None)
    else:
        data_dir = tempfile.mkdtemp(prefix="ring-selftest-main-")
        print(f"\n# 进程内模式，DATA_DIR={data_dir}")
        from app import create_app
        app = create_app(data_dir=data_dir)
        ad = FlaskAdapter(app)
        test_end_to_end(suite, ad, data_dir)
        test_confirm_compliance_guard(suite)
        test_card_verification(suite)

    ok = suite.summarize()
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
