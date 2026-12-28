"""猫到访识别历史的本地持久化（轻量 JSON，不依赖数据库）。

每次推理到「猫」且档案比对有结论（matched / ambiguous / unknown）时由推理线程
调用 ``record()``：同一只猫在冷却时间（默认 60s）内反复出现在画面里只记一次到访，
避免 3s 一帧把历史刷爆。unknown 归到「未知猫」一组，方便看今天一共来过几只。

文件默认 ``data/cat_history.json``，只保留最近 ``MAX_EVENTS`` 条；写入用临时文件
+ 原子替换，树莓派突然断电也不会写坏原文件。
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

DEFAULT_PATH = Path("data/cat_history.json")
DEFAULT_COOLDOWN = 60.0
DEFAULT_LIMIT = 20
MAX_EVENTS = 2000


def _day_of(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def _clock(ts: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(ts))


class CatHistory:
    """线程安全的到访记录：追加、去重、按天汇总、最近列表。"""

    def __init__(self, path: str | Path = DEFAULT_PATH, cooldown: float = DEFAULT_COOLDOWN):
        self.path = Path(path)
        self.cooldown = max(0.0, float(cooldown))
        self.lock = threading.Lock()
        self.events: list[dict] = self._load()
        self._last: dict[str, float] = {}
        for ev in self.events:
            key = str(ev.get("key") or "")
            ts = float(ev.get("ts") or 0.0)
            if key and ts > self._last.get(key, 0.0):
                self._last[key] = ts

    def _load(self) -> list[dict]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return []
        events = raw.get("events") if isinstance(raw, dict) else raw
        if not isinstance(events, list):
            return []
        out = []
        for ev in events:
            if isinstance(ev, dict) and ev.get("ts") is not None and ev.get("key"):
                out.append(ev)
        return out[-MAX_EVENTS:]

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "events": self.events}
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    def record(
        self,
        name: str | None = None,
        cat_id: int | None = None,
        similarity: float | None = None,
        color: str = "",
        notched: str | None = None,
        decision: str = "matched",
        now: float | None = None,
    ) -> dict | None:
        """记录一次到访；冷却期内同一只猫返回 None（不重复记）。"""
        now = time.time() if now is None else float(now)
        is_known = decision in ("matched", "ambiguous") and cat_id is not None
        key = f"cat:{int(cat_id)}" if is_known else "unknown"
        display = (name or "").strip() if is_known else "未知猫"
        if not display:
            display = "未知猫"
            key = "unknown"
        with self.lock:
            last = self._last.get(key)
            if last is not None and 0.0 <= now - last < self.cooldown:
                return None
            ev = {
                "ts": round(now, 2),
                "time": _clock(now),
                "day": _day_of(now),
                "key": key,
                "cat_id": int(cat_id) if is_known else None,
                "name": display,
                "decision": decision,
                "similarity": round(float(similarity), 4) if similarity is not None else None,
                "color": color or "",
                "notched": notched or None,
            }
            self.events.append(ev)
            if len(self.events) > MAX_EVENTS:
                self.events = self.events[-MAX_EVENTS:]
                self._last = {}
                for e in self.events:
                    self._last[str(e["key"])] = float(e["ts"])
            self._last[key] = now
            try:
                self.save()
            except Exception:
                pass  # 写盘失败不影响识别主流程
            return ev

    def summary(self, limit: int = DEFAULT_LIMIT, now: float | None = None) -> dict:
        """今日汇总 + 最近 limit 条（最新在前）。"""
        now = time.time() if now is None else float(now)
        today = _day_of(now)
        with self.lock:
            events = list(self.events)
        today_events = [e for e in events if e.get("day") == today]
        cats: dict[str, dict] = {}
        for e in today_events:
            key = str(e.get("key"))
            item = cats.setdefault(
                key,
                {"key": key, "cat_id": e.get("cat_id"), "name": e.get("name"),
                 "count": 0, "last_ts": e.get("ts"), "last_time": e.get("time")},
            )
            item["count"] += 1
            if float(e.get("ts") or 0) >= float(item.get("last_ts") or 0):
                item["last_ts"] = e.get("ts")
                item["last_time"] = e.get("time")
        ranked = sorted(cats.values(), key=lambda c: float(c.get("last_ts") or 0), reverse=True)
        known_count = sum(1 for c in ranked if c.get("key") != "unknown")
        unknown_events = sum(1 for e in today_events if str(e.get("key")) == "unknown")
        sims = [float(e["similarity"]) for e in today_events if e.get("similarity") is not None]
        avg_sim = round(sum(sims) / len(sims), 4) if sims else None
        recent = []
        for e in reversed(events[-max(0, int(limit)):] if limit else []):
            recent.append({
                "ts": e.get("ts"), "time": e.get("time"), "day": e.get("day"),
                "name": e.get("name"), "cat_id": e.get("cat_id"),
                "decision": e.get("decision"), "similarity": e.get("similarity"),
                "color": e.get("color"), "notched": e.get("notched"),
            })
        return {
            "today": {
                "day": today,
                "events": len(today_events),
                "cat_count": len(ranked),
                # cat_count 把「未知猫」也算一只；页面「今日见到几只猫」用 known_cat_count，
                # 陌生猫来访单独用 unknown_events 展示，避免把多只陌生猫误当成同一只
                "known_cat_count": known_count,
                "unknown_events": unknown_events,
                "avg_similarity": avg_sim,
                "cats": ranked,
            },
            "recent": recent,
            "total_events": len(events),
        }


def main() -> int:
    import argparse

    ap = argparse.ArgumentParser(description="查看猫到访识别历史")
    ap.add_argument("--path", default=str(DEFAULT_PATH))
    ap.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    args = ap.parse_args()
    h = CatHistory(args.path)
    print(json.dumps(h.summary(limit=args.limit), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
