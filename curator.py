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
EVERGREEN_POOL_FILE = STATE_DIR / "evergreen_pool.json"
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


def get_channel_track_map(cfg: dict[str, Any]) -> dict[str, str]:
    m: dict[str, str] = {}
    for ch in cfg.get("channels", []):
        track = ch.get("track", "evergreen")
        if ch.get("name"):
            m[ch["name"]] = track
        if ch.get("handle"):
            m[ch["handle"]] = track
    return m


def resolve_video_track(v: dict[str, Any], track_map: dict[str, str]) -> str:
    if v.get("track") in ("fresh", "evergreen"):
        return v["track"]
    return track_map.get(v.get("channel", "")) or track_map.get(v.get("handle", "")) or "evergreen"


def load_evergreen_pool() -> list[dict[str, Any]]:
    if not EVERGREEN_POOL_FILE.exists():
        return []
    try:
        data = json.loads(EVERGREEN_POOL_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save_evergreen_pool(pool: list[dict[str, Any]]) -> None:
    ensure_dirs()
    EVERGREEN_POOL_FILE.write_text(
        json.dumps(pool, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def merge_evergreen_pool(
    incoming: list[dict[str, Any]],
    cfg: dict[str, Any],
    excluded_ids: set[str] | None = None,
    seen_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    settings = cfg.get("settings", {})
    max_pool = int(settings.get("max_evergreen_pool", 500))
    exclude_kw = [k.lower() for k in settings.get("exclude_title_keywords", [])]
    track_map = get_channel_track_map(cfg)
    excl = excluded_ids or set()
    seen = seen_ids or set()

    by_id: dict[str, dict[str, Any]] = {}
    for v in load_evergreen_pool():
        if v.get("video_id"):
            by_id[v["video_id"]] = dict(v)

    for v in incoming:
        vid = v.get("video_id")
        if not vid or vid in seen:
            continue
        if resolve_video_track(v, track_map) != "evergreen":
            continue
        slim = {k: val for k, val in v.items() if k != "transcript"}
        slim["track"] = "evergreen"
        if vid in by_id:
            prev = by_id[vid]
            if not slim.get("description") and prev.get("description"):
                slim["description"] = prev["description"]
            if prev.get("published_date") and not slim.get("description"):
                slim["published"] = prev.get("published", slim.get("published", ""))
                slim["published_date"] = prev["published_date"]
        by_id[vid] = slim

    cleaned: list[dict[str, Any]] = []
    for vid, v in by_id.items():
        if vid in excl or vid in seen:
            continue
        if resolve_video_track(v, track_map) != "evergreen":
            continue
        title_lower = (v.get("title") or "").lower()
        if any(kw in title_lower for kw in exclude_kw):
            continue
        v["track"] = "evergreen"
        cleaned.append(v)

    cleaned.sort(key=lambda x: x.get("published", ""), reverse=True)
    if max_pool > 0 and len(cleaned) > max_pool:
        cleaned = cleaned[:max_pool]
    save_evergreen_pool(cleaned)
    return cleaned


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


def _parse_relative_pub_dt(text: str, now_utc: datetime) -> datetime | None:
    s = (text or "").strip().lower()
    if not s or "premier" in s or "waiting" in s or "首播" in s or "等待" in s:
        return None
    if "ago" not in s and "前" not in s:
        return None
    s = s.replace("streamed", "").replace("ago", "").replace("前", "").strip()
    m = re.search(
        r"(\d+)\s*(months?|mos?|mo|weeks?|wks?|w|days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s|years?|yrs?|y|秒|分鐘|分|小時|天|週|周|個月|个月|年)(?:\b|$)",
        s,
    )
    if not m:
        return None
    n = int(m.group(1))
    u = m.group(2)
    if u in ("s", "sec", "secs", "second", "seconds", "秒"):
        delta = timedelta(seconds=n)
    elif u in ("m", "min", "mins", "minute", "minutes", "分", "分鐘"):
        delta = timedelta(minutes=n)
    elif u in ("h", "hr", "hrs", "hour", "hours", "小時"):
        delta = timedelta(hours=n)
    elif u in ("d", "day", "days", "天"):
        delta = timedelta(days=n)
    elif u in ("w", "wk", "wks", "week", "weeks", "週", "周"):
        delta = timedelta(weeks=n)
    elif u in ("mo", "mos", "month", "months", "個月", "个月"):
        delta = timedelta(days=n * 30)
    elif u in ("y", "yr", "yrs", "year", "years", "年"):
        delta = timedelta(days=n * 365)
    else:
        return None
    return now_utc - delta


def _parse_views_text(text: str) -> int:
    s = (text or "").replace("views", "").replace("次觀看", "").replace(",", "").strip().upper()
    m = re.match(r"([\d.]+)\s*([KMB萬万億亿]?)", s)
    if not m:
        return 0
    val = float(m.group(1))
    mult = {
        "": 1,
        "K": 1_000,
        "M": 1_000_000,
        "B": 1_000_000_000,
        "萬": 10_000,
        "万": 10_000,
        "億": 100_000_000,
        "亿": 100_000_000,
    }.get(m.group(2), 1)
    return int(val * mult)


def fetch_channel_page_fallback(
    channel: dict[str, Any],
    since_dt: datetime,
    max_items: int,
    exclude_keywords: list[str],
) -> tuple[str, list[dict[str, Any]], str | None]:
    name = channel.get("name", channel.get("handle", "Unknown"))
    handle = (channel.get("handle") or "").strip()
    cid = (channel.get("channel_id") or "").strip()
    url = f"https://www.youtube.com/{handle}/videos" if handle else f"https://www.youtube.com/channel/{cid}/videos"
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept-Language": "en-US,en;q=0.9",
            },
        )
        with urllib.request.urlopen(req, timeout=18) as resp:
            page_html = resp.read().decode("utf-8", errors="ignore")
    except Exception as e:
        return name, [], f"頻道頁備援讀取失敗: {e}"

    m = re.search(r"var ytInitialData = (\{.*?\});</script>", page_html)
    if not m:
        return name, [], "頻道頁備援解析失敗: 找不到 ytInitialData"
    try:
        data = json.loads(m.group(1))
    except Exception as e:
        return name, [], f"頻道頁備援 JSON 解析失敗: {e}"

    raw_items: list[tuple[str, str, list[str]]] = []

    def walk(o: Any) -> None:
        if isinstance(o, dict):
            if "lockupViewModel" in o:
                lvm = o["lockupViewModel"]
                vid = lvm.get("contentId")
                meta = lvm.get("metadata", {}).get("lockupMetadataViewModel", {})
                title = meta.get("title", {}).get("content", "")
                rows = meta.get("metadata", {}).get("contentMetadataViewModel", {}).get("metadataRows", [])
                parts = [
                    mp.get("text", {}).get("content")
                    for r in rows
                    for mp in r.get("metadataParts", [])
                    if mp.get("text", {}).get("content")
                ]
                if vid and title and len(vid) == 11:
                    raw_items.append((vid, title, parts))
            elif "videoRenderer" in o:
                vr = o["videoRenderer"]
                vid = vr.get("videoId")
                title = "".join(r.get("text", "") for r in vr.get("title", {}).get("runs", []))
                pub = vr.get("publishedTimeText", {}).get("simpleText", "")
                vc = vr.get("viewCountText", {}).get("simpleText", "")
                if vid and title and len(vid) == 11:
                    raw_items.append((vid, title, [vc, pub]))
            else:
                for val in o.values():
                    walk(val)
        elif isinstance(o, list):
            for x in o:
                walk(x)

    walk(data)
    now_utc = datetime.now(timezone.utc)
    lower_excludes = [kw.lower() for kw in exclude_keywords]
    videos: list[dict[str, Any]] = []
    seen_local: set[str] = set()

    for vid, title, parts in raw_items:
        if vid in seen_local:
            continue
        seen_local.add(vid)
        if any(kw in title.lower() for kw in lower_excludes):
            continue
        if any(("premier" in p.lower() or "waiting" in p.lower()) for p in parts):
            continue

        pub_dt = None
        views = 0
        for p in parts:
            if pub_dt is None:
                cand = _parse_relative_pub_dt(p, now_utc)
                if cand is not None:
                    pub_dt = cand
                    continue
            if views == 0 and re.search(r"\d", p):
                views = _parse_views_text(p)

        if pub_dt is None or pub_dt < since_dt:
            continue

        videos.append(
            {
                "video_id": vid,
                "title": title,
                "url": f"https://www.youtube.com/watch?v={vid}",
                "published": pub_dt.isoformat(),
                "published_date": pub_dt.astimezone().strftime("%Y-%m-%d"),
                "channel": name,
                "handle": handle,
                "category": channel.get("category", "未分類"),
                "track": channel.get("track", "evergreen"),
                "lang": channel.get("lang", ""),
                "views": views,
                "thumbnail": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                "description": "",
            }
        )
        if len(videos) >= max_items:
            break

    return name, videos, None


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
    except Exception:
        return fetch_channel_page_fallback(channel, since_dt, max_items, exclude_keywords)

    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return fetch_channel_page_fallback(channel, since_dt, max_items, exclude_keywords)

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
                "track": channel.get("track", "evergreen"),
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
    settings = cfg.get("settings", {})
    github_repo = settings.get("github_repo", "stanmanho/youtube-curator")
    max_fresh = int(settings.get("max_fresh_videos", 10))
    max_evergreen_visible = int(settings.get("max_evergreen_visible", 10))
    exclude_kw = [k.lower() for k in settings.get("exclude_title_keywords", [])]
    track_map = get_channel_track_map(cfg)

    if videos is None:
        if LATEST_VIDEOS_FILE.exists():
            videos = json.loads(LATEST_VIDEOS_FILE.read_text(encoding="utf-8"))
        else:
            videos = []

    digest_map, digest_meta = load_digest()
    excluded_ids = set(digest_meta.get("excluded_ids", []))

    def enrich_and_filter(raw_list: list[dict[str, Any]], expected_track: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        seen_vids: set[str] = set()
        for v in raw_list:
            vid = v.get("video_id")
            if not vid or vid in seen_vids or vid in excluded_ids:
                continue
            if resolve_video_track(v, track_map) != expected_track:
                continue
            title_lower = (v.get("title") or "").lower()
            if any(kw in title_lower for kw in exclude_kw):
                continue
            item = dict(v)
            item.pop("transcript", None)
            item["track"] = expected_track
            ai = digest_map.get(vid)
            if ai:
                verdict = ai.get("verdict") or ""
                if ai.get("exclude") or any(w in verdict for w in ("剔除", "不收", "排除")):
                    continue
                item["ai"] = ai
            seen_vids.add(vid)
            out.append(item)
        return out

    # 1. 時效型（fresh）：永遠取最新發布的前 max_fresh（預設 8）支，過期自動汰換、絕不積壓
    fresh_list = enrich_and_filter(videos, "fresh")
    fresh_list.sort(
        key=lambda x: (x.get("published", ""), x.get("ai", {}).get("score", 0)),
        reverse=True,
    )
    if max_fresh > 0 and len(fresh_list) > max_fresh:
        fresh_list = fresh_list[:max_fresh]
    fresh_list.sort(
        key=lambda x: (x.get("ai", {}).get("score", 0), x.get("published", "")),
        reverse=True,
    )

    # 2. 常青型（evergreen）：合併持久片庫 evergreen_pool.json + 本次新片，不因過 7 天消失
    evergreen_sources = list(videos) + load_evergreen_pool()
    evergreen_pool = enrich_and_filter(evergreen_sources, "evergreen")
    evergreen_pool.sort(
        key=lambda x: (x.get("ai", {}).get("score", 0), x.get("published", "")),
        reverse=True,
    )

    all_for_cats = fresh_list + evergreen_pool
    categories = sorted({v["category"] for v in all_for_cats})
    updated_at = digest_meta.get("updated_at") or datetime.now().strftime("%Y-%m-%d %H:%M")
    window_label = digest_meta.get("window", "過去 7 天")
    editor_note = digest_meta.get(
        "editor_note",
        "零演算法推薦、零 Shorts、零焦慮口水新聞。雙軌設計：上方「時效快訊」保鮮最多 8 支，下方「常青故事與書」每次排 7 支未讀，看過就收掉不再出現。",
    )
    briefing = digest_meta.get("briefing", {})
    academy = digest_meta.get("academy", {})

    fresh_json = json.dumps(fresh_list, ensure_ascii=False)
    evergreen_json = json.dumps(evergreen_pool, ensure_ascii=False)
    cloud_seen_json = json.dumps(sorted(load_seen()), ensure_ascii=False)
    cats_json = json.dumps(categories, ensure_ascii=False)
    briefing_json = json.dumps(briefing, ensure_ascii=False)
    academy_json = json.dumps(academy, ensure_ascii=False)
    actions_url = f"https://github.com/{github_repo}/actions/workflows/refresh.yml"

    page_html = f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <meta name="apple-mobile-web-app-capable" content="yes" />
  <meta name="apple-mobile-web-app-status-bar-style" content="default" />
  <meta name="apple-mobile-web-app-title" content="我的每日晨報" />
  <title>我的每日晨報與 YouTube 精選筆記</title>
  <style>
    :root {{
      --bg: #f8f6f2;
      --surface: #ffffff;
      --surface-soft: #f4f1ea;
      --border: #e5e0d8;
      --border-strong: #d4cdc2;
      --text: #1f2937;
      --text-soft: #475569;
      --muted: #64748b;
      --accent: #2563eb;
      --accent-soft: #eff6ff;
      --must: #15803d;
      --must-bg: #f0fdf4;
      --must-border: #bbf7d0;
      --summary: #b45309;
      --summary-bg: #fffbeb;
      --summary-border: #fde68a;
      --skip: #64748b;
      --skip-bg: #f1f5f9;
      --shadow: 0 1px 3px rgba(15, 23, 42, 0.05), 0 4px 14px rgba(15, 23, 42, 0.04);
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang TC", "Noto Sans TC", sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.72;
      padding: 18px 20px 80px;
      -webkit-font-smoothing: antialiased;
    }}
    .wrap {{ width: 100%; max-width: 100%; margin: 0 auto; }}
    header {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 20px 20px 18px;
      margin-bottom: 20px;
      box-shadow: var(--shadow);
    }}
    .head-top {{
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 12px;
      flex-wrap: wrap;
    }}
    h1 {{ margin: 0 0 4px; font-size: 23px; letter-spacing: 0.2px; color: #0f172a; }}
    .sub {{ color: var(--muted); font-size: 13.5px; margin: 0; }}
    .head-actions {{
      display: flex;
      gap: 8px;
      align-items: center;
      flex-wrap: wrap;
    }}
    .refresh-btn {{
      background: #2563eb;
      color: #ffffff;
      border: none;
      padding: 9px 15px;
      border-radius: 10px;
      font-size: 13.5px;
      font-weight: 600;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 6px;
      box-shadow: 0 2px 8px rgba(37, 99, 235, 0.22);
    }}
    .refresh-btn:hover {{ background: #1d4ed8; }}
    .refresh-btn:disabled {{ opacity: 0.6; cursor: wait; }}
    .icon-btn {{
      background: var(--surface-soft);
      color: var(--text);
      border: 1px solid var(--border);
      padding: 8px 12px;
      border-radius: 10px;
      font-size: 13px;
      font-weight: 500;
      cursor: pointer;
    }}
    .icon-btn:hover {{ border-color: var(--accent); color: var(--accent); }}
    .status-bar {{
      display: none;
      margin-top: 12px;
      padding: 11px 14px;
      border-radius: 10px;
      font-size: 13.5px;
      background: #eff6ff;
      border: 1px solid #bfdbfe;
      color: #1e3a8a;
    }}
    .status-bar.show {{ display: block; }}
    .editor-note {{
      margin-top: 13px;
      padding: 11px 14px;
      background: #fafaf9;
      border-left: 3.5px solid var(--accent);
      border-radius: 8px;
      font-size: 14px;
      color: var(--text-soft);
    }}

    /* 今日晨報四格區 */
    .briefing-section {{
      margin-bottom: 26px;
    }}
    .block-title {{
      font-size: 16px;
      font-weight: 750;
      color: #0f172a;
      margin: 0 0 12px 2px;
      display: flex;
      align-items: center;
      gap: 8px;
    }}
    .briefing-grid {{
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 14px;
    }}
    @media (max-width: 1280px) {{
      .briefing-grid {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
    }}
    .brief-card {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 16px 17px;
      box-shadow: var(--shadow);
    }}
    .brief-card.weather {{ border-top: 3.5px solid #0ea5e9; }}
    .brief-card.us-market {{ border-top: 3.5px solid #16a34a; }}
    .brief-card.tw-news {{ border-top: 3.5px solid #2563eb; }}
    .brief-card.fun {{ border-top: 3.5px solid #f59e0b; background: #fffdf7; }}
    .brief-card h2 {{
      margin: 0 0 10px;
      font-size: 15.5px;
      color: #0f172a;
      display: flex;
      align-items: center;
      gap: 6px;
    }}
    .weather-summary {{
      font-size: 14px;
      font-weight: 600;
      color: #0369a1;
      background: #f0f9ff;
      padding: 8px 11px;
      border-radius: 8px;
      margin-bottom: 10px;
    }}
    .brief-list {{
      margin: 0;
      padding: 0;
      list-style: none;
      display: flex;
      flex-direction: column;
      gap: 9px;
    }}
    .brief-list li {{
      font-size: 14px;
      color: var(--text);
      padding-left: 11px;
      border-left: 2.5px solid #e2e8f0;
    }}
    .brief-list li strong {{
      color: #0f172a;
      display: block;
      margin-bottom: 1px;
    }}
    .brief-tag {{
      display: inline-block;
      font-size: 11.5px;
      font-weight: 600;
      color: var(--muted);
      margin-left: 4px;
    }}

    /* 本週思維學院卡片 */
    .academy-section {{
      margin-bottom: 26px;
    }}
    .academy-card {{
      background: linear-gradient(180deg, #ffffff 0%, #fcfbf8 100%);
      border: 1px solid var(--border);
      border-top: 4px solid #0f4c5c;
      border-radius: 15px;
      padding: 18px 20px;
      box-shadow: var(--shadow);
    }}
    .academy-head {{
      display: flex;
      justify-content: space-between;
      align-items: baseline;
      flex-wrap: wrap;
      gap: 8px;
      margin-bottom: 10px;
    }}
    .academy-title {{
      font-size: 18px;
      font-weight: 750;
      color: #0f172a;
      margin: 0;
    }}
    .academy-meta {{
      font-size: 12.5px;
      color: #0f4c5c;
      background: #ecfeff;
      border: 1px solid #cffafe;
      padding: 2px 10px;
      border-radius: 999px;
      font-weight: 600;
    }}
    .academy-formula {{
      background: #f0f9ff;
      border-left: 3.5px solid #0f4c5c;
      padding: 10px 13px;
      border-radius: 8px;
      font-size: 14px;
      color: #0c4a6e;
      margin: 10px 0 12px;
      font-weight: 550;
    }}
    .academy-link {{
      background: #f0fdf4;
      border: 1px solid #bbf7d0;
      padding: 9px 13px;
      border-radius: 9px;
      font-size: 13.8px;
      color: #14532d;
      margin-bottom: 12px;
    }}
    .academy-q-grid {{
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 10px;
      margin-top: 8px;
    }}
    .academy-q {{
      background: #faf8f3;
      border: 1px solid #e7e1d6;
      border-radius: 10px;
      padding: 11px 13px;
      font-size: 13.8px;
      color: #334155;
    }}
    .academy-q strong {{
      display: block;
      color: #9a3412;
      margin-bottom: 3px;
      font-size: 13.5px;
    }}
    .academy-next {{
      margin-top: 12px;
      font-size: 13px;
      color: var(--muted);
    }}
    @media (max-width: 720px) {{
      .academy-q-grid {{ grid-template-columns: 1fr; }}
    }}

    /* 篩選與影片卡片 */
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
      margin-bottom: 16px;
      align-items: center;
    }}
    .pill {{
      background: var(--surface);
      color: var(--text-soft);
      border: 1px solid var(--border);
      padding: 6px 13px;
      border-radius: 999px;
      font-size: 13px;
      font-weight: 500;
      cursor: pointer;
      transition: all 0.15s;
    }}
    .pill:hover {{ border-color: var(--accent); color: var(--accent); }}
    .pill.active {{ background: #1e293b; color: #ffffff; border-color: #1e293b; font-weight: 600; }}
    .pill.must-active {{ background: var(--must); color: #ffffff; border-color: var(--must); font-weight: 600; }}
    .grid {{
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 16px;
      align-items: start;
    }}
    @media (max-width: 1080px) {{
      .grid {{ grid-template-columns: 1fr; }}
    }}
    .card {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 15px;
      padding: 18px 20px 16px;
      box-shadow: var(--shadow);
      transition: border-color 0.15s, opacity 0.2s;
    }}
    .card.must-card {{
      border: 1.5px solid #86efac;
      box-shadow: 0 2px 12px rgba(22, 163, 74, 0.08);
    }}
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
    .badge-cat {{ background: var(--surface-soft); color: #334155; }}
    .badge-lang {{ background: #eff6ff; color: #1d4ed8; }}
    .badge-must {{ background: var(--must-bg); color: var(--must); border: 1px solid var(--must-border); }}
    .badge-summary {{ background: var(--summary-bg); color: var(--summary); border: 1px solid var(--summary-border); }}
    .badge-skip {{ background: var(--skip-bg); color: var(--skip); }}
    .score {{ color: #d97706; font-weight: 700; letter-spacing: 1px; }}
    .title {{
      font-size: 18.5px;
      font-weight: 750;
      margin: 4px 0 10px;
      color: #0f172a;
      text-decoration: none;
      display: block;
      line-height: 1.42;
    }}
    .title:hover {{ color: var(--accent); }}
    .one-liner {{
      font-size: 14.5px;
      color: #1e3a8a;
      background: #eff6ff;
      border: 1px solid #dbeafe;
      padding: 10px 13px;
      border-radius: 10px;
      margin: 0 0 12px;
      font-weight: 550;
    }}
    .section-label {{
      font-size: 12px;
      font-weight: 700;
      letter-spacing: 0.5px;
      color: var(--muted);
      margin: 14px 0 8px;
    }}
    .notes-list {{
      display: flex;
      flex-direction: column;
      gap: 9px;
      margin: 0;
      padding: 0;
      list-style: none;
    }}
    .notes-list li {{
      background: #faf9f6;
      border: 1px solid #ede9e0;
      border-radius: 10px;
      padding: 11px 14px;
      font-size: 14.5px;
      color: #334155;
      border-left: 3.5px solid #3b82f6;
    }}
    .note-heading {{
      display: block;
      font-weight: 700;
      color: #0f172a;
      margin-bottom: 3px;
    }}
    .framework-box {{
      margin-top: 12px;
      padding: 11px 14px;
      background: #f0fdf4;
      border: 1px solid #bbf7d0;
      border-radius: 10px;
      font-size: 14px;
      color: #14532d;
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
      border-top: 1px solid #f1ece4;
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
      border: 1px solid var(--border-strong);
      background: #ffffff;
      color: var(--text);
    }}
    .btn-primary {{ background: #2563eb; color: #ffffff; border-color: #2563eb; }}
    .btn:hover {{ filter: brightness(0.96); }}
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
      box-shadow: 0 20px 50px rgba(15, 23, 42, 0.2);
    }}
    dialog::backdrop {{ background: rgba(15, 23, 42, 0.45); }}
    dialog h3 {{ margin: 0 0 10px; font-size: 17px; color: #0f172a; }}
    dialog p {{ font-size: 13.5px; color: var(--text-soft); margin: 8px 0; }}
    dialog code {{ background: var(--surface-soft); padding: 2px 6px; border-radius: 5px; font-size: 12.5px; }}
    dialog input {{
      width: 100%;
      padding: 10px 12px;
      border-radius: 8px;
      border: 1px solid var(--border-strong);
      background: #ffffff;
      color: var(--text);
      font-size: 14px;
      margin: 8px 0 12px;
    }}
    .modal-actions {{ display: flex; gap: 8px; justify-content: flex-end; flex-wrap: wrap; }}
    @media (max-width: 720px) {{
      .briefing-grid {{ grid-template-columns: 1fr; }}
    }}
    .track-block {{ margin-top: 24px; }}
    .track-head {{
      display: flex;
      justify-content: space-between;
      align-items: baseline;
      flex-wrap: wrap;
      gap: 8px;
      margin: 0 0 12px 2px;
      padding-left: 11px;
      border-left: 4px solid #2563eb;
    }}
    .track-head.evergreen {{ border-left-color: #b45309; }}
    .track-head h2 {{ margin: 0; font-size: 17px; color: #0f172a; }}
    .track-sub {{ font-size: 13px; color: var(--muted); }}
    .more-box {{
      margin-top: 14px;
      padding: 14px 16px;
      background: #fffdf7;
      border: 1px dashed #d6c7a9;
      border-radius: 12px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 10px;
      font-size: 13.5px;
      color: var(--text-soft);
    }}
    .sync-badge {{
      display: inline-flex;
      align-items: center;
      gap: 5px;
      padding: 5px 10px;
      border-radius: 999px;
      font-size: 12.5px;
      font-weight: 600;
      border: 1px solid var(--border-strong);
      background: #fafaf9;
      color: var(--text-soft);
      cursor: pointer;
    }}
    .sync-badge.ok {{ background: #f0fdf4; color: #15803d; border-color: #bbf7d0; }}
    .sync-badge.warn {{ background: #fffbeb; color: #b45309; border-color: #fde68a; }}
    .sync-badge.err {{ background: #fef2f2; color: #b91c1c; border-color: #fecaca; }}
    @media (max-width: 600px) {{
      body {{ padding: 14px 11px 72px; }}
      h1 {{ font-size: 20px; }}
      header {{ padding: 16px 15px; }}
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
          <h1>☀️ 我的每日晨報與 YouTube 精選</h1>
          <p class="sub">⚡ 時效最新最多 {max_fresh} 支 ＋ 📚 常青配額 {max_evergreen_visible} 支（合計 ≤ {max_fresh + max_evergreen_visible} 支，無積壓壓力） ｜ 更新：{html.escape(updated_at)} ｜ 目前顯示 <span id="count">0</span> 支</p>
        </div>
        <div class="head-actions">
          <button class="sync-badge" id="syncBadge" onclick="openModal()" title="管理跨裝置雲端已讀同步">☁️ 檢查同步中...</button>
          <button class="refresh-btn" id="refreshBtn" onclick="triggerRefresh()">🔄 重新整理最新清單</button>
          <button class="icon-btn" onclick="openModal()" title="設定雲端同步與查看更新方式">⚙ 同步／設定</button>
        </div>
      </div>
      <div class="status-bar" id="statusBar"></div>
      <div class="editor-note">{html.escape(editor_note)}</div>
    </header>

    <section class="briefing-section" id="briefingSection"></section>
    <section class="academy-section" id="academySection"></section>

    <div class="controls" id="catControls"></div>
    <div class="controls-row2" id="filterControls"></div>

    <section class="track-block" id="freshSection">
      <div class="track-head">
        <h2>⚡ 時效動態・最新市場與經濟解析</h2>
        <span class="track-sub" id="freshSub">只留最新 {max_fresh} 支・過期自動汰換，不用補舊聞</span>
      </div>
      <div class="grid" id="freshGrid"></div>
    </section>

    <section class="track-block" id="evergreenSection">
      <div class="track-head evergreen">
        <h2>📚 常青故事・企業興衰／自傳說書／個人修行</h2>
        <span class="track-sub" id="evergreenSub">不限上架日・每次排 {max_evergreen_visible} 支未讀，勾「已讀」後永不再顯示</span>
      </div>
      <div class="grid" id="evergreenGrid"></div>
      <div id="evergreenMore"></div>
    </section>
  </div>

  <dialog id="settingsModal">
    <h3>☁️ 跨裝置雲端已讀同步 ＆ 更新設定</h3>
    <p><strong>一次設定，換手機／換電腦永遠不丟進度：</strong><br>
    勾選「✓ 已讀」時自動同步寫回你自己的 GitHub <code>state/seen.json</code>，連 AI 更新也會自動跳過你看過的影片。</p>
    <p style="background:#fafaf9;border:1px solid var(--border);border-radius:8px;padding:9px 11px;line-height:1.6;">
      <strong>設定步驟（約 1 分鐘）：</strong><br>
      1. <a href="https://github.com/settings/personal-access-tokens/new" target="_blank" rel="noopener" style="color:#1d4ed8;font-weight:600;">點此前往 GitHub 建立 Fine-grained Token ↗</a><br>
      2. Repository access 選 <code>Only select repositories</code> → 勾選 <code>youtube-curator</code><br>
      3. Repository permissions 勾選：<code>Contents: Read and write</code>（同步已讀必選）＋ <code>Actions: Read and write</code>（可選，原地更新清單用）<br>
      4. 產生後貼到下方，手機與電腦各貼一次即可！
    </p>
    <input type="password" id="ghTokenInput" placeholder="貼上 github_pat_...（只存在這台裝置瀏覽器）" />
    <div class="modal-actions">
      <button class="btn" onclick="clearToken()">清除 Token</button>
      <button class="btn btn-primary" onclick="saveToken()">儲存並立即同步</button>
      <button class="btn" onclick="closeModal()">關閉</button>
    </div>
    <hr style="border:none;border-top:1px solid var(--border);margin:14px 0;">
    <p><strong>🔄 怎麼更新今日晨報與深度筆記？</strong><br>
    開手機或電腦的 <strong>Antigravity App / Web</strong> 說「<code>幫我整理今天的 YouTube 精選</code>」，1～2 分鐘重整本頁即可（每天 07:30 也會自動抓新清單，<a href="{html.escape(actions_url)}" target="_blank" rel="noopener" style="color:#1d4ed8;">GitHub Actions ↗</a>）。</p>
  </dialog>

  <script>
    const FRESH_VIDEOS = {fresh_json};
    const EVERGREEN_POOL = {evergreen_json};
    const INITIAL_CLOUD_DONE = {cloud_seen_json};
    const MAX_EVERGREEN_VISIBLE = {max_evergreen_visible};
    const CATEGORIES = {cats_json};
    const BRIEFING = {briefing_json};
    const ACADEMY = {academy_json};
    const GITHUB_REPO = {json.dumps(github_repo)};
    const ACTIONS_URL = {json.dumps(actions_url)};
    const SEEN_API_URL = `https://api.github.com/repos/${{GITHUB_REPO}}/contents/state/seen.json`;
    const DONE_KEY = "yt_curator_done_v2";
    const TOKEN_KEY = "yt_curator_gh_token_v1";

    let selectedCat = "全部";
    let selectedLang = "all";
    let onlyMust = false;
    let hideDone = true;
    const expandedSet = new Set();

    // 首次載入先把內嵌雲端已讀與本機合併，確保第一拍就隱藏已看過
    (() => {{
      try {{
        const local = new Set(JSON.parse(localStorage.getItem(DONE_KEY) || "[]"));
        INITIAL_CLOUD_DONE.forEach(id => local.add(id));
        localStorage.setItem(DONE_KEY, JSON.stringify([...local]));
      }} catch {{}}
    }})();

    [...FRESH_VIDEOS, ...EVERGREEN_POOL].forEach(v => {{
      const verdict = v.ai ? (v.ai.verdict || "") : "";
      if (!verdict.includes("跳過")) expandedSet.add(v.video_id);
    }});

    // 本輪常青配額：打開頁面當下鎖定最多 MAX_EVERGREEN_VISIBLE 支未讀，勾掉時真實倒數不打地鼠
    let evergreenBatchIds = [];
    function initEvergreenBatch() {{
      const done = (() => {{
        try {{ return new Set(JSON.parse(localStorage.getItem(DONE_KEY) || "[]")); }}
        catch {{ return new Set(); }}
      }})();
      evergreenBatchIds = EVERGREEN_POOL
        .filter(v => !done.has(v.video_id))
        .slice(0, MAX_EVERGREEN_VISIBLE)
        .map(v => v.video_id);
    }}
    initEvergreenBatch();

    function loadNextEvergreenBatch() {{
      initEvergreenBatch();
      render();
    }}

    function esc(s) {{
      return (s || "").replace(/[&<>"']/g, m => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[m]));
    }}

    function renderBriefing() {{
      const el = document.getElementById("briefingSection");
      if (!BRIEFING || Object.keys(BRIEFING).length === 0) {{
        el.style.display = "none";
        return;
      }}
      const w = BRIEFING.weather || {{}};
      const us = BRIEFING.us_market || [];
      const tw = BRIEFING.tw_news || [];
      const fun = BRIEFING.fun_bites || [];

      const renderList = (items) => `<ul class="brief-list">${{items.map(it =>
        `<li><strong>${{esc(it.title)}}${{it.tag ? `<span class="brief-tag">· ${{esc(it.tag)}}</span>` : ""}}</strong>${{esc(it.detail)}}</li>`
      ).join("")}}</ul>`;

      el.innerHTML = `
        <div class="block-title">🗞 今日 1 分鐘晨報（零口水、零無聊驚嚇新聞）</div>
        <div class="briefing-grid">
          <div class="brief-card weather">
            <h2>🌤 台灣天氣提醒</h2>
            ${{w.summary ? `<div class="weather-summary">${{esc(w.summary)}}</div>` : ""}}
            ${{w.cities ? renderList(w.cities) : ""}}
          </div>
          <div class="brief-card us-market">
            <h2>📈 美股與宏觀實質動態</h2>
            ${{renderList(us)}}
          </div>
          <div class="brief-card tw-news">
            <h2>🇹🇼 台灣重要建設性新聞</h2>
            ${{renderList(tw)}}
          </div>
          <div class="brief-card fun">
            <h2>☕ 輕鬆有趣小料</h2>
            ${{renderList(fun)}}
          </div>
        </div>
      `;
    }}

    function getDoneSet() {{
      try {{ return new Set(JSON.parse(localStorage.getItem(DONE_KEY) || "[]")); }}
      catch {{ return new Set(); }}
    }}
    function saveDoneSet(set) {{
      localStorage.setItem(DONE_KEY, JSON.stringify([...set]));
    }}

    function utf8ToB64(str) {{
      const bytes = new TextEncoder().encode(str);
      let bin = "";
      bytes.forEach(b => {{ bin += String.fromCharCode(b); }});
      return btoa(bin);
    }}
    function b64ToUtf8(b64) {{
      const bin = atob((b64 || "").replace(/\\s/g, ""));
      const bytes = Uint8Array.from(bin, c => c.charCodeAt(0));
      return new TextDecoder().decode(bytes);
    }}

    function setSyncBadge(state, text) {{
      const el = document.getElementById("syncBadge");
      if (!el) return;
      el.className = "sync-badge" + (state ? " " + state : "");
      el.textContent = text;
    }}

    let pendingAdd = new Set();
    let pendingRemove = new Set();
    let syncTimer = null;
    let isSyncing = false;
    let userTouched = false;

    async function fetchCloudSeenFile(token) {{
      const headers = {{ "Accept": "application/vnd.github+json" }};
      if (token) headers["Authorization"] = `Bearer ${{token}}`;
      const resp = await fetch(`${{SEEN_API_URL}}?ref=main&t=${{Date.now()}}`, {{
        headers,
        cache: "no-store"
      }});
      if (resp.status === 404) return {{ sha: null, ids: [] }};
      if (!resp.ok) throw new Error(`HTTP ${{resp.status}}`);
      const data = await resp.json();
      const parsed = JSON.parse(b64ToUtf8(data.content || ""));
      return {{ sha: data.sha || null, ids: Array.isArray(parsed.seen_ids) ? parsed.seen_ids : [] }};
    }}

    async function pullCloudSeen() {{
      const token = localStorage.getItem(TOKEN_KEY);
      try {{
        const remote = await fetchCloudSeenFile(token);
        const remoteSet = new Set(remote.ids);
        if (token && pendingAdd.size === 0 && pendingRemove.size === 0) {{
          // 已連雲端且沒有待推變更：以雲端為準，完整同步所有裝置（含恢復未讀）
          saveDoneSet(remoteSet);
        }} else {{
          // 未設 Token 或尚有待推變更：先合併雲端已讀進本機
          const merged = getDoneSet();
          remoteSet.forEach(id => merged.add(id));
          pendingRemove.forEach(id => merged.delete(id));
          saveDoneSet(merged);
        }}
        if (!userTouched) initEvergreenBatch();
        render();
        if (token) {{
          setSyncBadge("ok", `☁️ 已同步雲端（已讀 ${{remoteSet.size}} 支）`);
        }} else {{
          setSyncBadge("warn", `☁️ 唯讀同步中（點 ⚙ 貼 Token 即可寫回雲端）`);
        }}
      }} catch (e) {{
        if (token) {{
          setSyncBadge("err", "⚠️ 雲端同步連線失敗（點 ⚙ 檢查 Token）");
        }} else {{
          setSyncBadge("warn", "☁️ 僅本機儲存（點 ⚙ 開啟跨裝置同步）");
        }}
      }}
    }}

    function scheduleCloudSync() {{
      const token = localStorage.getItem(TOKEN_KEY);
      if (!token) {{
        setSyncBadge("warn", "☁️ 僅存本機（點 ⚙ 貼 Token 同步至雲端）");
        return;
      }}
      setSyncBadge("", "☁️ 準備同步雲端...");
      if (syncTimer) clearTimeout(syncTimer);
      syncTimer = setTimeout(() => {{ flushCloudSync(); }}, 1200);
    }}

    async function flushCloudSync(attempt = 1) {{
      const token = localStorage.getItem(TOKEN_KEY);
      if (!token) return;
      if (isSyncing) {{
        syncTimer = setTimeout(() => {{ flushCloudSync(); }}, 1000);
        return;
      }}
      if (pendingAdd.size === 0 && pendingRemove.size === 0) return;

      isSyncing = true;
      setSyncBadge("", "☁️ 同步至 GitHub 中...");
      const addSnap = new Set(pendingAdd);
      const remSnap = new Set(pendingRemove);
      pendingAdd.clear();
      pendingRemove.clear();

      try {{
        const remote = await fetchCloudSeenFile(token);
        const merged = new Set(remote.ids);
        addSnap.forEach(id => merged.add(id));
        remSnap.forEach(id => merged.delete(id));

        const payload = {{
          seen_ids: [...merged].sort(),
          updated_at: new Date().toISOString()
        }};
        const body = {{
          message: "sync: update read progress",
          content: utf8ToB64(JSON.stringify(payload, null, 2) + "\\n"),
          branch: "main"
        }};
        if (remote.sha) body.sha = remote.sha;

        const putResp = await fetch(SEEN_API_URL, {{
          method: "PUT",
          headers: {{
            "Accept": "application/vnd.github+json",
            "Authorization": `Bearer ${{token}}`,
            "Content-Type": "application/json"
          }},
          body: JSON.stringify(body)
        }});

        if (putResp.status === 409 && attempt < 3) {{
          // 遇到 SHA 併發衝突：把快照放回佇列重試
          addSnap.forEach(id => {{ if (!pendingRemove.has(id)) pendingAdd.add(id); }});
          remSnap.forEach(id => {{ if (!pendingAdd.has(id)) pendingRemove.add(id); }});
          isSyncing = false;
          return flushCloudSync(attempt + 1);
        }}
        if (!putResp.ok) {{
          throw new Error(`HTTP ${{putResp.status}}`);
        }}

        // 同步成功：若期間沒有新的點選，與本機對齊
        if (pendingAdd.size === 0 && pendingRemove.size === 0) {{
          saveDoneSet(merged);
        }}
        setSyncBadge("ok", `☁️ 已同步雲端（已讀 ${{merged.size}} 支）`);
      }} catch (e) {{
        // 失敗時保留佇列，並清楚提示權限問題
        addSnap.forEach(id => {{ if (!pendingRemove.has(id)) pendingAdd.add(id); }});
        remSnap.forEach(id => {{ if (!pendingAdd.has(id)) pendingRemove.add(id); }});
        setSyncBadge("err", `⚠️ 同步失敗（${{e.message}}，請確認 Token 已勾 Contents: Read and write）`);
      }} finally {{
        isSyncing = false;
        if (pendingAdd.size > 0 || pendingRemove.size > 0) {{
          syncTimer = setTimeout(() => {{ flushCloudSync(); }}, 2000);
        }}
      }}
    }}

    function toggleDone(id) {{
      userTouched = true;
      const s = getDoneSet();
      if (s.has(id)) {{
        s.delete(id);
        pendingAdd.delete(id);
        pendingRemove.add(id);
      }} else {{
        s.add(id);
        pendingRemove.delete(id);
        pendingAdd.add(id);
      }}
      saveDoneSet(s);
      render();
      scheduleCloudSync();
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
    async function saveToken() {{
      const val = document.getElementById("ghTokenInput").value.trim();
      if (!val) {{
        closeModal();
        return;
      }}
      localStorage.setItem(TOKEN_KEY, val);
      closeModal();
      // 首次綁定或重新綁定：把本機既有已讀聯集推回雲端，絕不漏掉剛才勾過的影片
      const localDone = getDoneSet();
      localDone.forEach(id => {{ pendingAdd.add(id); pendingRemove.delete(id); }});
      if (pendingAdd.size > 0) {{
        showStatus("⏳ 正在將本機已讀紀錄與 GitHub 雲端雙向合併同步...");
        await flushCloudSync();
        await pullCloudSeen();
        showStatus("✅ 跨裝置雲端同步已啟用！以後在手機或電腦勾選已讀，都會自動存回 GitHub。");
      }} else {{
        await pullCloudSeen();
        showStatus("✅ 跨裝置雲端同步已啟用並完成同步！");
      }}
    }}
    function clearToken() {{
      localStorage.removeItem(TOKEN_KEY);
      document.getElementById("ghTokenInput").value = "";
      setSyncBadge("warn", "☁️ 僅本機儲存（點 ⚙ 開啟跨裝置同步）");
      showStatus("已清除本機 Token（改回僅存本機模式）。");
    }}

    async function triggerRefresh() {{
      const token = localStorage.getItem(TOKEN_KEY);
      if (!token) {{
        showStatus(
          `<strong>更新超簡單：</strong>① 想更新<strong>最新天氣＋美股新聞＋完整 AI 影片筆記</strong>，直接開 <strong>Antigravity App / Web</strong> 說「幫我整理今天的 YouTube 精選」；` +
          `② 若只要立刻重抓最新 7 天影片列表，<a href="${{ACTIONS_URL}}" target="_blank" style="color:#1d4ed8;text-decoration:underline;font-weight:600;">點此前往 GitHub 按 Run workflow ↗</a>。`
        );
        return;
      }}
      const btn = document.getElementById("refreshBtn");
      btn.disabled = true;
      btn.textContent = "⏳ 更新中...";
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
          showStatus("✅ 已觸發重新抓取過去 7 天影片列表！約 1 分鐘後重新整理本頁即可。（要更新天氣、美股與深度 AI 筆記請在 Antigravity 說「幫我整理今天的 YouTube 精選」）");
        }} else {{
          showStatus(`⚠️ 觸發失敗（HTTP ${{resp.status}}）：請檢查 Token 權限或 <a href="${{ACTIONS_URL}}" target="_blank" style="color:#1d4ed8;">改手動點 Actions ↗</a>`);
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

    function renderAcademy() {{
      const el = document.getElementById("academySection");
      const list = Array.isArray(ACADEMY) ? ACADEMY : (ACADEMY && ACADEMY.book ? [ACADEMY] : []);
      if (!list.length) {{
        el.style.display = "none";
        return;
      }}
      const cardsHtml = list.map(item => {{
        const qs = item.questions || [];
        return `
          <div class="academy-card" style="margin-bottom:12px;">
            <div class="academy-head">
              <h2 class="academy-title">${{esc(item.week)}}｜${{esc(item.book)}}</h2>
              ${{item.track ? `<span class="academy-meta">${{esc(item.track)}}</span>` : ""}}
            </div>
            ${{item.subtitle ? `<div class="desc" style="margin:0 0 8px;">${{esc(item.subtitle)}}</div>` : ""}}
            ${{item.core_formula ? `<div class="academy-formula">📐 核心公式：${{esc(item.core_formula)}}</div>` : ""}}
            ${{item.video_synergy ? `<div class="academy-link">🔗 <strong>與本週精選影片呼應：</strong>${{esc(item.video_synergy)}}</div>` : ""}}
            ${{qs.length ? `
              <div class="section-label" style="margin-top:8px;">本週大腦背景思考題（蘇格拉底討論題）</div>
              <div class="academy-q-grid">
                ${{qs.map(q => `<div class="academy-q"><strong>${{esc(q.title)}}</strong>${{esc(q.prompt)}}</div>`).join("")}}
              </div>
            ` : ""}}
            ${{item.next_week ? `<div class="academy-next">⏭ 下一本排程：${{esc(item.next_week)}}</div>` : ""}}
          </div>
        `;
      }}).join("");
      el.innerHTML = `
        <div class="block-title">📚 思維學院待讀進度（共 ${{list.length}} 本進行中，讀完刪 PDF 就自動收掉）</div>
        ${{cardsHtml}}
      `;
    }}

    function matchesFilter(v, done) {{
      if (selectedCat !== "全部" && v.category !== selectedCat) return false;
      if (selectedLang !== "all" && v.lang !== selectedLang) return false;
      if (hideDone && done.has(v.video_id)) return false;
      if (onlyMust && !(v.ai && (v.ai.verdict || "").includes("必看"))) return false;
      return true;
    }}

    function renderCard(v, done) {{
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
    }}

    function render() {{
      renderBriefing();
      renderAcademy();
      renderControls();
      const done = getDoneSet();

      // 1. 時效動態區
      const freshList = FRESH_VIDEOS.filter(v => matchesFilter(v, done));
      const freshGrid = document.getElementById("freshGrid");
      const freshSec = document.getElementById("freshSection");
      const hasAnyFreshInFilter = selectedCat === "全部" || FRESH_VIDEOS.some(v => v.category === selectedCat);
      freshSec.style.display = hasAnyFreshInFilter ? "" : "none";
      if (freshList.length) {{
        freshGrid.innerHTML = freshList.map(v => renderCard(v, done)).join("");
      }} else {{
        freshGrid.innerHTML = '<div class="empty">這批時效快訊都看完了！最新動態已掌握。</div>';
      }}

      // 2. 常青故事區（鎖定本輪配額，不打地鼠；若切換特定分類或顯示已讀則直接檢視該範圍）
      const batchSet = new Set(evergreenBatchIds);
      const isDefaultView = (selectedCat === "全部" && selectedLang === "all" && !onlyMust && hideDone);
      const evergreenSource = isDefaultView
        ? EVERGREEN_POOL.filter(v => batchSet.has(v.video_id))
        : EVERGREEN_POOL;
      const evergreenList = evergreenSource.filter(v => matchesFilter(v, done));

      const evGrid = document.getElementById("evergreenGrid");
      const evSec = document.getElementById("evergreenSection");
      const evMore = document.getElementById("evergreenMore");
      const hasAnyEvInFilter = selectedCat === "全部" || EVERGREEN_POOL.some(v => v.category === selectedCat);
      evSec.style.display = hasAnyEvInFilter ? "" : "none";

      // 計算常青庫裡「這輪以外」還有幾支未讀存貨
      const reserveUnread = EVERGREEN_POOL.filter(v => !done.has(v.video_id) && !batchSet.has(v.video_id)).length;
      const totalUnreadEv = EVERGREEN_POOL.filter(v => !done.has(v.video_id)).length;
      document.getElementById("evergreenSub").textContent =
        `不限上架日・每次排 ${{MAX_EVERGREEN_VISIBLE}} 支未讀，勾「已讀」後永不再顯示（常青庫未讀共 ${{totalUnreadEv}} 支）`;

      if (evergreenList.length) {{
        evGrid.innerHTML = evergreenList.map(v => renderCard(v, done)).join("");
      }} else {{
        evGrid.innerHTML = '<div class="empty">🎉 這批常青精選都看完了！休息一下，想再看時再領下一批。</div>';
      }}

      if (isDefaultView && reserveUnread > 0) {{
        evMore.innerHTML = `
          <div class="more-box">
            <span>📚 常青庫裡還有 <strong>${{reserveUnread}}</strong> 支未讀好故事（看過的已永久收起，不急著一次看完）</span>
            <button class="btn" onclick="loadNextEvergreenBatch()">＋ 領取下一批（最多 ${{MAX_EVERGREEN_VISIBLE}} 支）</button>
          </div>
        `;
      }} else {{
        evMore.innerHTML = "";
      }}

      document.getElementById("count").textContent = freshList.length + evergreenList.length;
    }}

    render();
    pullCloudSeen();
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
    max_per = args.max_per_channel or settings.get("max_per_channel", 2)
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

    now_utc = datetime.now(timezone.utc)
    since_fresh = now_utc - timedelta(days=days)
    evergreen_days = max(days, int(settings.get("evergreen_lookback_days", 30)))
    since_evergreen = now_utc - timedelta(days=evergreen_days)
    seen = set() if getattr(args, "include_seen", False) else load_seen()
    all_videos: list[dict[str, Any]] = []

    print(
        f"\n正在從 {len(channels)} 個精選頻道抓取新片（時效型過去 {days} 天／常青型過去 {evergreen_days} 天，自動跳過 Shorts 與 {len(seen)} 支已讀）..."
    )
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = [
            ex.submit(
                fetch_channel_rss,
                c,
                since_fresh if c.get("track") == "fresh" else since_evergreen,
                max_per,
                skip_shorts,
                exclude_kw,
            )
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
        import time

        for v in all_videos:
            cache_hit = (TRANSCRIPTS_DIR / f"{v['video_id']}.txt").exists()
            text, status = fetch_transcript_text(v["video_id"], pref_langs)
            v["transcript"] = text
            v["transcript_status"] = status
            if not cache_hit:
                time.sleep(0.8)
        ok_cnt = sum(1 for v in all_videos if v.get("transcript"))
        print(f"字幕抓取完成：{ok_cnt}/{len(all_videos)} 支成功取得字幕。")

    slim = [{k: val for k, val in v.items() if k != "transcript"} for v in all_videos]
    LATEST_VIDEOS_FILE.write_text(json.dumps(slim, ensure_ascii=False, indent=2), encoding="utf-8")

    _, digest_meta = load_digest()
    excluded_ids = set(digest_meta.get("excluded_ids", []))
    pool = merge_evergreen_pool(slim, cfg, excluded_ids, seen)

    inbox_path = write_inbox_markdown(all_videos, days)
    html_path = render_html(all_videos)

    print(f"\n完成！共整理 {len(all_videos)} 支精選新片（常青片庫累計 {len(pool)} 支）：")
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
    pf.add_argument("--all", action="store_true", help="相容舊參數（仍會尊重 state/seen.json 已讀紀錄）")
    pf.add_argument("--include-seen", action="store_true", help="強制包含 state/seen.json 已讀影片")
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
