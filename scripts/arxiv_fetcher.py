#!/usr/bin/env python3
"""arXiv cs.RO 机器人论文抓取器

每30分钟运行一次，抓取arXiv cs.RO类别的最新机器人论文。
输出到 data/arxiv-papers.json，供前端学术专区使用。
"""
import os
import re
import sys
import json
import time
import requests
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo

# 添加 scripts 目录到路径以导入翻译工具
sys.path.insert(0, os.path.dirname(__file__))
from translate_utils import is_english, translate_batch, translate_text

ARXIV_API = "https://export.arxiv.org/api/query"
CATEGORIES = {
    "cs.RO": "Robotics",
    "cs.AI": "Artificial Intelligence",
    "cs.CV": "Computer Vision",
    "cs.LG": "Machine Learning",
}

# ── 具身/机器人闸门（Jack 2026-12-23）──────────────────────────────
# 学术专区只收「机器人 + 具身智能」。查询 cat:cs.RO 会匹配任意挂类，
# 主类别 cs.CV/cs.LG/cs.HC 的 off-topic 论文（人脸/自驾/车辆/医疗）靠交叉
# 挂类混进来。闸门规则：
#   · 主类别 cs.RO → 直接保留（=机器人）。
#   · 非 cs.RO 主类别 → 必须命中 ≥1 个强具身信号才保留；
#     命中 off-topic 词表 且 无强信号 → 丢弃。
# 词表子串匹配（lower）。strong 权重高于 medium，标题权重高于摘要。
EMBODIED_STRONG = [
    "robot", "robotics", "manipul", "locomot", "dexterous", "humanoid",
    "bipedal", "quadruped", "wheeled", "legged", "whole-body", "whole body",
    "gripper", "end-effector", "end effector", "bimanual", "teleoperat",
    "sim-to-real", "sim2real", "sim-to-", "world model", "world action",
    "vla", "vision-language-action", "vision language action", "embodied",
    "egocentric", "ego-centric", "ego centric", "tactile", "force control",
    "actuator", "retargeting", "mocap", "motion capture", "aerial", "uav",
    "swarm", "mobile robot", "grasping", "grasp", "proprioception",
    "locomotion", "walking", "jumping", "climbing", "balancing", "gait",
    "legged", "robot base", "quasi-static", "underactuated", "soft robot",
]
EMBODIED_MEDIUM = [
    "navigation", "slam", "imitation", "reinforcement", "diffusion policy",
    "policy", "foundation model", "odometry", "trajectory", "planning",
    "dynamics", "kinematic", "control", "joint", "actuation", "simulation",
    "autonomous", "multi-robot", "policy learning", "motor", "end-effector",
]
OFFTOPIC_STOP = [
    "smile", "facial", "expression", "face auth", "face recogn",
    "biometric", "identity verification", "road vehicle", "passenger",
    "lane", "intersection", "vehicle", "truck", "driving",
    "autonomous driving", "self-driving", "self driving", "parking",
    "medical", "surgical", "clinical", "patient", "drug", "cancer", "tumor",
    "rehabilitat", "prosthetic", "neural interface", "brain-computer",
    "brain computer", "bci", "dental", "hospital", "smoke", "fire", "disease",
    "diagnosis", "mnist", "cifar", "imagenet",
]


def _dedup_present(tokens):
    """子串去重：'robot'⊂'robotics'、'grasp'⊂'grasping'、'vla'⊂'vision-language-action'
    等只算一个独立信号，防止 'socially aware robotics' 这类 incidental 提及虚增强信号。"""
    toks = sorted(tokens, key=len, reverse=True)
    kept = []
    for t in toks:
        if not any((t != o and t in o) for o in kept):
            kept.append(t)
    return kept


def embodied_relevance(item: dict) -> tuple[list, int, int, bool, float]:
    """返回 (strong_tokens, medium_hits, stop_hits, is_primary_ro, embodied_score)。
    strong_tokens 已子串去重；标题强信号权重 3，全文强信号 1，摘要中等 0.5。"""
    title = (item.get("title") or "").lower()
    abstract = (item.get("summary") or "").lower()
    full = title + " " + abstract
    strong_tokens = _dedup_present([t for t in EMBODIED_STRONG if t in full])
    strong_title = _dedup_present([t for t in EMBODIED_STRONG if t in title])
    medium_hits = sum(1 for t in EMBODIED_MEDIUM if t in full)
    stop_hits = sum(1 for t in OFFTOPIC_STOP if t in full)
    is_primary_ro = (item.get("primary_category") or item.get("category")) == "cs.RO"
    embodied = 3.0 * len(strong_title) + 1.0 * len(strong_tokens) + 0.5 * medium_hits
    return strong_tokens, medium_hits, stop_hits, is_primary_ro, round(embodied, 2)


def gate_embodied(items: list[dict]) -> tuple[list[dict], dict]:
    """应用具身/机器人闸门。
    规则（Jack 2026-12-23）：
      · 命中 off-topic 词表（自驾/车辆/人脸/医疗…）→ 需 ≥2 个独立强具身信号才保留，否则丢弃
        （cs.RO 主类别也含自动驾驶/车辆，不再无条件放行）。
      · 非 off-topic 且主类别 cs.RO → 保留（=机器人）。
      · 其余（非 cs.RO 主类别）→ 有 ≥1 强信号 或 ≥3 中等信号才保留。
    就地写回 embodied_score/relevance，按具身分降序返回。"""
    kept, dropped = [], []
    for item in items:
        strong, medium, stop, is_ro, emb = embodied_relevance(item)
        item["embodied_score"] = emb
        if stop:
            keep = len(strong) >= 2          # off-topic 领域需两个独立机器人/具身信号
        elif is_ro:
            keep = True                      # 干净的机器人主类
        else:
            keep = len(strong) >= 1 or medium >= 3
        # 按具身信号重排相关性：机器人/具身排前，虎嗅通用相关性不再主导
        item["relevance"] = round(min(0.95, 0.40 + 0.08 * min(emb, 10)), 3)
        (kept if keep else dropped).append(item)
    report = {
        "kept": len(kept),
        "dropped": len(dropped),
        "dropped_titles": [d.get("title", "")[:60] for d in dropped][:10],
    }
    kept.sort(key=lambda x: (-x["embodied_score"], -x.get("total_score", 0)))
    return kept, report


def fetch_arxiv_robotics(max_results=20) -> list[dict]:
    """Fetch recent papers from arXiv cs.RO category."""
    params = {
        "search_query": "cat:cs.RO",
        "sortBy": "submittedDate",
        "sortOrder": "descending",
        "max_results": max_results,
    }
    headers = {
        "User-Agent": "AI-News-Radar/1.0 (arXiv fetcher; mailto:radar@example.com)"
    }

    try:
        resp = requests.get(ARXIV_API, params=params, headers=headers, timeout=30)
        resp.raise_for_status()
        return parse_arxiv_response(resp.text)
    except Exception as e:
        print(f"[ARXIV] Fetch error: {e}")
        return []


def parse_arxiv_response(xml_text: str) -> list[dict]:
    """Parse arXiv API XML response."""
    items = []

    # Extract entries
    entries = re.findall(r'<entry>(.*?)</entry>', xml_text, re.DOTALL)
    for entry_xml in entries:
        item = parse_entry(entry_xml)
        if item:
            items.append(item)

    return items


def parse_entry(entry_xml: str) -> dict | None:
    """Parse a single arXiv entry."""
    def extract_tag(tag: str) -> str | None:
        m = re.search(rf'<{tag}[^>]*>(.*?)</{tag}>', entry_xml, re.DOTALL)
        if m:
            return m.group(1).strip()
        return None

    arxiv_id = extract_tag("id")
    if not arxiv_id:
        return None

    # Skip versioned URLs (keep only abs base)
    abs_match = re.search(r'https?://arxiv\.org/abs/([^v]+?)(?:v\d+)?$', arxiv_id)
    if abs_match:
        arxiv_id_clean = abs_match.group(1)
        url = f"https://arxiv.org/abs/{arxiv_id_clean}"
    else:
        url = arxiv_id

    title = extract_tag("title")
    if not title:
        return None
    # Clean title: remove newlines and extra whitespace
    title = re.sub(r'\s+', ' ', title).strip()

    summary = extract_tag("summary")
    if summary:
        summary = re.sub(r'\s+', ' ', summary).strip()

    # Parse published date
    published = extract_tag("published")
    published_at = None
    if published:
        try:
            dt = datetime.fromisoformat(published.replace("Z", "+00:00"))
            published_at = dt.isoformat()
        except Exception:
            pass

    # Extract authors (first 3)
    authors_raw = re.findall(r'<author>\s*<name>(.*?)</name>\s*</author>', entry_xml)
    if len(authors_raw) > 3:
        authors = ", ".join(authors_raw[:3]) + " et al."
    elif authors_raw:
        authors = ", ".join(authors_raw)
    else:
        authors = "Unknown"

    # Extract primary category + full category list.
    # arXiv Atom: 普通 <category term=...> 是所有挂类（含交叉），
    # <arxiv:primary_category term=...> 才是主类别。cat:cs.RO 查询会返回
    # 主类别为 cs.CV/cs.LG/cs.HC 的交叉挂类论文，需靠主类别做具身闸门。
    categories = re.findall(r'<category\s+term="([^"]+)"', entry_xml)
    primary_match = re.search(r'<arxiv:primary_category\s+term="([^"]+)"', entry_xml)
    primary_category = primary_match.group(1) if primary_match else (categories[0] if categories else "cs.RO")
    category = categories[0] if categories else "cs.RO"

    # Extract updated date
    updated = extract_tag("updated")

    return {
        "id": arxiv_id,
        "title": title,
        "url": url,
        "summary": summary or "",
        "authors": authors,
        "category": category,
        "primary_category": primary_category,
        "categories": categories,
        "published_at": published_at,
        "updated_at": updated,
    }


def filter_by_time_window(items: list[dict], window_hours: int = 168) -> list[dict]:
    """Filter papers to the time window.

    FIX (2026-08-06): 用滑动窗口 (默认 36h) 替代 19:00 anchor。
    原因：arXiv 每日新论文约在北京时间 02:00 发布（美国东部 14:00 EST）。
    19:00 anchor 早晨跑会错过整整一个发布日的数据，导致页面 0 条。
    滑动 36h 保证覆盖一次完整发布周期（>24h），又不会展示太旧的。
    """
    shanghai = ZoneInfo('Asia/Shanghai')
    now_sh = datetime.now(shanghai)
    now_ts = datetime.now(timezone.utc).timestamp()

    # 2026-11-10 BUGFIX：原来下限 36h，遇周末/假期 arXiv 不宣布新论文就必然 0 条，
    # 加上守卫「0 条保留旧快照」，学术专区会一路冻结在最后一次有料的批次
    # （实测 11-05 冻结 5 天，而 API 最新一篇是 11-07）。下限抬到 72h 兜住周末，
    # 调用方再传 168（7 天）保证任何 Lull 都不会把专区掏空。
    effective_hours = max(window_hours, 72)
    start_dt = now_sh - timedelta(hours=effective_hours)
    start_ts = start_dt.timestamp()

    filtered = []
    for item in items:
        pub = item.get("published_at")
        if not pub:
            filtered.append(item)
            continue
        try:
            dt = datetime.fromisoformat(pub.replace("Z", "+00:00"))
            if start_ts <= dt.timestamp() <= now_ts:
                filtered.append(item)
        except Exception:
            filtered.append(item)
    return filtered


def main(output_dir: str = "data", window_hours: int = 168):
    print(f"[ARXIV] Fetching latest robotics papers...")
    items = fetch_arxiv_robotics(max_results=60)
    print(f"[ARXIV] Fetched {len(items)} papers")

    filtered = filter_by_time_window(items, window_hours=window_hours)
    print(f"[ARXIV] After {window_hours}h window filter: {len(filtered)} papers")

    # 翻译英文标题（best-effort + 探活，端点挂了不阻塞落盘快照。
    # 2026-12-23 FIX：原来裸调 translate_batch，端点 down 时 60 篇 × 3 次重试
    # 串行 ~150s，cron 写不出新快照 → 学术专区一路冻结（实测停在 12-09）。
    # 现先翻 1 篇探活（down 时 ~5s 返回空）：探活空 → 整批跳过（本轮标题留英文），
    # 探活成功 → 翻前 30 篇。无论如何快照照常写。只翻 30 篇控量。）
    english_titles = [item['title'] for item in filtered if is_english(item['title'])]
    if english_titles:
        print(f"[ARXIV] Translating up to {min(30, len(english_titles))} English titles (best-effort)...")
        try:
            probe_ok = bool(translate_text(english_titles[0]))
        except Exception as e:
            probe_ok = False
            print(f"[ARXIV] translate probe failed: {e}")
        if probe_ok:
            trans_map = translate_batch(english_titles[:30])
            for item in filtered:
                if item['title'] in trans_map and trans_map[item['title']]:
                    item['title_zh'] = trans_map[item['title']]
            print("[ARXIV] Translation done")
        else:
            print("[ARXIV] translate endpoint unreachable — skipping batch (titles stay English this run)")

    # ── 具身/机器人闸门（Jack 2026-12-23）：丢弃 off-topic 交叉挂类论文，具身信号重排 ──
    filtered, gate_report = gate_embodied(filtered)
    print(f"[ARXIV] Embodied gate: kept {gate_report['kept']}, dropped {gate_report['dropped']} "
          f"{gate_report['dropped_titles']}")

    # Jack 2026-09-15: 与主 feed 同用虎嗅选题逻辑校准（arXiv=学术权威、摘要=summary 字段）
    # 2026-12-23: 相关性改用具身闸门分（gate 已写回 relevance/embodied_score），
    # 虎嗅通用相关性不再主导学术专区排序；最后按 embodied_score 终排（机器人优先）。
    try:
        from datetime import timezone as _tz
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from huxiu_score import calibrate_scores
        now_ts = datetime.now(_tz.utc).timestamp()
        for item in filtered:
            item['description'] = item.get('summary', '') or item.get('description', '')
            item['published_at'] = item.get('published') or item.get('published_at')
            item['authority'] = 15  # arXiv = 学术权威（校准映射后 =10 档）
        calibrate_scores(filtered, now_ts)
        filtered.sort(key=lambda x: (-x.get('embodied_score', 0), -x.get('total_score', 0)))
        print(f"[ARXIV] Scored {len(filtered)} papers (huxiu-calibrated, embodied-relevance)")
    except Exception as e:
        print(f"[ARXIV] scoring skipped: {e}")

    os.makedirs(output_dir, exist_ok=True)
    output = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "total_items": len(filtered),
        "items": filtered,
        "embodied_gate": gate_report,
    }
    output_path = os.path.join(output_dir, "arxiv-papers.json")
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)
    print(f"[ARXIV] Saved {len(filtered)} papers to {output_path}")


if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("--output-dir", default="data")
    p.add_argument("--window-hours", type=int, default=168,
                   help="抓取窗口小时数，默认 168（7 天）：arXiv 周末不宣布新论文，窗口太窄会连续 0 条")
    args = p.parse_args()
    main(args.output_dir, args.window_hours)