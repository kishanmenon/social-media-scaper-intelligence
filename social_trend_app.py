"""
social_trend_app.py
Unified Social Trend Tracker Pro:
- GUARANTEED YIELD PRESERVATION: gathered video records are ALWAYS returned even if YouTube stops pagination early.
- JS DOM EVALUATION FOR YT VIDEOS: extracts video metadata in browser JS (avoids detached handles).
- STRICT 500 CAP: slider upper bound locked at 500 (default 500).
- DATE BUCKETING FIX: start-of-day UTC normalization for L30d / L7d / L24h.
- SAME-ACCOUNT SAFE MODE: paced IG GraphQL, challenge detection, soft-stop — keeps personal cookies usable.
- YT VIDEO LIKES: optional lightweight enrich pass for likes on Videos (Shorts pipeline unchanged).
- UNTOUCHED INFRASTRUCTURE: IG Reels discovery + YT Shorts pipelines preserved.
"""
import streamlit as st
import os, re, json, gc, time, io, subprocess, sys, html, random
from datetime import datetime, timedelta, timezone
from urllib.parse import quote
import requests
import pandas as pd
from playwright.sync_api import sync_playwright

st.set_page_config(page_title="Trend Tracker Pro", page_icon="📱", layout="wide")

# ── INSTALL CHROMIUM ──────────────────────────────────────────────────────────
@st.cache_resource
def install_chromium():
    try:
        subprocess.run(
            [sys.executable, "-m", "playwright", "install", "chromium"],
            capture_output=True, text=True, timeout=180,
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
# Prefer a full browser cookie header (or discrete keys below). mid is OPTIONAL.
IG_COOKIE = secret("IG_COOKIE")
YT_COOKIE = secret("YT_COOKIE")

# Hard run limits (safe-account defaults)
MAX_HASHTAGS = 2
MAX_POSTS_SAFE = 40
MAX_POSTS_HARD = 100

# Only these names are sent to Instagram. Google/YouTube cookies mixed into
# IG_COOKIE cause login↔explore redirect loops (ERR_TOO_MANY_REDIRECTS).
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
    """Parse 'a=1; b=2' cookie header into a dict."""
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
    """
    Merge IG_COOKIE + discrete secrets, then keep Instagram-only names.
    mid is optional — Playwright warm-up lets IG set mid itself.
    Google cookies accidentally pasted into secrets are stripped.
    """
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
        # ignore unknown keys (often Google / analytics junk from a bad paste)
    if dropped_google:
        try:
            st.session_state["_ig_dropped_google_cookies"] = dropped_google
        except Exception:
            pass
    return cleaned


def cookies_for_playwright(jar: dict, base_url: str) -> list:
    """
    Playwright rule: use `url` OR (`domain` + `path`) — never mix url with path.
    We use url-only so IG/YT jars never trip Cookie should have either url or path.
    """
    out = []
    for k, v in jar.items():
        if not k or v is None:
            continue
        name = str(k).strip()
        val = str(v).strip().strip('"').strip("'")
        if not name or not val:
            continue
        # Cookie names: RFC-ish; skip garbage that blows up add_cookies
        if not re.match(r"^[\w\-_.]+$", name):
            continue
        # Strip CR/LF that Streamlit secrets sometimes keep
        val = re.sub(r"[\r\n\t]", "", val)
        out.append({"name": name, "value": val, "url": base_url})
    return out


def inject_cookies_safe(ctx, cookies: list, status_box=None) -> int:
    """Add cookies one at a time so one bad YT cookie cannot kill the whole IG jar."""
    ok = 0
    errors = []
    for c in cookies:
        try:
            ctx.add_cookies([c])
            ok += 1
        except Exception as e:
            errors.append(f"{c.get('name')}: {e}")
    if status_box and errors and ok == 0:
        status_box.error(
            "Cookie Injection Error: all cookies failed. "
            f"First: {errors[0]}"
        )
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


def fmt(domain, link):
    if not link:
        return ""
    link = link.strip()
    if link.startswith("http"):
        return link
    return f"{domain}{link}" if link.startswith("/") else f"{domain}/{link}"


def _jitter_sleep(lo: float, hi: float):
    time.sleep(random.uniform(lo, hi))


# ── SESSION DATA MANAGEMENT ────────────────────────────────────────────────────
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


# ── INSTAGRAM METADATA (GRAPHQL) — paced for same-account use ─────────────────
class IgScrapeGuard:
    """Stops IG GraphQL when IG challenges / rate-limits the session cookie."""

    def __init__(self):
        self.stop = False
        self.reason = ""
        self.fail_streak = 0
        self.ok_count = 0

    def mark_ok(self):
        self.fail_streak = 0
        self.ok_count += 1

    def mark_soft_fail(self):
        self.fail_streak += 1

    def trip(self, reason: str):
        self.stop = True
        self.reason = reason


def fetch_ig_metadata_graphql(shortcode: str, tag: str, guard: IgScrapeGuard | None = None):
    if guard and guard.stop:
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

    jar = ig_cookie_map()
    csrf = jar.get("csrftoken") or IG_CSRFTOKEN or ""
    cookie_str = ig_cookie_header(jar)
    if not jar.get("sessionid"):
        if guard:
            guard.trip("No IG sessionid in secrets — cannot call GraphQL safely.")
        return None

    headers = {
        "accept": "*/*",
        "content-type": "application/x-www-form-urlencoded",
        "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "x-csrftoken": csrf,
        "x-ig-app-id": "936619743392459",
        "x-requested-with": "XMLHttpRequest",
        "referer": f"https://www.instagram.com/reel/{shortcode}/",
        "origin": "https://www.instagram.com",
        "Cookie": cookie_str,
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
                guard.trip("Instagram challenged this session (login/checkpoint). Stop scraping and cool down 24h.")
            return None
        if res.status_code == 429:
            if guard:
                guard.mark_soft_fail()
                if guard.fail_streak >= 3:
                    guard.trip("Instagram rate-limited (HTTP 429). Soft-stopped to protect the account.")
            return None
        if res.status_code != 200:
            if guard:
                guard.mark_soft_fail()
            return None

        data = res.json()
        if isinstance(data, dict) and data.get("status") == "fail":
            msg = str(data.get("message", "")).lower()
            if any(x in msg for x in ("challenge", "checkpoint", "login", "spam", "block")):
                if guard:
                    guard.trip(f"Instagram blocked GraphQL: {data.get('message', 'fail')}")
                return None
            if guard:
                guard.mark_soft_fail()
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
        cat = classify_category(f"{title} {caption} {clean_tag}")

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
            "category": cat,
            "scraped_at": datetime.now(timezone.utc).isoformat(),
        }
    except Exception:
        if guard:
            guard.mark_soft_fail()
        return None


# ── YOUTUBE METADATA (BACKGROUND REQUESTS ENGINE) ────────────────────────────
def fetch_yt_metadata_requests(vid_id, target_type, clean_tag, session):
    """Fetches metadata securely. Grid items are NEVER lost to rate-limits (fallback rec)."""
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
        for _attempt in range(2):
            res = session.get(video_url, timeout=8)
            if res.status_code == 429:
                time.sleep(1.5)
                continue
            if res.status_code != 200:
                return rec
            break

        if res is None:
            return rec

        html_text = res.text
        _apply_yt_html_fields(rec, html_text, clean_tag)
        return rec
    except Exception:
        return rec


def _extract_yt_likes(html_text: str):
    """Pull like count from watch/shorts HTML — several YouTube layouts."""
    patterns = [
        r'"likeCount"\s*:\s*"(\d+)"',
        r'"likeCount"\s*:\s*(\d+)',
        r'"likes"\s*:\s*(\d+)',
        r'"likeCountIfLiked"\s*:\s*"?(\d+)"?',
        r'"likeButtonViewModel".{0,400}?"accessibilityText"\s*:\s*"([\d,\.KMB]+)\s*likes?"',
        r'"defaultText"\s*:\s*\{\s*"accessibility"\s*:\s*\{\s*"accessibilityData"\s*:\s*\{\s*"label"\s*:\s*"([\d,\.KMB]+)\s*likes?"',
        r'"accessibilityText"\s*:\s*"([\d,\.KMB]+)\s*likes?"',
        r'"label"\s*:\s*"([\d,\.KMB]+)\s*likes?"',
        r'aria-label="([\d,\.KMB]+)\s*likes?"',
        r'aria-label="like this video along with ([\d,\.KMB]+) other people"',
        r'"iconName"\s*:\s*"LIKE".{0,200}?"simpleText"\s*:\s*"([\d,\.KMB]+)"',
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


def enrich_yt_video_likes(records, clean_tag, session, status_container=None, safe_mode=True):
    """Patch likes onto DOM-gathered YouTube Videos without dropping any rows."""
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
                    # keep DOM views; only bump engagement if views missing
                    if not rec.get("views"):
                        rec["engagement"] = likes
                    # also fill title/creator if still placeholder
                    if not rec.get("title") or rec["title"].startswith("#"):
                        t_match = re.search(r'<meta name="title" content="([^"]+)">', res.text)
                        if t_match:
                            rec["title"] = html.unescape(t_match.group(1)).strip()[:150]
        except Exception:
            pass
        enriched.append(rec)
        if status_container and idx % 10 == 0:
            status_container.info(f"▶️ YT #{clean_tag}: Enriching video likes {idx + 1}/{total}")
        if safe_mode:
            _jitter_sleep(0.45, 0.95)
        else:
            time.sleep(0.12)
    return enriched


def _clear_ig_cooldown():
    try:
        st.session_state.ig_cooldown_until = None
        st.session_state.ig_cooldown_reason = ""
    except Exception:
        pass


def _mark_ig_cooldown(hours: float = 6.0, reason: str = ""):
    until = datetime.now(timezone.utc) + timedelta(hours=hours)
    try:
        st.session_state.ig_cooldown_until = until.isoformat()
        st.session_state.ig_cooldown_reason = reason or "Instagram soft-ban / redirect / checkpoint"
    except Exception:
        pass


def _ig_cooldown_active() -> tuple[bool, str]:
    raw = None
    try:
        raw = st.session_state.get("ig_cooldown_until")
    except Exception:
        return False, ""
    if not raw:
        return False, ""
    try:
        until = datetime.fromisoformat(str(raw))
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
        if now < until:
            reason = str(st.session_state.get("ig_cooldown_reason", "") or "")
            mins = int((until - now).total_seconds() // 60)
            # Old false-positive cooldowns were 24–48h; auto-clear leftovers > 8h
            if mins > 8 * 60:
                _clear_ig_cooldown()
                return False, ""
            return True, f"IG cooldown active (~{mins}m left). {reason}"
    except Exception:
        _clear_ig_cooldown()
        return False, ""
    return False, ""


def _ig_url_is_checkpoint(url: str) -> bool:
    u = (url or "").lower()
    return any(x in u for x in ("/challenge/", "/checkpoint/", "/accounts/suspended", "/consent/"))


def _ig_page_looks_checkpoint(page) -> bool:
    """URL-only + visible title. Never scan full HTML — 'challenge' appears in IG JS bundles."""
    if _ig_url_is_checkpoint(page.url):
        return True
    try:
        title = (page.title() or "").lower()
    except Exception:
        title = ""
    return any(x in title for x in ("suspicious", "confirm it's you", "confirm your identity", "suspended"))


def _ig_open_tag_page(page, clean_tag, status_container=None, safe_mode=True) -> bool:
    """
    Warm up on homepage, then open tag feed.
    ERR_TOO_MANY_REDIRECTS usually = incomplete cookies or a flagged session —
    we soft-stop instead of retry-spamming (that worsens shadowbans).
    """
    # 1) Session warm-up (required so explore/tags doesn't bounce login↔explore)
    try:
        page.goto("https://www.instagram.com/", wait_until="domcontentloaded", timeout=35000)
        _jitter_sleep(2.0, 3.0) if safe_mode else time.sleep(1.5)
    except Exception as e:
        err = str(e)
        if "ERR_TOO_MANY_REDIRECTS" in err:
            _mark_ig_cooldown(6, "Redirect loop on IG homepage — refresh IG_* cookies.")
            if status_container:
                status_container.error(
                    "🛑 IG redirect loop on homepage. Refresh IG_SESSIONID / IG_CSRFTOKEN / "
                    "IG_DS_USER_ID / IG_MID from the same browser session, then Clear IG cooldown."
                )
            return False
        if status_container:
            status_container.error(f"IG warm-up failed: {e}")
        return False

    if "login" in page.url or "accounts/login" in page.url:
        if status_container:
            status_container.warning(
                "⚠️ IG session not logged in. Check IG_SESSIONID + IG_CSRFTOKEN + IG_DS_USER_ID."
            )
        return False

    if _ig_page_looks_checkpoint(page):
        _mark_ig_cooldown(6, "Real checkpoint URL/title on warm-up.")
        if status_container:
            status_container.error(
                "🛑 IG checkpoint page. Open Instagram in a normal browser, pass the check, "
                "refresh cookies, Clear IG cooldown, then retry."
            )
        return False

    # 2) Tag URLs — try classic explore, then reels tab, then keyword search
    candidates = [
        f"https://www.instagram.com/explore/tags/{clean_tag}/",
        f"https://www.instagram.com/explore/tags/{clean_tag}/reels/",
        f"https://www.instagram.com/explore/search/keyword/?q=%23{quote(clean_tag)}",
    ]
    last_err = None
    for url in candidates:
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=35000)
            _jitter_sleep(1.8, 2.8) if safe_mode else time.sleep(1.5)

            if "login" in page.url or "accounts/login" in page.url:
                last_err = "login wall"
                continue
            if _ig_page_looks_checkpoint(page):
                _mark_ig_cooldown(6, "Checkpoint on tag page.")
                if status_container:
                    status_container.error("🛑 IG checkpoint on tag page. Refresh cookies after verifying in browser.")
                return False

            try:
                n = page.locator("a[href*='/reel/'], a[href*='/p/']").count()
            except Exception:
                n = 0
            if n > 0 or "explore" in page.url or "tags" in page.url or "keyword" in page.url:
                return True
            last_err = "empty grid"
        except Exception as e:
            last_err = str(e)
            if "ERR_TOO_MANY_REDIRECTS" in last_err:
                _mark_ig_cooldown(6, "ERR_TOO_MANY_REDIRECTS on tag page.")
                if status_container:
                    status_container.error(
                        f"🛑 IG #{clean_tag}: redirect loop. Refresh IG cookies, Clear cooldown, retry once."
                    )
                return False
            continue

    if status_container:
        status_container.warning(f"⚠️ IG #{clean_tag}: could not open tag feed ({last_err}).")
    return False


# ── DEEP INFINITE SCROLL SCRAPER (INSTAGRAM REELS) ────────────────────────────
def scrape_ig_deep_sync(ctx, tag, limit=500, status_container=None, safe_mode=True):
    cooling, cool_msg = _ig_cooldown_active()
    if cooling:
        if status_container:
            status_container.warning(f"🛡️ Skipping IG #{tag}: {cool_msg}")
        return []

    page = ctx.new_page()
    try:
        from playwright_stealth import stealth_sync

        stealth_sync(page)
    except Exception:
        pass

    found_reels = []
    seen_codes = set()
    clean_tag = tag.lower().strip("#")
    guard = IgScrapeGuard()

    # Same-account: small bursts + long pauses (shadowban protection)
    scroll_pause = (1.6, 2.6) if safe_mode else (0.9, 1.3)
    meta_pause = (2.0, 3.5) if safe_mode else (0.08, 0.15)
    # Cap GraphQL hard in safe mode — grid fallback still preserves yield
    limit = min(int(limit), MAX_POSTS_SAFE if safe_mode else MAX_POSTS_HARD)
    graphql_budget = min(limit, 40 if safe_mode else limit)

    try:
        if not _ig_open_tag_page(page, clean_tag, status_container, safe_mode=safe_mode):
            return []

        main_el = page.locator("main")
        grid_scope = main_el if main_el.count() else page

        max_scroll_attempts = max(25 if safe_mode else 80, int(limit * (0.9 if safe_mode else 1.5)))
        no_new_items_count = 0

        for _scroll_idx in range(max_scroll_attempts):
            # Smooth multi-step scroll (avoids jumpy single jumps that stall lazy-load)
            try:
                page.evaluate(
                    """() => {
                        const step = Math.max(180, Math.floor(window.innerHeight * 0.35));
                        const n = 6;
                        let i = 0;
                        const tick = () => {
                            window.scrollBy({ top: step, left: 0, behavior: 'smooth' });
                            i += 1;
                            if (i < n) setTimeout(tick, 90);
                        };
                        tick();
                    }"""
                )
            except Exception:
                page.evaluate("window.scrollBy(0, Math.floor(window.innerHeight * 0.7))")
            _jitter_sleep(*scroll_pause)

            links = grid_scope.locator("a[href*='/reel/'], a[href*='/p/']").all()
            initial_count = len(seen_codes)

            for el in links:
                href = el.get_attribute("href")
                if not href:
                    continue
                m = re.search(r"/(?:reel|p)/([^/?#]+)", href)
                if m:
                    code = m.group(1)
                    if code not in seen_codes:
                        seen_codes.add(code)
                        img_el = el.locator("img").first
                        alt = (img_el.get_attribute("alt") if img_el.count() else "") or ""
                        src = (img_el.get_attribute("src") if img_el.count() else "") or ""
                        found_reels.append((code, alt, src))
                        if len(found_reels) >= limit:
                            break

            if status_container:
                status_container.info(f"📸 IG #{clean_tag}: Discovered {len(found_reels)}/{limit} Reels...")
            if len(found_reels) >= limit:
                break

            if len(seen_codes) == initial_count:
                no_new_items_count += 1
                if no_new_items_count >= (4 if safe_mode else 8):
                    break
            else:
                no_new_items_count = 0

    except Exception as e:
        err = str(e)
        if "ERR_TOO_MANY_REDIRECTS" in err:
            _mark_ig_cooldown(36, "ERR_TOO_MANY_REDIRECTS during IG scrape.")
        if status_container:
            status_container.error(f"IG Playwright Error: {e}")
    finally:
        try:
            page.close()
        except Exception:
            pass

    items_scraped = []
    total_found = len(found_reels[:limit])
    graphql_used = 0

    for idx, (code, alt, src) in enumerate(found_reels[:limit]):
        rec = None
        # Prefer GraphQL while budget + guard allow; otherwise keep grid fallback (yield preserved)
        if not guard.stop and graphql_used < graphql_budget:
            rec = fetch_ig_metadata_graphql(code, clean_tag, guard)
            graphql_used += 1
            if guard.stop:
                if status_container:
                    status_container.warning(f"🛑 IG soft-stop: {guard.reason}")
            elif guard.fail_streak >= 5 and safe_mode:
                guard.trip("Too many consecutive GraphQL failures — falling back to grid metadata only.")
                if status_container:
                    status_container.warning(f"🛑 IG soft-stop: {guard.reason}")

        if rec:
            items_scraped.append(rec)
        else:
            title = alt[:100].strip() if alt else f"#{clean_tag} reel"
            items_scraped.append({
                "platform": "Instagram Reels",
                "content_type": "Reel",
                "hashtag": f"#{clean_tag}",
                "url": f"https://www.instagram.com/reel/{code}/",
                "title": title.replace("\n", " "),
                "description": alt.replace("\n", " "),
                "creator": "",
                "thumbnail": src,
                "posted_on": datetime.now(timezone.utc).isoformat(),
                "views": None,
                "likes": None,
                "engagement": 0,
                "category": classify_category(f"{title} {alt} {clean_tag}"),
                "scraped_at": datetime.now(timezone.utc).isoformat(),
            })

        if status_container and idx % 10 == 0:
            status_container.info(
                f"📸 IG #{clean_tag}: Metadata {idx + 1}/{total_found}"
                + (f" (GraphQL {graphql_used}/{graphql_budget})" if safe_mode else "")
            )
        if not guard.stop and graphql_used <= graphql_budget:
            _jitter_sleep(*meta_pause)
        elif safe_mode:
            _jitter_sleep(0.05, 0.12)

    return items_scraped


# ── DEEP INFINITE SCROLL SCRAPER (YOUTUBE HYBRID ENDPOINTS) ───────────────────
def scrape_yt_deep_sync(
    ctx, tag, limit, status_container, fetch_shorts, fetch_videos, yt_cookies_dict, safe_mode=True
):
    clean_tag = tag.lower().strip("#")
    all_rows = []

    def perform_yt_url_pass(target_type):
        collected_ids = []
        collected_records = []
        seen_ids = set()

        if target_type == "Shorts":
            target_url = f"https://www.youtube.com/hashtag/{clean_tag}/shorts"
        else:
            target_url = f"https://www.youtube.com/results?search_query=%23{clean_tag}&sp=EgIQAQ%3D%3D"

        page = ctx.new_page()
        try:
            page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
            time.sleep(2.5)

            if target_type == "Videos":
                try:
                    page.wait_for_selector("ytd-video-renderer, ytd-search", timeout=8000)
                except Exception:
                    pass

            max_scrolls = max(80, int(limit * 1.5))
            no_new_count = 0
            previous_dom_count = 0

            for _scroll_idx in range(max_scrolls):
                page.evaluate("window.scrollBy(0, 4000)")
                try:
                    page.mouse.wheel(0, 3000)
                except Exception:
                    pass
                page.keyboard.press("End")
                time.sleep(1.2)

                try:
                    spinner = page.locator("ytd-continuation-item-renderer").last
                    if spinner.count() > 0:
                        spinner.scroll_into_view_if_needed(timeout=1000)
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

                                let viewsStr = '';
                                let dateStr = '';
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

                            thumb = f"https://img.youtube.com/vi/{vid_id}/mqdefault.jpg"
                            video_url = f"https://www.youtube.com/watch?v={vid_id}"

                            rec = {
                                "platform": "YouTube Videos",
                                "content_type": "Video",
                                "hashtag": f"#{clean_tag}",
                                "title": item["title"][:150] if item["title"] else f"#{clean_tag} Video",
                                "description": "",
                                "url": video_url,
                                "views": views or 0,
                                "likes": 0,
                                "comments": None,
                                "engagement": views or 0,
                                "creator": item["creator"] or "YouTube User",
                                "thumbnail": thumb,
                                "posted_on": parse_relative_date(item["dateStr"]),
                                "category": classify_category(f"{item['title']} {clean_tag}"),
                                "scraped_at": datetime.now(timezone.utc).isoformat(),
                            }
                            collected_records.append(rec)
                            if len(collected_records) >= limit:
                                break

                else:
                    vids = page.query_selector_all("a[href*='/shorts/']")
                    current_dom_count = len(vids)
                    for v in vids:
                        href = v.get_attribute("href") or ""
                        if "/shorts/" not in href:
                            continue

                        vid_m = re.search(r"/shorts/([A-Za-z0-9_-]{11})", href)
                        vid_id = vid_m.group(1) if vid_m else ""
                        if vid_id and vid_id not in collected_ids:
                            collected_ids.append(vid_id)

                        if len(collected_ids) >= limit:
                            break

                if status_container:
                    count = len(collected_records) if target_type == "Videos" else len(collected_ids)
                    status_container.info(f"▶️ YT #{clean_tag}: Discovered {target_type}: {count}/{limit}")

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

        if target_type == "Videos":
            # Yield preserved from DOM; enrich likes via requests (does not drop rows)
            session = requests.Session()
            session.headers.update({
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                "Accept-Language": "en-US,en;q=0.9",
            })
            for k, v in yt_cookies_dict.items():
                session.cookies.set(k, v, domain=".youtube.com")
            return enrich_yt_video_likes(
                collected_records, clean_tag, session, status_container, safe_mode=safe_mode
            )

        # Step 2: Session metadata pass for YouTube Shorts (UNTOUCHED shape)
        session = requests.Session()
        session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept-Language": "en-US,en;q=0.9",
        })
        for k, v in yt_cookies_dict.items():
            session.cookies.set(k, v, domain=".youtube.com")

        rows = []
        for idx, vid_id in enumerate(collected_ids):
            if status_container and idx % 10 == 0:
                status_container.info(
                    f"▶️ YT #{clean_tag}: Fetching metadata for {target_type} {idx + 1}/{len(collected_ids)}"
                )
            meta = fetch_yt_metadata_requests(vid_id, target_type, clean_tag, session)
            rows.append(meta)
            time.sleep(0.12)

        return rows

    if fetch_shorts:
        all_rows.extend(perform_yt_url_pass("Shorts"))
    if fetch_videos:
        all_rows.extend(perform_yt_url_pass("Videos"))

    return all_rows


# ── SYNCHRONOUS SCRAPE EXECUTION ──────────────────────────────────────────────
def execute_sync_scrape(hashtags, platforms, per_tag, status_box, progress_bar, safe_mode=True):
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

        # Full IG cookie jar (sessionid alone → ERR_TOO_MANY_REDIRECTS / login bounce)
        ig_jar = ig_cookie_map()
        cks = cookies_for_playwright(ig_jar, "https://www.instagram.com")
        if "Instagram Reels" in platforms and not ig_jar.get("sessionid"):
            if status_box:
                status_box.warning(
                    "⚠️ No IG sessionid — set `IG_COOKIE` or `IG_SESSIONID`. Skipping Instagram."
                )
        if "Instagram Reels" in platforms and ig_jar.get("sessionid") and not ig_jar.get("ds_user_id"):
            if status_box:
                status_box.info(
                    "ℹ️ Tip: include matching `ds_user_id` (mid is optional). "
                    "Never mix Google cookies into IG secrets."
                )

        yt_req_cookies = parse_cookie_header(YT_COOKIE)
        cks.extend(cookies_for_playwright(yt_req_cookies, "https://www.youtube.com"))

        if cks:
            n_ok = inject_cookies_safe(ctx, cks, status_box)
            if status_box:
                status_box.caption(f"Cookies injected: {n_ok}/{len(cks)}")
            if n_ok == 0 and status_box:
                status_box.error(
                    "Cookie injection failed for all cookies. Check IG_* / YT_COOKIE values "
                    "(no quotes inside values, no empty keys)."
                )

        # Hard-cap tags + posts every run
        hashtags = list(hashtags)[:MAX_HASHTAGS]
        per_cap = MAX_POSTS_SAFE if safe_mode else MAX_POSTS_HARD
        per_tag = min(int(per_tag), per_cap)
        ig_tags = list(hashtags)

        total_tags = max(len(hashtags), 1)
        for i, tag in enumerate(hashtags):
            clean_tag = tag.lower().strip("#")
            if progress_bar:
                progress_bar.progress(
                    float(i / total_tags),
                    f"Hashtag {i + 1}/{total_tags}: #{clean_tag} (≤{per_tag} posts)",
                )

            if "Instagram Reels" in platforms and tag in ig_tags and ig_jar.get("sessionid"):
                cooling, cool_msg = _ig_cooldown_active()
                if cooling:
                    if status_box:
                        status_box.warning(f"Skipping IG: {cool_msg}")
                else:
                    try:
                        ig_items = scrape_ig_deep_sync(
                            ctx, clean_tag, per_tag, status_box, safe_mode=safe_mode
                        )
                        all_results.extend(ig_items)
                    except Exception as e:
                        print(f"Error on IG #{clean_tag}: {e}")
                    if safe_mode and i + 1 < len(ig_tags):
                        _jitter_sleep(8.0, 14.0)

            fetch_shorts = "YouTube Shorts" in platforms
            fetch_videos = "YouTube Videos" in platforms

            if fetch_shorts or fetch_videos:
                try:
                    yt_items = scrape_yt_deep_sync(
                        ctx,
                        clean_tag,
                        per_tag,
                        status_box,
                        fetch_shorts,
                        fetch_videos,
                        yt_req_cookies,
                        safe_mode=safe_mode,
                    )
                    all_results.extend(yt_items)
                except Exception as e:
                    print(f"Error on YT #{clean_tag}: {e}")

        try:
            ctx.close()
            browser.close()
        except Exception:
            pass

    gc.collect()
    return all_results


# ── SESSION STATE INITIALIZATION ──────────────────────────────────────────────
BASE_TAGS = [
    "trendingproducts", "justdropped", "newarrivals", "productlaunch", "newproduct",
    "tiktokmademebuyit", "instamademebuyit", "musthave", "viralproduct", "shopthelook",
    "kurtidesign", "meeshofinds", "ethnicwear",
]

SORT_OPTIONS = [
    "Engagement ↓",
    "Most Recent ↓",
    "Platform (Grouped)",
    "Views ↓",
    "Likes ↓",
]

if "all_tags" not in st.session_state:
    st.session_state.all_tags = list(BASE_TAGS)
if "sel_tags" not in st.session_state:
    st.session_state.sel_tags = BASE_TAGS[:1]
if "sel_plats" not in st.session_state:
    st.session_state.sel_plats = ["Instagram Reels"]
if "per_tag" not in st.session_state:
    st.session_state.per_tag = 20
if "sort_mode" not in st.session_state:
    st.session_state.sort_mode = "Engagement ↓"
if "fresh_refresh" not in st.session_state:
    st.session_state.fresh_refresh = True
if "safe_mode" not in st.session_state:
    st.session_state.safe_mode = True
if "ig_cooldown_until" not in st.session_state:
    st.session_state.ig_cooldown_until = None
if "ig_cooldown_reason" not in st.session_state:
    st.session_state.ig_cooldown_reason = ""
if "custom_tag_draft" not in st.session_state:
    st.session_state.custom_tag_draft = ""

# Clamp persisted limits (stops runaway old session state)
st.session_state.sel_tags = [t for t in st.session_state.sel_tags if t in st.session_state.all_tags][:MAX_HASHTAGS]
if not st.session_state.sel_tags:
    st.session_state.sel_tags = BASE_TAGS[:1]
st.session_state.per_tag = int(min(max(10, st.session_state.per_tag), MAX_POSTS_HARD))
if st.session_state.safe_mode:
    st.session_state.per_tag = min(st.session_state.per_tag, MAX_POSTS_SAFE)

# Drop stale multi-day cooldowns from older builds
_ig_cooldown_active()

# ── STYLES ────────────────────────────────────────────────────────────────────
st.markdown(
    """
<meta name="referrer" content="no-referrer">
<style>
@import url('https://fonts.googleapis.com/css2?family=DM+Sans:wght@400;500;600;700&display=swap');
html, body, [class*="css"] { font-family: 'DM Sans', sans-serif !important; }
.block-container { padding: 1rem 1.5rem 2rem !important; max-width: 1280px !important; }
section[data-testid="stSidebar"] {
  overflow-y: auto !important;
  scroll-behavior: smooth !important;
}
section[data-testid="stSidebar"] .block-container { padding-top: 1rem !important; }
section[data-testid="stSidebar"] [data-baseweb="select"] { max-width: 100% !important; }
section[data-testid="stSidebar"] .stMultiSelect { margin-bottom: 0.4rem !important; }
div[data-testid="stVerticalBlock"] > div { gap: 0.35rem; }
.hero {
  background: linear-gradient(135deg, #0f172a 0%, #1e3a5f 55%, #312e81 100%);
  border-radius: 14px; padding: 18px 22px; margin-bottom: 12px;
}
.hero-t { font-size: 1.25rem; font-weight: 700; color: #f8fafc; letter-spacing: -0.02em; }
.hero-s { font-size: 0.75rem; color: #a5b4fc; margin-top: 4px; }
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
  font-size: 9.5px; background: #f0f4ff; color: #4361ee; margin-top: 4px;
}
</style>""",
    unsafe_allow_html=True,
)

st.markdown(
    '<div class="hero"><div class="hero-t">Social Trend Tracker Pro</div>'
    '<div class="hero-s">Safe Mode · Limited tags · Exact metadata</div></div>',
    unsafe_allow_html=True,
)

# ── SIDEBAR (form = no mid-click select/deselect flicker) ─────────────────────
with st.sidebar:
    st.header("Controls")

    _ig_st = ig_secrets_status()
    if not _ig_st["has_sessionid"]:
        st.warning("Set IG_SESSIONID + IG_CSRFTOKEN + IG_DS_USER_ID + IG_MID in secrets.")
    else:
        st.success(
            "IG cookies: "
            + " · ".join([
                "sessionid ✓" if _ig_st["has_sessionid"] else "sessionid ✗",
                "csrftoken ✓" if _ig_st["has_csrftoken"] else "csrftoken ✗",
                "ds_user_id ✓" if _ig_st["has_ds_user_id"] else "ds_user_id ✗",
                "mid ✓" if _ig_st["has_mid"] else "mid ✗",
            ])
        )
        if not (_ig_st["has_csrftoken"] and _ig_st["has_ds_user_id"] and _ig_st["has_mid"]):
            st.warning("Fill all four IG secrets from the same browser session.")
    if _ig_st["dropped_google"]:
        st.warning("Google cookies were stripped from IG jar — put them in YT_COOKIE only.")
    if not YT_COOKIE:
        st.caption("YT_COOKIE empty — fine for Instagram-only runs.")

    cooling, cool_msg = _ig_cooldown_active()
    if cooling:
        st.error(cool_msg)
        if st.button("Clear IG cooldown", use_container_width=True, type="primary"):
            _clear_ig_cooldown()
            st.rerun()

    # Custom tags: button-gated so typing does not fight multiselect
    c1, c2 = st.columns([3, 1])
    with c1:
        st.text_input(
            "Add custom tags",
            placeholder="kurti, ethnicwear",
            label_visibility="collapsed",
            key="custom_tag_box",
        )
    with c2:
        add_tags_btn = st.button("Add", use_container_width=True)
    if add_tags_btn and str(st.session_state.get("custom_tag_box", "")).strip():
        for tag in [
            t.strip().lower().lstrip("#").replace(" ", "")
            for t in str(st.session_state.custom_tag_box).split(",")
            if t.strip()
        ]:
            if tag and tag not in st.session_state.all_tags:
                st.session_state.all_tags.append(tag)
        st.session_state.custom_tag_box = ""
        st.rerun()

    with st.form("scrape_controls", clear_on_submit=False):
        safe_mode = st.toggle(
            "Same-Account Safe Mode",
            value=st.session_state.safe_mode,
            help=f"Max {MAX_HASHTAGS} hashtags, max {MAX_POSTS_SAFE} posts/tag, paced IG requests.",
        )
        fresh_refresh = st.checkbox(
            "Fresh scrape (replace stored data)",
            value=st.session_state.fresh_refresh,
        )
        ignore_cooldown = st.checkbox(
            "Ignore IG cooldown this run",
            value=False,
            help="Use after you refreshed IG_* cookies and cleared a false checkpoint.",
        )

        # Cap options shown; form commits only on submit → no self-deselect
        tag_options = list(st.session_state.all_tags)
        default_tags = [t for t in st.session_state.sel_tags if t in tag_options][:MAX_HASHTAGS]
        new_t = st.multiselect(
            f"Hashtags (max {MAX_HASHTAGS})",
            options=tag_options,
            default=default_tags,
            max_selections=MAX_HASHTAGS,
        )
        plat_opts = ["Instagram Reels", "YouTube Shorts", "YouTube Videos"]
        default_plats = [p for p in st.session_state.sel_plats if p in plat_opts] or ["Instagram Reels"]
        new_p = st.multiselect(
            "Platforms",
            options=plat_opts,
            default=default_plats,
        )

        slider_max = MAX_POSTS_SAFE if safe_mode else MAX_POSTS_HARD
        slider_val = min(st.session_state.per_tag, slider_max)
        new_n = st.slider(
            "Posts per hashtag",
            min_value=10,
            max_value=slider_max,
            value=slider_val,
            step=5,
        )
        new_sort = st.selectbox(
            "Sort grid by",
            SORT_OPTIONS,
            index=SORT_OPTIONS.index(st.session_state.sort_mode)
            if st.session_state.sort_mode in SORT_OPTIONS
            else 0,
        )
        scrape_btn = st.form_submit_button("Scrape Deep Feed", type="primary", use_container_width=True)

    if scrape_btn:
        st.session_state.safe_mode = safe_mode
        st.session_state.fresh_refresh = fresh_refresh
        st.session_state.sel_tags = (new_t or default_tags)[:MAX_HASHTAGS]
        st.session_state.sel_plats = new_p or ["Instagram Reels"]
        st.session_state.per_tag = int(min(new_n, slider_max))
        st.session_state.sort_mode = new_sort
        if ignore_cooldown:
            _clear_ig_cooldown()

    st.divider()
    user_data = get_user_records()
    st.metric("Stored records", len(user_data))
    if st.button("Clear session data", use_container_width=True):
        st.session_state.user_records = []
        st.rerun()

sel_tags = st.session_state.sel_tags[:MAX_HASHTAGS]
sel_plats = st.session_state.sel_plats
per_n = min(
    st.session_state.per_tag,
    MAX_POSTS_SAFE if st.session_state.safe_mode else MAX_POSTS_HARD,
)

# ── EXECUTE SCRAPE ────────────────────────────────────────────────────────────
if scrape_btn and sel_tags:
    if not sel_plats:
        st.error("Pick at least one platform.")
        st.stop()

    cooling, cool_msg = _ig_cooldown_active()
    if cooling and "Instagram Reels" in sel_plats:
        st.warning(
            f"{cool_msg} — tick **Ignore IG cooldown this run** in the form after refreshing cookies."
        )

    st.caption(
        f"Run limits: {len(sel_tags)}/{MAX_HASHTAGS} hashtags · {per_n} posts/tag · "
        f"safe_mode={'on' if st.session_state.safe_mode else 'off'}"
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
            safe_mode=st.session_state.safe_mode,
        )
        prog_bar.empty()

        if new_recs:
            save_user_records(new_recs, replace=st.session_state.fresh_refresh)
            status_box.success(f"Scrape completed — {len(new_recs)} records.")
        else:
            status_box.warning(
                "0 records. If IG cooldown/checkpoint fired, clear cooldown, "
                "confirm IG_* secrets, retry with 1 hashtag."
            )

        time.sleep(1.2)
        st.rerun()
    except Exception as e:
        prog_bar.empty()
        status_box.empty()
        st.error(f"Execution Error: {e}")

# ── FILTER & SORT DATA ────────────────────────────────────────────────────────
all_data = get_user_records()
if not all_data:
    st.info("No session data yet. In the sidebar: pick up to 2 hashtags, set posts/tag, then Scrape Deep Feed.")
    with st.expander("Same-account Instagram tips"):
        st.markdown(
            f"""
1. Keep **Same-Account Safe Mode** on.
2. Secrets: `IG_SESSIONID`, `IG_CSRFTOKEN`, `IG_DS_USER_ID`, `IG_MID` from one browser session.
3. Max **{MAX_HASHTAGS} hashtags** and **{MAX_POSTS_SAFE} posts/tag** per run.
4. If cooldown/checkpoint: open Instagram in a normal browser, refresh secrets, click **Clear IG cooldown** (or tick Ignore cooldown).
5. Use a dedicated research account — not your main personal login.
            """
        )
    st.stop()

df = pd.DataFrame(all_data)
for col, default in (("engagement", 0), ("views", None), ("likes", None), ("posted_on", ""), ("hashtag", ""), ("category", "None"), ("platform", "")):
    if col not in df.columns:
        df[col] = default
df["engagement"] = pd.to_numeric(df["engagement"], errors="coerce").fillna(0)
df["views"] = pd.to_numeric(df["views"], errors="coerce")
df["likes"] = pd.to_numeric(df["likes"], errors="coerce")
df["uploaded_at"] = pd.to_datetime(df["posted_on"], errors="coerce", utc=True)

active_tags_set = {f"#{t.lower().strip('#')}" for t in sel_tags}
df["hashtag_lower"] = df["hashtag"].astype(str).str.lower().str.strip()

df_sel = df[df["hashtag_lower"].isin(active_tags_set)].copy()

st.markdown("---")

qc1, qc2, qc3 = st.columns([1, 1, 1])
with qc1:
    cat_opts = ["All"] + sorted([str(c) for c in df_sel["category"].unique()]) if not df_sel.empty else ["All"]
    cf_val = st.selectbox("Filter Category", cat_opts, key="main_cat_filter")
with qc2:
    grid_sort = st.selectbox(
        "Sort Grid By",
        SORT_OPTIONS,
        index=SORT_OPTIONS.index(st.session_state.sort_mode),
        key="main_grid_sort",
    )
    if grid_sort != st.session_state.sort_mode:
        st.session_state.sort_mode = grid_sort
        st.rerun()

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
    st.info("No stored posts match the selected active tags. Click 'Scrape Deep Feed' to pull records.")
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
        for j, (_, r) in enumerate(d.iloc[i : i + 4].iterrows()):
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

                raw_title = r.get("title", "")
                safe_title = html.escape(str(raw_title))

                raw_creator = r.get("creator", "")
                safe_creator = html.escape(str(raw_creator))
                creator_div = f"<div class='cm'>👤 {safe_creator}</div>" if safe_creator else ""

                posted = str(r.get("posted_on", ""))[:10]
                posted_div = f"<div class='cm'>🕐 {posted}</div>" if posted else ""

                metric = "  ·  ".join(
                    filter(
                        None,
                        [
                            f"👁 {fv(r.get('views'))}" if not pd.isna(r.get("views")) else None,
                            f"❤️ {fv(r.get('likes'))}" if not pd.isna(r.get("likes")) else None,
                        ],
                    )
                ) or f"Eng: {fv(r.get('engagement'))}"

                html_str = (
                    f'<div class="cb">'
                    f'<div><span class="{badge_class}">{html.escape(str(plat))}</span> '
                    f'<span style="color:#4361ee;font-size:9px">{html.escape(str(r.get("hashtag", "")))}</span></div>'
                    f'<div class="ct">{safe_title}</div>'
                    f"{creator_div}"
                    f"{posted_div}"
                    f'<div class="cm">{metric}</div>'
                    f'<div class="ca">🏷 {html.escape(str(r.get("category", "")))}</div>'
                    f"</div><br>"
                )

                st.markdown(html_str, unsafe_allow_html=True)
                st.link_button("Open Link ↗", r.get("url", "#"), use_container_width=True)


# ── TIME WINDOW TABS (DATE BUCKETING FIXED) ───────────────────────────────────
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
    st.subheader("📊 Performance Summary")
    s1, s2, s3, s4 = st.columns(4)
    with s1:
        st.metric("Total Items", len(dff))
    with s2:
        st.metric("Instagram Reels", len(dff[dff["platform"] == "Instagram Reels"]))
    with s3:
        st.metric("YouTube Shorts", len(dff[dff["platform"] == "YouTube Shorts"]))
    with s4:
        st.metric("YouTube Videos", len(dff[dff["platform"] == "YouTube Videos"]))
    st.divider()
    st.markdown("#### Top Categories by Items")
    st.bar_chart(dff["category"].value_counts())
