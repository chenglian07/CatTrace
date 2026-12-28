"""识别历史 CatHistory 的单测：冷却去重、持久化、今日汇总。"""

from __future__ import annotations

import time

from modules.history import CatHistory


def test_record_dedupes_within_cooldown_and_logs_again_after(tmp_path):
    h = CatHistory(tmp_path / "hist.json", cooldown=60)
    t0 = 1_800_000_000.0
    ev1 = h.record("咪咪", 1, 0.95, color="橘白相间", notched="intact", decision="matched", now=t0)
    assert ev1 and ev1["name"] == "咪咪" and ev1["key"] == "cat:1" and ev1["notched"] == "intact"
    assert h.record("咪咪", 1, 0.96, decision="matched", now=t0 + 30) is None  # 冷却期内不重复记
    assert h.record("小黑", 2, 0.94, decision="matched", now=t0 + 31) is not None  # 不同猫互不影响
    assert h.record("咪咪", 1, 0.97, decision="matched", now=t0 + 62) is not None  # 过了冷却再记
    assert len(h.events) == 3


def test_unknown_grouped_and_persisted_across_reload(tmp_path):
    p = tmp_path / "hist.json"
    h = CatHistory(p, cooldown=60)
    t0 = 1_800_000_000.0
    a = h.record(None, None, 0.45, decision="unknown", now=t0)
    assert a and a["name"] == "未知猫" and a["key"] == "unknown" and a["cat_id"] is None
    assert h.record(None, None, 0.44, decision="unknown", now=t0 + 10) is None
    h2 = CatHistory(p, cooldown=60)
    assert len(h2.events) == 1 and h2.events[0]["name"] == "未知猫"
    assert h2.record(None, None, 0.4, decision="unknown", now=t0 + 20) is None  # 重启后冷却仍生效
    assert h2.record(None, None, 0.4, decision="unknown", now=t0 + 90) is not None


def test_summary_today_and_recent_order(tmp_path):
    h = CatHistory(tmp_path / "hist.json", cooldown=0)
    lt = time.localtime()
    day9 = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 9, 0, 0, 0, 0, -1))
    h.record("咪咪", 1, 0.95, color="橘白相间", notched="intact", decision="matched", now=day9 - 86400)  # 昨天
    h.record("咪咪", 1, 0.95, color="橘白相间", notched="intact", decision="matched", now=day9)
    h.record("小黑", 2, 0.9, color="纯黑", decision="ambiguous", now=day9 + 60)
    h.record("咪咪", 1, 0.96, color="橘白相间", notched="intact", decision="matched", now=day9 + 120)
    s = h.summary(limit=2, now=day9 + 3600)
    assert s["today"]["events"] == 3  # 昨天那条不计入今日
    names = {c["name"]: c["count"] for c in s["today"]["cats"]}
    assert names == {"咪咪": 2, "小黑": 1}
    assert s["today"]["cat_count"] == 2
    assert abs(s["today"]["avg_similarity"] - (0.95 + 0.9 + 0.96) / 3) < 1e-4
    assert s["total_events"] == 4
    assert [e["name"] for e in s["recent"]] == ["咪咪", "小黑"]  # 最新在前，limit=2


def test_summary_separates_known_cats_from_unknown(tmp_path):
    """「今日见到几只猫」只数档案猫；陌生猫来访单独计数，不能把多只陌生猫当成同一只。"""
    h = CatHistory(tmp_path / "hist.json", cooldown=0)
    lt = time.localtime()
    day9 = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 9, 0, 0, 0, 0, -1))
    h.record("咪咪", 1, 0.95, decision="matched", now=day9)
    h.record(None, None, 0.52, decision="unknown", now=day9 + 5)
    h.record(None, None, 0.41, decision="unknown", now=day9 + 70)
    s = h.summary(now=day9 + 100)
    assert s["today"]["events"] == 3
    assert s["today"]["cat_count"] == 2  # 兼容旧字段：档案猫 + 「未知猫」一组
    assert s["today"]["known_cat_count"] == 1
    assert s["today"]["unknown_events"] == 2
