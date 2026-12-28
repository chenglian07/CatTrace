#!/usr/bin/env python3
"""摄像头 → 猫/非猫 + 剪耳（绝育）判定 → 网页实时预览。

两级串联，和原来的屏幕演示同一套模型：
  1. cat_vs_notcat：画面里有没有猫（没有猫就不给绝育结论，避免对墙报"已绝育"）；
  2. earnotch：这只猫剪没剪耳 → 已绝育 / 未绝育 / 看不清。

用途：树莓派网页（含桌面 kiosk）实时显示摄像头画面和判定，手机/电脑也能看。

    # 树莓派上（CSI 摄像头）
    ssh pi-cat
    cd ~/catvision && source ~/venvs/catvision/bin/activate
    python scripts/pi_phone_demo.py --rotate 180 --port 8000

    # 然后在这台电脑浏览器打开
    http://192.168.31.252:8000/

页面里：左边是实时画面（带判定和置信度），右边是最近 30 帧的记录。
点「保存快照」会把当前帧存到 /dev/shm（内存盘，不写 SD 卡）。

取帧与推理分两个线程：采集按 --stream-fps 持续出流，推理按 --fps 消费最新帧，
推理慢不会卡住直播。对外两路流：

    /stream             原始画面 MJPEG（网页直播间 / live_proxy.py 用，不带调试标注）
    /stream?annotated=1 带 HUD 判定的 MJPEG（本机排障用）
    /frame.jpg          单帧带判定（本机页面轮询这一路）

树莓派桌面全屏（Chromium kiosk）用 /kiosk：只留画面，隐藏页头和记录表，
适合双击桌面图标直接看。安装脚本见 scripts/install_pi_kiosk.sh。
    http://127.0.0.1:8000/kiosk

树莓派 4B（1GB）实测：--threads 4 会占满约 312% CPU、首帧要等十几秒；
改成 --threads 1 --stream-fps 8 --fps 2 后占用约 100%，首帧 1 秒左右。

没有剪耳权重 / 不想跑第二级时加 --earnotch off，退回只看猫/非猫；
没有摄像头时也能验证链路本身（拿图片当视频源）：
    python scripts/pi_phone_demo.py --source file:tests/fixtures/classifier/chelsea_cat.png
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import numpy as np
from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# 模型依赖 onnxruntime，放到 main() 里再 import：
# 这样只跑网页（或单测页面路由）时不需要装推理运行时。

STATE_LOCK = threading.Lock()
STATE = {
    "label": "starting",
    "p_cat": 0.0,
    "fps": 0.0,
    "frames": 0,
    "luma": 0.0,
    "verdict": "starting",
    "p_notch": None,
    "notched": None,
    "color": None,
    "p_color": None,
    "identity": None,
    "cloud": None,
    "roi": None,
    "bbox": None,       # 当前猫框 [x, y, w, h]，原图像素坐标；供直播页在画面上叠加识别框
    "frame_size": None, # 原图尺寸 [w, h]，直播页据此把框映射到缩放/裁切后的画面
    "ear_enabled": False,
    "history": deque(maxlen=30),
    "jpeg": b"",
    "stream_jpeg": b"",
    "stream_fps": 0.0,
    "stream_frames": 0,
    "raw": None,
    "started": time.time(),
}
# 采集线程发布新帧后唤醒所有直播连接；直播连接只在这一帧真正到达时写出，
# 不用固定轮询，画面不会被消费慢的连接拖慢。Condition 复用 STATE_LOCK。
FRAME_READY = threading.Condition(STATE_LOCK)

# 云端视觉复核（--cloud deepseek）：vision 为 DeepSeekVision 实例；candidates/refs 启动时填一次
CLOUD = {"vision": None, "candidates": [], "refs": []}

# 猫档案库（--gallery models/cat_gallery.json）：网页「登记建档」把当前猫 ROI 追加进库
# sample_count：建档连续采样帧数（默认 3 帧取均值，比单帧更稳）；pending：正在采样的那只猫
GALLERY = {"gallery": None, "lock": threading.Lock(), "last": None, "pending": None, "samples": 3}
REGISTER_COND = threading.Condition()
REGISTER_TIMEOUT = 35.0  # 推理约 3s/帧，3 帧 + 保存留足余量

# 识别历史（--history data/cat_history.json）：同一只猫冷却期内只记一次到访
HISTORY = {"history": None}

# 花色英文类别 -> 页面/档案里的中文花色
COLOR_CN = {
    "Bicolor": "双色", "Calico": "三花", "Colorpoint": "重点色",
    "Mix": "混色", "Orange": "橘色", "Solid": "纯色", "Tabby": "狸花",
}


def refresh_cloud_refs(gallery) -> None:
    """档案库变化后（新建档）同步云端复核用的候选名单与参考照，避免云端还按旧档案比。"""
    CLOUD["candidates"] = [
        {"name": e.get("name", ""), "color": e.get("color", "")} for e in gallery.entries
    ]
    refs = gallery.ref_images()
    CLOUD["refs"] = refs if len(refs) == len(CLOUD["candidates"]) else []


def record_visit(identity: dict | None, verdict: str | None) -> None:
    """有档案结论的猫到访写入历史；同一只猫冷却期内由 CatHistory.record 去重。"""
    hist = HISTORY.get("history")
    if hist is None or not identity:
        return
    try:
        ev = hist.record(
            name=identity.get("name"),
            cat_id=identity.get("cat_id"),
            similarity=identity.get("similarity"),
            color=identity.get("color")
            or COLOR_CN.get(str(identity.get("color_label") or ""), ""),
            notched=verdict if verdict in ("notched", "intact") else None,
            decision=str(identity.get("decision") or "unknown"),
        )
    except Exception as exc:
        log(f"识别历史写入失败：{exc}")
        return
    if ev:
        log(f"到访记录：{ev['time']} {ev['name']} ({ev['decision']} sim={ev.get('similarity')})")


def register_progress() -> dict | None:
    """当前是否有进行中的建档采样（给 /stats 和网页显示进度）。"""
    with REGISTER_COND:
        p = GALLERY.get("pending")
        if not p or p.get("done"):
            return None
        return {
            "name": p.get("name", ""),
            "progress": min(len(p.get("rois", [])), p.get("target", 0)),
            "target": p.get("target", 0),
            "stage": p.get("stage", "collecting"),
        }


def collect_register_sample(roi) -> None:
    """推理线程每来一帧「猫」就调用：把 ROI 追加到正在进行的建档采样，够数后落库。"""
    ready = False
    with REGISTER_COND:
        p = GALLERY.get("pending")
        if not p or p.get("done") or p.get("stage") != "collecting":
            return
        p["rois"].append(roi.copy() if hasattr(roi, "copy") else roi)
        REGISTER_COND.notify_all()
        ready = len(p["rois"]) >= p["target"]
    if ready:
        _finalize_pending()


def _finalize_pending() -> None:
    """采样够数：锁外做特征均值 + 落盘，完成后唤醒等待中的 HTTP 请求。"""
    with REGISTER_COND:
        p = GALLERY.get("pending")
        gallery = GALLERY.get("gallery")
        if not p or p.get("done") or p.get("stage") != "collecting":
            return
        p["stage"] = "saving"
        p["progress"] = min(len(p.get("rois", [])), p.get("target", 0))
        rois = list(p["rois"][: p["target"]])
        name = p["name"]
        color_cn = p.get("color", "")
        REGISTER_COND.notify_all()
    try:
        if gallery is None:
            raise RuntimeError("档案库未启用")
        with GALLERY["lock"]:
            used = [int(e.get("cat_id") or 0) for e in gallery.entries]
            new_id = max(used + [0]) + 1
            entry = gallery.add_images(
                new_id, name, rois, meta={"color": color_cn}, ref_image=None
            )
            refresh_cloud_refs(gallery)
            last = {
                "cat_id": int(entry["cat_id"]),
                "name": entry["name"],
                "ts": round(time.time() - STATE["started"], 1),
            }
            GALLERY["last"] = last
            try:
                new_ident = gallery.match(rois[-1])
            except Exception:
                new_ident = None
            total = len(gallery.entries)
        with REGISTER_COND:
            p["done"] = True
            p["stage"] = "done"
            p["result"] = {
                "cat": {
                    "cat_id": int(entry["cat_id"]),
                    "name": entry["name"],
                    "color": color_cn,
                    "samples": int(entry.get("samples", len(rois))),
                },
                "identity": new_ident,
                "gallery_total": total,
            }
            p["error"] = None
        with STATE_LOCK:
            if new_ident:
                STATE["identity"] = new_ident
            STATE["registered"] = dict(last)
        log(f"网页建档 #{entry['cat_id']} {name} color={color_cn} frames={len(rois)}")
    except Exception as exc:
        log(f"建档失败：{exc}")
        with REGISTER_COND:
            p["done"] = True
            p["stage"] = "failed"
            p["error"] = f"建档失败：{exc}"[:200]
    finally:
        with REGISTER_COND:
            REGISTER_COND.notify_all()


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


CJK_FONTS = (
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    # Raspberry Pi OS 自带的中文 fallback，免装 fonts-noto-cjk
    "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
    "C:/Windows/Fonts/msyh.ttc",
)
FALLBACK_FONTS = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
)


def get_font(size: int, *, cjk: bool = False):
    """cjk=True 用于中文判定大字；cjk=False 用于 p_notch/FPS 这类纯 ASCII。

    DroidSansFallbackFull 只有中文字形，拿它画 ASCII 会全是方框，所以两种文字
    分开选字体：中文优先 CJK 字体，数字/英文优先 DejaVu。
    """
    primary, secondary = (CJK_FONTS, FALLBACK_FONTS) if cjk else (FALLBACK_FONTS, CJK_FONTS)
    for p in primary:
        try:
            return ImageFont.truetype(p, size)
        except Exception:
            continue
    for p in secondary:
        try:
            return ImageFont.truetype(p, size)
        except Exception:
            continue
    return ImageFont.load_default()


def has_cjk_font() -> bool:
    return any(Path(p).is_file() for p in CJK_FONTS)


VERDICT_COLOR = {
    "notched": (46, 204, 113),
    "intact": (243, 156, 18),
    "uncertain": (149, 165, 166),
    "nocat": (231, 76, 60),
    "cat": (46, 204, 113),
}
VERDICT_TEXT = {
    "zh": {
        # 分隔符用中文逗号：DroidSansFallback 没有 "·"，画出来会是方框
        "notched": "已剪耳，已绝育",
        "intact": "未剪耳，未绝育",
        "uncertain": "看不清，不下结论",
        "nocat": "没有猫",
        "cat": "是猫",
    },
    "en": {
        "notched": "NOTCHED · NEUTERED",
        "intact": "INTACT · NOT NEUTERED",
        "uncertain": "UNCERTAIN",
        "nocat": "NOT CAT",
        "cat": "CAT",
    },
}


def crop_box(w: int, h: int, frac: float) -> tuple[int, int, int, int]:
    """取景框：只对画面中央的正方形做推理，猫离得远时用 0.5~0.7。"""
    if frac >= 1.0:
        return 0, 0, w, h
    s = int(min(w, h) * frac)
    cx, cy = w // 2, h // 2
    return cx - s // 2, cy - s // 2, cx + s // 2, cy + s // 2


def crop_detection(rgb: np.ndarray, det, margin: float = 0.08) -> Image.Image:
    """按 YOLO 的框裁出单只猫，默认外扩 8% 留点耳朵余量。"""
    h, w = rgb.shape[:2]
    x, y, bw, bh = det.bbox
    mx, my = bw * margin, bh * margin
    x1 = max(0, int(x - mx))
    y1 = max(0, int(y - my))
    x2 = min(w, int(x + bw + mx))
    y2 = min(h, int(y + bh + my))
    if x2 <= x1 or y2 <= y1:
        return Image.fromarray(rgb)
    return Image.fromarray(rgb[y1:y2, x1:x2])


def classify_notch(prob: float, threshold: float, band: float) -> str:
    """三档判定，比较方向与 modules.earnotch 的 `_one()` 保持一致。"""
    if prob > threshold + band:
        return "notched"
    if prob < threshold - band:
        return "intact"
    return "uncertain"


def annotate(
    rgb: np.ndarray,
    *,
    label: str,
    p_cat: float,
    fps: float,
    verdict: str | None = None,
    p_notch: float | None = None,
    notch_threshold: float = 0.5,
    notch_band: float = 0.0,
    color: str | None = None,
    p_color: float | None = None,
    boxes: list | None = None,
    identity: dict | None = None,
    cloud: str | None = None,
) -> Image.Image:
    """顶部大字判定 + 右侧概率条；剪耳可用时显示绝育结论和 p_notch。

    ``boxes`` 传 YOLO 的检测框时会把每只猫都框出来。
    ``identity`` 传 CatGallery.match() 结果时在顶部显示已建档猫名与相似度。
    ``cloud`` 传云端复核的一句话摘要（见 cloud_hud_text）时画在画面左下角。
    """
    img = Image.fromarray(rgb)
    # 灰度帧（USB 摄像头经 picamera2 会吐二维数组）必须先转 RGB，
    # 否则 ImageDraw.Draw(img, "RGBA") 直接抛 ValueError: mode mismatch
    if img.mode != "RGB":
        img = img.convert("RGB")
    w, h = img.size
    draw = ImageDraw.Draw(img, "RGBA")
    font = get_font(max(18, h // 12), cjk=True)
    small = get_font(max(12, h // 26))
    texts = VERDICT_TEXT["zh" if has_cjk_font() else "en"]

    key = verdict or ("cat" if label == "cat" else "nocat")
    verdict_color = VERDICT_COLOR.get(key, (231, 76, 60))
    text = texts.get(key, texts["nocat"])
    if identity and identity.get("name"):
        text += f" · {identity['name']} {identity['similarity']:.2f}"
    elif identity and identity.get("decision") == "unknown":
        text += " · 未知猫"

    # YOLO 的检测框：((x, y, w, h), score)
    for box, score in boxes or []:
        bx, by, bw, bh = box
        draw.rectangle([bx, by, bx + bw, by + bh], outline=(216, 141, 163, 255), width=3)
        # 框贴顶时标签放到框内，否则会被后面画的顶部条盖住
        label_y = by + 4 if by < 18 else by - 12
        draw.text((bx + 4, label_y), f"cat {score:.2f}", font=small,
                  fill=(216, 141, 163, 255))

    # 顶部条
    draw.rectangle([0, 0, w, int(h * 0.16)], fill=(0, 0, 0, 170))
    draw.text((12, int(h * 0.02)), text, font=font, fill=verdict_color + (255,))
    second = []
    if color:
        second.append(f"color={color}" + (f" {p_color:.2f}" if p_color is not None else ""))
    if identity and identity.get("decision"):
        second.append(f"id={identity['decision']}")
    if p_notch is not None:
        second.append(f"p_notch={p_notch:.3f}")
    second.append(f"p_cat={p_cat:.3f}")
    second.append(f"{fps:.1f} FPS")
    draw.text((12, int(h * 0.115)), "  ".join(second), font=small,
              fill=(220, 220, 220, 255))

    # 右侧概率条：有剪耳结论时画 p_notch，否则画 p_cat
    bar_w = max(10, w // 28)
    bx = w - bar_w - 10
    top, bottom = int(h * 0.20), int(h * 0.94)
    draw.rectangle([bx, top, bx + bar_w, bottom], fill=(0, 0, 0, 120))
    value = p_notch if p_notch is not None else p_cat
    fill_h = int((bottom - top) * max(0.0, min(1.0, value)))
    draw.rectangle([bx, bottom - fill_h, bx + bar_w, bottom], fill=verdict_color + (255,))

    if p_notch is not None:
        thr_line, band = notch_threshold, notch_band
    else:
        thr_line, band = 0.5, 0.0
    if band > 0:
        band_top = bottom - int((bottom - top) * min(1.0, thr_line + band))
        band_bottom = bottom - int((bottom - top) * max(0.0, thr_line - band))
        draw.rectangle([bx, band_top, bx + bar_w, band_bottom], fill=(255, 255, 255, 40))
    mid = bottom - int((bottom - top) * max(0.0, min(1.0, thr_line)))
    draw.line([bx - 6, mid, bx + bar_w + 2, mid], fill=(255, 255, 255, 200), width=2)

    # 左下角：云端复核结论（--cloud deepseek 时才出现）
    if cloud:
        tag = get_font(max(12, h // 30), cjk=True)
        tw = draw.textlength(cloud, font=tag)
        ty = h - max(26, h // 15)
        draw.rectangle([0, ty - 4, min(w, tw + 24), ty + max(20, h // 19)], fill=(0, 0, 0, 150))
        draw.text((10, ty), cloud, font=tag, fill=(147, 197, 253, 255))
    return img


def cloud_hud_text(cloud: dict | None) -> str | None:
    """把 STATE['cloud'] 压成一行 HUD 文案；没有结果时返回 None 不画。"""
    if not cloud:
        return None
    if not cloud.get("ok"):
        return "云端：暂不可用"
    ident = cloud.get("identity")
    conf = cloud.get("confidence")
    if ident in (None, "", "none", "unclear"):
        who = "不在档案" if ident == "none" else "不确定"
    else:
        who = str(ident)
    tail = f" {conf:.2f}" if isinstance(conf, (int, float)) else ""
    desc = (cloud.get("description") or "").strip()
    if len(desc) > 18:
        desc = desc[:18] + "…"
    return f"云端复核：{who}{tail}" + (f" ｜ {desc}" if desc else "")


def encode(img: Image.Image, quality: int = 80) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def _cpu_temp_c() -> float | None:
    """读取树莓派 CPU 温度（°C），读不到返回 None（非树莓派/容器环境）。"""
    try:
        raw = Path("/sys/class/thermal/thermal_zone0/temp").read_text(encoding="utf-8").strip()
        return round(int(raw) / 1000.0, 1)
    except Exception:
        return None


def _find_uvc_index() -> int | None:
    """按 /sys/class/video4linux/*/name 找 UVC 摄像头节点号。

    USB 重新枚举后节点号会漂（现场见过 video0 掉线后回来变成 video1），
    硬编码序号迟早踩坑，所以优先按设备名找。
    """
    base = Path("/sys/class/video4linux")
    if not base.exists():
        return None
    for node in sorted(base.iterdir(), key=lambda p: int(p.name.replace("video", "") or 0)):
        try:
            name = (node / "name").read_text(encoding="utf-8").strip().lower()
        except OSError:
            continue
        if "usb" in name and "camera" in name:
            return int(node.name.replace("video", ""))
    return None


def _lock_white_balance(dev_idx: int, kelvin: int) -> None:
    """锁定摄像头白平衡色温。

    自动白平衡在室内混合光下会来回漂移（实测同一场景 5 秒内 R-B 从 -8 漂到 +7），
    画面整片偏紫或偏黄；演示录制时锁死更稳定。UVC 控件量程 300~600（单位 10K），
    现场实测 4000K 左右白色物体最中性。依赖 v4l2-ctl，缺失/失败只记日志不影响识别。
    """
    import subprocess

    dev = f"/dev/video{dev_idx}"
    raw = max(300, min(600, int(round(kelvin / 10.0))))
    try:
        subprocess.run(
            ["v4l2-ctl", "-d", dev, "-c", "white_balance_automatic=0"],
            check=False, capture_output=True, timeout=3,
        )
        res = subprocess.run(
            ["v4l2-ctl", "-d", dev, "-c", f"white_balance_temperature={raw}"],
            check=False, capture_output=True, timeout=3,
        )
        if res.returncode == 0:
            log(f"白平衡已锁定 {kelvin}K（避免自动白平衡漂移导致画面偏紫/偏黄）")
        else:
            log(f"白平衡锁定失败，保持自动：{(res.stderr or b'').decode('utf-8', 'ignore').strip()[:120]}")
    except Exception as exc:
        log(f"白平衡锁定跳过：{exc}")


def _open_usb(args):
    """USB / UVC 摄像头：OpenCV V4L2 + MJPG。

    为什么不走 picamera2：UVC 设备经 libcamera 常常只能拿到二维灰度数组
    （现场实测 /stream 的 JPEG 是 mode L，三通道数值完全相同），模型精度和 HUD
    都吃亏。V4L2 + MJPG 能拿到真彩色，640x480 实测 20fps。
    """
    try:
        import cv2
    except ImportError as exc:
        raise RuntimeError("USB 摄像头需要 opencv：pip install opencv-python-headless") from exc

    candidates: list[int] = []
    if args.device is not None and args.device >= 0:
        candidates.append(args.device)
    else:
        auto = _find_uvc_index()
        if auto is not None:
            candidates.append(auto)
        candidates += [i for i in range(5) if i not in candidates]

    cap = None
    used = None
    for idx in candidates:
        probe = cv2.VideoCapture(idx, cv2.CAP_V4L2)
        if probe.isOpened():
            cap, used = probe, idx
            break
        probe.release()
    if cap is None:
        raise RuntimeError(f"打不开 USB 摄像头（试过节点 {candidates}）")

    cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, args.width)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, args.height)
    cap.set(cv2.CAP_PROP_FPS, max(args.stream_fps, 10.0))
    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)  # 只留最新一帧，避免读到的越来越旧
    if args.wb_temp:
        _lock_white_balance(used, args.wb_temp)
    log(f"USB 摄像头已启动 /dev/video{used} {args.width}x{args.height} MJPG")

    def frame():
        ok, bgr = cap.read()
        if not ok or bgr is None:
            raise RuntimeError("USB 摄像头读帧失败")
        return cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)

    def close():
        cap.release()

    return frame, close


def open_camera(args):
    """返回一个 frame() -> RGB ndarray 的函数。"""
    if args.source.startswith("file:"):
        path = Path(args.source[5:])
        log(f"用图片当视频源（测试模式）：{path}")

        def frame():
            with Image.open(path) as im:
                return np.asarray(im.convert("RGB").resize((args.width, args.height)))

        return frame, (lambda: None)

    if args.source == "usb":
        return _open_usb(args)

    from picamera2 import Picamera2

    picam2 = Picamera2()
    cfg = picam2.create_preview_configuration(
        main={"size": (args.width, args.height), "format": "RGB888"}
    )
    picam2.configure(cfg)
    picam2.start()
    time.sleep(1.0)
    log(f"摄像头已启动 {args.width}x{args.height}")

    def frame():
        return picam2.capture_array()

    def close():
        picam2.stop()
        picam2.close()

    return frame, close


# 最新一帧只给推理线程用；读写都发生在 FRAME_READY 里（与 STATE 同一把锁），
# 少一把锁就少一处顺序问题。
LATEST = {"rgb": None, "seq": 0}


def capture_frames(args, frame_fn) -> None:
    """只负责取帧 + 推流，保证摄像头永远有消费者。

    推理（剪耳 + TTA）一次要 1s 左右；如果取帧和推理在同一个循环里，
    这段时间 libcamera 的 buffer 没人 dequeue，1s 后就会报
    "Camera frontend has timed out!" 并永久阻塞。所以取帧独立成线程，
    始终只保留最新一帧，推理线程读最新帧。

    取帧的同时把**原始画面**（不带调试标注）编码成 JPEG 交给 /stream：
    网页直播间要的是干净画面，HUD 只烧在 /frame.jpg 和 ?annotated=1 上。
    旋转也放在这里，LATEST 里的帧就已经是正的，推理线程不用再转一次。
    """
    interval = 1.0 / args.stream_fps if args.stream_fps > 0 else 0.0
    fps_smooth = 0.0
    last = time.perf_counter()
    while True:
        started = time.perf_counter()
        try:
            rgb = frame_fn()
        except Exception as exc:  # 单次取帧失败不杀线程
            log(f"取帧失败：{exc}")
            time.sleep(0.5)
            continue

        if args.rotate == 180:
            rgb = rgb[::-1, ::-1]
        elif args.rotate == 90:
            rgb = np.rot90(rgb, k=-1)
        elif args.rotate == 270:
            rgb = np.rot90(rgb, k=1)

        stream_img = Image.fromarray(rgb)
        if args.stream_scale and args.stream_scale != 1.0:
            # 直播流单独缩放/降质：WiFi 带宽有限时用小帧换流畅，快照仍用原分辨率
            sw = max(64, int(round(stream_img.width * args.stream_scale)))
            sh = max(48, int(round(stream_img.height * args.stream_scale)))
            stream_img = stream_img.resize((sw, sh), Image.BILINEAR)
        jpg = encode(stream_img, quality=args.stream_quality or args.jpeg_quality)

        now = time.perf_counter()
        dt = now - last
        last = now
        if dt > 0:
            fps_smooth = 0.9 * fps_smooth + 0.1 * (1.0 / dt) if fps_smooth else 1.0 / dt

        with FRAME_READY:
            LATEST["rgb"] = rgb
            LATEST["seq"] += 1
            STATE["stream_jpeg"] = jpg
            STATE["stream_frames"] += 1
            STATE["stream_fps"] = fps_smooth
            FRAME_READY.notify_all()

        wait = interval - (time.perf_counter() - started)
        if wait > 0:
            time.sleep(wait)  # 按 --stream-fps 限速，同时保证 libcamera 有人 dequeue


def infer_loop(args, clf, notch, detector=None, color_clf=None, gallery=None) -> None:
    fps_smooth = 0.0
    last = time.perf_counter()
    last_seq = 0
    while True:
        # 限速按「整轮」计时：从取帧到本帧处理完都算进 --fps 的预算，
        # 否则推理耗时会被加到周期上（--fps 1 + 0.3s 推理实际只有 0.77Hz）
        iter_start = time.perf_counter()
        with FRAME_READY:
            rgb = LATEST["rgb"]
            seq = LATEST["seq"]
        if rgb is None or seq == last_seq:
            time.sleep(0.02)
            continue
        last_seq = seq

        try:
            h, w = rgb.shape[:2]
            detections = []
            boxes = []
            if detector is not None:
                detections = detector.detect(rgb, packet_id=f"live-{seq}")
                boxes = [(tuple(d.bbox), d.det_score) for d in detections]

            cat_bbox = None
            if detections:
                # 有猫：按得分最高的那只裁出来再判，比整帧判断少受背景干扰
                best = max(detections, key=lambda d: d.det_score)
                roi = crop_detection(rgb, best)
                p_cat = float(clf.predict_proba(roi)[0])
                label = "cat" if p_cat >= args.threshold else "notcat"
                if label == "cat":
                    # 检测器 bbox 是 [x, y, w, h]（左上角 + 宽高），原图坐标
                    cat_bbox = [int(round(float(v))) for v in best.bbox]
            elif detector is not None:
                # YOLO 说没猫：分类器和剪耳都不用跑，省一半算力
                roi = None
                p_cat = 0.0
                label = "notcat"
            else:
                x0, y0, x1, y1 = crop_box(w, h, args.crop)
                roi = Image.fromarray(rgb[y0:y1, x0:x1])
                p_cat = float(clf.predict_proba(roi)[0])
                label = "cat" if p_cat >= args.threshold else "notcat"

            p_notch = None
            verdict = None
            if label == "cat" and notch is not None and roi is not None:
                try:
                    p_notch = float(notch.predict_image(roi))
                    verdict = classify_notch(p_notch, notch.threshold, notch.band)
                except Exception as exc:  # 单帧失败不该拖垮整条流
                    log(f"剪耳推理失败，跳过本帧：{exc}")
            color = None
            p_color = None
            if label == "cat" and color_clf is not None and roi is not None:
                try:
                    color, p_color, _ = color_clf.predict(roi)
                except Exception as exc:
                    log(f"花色推理失败，跳过本帧：{exc}")
            identity = None
            if label == "cat" and gallery is not None and roi is not None:
                try:
                    identity = gallery.match(roi)
                except Exception as exc:
                    log(f"猫档案比对失败，跳过本帧：{exc}")
            luma = float(rgb.mean())

            now = time.perf_counter()
            dt = now - last
            last = now
            if dt > 0:
                fps_smooth = 0.9 * fps_smooth + 0.1 * (1.0 / dt) if fps_smooth else 1.0 / dt

            img = annotate(
                rgb,
                label=label,
                p_cat=p_cat,
                fps=fps_smooth,
                verdict=verdict,
                p_notch=p_notch,
                notch_threshold=notch.threshold if notch else 0.5,
                notch_band=notch.band if notch else 0.0,
                color=color,
                p_color=p_color,
                boxes=boxes,
                identity=identity,
                cloud=cloud_hud_text(STATE.get("cloud")),
            )
            jpg = encode(img)

            with FRAME_READY:
                STATE["label"] = label
                STATE["p_cat"] = p_cat
                STATE["fps"] = fps_smooth
                STATE["frames"] += 1
                STATE["luma"] = luma
                STATE["jpeg"] = jpg
                STATE["raw"] = rgb
                STATE["p_notch"] = p_notch
                STATE["notched"] = None if verdict in (None, "uncertain") else verdict == "notched"
                STATE["color"] = color
                STATE["p_color"] = round(p_color, 4) if p_color is not None else None
                STATE["identity"] = identity
                STATE["roi"] = roi if label == "cat" else None
                STATE["bbox"] = cat_bbox
                STATE["frame_size"] = [int(w), int(h)]
                STATE["verdict"] = verdict or ("nocat" if label != "cat" else "cat")
                STATE["history"].appendleft(
                    {
                        "t": round(time.time() - STATE["started"], 2),
                        "label": label,
                        "p_cat": round(p_cat, 4),
                        "verdict": STATE["verdict"],
                        "p_notch": round(p_notch, 4) if p_notch is not None else None,
                        "cat_name": (identity or {}).get("name"),
                        "similarity": (identity or {}).get("similarity"),
                    }
                )
                # 唤醒挂着的 ?annotated=1 连接
                FRAME_READY.notify_all()

            # 正在网页建档采样时：每个新猫帧都追加一张 ROI，集满 N 帧后取均值落库
            if label == "cat" and roi is not None:
                collect_register_sample(roi)

            # 识别历史：同一只猫冷却期内只记一次到访（去重在 record 里做）
            if label == "cat":
                record_visit(identity, verdict)

            if STATE["frames"] % 10 == 0:
                extra = f" {verdict} p_notch={p_notch:.3f}" if p_notch is not None else ""
                log(f"#{STATE['frames']:4d} {label:6s} p_cat={p_cat:.4f}{extra} {fps_smooth:.1f} FPS")

            time.sleep(max(0.0, args.interval - (time.perf_counter() - iter_start)))
        except Exception as exc:  # 单帧异常别让推理线程退出
            log(f"单帧处理失败：{exc}")
            time.sleep(0.2)


def cloud_loop(vision, interval: float) -> None:
    """后台低频云端复核：只在当前帧判为猫时调用 DeepSeek，结果写入 STATE['cloud']。

    单独线程、不占推理循环：云端一次 1.5~6s，不能拖慢本地 3s/帧的节奏；
    没有猫就把结果清空，避免画面切走后还挂着上一只猫的云端结论。
    """
    while True:
        time.sleep(max(1.0, interval))
        with STATE_LOCK:
            label = STATE["label"]
            roi = STATE.get("roi")
            ident = STATE["identity"]
        if label != "cat" or roi is None:
            with STATE_LOCK:
                if STATE.get("cloud") is not None:
                    STATE["cloud"] = None
            continue
        try:
            res = vision.analyze_cat(
                roi, candidates=CLOUD["candidates"] or None, refs=CLOUD["refs"] or None
            )
        except Exception as exc:  # 断网/超时 fail-closed：只记录错误，不碰本地判定
            with STATE_LOCK:
                STATE["cloud"] = {"ok": False, "error": str(exc)[:200], "ts": round(time.time() - STATE["started"], 1)}
            log(f"云端复核失败：{exc}")
            continue
        res["ts"] = round(time.time() - STATE["started"], 1)
        res["local"] = {
            "name": (ident or {}).get("name"),
            "similarity": (ident or {}).get("similarity"),
            "decision": (ident or {}).get("decision"),
        }
        with STATE_LOCK:
            STATE["cloud"] = res
        log(
            f"云端复核：{res.get('identity')} conf={res.get('confidence')} "
            f"{res.get('latency_ms')}ms ｜ {res.get('description', '')}"
        )


def stall_watchdog(timeout: float) -> None:
    """摄像头 V4L2 超时后 capture_array() 会永久阻塞，页面就停在最后一帧。

    看门狗发现 frames 超过 timeout 秒没变化就退出进程，交给 systemd 的
    Restart=always 重新初始化摄像头；比整个服务假死好排查。
    """
    deadline = time.time() + 120
    while True:
        with STATE_LOCK:
            frames = STATE["frames"]
        if frames > 0:
            break
        if time.time() > deadline:
            log("120s 内没有拿到第一帧，退出")
            os._exit(1)
        time.sleep(5)

    last = frames
    changed_at = time.time()
    while True:
        time.sleep(5)
        with STATE_LOCK:
            frames = STATE["frames"]
        if frames != last:
            last = frames
            changed_at = time.time()
        elif time.time() - changed_at > timeout:
            log(f"采集 {timeout:.0f}s 没有新帧（摄像头可能超时），退出等待 systemd 重启")
            os._exit(1)


PAGE = """<!doctype html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>猫识别 · 摄像头实时验证</title>
<style>
 body{margin:0;background:#12141a;color:#e8e8e8;font-family:system-ui,Segoe UI,sans-serif}
 header{padding:12px 16px;background:#1b1e27;display:flex;gap:16px;align-items:center;flex-wrap:wrap}
 h1{font-size:16px;margin:0;font-weight:600}
 .pill{padding:4px 10px;border-radius:999px;background:#2a2f3d;font-size:13px}
 #lab{font-weight:700;font-size:15px}
 .wrap{display:flex;gap:16px;padding:16px;flex-wrap:wrap}
 .left{flex:1 1 640px;min-width:320px}
 .right{flex:0 1 320px;min-width:280px}
 img{width:100%;border-radius:10px;background:#000;display:block}
 table{width:100%;border-collapse:collapse;font-size:13px}
 td{padding:3px 6px;border-bottom:1px solid #262b36}
 .cat{color:#2ecc71;font-weight:600}.notcat{color:#e74c3c;font-weight:600}
 .notched{color:#2ecc71;font-weight:600}.intact{color:#f39c12;font-weight:600}
 .uncertain{color:#95a5a6;font-weight:600}
 button{background:#2f6fed;color:#fff;border:0;padding:8px 14px;border-radius:8px;cursor:pointer}
 .hint{font-size:12px;color:#8b93a7;padding:0 16px 16px;line-height:1.6}
.warn{display:none}
.warn.on{display:block;margin:0 16px 12px;padding:10px 14px;border-radius:8px;
          background:#4a1d1d;border:1px solid #a33;color:#ffd9d9;font-size:13px}
.cloudbox{display:none;margin:0 16px 12px;padding:10px 14px;border-radius:8px;
          background:#16233d;border:1px solid #2f6fed;color:#dbe6ff;font-size:13px;line-height:1.6}
.cloudbox.on{display:block}
.regbox{display:none;margin:0 16px 12px;padding:10px 14px;border-radius:8px;
        background:#17301f;border:1px solid #2fa860;color:#d9ffe6;font-size:13px;
        align-items:center;gap:8px;flex-wrap:wrap}
.regbox.on{display:flex}
.regbox input{padding:6px 10px;border-radius:6px;border:1px solid #2fa860;
              background:#0e1f15;color:#fff;font-size:13px;min-width:180px}
.regbox button{padding:6px 12px;border-radius:6px;border:0;background:#2fa860;color:#fff;
               font-size:13px;cursor:pointer}
.regbox button:disabled{opacity:.6;cursor:default}
#regMsg{opacity:.95}
.histwrap{margin:0 16px 16px;padding:12px 14px;border-radius:10px;background:#101827;
          border:1px solid #24324d;color:#dbe6ff;font-size:13px}
.histwrap h3{margin:0 0 6px;font-size:14px;color:#fff}
.histwrap .sum{margin-bottom:8px;color:#9fd4ff}
.histwrap table{width:100%;border-collapse:collapse}
.histwrap td{padding:4px 6px;border-bottom:1px solid #1c2940;font-size:12px;white-space:nowrap}
.histwrap td.nm{color:#ffd479;font-weight:600}
.histwrap td.dim{color:#8fa3c4}
 /* kiosk：只留全屏画面，给树莓派桌面快捷方式 / Chromium --kiosk 用 */
 body.kiosk{overflow:hidden;background:#000;cursor:none}
 body.kiosk header,body.kiosk .right,body.kiosk .hint,body.kiosk #warn,body.kiosk .cloudbox,body.kiosk .regbox,body.kiosk .histwrap{display:none}
 body.kiosk .wrap{padding:0;gap:0;display:block}
 body.kiosk .left{min-width:0}
 body.kiosk img{width:100vw;height:100vh;object-fit:contain;border-radius:0}
 #kstatus{display:none}
 body.kiosk #kstatus{display:block;position:fixed;left:50%;bottom:24px;transform:translateX(-50%);
   padding:8px 16px;border-radius:999px;background:rgba(0,0,0,.72);color:#fff;font-size:14px}
 body.kiosk #kstatus.ok{display:none}
</style></head><body>
<header>
  <h1>猫识别 · 剪耳（绝育）判定</h1>
  <span class="pill">判定：<span id="lab">--</span></span>
  <span class="pill" id="neuPill" style="display:none">绝育：<span id="neu">--</span></span>
  <span class="pill" id="colorPill" style="display:none">花色：<span id="color">--</span></span>
  <span class="pill" id="idPill" style="display:none">猫档案：<span id="catName">--</span> <span id="sim">--</span></span>
  <span class="pill" id="cloudPill" style="display:none">云端复核：<span id="cloudTxt">--</span></span>
  <span class="pill">p_cat：<span id="p">--</span></span>
  <span class="pill"><span id="fps">--</span> FPS</span>
  <span class="pill">帧数 <span id="n">0</span></span>
  <span class="pill">画面亮度 <span id="lum">--</span></span>
  <span class="pill" id="link">●</span>
  <button onclick="snap()">保存快照</button>
  <button id="cloudBtn" onclick="cloudNow()">云端复核</button>
  <button id="regBtn" onclick="openReg()">登记建档</button>
</header>
<div id="warn"></div>
<div id="cloudBox" class="cloudbox"></div>
<div id="regBox" class="regbox">
  <span>🪪 把画面里这只猫登记为新档案：</span>
  <input id="regName" maxlength="20" placeholder="名字，如 小白" autocomplete="off">
  <button id="regSave" onclick="registerCat()">保存档案</button>
  <span id="regMsg"></span>
</div>
<div id="kstatus"></div>
<div class="wrap">
  <div class="left"><img id="s" alt="等待画面…"></div>
  <div class="right"><table id="hist"></table></div>
</div>
<div class="histwrap" id="histWrap">
  <h3>📋 识别历史（今日到访）</h3>
  <div class="sum" id="histToday">加载中…</div>
  <table><tbody id="histEvents"></tbody></table>
</div>
<div class="hint">
 判定分两级：先看画面里有没有猫，有猫再判剪耳（绝育）状态。
 若画面上下颠倒，用 <code>--rotate 180</code> 启动。快照存在树莓派的 /dev/shm/shots。
</div>
<script>
let lastFrameTs = 0, lastOk = Date.now();
const img = document.getElementById('s');
const kstatus = document.getElementById('kstatus');
// /kiosk 或 ?kiosk=1：整页只留画面
let kpath = location.pathname;
while (kpath.length > 1 && kpath.endsWith('/')) kpath = kpath.slice(0, -1);
const KIOSK = kpath === '/kiosk'
  || new URLSearchParams(location.search).has('kiosk');
if (KIOSK) document.body.classList.add('kiosk');

const NEU_TEXT = {notched: '已剪耳 · 已绝育', intact: '未剪耳 · 未绝育',
                  uncertain: '看不清 · 不下结论', nocat: '没有猫', cat: '—'};
const NEU_SHORT = {notched: '已剪耳', intact: '未剪耳', uncertain: '看不清', nocat: '—', cat: ''};

// 用轮询单帧代替 MJPEG 长连接：连接断了能自己恢复，不会永远卡在旧帧上。
// 现场 WiFi 带宽很紧：先看 /stats 的 frames，只有推理出了新帧才下载 /frame.jpg；
// 同一时刻最多只允许一个图片请求在途，避免慢连接下请求越积越多、浏览器连接被占满。
let pulling = false;
let lastFrames = -1;
let pullTimer = 0;

function setLink(text, color, kioskClass, kioskText){
  const link = document.getElementById('link');
  link.textContent = text;
  link.style.color = color;
  if (kstatus) {
    kstatus.className = kioskClass;
    if (kioskText !== undefined) kstatus.textContent = kioskText;
  }
}

function pull(){
  if (pulling) return;
  pulling = true;
  const url = '/frame.jpg?t=' + Date.now();
  clearTimeout(pullTimer);
  img.onload = () => {
    clearTimeout(pullTimer);
    pulling = false;
    lastOk = Date.now();
    setLink('● 在线', '#2ecc71', 'ok');
  };
  img.onerror = () => {
    clearTimeout(pullTimer);
    pulling = false;
    lastFrames = -1;  // 下一轮 /stats 再试这张
    setLink('● 断线重连中', '#e74c3c', '', '断线重连中…');
  };
  pullTimer = setTimeout(() => {
    if (!pulling) return;
    img.onload = img.onerror = null;
    img.src = '';
    pulling = false;
    lastFrames = -1;
    setLink('● 加载超时，重试中', '#e74c3c', '', '画面加载超时，重试中…');
  }, 8000);
  img.src = url;
}

async function refresh(){
  const ac = new AbortController();
  const cut = setTimeout(() => ac.abort(), 5000);
  try{
    const r = await fetch('/stats', {cache: 'no-store', signal: ac.signal});
    const d = await r.json();
    const lab = document.getElementById('lab');
    lab.textContent = d.label === 'cat' ? 'CAT（是猫）' : 'NOT CAT（不是猫）';
    lab.className = d.label === 'cat' ? 'cat' : 'notcat';
    document.getElementById('p').textContent = d.p_cat.toFixed(4);
    document.getElementById('fps').textContent = d.fps.toFixed(1);
    document.getElementById('n').textContent = d.frames;
    document.getElementById('lum').textContent = d.luma.toFixed(0);

    const neuPill = document.getElementById('neuPill');
    if (d.ear_enabled) {
      neuPill.style.display = '';
      const neu = document.getElementById('neu');
      neu.textContent = NEU_TEXT[d.verdict] || '—';
      neu.className = d.verdict === 'notched' ? 'notched'
        : (d.verdict === 'intact' ? 'intact' : '');
    }

    const colorPill = document.getElementById('colorPill');
    if (colorPill) {
      if (d.color) {
        colorPill.style.display = '';
        document.getElementById('color').textContent =
          d.color + (d.p_color != null ? ' ' + d.p_color.toFixed(2) : '');
      } else {
        colorPill.style.display = 'none';
      }
    }

    const idPill = document.getElementById('idPill');
    if (idPill) {
      const ident = d.identity;
      if (ident && ident.decision) {
        idPill.style.display = '';
        const dec = {matched: '已匹配', ambiguous: '待确认', unknown: '未建档'}[ident.decision] || ident.decision;
        document.getElementById('catName').textContent =
          ident.name ? (ident.name + (ident.nickname ? '（' + ident.nickname + '）' : '')) : dec;
        document.getElementById('sim').textContent =
          ident.similarity != null ? '相似度 ' + Number(ident.similarity).toFixed(2) + ' · ' + dec
          : (ident.color_label ? '花色 ' + ident.color_label : dec);
      } else {
        idPill.style.display = 'none';
      }
    }

    // 识别到猫但不在档案里（unknown / ambiguous）自动弹出建档框；点头部按钮也可手动打开
    const regBox = document.getElementById('regBox');
    if (regBox) {
      const ident0 = d.identity;
      const needReg = d.label === 'cat' && ident0 &&
        (ident0.decision === 'unknown' || ident0.decision === 'ambiguous');
      if (needReg || (d.label === 'cat' && regPinned)) regBox.classList.add('on');
      else regBox.classList.remove('on');
    }
    // 建档采样进行中：显示已采帧数（推理约 3s 一帧，3 帧约 6~8 秒）
    if (d.register) {
      const regMsgNow = document.getElementById('regMsg');
      if (regMsgNow) {
        regMsgNow.textContent = d.register.stage === 'saving'
          ? '正在计算特征并保存档案…'
          : '采样中 ' + d.register.progress + '/' + d.register.target + ' 帧（保持猫在画面里别动）…';
      }
    }

    const cloudPill = document.getElementById('cloudPill');
    const cloudBox = document.getElementById('cloudBox');
    const c = d.cloud;
    if (cloudPill) {
      if (c && c.ok) {
        cloudPill.style.display = '';
        const who = (c.identity === 'none') ? '不在档案'
          : (c.identity === 'unclear' || !c.identity) ? '不确定' : c.identity;
        document.getElementById('cloudTxt').textContent =
          who + (c.confidence != null ? ' ' + Number(c.confidence).toFixed(2) : '');
        cloudBox.className = 'cloudbox on';
        cloudBox.textContent = '☁ 云端复核（' + (c.latency_ms ? (c.latency_ms / 1000).toFixed(1) + 's' : '')
          + '）：' + (c.description || '') + (c.reason ? ' ｜ ' + c.reason : '');
      } else if (c && c.error) {
        cloudPill.style.display = '';
        document.getElementById('cloudTxt').textContent = '不可用';
        cloudBox.className = 'cloudbox';
      } else {
        cloudPill.style.display = 'none';
        cloudBox.className = 'cloudbox';
      }
    }

    const w = document.getElementById('warn');
    if (d.luma < 25) {
      w.textContent = '⚠️ 画面几乎全黑（亮度 ' + d.luma.toFixed(0) + '/255）：镜头可能被挡住了，或者手机贴太近把镜头盖住了。';
      w.className = 'warn on';
    } else if (d.luma > 235) {
      w.textContent = '⚠️ 画面过曝（亮度 ' + d.luma.toFixed(0) + '/255）：手机屏幕太近/太亮，往后退一点。';
      w.className = 'warn on';
    } else {
      w.className = 'warn';
    }

    document.getElementById('hist').innerHTML = d.history.map(h =>
      `<tr><td>${h.t.toFixed(1)}s</td><td class="${h.label}">${h.label.toUpperCase()}</td><td>${h.p_cat.toFixed(4)}</td><td class="${h.verdict}">${NEU_SHORT[h.verdict] || ''}</td><td>${h.cat_name || (h.similarity != null ? '未知猫' : '')}</td></tr>`
    ).join('');

    if (d.frames !== lastFrames) {  // 只有推理出新帧才拉图
      lastFrames = d.frames;
      pull();
    }
  }catch(e){}finally{ clearTimeout(cut); }
  setTimeout(refresh, 600);
}
async function snap(){ await fetch('/snapshot', {method:'POST'}); alert('已保存到 /dev/shm/shots'); }
let regPinned = false;
function openReg(){
  regPinned = true;
  const box = document.getElementById('regBox');
  if (box) box.classList.add('on');
  const input = document.getElementById('regName');
  if (input) input.focus();
}
async function registerCat(){
  const input = document.getElementById('regName');
  const msg = document.getElementById('regMsg');
  const btn = document.getElementById('regSave');
  const name = (input && input.value || '').trim();
  if (!name) { msg.textContent = '先填个名字'; if (input) input.focus(); return; }
  if (btn) btn.disabled = true;
  msg.textContent = '开始采样建档，请让猫保持在画面里…';
  try{
    const r = await fetch('/cat/register', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({name: name})
    });
    const d = await r.json();
    if (!d.ok) {
      msg.textContent = d.error || '建档失败';
    } else {
      msg.textContent = '✅ 已建档 #' + d.cat.cat_id + ' ' + d.cat.name + '（' + d.cat.color + '）· 再拍同一只猫就会显示已匹配';
      input.value = '';
      regPinned = false;
      setTimeout(() => { if (msg.textContent.startsWith('✅')) msg.textContent = ''; }, 5000);
    }
  }catch(e){ msg.textContent = '请求失败（服务不可达）'; }
  if (btn) btn.disabled = false;
}
async function cloudNow(){
  const btn = document.getElementById('cloudBtn');
  if (btn) { btn.disabled = true; btn.textContent = '云端复核中…'; }
  try{
    const r = await fetch('/cloud/analyze', {method:'POST'});
    const d = await r.json();
    if (!d.ok) alert('云端复核未完成：' + (d.error || '未知错误'));
  }catch(e){ alert('云端复核请求失败（网络或服务不可达）'); }
  if (btn) { btn.disabled = false; btn.textContent = '云端复核'; }
}

async function refreshHistory(){
  try{
    const r = await fetch('/history?limit=12', {cache: 'no-store'});
    const d = await r.json();
    if (d.ok) {
      const t = d.today || {};
      const names = (t.cats || []).map(c => c.name + ' ×' + c.count).join('、');
      document.getElementById('histToday').textContent = '今日共 ' + (t.events || 0) + ' 次到访' +
        (names ? '，见过：' + names : '（还没有记录到猫）');
      const decTxt = {matched: '已匹配', ambiguous: '待确认', unknown: '未建档'};
      const rows = (d.recent || []).map(e => {
        const neu = e.notched === 'notched' ? ' · 已剪耳'
          : (e.notched === 'intact' ? ' · 未剪耳' : '');
        const sim = e.similarity != null ? Number(e.similarity).toFixed(2) : '—';
        return '<tr><td class="dim">' + (e.day ? e.day.slice(5) + ' ' : '') + (e.time || '') + '</td>' +
          '<td class="nm">' + (e.name || '未知猫') + '</td><td>' + (decTxt[e.decision] || e.decision || '') + '</td>' +
          '<td>' + sim + '</td><td class="dim">' + (e.color || '—') + neu + '</td></tr>';
      }).join('');
      document.getElementById('histEvents').innerHTML = rows || '<tr><td class="dim">暂无记录</td></tr>';
    }
  }catch(e){}
  setTimeout(refreshHistory, 5000);
}
refresh();
refreshHistory();
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *a):  # 静音默认访问日志
        pass

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html", "/kiosk", "/kiosk/"):
            body = PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        elif path == "/stats":
            with STATE_LOCK:
                data = {
                    "label": STATE["label"],
                    "p_cat": STATE["p_cat"],
                    "fps": round(STATE["fps"], 2),
                    "frames": STATE["frames"],
                    "luma": round(STATE["luma"], 1),
                    "stream_fps": round(STATE["stream_fps"], 2),
                    "stream_frames": STATE["stream_frames"],
                    "verdict": STATE["verdict"],
                    "p_notch": STATE["p_notch"],
                    "notched": STATE["notched"],
                    "color": STATE["color"],
                    "p_color": STATE["p_color"],
                    "identity": STATE["identity"],
                    "bbox": STATE.get("bbox"),
                    "frame_size": STATE.get("frame_size"),
                    "cloud": STATE.get("cloud"),
                    "register": register_progress(),
                    "ear_enabled": STATE["ear_enabled"],
                    "history": list(STATE["history"]),
                }
            data["temp_c"] = _cpu_temp_c()
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        elif path == "/history":
            hist = HISTORY.get("history")
            if hist is None:
                data = {"ok": False, "error": "识别历史未启用"}
            else:
                try:
                    qs = parse_qs(urlparse(self.path).query)
                    limit = int((qs.get("limit") or ["20"])[0])
                except Exception:
                    limit = 20
                limit = max(1, min(limit, 100))
                data = {"ok": True, **hist.summary(limit=limit)}
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        elif path.startswith(("/frame.jpg", "/snapshot.jpg")):
            with STATE_LOCK:
                jpg = STATE["jpeg"]
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(jpg)))
            self.send_header("Cache-Control", "no-store, max-age=0")
            self.end_headers()
            self.wfile.write(jpg)

        elif path.startswith("/stream"):
            # ?annotated=1 发带 HUD 的帧；默认发原始画面给网页直播间
            annotated = "annotated=1" in self.path or "hud=1" in self.path
            self.send_mjpeg(annotated)

        else:
            self.send_error(404)

    def send_mjpeg(self, annotated: bool) -> None:
        """MJPEG 推流：等新帧到了才写，不做固定间隔轮询。

        消费慢的连接只会让自己掉帧，不会拖慢采集线程，也不会像固定
        sleep 那样把同一帧重复写出去。
        """
        key, counter = ("jpeg", "frames") if annotated else ("stream_jpeg", "stream_frames")
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store, max-age=0")
        self.end_headers()
        last = -1
        try:
            while True:
                with FRAME_READY:
                    if STATE[counter] == last:
                        FRAME_READY.wait(timeout=2.0)
                    jpg = STATE[key]
                    seq = STATE[counter]
                if not jpg or seq == last:
                    continue
                last = seq
                self.wfile.write(b"--frame\r\n")
                self.wfile.write(b"Content-Type: image/jpeg\r\n")
                self.wfile.write(f"Content-Length: {len(jpg)}\r\n\r\n".encode())
                self.wfile.write(jpg)
                self.wfile.write(b"\r\n")
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, data: dict, status: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _cloud_analyze(self) -> None:
        """立即对当前猫 ROI 做一次云端复核（页面按钮 / 外部调用）。"""
        vision = CLOUD.get("vision")
        if vision is None:
            self._json({"ok": False, "error": "云端未启用：启动时加 --cloud deepseek"}, status=503)
            return
        with STATE_LOCK:
            label = STATE["label"]
            roi = STATE.get("roi")
            ident = STATE["identity"]
        if label != "cat" or roi is None:
            self._json({"ok": False, "error": "当前画面没有判定到猫，先让猫进入画面"}, status=409)
            return
        try:
            res = vision.analyze_cat(
                roi, candidates=CLOUD["candidates"] or None, refs=CLOUD["refs"] or None
            )
        except Exception as exc:
            self._json({"ok": False, "error": str(exc)[:200]}, status=502)
            return
        res["ts"] = round(time.time() - STATE["started"], 1)
        res["local"] = {
            "name": (ident or {}).get("name"),
            "similarity": (ident or {}).get("similarity"),
            "decision": (ident or {}).get("decision"),
        }
        with STATE_LOCK:
            STATE["cloud"] = res
        log(f"云端复核(手动)：{res.get('identity')} conf={res.get('confidence')} {res.get('latency_ms')}ms")
        self._json(res)

    def _read_json(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0 or n > 8192:
            return {}
        try:
            data = json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def _cat_register(self) -> None:
        """把当前帧的猫 ROI 当第 1 帧，推理线程继续采满 N 帧后取均值，登记为新档案。"""
        gallery = GALLERY.get("gallery")
        if gallery is None:
            self._json({"ok": False, "error": "档案库未启用：启动时加 --gallery models/cat_gallery.json"}, status=503)
            return
        payload = self._read_json()
        name = str(payload.get("name") or "").strip()[:20]
        if not name:
            self._json({"ok": False, "error": "请先填写猫的名字"}, status=400)
            return
        with STATE_LOCK:
            label = STATE["label"]
            roi = STATE.get("roi")
            ident = dict(STATE["identity"] or {})
            color_label = ident.get("color_label") or STATE.get("color") or ""
        if label != "cat" or roi is None:
            self._json({"ok": False, "error": "当前画面没有判定到猫，先把猫正对镜头再点登记"}, status=409)
            return
        color_cn = COLOR_CN.get(str(color_label), str(color_label or ""))
        target = max(1, int(GALLERY.get("samples") or 1))
        with REGISTER_COND:
            busy = GALLERY.get("pending")
            if busy and not busy.get("done"):
                p = None
            else:
                p = {
                    "name": name,
                    "color": color_cn,
                    "rois": [roi.copy() if hasattr(roi, "copy") else roi],
                    "target": target,
                    "stage": "collecting",
                    "done": False,
                    "result": None,
                    "error": None,
                    "started": time.time(),
                }
                GALLERY["pending"] = p
                REGISTER_COND.notify_all()
        if p is None:
            self._json({"ok": False, "error": "正在为另一只猫建档采样，等它完成再试"}, status=409)
            return
        if len(p["rois"]) >= target:
            _finalize_pending()
        deadline = time.time() + REGISTER_TIMEOUT
        extended = False
        with REGISTER_COND:
            while not p["done"]:
                if time.time() >= deadline:
                    if p.get("stage") == "saving" and not extended:
                        extended = True
                        deadline = time.time() + 10.0
                        continue
                    break
                REGISTER_COND.wait(timeout=0.5)
            done, error, result = p["done"], p.get("error"), p.get("result")
            progress = min(len(p.get("rois", [])), target)
            if done:
                GALLERY["pending"] = None
        if not done:
            self._json({
                "ok": False,
                "error": f"采样超时：{target} 帧只采到 {progress} 帧，请让猫保持在画面里再试",
            }, status=408)
            return
        if error or not result:
            self._json({"ok": False, "error": error or "建档失败"}, status=500)
            return
        self._json({"ok": True, **result})

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path == "/cloud/analyze":
            self._cloud_analyze()
            return
        if path == "/cat/register":
            self._cat_register()
            return
        if path != "/snapshot":
            self.send_error(404)
            return
        out_dir = Path("/dev/shm/shots") if Path("/dev/shm").exists() else Path("shots")
        out_dir.mkdir(parents=True, exist_ok=True)
        with STATE_LOCK:
            raw, label, p_cat = STATE["raw"], STATE["label"], STATE["p_cat"]
        if raw is not None:
            name = out_dir / f"shot_{time.strftime('%H%M%S')}_{label}_{p_cat:.2f}.jpg"
            Image.fromarray(raw).save(name, quality=90)
            log(f"快照已保存 {name}")
        self.send_response(204)
        self.end_headers()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="models/cat_vs_notcat.onnx")
    ap.add_argument("--source", default="csi",
                    help="csi / usb / file:<图片路径>（测试用）")
    ap.add_argument("--device", type=int, default=-1,
                    help="USB 摄像头序号，-1=按设备名自动探测（USB 重枚举后节点号会漂）")
    ap.add_argument("--width", type=int, default=640)
    ap.add_argument("--height", type=int, default=480)
    ap.add_argument("--fps", type=float, default=5.0, help="推理帧率上限")
    ap.add_argument("--stream-fps", type=float, default=8.0,
                    help="直播推流帧率上限（Pi4 1GB 建议 8，再高没收益）")
    ap.add_argument("--jpeg-quality", type=int, default=75, help="推流 JPEG 质量")
    ap.add_argument("--stream-quality", type=int, default=0,
                    help="直播流单独 JPEG 质量（0=跟 --jpeg-quality）")
    ap.add_argument("--stream-scale", type=float, default=1.0,
                    help="直播流单独缩放比例（如 0.75，1.0=不缩放；不影响识别与快照）")
    ap.add_argument("--wb-temp", type=int, default=0,
                    help="锁定白平衡色温（如 4000，需 v4l2-ctl；0=自动白平衡，室内混合光下会漂移）")
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--rotate", type=int, default=0, choices=(0, 90, 180, 270))
    ap.add_argument("--threshold", type=float, default=0.5, help="猫/非猫判定阈值")
    ap.add_argument("--crop", type=float, default=1.0,
                    help="只对画面中央正方形推理（1.0=整帧，猫远时 0.5~0.7）")
    ap.add_argument("--earnotch", default="auto", choices=("auto", "on", "off"),
                    help="剪耳判定：auto=有模型就开，off=只看猫/非猫")
    ap.add_argument("--earnotch-model", default="",
                    help="剪耳 ONNX 路径；留空按平台自动选（Pi 用 resnet18）")
    ap.add_argument("--notch-threshold", type=float, default=None, help="覆盖权重里的剪耳阈值")
    ap.add_argument("--notch-band", type=float, default=None, help="覆盖不确定带宽度")
    ap.add_argument("--color-model", default="",
                    help="花色 7 分类 ONNX 路径；留空=不做花色分类")
    ap.add_argument("--no-tta", action="store_true",
                    help="关掉剪耳模型的水平翻转 TTA（快一倍，但阈值是按 TTA 校准的）")
    ap.add_argument("--detector", default="off", choices=("off", "yolo"),
                    help="先用 YOLOv8n 找猫再判剪耳；off=沿用整帧判断")
    ap.add_argument("--detector-model", default="",
                    help="YOLO ONNX 路径，留空自动找 models/yolov8n_320.onnx")
    ap.add_argument("--det-conf", type=float, default=0.25, help="YOLO 置信度阈值")
    ap.add_argument("--gallery", default="",
                    help="已建档猫特征库 JSON（models/cat_gallery.json）；留空=不做猫档案比对")
    ap.add_argument("--identity-threshold", type=float, default=None,
                    help="覆盖 gallery 里的匹配阈值")
    ap.add_argument("--register-samples", type=int, default=3,
                    help="网页登记建档连续采样的帧数（取特征均值，默认 3 帧）")
    ap.add_argument("--history", default="data/cat_history.json",
                    help="识别历史 JSON 路径；留空=不记录")
    ap.add_argument("--history-cooldown", type=float, default=60.0,
                    help="同一只猫两次到访记录的最小间隔秒数（去重，默认 60s）")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--cloud", default="off", choices=("off", "deepseek"),
                    help="云端视觉复核后端：off / deepseek（需要 DEEPSEEK_API_KEY）")
    ap.add_argument("--cloud-interval", type=float, default=8.0,
                    help="云端复核最小间隔秒数（只在判定到猫时调用，省 token）")
    ap.add_argument("--cloud-model", default="", help="覆盖云端模型名，默认 deepseek-flash")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--stall-timeout", type=float, default=60.0,
                    help="摄像头多少秒没有新帧就退出等待重启（0=关闭看门狗）")
    args = ap.parse_args()
    args.interval = 1.0 / args.fps if args.fps > 0 else 0.0

    from modules.catface.cat_classifier import CatClassifier

    clf = CatClassifier(args.model, intra_op_threads=args.threads)
    log(f"猫/非猫模型 {args.model}")

    notch = None
    if args.earnotch != "off":
        try:
            from modules.earnotch import EarNotchModel

            notch = EarNotchModel(
                model_path=args.earnotch_model or None,
                threshold=args.notch_threshold,
                band=args.notch_band,
                tta=not args.no_tta,
                threads=args.threads,
            )
        except Exception as exc:
            if args.earnotch == "on":
                raise
            log(f"剪耳模型不可用，退回只看猫/非猫：{exc}")
        else:
            log(
                f"剪耳模型 {notch.model_path.name} input={notch.input_size} "
                f"thr={notch.threshold:.2f}±{notch.band:.2f} tta={notch.tta}"
            )

    color_clf = None
    if args.color_model:
        try:
            from modules.catface.color_classifier import ColorClassifier

            color_clf = ColorClassifier(args.color_model, intra_op_threads=args.threads)
            log(f"花色模型 {color_clf.model_path}")
        except Exception as exc:
            log(f"花色模型不可用，跳过花色：{exc}")

    with STATE_LOCK:
        STATE["ear_enabled"] = notch is not None

    detector = None
    if args.detector == "yolo":
        from modules.detect import CatDetector

        detector = CatDetector(
            args.detector_model or None,
            conf_thres=args.det_conf,
            intra_op_threads=args.threads,
        )
        log(
            f"猫体检测 {detector.model_path.name} input={detector.input_size} "
            f"conf={detector.conf_thres}"
        )

    gallery = None
    if args.gallery:
        try:
            from modules.catface.gallery import CatGallery

            gallery = CatGallery(
                args.gallery,
                threshold=args.identity_threshold,
                intra_op_threads=args.threads,
            )
            GALLERY["gallery"] = gallery
            GALLERY["samples"] = max(1, int(args.register_samples))
            log(
                f"猫档案库 {args.gallery}：{len(gallery.entries)} 只猫，"
                f"thr={gallery.threshold:.2f}±{gallery.band:.2f}"
            )
        except Exception as exc:
            log(f"猫档案库不可用，跳过个体识别：{exc}")

    if args.history:
        try:
            from modules.history import CatHistory

            HISTORY["history"] = CatHistory(args.history, cooldown=args.history_cooldown)
            log(
                f"识别历史 {args.history}：已有 {len(HISTORY['history'].events)} 条记录，"
                f"冷却 {args.history_cooldown:.0f}s"
            )
        except Exception as exc:
            log(f"识别历史不可用，跳过：{exc}")

    if args.cloud == "deepseek":
        try:
            from modules.cloud.deepseek_vision import DeepSeekVision

            vision = DeepSeekVision(model=args.cloud_model or None)
            CLOUD["vision"] = vision
            if gallery is not None:
                refresh_cloud_refs(gallery)
            log(
                f"云端复核 {vision.model}：{len(CLOUD['candidates'])} 只档案猫，"
                f"参考照 {len(CLOUD['refs'])} 张，间隔 {args.cloud_interval:.0f}s"
            )
            threading.Thread(target=cloud_loop, args=(vision, args.cloud_interval), daemon=True).start()
        except Exception as exc:
            log(f"云端复核不可用，跳过：{exc}")

    frame_fn, close_fn = open_camera(args)
    threading.Thread(target=capture_frames, args=(args, frame_fn), daemon=True).start()
    threading.Thread(
        target=infer_loop, args=(args, clf, notch, detector, color_clf, gallery), daemon=True
    ).start()

    if args.stall_timeout > 0:
        threading.Thread(
            target=stall_watchdog, args=(args.stall_timeout,), daemon=True
        ).start()

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    log(f"打开 http://<树莓派IP>:{args.port}/ 看实时画面")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("关闭")
    finally:
        server.shutdown()
        close_fn()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
