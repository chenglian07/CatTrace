"""已建档猫的轻量特征库（Gallery）与相似度比对。

不训练新模型、不依赖 torch / FAISS / 外部服务：直接复用仓库里已有的
``models/color_best.onnx``（YOLOv8n-cls，猫花色 7 分类）的全局平均池化
特征作为视觉嵌入，再融合花色概率与颜色统计特征，与建档向量做余弦比对。

输出遵循 ``contracts/v1/cat_face.schema.json`` 的三态决策：
    matched / ambiguous / unknown

建库（每只猫 3~5 张不同角度的照片）：
    python -m modules.catface.gallery build --dir gallery_data --out models/cat_gallery.json

单张追加：
    python -m modules.catface.gallery add --image cat.jpg --cat-id 1 --name 咪咪 --out models/cat_gallery.json

单张比对：
    python -m modules.catface.gallery match --image query.jpg --gallery models/cat_gallery.json

接入实时流：
    from modules.catface.gallery import CatGallery
    gallery = CatGallery("models/cat_gallery.json")
    identity = gallery.match(roi)
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np
from PIL import Image

from modules.catface.color_classifier import CLASSES, ColorClassifier, _to_rgb_pil

GAP_NODE = "/model.9/pool/GlobalAveragePool_output_0"
DEFAULT_GALLERY = Path("models/cat_gallery.json")
DEFAULT_MODEL = Path("models/color_best.onnx")

W_DEEP = 0.65
W_COLOR = 0.20
W_STATS = 0.15

DEFAULT_THRESHOLD = 0.72
DEFAULT_BAND = 0.07
GALLERY_VERSION = "1.0"


def _l2(v: np.ndarray) -> np.ndarray:
    v = np.asarray(v, dtype=np.float64).ravel()
    n = float(np.linalg.norm(v))
    return v / n if n > 1e-9 else v


def color_stats(img) -> np.ndarray:
    """8 维颜色/纹理统计：白色、黑色、橘色占比，亮度与饱和度分布，边缘密度。

    纯 numpy + OpenCV，毫秒级；对「橘白 vs 纯橘」「纯白 vs 纯黑」这类
    花色差异明显的档案猫有很强辅助区分度。
    """
    pil = _to_rgb_pil(img).resize((128, 128), Image.BILINEAR)
    rgb = np.asarray(pil, dtype=np.float32) / 255.0
    r, g, b = rgb[:, :, 0], rgb[:, :, 1], rgb[:, :, 2]
    mx = rgb.max(axis=2)
    mn = rgb.min(axis=2)
    v = mx
    s = np.where(mx > 1e-6, (mx - mn) / np.maximum(mx, 1e-6), 0.0)
    white = ((v > 0.72) & (s < 0.22)).mean()
    black = (v < 0.22).mean()
    orange = ((r > g + 0.06) & (g > b + 0.02) & (r > 0.45) & (s > 0.20)).mean()
    gray = (s < 0.12).mean()
    edge = (np.abs(np.diff(v, axis=0)).mean() + np.abs(np.diff(v, axis=1)).mean()) / 2.0
    arr = np.array(
        [white, black, orange, gray, float(v.mean()), float(v.std()),
         float(s.mean()), float(edge)],
        dtype=np.float64,
    )
    return _l2(arr)


class CatGallery:
    """已建档猫特征库；加载一次，单帧比对只跑一次 ONNX 前向。"""

    def __init__(
        self,
        gallery_path: str | Path = DEFAULT_GALLERY,
        model_path: str | Path | None = None,
        intra_op_threads: int = 2,
        threshold: float | None = None,
        band: float | None = None,
    ):
        gallery_path = Path(gallery_path)
        if not gallery_path.exists():
            raise FileNotFoundError(
                f"找不到猫档案库：{gallery_path}，先用 `python -m modules.catface.gallery build` 建档"
            )
        self.gallery_path = gallery_path
        data = json.loads(gallery_path.read_text(encoding="utf-8"))
        self.version = str(data.get("version", GALLERY_VERSION))
        self.threshold = float(threshold if threshold is not None else data.get("threshold", DEFAULT_THRESHOLD))
        self.band = float(band if band is not None else data.get("band", DEFAULT_BAND))
        model_path = Path(model_path) if str(model_path or "").strip() else None
        feature_model = DEFAULT_MODEL.with_name("color_features.onnx")
        if model_path is None:
            model_path = Path(data.get("model") or "")
            if not model_path.exists():
                model_path = feature_model if feature_model.exists() else DEFAULT_MODEL
        model_path = Path(model_path)
        if not model_path.exists():
            raise FileNotFoundError(f"找不到特征模型：{model_path}")

        self.color_clf = ColorClassifier(model_path, intra_op_threads=intra_op_threads)
        self.session = self.color_clf.session
        self.input_name = self.color_clf.input_name
        try:
            self.gap_node = GAP_NODE
            self.session.run([self.gap_node], {self.input_name: self.color_clf.preprocess(np.zeros((224, 224, 3), np.uint8))})
        except Exception:
            # 若导出结构变化，退回用 7 类花色概率作为特征
            self.gap_node = None

        self.entries = []
        for e in data.get("entries", []):
            feat = np.asarray(e.get("feature", []), dtype=np.float64)
            if feat.size == 0:
                continue
            item = dict(e)
            item["_feature"] = _l2(feat)
            self.entries.append(item)

    def extract(self, img) -> tuple[np.ndarray, str, float, np.ndarray]:
        """返回 (融合特征向量, 花色名, 花色置信度, 7 类概率)。"""
        x = self.color_clf.preprocess(img)
        outputs = [self.color_clf.output_name]
        if self.gap_node:
            outputs.append(self.gap_node)
        res = self.session.run(outputs, {self.input_name: x})

        raw = np.asarray(res[0], dtype=np.float64)[0].ravel()
        if raw.size == len(CLASSES) and np.all(raw >= -1e-6) and np.all(raw <= 1.0 + 1e-4) and abs(raw.sum() - 1.0) < 0.05:
            probs = raw / raw.sum()
        else:
            z = raw - raw.max()
            e = np.exp(z)
            probs = e / e.sum()
        label = CLASSES[int(np.argmax(probs))]
        conf = float(probs.max())

        if self.gap_node:
            deep = _l2(np.asarray(res[1], dtype=np.float64)[0].ravel())
            feat = _l2(np.concatenate([W_DEEP * deep, W_COLOR * _l2(probs), W_STATS * color_stats(img)]))
        else:
            feat = _l2(np.concatenate([W_COLOR * _l2(probs), W_STATS * color_stats(img)]))
        return feat, label, conf, probs

    def match(self, img) -> dict:
        """与档案库比对，返回三态 identity 字典。"""
        if not self.entries:
            return {"decision": "unknown", "cat_id": None, "name": None,
                    "similarity": 0.0, "gallery_version": self.version, "reason": "empty_gallery"}
        feat, label, conf, _ = self.extract(img)
        scores = sorted(
            ((float(np.dot(feat, e["_feature"])), e) for e in self.entries),
            key=lambda x: x[0],
            reverse=True,
        )
        best_sim, best = scores[0]
        if best_sim >= self.threshold:
            decision = "matched"
        elif best_sim >= self.threshold - self.band:
            decision = "ambiguous"
        else:
            decision = "unknown"

        out = {
            "decision": decision,
            "cat_id": best.get("cat_id") if decision != "unknown" else None,
            "name": best.get("name") if decision != "unknown" else None,
            "nickname": best.get("nickname") if decision != "unknown" else None,
            "color": best.get("color") if decision != "unknown" else None,
            "location": best.get("location") if decision != "unknown" else None,
            "sterilized": best.get("sterilized") if decision != "unknown" else None,
            "feed_count": best.get("feed_count") if decision != "unknown" else None,
            "similarity": round(best_sim, 4),
            "gallery_version": self.version,
            "color_label": label,
            "p_color": round(conf, 4),
            "top": [{"name": e.get("name"), "similarity": round(s, 4)} for s, e in scores[:3]],
        }
        return out

    def _resolve_ref(self, ref: str) -> Path | None:
        if not ref:
            return None
        p = Path(ref)
        if p.is_absolute():
            return p if p.exists() else None
        for base in (Path.cwd(), self.gallery_path.parent, self.gallery_path.parent.parent):
            cand = base / ref
            if cand.exists():
                return cand
        return None

    def ref_images(self, limit: int | None = None) -> list[tuple[str, Image.Image]]:
        """按 entries 顺序返回 (猫名, 参考照)；缺参考照的条目不返回，调用方自行对齐。"""
        out: list[tuple[str, Image.Image]] = []
        for e in self.entries:
            path = self._resolve_ref(str(e.get("ref_image") or ""))
            if path is None:
                continue
            try:
                out.append((e.get("name", "?"), Image.open(path).convert("RGB")))
            except Exception:
                continue
            if limit and len(out) >= limit:
                break
        return out

    def add_images(
        self,
        cat_id: int,
        name: str,
        images: list,
        meta: dict | None = None,
        ref_image=None,
    ) -> dict:
        """用多张照片建档或追加样本，特征取均值后归一化。

        ``ref_image`` 是可选的参考照路径/图片：云端复核时把「待识别图 + 各猫参考照」
        拼成一张图发给 DeepSeek 做比对；不传时自动把第一张图存到 ``gallery_refs/``。
        """
        feats = [self.extract(im)[0] for im in images]
        if not feats:
            raise ValueError("至少需要一张建档图片")
        center = _l2(np.mean(feats, axis=0))

        ref_value = ""
        if ref_image:
            ref_value = str(ref_image)
        else:
            try:
                ref_dir = self.gallery_path.parent / "gallery_refs"
                ref_dir.mkdir(parents=True, exist_ok=True)
                ref_file = ref_dir / f"cat_{int(cat_id)}.jpg"
                first = images[0]
                if isinstance(first, Image.Image):
                    first.convert("RGB").save(ref_file, quality=88)
                else:
                    Image.open(first).convert("RGB").save(ref_file, quality=88)
                ref_value = f"gallery_refs/cat_{int(cat_id)}.jpg"
            except Exception:
                ref_value = ""

        meta = meta or {}
        entry = {
            "cat_id": int(cat_id),
            "name": name,
            "nickname": meta.get("nickname", ""),
            "color": meta.get("color", ""),
            "location": meta.get("location", ""),
            "sterilized": meta.get("sterilized"),
            "feed_count": meta.get("feed_count"),
            "samples": len(images),
            "ref_image": ref_value,
            "feature": [round(float(v), 6) for v in center],
        }
        entry["_feature"] = center
        self.entries = [e for e in self.entries if e.get("cat_id") != int(cat_id)] + [entry]
        self.save()
        return entry

    def save(self) -> None:
        payload = {
            "version": self.version,
            "model": str(self.color_clf.model_path),
            "threshold": self.threshold,
            "band": self.band,
            "_comment": "特征来自 color_best.onnx GAP + 花色概率 + 颜色统计；仅识别已建档猫，非通用猫脸 ReID。",
            "entries": [
                {k: v for k, v in e.items() if not k.startswith("_")}
                for e in self.entries
            ],
        }
        self.gallery_path.parent.mkdir(parents=True, exist_ok=True)
        self.gallery_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _load_cats_meta(data_json: Path | None = None, app_py: Path | None = None) -> dict[int, dict]:
    """从 data.json（优先）或 app.py 默认档案读取昵称/花色/位置，让建档自动对齐档案页。"""
    import ast
    import re

    data_json = data_json or Path("data.json")
    try:
        if data_json.exists():
            cats = json.loads(data_json.read_text(encoding="utf-8")).get("cats", [])
            if cats:
                return {int(c["id"]): c for c in cats}
    except Exception:
        pass
    app_py = app_py or Path("app.py")
    if not app_py.exists():
        return {}
    try:
        text = app_py.read_text(encoding="utf-8")
        m = re.search(r'"cats":\s*(\[.*?\n\s*\]),', text, re.S)
        if not m:
            return {}
        cats = ast.literal_eval(m.group(1))
        return {int(c["id"]): c for c in cats}
    except Exception:
        return {}


def _cli() -> int:
    ap = argparse.ArgumentParser(description="已建档猫 gallery 建库与比对")
    sub = ap.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build", help="从目录批量建档（目录结构：<cat_id>_<名字>/*.jpg）")
    b.add_argument("--dir", required=True)
    b.add_argument("--model", default="", help="留空自动使用 color_features.onnx / color_best.onnx")
    b.add_argument("--out", default=str(DEFAULT_GALLERY))
    b.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    b.add_argument("--band", type=float, default=DEFAULT_BAND)

    a = sub.add_parser("add", help="追加/更新一只猫")
    a.add_argument("--image", action="append", required=True, help="可重复传入多张图")
    a.add_argument("--cat-id", type=int, required=True)
    a.add_argument("--name", required=True)
    a.add_argument("--nickname", default="")
    a.add_argument("--color", default="")
    a.add_argument("--out", default=str(DEFAULT_GALLERY))
    a.add_argument("--model", default="")
    a.add_argument("--ref-image", default="", help="云端复核用的参考照（默认取第一张 --image）")

    m = sub.add_parser("match", help="单张图比对")
    m.add_argument("--image", required=True)
    m.add_argument("--gallery", default=str(DEFAULT_GALLERY))
    m.add_argument("--model", default="")

    s = sub.add_parser("stats", help="列出已建档猫")
    s.add_argument("--gallery", default=str(DEFAULT_GALLERY))

    args = ap.parse_args()

    if args.cmd == "stats":
        data = json.loads(Path(args.gallery).read_text(encoding="utf-8"))
        print(f"gallery v{data.get('version')} threshold={data.get('threshold')} band={data.get('band')}")
        for e in data.get("entries", []):
            print(f"  #{e['cat_id']} {e['name']} ({e.get('color','')}) samples={e.get('samples')} dim={len(e.get('feature',[]))}")
        return 0

    if args.cmd == "match":
        g = CatGallery(args.gallery, model_path=args.model)
        t0 = time.perf_counter()
        out = g.match(args.image)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        print(f"耗时 {(time.perf_counter()-t0)*1000:.1f} ms")
        return 0

    gallery_path = Path(args.out)
    if gallery_path.exists():
        g = CatGallery(gallery_path, model_path=args.model)
        g.threshold = args.threshold if args.cmd == "build" else g.threshold
        g.band = args.band if args.cmd == "build" else g.band
    else:
        g = CatGallery.__new__(CatGallery)
        from modules.catface.color_classifier import ColorClassifier
        g.gallery_path = gallery_path
        g.version = GALLERY_VERSION
        g.threshold = args.threshold if args.cmd == "build" else DEFAULT_THRESHOLD
        g.band = args.band if args.cmd == "build" else DEFAULT_BAND
        feature_model = DEFAULT_MODEL.with_name("color_features.onnx")
        chosen = Path(args.model) if args.model else (feature_model if feature_model.exists() else DEFAULT_MODEL)
        g.color_clf = ColorClassifier(chosen)
        g.session = g.color_clf.session
        g.input_name = g.color_clf.input_name
        g.gap_node = GAP_NODE
        g.entries = []

    cats_meta = _load_cats_meta()
    if args.cmd == "add":
        meta = cats_meta.get(args.cat_id, {})
        meta.update({k: getattr(args, k) for k in ("nickname", "color") if getattr(args, k)})
        entry = g.add_images(
            args.cat_id, args.name, args.image, meta, ref_image=args.ref_image or args.image[0]
        )
        print(f"已建档：#{entry['cat_id']} {entry['name']} samples={entry['samples']}")
        return 0

    root = Path(args.dir)
    count = 0
    for sub in sorted(p for p in root.iterdir() if p.is_dir()):
        import re
        mm = re.match(r"(\d+)[_\-\s]+(.+)", sub.name)
        if not mm:
            continue
        cat_id = int(mm.group(1))
        name = mm.group(2)
        imgs = [p for p in sorted(sub.iterdir()) if p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp")]
        if not imgs:
            continue
        meta = cats_meta.get(cat_id, {"name": name})
        entry = g.add_images(cat_id, meta.get("name", name), imgs, meta, ref_image=imgs[0])
        print(f"已建档：#{entry['cat_id']} {entry['name']} samples={entry['samples']}")
        count += 1
    print(f"完成，共 {count} 只猫，库文件：{gallery_path}")
    return 0


if __name__ == "__main__":
    sys.exit(_cli())
