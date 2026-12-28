"""网页端（含 kiosk、剪耳判定）的回归测试：不碰摄像头，也不依赖 onnxruntime。"""

from __future__ import annotations

import importlib.util
import json
import threading
import urllib.request
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "pi_phone_demo.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("pi_phone_demo_page", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@contextmanager
def _running(module):
    """起一个只服务页面的 HTTP 服务，端口交给系统分配。"""
    with module.STATE_LOCK:
        module.STATE.update(
            label="cat",
            p_cat=0.93,
            fps=3.0,
            frames=12,
            luma=120.0,
            verdict="notched",
            p_notch=0.91,
            notched=True,
            ear_enabled=True,
        )
    server = ThreadingHTTPServer(("127.0.0.1", 0), module.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _get(url: str):
    with urllib.request.urlopen(url, timeout=5) as resp:
        return resp.status, resp.headers.get("Content-Type", ""), resp.read()


def test_kiosk_page_has_fullscreen_layout():
    module = _load_module()
    with _running(module) as base:
        status, content_type, body = _get(base + "/kiosk")
    text = body.decode("utf-8")
    assert status == 200
    assert "text/html" in content_type
    assert "body.kiosk" in text
    assert 'id="kstatus"' in text
    assert 'id="neuPill"' in text


def test_kiosk_query_param_and_stats():
    module = _load_module()
    with _running(module) as base:
        status, _, _ = _get(base + "/?kiosk=1")
        assert status == 200
        status, content_type, body = _get(base + "/stats")
    data = json.loads(body)
    assert status == 200
    assert "application/json" in content_type
    assert data["label"] == "cat"
    assert data["p_cat"] == 0.93
    assert data["verdict"] == "notched"
    assert data["p_notch"] == 0.91
    assert data["notched"] is True
    assert data["ear_enabled"] is True


def test_classify_notch_boundaries():
    module = _load_module()
    # 阈值 0.58、带宽 0.12：>0.70 已剪耳，<0.46 未剪耳，中间不确定
    assert module.classify_notch(0.71, 0.58, 0.12) == "notched"
    assert module.classify_notch(0.70, 0.58, 0.12) == "uncertain"
    assert module.classify_notch(0.58, 0.58, 0.12) == "uncertain"
    assert module.classify_notch(0.46, 0.58, 0.12) == "uncertain"
    assert module.classify_notch(0.45, 0.58, 0.12) == "intact"


def test_crop_box_center_square():
    module = _load_module()
    assert module.crop_box(640, 480, 1.0) == (0, 0, 640, 480)
    x0, y0, x1, y1 = module.crop_box(640, 480, 0.5)
    assert x1 - x0 == 240 and y1 - y0 == 240
    assert (x0 + x1) // 2 == 320 and (y0 + y1) // 2 == 240


def test_annotate_returns_frame_with_verdict():
    module = _load_module()
    rgb = np.zeros((480, 640, 3), dtype=np.uint8)
    img = module.annotate(
        rgb,
        label="cat",
        p_cat=0.97,
        fps=1.2,
        verdict="notched",
        p_notch=0.91,
        notch_threshold=0.58,
        notch_band=0.12,
    )
    assert img.size == (640, 480)
    assert img.mode == "RGB"


def test_page_polls_stats_and_guards_single_frame_request():
    """页面不能每 250ms 无条件拉整帧：改成 frames 变化才拉，且在途只留一个请求。"""
    module = _load_module()
    assert "setInterval(pull" not in module.PAGE
    assert "if (pulling) return;" in module.PAGE
    assert "d.frames !== lastFrames" in module.PAGE
    assert "AbortController" in module.PAGE


def test_page_has_cloud_review_controls():
    module = _load_module()
    assert 'id="cloudPill"' in module.PAGE
    assert 'id="cloudBtn"' in module.PAGE
    assert "/cloud/analyze" in module.PAGE
    assert "cloudNow()" in module.PAGE


def test_cloud_hud_text_formats_states():
    module = _load_module()
    assert module.cloud_hud_text(None) is None
    assert module.cloud_hud_text({"ok": False, "error": "timeout"}) == "云端：暂不可用"
    t = module.cloud_hud_text(
        {"ok": True, "identity": "咪咪", "confidence": 0.95,
         "description": "一只橘白相间的长毛猫正趴在花盆旁边晒太阳，画面左侧还有一个空碗"}
    )
    assert t.startswith("云端复核：咪咪 0.95")
    assert "…" in t  # 过长描述会被截断，避免 HUD 溢出
    assert module.cloud_hud_text(
        {"ok": True, "identity": "none", "confidence": 0.8, "description": ""}
    ).startswith("云端复核：不在档案")


def test_annotate_with_cloud_line_keeps_size():
    module = _load_module()
    rgb = np.zeros((480, 640, 3), dtype=np.uint8)
    img = module.annotate(
        rgb, label="cat", p_cat=0.97, fps=1.2, verdict="notched", p_notch=0.91,
        notch_threshold=0.58, notch_band=0.12, cloud="云端复核：咪咪 0.95 ｜ 一只橘白猫",
    )
    assert img.size == (640, 480) and img.mode == "RGB"


def test_stats_includes_cloud_and_route_fails_closed_without_backend():
    module = _load_module()
    with _running(module) as base:
        _, _, body = _get(base + "/stats")
        data = json.loads(body)
        assert "cloud" in data
        req = urllib.request.Request(base + "/cloud/analyze", data=b"", method="POST")
        try:
            urllib.request.urlopen(req, timeout=5)
            raise AssertionError("未启用云端时应返回 503")
        except urllib.error.HTTPError as exc:
            assert exc.code == 503


def test_page_has_register_controls():
    module = _load_module()
    assert 'id="regBox"' in module.PAGE
    assert 'id="regName"' in module.PAGE
    assert "/cat/register" in module.PAGE
    assert "registerCat()" in module.PAGE


def test_register_route_fails_closed_without_gallery():
    module = _load_module()
    with _running(module) as base:
        req = urllib.request.Request(
            base + "/cat/register", data=json.dumps({"name": "小白"}).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            urllib.request.urlopen(req, timeout=5)
            raise AssertionError("未启用档案库时应返回 503")
        except urllib.error.HTTPError as exc:
            assert exc.code == 503


def test_register_route_adds_new_cat_from_current_roi():
    from PIL import Image

    module = _load_module()

    class _FakeGallery:
        def __init__(self):
            self.entries = [{"cat_id": 1, "name": "咪咪", "color": "橘白相间"}]
            self.added = None

        def add_images(self, cat_id, name, images, meta=None, ref_image=None):
            self.added = (cat_id, name, len(images), meta, ref_image)
            e = {"cat_id": cat_id, "name": name, "color": (meta or {}).get("color", ""), "samples": len(images)}
            self.entries.append(e)
            return e

        def ref_images(self):
            return []

        def match(self, roi):
            return {"decision": "matched", "cat_id": 2, "name": "小白", "similarity": 0.99, "top": []}

    fake = _FakeGallery()
    module.GALLERY["gallery"] = fake
    module.GALLERY["samples"] = 1  # 单帧模式：验证接口基本流程；多帧采样另有用例
    with _running(module) as base:
        with module.STATE_LOCK:
            module.STATE["roi"] = Image.new("RGB", (64, 64), (255, 255, 255))
            module.STATE["identity"] = {"decision": "unknown", "color_label": "Solid", "similarity": 0.56}
        req = urllib.request.Request(
            base + "/cat/register", data=json.dumps({"name": " 小白 "}).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            d = json.loads(resp.read())
        assert d["ok"] and d["cat"]["cat_id"] == 2 and d["cat"]["name"] == "小白"
        assert d["cat"]["color"] == "纯色" and d["gallery_total"] == 2
        assert fake.added == (2, "小白", 1, {"color": "纯色"}, None)
        assert module.STATE["identity"]["decision"] == "matched"

        # 没填名字 -> 400；画面没猫 -> 409
        for payload, code in (({}, 400), ({"name": "x"}, 409)):
            if code == 409:
                with module.STATE_LOCK:
                    module.STATE["label"] = "notcat"
                    module.STATE["roi"] = None
            req = urllib.request.Request(
                base + "/cat/register", data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST",
            )
            try:
                urllib.request.urlopen(req, timeout=5)
                raise AssertionError(f"应返回 {code}")
            except urllib.error.HTTPError as exc:
                assert exc.code == code


def test_register_collects_multiple_frames_and_averages():
    """默认 3 帧建档：第 1 帧来自当前画面，推理线程再采 2 帧，3 帧一起交给 add_images。"""
    import time

    from PIL import Image

    module = _load_module()

    class _FakeGallery:
        def __init__(self):
            self.entries = [{"cat_id": 1, "name": "咪咪", "color": "橘白相间"}]
            self.added = None

        def add_images(self, cat_id, name, images, meta=None, ref_image=None):
            self.added = (cat_id, name, len(images), meta, ref_image)
            e = {"cat_id": cat_id, "name": name, "color": (meta or {}).get("color", ""), "samples": len(images)}
            self.entries.append(e)
            return e

        def ref_images(self):
            return []

        def match(self, roi):
            return {"decision": "matched", "cat_id": 2, "name": "小白", "similarity": 0.99, "top": []}

    fake = _FakeGallery()
    module.GALLERY["gallery"] = fake
    module.GALLERY["samples"] = 3
    with _running(module) as base:
        with module.STATE_LOCK:
            module.STATE["roi"] = Image.new("RGB", (64, 64), (255, 255, 255))
            module.STATE["identity"] = {"decision": "unknown", "color_label": "Solid", "similarity": 0.56}
        result = {}

        def _post():
            req = urllib.request.Request(
                base + "/cat/register", data=json.dumps({"name": "小白"}).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                result.update(json.loads(resp.read()))

        t = threading.Thread(target=_post)
        t.start()
        # 等接口把 pending 建好，再模拟推理线程送来第 2、3 帧
        deadline = time.time() + 5
        while time.time() < deadline:
            with module.REGISTER_COND:
                if module.GALLERY.get("pending"):
                    break
            time.sleep(0.05)
        _, _, body = _get(base + "/stats")
        reg = json.loads(body)["register"]
        assert reg["progress"] == 1 and reg["target"] == 3
        module.collect_register_sample(Image.new("RGB", (64, 64), (250, 250, 250)))
        module.collect_register_sample(Image.new("RGB", (64, 64), (245, 245, 245)))
        t.join(timeout=10)
        assert not t.is_alive() and result.get("ok"), result
        assert result["cat"]["samples"] == 3 and result["gallery_total"] == 2
        assert fake.added[0] == 2 and fake.added[1] == "小白" and fake.added[2] == 3
        # 完成后 /stats 的 register 清空，下一次可继续建档
        _, _, body = _get(base + "/stats")
        assert json.loads(body)["register"] is None
        assert module.GALLERY.get("pending") is None


def test_page_has_history_panel_and_route(tmp_path):
    module = _load_module()
    assert 'id="histWrap"' in module.PAGE and 'id="histToday"' in module.PAGE
    assert "/history" in module.PAGE and "refreshHistory()" in module.PAGE

    from modules.history import CatHistory

    h = CatHistory(tmp_path / "hist.json", cooldown=0)
    h.record("咪咪", 1, 0.95, color="橘白相间", notched="intact", decision="matched")
    module.HISTORY["history"] = h
    with _running(module) as base:
        _, _, body = _get(base + "/history?limit=5")
        d = json.loads(body)
        assert d["ok"] and d["today"]["events"] == 1
        assert d["today"]["cats"][0]["name"] == "咪咪"
        assert d["recent"][0]["name"] == "咪咪"
        # 推理线程的 record_visit 把 identity 归一成历史条目（花色 Solid -> 纯色）
        module.record_visit(
            {"name": "小黑", "cat_id": 2, "similarity": 0.9, "color_label": "Solid", "decision": "matched"},
            "notched",
        )
        _, _, body = _get(base + "/history")
        d = json.loads(body)
        assert d["today"]["events"] == 2
        assert d["recent"][0]["name"] == "小黑" and d["recent"][0]["color"] == "纯色"
        assert d["recent"][0]["notched"] == "notched"


def test_history_route_without_history_enabled():
    module = _load_module()
    with _running(module) as base:
        _, _, body = _get(base + "/history")
        assert json.loads(body)["ok"] is False


def test_stats_reports_node_temp():
    """/stats 带树莓派节点温度 temp_c（读不到为 None），供直播页显示实测温度。"""
    module = _load_module()
    with _running(module) as base:
        status, _, body = _get(base + "/stats")
        assert status == 200
        d = json.loads(body)
        assert "temp_c" in d
        assert d["temp_c"] is None or isinstance(d["temp_c"], (int, float))


def test_stats_reports_bbox_for_live_overlay():
    """/stats 带 bbox（[x,y,w,h] 原图坐标）与 frame_size，直播页据此在画面上画识别框。"""
    module = _load_module()
    with _running(module) as base:
        with module.STATE_LOCK:
            module.STATE["bbox"] = [120, 80, 200, 180]
            module.STATE["frame_size"] = [640, 480]
        status, _, body = _get(base + "/stats")
        assert status == 200
        d = json.loads(body)
        assert d["bbox"] == [120, 80, 200, 180]
        assert d["frame_size"] == [640, 480]

    # 没检测到猫时 bbox 为 None（页面隐藏识别框）
    with _running(module) as base:
        with module.STATE_LOCK:
            module.STATE["bbox"] = None
        _, _, body = _get(base + "/stats")
        assert json.loads(body)["bbox"] is None


def test_infer_loop_paces_from_iteration_start():
    """--fps 限速要按整轮计时，否则推理耗时会叠加到周期上（实测 --fps 1 只有 0.53Hz）。"""
    src = SCRIPT.read_text(encoding="utf-8")
    assert "iter_start = time.perf_counter()" in src
    assert "time.sleep(max(0.0, args.interval - (time.perf_counter() - iter_start)))" in src
    # 摄像头服务默认用 320 检测模型：0.30s/帧，比 640 版快约 3.7 倍
    unit = (ROOT / "deploy" / "catvision-camera.service").read_text(encoding="utf-8")
    assert "--detector-model models/yolov8n_320.onnx" in unit
