#!/usr/bin/env python3
"""
私人 YouTube 編輯台 (YouTube Curator)
不用進 YouTube App / 首頁、不看演算法推薦：
1. 透過免費公開 RSS 抓取精選頻道過去 N 天新片（預設 7 天，自動過濾 Shorts 與標題雜訊）
2. 自動抓取字幕並快取在本機，產出 AI 審片用的 output/inbox_YYYY-MM-DD.md
3. 產出可直接在 GitHub Pages 免費發佈、手機與電腦都好讀的純淨閱讀網站 docs/index.html
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
CHANNELS_FILE = ROOT / "channels.json"
STATE_DIR = ROOT / "state"
TRANSCRIPTS_DIR = STATE_DIR / "transcripts"
SEEN_FILE = STATE_DIR / "seen.json"
LATEST_VIDEOS_FILE = STATE_DIR / "latest_videos.json"
OUTPUT_DIR = ROOT / "output"
DOCS_DIR = ROOT / "docs"
DIGEST_FILE = DOCS_DIR / "digest_latest.json"
LEGACY_DIGEST_FILE = OUTPUT_DIR / "digest_latest.json"
HTML_FILE = DOCS_DIR / "index.html"
LEGACY_HTML_FILE = OUTPUT_DIR / "index.html"

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

XML_NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "yt": "http://www.youtube.com/xml/schemas/2015",
    "media": "http://search.yahoo.com/mrss/",
}


def ensure_dirs() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    TRANSCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    DOCS_DIR.mkdir(parents=True, exist_ok=True)


def load_config() -> dict[str, Any]:
    with CHANNELS_FILE.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_config(cfg: dict[str, Any]) -> None:
    with CHANNELS_FILE.open("w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")


def load_seen() -> set[str]:
    if not SEEN_FILE.exists():
        return set()
    try:
        data = json.loads(SEEN_FILE.read_text(encoding="utf-8"))
        return set(data.get("seen_ids", []))
    except Exception:
        return set()


def save_seen(seen_ids: set[str]) -> None:
    ensure_dirs()
    SEEN_FILE.write_text(
        json.dumps({"seen_ids": sorted(seen_ids)}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def http_get(url: str, timeout: int = 15) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def resolve_channel_id(handle_or_url: str) -> tuple[str | None, str | None]:
    """從 @handle 或 YouTube 頻道網址解析出 UC... channel_id 與頻道名稱。"""
    raw = handle_or_url.strip()
    if re.fullmatch(r"UC[\w-]{20,}", raw):
        return raw, None

    if raw.startswith("http://") or raw.startswith("https://"):
        url = raw
        m = re.search(r"/channel/(UC[\w-]{20,})", url)
        if m:
            return m.group(1), None
    else:
        handle = raw if raw.startswith("@") else f"@{raw}"
        url = f"https://www.youtube.com/{handle}"

    page = http_get(url, timeout=15)
    patterns = [
        r'<meta\s+itemprop="identifier"\s+content="(UC[\w-]{20,})"',
        r'"externalId"\s*:\s*"(UC[\w-]{20,})"',
        r'"channelId"\s*:\s*"(UC[\w-]{20,})"',
        r'https://www\.youtube\.com/channel/(UC[\w-]{20,})',
        r'feeds/videos\.xml\?channel_id=(UC[\w-]{20,})',
    ]
    channel_id = None
    for pat in patterns:
        m = re.search(pat, page)
        if m:
            channel_id = m.group(1)
            break

    title = None
    tm = re.search(r'<meta\s+property="og:title"\s+content="([^"]+)"', page)
    if tm:
        title = html.unescape(tm.group(1)).strip()

    return channel_id, title


def fetch_channel_rss(
    channel: dict[str, Any],
    since_dt: datetime,
    max_items: int,
    skip_shorts: bool,
    exclude_keywords: list[str],
) -> tuple[str, list[dict[str, Any]], str | None]:
    cid = channel.get("channel_id", "").strip()
    name = channel.get("name", channel.get("handle", "Unknown"))
    if not cid:
        return name, [], "缺少 channel_id"

    rss_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}"
    try:
        xml_text = http_get(rss_url, timeout=15)
    except Exception as e:
        return name, [], f"RSS 讀取失敗: {e}"

    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as e:
        return name, [], f"RSS XML 解析失敗: {e}"

    videos: list[dict[str, Any]] = []
    lower_excludes = [kw.lower() for kw in exclude_keywords]

    for entry in root.findall("atom:entry", XML_NS):
        vid_el = entry.find("yt:videoId", XML_NS)
        title_el = entry.find("atom:title", XML_NS)
        pub_el = entry.find("atom:published", XML_NS)
        link_el = entry.find("atom:link", XML_NS)
        media_group = entry.find("media:group", XML_NS)

        if vid_el is None or title_el is None or pub_el is None:
            continue

        video_id = (vid_el.text or "").strip()
        title = (title_el.text or "").strip()
        published_str = (pub_el.text or "").strip()
        link = (
            link_el.attrib.get("href", f"https://www.youtube.com/watch?v={video_id}")
            if link_el is not None
            else f"https://www.youtube.com/watch?v={video_id}"
        )

        try:
            pub_dt = datetime.fromisoformat(published_str.replace("Z", "+00:00"))
        except ValueError:
            continue

        if pub_dt < since_dt:
            continue

        if skip_shorts and "/shorts/" in link.lower():
            continue
        title_lower = title.lower()
        if any(kw in title_lower for kw in lower_excludes):
            continue

        description = ""
        views = 0
        thumbnail = f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
        if media_group is not None:
            desc_el = media_group.find("media:description", XML_NS)
            if desc_el is not None and desc_el.text:
                description = desc_el.text.strip()
            thumb_el = media_group.find("media:thumbnail", XML_NS)
            if thumb_el is not None and thumb_el.attrib.get("url"):
                thumbnail = thumb_el.attrib["url"]
            comm_el = media_group.find("media:community", XML_NS)
            if comm_el is not None:
                stats_el = comm_el.find("media:statistics", XML_NS)
                if stats_el is not None:
                    try:
                        views = int(stats_el.attrib.get("views", "0"))
                    except ValueError:
                        views = 0

        videos.append(
            {
                "video_id": video_id,
                "title": title,
                "url": f"https://www.youtube.com/watch?v={video_id}",
                "published": pub_dt.isoformat(),
                "published_date": pub_dt.astimezone().strftime("%Y-%m-%d"),
                "channel": name,
                "handle": channel.get("handle", ""),
                "category": channel.get("category", "未分類"),
                "lang": channel.get("lang", ""),
                "views": views,
                "thumbnail": thumbnail,
                "description": description[:1200],
            }
        )

        if len(videos) >= max_items:
            break

    return name, videos, None


def fetch_transcript_text(video_id: str, preferred_langs: list[str]) -> tuple[str | None, str]:
    """抓取字幕並快取至 state/transcripts/<video_id>.txt，相容 youtube-transcript-api v1.x 與 v0.6.x。"""
    cache_path = TRANSCRIPTS_DIR / f"{video_id}.txt"
    if cache_path.exists():
        cached = cache_path.read_text(encoding="utf-8").strip()
        if cached:
            return cached, "cached"

    try:
        from youtube_transcript_api import YouTubeTranscriptApi
    except ImportError:
        return None, "未安裝 youtube-transcript-api"

    text_parts: list[str] = []
    source_info = ""

    try:
        api = YouTubeTranscriptApi()
        if hasattr(api, "list"):
            tlist = api.list(video_id)
            transcript = None
            try:
                transcript = tlist.find_manually_created_transcript(preferred_langs)
                source_info = f"manual:{transcript.language_code}"
            except Exception:
                try:
                    transcript = tlist.find_generated_transcript(preferred_langs)
                    source_info = f"auto:{transcript.language_code}"
                except Exception:
                    for t in tlist:
                        transcript = t
                        source_info = f"fallback:{t.language_code}"
                        break
            if transcript is not None:
                fetched = transcript.fetch()
                for item in fetched:
                    txt = item.text if hasattr(item, "text") else item.get("text", "")
                    if txt:
                        text_parts.append(txt.replace("\n", " ").strip())
        else:
            fetched = YouTubeTranscriptApi.get_transcript(video_id, languages=preferred_langs)
            source_info = "v0"
            for item in fetched:
                txt = item.get("text", "")
                if txt:
                    text_parts.append(txt.replace("\n", " ").strip())
    except Exception as e:
        return None, f"無字幕或抓取失敗 ({type(e).__name__})"

    full_text = re.sub(r"\s+", " ", " ".join(text_parts)).strip()
    if full_text:
        cache_path.write_text(full_text, encoding="utf-8")
        return full_text, source_info
    return None, "字幕為空"


def sample_transcript(text: str, budget: int = 7000) -> str:
    """均勻抽取開頭、中段、結尾，讓 AI 在有限字數內看到全片架構與重點。"""
    if len(text) <= budget:
        return text
    chunk = budget // 4
    n = len(text)
    p1 = text[:chunk]
    p2 = text[n // 3 : n // 3 + chunk]
    p3 = text[(2 * n) // 3 : (2 * n) // 3 + chunk]
    p4 = text[-chunk:]
    return f"{p1}\n...[中前段略]...\n{p2}\n...[中後段略]...\n{p3}\n...[尾段]...\n{p4}"


def write_inbox_markdown(videos: list[dict[str, Any]], days: int) -> Path:
    today = datetime.now().strftime("%Y-%m-%d")
    inbox_path = OUTPUT_DIR / f"inbox_{today}.md"
    lines: list[str] = [
        f"# 私人 YouTube 編輯台待審素材（{today}｜過去 {days} 天）",
        "",
        f"- 抓取範圍：過去 {days} 天｜精選新片共 **{len(videos)}** 支（已過濾 Shorts 與雜訊）",
        "- 完整字幕快取位置：`state/transcripts/<video_id>.txt`",
        "- 下一步：AI 寫完深度完整筆記存入 `docs/digest_latest.json`，再跑 `curator.py render` 並 `git push`。",
        "",
    ]

    by_cat: dict[str, list[dict[str, Any]]] = {}
    for v in videos:
        by_cat.setdefault(v["category"], []).append(v)

    for cat, items in by_cat.items():
        lines.append(f"## {cat}（{len(items)} 支）")
        lines.append("")
        for idx, v in enumerate(items, 1):
            lines.append(f"### {idx}. [{v['title']}]({v['url']})")
            lines.append(
                f"- **頻道**：{v['channel']}（{v.get('lang', '')}） ｜ **日期**：{v['published_date']} ｜ "
                f"**ID**：`{v['video_id']}` ｜ **觀看**：{v['views']:,}"
            )
            if v.get("description"):
                desc_one = re.sub(r"\s+", " ", v["description"])[:450]
                lines.append(f"- **官方簡介**：{desc_one}")
            transcript = v.get("transcript")
            if transcript:
                snippet = sample_transcript(transcript, budget=7000)
                lines.append(f"- **字幕精華採樣**（{v.get('transcript_status', '')}，全文 {len(transcript)} 字）：")
                lines.append("")
                lines.append(f"> {snippet}")
            else:
                lines.append(f"- **字幕**：{v.get('transcript_status', '未抓取')}")
            lines.append("")

    inbox_path.write_text("\n".join(lines), encoding="utf-8")
    return inbox_path


def load_digest() -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    digest_path = DIGEST_FILE if DIGEST_FILE.exists() else LEGACY_DIGEST_FILE
    digest_map: dict[str, dict[str, Any]] = {}
    digest_meta: dict[str, Any] = {}
    if digest_path.exists():
        try:
            d = json.loads(digest_path.read_text(encoding="utf-8"))
            digest_meta = d.get("meta", {})
            for item in d.get("items", []):
                digest_map[item["video_id"]] = item
        except Exception:
            pass
    return digest_map, digest_meta


def render_html(videos: list[dict[str, Any]] | None = None) -> Path:
    ensure_dirs()
    cfg = load_config()
    github_repo = cfg.get("settings", {}).get("github_repo", "stanmanho/youtube-curator")

    if videos is None:
        if LATEST_VIDEOS_FILE.exists():
            videos = json.loads(LATEST_VIDEOS_FILE.read_text(encoding="utf-8"))
        else:
            videos = []

    digest_map, digest_meta = load_digest()

    merged = []
    for v in videos:
        item = dict(v)
        item.pop("transcript", None)
        ai = digest_map.get(v["video_id"])
        if ai:
            item["ai"] = ai
        merged.append(item)

    merged.sort(
        key=lambda x: (
            x.get("ai", {}).get("score", 0),
            x.get("published", ""),
        ),
        reverse=True,
    )

    categories = sorted({v["category"] for v in merged})
    updated_at = digest_meta.get("updated_at") or datetime.now().strftime("%Y-%m-%d %H:%M")
    window_label = digest_meta.get("window", "過去 7 天")
    editor_note = digest_meta.get(
        "editor_note",
        "零演算法推薦、零 Shorts。每支影片都整理成看完就不用點原片的完整深度筆記，真正想聽原音或看圖表再點進去。",
    )

    data_json = json.dumps(merged, ensure_ascii=False)
    cats_json = json.dumps(categories, ensure_ascii=False)
    actions_url = f"https://github.com/{github_repo}/actions/workflows/refresh.yml"

    page_html = f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <meta name="apple-mobile-web-app-capable" content="yes" />
  <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent" />
  <meta name="apple-mobile-web-app-title" content="YT 精選筆記" />
  <title>私人 YouTube 精選筆記｜看完摘要就不用滑廢片</title>
  <style>
    :root {{
      --bg: #0c0f14;
      --surface: #151a23;
      --surface-2: #1c2330;
      --border: #283142;
      --text: #eef2f7;
      --text-soft: #cbd5e1;
      --muted: #8b98ad;
      --accent: #60a5fa;
      --must: #22c55e;
      --summary: #f59e0b;
      --skip: #64748b;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang TC", "Noto Sans TC", sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.7;
      padding: 20px 14px 80px;
      -webkit-font-smoothing: antialiased;
    }}
    .wrap {{ max-width: 880px; margin: 0 auto; }}
    header {{
      border-bottom: 1px solid var(--border);
      padding-bottom: 16px;
      margin-bottom: 18px;
    }}
    .head-top {{
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 12px;
      flex-wrap: wrap;
    }}
    h1 {{ margin: 0 0 4px; font-size: 22px; letter-spacing: 0.2px; }}
    .sub {{ color: var(--muted); font-size: 13px; margin: 0; }}
    .head-actions {{
      display: flex;
      gap: 8px;
      align-items: center;
      flex-wrap: wrap;
    }}
    .refresh-btn {{
      background: linear-gradient(135deg, #2563eb, #3b82f6);
      color: #fff;
      border: none;
      padding: 9px 14px;
      border-radius: 10px;
      font-size: 13.5px;
      font-weight: 650;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 6px;
      box-shadow: 0 2px 10px rgba(37,99,235,0.3);
    }}
    .refresh-btn:hover {{ filter: brightness(1.08); }}
    .refresh-btn:disabled {{ opacity: 0.6; cursor: wait; }}
    .icon-btn {{
      background: var(--surface);
      color: var(--text-soft);
      border: 1px solid var(--border);
      padding: 8px 11px;
      border-radius: 10px;
      font-size: 13px;
      cursor: pointer;
    }}
    .icon-btn:hover {{ border-color: var(--accent); color: #fff; }}
    .status-bar {{
      display: none;
      margin-top: 10px;
      padding: 10px 13px;
      border-radius: 8px;
      font-size: 13px;
      background: #132033;
      border: 1px solid #264268;
      color: #bfdbfe;
    }}
    .status-bar.show {{ display: block; }}
    .editor-note {{
      margin-top: 12px;
      padding: 12px 14px;
      background: #121822;
      border-left: 3px solid var(--accent);
      border-radius: 8px;
      font-size: 14px;
      color: var(--text-soft);
    }}
    .controls {{
      display: flex;
      flex-wrap: wrap;
      gap: 7px;
      margin-bottom: 10px;
      align-items: center;
    }}
    .controls-row2 {{
      display: flex;
      flex-wrap: wrap;
      gap: 7px;
      margin-bottom: 18px;
      align-items: center;
    }}
    .pill {{
      background: var(--surface);
      color: var(--muted);
      border: 1px solid var(--border);
      padding: 6px 12px;
      border-radius: 999px;
      font-size: 13px;
      cursor: pointer;
      transition: all 0.15s;
    }}
    .pill:hover {{ border-color: var(--accent); color: var(--text); }}
    .pill.active {{ background: var(--accent); color: #07111e; border-color: var(--accent); font-weight: 650; }}
    .pill.must-active {{ background: var(--must); color: #052010; border-color: var(--must); font-weight: 650; }}
    .grid {{ display: flex; flex-direction: column; gap: 16px; }}
    .card {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 18px 18px 16px;
      transition: border-color 0.15s, opacity 0.2s;
    }}
    .card.must-card {{ border-color: rgba(34,197,94,0.38); }}
    .card.done {{ opacity: 0.45; }}
    .top-row {{
      display: flex;
      flex-wrap: wrap;
      gap: 7px;
      align-items: center;
      margin-bottom: 8px;
      font-size: 12.5px;
      color: var(--muted);
    }}
    .badge {{
      display: inline-block;
      padding: 2px 9px;
      border-radius: 6px;
      font-size: 12px;
      font-weight: 650;
    }}
    .badge-cat {{ background: #222b3b; color: #cbd5e1; }}
    .badge-lang {{ background: #1e293b; color: #93c5fd; }}
    .badge-must {{ background: rgba(34,197,94,0.16); color: #4ade80; border: 1px solid rgba(34,197,94,0.35); }}
    .badge-summary {{ background: rgba(245,158,11,0.15); color: #fbbf24; border: 1px solid rgba(245,158,11,0.35); }}
    .badge-skip {{ background: rgba(100,116,139,0.2); color: #94a3b8; }}
    .score {{ color: #fde047; font-weight: 600; letter-spacing: 1px; }}
    .title {{
      font-size: 18.5px;
      font-weight: 700;
      margin: 4px 0 10px;
      color: #fff;
      text-decoration: none;
      display: block;
      line-height: 1.4;
    }}
    .title:hover {{ color: var(--accent); }}
    .one-liner {{
      font-size: 14.5px;
      color: #bfdbfe;
      background: rgba(96,165,250,0.09);
      border: 1px solid rgba(96,165,250,0.18);
      padding: 10px 13px;
      border-radius: 10px;
      margin: 0 0 12px;
      font-weight: 500;
    }}
    .section-label {{
      font-size: 12px;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.6px;
      color: var(--muted);
      margin: 14px 0 8px;
    }}
    .notes-list {{
      display: flex;
      flex-direction: column;
      gap: 10px;
      margin: 0;
      padding: 0;
      list-style: none;
    }}
    .notes-list li {{
      background: var(--surface-2);
      border-radius: 10px;
      padding: 11px 13px;
      font-size: 14.5px;
      color: #e2e8f0;
      border-left: 3px solid #3b82f6;
    }}
    .note-heading {{
      display: block;
      font-weight: 700;
      color: #fff;
      margin-bottom: 3px;
    }}
    .framework-box {{
      margin-top: 12px;
      padding: 11px 13px;
      background: rgba(34,197,94,0.08);
      border: 1px solid rgba(34,197,94,0.22);
      border-radius: 10px;
      font-size: 14px;
      color: #dcfce7;
    }}
    .why-box {{
      margin-top: 10px;
      font-size: 13.5px;
      color: var(--muted);
    }}
    .desc {{
      font-size: 14px;
      color: var(--muted);
      margin: 8px 0 10px;
    }}
    .actions {{
      display: flex;
      gap: 9px;
      align-items: center;
      flex-wrap: wrap;
      margin-top: 14px;
      padding-top: 12px;
      border-top: 1px solid rgba(255,255,255,0.06);
    }}
    .btn {{
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 8px 13px;
      border-radius: 9px;
      font-size: 13px;
      font-weight: 600;
      text-decoration: none;
      cursor: pointer;
      border: 1px solid var(--border);
      background: #202836;
      color: var(--text);
    }}
    .btn-primary {{ background: var(--accent); color: #06101e; border-color: var(--accent); }}
    .btn:hover {{ filter: brightness(1.08); }}
    .collapsed-body {{ display: none; }}
    .empty {{ text-align: center; padding: 48px 16px; color: var(--muted); }}
    dialog {{
      background: var(--surface);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 20px;
      max-width: 480px;
      width: calc(100% - 28px);
    }}
    dialog::backdrop {{ background: rgba(0,0,0,0.72); }}
    dialog h3 {{ margin: 0 0 10px; font-size: 17px; }}
    dialog p {{ font-size: 13.5px; color: var(--text-soft); margin: 8px 0; }}
    dialog input {{
      width: 100%;
      padding: 10px 12px;
      border-radius: 8px;
      border: 1px solid var(--border);
      background: var(--bg);
      color: #fff;
      font-size: 14px;
      margin: 8px 0 12px;
    }}
    .modal-actions {{ display: flex; gap: 8px; justify-content: flex-end; flex-wrap: wrap; }}
    @media (max-width: 600px) {{
      body {{ padding: 14px 12px 72px; }}
      h1 {{ font-size: 20px; }}
      .card {{ padding: 15px 14px; }}
      .title {{ font-size: 17px; }}
    }}
  </style>
</head>
<body>
  <div class="wrap">
    <header>
      <div class="head-top">
        <div>
          <h1>私人 YouTube 精選筆記</h1>
          <p class="sub">範圍：{html.escape(window_label)} ｜ 更新：{html.escape(updated_at)} ｜ 顯示 <span id="count">0</span> 支</p>
        </div>
        <div class="head-actions">
          <button class="refresh-btn" id="refreshBtn" onclick="triggerRefresh()">🔄 重新整理過去 7 天</button>
          <button class="icon-btn" onclick="openModal()" title="設定自動觸發更新">⚙ 設定</button>
        </div>
      </div>
      <div class="status-bar" id="statusBar"></div>
      <div class="editor-note">{html.escape(editor_note)}</div>
    </header>

    <div class="controls" id="catControls"></div>
    <div class="controls-row2" id="filterControls"></div>
    <div class="grid" id="grid"></div>
  </div>

  <dialog id="settingsModal">
    <h3>🔄 重新整理過去 7 天更新設定</h3>
    <p><strong>方式 A（推薦・深度完整 AI 筆記，0 費用）</strong>：<br>
    直接打開手機或電腦的 <strong>Antigravity App / Web</strong>，說一句：<br>
    <code>幫我整理今天的 YouTube 精選</code><br>
    AI 會抓最新 7 天字幕、寫完「看完不用看片」等級的筆記，1 分鐘內自動更新這個網址。</p>
    <hr style="border:none;border-top:1px solid var(--border);margin:14px 0;">
    <p><strong>方式 B（點網頁按鈕直接重抓過去 7 天最新影片清單）</strong>：<br>
    可直接點下方前往 GitHub Actions 按 <code>Run workflow</code>；或者填入一次僅具 <code>Actions: Read & Write</code> 權限的 GitHub Personal Access Token（僅存在你這台裝置的瀏覽器，不上傳），以後按按鈕就能原地觸發更新。</p>
    <input type="password" id="ghTokenInput" placeholder="選填：ghp_... 或 github_pat_...（只存在本機瀏覽器）" />
    <div class="modal-actions">
      <a class="btn" href="{html.escape(actions_url)}" target="_blank" rel="noopener">前往 GitHub Actions ↗</a>
      <button class="btn" onclick="clearToken()">清除 Token</button>
      <button class="btn btn-primary" onclick="saveToken()">儲存設定</button>
      <button class="btn" onclick="closeModal()">關閉</button>
    </div>
  </dialog>

  <script>
    const VIDEOS = {data_json};
    const CATEGORIES = {cats_json};
    const GITHUB_REPO = {json.dumps(github_repo)};
    const ACTIONS_URL = {json.dumps(actions_url)};
    const DONE_KEY = "yt_curator_done_v2";
    const TOKEN_KEY = "yt_curator_gh_token_v1";

    let selectedCat = "全部";
    let selectedLang = "all";
    let onlyMust = false;
    let hideDone = true;
    const expandedSet = new Set();

    // 預設展開「必看原片」與「看摘要就夠」的前幾張，跳過類預設收合
    VIDEOS.forEach(v => {{
      const verdict = v.ai ? (v.ai.verdict || "") : "";
      if (!verdict.includes("跳過")) expandedSet.add(v.video_id);
    }});

    function getDoneSet() {{
      try {{ return new Set(JSON.parse(localStorage.getItem(DONE_KEY) || "[]")); }}
      catch {{ return new Set(); }}
    }}
    function saveDoneSet(set) {{
      localStorage.setItem(DONE_KEY, JSON.stringify([...set]));
    }}
    function toggleDone(id) {{
      const s = getDoneSet();
      if (s.has(id)) s.delete(id); else s.add(id);
      saveDoneSet(s);
      render();
    }}
    function toggleExpand(id) {{
      if (expandedSet.has(id)) expandedSet.delete(id);
      else expandedSet.add(id);
      render();
    }}

    function showStatus(msg) {{
      const bar = document.getElementById("statusBar");
      bar.innerHTML = msg;
      bar.classList.add("show");
    }}

    function openModal() {{
      document.getElementById("ghTokenInput").value = localStorage.getItem(TOKEN_KEY) || "";
      document.getElementById("settingsModal").showModal();
    }}
    function closeModal() {{
      document.getElementById("settingsModal").close();
    }}
    function saveToken() {{
      const val = document.getElementById("ghTokenInput").value.trim();
      if (val) localStorage.setItem(TOKEN_KEY, val);
      closeModal();
      showStatus("已儲存設定！現在點「🔄 重新整理過去 7 天」就會直接在背景觸發 GitHub 更新。");
    }}
    function clearToken() {{
      localStorage.removeItem(TOKEN_KEY);
      document.getElementById("ghTokenInput").value = "";
      showStatus("已清除本機 Token。");
    }}

    async function triggerRefresh() {{
      const token = localStorage.getItem(TOKEN_KEY);
      if (!token) {{
        showStatus(
          `<strong>兩種更新方式：</strong>① 在 <strong>Antigravity App / Web</strong> 說「幫我整理今天的 YouTube 精選」即可產出完整 AI 深度筆記並自動發佈到此頁；` +
          `② 或 <a href="${{ACTIONS_URL}}" target="_blank" style="color:#93c5fd;text-decoration:underline;">點此前往 GitHub Actions 按 Run workflow ↗</a> 立刻重抓過去 7 天新片清單（也可點右上「⚙ 設定」填入一次 Token 以一鍵原地觸發）。`
        );
        return;
      }}
      const btn = document.getElementById("refreshBtn");
      btn.disabled = true;
      btn.textContent = "⏳ 觸發更新中...";
      try {{
        const resp = await fetch(`https://api.github.com/repos/${{GITHUB_REPO}}/actions/workflows/refresh.yml/dispatches`, {{
          method: "POST",
          headers: {{
            "Accept": "application/vnd.github+json",
            "Authorization": `Bearer ${{token}}`,
            "Content-Type": "application/json"
          }},
          body: JSON.stringify({{ ref: "main", inputs: {{ days: "7" }} }})
        }});
        if (resp.status === 204) {{
          showStatus("✅ 已成功觸發 GitHub 重新抓取過去 7 天新片！約 45～60 秒後重新整理本頁即可看到最新列表。（要產出深度 AI 筆記請在 Antigravity 說「幫我整理今天的 YouTube 精選」）");
        }} else {{
          const errText = await resp.text();
          showStatus(`⚠️ 觸發失敗（HTTP ${{resp.status}}）：請檢查 Token 是否有該專案 Actions: Read & Write 權限。<a href="${{ACTIONS_URL}}" target="_blank" style="color:#93c5fd;">改手動開啟 Actions ↗</a>`);
          console.error(errText);
        }}
      }} catch (e) {{
        showStatus(`⚠️ 連線錯誤：${{e.message}}`);
      }} finally {{
        btn.disabled = false;
        btn.textContent = "🔄 重新整理過去 7 天";
      }}
    }}

    function verdictBadge(ai) {{
      if (!ai) return '<span class="badge badge-skip">待 AI 寫深度筆記</span>';
      const v = ai.verdict || "";
      if (v.includes("必看")) return '<span class="badge badge-must">★ 必看原片</span>';
      if (v.includes("摘要") || v.includes("筆記")) return '<span class="badge badge-summary">看這張筆記就夠</span>';
      return '<span class="badge badge-skip">可跳過</span>';
    }}

    function esc(s) {{
      return (s || "").replace(/[&<>"']/g, m => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[m]));
    }}

    function renderControls() {{
      document.getElementById("catControls").innerHTML = ["全部", ...CATEGORIES].map(cat =>
        `<button class="pill ${{selectedCat === cat ? 'active' : ''}}" onclick="setCat('${{cat}}')">${{cat}}</button>`
      ).join("");

      const langOpts = [["all", "中＋英"], ["zh", "只看中文"], ["en", "只看英文"]];
      const langBtns = langOpts.map(([k, label]) =>
        `<button class="pill ${{selectedLang === k ? 'active' : ''}}" onclick="setLang('${{k}}')">${{label}}</button>`
      ).join("");

      document.getElementById("filterControls").innerHTML = `
        ${{langBtns}}
        <button class="pill ${{onlyMust ? 'must-active' : ''}}" onclick="toggleMust()">★ 只看必看原片</button>
        <button class="pill ${{!hideDone ? 'active' : ''}}" onclick="toggleHideDone()">${{hideDone ? '顯示已讀' : '隱藏已讀'}}</button>
      `;
    }}

    function setCat(c) {{ selectedCat = c; render(); }}
    function setLang(l) {{ selectedLang = l; render(); }}
    function toggleMust() {{ onlyMust = !onlyMust; render(); }}
    function toggleHideDone() {{ hideDone = !hideDone; render(); }}

    function renderNotes(ai, v) {{
      if (!ai) {{
        return `<p class="desc">${{esc((v.description || "").slice(0, 260))}}...</p>`;
      }}
      const sections = ai.sections || [];
      const takeaways = ai.takeaways || [];
      let listHtml = "";
      if (sections.length) {{
        listHtml = `
          <div class="section-label">完整重點拆解（看完即掌握全片精華）</div>
          <ul class="notes-list">
            ${{sections.map(s => `<li><span class="note-heading">${{esc(s.heading)}}</span>${{esc(s.detail)}}</li>`).join("")}}
          </ul>
        `;
      }} else if (takeaways.length) {{
        listHtml = `
          <div class="section-label">核心重點</div>
          <ul class="notes-list">
            ${{takeaways.map(t => `<li>${{esc(t)}}</li>`).join("")}}
          </ul>
        `;
      }}
      const fwHtml = ai.takeaway_framework
        ? `<div class="framework-box"><strong>🧠 帶走的新框架 / 啟發：</strong>${{esc(ai.takeaway_framework)}}</div>`
        : "";
      const whyHtml = ai.why_watch
        ? `<div class="why-box"><strong>🧭 要不要點原片：</strong>${{esc(ai.why_watch)}}</div>`
        : "";
      return listHtml + fwHtml + whyHtml;
    }}

    function render() {{
      renderControls();
      const done = getDoneSet();
      const list = VIDEOS.filter(v => {{
        if (selectedCat !== "全部" && v.category !== selectedCat) return false;
        if (selectedLang !== "all" && v.lang !== selectedLang) return false;
        if (hideDone && done.has(v.video_id)) return false;
        if (onlyMust && !(v.ai && (v.ai.verdict || "").includes("必看"))) return false;
        return true;
      }});
      document.getElementById("count").textContent = list.length;
      const grid = document.getElementById("grid");
      if (!list.length) {{
        grid.innerHTML = '<div class="empty">這批都看完了！關掉網頁去忙更有價值的事吧。</div>';
        return;
      }}
      grid.innerHTML = list.map(v => {{
        const isDone = done.has(v.video_id);
        const isExpanded = expandedSet.has(v.video_id);
        const ai = v.ai;
        const isMust = ai && (ai.verdict || "").includes("必看");
        const langLabel = v.lang === "zh" ? "中文" : (v.lang === "en" ? "英文" : "");
        const stars = ai && ai.score ? `<span class="score">${{"★".repeat(ai.score)}}${{'☆'.repeat(5 - ai.score)}}</span>` : "";
        const oneLiner = ai && ai.one_liner ? `<div class="one-liner">💡 ${{esc(ai.one_liner)}}</div>` : "";
        return `
          <article class="card ${{isMust ? 'must-card' : ''}} ${{isDone ? 'done' : ''}}">
            <div class="top-row">
              <span class="badge badge-cat">${{esc(v.category)}}</span>
              ${{langLabel ? `<span class="badge badge-lang">${{langLabel}}</span>` : ""}}
              ${{verdictBadge(ai)}}
              ${{stars}}
              <span>${{esc(v.channel)}}</span>
              <span>· ${{esc(v.published_date)}}</span>
              <span>· ${{(v.views || 0).toLocaleString()}} 次觀看</span>
            </div>
            <a class="title" href="${{esc(v.url)}}" target="_blank" rel="noopener">${{esc(v.title)}}</a>
            ${{oneLiner}}
            <div class="${{isExpanded ? '' : 'collapsed-body'}}">
              ${{renderNotes(ai, v)}}
            </div>
            <div class="actions">
              <button class="btn" onclick="toggleExpand('${{v.video_id}}')">${{isExpanded ? '▲ 收合完整筆記' : '▼ 展開完整筆記'}}</button>
              <a class="btn btn-primary" href="${{esc(v.url)}}" target="_blank" rel="noopener">看原片 ↗</a>
              <button class="btn" onclick="toggleDone('${{v.video_id}}')">${{isDone ? '↺ 恢復未讀' : '✓ 已讀 / 收掉'}}</button>
            </div>
          </article>
        `;
      }}).join("");
    }}

    render();
  </script>
</body>
</html>
"""
    HTML_FILE.write_text(page_html, encoding="utf-8")
    LEGACY_HTML_FILE.write_text(page_html, encoding="utf-8")
    return HTML_FILE


def cmd_fetch(args: argparse.Namespace) -> int:
    ensure_dirs()
    cfg = load_config()
    settings = cfg.get("settings", {})
    days = args.days or settings.get("default_days", 7)
    max_per = args.max_per_channel or settings.get("max_per_channel", 3)
    skip_shorts = settings.get("skip_shorts", True)
    exclude_kw = settings.get("exclude_title_keywords", [])
    pref_langs = settings.get("preferred_transcript_langs", ["zh-Hant", "zh-TW", "zh-Hans", "zh", "en"])

    channels = cfg.get("channels", [])
    config_dirty = False

    need_resolve = [c for c in channels if not c.get("channel_id")]
    if need_resolve:
        print(f"正在解析 {len(need_resolve)} 個頻道的 channel_id...")
        with ThreadPoolExecutor(max_workers=6) as ex:
            fut_map = {ex.submit(resolve_channel_id, c["handle"]): c for c in need_resolve}
            for fut in as_completed(fut_map):
                c = fut_map[fut]
                try:
                    cid, title = fut.result()
                    if cid:
                        c["channel_id"] = cid
                        if not c.get("name") and title:
                            c["name"] = title
                        config_dirty = True
                        print(f"  ✓ {c['name']} ({c['handle']}) -> {cid}")
                    else:
                        print(f"  ✗ 無法解析 {c['name']} ({c['handle']})")
                except Exception as e:
                    print(f"  ✗ 解析失敗 {c['name']} ({c['handle']}): {e}")
        if config_dirty:
            save_config(cfg)

    since_dt = datetime.now(timezone.utc) - timedelta(days=days)
    seen = set() if args.all else load_seen()
    all_videos: list[dict[str, Any]] = []

    print(f"\n正在從 {len(channels)} 個精選頻道抓取過去 {days} 天新片（自動跳過 Shorts）...")
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = [
            ex.submit(fetch_channel_rss, c, since_dt, max_per, skip_shorts, exclude_kw)
            for c in channels
        ]
        for fut in as_completed(futs):
            cname, vids, err = fut.result()
            if err:
                print(f"  ! {cname}: {err}")
            else:
                fresh = [v for v in vids if v["video_id"] not in seen]
                all_videos.extend(fresh)
                print(f"  ✓ {cname}: {len(fresh)} 支新片")

    all_videos.sort(key=lambda x: x["published"], reverse=True)

    if not args.no_transcript and all_videos:
        print(f"\n正在抓取 {len(all_videos)} 支影片的字幕（已抓過的直接用本機快取）...")
        with ThreadPoolExecutor(max_workers=4) as ex:
            fut_map = {
                ex.submit(fetch_transcript_text, v["video_id"], pref_langs): v
                for v in all_videos
            }
            for fut in as_completed(fut_map):
                v = fut_map[fut]
                text, status = fut.result()
                v["transcript"] = text
                v["transcript_status"] = status
        ok_cnt = sum(1 for v in all_videos if v.get("transcript"))
        print(f"字幕抓取完成：{ok_cnt}/{len(all_videos)} 支成功取得字幕。")

    slim = [{k: val for k, val in v.items() if k != "transcript"} for v in all_videos]
    LATEST_VIDEOS_FILE.write_text(json.dumps(slim, ensure_ascii=False, indent=2), encoding="utf-8")

    inbox_path = write_inbox_markdown(all_videos, days)
    html_path = render_html(all_videos)

    print(f"\n完成！共整理 {len(all_videos)} 支精選新片（過去 {days} 天）：")
    print(f"  - AI 審片素材：{inbox_path}")
    print(f"  - 公開網站頁面：{html_path}")
    return 0


def cmd_add(args: argparse.Namespace) -> int:
    cfg = load_config()
    cid, title = resolve_channel_id(args.target)
    if not cid:
        print(f"錯誤：無法從 {args.target} 解析出頻道 ID")
        return 1
    for c in cfg["channels"]:
        if c.get("channel_id") == cid:
            print(f"頻道已存在：{c['name']} ({cid})")
            return 0
    handle = args.target if args.target.startswith("@") else ""
    m = re.search(r"(@[\w.-]+)", args.target)
    if m:
        handle = m.group(1)
    entry = {
        "name": args.name or title or handle or cid,
        "handle": handle,
        "channel_id": cid,
        "category": args.category,
        "lang": args.lang or "",
        "why": args.note or "",
    }
    cfg["channels"].append(entry)
    save_config(cfg)
    print(f"已新增精選頻道：{entry['name']} [{entry['category']}] ({cid})")
    return 0


def cmd_remove(args: argparse.Namespace) -> int:
    cfg = load_config()
    q = args.query.lower()
    before = len(cfg["channels"])
    cfg["channels"] = [
        c
        for c in cfg["channels"]
        if q not in c.get("name", "").lower()
        and q not in c.get("handle", "").lower()
        and q != c.get("channel_id", "").lower()
    ]
    removed = before - len(cfg["channels"])
    if removed:
        save_config(cfg)
        print(f"已移除 {removed} 個頻道。")
    else:
        print("找不到符合的頻道。")
    return 0


def cmd_list(_args: argparse.Namespace) -> int:
    cfg = load_config()
    by_cat: dict[str, list[dict[str, Any]]] = {}
    for c in cfg.get("channels", []):
        by_cat.setdefault(c.get("category", "未分類"), []).append(c)
    total = len(cfg.get("channels", []))
    print(f"目前共有 {total} 個精選頻道：\n")
    for cat, items in by_cat.items():
        print(f"[{cat}] ({len(items)})")
        for c in items:
            cid = c.get("channel_id") or "(待解析)"
            print(f"  - {c['name']} ({c.get('handle', '')}) [{c.get('lang', '')}] | {cid}")
        print()
    return 0


def cmd_mark_seen(args: argparse.Namespace) -> int:
    seen = load_seen()
    for vid in args.video_ids:
        seen.add(vid.strip())
    save_seen(seen)
    print(f"已標記 {len(args.video_ids)} 支為已看過（累計 {len(seen)} 支）。")
    return 0


def cmd_import_takeout(args: argparse.Namespace) -> int:
    ensure_dirs()
    csv_path = Path(args.csv_path).expanduser()
    if not csv_path.exists():
        print(f"找不到檔案：{csv_path}")
        return 1
    rows = []
    with csv_path.open("r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for r in reader:
            cid = (r.get("Channel Id") or r.get("頻道 ID") or "").strip()
            url = (r.get("Channel Url") or r.get("頻道網址") or "").strip()
            title = (r.get("Channel Title") or r.get("頻道名稱") or "").strip()
            if cid or title:
                rows.append((title, cid, url))

    out_path = OUTPUT_DIR / "takeout_review.md"
    lines = [
        f"# 你的現有 YouTube 訂閱清單（共 {len(rows)} 個）",
        "",
        "把這份檔案交給 AI，說「幫我做訂閱大掃除」，就會自動幫你分類並挑出真正高含金量的頻道放進 `channels.json`。",
        "",
        "| # | 頻道名稱 | Channel ID | 網址 |",
        "|---|---|---|---|",
    ]
    for i, (title, cid, url) in enumerate(rows, 1):
        lines.append(f"| {i} | {title} | `{cid}` | {url} |")

    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"已整理 {len(rows)} 個現有訂閱至：{out_path}")
    return 0


def cmd_render(_args: argparse.Namespace) -> int:
    path = render_html()
    print(f"已重新產生公開網站頁面：{path}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="私人 YouTube 編輯台：不進首頁、先篩再看")
    sub = p.add_subparsers(dest="cmd", required=True)

    pf = sub.add_parser("fetch", help="抓取精選頻道過去 N 天新片與字幕")
    pf.add_argument("--days", type=int, default=None, help="抓取過去幾天新片（預設 7 天）")
    pf.add_argument("--max-per-channel", type=int, default=None, help="每頻道最多抓幾支")
    pf.add_argument("--no-transcript", action="store_true", help="暫不抓字幕（純 RSS 快速模式）")
    pf.add_argument("--all", action="store_true", help="包含已標記看過的影片")
    pf.set_defaults(func=cmd_fetch)

    pa = sub.add_parser("add", help="新增一個精選頻道")
    pa.add_argument("target", help="YouTube 頻道網址、@handle 或 UC... ID")
    pa.add_argument("--category", required=True, help="分類（例：投資與商業、深度說書）")
    pa.add_argument("--name", default="", help="自訂顯示名稱")
    pa.add_argument("--lang", default="", help="語言 zh / en")
    pa.add_argument("--note", default="", help="為什麼值得追蹤")
    pa.set_defaults(func=cmd_add)

    pr = sub.add_parser("remove", help="移除精選頻道")
    pr.add_argument("query", help="頻道名稱、@handle 或 channel_id")
    pr.set_defaults(func=cmd_remove)

    pl = sub.add_parser("list", help="列出所有精選頻道")
    pl.set_defaults(func=cmd_list)

    pm = sub.add_parser("mark-seen", help="標記影片為已看過")
    pm.add_argument("video_ids", nargs="+", help="影片 ID")
    pm.set_defaults(func=cmd_mark_seen)

    pi = sub.add_parser("import-takeout", help="匯入 Google Takeout 的 subscriptions.csv 做大掃除")
    pi.add_argument("csv_path", help="subscriptions.csv 路徑")
    pi.set_defaults(func=cmd_import_takeout)

    pd = sub.add_parser("render", help="重新產生網站頁面 docs/index.html")
    pd.set_defaults(func=cmd_render)

    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
