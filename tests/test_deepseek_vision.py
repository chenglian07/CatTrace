"""DeepSeek 视觉复核模块的单测：全部离线（mock urlopen），不需要真实 API Key。"""

from __future__ import annotations

import base64
import io
import json
import urllib.error

import pytest
from PIL import Image

from modules.cloud import deepseek_vision as dv


class _FakeResp:
    def __init__(self, payload: dict):
        self._body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _chat_payload(content: str):
    return {
        "id": "chatcmpl-test",
        "model": "deepseek-flash",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 300, "completion_tokens": 80, "total_tokens": 380},
    }


def _solid(color, size=(64, 64)):
    return Image.new("RGB", size, color)


def test_resolve_config_prefers_env_then_file(tmp_path, monkeypatch):
    conf = tmp_path / "deepseek.env"
    conf.write_text("DEEPSEEK_API_KEY=sk-from-file\r\nDEEPSEEK_MODEL=deepseek-flash\r\n# comment\r\n", encoding="utf-8")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("DEEPSEEK_MODEL", raising=False)
    cfg = dv.resolve_config(config_file=conf)
    assert cfg["api_key"] == "sk-from-file"  # CRLF 与注释都被正确处理
    assert cfg["model"] == "deepseek-flash"
    assert cfg["base_url"] == dv.DEFAULT_BASE_URL

    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-from-env")
    assert dv.resolve_config(config_file=conf)["api_key"] == "sk-from-env"


def test_missing_key_raises_clear_error(tmp_path, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    with pytest.raises(dv.CloudVisionError) as exc:
        dv.DeepSeekVision(config_file=tmp_path / "nope.env")
    assert "DEEPSEEK_API_KEY" in str(exc.value)


def test_compose_sheet_and_encode_data_url():
    query = _solid((230, 160, 90), (300, 200))
    refs = [("咪咪", _solid((230, 160, 90))), ("小黑", _solid((20, 20, 20))), ("雪球", _solid((240, 240, 240)))]
    sheet = dv.compose_sheet(query, refs, cell=128)
    # 4 格：Q + 3 张参考照 → 3 列 2 行
    assert sheet.width == 3 * 128 + 4 * dv.SHEET_PAD
    assert sheet.height == 2 * 128 + 3 * dv.SHEET_PAD

    url = dv.encode_data_url(sheet, max_side=512)
    assert url.startswith("data:image/jpeg;base64,")
    raw = base64.b64decode(url.split(",", 1)[1])
    assert Image.open(io.BytesIO(raw)).size[0] <= 512


def test_analyze_cat_with_refs_sends_sheet_and_parses_json(monkeypatch):
    captured = {}

    def fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["headers"] = {k.lower(): v for k, v in req.header_items()}
        captured["body"] = json.loads(req.data.decode("utf-8"))
        content = json.dumps(
            {"is_cat": True, "cat_count": 1, "color": "橘白相间", "ear_notched": "no",
             "identity": "咪咪（橘白）", "confidence": 0.93,
             "description": "一只橘白长毛猫趴在花盆边", "reason": "与参考照1毛色脸型一致"},
            ensure_ascii=False,
        )
        return _FakeResp(_chat_payload(content))

    monkeypatch.setattr(dv.urllib.request, "urlopen", fake_urlopen)
    vision = dv.DeepSeekVision(api_key="sk-test", timeout=5)

    candidates = [{"name": "咪咪", "color": "橘白相间"}, {"name": "小黑", "color": "纯黑"}]
    refs = [("咪咪", _solid((230, 160, 90))), ("小黑", _solid((20, 20, 20)))]
    out = vision.analyze_cat(_solid((225, 150, 80)), candidates=candidates, refs=refs)

    body = captured["body"]
    assert captured["url"].endswith("/chat/completions")
    assert captured["headers"]["authorization"] == "Bearer sk-test"
    assert body["model"] == "deepseek-flash"
    assert body["response_format"] == {"type": "json_object"}
    assert body["thinking"] == {"type": "disabled"}
    user_content = body["messages"][1]["content"]
    assert user_content[0]["type"] == "text" and "json" in user_content[0]["text"].lower()
    assert user_content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")

    # 模型把名字写成「咪咪（橘白）」也要归一成候选名
    assert out["ok"] is True
    assert out["identity"] == "咪咪"
    assert out["ear_notched"] == "no"
    assert out["is_cat"] is True
    assert out["confidence"] == 0.93
    assert out["used_refs"] is True
    assert out["usage"]["total_tokens"] == 380


def test_analyze_cat_without_matching_refs_uses_text_candidates(monkeypatch):
    captured = {}

    def fake_urlopen(req, timeout=None):
        captured["body"] = json.loads(req.data.decode("utf-8"))
        content = json.dumps({"is_cat": True, "color": "三花", "ear_notched": "unclear",
                              "identity": "none", "confidence": 0.8,
                              "description": "一只三花猫", "reason": "都不像"}, ensure_ascii=False)
        return _FakeResp(_chat_payload(content))

    monkeypatch.setattr(dv.urllib.request, "urlopen", fake_urlopen)
    vision = dv.DeepSeekVision(api_key="sk-test")
    out = vision.analyze_cat(
        _solid((200, 200, 200)),
        candidates=[{"name": "咪咪", "color": "橘白"}, {"name": "小黑", "color": "纯黑"}],
        refs=[("咪咪", _solid((230, 160, 90)))],  # 只有 1 张参考照，与 2 个候选对不上
    )
    assert out["used_refs"] is False
    prompt_text = captured["body"]["messages"][1]["content"][0]["text"]
    assert "咪咪" in prompt_text and "小黑" in prompt_text
    assert out["identity"] == "none"


def test_http_401_raises_without_retry(monkeypatch):
    calls = {"n": 0}

    def fake_urlopen(req, timeout=None):
        calls["n"] += 1
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b'{"error":"bad key"}'))

    monkeypatch.setattr(dv.urllib.request, "urlopen", fake_urlopen)
    vision = dv.DeepSeekVision(api_key="sk-bad", max_retries=2)
    with pytest.raises(dv.CloudVisionError) as exc:
        vision.analyze_cat(_solid((1, 2, 3)))
    assert "401" in str(exc.value)
    assert calls["n"] == 1  # 4xx 不重试


def test_network_error_retries_once_then_raises(monkeypatch):
    calls = {"n": 0}

    def fake_urlopen(req, timeout=None):
        calls["n"] += 1
        raise urllib.error.URLError("timed out")

    monkeypatch.setattr(dv.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(dv.time, "sleep", lambda *_: None)
    vision = dv.DeepSeekVision(api_key="sk-test", max_retries=1)
    with pytest.raises(dv.CloudVisionError):
        vision.analyze_cat(_solid((1, 2, 3)))
    assert calls["n"] == 2


def test_parse_json_content_handles_code_fence_and_garbage():
    fenced = '```json\n{"is_cat": true, "identity": "none"}\n```'
    assert dv._parse_json_content(fenced)["is_cat"] is True
    with pytest.raises(dv.CloudVisionError):
        dv._parse_json_content("   ")
    with pytest.raises(dv.CloudVisionError):
        dv._parse_json_content("抱歉，我看不清这张图。")


def test_normalize_result_tolerates_weird_types():
    out = dv._normalize_result(
        {"is_cat": "true", "cat_count": "2", "ear_notched": "是", "identity": "小黑",
         "confidence": "1.4", "description": " 黑猫 ", "reason": None},
        names=["咪咪", "小黑"],
    )
    assert out["is_cat"] is True
    assert out["cat_count"] == 2
    assert out["ear_notched"] == "yes"
    assert out["confidence"] == 1.0
    assert out["description"] == "黑猫"
    assert out["reason"] == ""
