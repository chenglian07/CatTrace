"""DeepSeek 视觉理解（``deepseek-flash`` 支持图片输入）的最小客户端 + 猫只复核。

为什么用云端：
    本机（树莓派 4 / RK3399）没有 NPU，跑不动大模型；把「看一眼、说清楚」这类
    语义任务交给云端 VLM，本地只保留轻量的特征库比对（gallery）。两者互相复核：
    数字由本地给出（可离线、阈值确定），语义由云端补充（可解释、能描述）。

定位（别夸大）：
    - ``deepseek-flash`` 是通用多模态模型，不是专门的猫脸 ReID 模型；
    - 「是哪一只」最终仍以本地 gallery 的阈值判定为准，云端结果只作为第二意见 / 复核；
    - 断网或超时必须 fail-closed（不改变本地判定），绝不能拿超时当「确认」。

用法::

    python -m modules.cloud.deepseek_vision check
    python -m modules.cloud.deepseek_vision analyze --image cat.jpg --gallery models/cat_gallery.json
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-flash"
DEFAULT_CONFIG_FILE = Path.home() / ".config" / "cattrace" / "deepseek.env"

# 拼图版式：Q 在左上角第一格，参考照依次编号 1..N
SHEET_COLS = 3
SHEET_CELL = 320
SHEET_PAD = 8


class CloudVisionError(RuntimeError):
    """云端调用失败（网络、鉴权、超时、返回格式异常）。"""


def read_config_file(path: str | Path | None = None) -> dict[str, str]:
    """读取简单的 KEY=VALUE 配置文件（忽略空行与 # 注释、CRLF、引号）。"""
    p = Path(path) if path else DEFAULT_CONFIG_FILE
    out: dict[str, str] = {}
    try:
        for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            v = v.strip().strip('"').strip("'")
            out[k.strip()] = v
    except OSError:
        pass
    return out


def resolve_config(
    api_key: str | None = None,
    model: str | None = None,
    base_url: str | None = None,
    config_file: str | Path | None = None,
) -> dict[str, str]:
    """按 显式参数 > 环境变量 > 配置文件 的优先级解析配置。"""
    conf = read_config_file(config_file)
    key = (api_key or os.environ.get("DEEPSEEK_API_KEY") or conf.get("DEEPSEEK_API_KEY") or "").strip()
    mdl = (model or os.environ.get("DEEPSEEK_MODEL") or conf.get("DEEPSEEK_MODEL") or DEFAULT_MODEL).strip()
    base = (base_url or os.environ.get("DEEPSEEK_BASE_URL") or conf.get("DEEPSEEK_BASE_URL") or DEFAULT_BASE_URL).strip().rstrip("/")
    return {"api_key": key, "model": mdl, "base_url": base}


def _load_font(size: int):
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # Pillow < 10.1 不支持 size 参数
        return ImageFont.load_default()


def _to_pil(image) -> Image.Image:
    """接受 PIL.Image / numpy 数组 / 路径 / bytes，统一成 RGB PIL。"""
    if isinstance(image, Image.Image):
        img = image
    elif isinstance(image, (str, Path)):
        img = Image.open(image)
    elif isinstance(image, (bytes, bytearray)):
        img = Image.open(io.BytesIO(image))
    else:  # numpy 数组
        img = Image.fromarray(image)
    if img.mode != "RGB":
        img = img.convert("RGB")
    return img


def encode_data_url(image, *, max_side: int = 768, quality: int = 82) -> str:
    """把图片压到 ``max_side`` 以内再 base64；DeepSeek 单图最多计 384 tokens。"""
    img = _to_pil(image)
    w, h = img.size
    scale = min(1.0, max_side / float(max(w, h)))
    if scale < 1.0:
        img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _fit_square(img: Image.Image, cell: int) -> Image.Image:
    """等比缩放并居中贴到 cell×cell 的白底方格，不裁切（避免把猫耳/花纹裁掉）。"""
    img = ImageOps.contain(_to_pil(img), (cell - 12, cell - 12)) if hasattr(ImageOps, "contain") else _contain(img, cell - 12)
    canvas = Image.new("RGB", (cell, cell), (255, 255, 255))
    canvas.paste(img, ((cell - img.width) // 2, (cell - img.height) // 2))
    return canvas


def _contain(img: Image.Image, side: int) -> Image.Image:
    w, h = img.size
    s = min(side / float(w), side / float(h))
    return img.resize((max(1, int(w * s)), max(1, int(h * s))), Image.LANCZOS)


def compose_sheet(query, refs: list[tuple[str, object]], cell: int = SHEET_CELL) -> Image.Image:
    """把待识别图（标 Q）与参考照（标 1..N）拼成一张图，一次请求做「看图比对」。

    只发一张拼图 → 无论几张参考照都只算 384 tokens，比逐张发便宜也更利于模型对比。
    """
    items: list[tuple[str, Image.Image]] = [("Q", _to_pil(query))]
    for i, (_, ref) in enumerate(refs, start=1):
        items.append((str(i), _to_pil(ref)))

    cols = min(SHEET_COLS, max(1, len(items)))
    rows = (len(items) + cols - 1) // cols
    width = cols * cell + (cols + 1) * SHEET_PAD
    height = rows * cell + (rows + 1) * SHEET_PAD
    sheet = Image.new("RGB", (width, height), (30, 30, 30))
    draw = ImageDraw.Draw(sheet)
    font = _load_font(30)
    for idx, (label, img) in enumerate(items):
        r, c = divmod(idx, cols)
        x = SHEET_PAD + c * (cell + SHEET_PAD)
        y = SHEET_PAD + r * (cell + SHEET_PAD)
        sheet.paste(_fit_square(img, cell), (x, y))
        color = (46, 204, 113) if label == "Q" else (47, 111, 237)
        draw.rectangle([x, y, x + cell - 1, y + cell - 1], outline=color, width=5)
        draw.rectangle([x, y, x + 46, y + 40], fill=color)
        draw.text((x + 14, y + 4), label, fill=(255, 255, 255), font=font)
    return sheet


_SYSTEM_PROMPT = (
    "你是一名猫只观察助手，负责复核流浪猫识别系统给出的结果。"
    "你只能依据图片作答；看不清、没把握时请如实给出不确定，不要猜测。"
)


def _build_prompt(candidates: list[dict] | None, use_refs: bool) -> str:
    lines = []
    if use_refs:
        lines.append("图片是一张拼图：标有 Q 的格子是待识别的猫照片；标有 1、2、3… 的格子是已建档猫的参考照。")
        if candidates:
            lines.append("参考照编号对应关系（只列名字，外观以参考照里实际看到的猫为准）：")
            for i, c in enumerate(candidates, start=1):
                lines.append(f"{i} = {c.get('name', '?')}")
        lines.append(
            "请比较 Q 与各参考照的猫：毛色、花纹分布（额头/背部/尾巴）、脸型、耳朵形状与耳尖是否有剪口、体型。"
            "判断 Q 是其中哪一只；如果 Q 不像任何一只参考猫，或者档案里没有记录它，identity 填 none；看不清填 unclear。"
            "注意以参考照的实际画面为准，不要被名字误导（例如叫「小黑」的猫在照片里未必是纯黑）。"
        )
    else:
        lines.append("图片里是一只待识别的猫。请判断它是不是猫、描述毛色、耳尖是否有剪口（绝育剪耳）。")
        if candidates:
            names = "、".join(str(c.get("name", "?")) for c in candidates)
            lines.append(f"已建档的猫有：{names}。如果明显符合某一只可填其名字，否则填 none，不确定填 unclear。")
        else:
            lines.append("没有可用的档案参考，identity 一律填 unclear。")

    lines.append(
        "只输出 json，不要额外文字，格式：\n"
        '{"is_cat": true, "cat_count": 1, "color": "橘白相间", "ear_notched": "no", '
        '"identity": "none", "confidence": 0.0, "description": "一句话描述画面", "reason": "简短依据"}\n'
        "字段说明：ear_notched 取 yes/no/unclear；identity 只能是参考列表里的名字、none 或 unclear；"
        "confidence 为 0~1 之间的数字；description 与 reason 用简体中文、尽量简短。"
    )
    return "\n".join(lines)


def _parse_json_content(content: str) -> dict:
    """从模型输出里解析 JSON；兼容被 ```json 代码块包裹的情况。"""
    text = (content or "").strip()
    if not text:
        raise CloudVisionError("云端返回内容为空（JSON Output 可能被过滤），请重试")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            pass
    raise CloudVisionError(f"云端返回不是合法 JSON：{text[:120]}")


def _normalize_result(raw: dict, names: list[str]) -> dict:
    """统一字段类型，避免模型输出 true/"true"/1 之类的差异。"""

    def as_bool(v):
        if isinstance(v, bool):
            return v
        if isinstance(v, (int, float)):
            return bool(v)
        return str(v).strip().lower() in ("true", "yes", "1", "是")

    def as_int(v):
        try:
            return int(v)
        except (TypeError, ValueError):
            return None

    identity = raw.get("identity")
    if identity is not None:
        identity = str(identity).strip()
        lowered = identity.lower()
        if lowered in ("none", "null", "无", "未知", "不在档案", "不匹配", ""):
            identity = "none"
        elif lowered in ("unclear", "unknown", "不确定", "看不清"):
            identity = "unclear"
        else:
            # 模型偶尔会在名字后面带说明，如 "咪咪（橘白）"，尽量归一到候选名
            for n in names:
                if n and n in identity:
                    identity = n
                    break
    ear = str(raw.get("ear_notched", "unclear")).strip().lower()
    ear = {"yes": "yes", "true": "yes", "notched": "yes", "是": "yes", "有": "yes",
           "no": "no", "false": "no", "intact": "no", "否": "no", "无": "no"}.get(ear, "unclear")
    try:
        conf = float(raw.get("confidence"))
        conf = max(0.0, min(1.0, conf))
    except (TypeError, ValueError):
        conf = None
    return {
        "is_cat": as_bool(raw.get("is_cat", False)),
        "cat_count": as_int(raw.get("cat_count")),
        "color": str(raw.get("color") or "").strip(),
        "ear_notched": ear,
        "identity": identity,
        "confidence": conf,
        "description": str(raw.get("description") or "").strip(),
        "reason": str(raw.get("reason") or "").strip(),
    }


class DeepSeekVision:
    """DeepSeek Chat Completions 的最小封装：只用标准库 urllib，不额外装 SDK。"""

    def __init__(
        self,
        api_key: str | None = None,
        model: str | None = None,
        base_url: str | None = None,
        timeout: float = 30.0,
        max_retries: int = 1,
        thinking: bool = False,
        config_file: str | Path | None = None,
    ):
        cfg = resolve_config(api_key, model, base_url, config_file)
        if not cfg["api_key"]:
            raise CloudVisionError(
                "未配置 DeepSeek API Key：把 key 写进 ~/.config/cattrace/deepseek.env"
                "（DEEPSEEK_API_KEY=sk-...）或设置环境变量 DEEPSEEK_API_KEY"
            )
        self.api_key = cfg["api_key"]
        self.model = cfg["model"]
        self.base_url = cfg["base_url"]
        self.timeout = float(timeout)
        self.max_retries = int(max_retries)
        self.thinking = bool(thinking)

    def chat(
        self,
        messages: list[dict],
        *,
        json_mode: bool = False,
        max_tokens: int = 400,
        temperature: float | None = 0.2,
    ) -> dict:
        body: dict = {
            "model": self.model,
            "messages": messages,
            "max_tokens": int(max_tokens),
            "stream": False,
            "thinking": {"type": "enabled" if self.thinking else "disabled"},
        }
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        if temperature is not None and not self.thinking:
            body["temperature"] = float(temperature)
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }

        last_err: Exception | None = None
        t0 = time.perf_counter()
        for attempt in range(self.max_retries + 1):
            req = urllib.request.Request(self.base_url + "/chat/completions", data=payload, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as exc:
                detail = ""
                try:
                    detail = exc.read().decode("utf-8", "ignore")[:200]
                except Exception:
                    pass
                last_err = CloudVisionError(f"DeepSeek HTTP {exc.code}：{detail}")
                # 4xx（除 429）重试没意义，直接抛
                if 400 <= exc.code < 500 and exc.code != 429:
                    raise last_err from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_err = CloudVisionError(f"DeepSeek 网络错误：{exc}")
            if attempt < self.max_retries:
                time.sleep(0.8 * (attempt + 1))
        else:
            raise last_err or CloudVisionError("DeepSeek 请求失败")

        latency_ms = (time.perf_counter() - t0) * 1000.0
        try:
            choice = data["choices"][0]
            content = choice["message"].get("content") or ""
        except (KeyError, IndexError, TypeError) as exc:
            raise CloudVisionError(f"DeepSeek 返回结构异常：{str(data)[:160]}") from exc
        return {
            "content": content,
            "usage": data.get("usage") or {},
            "model": data.get("model") or self.model,
            "request_id": data.get("id"),
            "latency_ms": round(latency_ms, 1),
            "finish_reason": choice.get("finish_reason"),
        }

    def analyze_cat(
        self,
        image,
        *,
        candidates: list[dict] | None = None,
        refs: list[tuple[str, object]] | None = None,
        max_tokens: int = 400,
    ) -> dict:
        """复核一张猫图：是否猫 / 花色 / 剪耳 / 是否档案里的某只猫 + 一句话描述。

        ``candidates``：档案列表（含 name/color），``refs``：与 candidates 一一对应的参考照。
        返回 dict 含 ``ok`` 与模型字段，以及 ``latency_ms`` / ``usage`` / ``model``。
        """
        candidates = candidates or []
        # refs 允许传 (名字, 图片) 或直接传图片；参考照数必须与候选档案数一致才发拼图
        pairs: list[tuple[str, object]] = []
        for i, r in enumerate(refs or []):
            if isinstance(r, (tuple, list)) and len(r) == 2:
                pairs.append((str(r[0]), r[1]))
            else:
                name = candidates[i].get("name", "?") if i < len(candidates) else "?"
                pairs.append((name, r))
        use_refs = bool(candidates) and len(pairs) == len(candidates)
        refs_named = pairs if use_refs else []
        prompt = _build_prompt(candidates if candidates else None, use_refs)
        if use_refs:
            sheet = compose_sheet(image, refs_named)
            image_url = encode_data_url(sheet, max_side=1024)
        else:
            image_url = encode_data_url(image)

        messages = [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": image_url}},
                ],
            },
        ]
        resp = self.chat(messages, json_mode=True, max_tokens=max_tokens)
        names = [str(c.get("name", "")) for c in candidates]
        parsed = _parse_json_content(resp["content"])
        result = _normalize_result(parsed, names)
        result.update(
            ok=True,
            model=resp["model"],
            latency_ms=resp["latency_ms"],
            usage=resp["usage"],
            request_id=resp["request_id"],
            used_refs=use_refs,
        )
        return result


def check_connection(vision: DeepSeekVision) -> dict:
    """最小连通性测试：发一句纯文本，确认密钥、网络、模型名都可用。"""
    resp = vision.chat(
        [{"role": "user", "content": "只回复两个字：正常"}],
        max_tokens=16,
        temperature=0.0,
    )
    return {"ok": True, "content": resp["content"].strip(), "model": resp["model"],
            "latency_ms": resp["latency_ms"], "usage": resp["usage"]}


def _cli() -> int:
    ap = argparse.ArgumentParser(description="DeepSeek 视觉理解客户端（猫只复核）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("check", help="测试密钥与网络连通性")
    c.add_argument("--model", default="")

    a = sub.add_parser("analyze", help="复核一张猫图")
    a.add_argument("--image", required=True)
    a.add_argument("--gallery", default="", help="已建档档案库（可选，带上则做参考照比对）")
    a.add_argument("--no-refs", action="store_true", help="只发文字候选名，不发参考照拼图")
    a.add_argument("--model", default="")

    args = ap.parse_args()
    try:
        vision = DeepSeekVision(model=args.model or None)
        if args.cmd == "check":
            print(json.dumps(check_connection(vision), ensure_ascii=False, indent=2))
            return 0

        candidates, refs = [], []
        if args.gallery:
            from modules.catface.gallery import CatGallery

            gallery = CatGallery(args.gallery)
            candidates = [
                {"name": e.get("name", ""), "color": e.get("color", "")} for e in gallery.entries
            ]
            if not args.no_refs:
                refs = gallery.ref_images()
                if len(refs) != len(candidates):
                    refs = []
        t0 = time.perf_counter()
        out = vision.analyze_cat(args.image, candidates=candidates or None, refs=refs or None)
        out["total_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    except CloudVisionError as exc:
        print(f"云端调用失败：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(_cli())
