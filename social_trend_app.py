`"""
Social Trend Tracker Pro
- Cookie-optional Instagram: guest DOM + public discovery by default (no session cookies).
- Optional IG cookies only when you explicitly enable them for richer GraphQL metadata.
- Free-text keywords/hashtags (auto-add + auto-select) — no broken form lock.
- YouTube Shorts/Videos pipelines with yield preservation + JS DOM extraction.
- Strict 500 post cap; start-of-day UTC date buckets.
"""
from __future__ import annotations

import gc
import html
import io
import json
import os
import random
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, quote_plus, unquote

import pandas as pd
import requests
import streamlit as st
from playwright.sync_api import sync_playwright

st.set_page_config(page_title="Trend Tracker Pro", page_icon="📱", layout="wide")

# ── INSTALL CHROMIUM ──────────────────────────────────────────────────────────
@st.cache_resource
def install_chromium():
    try:
        subprocess.run(
            [sys.executable, "-m", "playwright", "install", "chromium"],
            capture_output=True,
            text=True,
            timeout=180,
        )
    except Exception:
        pass


install_chromium()


def secret(k, d=""):
    try:
        return st.secrets.get(k, d) or d
    except Exception:
        return os.environ.get(k, d)


IG_SESSIONID = secret("IG_SESSIONID") or secret("sessionid")
IG_CSRFTOKEN = secret("IG_CSRFTOKEN") or secret("csrftoken")
IG_DS_USER_ID = secret("IG_DS_USER_ID") or secret("DS_USER_ID") or secret("ds_user_id")
IG_MID = secret("IG_MID") or secret("MID") or secret("mid")
IG_COOKIE = secret("IG_COOKIE")
YT_COOKIE = secret("YT_COOKIE")

MAX_POSTS = 500
MAX_TAGS_SOFT = 8

_IG_COOKIE_ALLOW = {
    "sessionid", "csrftoken", "ds_user_id", "mid", "ig_did", "ig_nrcb",
    "datr", "rur", "shbid", "shbts", "dpr", "wd", "ig_direct_region_flush_method",
}
_GOOGLE_COOKIE_DENY = {
    "nid", "sid", "hsid", "ssid", "apisid", "sapisid", "__secure-1psid",
    "__secure-3psid", "__secure-1papisid", "__secure-3papisid", "1p_jar",
    "aec", "consent", "soacs", "otz", "g_state", "visitor_info1_live",
    "ygsc", "prefs", "login_info", "wide", "gps",
}


def parse_cookie_header(raw: str) -> dict:
    out = {}
    if not raw:
        return out
    for part in str(raw).split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        k, v = k.strip(), v.strip()
        if k:
            out[k] = v
    return out


def ig_cookie_map() -> dict:
    jar = parse_cookie_header(IG_COOKIE)
    if IG_SESSIONID:
        jar["sessionid"] = IG_SESSIONID
    if IG_CSRFTOKEN:
        jar["csrftoken"] = IG_CSRFTOKEN
    if IG_DS_USER_ID:
        jar["ds_user_id"] = IG_DS_USER_ID
    if IG_MID:
        jar["mid"] = IG_MID

    dropped_google = []
    cleaned = {}
    for k, v in jar.items():
        lk = k.lower()
        if lk in _GOOGLE_COOKIE_DENY or lk.startswith("__secure-") or lk.startswith("_ga"):
            dropped_google.append(k)
            continue
        if lk in _IG_COOKIE_ALLOW:
            cleaned[lk] = v
    if dropped_google:
        try:
            st.session_state["_ig_dropped_google_cookies"] = dropped_google
        except Exception:
            pass
    return cleaned


def cookies_for_playwright(jar: dict, base_url: str) -> list:
    out = []
    for k, v in jar.items():
        if not k or v is None:
            continue
        name = str(k).strip()
        val = str(v).strip().strip('"').strip("'")
        if not name or not val:
            continue
        if not re.match(r"^[\w\-_.]+$", name):
            continue
        val = re.sub(r"[\r\n\t]", "", val)
        out.append({"name": name, "value": val, "url": base_url})
    return out


def inject_cookies_safe(ctx, cookies: list, status_box=None) -> int:
    ok = 0
    errors = []
    for c in cookies:
        try:
            ctx.add_cookies([c])
            ok += 1
        except Exception as e:
            errors.append(f"{c.get('name')}: {e}")
    if status_box and errors and ok == 0:
        status_box.error(f"Cookie Injection Error: all cookies failed. First: {errors[0]}")
    elif status_box and errors:
        status_box.caption(f"Skipped {len(errors)} bad cookie(s); injected {ok}.")
    return ok


def ig_cookie_header(jar: dict | None = None) -> str:
    jar = jar or ig_cookie_map()
    return "; ".join(f"{k}={v}" for k, v in jar.items())


def ig_secrets_status() -> dict:
    jar = ig_cookie_map()
    return {
        "has_sessionid": bool(jar.get("sessionid")),
        "has_csrftoken": bool(jar.get("csrftoken")),
        "has_ds_user_id": bool(jar.get("ds_user_id")),
        "has_mid": bool(jar.get("mid")),
        "dropped_google": list(st.session_state.get("_ig_dropped_google_cookies") or []),
        "count": len(jar),
    }


# ── CATEGORY CLASSIFIER ───────────────────────────────────────────────────────
_CATEGORY_RULES = [
    ("Not A Product Video", re.compile(
        r"\b(news|politics|cricket|football|movie|song|music|dance|comedy|"
        r"meme|travel vlog|festival|wedding|birthday|baby shower|graduation|"
        r"motivation|finance|stock|crypto|recipe|cook|chef)\b", re.I)),
    ("Electronics", re.compile(
        r"\b(phone|mobile|laptop|tablet|ipad|iphone|samsung|redmi|oneplus|"
        r"realme|vivo|oppo|headphone|earphone|earbuds|speaker|charger|cable|"
        r"powerbank|power bank|camera|smartwatch|smart watch|led|tv|television|"
        r"router|wifi|keyboard|mouse|monitor|printer|gadget|electronics)\b", re.I)),
    ("BPC", re.compile(
        r"\b(skincare|skin care|serum|moisturizer|sunscreen|spf|face wash|"
        r"facewash|toner|foundation|lipstick|lip gloss|mascara|eyeliner|"
        r"blush|concealer|makeup|beauty|perfume|deodorant|shampoo|conditioner|"
        r"hair oil|hair care|haircare|nail|bpc|cosmetic|lotion|cream|"
        r"face pack|face mask|vitamin c|retinol|niacinamide|hyaluronic)\b", re.I)),
    ("Women+Kids Apparel", re.compile(
        r"\b(kurti|kurta|saree|sari|lehenga|salwar|dupatta|anarkali|"
        r"ethnic wear|ethnic|women.s wear|ladies|girls|kids wear|children.s|"
        r"baby clothes|frock|dress|blouse|women top|tunics|palazzo)\b", re.I)),
    ("Men Apparel", re.compile(
        r"\b(men.s wear|mens|shirt|kurta for men|sherwani|men.s shirt|"
        r"men.s jacket|men.s jeans|men.s tshirt|t-shirt|polo|hoodie|"
        r"sweatshirt|blazer|trousers|chinos|men.s fashion)\b", re.I)),
    ("Footwear", re.compile(
        r"\b(shoes|sneakers|sandals|heels|boots|footwear|slippers|loafers|"
        r"flip flop|chappal|nike|adidas|puma|woodland|bata)\b", re.I)),
    ("Travel & Accessory", re.compile(
        r"\b(bag|handbag|purse|wallet|clutch|backpack|luggage|suitcase|"
        r"trolley bag|travel bag|tote|shoulder bag|belt|watch|sunglasses|"
        r"jewellery|jewelry|earring|necklace|ring|bracelet|accessory|accessories)\b", re.I)),
    ("Home", re.compile(
        r"\b(home decor|home decoration|bedsheet|pillow|curtain|sofa|"
        r"kitchen|cookware|utensil|container|storage|organizer|lamp|"
        r"candle|frame|mirror|carpet|rug|mat|cushion|bedding|towel|"
        r"dining|tableware|crockery|wall art|home)\b", re.I)),
    ("Furniture", re.compile(
        r"\b(furniture|chair|table|desk|bed frame|wardrobe|shelf|bookshelf|"
        r"cabinet|sofa set|couch|recliner|study table|office chair)\b", re.I)),
    ("HAT", re.compile(
        r"\b(hat|cap|beanie|helmet|headband|hair accessory|scrunchie|"
        r"hair clip|hair band|turban)\b", re.I)),
    ("GM", re.compile(
        r"\b(toy|game|puzzle|stationery|pen|notebook|craft|art supply|"
        r"sports|gym|fitness|yoga mat|dumbbell|cycle|bicycle|scooter|"
        r"outdoor|camping|gardening|tools|hardware)\b", re.I)),
    ("Large", re.compile(
        r"\b(washing machine|refrigerator|fridge|ac |air conditioner|"
        r"microwave|oven|dishwasher|water purifier|geyser|air purifier|"
        r"vacuum cleaner|mixer grinder|blender|juicer|induction|large appliance)\b", re.I)),
]


def classify_category(title: str) -> str:
    if not title:
        return "None"
    for cat, pat in _CATEGORY_RULES:
        if pat.search(title):
            return cat
    return "None"


# ── UTILITIES ──────────────────────────────────────────────────────────────────
def parse_num(s):
    if not s:
        return None
    s = str(s).strip()
    for pat, mul in [
        (r"([\d.]+)\s*crore", 10_000_000),
        (r"([\d.]+)\s*lakh", 100_000),
        (r"([\d.]+)\s*thousand", 1_000),
    ]:
        m = re.search(pat, s, re.I)
        if m:
            try:
                return int(float(m.group(1)) * mul)
            except Exception:
                pass
    s2 = s.upper().replace(",", "").replace("(", "").replace(")", "")
    m = re.search(r"([\d.]+)\s*([KMB]?)", s2)
    if not m:
        return None
    try:
        n = float(m.group(1))
        return int(n * {"K": 1000, "M": 1_000_000, "B": 1_000_000_000}.get(m.group(2), 1))
    except Exception:
        return None


def parse_relative_date(text: str) -> str:
    if not text:
        return datetime.now(timezone.utc).isoformat()
    text_clean = str(text).lower().strip()
    m = re.search(r"(\d+)\s*(second|minute|hour|day|week|month|year)s?\s*ago", text_clean, re.I)
    if m:
        val = int(m.group(1))
        unit = m.group(2).lower()
        seconds_map = {
            "second": 1, "minute": 60, "hour": 3600,
            "day": 86400, "week": 604800, "month": 2592000, "year": 31536000,
        }
        secs = val * seconds_map.get(unit, 86400)
        return (datetime.now(timezone.utc) - timedelta(seconds=secs)).isoformat()
    try:
        dt = pd.to_datetime(text_clean, errors="coerce", utc=True)
        if pd.notna(dt):
            return dt.isoformat()
    except Exception:
        pass
    return datetime.now(timezone.utc).isoformat()


def _jitter_sleep(lo: float, hi: float):
    time.sleep(random.uniform(lo, hi))


def normalize_tag(raw: str) -> str:
    return re.sub(r"[^a-z0-9_]", "", str(raw).strip().lower().lstrip("#").replace(" ", ""))


def parse_keyword_list(raw: str) -> list[str]:
    out, seen = [], set()
    for part in re.split(r"[,;\n]+", str(raw or "")):
        tag = normalize_tag(part)
        if tag and tag not in seen:
            seen.add(tag)
            out.append(tag)
    return out


def text_has_exact_tag(text: str, tag: str) -> bool:
    """
    Exact keyword/hashtag presence in title/description.
    Matches #tag or the bare tag as its own token — not substrings (kurtis ≠ kurti).
    """
    if not text or not tag:
        return False
    tag = normalize_tag(tag)
    if not tag:
        return False
    blob = str(text)
    if re.search(rf"(?i)#{re.escape(tag)}(?![a-z0-9_])", blob):
        return True
    if re.search(rf"(?i)(?<![a-z0-9_]){re.escape(tag)}(?![a-z0-9_])", blob):
        return True
    return False


def record_matches_keywords(rec: dict, tags: list[str]) -> bool:
    """True only if at least one selected keyword/hashtag appears exactly in post text."""
    if not tags:
        return False
    blob = " ".join(
        str(rec.get(k) or "")
        for k in ("title", "description", "hashtag")
    )
    return any(text_has_exact_tag(blob, t) for t in tags)


def filter_records_exact(records: list, tags: list[str]) -> list:
    return [r for r in records if record_matches_keywords(r, tags)]


def record_text_blob(rec: dict) -> str:
    return " ".join(str(rec.get(k) or "") for k in ("title", "description", "hashtag"))


def annotate_matched_keywords(rec: dict, tags: list[str]) -> dict:
    """Stamp which final-list keywords actually appear in the post text."""
    blob = record_text_blob(rec)
    matched = [t for t in tags if text_has_exact_tag(blob, t)]
    out = dict(rec)
    out["matched_keywords"] = matched
    if matched and (not out.get("hashtag") or str(out.get("hashtag")).startswith("#")):
        # Prefer the first exact text match for grouping/stats
        out["hashtag"] = f"#{matched[0]}"
    return out


def count_by_hashtag(records: list, tags: list[str]) -> dict[str, int]:
    counts = {t: 0 for t in tags}
    for rec in records:
        blob = record_text_blob(rec)
        matched = rec.get("matched_keywords")
        if isinstance(matched, list) and matched:
            for t in matched:
                tt = normalize_tag(t)
                if tt in counts:
                    counts[tt] += 1
            continue
        for t in tags:
            if text_has_exact_tag(blob, t):
                counts[t] += 1
    return counts


def safe_num(v, default: float = 0.0) -> float:
    """Coerce views/likes for stats — NaN/None/bad strings → 0."""
    if v is None:
        return default
    try:
        if pd.isna(v):
            return default
    except Exception:
        pass
    try:
        n = float(v)
        if n != n:  # NaN
            return default
        return n
    except Exception:
        n = parse_num(v)
        return float(n) if n is not None else default


# ── SESSION DATA ──────────────────────────────────────────────────────────────
def get_user_records():
    if "user_records" not in st.session_state:
        st.session_state.user_records = []
    return st.session_state.user_records


def save_user_records(new_records, replace=False):
    if replace:
        st.session_state.user_records = new_records
    else:
        existing = get_user_records()
        by_url = {r["url"]: r for r in existing if r.get("url")}
        for r in new_records:
            if r.get("url"):
                by_url[r["url"]] = r
        st.session_state.user_records = list(by_url.values())


def _grid_record(code, clean_tag, alt="", src="", creator=""):
    title = (alt[:100].strip() if alt else f"#{clean_tag} reel").replace("\n", " ")
    return {
        "platform": "Instagram Reels",
        "content_type": "Reel",
        "hashtag": f"#{clean_tag}",
        "url": f"https://www.instagram.com/reel/{code}/",
        "title": title,
        "description": (alt or "").replace("\n", " "),
        "creator": creator or "",
        "thumbnail": src or "",
        "posted_on": datetime.now(timezone.utc).isoformat(),
        "views": None,
        "likes": None,
        "comments": None,
        "engagement": 0,
        "category": classify_category(f"{title} {alt} {clean_tag}"),
        "scraped_at": datetime.now(timezone.utc).isoformat(),
        "source": "guest_grid",
    }


# ── PUBLIC / GUEST IG METADATA (no session cookies) ───────────────────────────
def fetch_ig_oembed(shortcode: str, clean_tag: str) -> dict | None:
    """Public oEmbed when Instagram still returns JSON (often blocked → HTML)."""
    url = f"https://www.instagram.com/reel/{shortcode}/"
    try:
        res = requests.get(
            "https://api.instagram.com/oembed",
            params={"url": url, "omitscript": "true"},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=8,
        )
        if res.status_code != 200:
            return None
        ctype = (res.headers.get("content-type") or "").lower()
        if "json" not in ctype and not (res.text or "").lstrip().startswith("{"):
            return None
        data = res.json()
        title = (data.get("title") or f"#{clean_tag} reel").replace("\n", " ")[:150]
        creator = data.get("author_name") or ""
        if creator and not creator.startswith("@"):
            creator = f"@{creator}"
        thumb = data.get("thumbnail_url") or ""
        return {
            "platform": "Instagram Reels",
            "content_type": "Reel",
            "hashtag": f"#{clean_tag}",
            "url": url,
            "title": title.strip(),
            "description": title.strip(),
            "creator": creator.strip(),
            "thumbnail": thumb,
            "posted_on": datetime.now(timezone.utc).isoformat(),
            "views": None,
            "likes": None,
            "comments": None,
            "engagement": 0,
            "category": classify_category(f"{title} {clean_tag}"),
            "scraped_at": datetime.now(timezone.utc).isoformat(),
            "source": "oembed",
        }
    except Exception:
        return None


_IG_MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)


def _parse_ig_og_description(desc: str) -> dict:
    """
    og:description looks like:
    '198 likes, 12 comments - username on June 21, 2026: "caption…"'
    """
    out = {"likes": None, "comments": None, "creator": "", "posted_on": "", "caption": ""}
    if not desc:
        return out
    desc = html.unescape(desc).strip()
    m = re.search(
        r"([\d,.]+[KMB]?)\s+likes?,\s*([\d,.]+[KMB]?)\s+comments?\s*-\s*(\S+)\s+on\s+([^:]+):\s*[\"“]?(.*)[\"”]?\s*$",
        desc,
        re.I | re.S,
    )
    if m:
        out["likes"] = parse_num(m.group(1))
        out["comments"] = parse_num(m.group(2))
        user = m.group(3).strip()
        out["creator"] = user if user.startswith("@") else f"@{user}"
        out["posted_on"] = parse_relative_date(m.group(4).strip())
        cap = m.group(5).strip().rstrip('"').rstrip("”")
        out["caption"] = cap
        return out
    # Fallback: at least pull likes/comments if present
    m2 = re.search(r"([\d,.]+[KMB]?)\s+likes?", desc, re.I)
    if m2:
        out["likes"] = parse_num(m2.group(1))
    m3 = re.search(r"([\d,.]+[KMB]?)\s+comments?", desc, re.I)
    if m3:
        out["comments"] = parse_num(m3.group(1))
    out["caption"] = desc
    return out


def _extract_escaped_ig_counts(text: str) -> dict:
    """Counts live inside escaped JSON on /embed/ pages (no session cookies)."""
    out = {"likes": None, "comments": None, "views": None, "creator": "", "thumb": "", "caption": ""}
    m = re.search(r'edge_liked_by\\":\{\\"count\\":(\d+)', text)
    if m:
        out["likes"] = int(m.group(1))
    else:
        m = re.search(r'"edge_liked_by"\s*:\s*\{\s*"count"\s*:\s*(\d+)', text)
        if m:
            out["likes"] = int(m.group(1))
    m = re.search(r'edge_media_to_comment\\":\{\\"count\\":(\d+)', text)
    if m:
        out["comments"] = int(m.group(1))
    else:
        m = re.search(r'"edge_media_to_comment"\s*:\s*\{\s*"count"\s*:\s*(\d+)', text)
        if m:
            out["comments"] = int(m.group(1))
    m = re.search(r'video_view_count\\":(\d+)', text)
    if m:
        out["views"] = int(m.group(1))
    else:
        m = re.search(r'"video_view_count"\s*:\s*(\d+)', text)
        if m:
            out["views"] = int(m.group(1))
    m = re.search(r'owner\\":\{[^}]*?username\\":\\"([^\\"]+)', text)
    if m:
        out["creator"] = f"@{m.group(1)}"
    else:
        m = re.search(r'"username"\s*:\s*"([^"]+)"', text)
        if m:
            out["creator"] = f"@{m.group(1)}"
    m = re.search(r'display_url\\":\\"(https:[^\\"]+)', text)
    if m:
        out["thumb"] = m.group(1).replace("\\/", "/")
    m = re.search(r'edge_media_to_caption\\":\{.*?\\"text\\":\\"((?:\\\\.|[^"\\])*)\\"', text, re.S)
    if m:
        try:
            out["caption"] = json.loads(f'"{m.group(1)}"').replace("\n", " ")
        except Exception:
            pass
    return out


def fetch_ig_public_page_meta(shortcode: str, clean_tag: str) -> dict | None:
    """
    Full card metadata without GraphQL / session cookies.
    Uses mobile public reel page (og:description) + /embed/captioned/ (view/like counts).
    """
    headers = {
        "User-Agent": _IG_MOBILE_UA,
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "en-US,en;q=0.9",
    }
    likes = comments = views = None
    creator = ""
    caption = ""
    title = ""
    thumb = ""
    posted_on = ""
    got_any = False

    # 1) Embed — richest numeric fields without login
    for url in (
        f"https://www.instagram.com/reel/{shortcode}/embed/captioned/",
        f"https://www.instagram.com/p/{shortcode}/embed/captioned/",
        f"https://www.instagram.com/reel/{shortcode}/embed/",
    ):
        try:
            res = requests.get(url, headers=headers, timeout=12, allow_redirects=True)
            if res.status_code != 200:
                continue
            counts = _extract_escaped_ig_counts(res.text)
            if counts["likes"] is not None:
                likes = counts["likes"]
            if counts["comments"] is not None:
                comments = counts["comments"]
            if counts["views"] is not None:
                views = counts["views"]
            if counts["creator"]:
                creator = counts["creator"]
            if counts["thumb"]:
                thumb = counts["thumb"]
            if counts["caption"]:
                caption = counts["caption"]
            if likes is not None or views is not None or creator:
                got_any = True
                break
        except Exception:
            continue

    # 2) Public reel page — caption, date, likes/comments via og:description
    try:
        res = requests.get(
            f"https://www.instagram.com/reel/{shortcode}/",
            headers=headers,
            timeout=12,
            allow_redirects=True,
        )
        if res.status_code == 200 and "login" not in res.url.lower():
            text = res.text
            m = re.search(r'<meta\s+property="og:description"\s+content="([^"]+)"', text, re.I)
            if m:
                og = _parse_ig_og_description(m.group(1))
                if og["likes"] is not None:
                    likes = og["likes"]
                if og["comments"] is not None:
                    comments = og["comments"]
                if og["creator"]:
                    creator = og["creator"]
                if og["posted_on"]:
                    posted_on = og["posted_on"]
                if og["caption"]:
                    caption = og["caption"]
                got_any = True
            m = re.search(r'<meta\s+property="og:title"\s+content="([^"]+)"', text, re.I)
            if m:
                title = html.unescape(m.group(1)).strip()
                if not creator and " on Instagram" in title:
                    creator = "@" + title.split(" on Instagram")[0].strip().lstrip("@")
                # Title often: 'NAME on Instagram: "caption"'
                tm = re.search(r'on Instagram:\s*[\"“](.+)[\"”]\s*$', title, re.S)
                if tm and not caption:
                    caption = tm.group(1).strip()
            m = re.search(r'<meta\s+property="og:image"\s+content="([^"]+)"', text, re.I)
            if m:
                thumb = html.unescape(m.group(1)) or thumb
    except Exception:
        pass

    if not got_any and not caption and not thumb:
        return None

    disp = (caption or title or f"#{clean_tag} reel").replace("\n", " ")[:150]
    return {
        "platform": "Instagram Reels",
        "content_type": "Reel",
        "hashtag": f"#{clean_tag}",
        "url": f"https://www.instagram.com/reel/{shortcode}/",
        "title": disp.strip(),
        "description": (caption or "").replace("\n", " ").strip(),
        "creator": creator,
        "thumbnail": thumb,
        "posted_on": posted_on or datetime.now(timezone.utc).isoformat(),
        "views": views,
        "likes": likes,
        "comments": comments,
        "engagement": views or likes or 0,
        "category": classify_category(f"{disp} {caption} {clean_tag}"),
        "scraped_at": datetime.now(timezone.utc).isoformat(),
        "source": "public_embed",
    }


def enrich_ig_guest(code: str, clean_tag: str, alt: str = "", src: str = "") -> dict:
    """Always try public embed/og metadata so cards get likes/views/creator/date."""
    base = _grid_record(code, clean_tag, alt, src)
    rec = fetch_ig_public_page_meta(code, clean_tag)
    if not rec:
        rec = fetch_ig_oembed(code, clean_tag)
    if not rec:
        return base
    if base.get("thumbnail") and not rec.get("thumbnail"):
        rec["thumbnail"] = base["thumbnail"]
    # Keep grid alt (usually has #hashtags) so exact-match + stats still see them
    alt_clean = (alt or "").replace("\n", " ").strip()
    if alt_clean:
        if not rec.get("title") or str(rec["title"]).startswith("#"):
            rec["title"] = alt_clean[:150]
        desc = str(rec.get("description") or "").strip()
        if alt_clean.lower() not in desc.lower():
            rec["description"] = f"{desc} {alt_clean}".strip() if desc else alt_clean
    # Always stamp the scrape tag for stats grouping
    rec["hashtag"] = f"#{clean_tag}"
    views = rec.get("views")
    likes = rec.get("likes")
    eng = safe_num(views) or safe_num(likes) or safe_num(rec.get("engagement"))
    rec["engagement"] = int(eng) if eng else 0
    rec["category"] = classify_category(
        f"{rec.get('title', '')} {rec.get('description', '')} {clean_tag}"
    )
    return rec


# ── OPTIONAL GRAPHQL (cookies only) ───────────────────────────────────────────
class IgScrapeGuard:
    def __init__(self):
        self.stop = False
        self.reason = ""
        self.fail_streak = 0

    def mark_ok(self):
        self.fail_streak = 0

    def mark_soft_fail(self):
        self.fail_streak += 1

    def trip(self, reason: str):
        self.stop = True
        self.reason = reason


def fetch_ig_metadata_graphql(shortcode: str, tag: str, guard: IgScrapeGuard | None = None):
    if guard and guard.stop:
        return None
    jar = ig_cookie_map()
    if not jar.get("sessionid"):
        return None

    clean_tag = tag.lower().strip("#")
    variables = json.dumps({"shortcode": shortcode})
    encoded_variables = quote(variables)
    payload = (
        f"av=0&__d=www&__user=0&__a=1&__req=u&__hs=20371.HYP%3Ainstagram_web_pkg.2.1...0"
        f"&dpr=1&__ccg=GOOD&__rev=1028249517&__s=ywybjm%3Aq4co81%3Adplvd8&__hsi=7559456450740095677"
        f"&__dyn=7xeUjG1mxu1syUbFp41twpUnwgU7SbzEdF8aUco2qwJw5ux609vCwjE1EE2Cw8G11wBz81s8hwGxu786a3a1YwBgao6C0Mo2swtUd8-U2zxe2GewGw9a361qw8Xxm16wa-0raazo7u3C2u2J0bS1LwTwKG0WE8oC1Iwqo5p0OwUQp1yU426V89F8uwm8jwhUaE4e1tyVrx60gm5oswFwtF85i5E"
        f"&__csr=geIAaiFliZllsBav4trBuTJ-KJ5WhnQyAnxeEWpBCC-hJADG9AgG4qpQ8zat5BypWy9eaRgBaJ2Xx2p6WgymmGDzQjJo8JJ4iKi8xObCjx50FzLF4-8DiwxDyGqoydV-ESQ9DLAB_GdDzFEsyUSeG8xmF9oymWyqyVFF84q5ooHohwuE5a0CU01kUUb81CE12E5V08m0WFA0ei80n2bLwjp42TOw2J-0rq04tUKp06PwEhy1u1ig4Dgy9wdW0D8n80rl0UxGtw53hEx2E1yPUy7U1J9Q0JFvc0cXwpyG4B6B2US01IAw2Bo0K215w0YEwj8"
        f"&__hsdp=gaQbh9gple4i4WuA2XCG7RVt5m8DxGU4K32awCF0GBcq1AyH40uWxe3AwboK5-0FE8UbkkU4-4o11XwQCyE9UswZweC4U6iq6UOewJyEhwBwjQ2259o1oE1E85u0km5Unw7Pwaau1CwMwkEeU1v82ew2rA0LoW0W8aO0Ewc6"
        f"&__hblp=0nE20wpGx6vxy2i1ryE9Gg6q1hwkE9WwkocUso4O2vDyof98K7o4-48hDwyLBx61HwkGg8VoGqawDxCGBwQxG6S0I8jwywXBCxKczEqxaax62m1FDxim1nw4axq0oC362m0iu7ohBxu11wEwfm0AE421xDwhEvwxzEvG2-3K0nO0zE1MUK0DA1DwgEizEW0Qp-2Awa8nxyi1fwRBwFwau68bE"
        f"&__comet_req=7&lsd=AdGtgRvhyjc&jazoest=21085&__spin_r=1028249517&__spin_b=trunk&__spin_t=1760073111"
        f"&__crn=comet.igweb.PolarisLoggedOutDesktopPostRouteNext&fb_api_caller_class=RelayModern"
        f"&fb_api_req_friendly_name=PolarisPostRootQuery&server_timestamps=true"
        f"&variables={encoded_variables}&doc_id=24368985919464652"
    )
    csrf = jar.get("csrftoken") or ""
    headers = {
        "accept": "*/*",
        "content-type": "application/x-www-form-urlencoded",
        "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "x-csrftoken": csrf,
        "x-ig-app-id": "936619743392459",
        "x-requested-with": "XMLHttpRequest",
        "referer": f"https://www.instagram.com/reel/{shortcode}/",
        "origin": "https://www.instagram.com",
        "Cookie": ig_cookie_header(jar),
    }
    try:
        res = requests.post(
            "https://www.instagram.com/graphql/query",
            headers=headers,
            data=payload,
            timeout=10,
        )
        body_l = (res.text or "").lower()
        if res.status_code in (401, 403) or "challenge" in body_l or "checkpoint" in body_l:
            if guard:
                guard.trip("Instagram challenged this session. Disable cookie mode.")
            return None
        if res.status_code == 429:
            if guard:
                guard.mark_soft_fail()
                if guard.fail_streak >= 3:
                    guard.trip("Instagram rate-limited (429). Soft-stopped.")
            return None
        if res.status_code != 200:
            if guard:
                guard.mark_soft_fail()
            return None
        data = res.json()
        if isinstance(data, dict) and data.get("status") == "fail":
            if guard:
                guard.trip(f"GraphQL fail: {data.get('message', 'fail')}")
            return None
        items = (
            data.get("data", {})
            .get("xdt_api__v1__media__shortcode__web_info", {})
            .get("items", [])
        )
        if not items:
            if guard:
                guard.mark_soft_fail()
            return None
        item = items[0]
        caption = item.get("caption", {}).get("text", "") or ""
        likes = item.get("like_count")
        views = item.get("play_count") or item.get("view_count") or likes
        comments = item.get("comment_count")
        taken_at = item.get("taken_at")
        posted_on = (
            datetime.fromtimestamp(taken_at, tz=timezone.utc).isoformat()
            if taken_at
            else datetime.now(timezone.utc).isoformat()
        )
        candidates = item.get("image_versions2", {}).get("candidates", [])
        thumb = item.get("display_uri") or (candidates[0].get("url") if candidates else "")
        owner = item.get("owner", {}) or item.get("user", {})
        creator = f"@{owner.get('username', '')}" if owner.get("username") else ""
        title = caption[:100].replace("\n", " ") if caption else f"#{clean_tag} reel"
        if guard:
            guard.mark_ok()
        return {
            "platform": "Instagram Reels",
            "content_type": "Reel",
            "hashtag": f"#{clean_tag}",
            "url": f"https://www.instagram.com/reel/{shortcode}/",
            "title": title.strip(),
            "description": caption.replace("\n", " ").strip(),
            "creator": creator.strip(),
            "thumbnail": thumb or "",
            "posted_on": posted_on,
            "views": views,
            "likes": likes,
            "comments": comments,
            "engagement": views or likes or 0,
            "category": classify_category(f"{title} {caption} {clean_tag}"),
            "scraped_at": datetime.now(timezone.utc).isoformat(),
            "source": "graphql",
        }
    except Exception:
        if guard:
            guard.mark_soft_fail()
        return None


# ── GUEST DISCOVERY: web search for public reel URLs ──────────────────────────
def discover_ig_codes_via_web(clean_tag: str, limit: int = 40) -> list[tuple[str, str, str]]:
    """Find public reel shortcodes via DuckDuckGo HTML — no IG cookies needed."""
    found: list[tuple[str, str, str]] = []
    seen = set()
    queries = [
        f"site:instagram.com/reel #{clean_tag}",
        f"site:instagram.com/reel {clean_tag}",
        f"instagram reel {clean_tag}",
    ]
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept-Language": "en-US,en;q=0.9",
    }
    for q in queries:
        if len(found) >= limit:
            break
        try:
            res = requests.get(
                "https://html.duckduckgo.com/html/",
                params={"q": q},
                headers=headers,
                timeout=12,
            )
            if res.status_code != 200:
                continue
            # DDG wraps destinations in uddg=
            for m in re.finditer(r"uddg=([^&\"']+)", res.text):
                dest = unquote(m.group(1))
                cm = re.search(r"instagram\.com/(?:reel|p)/([A-Za-z0-9_-]+)", dest)
                if cm:
                    code = cm.group(1)
                    if code not in seen and code.lower() not in ("reel", "p"):
                        seen.add(code)
                        found.append((code, f"#{clean_tag} reel", ""))
                        if len(found) >= limit:
                            break
            for m in re.finditer(r"instagram\.com/(?:reel|p)/([A-Za-z0-9_-]+)", res.text):
                code = m.group(1)
                if code not in seen and code.lower() not in ("reel", "p"):
                    seen.add(code)
                    found.append((code, f"#{clean_tag} reel", ""))
                    if len(found) >= limit:
                        break
        except Exception:
            continue
        _jitter_sleep(0.4, 0.9)
    return found[:limit]


def _ig_url_is_login_or_checkpoint(url: str) -> bool:
    u = (url or "").lower()
    return any(x in u for x in (
        "/accounts/login", "/login", "/challenge/", "/checkpoint/",
        "/accounts/suspended", "/consent/",
    ))


def discover_ig_codes_via_playwright(ctx, clean_tag: str, limit: int, status_container=None) -> list[tuple[str, str, str]]:
    """
    Guest IG discovery (no cookies).
    Instagram now redirects many tag URLs to /popular/{tag}/ which still serves a public reel grid.
    """
    page = ctx.new_page()
    found: list[tuple[str, str, str]] = []
    seen = set()
    try:
        try:
            from playwright_stealth import stealth_sync
            stealth_sync(page)
        except Exception:
            pass

        candidates = [
            f"https://www.instagram.com/popular/{clean_tag}/",
            f"https://www.instagram.com/explore/tags/{clean_tag}/",
            f"https://www.instagram.com/explore/tags/{clean_tag}/reels/",
            f"https://www.instagram.com/explore/search/keyword/?q=%23{quote(clean_tag)}",
        ]
        opened = False
        for url in candidates:
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=30000)
                time.sleep(2.2)
                if _ig_url_is_login_or_checkpoint(page.url):
                    continue
                n = page.locator("a[href*='/reel/'], a[href*='/p/']").count()
                if n > 0 or "/popular/" in page.url:
                    opened = True
                    break
            except Exception:
                continue

        if not opened:
            if status_container:
                status_container.info(
                    f"IG #{clean_tag}: public grid unavailable — trying web discovery fallback."
                )
            return []

        no_new = 0
        max_scrolls = max(18, int(limit * 0.7))
        for _ in range(max_scrolls):
            try:
                page.evaluate("window.scrollBy(0, Math.floor(window.innerHeight * 0.9))")
            except Exception:
                pass
            time.sleep(1.0)

            # JS extraction avoids detached Playwright element handles
            extracted = page.evaluate(
                """() => {
                    const out = [];
                    const seen = new Set();
                    document.querySelectorAll('a[href*="/reel/"], a[href*="/p/"]').forEach(a => {
                        const href = a.getAttribute('href') || '';
                        const m = href.match(/\\/(?:reel|p)\\/([^/?#]+)/);
                        if (!m || seen.has(m[1])) return;
                        seen.add(m[1]);
                        const img = a.querySelector('img');
                        out.push({
                            code: m[1],
                            alt: img ? (img.getAttribute('alt') || '') : '',
                            src: img ? (img.getAttribute('src') || '') : '',
                        });
                    });
                    return out;
                }"""
            ) or []

            before = len(seen)
            for item in extracted:
                code = item.get("code") or ""
                if not code or code in seen:
                    continue
                seen.add(code)
                found.append((code, item.get("alt") or "", item.get("src") or ""))
                if len(found) >= limit:
                    break

            if status_container:
                status_container.info(
                    f"📸 IG #{clean_tag}: Discovered {len(found)}/{limit} (guest · no cookies)"
                )
            if len(found) >= limit:
                break
            if len(seen) == before:
                no_new += 1
                if no_new >= 5:
                    break
            else:
                no_new = 0
    except Exception as e:
        if status_container:
            status_container.warning(f"IG guest Playwright: {e}")
    finally:
        try:
            page.close()
        except Exception:
            pass
    return found[:limit]


def scrape_ig_guest_sync(ctx, tag, limit=100, status_container=None, use_cookies=False):
    """
    Default path: no Instagram cookies.
    1) Try public DOM grid (works only if IG still serves tag pages logged-out).
    2) Fall back to DuckDuckGo public discovery of reel URLs.
    3) Enrich via oEmbed / public embed HTML (never GraphQL unless use_cookies).
    """
    clean_tag = tag.lower().strip("#")
    limit = min(int(limit), MAX_POSTS)
    found = discover_ig_codes_via_playwright(ctx, clean_tag, limit, status_container)

    if len(found) < max(5, limit // 5):
        if status_container:
            status_container.info(f"📸 IG #{clean_tag}: Public web discovery…")
        web_found = discover_ig_codes_via_web(clean_tag, limit)
        seen = {c for c, _, _ in found}
        for item in web_found:
            if item[0] not in seen:
                found.append(item)
                seen.add(item[0])
            if len(found) >= limit:
                break

    found = found[:limit]
    if not found:
        if status_container:
            status_container.warning(
                f"IG #{clean_tag}: 0 public reels found. Try YouTube platforms, or enable optional cookies."
            )
        return []

    guard = IgScrapeGuard() if use_cookies else None
    items = []
    # Always enrich cards: GraphQL if cookies on, else public embed/og (likes/views/creator/date).
    for idx, (code, alt, src) in enumerate(found):
        rec = None
        if use_cookies and guard and not guard.stop:
            rec = fetch_ig_metadata_graphql(code, clean_tag, guard)
            if guard.stop and status_container:
                status_container.warning(
                    f"🛑 IG soft-stop: {guard.reason} — switching to public embed metadata."
                )
        if not rec:
            rec = enrich_ig_guest(code, clean_tag, alt, src)
        items.append(rec)
        if status_container and idx % 5 == 0:
            status_container.info(
                f"📸 IG #{clean_tag}: Metadata {idx + 1}/{len(found)} "
                f"({rec.get('source', '?')} · ❤️ {rec.get('likes')} · 👁 {rec.get('views')})"
            )
        _jitter_sleep(0.35, 0.85)
    return items


# ── YOUTUBE ───────────────────────────────────────────────────────────────────
def _extract_yt_likes(html_text: str):
    patterns = [
        r'"likeCount"\s*:\s*"(\d+)"',
        r'"likeCount"\s*:\s*(\d+)',
        r'"likes"\s*:\s*(\d+)',
        r'"likeButtonViewModel".{0,400}?"accessibilityText"\s*:\s*"([\d,\.KMB]+)\s*likes?"',
        r'"accessibilityText"\s*:\s*"([\d,\.KMB]+)\s*likes?"',
        r'aria-label="([\d,\.KMB]+)\s*likes?"',
        r'aria-label="like this video along with ([\d,\.KMB]+) other people"',
    ]
    for pat in patterns:
        m = re.search(pat, html_text, re.I | re.S)
        if not m:
            continue
        raw = m.group(1)
        if raw.isdigit():
            return int(raw)
        n = parse_num(raw.replace(",", ""))
        if n is not None:
            return n
    return None


def _apply_yt_html_fields(rec: dict, html_text: str, clean_tag: str):
    t_match = re.search(r'<meta name="title" content="([^"]+)">', html_text)
    if t_match:
        rec["title"] = html.unescape(t_match.group(1)).strip()[:150]
    c_match = re.search(r'<link itemprop="name" content="([^"]+)">', html_text)
    if c_match:
        rec["creator"] = html.unescape(c_match.group(1))
    d_match = re.search(r'<meta itemprop="datePublished" content="([^"]+)">', html_text)
    if d_match:
        rec["posted_on"] = parse_relative_date(d_match.group(1))
    else:
        fallback_date = re.search(r'"uploadDate":"([^"]+)"', html_text) or re.search(
            r'"publishDate":"([^"]+)"', html_text
        )
        if fallback_date:
            rec["posted_on"] = parse_relative_date(fallback_date.group(1))
    v_match = re.search(r'<meta itemprop="interactionCount" content="(\d+)">', html_text)
    if v_match:
        rec["views"] = int(v_match.group(1))
    else:
        v_match2 = re.search(r'"viewCount":"(\d+)"', html_text)
        if v_match2:
            rec["views"] = int(v_match2.group(1))
    likes = _extract_yt_likes(html_text)
    if likes is not None:
        rec["likes"] = likes
    rec["engagement"] = rec.get("views") or rec.get("likes") or 0
    rec["category"] = classify_category(f"{rec.get('title', '')} {clean_tag}")


def fetch_yt_metadata_requests(vid_id, target_type, clean_tag, session):
    video_url = (
        f"https://www.youtube.com{'/shorts/' + vid_id if target_type == 'Shorts' else '/watch?v=' + vid_id}"
    )
    thumb = f"https://img.youtube.com/vi/{vid_id}/mqdefault.jpg"
    rec = {
        "platform": f"YouTube {target_type}",
        "content_type": "Shorts" if target_type == "Shorts" else "Video",
        "hashtag": f"#{clean_tag}",
        "title": f"#{clean_tag} {target_type[:-1]}",
        "description": "",
        "url": video_url,
        "views": 0,
        "likes": 0,
        "comments": None,
        "engagement": 0,
        "creator": "YouTube User",
        "thumbnail": thumb,
        "posted_on": datetime.now(timezone.utc).isoformat(),
        "category": classify_category(clean_tag),
        "scraped_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        res = None
        for _ in range(2):
            res = session.get(video_url, timeout=8)
            if res.status_code == 429:
                time.sleep(1.5)
                continue
            if res.status_code != 200:
                return rec
            break
        if res is None:
            return rec
        _apply_yt_html_fields(rec, res.text, clean_tag)
        return rec
    except Exception:
        return rec


def enrich_yt_video_likes(records, clean_tag, session, status_container=None):
    enriched = []
    total = len(records)
    for idx, rec in enumerate(records):
        url = rec.get("url") or ""
        m = re.search(r"[?&]v=([A-Za-z0-9_-]{11})", url)
        if not m:
            enriched.append(rec)
            continue
        vid_id = m.group(1)
        try:
            res = session.get(f"https://www.youtube.com/watch?v={vid_id}", timeout=8)
            if res.status_code == 200:
                likes = _extract_yt_likes(res.text)
                if likes is not None:
                    rec = dict(rec)
                    rec["likes"] = likes
                    if not rec.get("views"):
                        rec["engagement"] = likes
                    if not rec.get("title") or str(rec["title"]).startswith("#"):
                        t_match = re.search(r'<meta name="title" content="([^"]+)">', res.text)
                        if t_match:
                            rec["title"] = html.unescape(t_match.group(1)).strip()[:150]
        except Exception:
            pass
        enriched.append(rec)
        if status_container and idx % 10 == 0:
            status_container.info(f"▶️ YT #{clean_tag}: Enriching likes {idx + 1}/{total}")
        time.sleep(0.15)
    return enriched


def scrape_yt_deep_sync(ctx, tag, limit, status_container, fetch_shorts, fetch_videos, yt_cookies_dict):
    clean_tag = tag.lower().strip("#")
    all_rows = []
    limit = min(int(limit), MAX_POSTS)

    def perform_yt_url_pass(target_type):
        collected_ids = []
        collected_records = []
        seen_ids = set()
        if target_type == "Shorts":
            target_url = f"https://www.youtube.com/hashtag/{clean_tag}/shorts"
        else:
            target_url = f"https://www.youtube.com/results?search_query=%23{quote_plus(clean_tag)}&sp=EgIQAQ%3D%3D"

        page = ctx.new_page()
        try:
            page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
            time.sleep(2.5)
            if target_type == "Videos":
                try:
                    page.wait_for_selector("ytd-video-renderer, ytd-search", timeout=8000)
                except Exception:
                    pass

            max_scrolls = max(40, int(limit * 1.2))
            no_new_count = 0
            previous_dom_count = 0

            for _ in range(max_scrolls):
                page.evaluate("window.scrollBy(0, 4000)")
                try:
                    page.mouse.wheel(0, 3000)
                except Exception:
                    pass
                try:
                    page.keyboard.press("End")
                except Exception:
                    pass
                time.sleep(1.0)

                if target_type == "Videos":
                    extracted_items = page.evaluate(
                        r"""
                        () => {
                            const items = [];
                            const renderers = document.querySelectorAll('ytd-video-renderer, ytd-grid-video-renderer');
                            renderers.forEach(v => {
                                const a = v.querySelector('a#video-title, a#video-title-link, a[href*="/watch?v="]');
                                if (!a) return;
                                const href = a.getAttribute('href') || '';
                                const match = href.match(/v=([A-Za-z0-9_-]{11})/);
                                if (!match) return;
                                const vid_id = match[1];
                                const title = a.getAttribute('title') || a.innerText.trim();
                                const cEl = v.querySelector('.ytd-channel-name a, #channel-name a, #channel-info a');
                                const creator = cEl ? cEl.innerText.trim() : 'YouTube User';
                                let viewsStr = '', dateStr = '';
                                const spans = v.querySelectorAll('#metadata-line span, .inline-metadata-item, #metadata span');
                                spans.forEach(s => {
                                    const txt = s.innerText.trim();
                                    if (txt.toLowerCase().includes('view')) viewsStr = txt;
                                    else if (txt.toLowerCase().includes('ago')) dateStr = txt;
                                });
                                if (!viewsStr || !dateStr) {
                                    const aria = a.getAttribute('aria-label') || '';
                                    if (!viewsStr) {
                                        const vm = aria.match(/([\d,\.]+[KMB]?)\s*views?/i);
                                        if (vm) viewsStr = vm[0];
                                    }
                                    if (!dateStr) {
                                        const dm = aria.match(/\d+\s*(?:second|minute|hour|day|week|month|year)s?\s*ago/i);
                                        if (dm) dateStr = dm[0];
                                    }
                                }
                                items.push({ vid_id, title, creator, viewsStr, dateStr });
                            });
                            return items;
                        }
                        """
                    )
                    current_dom_count = len(extracted_items) if extracted_items else 0
                    if extracted_items:
                        for item in extracted_items:
                            vid_id = item["vid_id"]
                            if not vid_id or vid_id in seen_ids:
                                continue
                            seen_ids.add(vid_id)
                            views = 0
                            if item["viewsStr"]:
                                vm = re.search(r"([\d,\.]+[KMB]?)\s*views?", item["viewsStr"], re.I)
                                if vm:
                                    views = parse_num(vm.group(1))
                            collected_records.append({
                                "platform": "YouTube Videos",
                                "content_type": "Video",
                                "hashtag": f"#{clean_tag}",
                                "title": (item["title"] or f"#{clean_tag} Video")[:150],
                                "description": "",
                                "url": f"https://www.youtube.com/watch?v={vid_id}",
                                "views": views or 0,
                                "likes": 0,
                                "comments": None,
                                "engagement": views or 0,
                                "creator": item["creator"] or "YouTube User",
                                "thumbnail": f"https://img.youtube.com/vi/{vid_id}/mqdefault.jpg",
                                "posted_on": parse_relative_date(item["dateStr"]),
                                "category": classify_category(f"{item['title']} {clean_tag}"),
                                "scraped_at": datetime.now(timezone.utc).isoformat(),
                            })
                            if len(collected_records) >= limit:
                                break
                else:
                    vids = page.query_selector_all("a[href*='/shorts/']")
                    current_dom_count = len(vids)
                    for v in vids:
                        href = v.get_attribute("href") or ""
                        vid_m = re.search(r"/shorts/([A-Za-z0-9_-]{11})", href)
                        vid_id = vid_m.group(1) if vid_m else ""
                        if vid_id and vid_id not in collected_ids:
                            collected_ids.append(vid_id)
                        if len(collected_ids) >= limit:
                            break

                if status_container:
                    count = len(collected_records) if target_type == "Videos" else len(collected_ids)
                    status_container.info(f"▶️ YT #{clean_tag}: {target_type} {count}/{limit}")

                if target_type == "Videos" and len(collected_records) >= limit:
                    break
                if target_type == "Shorts" and len(collected_ids) >= limit:
                    break
                if current_dom_count == previous_dom_count:
                    no_new_count += 1
                    if no_new_count >= 6:
                        break
                else:
                    no_new_count = 0
                previous_dom_count = current_dom_count
        except Exception as e:
            if status_container:
                status_container.error(f"YT Playwright Warning ({target_type}): {e}")
        finally:
            try:
                page.close()
            except Exception:
                pass

        session = requests.Session()
        session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept-Language": "en-US,en;q=0.9",
        })
        for k, v in yt_cookies_dict.items():
            session.cookies.set(k, v, domain=".youtube.com")

        if target_type == "Videos":
            return enrich_yt_video_likes(collected_records, clean_tag, session, status_container)

        rows = []
        for idx, vid_id in enumerate(collected_ids):
            if status_container and idx % 10 == 0:
                status_container.info(
                    f"▶️ YT #{clean_tag}: Metadata Shorts {idx + 1}/{len(collected_ids)}"
                )
            rows.append(fetch_yt_metadata_requests(vid_id, target_type, clean_tag, session))
            time.sleep(0.12)
        return rows

    if fetch_shorts:
        all_rows.extend(perform_yt_url_pass("Shorts"))
    if fetch_videos:
        all_rows.extend(perform_yt_url_pass("Videos"))
    return all_rows


# ── EXECUTE ───────────────────────────────────────────────────────────────────
def execute_sync_scrape(hashtags, platforms, per_tag, status_box, progress_bar, use_ig_cookies=False):
    all_results = []
    gc.collect()
    launch_args = [
        "--disable-blink-features=AutomationControlled",
        "--no-sandbox",
        "--disable-gpu",
        "--disable-dev-shm-usage",
        "--disable-setuid-sandbox",
        "--no-zygote",
        "--single-process",
        "--mute-audio",
        "--js-flags=--max-old-space-size=256",
    ]

    with sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(headless=True, args=launch_args)
        except Exception:
            browser = pw.chromium.launch(headless=True, args=["--no-sandbox", "--single-process"])

        ctx = browser.new_context(
            viewport={"width": 1280, "height": 800},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            ),
            extra_http_headers={"Accept-Language": "en-IN,en;q=0.9"},
            locale="en-IN",
        )

        cks = []
        ig_jar = ig_cookie_map()
        if use_ig_cookies and "Instagram Reels" in platforms:
            if ig_jar.get("sessionid"):
                cks.extend(cookies_for_playwright(ig_jar, "https://www.instagram.com"))
            elif status_box:
                status_box.warning("Cookie mode on but no IG sessionid — running guest mode instead.")
                use_ig_cookies = False

        yt_req_cookies = parse_cookie_header(YT_COOKIE)
        cks.extend(cookies_for_playwright(yt_req_cookies, "https://www.youtube.com"))
        if cks:
            n_ok = inject_cookies_safe(ctx, cks, status_box)
            if status_box:
                status_box.caption(f"Cookies injected: {n_ok}/{len(cks)}")

        hashtags = list(hashtags)[:MAX_TAGS_SOFT]
        per_tag = min(int(per_tag), MAX_POSTS)
        total_tags = max(len(hashtags), 1)

        for i, tag in enumerate(hashtags):
            clean_tag = normalize_tag(tag)
            if not clean_tag:
                continue
            if progress_bar:
                progress_bar.progress(
                    float(i / total_tags),
                    f"Hashtag {i + 1}/{total_tags}: #{clean_tag}",
                )
            if status_box:
                status_box.info(f"🔎 Scraping final-list tag {i + 1}/{total_tags}: #{clean_tag}")

            tag_rows = []
            if "Instagram Reels" in platforms:
                try:
                    ig_items = scrape_ig_guest_sync(
                        ctx, clean_tag, per_tag, status_box, use_cookies=use_ig_cookies
                    )
                    tag_rows.extend(ig_items)
                except Exception as e:
                    if status_box:
                        status_box.error(f"IG #{clean_tag}: {e}")

            fetch_shorts = "YouTube Shorts" in platforms
            fetch_videos = "YouTube Videos" in platforms
            if fetch_shorts or fetch_videos:
                try:
                    yt_items = scrape_yt_deep_sync(
                        ctx, clean_tag, per_tag, status_box,
                        fetch_shorts, fetch_videos, yt_req_cookies,
                    )
                    tag_rows.extend(yt_items)
                except Exception as e:
                    if status_box:
                        status_box.error(f"YT #{clean_tag}: {e}")

            # Keep only posts whose text contains THIS final-list keyword/hashtag exactly
            before = len(tag_rows)
            tag_rows = filter_records_exact(tag_rows, [clean_tag])
            tag_rows = [annotate_matched_keywords(r, [clean_tag]) for r in tag_rows]
            if status_box:
                status_box.caption(
                    f"#{clean_tag}: {len(tag_rows)} exact matches "
                    f"(from {before} scraped for this tag)"
                )
            all_results.extend(tag_rows)

        try:
            ctx.close()
            browser.close()
        except Exception:
            pass

    gc.collect()
    return all_results


# ── SESSION STATE ─────────────────────────────────────────────────────────────
BASE_TAGS = [
    "trendingproducts", "justdropped", "newarrivals", "productlaunch", "newproduct",
    "tiktokmademebuyit", "instamademebuyit", "musthave", "viralproduct", "shopthelook",
    "kurtidesign", "meeshofinds", "ethnicwear",
]
SORT_OPTIONS = [
    "Engagement ↓", "Most Recent ↓", "Platform (Grouped)", "Views ↓", "Likes ↓",
]

if "all_tags" not in st.session_state:
    st.session_state.all_tags = list(BASE_TAGS)
if "sel_tags" not in st.session_state:
    st.session_state.sel_tags = BASE_TAGS[:2]
if "sel_plats" not in st.session_state:
    st.session_state.sel_plats = []
if "per_tag" not in st.session_state:
    st.session_state.per_tag = 50
if "sort_mode" not in st.session_state:
    st.session_state.sort_mode = "Engagement ↓"
if "fresh_refresh" not in st.session_state:
    st.session_state.fresh_refresh = True
if "use_ig_cookies" not in st.session_state:
    st.session_state.use_ig_cookies = False
if "final_keywords" not in st.session_state:
    st.session_state.final_keywords = []

st.session_state.per_tag = int(min(max(10, st.session_state.per_tag), MAX_POSTS))
st.session_state.final_keywords = [
    normalize_tag(t) for t in (st.session_state.final_keywords or []) if normalize_tag(t)
][:MAX_TAGS_SOFT]
st.session_state.sel_tags = list(st.session_state.final_keywords)
for t in st.session_state.final_keywords:
    if t not in st.session_state.all_tags:
        st.session_state.all_tags.append(t)
# Keep platform list clean — never re-inflate from stale defaults
_valid_plats = {"Instagram Reels", "YouTube Shorts", "YouTube Videos"}
st.session_state.sel_plats = [p for p in (st.session_state.sel_plats or []) if p in _valid_plats]

# ── STYLES ────────────────────────────────────────────────────────────────────
st.markdown(
    """
<meta name="referrer" content="no-referrer">
<style>
@import url('https://fonts.googleapis.com/css2?family=DM+Sans:wght@400;500;600;700&display=swap');
html, body, [class*="css"] { font-family: 'DM Sans', sans-serif !important; }
.block-container { padding: 1rem 1.5rem 2rem !important; max-width: 1280px !important; }
.hero {
  background: linear-gradient(135deg, #0f172a 0%, #1e3a5f 55%, #831843 100%);
  border-radius: 14px; padding: 18px 22px; margin-bottom: 12px;
}
.hero-t { font-size: 1.25rem; font-weight: 700; color: #f8fafc; letter-spacing: -0.02em; }
.hero-s { font-size: 0.75rem; color: #fda4af; margin-top: 4px; }
.tb { position: relative; background: #111; border-radius: 8px 8px 0 0; overflow: hidden; }
.tb img { width: 100%; height: 150px; object-fit: cover; display: block; }
.cb {
  padding: 8px 10px 10px; background: #fff; border-radius: 0 0 8px 8px;
  box-shadow: 0 2px 8px rgba(0,0,0,.08);
}
.ct {
  font-size: 11.5px; font-weight: 600; color: #1e293b; line-height: 1.3; margin: 4px 0;
  display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden;
}
.cm { font-size: 10.5px; color: #64748b; margin: 2px 0; }
.pb-ig, .pb-yts, .pb-ytv {
  display: inline-block; padding: 2px 6px; border-radius: 4px;
  font-size: 8.5px; font-weight: 700; color: #fff;
}
.pb-ig { background: #e1306c; }
.pb-yts { background: #ff0000; }
.pb-ytv { background: #cc0000; }
.ca {
  display: inline-block; padding: 2px 8px; border-radius: 11px;
  font-size: 9.5px; background: #fdf2f8; color: #9d174d; margin-top: 4px;
}
</style>""",
    unsafe_allow_html=True,
)

st.markdown(
    '<div class="hero"><div class="hero-t">Social Trend Tracker Pro</div>'
    '<div class="hero-s">IG card metadata via public embed (no GraphQL) · Free-text keywords · YouTube</div></div>',
    unsafe_allow_html=True,
)

# ── SIDEBAR ───────────────────────────────────────────────────────────────────
with st.sidebar:
    st.header("Controls")

    st.success(
        "Guest IG metadata is ON: likes, views, comments, creator & date "
        "from public embed/og pages — no GraphQL, no cookies."
    )
    use_ig_cookies = st.toggle(
        "Optional: GraphQL via IG session cookies",
        value=st.session_state.use_ig_cookies,
        help="Only if public embed misses fields. Leave OFF if Instagram blocked your account.",
    )
    st.session_state.use_ig_cookies = use_ig_cookies

    _ig_st = ig_secrets_status()
    if use_ig_cookies:
        if not _ig_st["has_sessionid"]:
            st.warning("Cookie mode needs IG_SESSIONID (or IG_COOKIE). Guest mode still works without it.")
        else:
            st.caption(
                "IG secrets: "
                + " · ".join([
                    "sessionid ✓" if _ig_st["has_sessionid"] else "sessionid ✗",
                    "csrftoken ✓" if _ig_st["has_csrftoken"] else "csrftoken ✗",
                    "ds_user_id ✓" if _ig_st["has_ds_user_id"] else "ds_user_id ✗",
                ])
            )
    if _ig_st["dropped_google"]:
        st.warning("Google cookies were stripped from the IG jar — put those in YT_COOKIE only.")
    if not YT_COOKIE:
        st.caption("YT_COOKIE optional — YouTube often works without it.")

    st.divider()
    st.subheader("Keywords / hashtags")
    st.caption(
        "1) Type manual tags and/or pick presets → 2) Build final list → 3) Scrape uses that locked list."
    )

    # Editable inputs start empty — never pre-seed from final_keywords (that made picks "assume two").
    st.text_area(
        "Manual keywords (comma-separated)",
        height=80,
        placeholder="kurti, ethnicwear, viralproduct",
        key="manual_kw_input",
    )
    if st.session_state.pop("_reset_preset_pick", False) or "preset_kw_pick" not in st.session_state:
        st.session_state.preset_kw_pick = []
    st.multiselect(
        f"Preset / dropdown picks (max {MAX_TAGS_SOFT})",
        options=st.session_state.all_tags,
        max_selections=MAX_TAGS_SOFT,
        key="preset_kw_pick",
        help="Only what you select here is merged — nothing is auto-added.",
    )

    b1, b2 = st.columns(2)
    with b1:
        build_kw = st.button("Build final list", use_container_width=True, type="primary")
    with b2:
        clear_kw = st.button("Clear final list", use_container_width=True)

    if clear_kw:
        st.session_state.final_keywords = []
        st.session_state.sel_tags = []
        st.session_state._reset_preset_pick = True
        st.rerun()

    if build_kw:
        manual = parse_keyword_list(st.session_state.get("manual_kw_input", ""))
        picked = [normalize_tag(t) for t in (st.session_state.get("preset_kw_pick") or [])]
        merged, seen = [], set()
        for tag in manual + picked:
            if tag and tag not in seen:
                seen.add(tag)
                merged.append(tag)
        merged = merged[:MAX_TAGS_SOFT]
        if not merged:
            st.warning("Add at least one manual keyword or dropdown pick.")
        else:
            for tag in merged:
                if tag not in st.session_state.all_tags:
                    st.session_state.all_tags.append(tag)
            st.session_state.final_keywords = merged
            st.session_state.sel_tags = list(merged)
            st.rerun()

    final_kw = list(st.session_state.final_keywords or [])
    if final_kw:
        st.markdown("**Final keywords (locked for scrape)**")
        # One tag per line — avoids wrap looking like truncated tags
        st.code("\n".join(f"#{t}" for t in final_kw))
        st.caption(
            f"{len(final_kw)}/{MAX_TAGS_SOFT} tags · each tag is scraped separately; "
            "only posts with that exact #tag/keyword in title/description are kept."
        )
    else:
        st.info("No final list yet. Build one from manual + dropdown picks.")

    # Platforms: start empty; only user selection counts (no silent YouTube Shorts+Videos default).
    if st.session_state.pop("_reset_plat_pick", False) or "plat_pick" not in st.session_state:
        st.session_state.plat_pick = list(st.session_state.sel_plats or [])
    st.multiselect(
        "Platforms",
        ["Instagram Reels", "YouTube Shorts", "YouTube Videos"],
        key="plat_pick",
        help="Select exactly the platforms you want — nothing is auto-added.",
    )
    # Read-only sync after widget (assignment to non-widget key is fine)
    st.session_state.sel_plats = list(st.session_state.get("plat_pick") or [])

    if "per_tag_slider" not in st.session_state:
        st.session_state.per_tag_slider = min(st.session_state.per_tag, MAX_POSTS)
    st.slider(
        "Posts per hashtag",
        min_value=10,
        max_value=MAX_POSTS,
        step=10,
        key="per_tag_slider",
    )
    st.session_state.per_tag = int(st.session_state.per_tag_slider)

    if "fresh_refresh_cb" not in st.session_state:
        st.session_state.fresh_refresh_cb = st.session_state.fresh_refresh
    st.checkbox(
        "Fresh scrape (replace stored data)",
        key="fresh_refresh_cb",
    )
    st.session_state.fresh_refresh = bool(st.session_state.fresh_refresh_cb)

    if "sort_mode_sb" not in st.session_state:
        st.session_state.sort_mode_sb = st.session_state.sort_mode
    st.selectbox(
        "Sort grid by",
        SORT_OPTIONS,
        key="sort_mode_sb",
    )
    st.session_state.sort_mode = st.session_state.sort_mode_sb

    scrape_btn = st.button("Scrape Deep Feed", type="primary", use_container_width=True)

    st.divider()
    user_data = get_user_records()
    st.metric("Stored records", len(user_data))
    if st.button("Clear session data", use_container_width=True):
        st.session_state.user_records = []
        st.rerun()

sel_tags = list(st.session_state.final_keywords or st.session_state.sel_tags)[:MAX_TAGS_SOFT]
sel_plats = st.session_state.sel_plats
per_n = min(st.session_state.per_tag, MAX_POSTS)

# ── EXECUTE SCRAPE ────────────────────────────────────────────────────────────
if scrape_btn:
    sel_tags = list(st.session_state.final_keywords or [])[:MAX_TAGS_SOFT]
    st.session_state.sel_tags = sel_tags

    if not sel_tags:
        st.error("Build a final keyword list first (manual + dropdown → Build final list).")
        st.stop()
    if not sel_plats:
        st.error("Pick at least one platform.")
        st.stop()

    st.caption(
        f"Tags: {', '.join('#' + t for t in sel_tags)} · {per_n}/tag · "
        f"IG={'cookies' if st.session_state.use_ig_cookies else 'guest (no cookies)'}"
    )
    prog_bar = st.progress(0.0, "Starting scraper…")
    status_box = st.empty()
    try:
        new_recs = execute_sync_scrape(
            sel_tags,
            sel_plats,
            per_n,
            status_box,
            prog_bar,
            use_ig_cookies=st.session_state.use_ig_cookies,
        )
        # Per-tag exact filter already applied inside execute_sync_scrape
        new_recs = [annotate_matched_keywords(r, sel_tags) for r in (new_recs or [])]
        prog_bar.empty()
        if new_recs:
            save_user_records(new_recs, replace=st.session_state.fresh_refresh)
            by_tag = count_by_hashtag(new_recs, sel_tags)
            breakdown = " · ".join(f"#{t}: {by_tag.get(t, 0)}" for t in sel_tags)
            status_box.success(
                f"Scrape completed — {len(new_recs)} exact-match records across "
                f"{len(sel_tags)} final-list tags. {breakdown}"
            )
            st.session_state.last_scrape_by_tag = by_tag
        else:
            status_box.warning(
                "0 exact matches across the final list. "
                "Each tag is scraped on its own; posts must contain that #tag/keyword in title/description."
            )
            st.session_state.last_scrape_by_tag = {t: 0 for t in sel_tags}
        time.sleep(0.8)
        st.rerun()
    except Exception as e:
        prog_bar.empty()
        status_box.empty()
        st.error(f"Execution Error: {e}")

# ── FILTER & SORT ─────────────────────────────────────────────────────────────
all_data = get_user_records()
if not all_data:
    st.info(
        "No session data yet. In the sidebar: add manual keywords and/or dropdown picks, "
        "click **Build final list**, pick platforms, then **Scrape Deep Feed**."
    )
    with st.expander("How guest Instagram works"):
        st.markdown(
            """
1. **No cookies / no GraphQL by default** — personal accounts stay safe.
2. Discovery: public **`/popular/{tag}`** reel grid.
3. **Card metadata** (likes, views, comments, creator, date, caption) comes from public mobile **embed + og:description** pages — same fields you cared about from GraphQL, without a session.
4. Optional GraphQL cookie toggle only if embed misses something.
5. Build a **final keyword list** from manual + dropdown picks, then scrape.
            """
        )
    st.stop()

df = pd.DataFrame(all_data)
for col, default in (
    ("engagement", 0), ("views", None), ("likes", None),
    ("posted_on", ""), ("hashtag", ""), ("category", "None"), ("platform", ""),
):
    if col not in df.columns:
        df[col] = default
df["engagement"] = pd.to_numeric(df["engagement"], errors="coerce").fillna(0)
df["views"] = pd.to_numeric(df["views"], errors="coerce")
df["likes"] = pd.to_numeric(df["likes"], errors="coerce")
if "comments" not in df.columns:
    df["comments"] = pd.NA
df["comments"] = pd.to_numeric(df["comments"], errors="coerce")
df["uploaded_at"] = pd.to_datetime(df["posted_on"], errors="coerce", utc=True)
# Guest rows often lack a real post date — fall back to scraped_at so L30/L7 aren't empty
if "scraped_at" in df.columns:
    _scraped = pd.to_datetime(df["scraped_at"], errors="coerce", utc=True)
    df["uploaded_at"] = df["uploaded_at"].fillna(_scraped)
df["hashtag"] = df["hashtag"].fillna("").astype(str)
df["hashtag_key"] = df["hashtag"].str.lower().str.strip().str.lstrip("#")

# Exact keyword/#hashtag must appear in title or description (not just scrape stamp).
if sel_tags:
    _mask = df.apply(
        lambda r: record_matches_keywords(r.to_dict(), sel_tags),
        axis=1,
    )
    df_sel = df[_mask].copy()
else:
    df_sel = df.copy()

st.markdown("---")
qc1, qc2, qc3 = st.columns([1, 1, 1])
with qc1:
    cat_opts = ["All"] + sorted([str(c) for c in df_sel["category"].dropna().unique()]) if not df_sel.empty else ["All"]
    cf_val = st.selectbox("Filter Category", cat_opts, key="main_cat_filter")
with qc2:
    if "main_grid_sort" not in st.session_state:
        st.session_state.main_grid_sort = st.session_state.sort_mode
    st.selectbox(
        "Sort Grid By",
        SORT_OPTIONS,
        key="main_grid_sort",
    )
    st.session_state.sort_mode = st.session_state.main_grid_sort

dff = df_sel.copy()
if sel_plats:
    dff = dff[dff["platform"].isin(sel_plats)]
if cf_val != "All":
    dff = dff[dff["category"] == cf_val]

with qc3:
    csv_b = io.StringIO()
    dff.to_csv(csv_b, index=False)
    st.markdown("<div style='padding-top:25px;'></div>", unsafe_allow_html=True)
    st.download_button(
        "⬇️ Export Data CSV",
        csv_b.getvalue(),
        "trends.csv",
        "text/csv",
        use_container_width=True,
    )

if dff.empty:
    st.info("No stored posts match the selected tags. Scrape again or clear the category filter.")
    st.stop()


def apply_sort(data_df):
    sort_mode = st.session_state.sort_mode
    d_sorted = data_df.copy()
    if sort_mode == "Engagement ↓":
        return d_sorted.sort_values("engagement", ascending=False)
    if sort_mode == "Most Recent ↓":
        return d_sorted.sort_values("uploaded_at", ascending=False, na_position="last")
    if sort_mode == "Platform (Grouped)":
        return d_sorted.sort_values(["platform", "engagement"], ascending=[True, False])
    if sort_mode == "Views ↓":
        return d_sorted.sort_values("views", ascending=False, na_position="last")
    if sort_mode == "Likes ↓":
        return d_sorted.sort_values("likes", ascending=False, na_position="last")
    return d_sorted


def fv(v):
    if v is None or pd.isna(v):
        return "—"
    v = int(v)
    if v >= 1_000_000:
        return f"{v / 1_000_000:.1f}M"
    if v >= 1_000:
        return f"{v / 1_000:.0f}K"
    return str(v)


def render_grid(data, label, max_n=500):
    if data.empty:
        st.info("No posts found for this time window.")
        return
    d = apply_sort(data).head(max_n).reset_index(drop=True)
    st.caption(f"Displaying **{len(d)}** posts (Sorted by **{st.session_state.sort_mode}**).")
    for i in range(0, len(d), 4):
        cols = st.columns(4)
        for j, (_, r) in enumerate(d.iloc[i: i + 4].iterrows()):
            with cols[j]:
                plat = r.get("platform", "")
                if plat == "Instagram Reels":
                    badge_class = "pb-ig"
                elif plat == "YouTube Shorts":
                    badge_class = "pb-yts"
                else:
                    badge_class = "pb-ytv"
                thumb = r.get("thumbnail", "")
                if thumb:
                    st.markdown(
                        f'<div class="tb"><img src="{html.escape(str(thumb), quote=True)}" '
                        f'onerror="this.parentNode.style.background=\'#f1f5f9\';this.style.display=\'none\'"></div>',
                        unsafe_allow_html=True,
                    )
                else:
                    st.markdown(
                        '<div class="tb" style="background:#fce7f3;display:flex;align-items:center;'
                        'justify-content:center;height:150px;font-size:28px">🎬</div>',
                        unsafe_allow_html=True,
                    )
                safe_title = html.escape(str(r.get("title", "")))
                safe_creator = html.escape(str(r.get("creator", "")))
                creator_div = f"<div class='cm'>👤 {safe_creator}</div>" if safe_creator else ""
                posted = str(r.get("posted_on", ""))[:10]
                posted_div = f"<div class='cm'>🕐 {posted}</div>" if posted else ""
                metric = "  ·  ".join(
                    filter(
                        None,
                        [
                            f"👁 {fv(r.get('views'))}" if not pd.isna(r.get("views")) else None,
                            f"❤️ {fv(r.get('likes'))}" if not pd.isna(r.get("likes")) else None,
                            f"💬 {fv(r.get('comments'))}" if not pd.isna(r.get("comments")) else None,
                        ],
                    )
                ) or f"Eng: {fv(r.get('engagement'))}"
                html_str = (
                    f'<div class="cb">'
                    f'<div><span class="{badge_class}">{html.escape(str(plat))}</span> '
                    f'<span style="color:#9d174d;font-size:9px">{html.escape(str(r.get("hashtag", "")))}</span></div>'
                    f'<div class="ct">{safe_title}</div>'
                    f"{creator_div}{posted_div}"
                    f'<div class="cm">{metric}</div>'
                    f'<div class="ca">🏷 {html.escape(str(r.get("category", "")))}</div>'
                    f"</div><br>"
                )
                st.markdown(html_str, unsafe_allow_html=True)
                st.link_button("Open Link ↗", r.get("url", "#"), use_container_width=True)


now = datetime.now(timezone.utc)
today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
ua = dff["uploaded_at"]
d1 = dff[ua.notna() & (ua >= today_start - timedelta(days=1))]
d7 = dff[ua.notna() & (ua >= today_start - timedelta(days=7))]
d30 = dff[ua.notna() & (ua >= today_start - timedelta(days=30))]

t_l30, t_l7, t_l1, t_all, t_stats = st.tabs([
    f"📅 L30 Days ({len(d30)})",
    f"📅 L7 Days ({len(d7)})",
    f"📅 Last 24h ({len(d1)})",
    f"🏆 Lifetime ({len(dff)})",
    "📊 Stats",
])
with t_l30:
    render_grid(d30, "l30")
with t_l7:
    render_grid(d7, "l7")
with t_l1:
    render_grid(d1, "l1d")
with t_all:
    render_grid(dff, "life")
with t_stats:
    st.subheader("Performance Summary")
    s1, s2, s3, s4 = st.columns(4)
    with s1:
        st.metric("Total Items", len(dff))
    with s2:
        st.metric("Instagram Reels", len(dff[dff["platform"] == "Instagram Reels"]))
    with s3:
        st.metric("YouTube Shorts", len(dff[dff["platform"] == "YouTube Shorts"]))
    with s4:
        st.metric("YouTube Videos", len(dff[dff["platform"] == "YouTube Videos"]))

    e1, e2, e3 = st.columns(3)
    with e1:
        st.metric("Total views", f"{int(dff['views'].fillna(0).sum()):,}")
    with e2:
        st.metric("Total likes", f"{int(dff['likes'].fillna(0).sum()):,}")
    with e3:
        st.metric("Total engagement", f"{int(dff['engagement'].fillna(0).sum()):,}")

    st.divider()
    st.markdown("#### Stats by final-list hashtag / keyword")
    tags_for_stats = [normalize_tag(t) for t in (sel_tags or st.session_state.final_keywords or []) if normalize_tag(t)]
    if not tags_for_stats and not dff.empty:
        # Fall back to whatever hashtags are on the cards themselves
        tags_for_stats = sorted({
            normalize_tag(h) for h in dff["hashtag"].tolist() if normalize_tag(str(h))
        })

    if not dff.empty and tags_for_stats:
        rows = []
        for t in tags_for_stats:
            # Prefer the stamp on each card (reliable), also count text matches
            by_stamp = dff[dff["hashtag_key"] == t]
            if by_stamp.empty:
                mask = dff.apply(
                    lambda r, tag=t: text_has_exact_tag(
                        f"{r.get('title', '')} {r.get('description', '')} {r.get('hashtag', '')}",
                        tag,
                    ),
                    axis=1,
                )
                by_stamp = dff[mask]
            rows.append({
                "hashtag": f"#{t}",
                "posts": int(len(by_stamp)),
                "instagram": int((by_stamp["platform"] == "Instagram Reels").sum()) if not by_stamp.empty else 0,
                "yt_shorts": int((by_stamp["platform"] == "YouTube Shorts").sum()) if not by_stamp.empty else 0,
                "yt_videos": int((by_stamp["platform"] == "YouTube Videos").sum()) if not by_stamp.empty else 0,
                "views_sum": int(by_stamp["views"].fillna(0).sum()) if not by_stamp.empty else 0,
                "likes_sum": int(by_stamp["likes"].fillna(0).sum()) if not by_stamp.empty else 0,
                "engagement_sum": int(by_stamp["engagement"].fillna(0).sum()) if not by_stamp.empty else 0,
            })
        tag_df = pd.DataFrame(rows)
        st.dataframe(tag_df, use_container_width=True, hide_index=True)
        chart_df = tag_df[["hashtag", "posts", "views_sum", "likes_sum", "engagement_sum"]].copy()
        chart_df["hashtag"] = chart_df["hashtag"].str.lstrip("#")
        st.markdown("##### Posts per hashtag")
        st.bar_chart(chart_df, x="hashtag", y="posts")
        st.markdown("##### Engagement per hashtag")
        st.bar_chart(chart_df, x="hashtag", y="engagement_sum")
        last = st.session_state.get("last_scrape_by_tag") or {}
        if last:
            st.caption(
                "Last scrape exact matches: "
                + " · ".join(f"#{k}: {v}" for k, v in last.items())
            )
    elif dff.empty:
        st.info("No posts in the current filter.")
    else:
        st.info("No hashtags to summarize — build a final list or scrape again.")

    st.divider()
    st.markdown("#### Top Categories by Items")
    if not dff.empty:
        cat_counts = (
            dff["category"].fillna("None").astype(str).replace("", "None").value_counts()
            .rename_axis("category").reset_index(name="posts")
        )
        st.dataframe(cat_counts, use_container_width=True, hide_index=True)
        st.bar_chart(cat_counts, x="category", y="posts")
    else:
        st.caption("No category data.")
`
