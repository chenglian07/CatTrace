"""直播代理单测：配置开关、MJPEG 转发、快照优先/兜底、状态代理。"""

from __future__ import annotations

import urllib.error

import pytest
from flask import Flask

import live_proxy

JPEG = b"\xff\xd8\xfffake-jpeg\xff\xd9"


class FakeUpstream:
    def __init__(self, chunks: list[bytes], content_type: str = "image/jpeg") -> None:
        self.chunks = chunks
        self.headers = {"Content-Type": content_type}
        self.closed = False
        self.read1_called = False

    def read(self, _size: int = -1) -> bytes:
        return self.chunks.pop(0) if self.chunks else b""

    def read1(self, _size: int = -1) -> bytes:
        self.read1_called = True
        return self.read(_size)

    def close(self) -> None:
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> None:
        self.close()


@pytest.fixture()
def client():
    app = Flask(__name__)
    live_proxy.register(app)
    app.testing = True
    return app.test_client()


def test_info_disabled_without_url(client, monkeypatch) -> None:
    monkeypatch.delenv("CATTRACE_LIVE_URL", raising=False)
    monkeypatch.delenv("CATTRACE_LIVE_STATS", raising=False)

    response = client.get("/api/live/info")
    body = response.get_json()

    assert response.status_code == 200
    assert body["enabled"] is False
    assert body["stream_url"] is None


def test_info_lists_configured_endpoints(client, monkeypatch) -> None:
    monkeypatch.setenv("CATTRACE_LIVE_URL", "http://pi/stream")
    monkeypatch.setenv("CATTRACE_LIVE_STATS", "http://pi/stats")
    monkeypatch.setenv("CATTRACE_LIVE_SNAPSHOT", "http://pi/snapshot.jpg")

    body = client.get("/api/live/info").get_json()

    assert body == {
        "ok": True,
        "enabled": True,
        "stream_url": "/api/live/stream",
        "snapshot_url": "/api/live/snapshot",
        "stats_url": "/api/live/stats",
        "history_url": "/api/live/history",  # 由 /stats、/stream 同主机自动推导 /history
        "register_url": "/api/live/register",  # 同理由摄像头节点推导 /cat/register
    }


def test_stream_passes_upstream_bytes(client, monkeypatch) -> None:
    monkeypatch.setenv("CATTRACE_LIVE_URL", "http://pi/stream")
    upstream = FakeUpstream([b"frame-1", b"frame-2"], "multipart/x-mixed-replace")
    monkeypatch.setattr(live_proxy, "_open", lambda _url: upstream)

    response = client.get("/api/live/stream")

    assert response.status_code == 200
    assert response.data == b"frame-1frame-2"
    assert response.content_type.startswith("multipart/x-mixed-replace")
    assert upstream.read1_called


def test_snapshot_prefers_single_frame_endpoint(client, monkeypatch) -> None:
    monkeypatch.setenv("CATTRACE_LIVE_URL", "http://pi/stream")
    monkeypatch.setenv("CATTRACE_LIVE_SNAPSHOT", "http://pi/snapshot.jpg")
    called: list[str] = []

    def fake_open(url: str) -> FakeUpstream:
        called.append(url)
        return FakeUpstream([b"header" + JPEG + b"trailer"])

    monkeypatch.setattr(live_proxy, "_open", fake_open)

    response = client.get("/api/live/snapshot")

    assert response.status_code == 200
    assert response.data == JPEG
    assert called == ["http://pi/snapshot.jpg"]


def test_snapshot_falls_back_to_stream(client, monkeypatch) -> None:
    monkeypatch.setenv("CATTRACE_LIVE_URL", "http://pi/stream")
    monkeypatch.setenv("CATTRACE_LIVE_SNAPSHOT", "http://pi/snapshot.jpg")

    def fake_open(url: str) -> FakeUpstream:
        if url.endswith("snapshot.jpg"):
            raise urllib.error.URLError("snapshot unavailable")
        return FakeUpstream([b"prefix" + JPEG[:3], JPEG[3:]])

    monkeypatch.setattr(live_proxy, "_open", fake_open)

    response = client.get("/api/live/snapshot")

    assert response.status_code == 200
    assert response.data == JPEG


def test_stats_proxies_valid_json(client, monkeypatch) -> None:
    monkeypatch.setenv("CATTRACE_LIVE_URL", "http://pi/stream")
    monkeypatch.setenv("CATTRACE_LIVE_STATS", "http://pi/stats")
    monkeypatch.setattr(
        live_proxy,
        "_open",
        lambda _url: FakeUpstream([b'{"label":"cat","p_cat":0.9,"fps":2.1}'], "application/json"),
    )

    response = client.get("/api/live/stats")

    assert response.status_code == 200
    assert response.get_json()["label"] == "cat"
    assert response.content_type == "application/json"


def test_stats_rejects_invalid_json(client, monkeypatch) -> None:
    monkeypatch.setenv("CATTRACE_LIVE_STATS", "http://pi/stats")
    monkeypatch.setattr(live_proxy, "_open", lambda _url: FakeUpstream([b"not-json"], "text/plain"))

    response = client.get("/api/live/stats")

    assert response.status_code == 503
    assert response.get_json()["ok"] is False


def test_history_derives_from_stream_and_proxies_json(client, monkeypatch) -> None:
    monkeypatch.setenv("CATTRACE_LIVE_URL", "http://pi/stream")
    monkeypatch.delenv("CATTRACE_LIVE_STATS", raising=False)
    monkeypatch.delenv("CATTRACE_LIVE_HISTORY", raising=False)
    seen = {}

    def fake_open(url):
        seen["url"] = url
        return FakeUpstream(
            [b'{"ok":true,"today":{"events":2,"cat_count":1,"cats":[]},"recent":[]}'],
            "application/json",
        )

    monkeypatch.setattr(live_proxy, "_open", fake_open)

    body = client.get("/api/live/info").get_json()
    assert body["history_url"] == "/api/live/history"

    response = client.get("/api/live/history")
    assert response.status_code == 200
    assert response.get_json()["today"]["events"] == 2
    assert seen["url"] == "http://pi/history?limit=20"


def test_history_explicit_env_and_fail_closed(client, monkeypatch) -> None:
    monkeypatch.setenv("CATTRACE_LIVE_URL", "http://pi/stream")
    monkeypatch.setenv("CATTRACE_LIVE_HISTORY", "http://other/history")
    monkeypatch.setattr(live_proxy, "_open", lambda _url: FakeUpstream([b'{"ok":false,"error":"off"}'], "application/json"))
    response = client.get("/api/live/history")
    assert response.status_code == 503 and response.get_json()["ok"] is False

    monkeypatch.delenv("CATTRACE_LIVE_HISTORY", raising=False)
    monkeypatch.setenv("CATTRACE_LIVE_URL", "http://pi/cam")
    monkeypatch.delenv("CATTRACE_LIVE_STATS", raising=False)
    body = client.get("/api/live/info").get_json()
    assert body["history_url"] is None
    assert client.get("/api/live/history").status_code == 503


class FakeRegisterResponse:
    """只实现 /cat/register 转发用到的 read / 上下文管理。"""

    def __init__(self, body: bytes, status: int = 200) -> None:
        self._body = body
        self.status = status

    def read(self, _size: int = -1) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> None:
        pass


def test_register_forwards_name_to_camera(client, monkeypatch) -> None:
    """POST /api/live/register 把名字转发到树莓派 /cat/register，并透传建档结果。"""
    import json

    monkeypatch.setenv("CATTRACE_LIVE_URL", "http://pi/stream")
    monkeypatch.setenv("CATTRACE_LIVE_STATS", "http://pi/stats")
    monkeypatch.delenv("CATTRACE_LIVE_REGISTER", raising=False)
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["url"] = req.full_url
        seen["method"] = req.get_method()
        seen["data"] = json.loads(req.data.decode("utf-8"))
        seen["timeout"] = timeout
        return FakeRegisterResponse(json.dumps({"ok": True, "name": "小橘", "cat_id": 8}).encode("utf-8"))

    monkeypatch.setattr(live_proxy.urllib.request, "urlopen", fake_urlopen)

    response = client.post("/api/live/register", json={"name": "  小橘  "})

    assert response.status_code == 200
    assert response.get_json() == {"ok": True, "name": "小橘", "cat_id": 8}
    assert seen == {
        "url": "http://pi/cat/register",
        "method": "POST",
        "data": {"name": "小橘"},
        "timeout": 50,  # 树莓派采样最多阻塞 35s(+保存 10s)，代理读超时要更宽
    }


def test_register_passes_through_camera_error_status(client, monkeypatch) -> None:
    """树莓派 409（当前画面没有猫）等失败要原样带回状态码和中文原因。"""
    import io
    import json

    monkeypatch.setenv("CATTRACE_LIVE_STATS", "http://pi/stats")
    body = json.dumps({"ok": False, "error": "当前画面没有判定到猫，先把猫正对镜头再点登记"}).encode("utf-8")

    def fake_urlopen(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 409, "Conflict", None, io.BytesIO(body))

    monkeypatch.setattr(live_proxy.urllib.request, "urlopen", fake_urlopen)

    response = client.post("/api/live/register", json={"name": "小橘"})

    assert response.status_code == 409
    assert response.get_json()["ok"] is False
    assert "没有判定到猫" in response.get_json()["error"]


def test_register_validates_name_and_fails_closed(client, monkeypatch) -> None:
    monkeypatch.setenv("CATTRACE_LIVE_URL", "http://pi/stream")
    monkeypatch.setenv("CATTRACE_LIVE_STATS", "http://pi/stats")
    called = []
    monkeypatch.setattr(live_proxy.urllib.request, "urlopen", lambda *a, **k: called.append(1))

    assert client.post("/api/live/register", json={"name": "   "}).status_code == 400
    assert client.post("/api/live/register", data="not-json", content_type="text/plain").status_code == 400
    assert called == []  # 名字为空直接拒绝，不打到树莓派

    monkeypatch.delenv("CATTRACE_LIVE_STATS", raising=False)
    monkeypatch.delenv("CATTRACE_LIVE_URL", raising=False)
    monkeypatch.delenv("CATTRACE_LIVE_REGISTER", raising=False)
    response = client.post("/api/live/register", json={"name": "小橘"})
    assert response.status_code == 503 and response.get_json()["ok"] is False
    assert client.get("/api/live/info").get_json()["register_url"] is None


def test_live_page_has_register_button_for_unknown():
    """识别历史里的陌生猫记录要有「给它建档」入口，且今日概览区分档案猫与陌生猫。"""
    from pathlib import Path

    html = (Path(__file__).resolve().parents[1] / "templates" / "live.html").read_text(encoding="utf-8")
    assert 'data-reg="1"' in html and "function startRegister()" in html
    assert "info.register_url" in html and "d.register" in html
    assert 'id="aiTodayUnknown"' in html and "known_cat_count" in html and "unknown_events" in html


def test_live_page_has_detect_overlay():
    """直播页在真实画面上叠加识别框（名字/相似度），并随窗口缩放重算位置。"""
    from pathlib import Path

    html = (Path(__file__).resolve().parents[1] / "templates" / "live.html").read_text(encoding="utf-8")
    assert 'id="detectLayer"' in html and 'id="detectBox"' in html and 'id="detectLabel"' in html
    assert "function renderDetectOverlay()" in html
    assert "d.frame_size" in html and "d.bbox" in html
    assert "COLOR_LABEL_CN" in html


def test_live_page_js_element_refs_exist():
    """页面脚本里 $('xxx') 引用的元素都必须在 HTML 中存在，否则 init 会中途抛错，直播与识别都不启动。"""
    import re
    from pathlib import Path

    html = (Path(__file__).resolve().parents[1] / "templates" / "live.html").read_text(encoding="utf-8")
    ids = set(re.findall(r'id="([^"]+)"', html))
    refs = set(re.findall(r"\$\('([^']+)'\)", html))
    assert refs, "应能从页面脚本中提取到元素引用"
    assert sorted(r for r in refs if r not in ids) == []
    # renderCharts 缺节点时要防御性返回，不能把整个 init 拖垮
    assert "if (!$('feedChart') || !$('visitPie') || !$('visitLegend')) return;" in html
