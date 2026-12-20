#!/usr/bin/env python3
"""Build The Daybook: fetch RSS feeds, embed resized images, write index.html.
Usage: python3 build.py OUTPUT_HTML
"""
import sys, json, re, html, base64, io, subprocess, hashlib, copy
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from concurrent.futures import ThreadPoolExecutor
import xml.etree.ElementTree as ET
from PIL import Image

OUT = sys.argv[1] if len(sys.argv) > 1 else "index.html"
STANDALONE = "--standalone" in sys.argv

HEAD = """<!doctype html><html lang="en-GB"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="default">
<meta name="apple-mobile-web-app-title" content="Daybook">
<meta name="robots" content="noindex">
<link rel="manifest" href="manifest.json">
<link rel="apple-touch-icon" href="apple-touch-icon.png">
<style>:root{padding-top:env(safe-area-inset-top,0px);padding-bottom:env(safe-area-inset-bottom,0px)}
body{margin:0;font:14px system-ui,sans-serif}img{max-width:100%}[hidden]{display:none!important}</style>
</head><body>"""
MEDIA = "{http://search.yahoo.com/mrss/}"
ATOM = "{http://www.w3.org/2005/Atom}"

import os, urllib.parse
from datetime import timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
GUARDIAN_KEY = os.environ.get("GUARDIAN_KEY", "").strip()

# Section order, page keys, how many stories each holds, and the most any one source may contribute
SECTION_DEFS = [
    ("uk", "UK", 20, 6),
    ("world", "World", 14, 6),
    ("environment", "Environment", 12, 6),
    ("ai", "AI", 20, 5),
    ("aiwriters", "AI Writers", 14, 3),
    ("technology", "Technology", 12, 6),
    ("work", "Work", 14, 6),
    ("writers", "Writers", 14, 3),
    ("diary", "Country Diary", 7, 7),
    ("genx", "Gen X & Ageism", 14, 14),
]
REPORT = []

# Last good stories per source, so a source that fails briefly keeps its stories for up to a day
CACHE_URL = os.environ.get("DAYBOOK_CACHE_URL", "https://magnuswood.github.io/Daybook/cache.json")
CACHE_HOURS = 24
OLD_CACHE, NEW_CACHE = {}, {}


def load_sources():
    by_label = {label.lower(): key for key, label, _, _ in SECTION_DEFS}
    feeds = {key: [] for key, _, _, _ in SECTION_DEFS}
    path = os.path.join(HERE, "sources.txt")
    for n, raw in enumerate(open(path, encoding="utf-8"), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [x.strip() for x in line.split("|")]
        if len(parts) != 3 or not all(parts):
            REPORT.append(f"line {n}: skipped, needs Section | Name | address")
            continue
        sec, name, addr = parts
        key = by_label.get(sec.lower())
        if not key:
            REPORT.append(f"line {n}: skipped, no section called '{sec}'")
            continue
        feeds[key].append((name, addr))
    return [(key, label, feeds[key], n, cap) for key, label, n, cap in SECTION_DEFS]


# Publishers with hard paywalls or tight meters, dropped from the Google News searches
PAYWALLED = [
    "the times", "sunday times", "financial times", "ft.com", "telegraph", "economist",
    "wall street journal", "wsj", "bloomberg", "new york times", "nytimes", "washington post",
    "the atlantic", "new yorker", "harvard business review", "hbr", "business insider",
    "insider", "spectator", "new statesman", "wired", "the information", "barron",
    "the athletic", "thetimes", "times of london", "evening standard insider", "politico pro",
    "personnel today premium", "hr magazine premium", "mit technology review", "fortune",
    "the australian", "globe and mail", "le monde", "haaretz", "boston globe", "la times",
    "los angeles times", "chicago tribune", "the herald", "the scotsman", "irish times",
]


def gated(src):
    s = src.lower()
    return any(p in s for p in PAYWALLED)


def curl(url, binary=False):
    r = subprocess.run(["curl", "-sL", "--retry", "2", "--retry-delay", "2", "--max-time", "20", "-A", "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) TheDaybook/1.0", url],
                       capture_output=True)
    if r.returncode != 0:
        return None
    return r.stdout if binary else r.stdout.decode("utf-8", "replace")


def clean(text, limit=220):
    t = html.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    t = re.sub(r"\s+", " ", t).strip()
    t = re.sub(r"(Continue reading\.*|Read the full story at .*|The post .* appeared first on .*)$", "", t).strip()
    if re.match(r"(?i)open this post in the browser", t):
        t = ""
    if len(t) > limit:
        t = t[:limit].rsplit(" ", 1)[0] + "…"
    return t


def pick_image(item, source):
    if "bbci.co.uk" in source:
        th = item.find(MEDIA + "thumbnail")
        if th is not None and th.get("url"):
            return re.sub(r"/standard/\d+/", "/standard/800/", th.get("url"))
    enc = item.find("enclosure")
    if enc is not None and (enc.get("type") or "").startswith("image") and enc.get("url"):
        return enc.get("url")
    best, bw = None, 0
    for mc in item.findall(MEDIA + "content"):
        w = int(mc.get("width") or 0)
        if mc.get("url") and w > bw:
            best, bw = mc.get("url"), w
    return best


def parse(source, url):
    xml = curl(url)
    out = []
    if not xml:
        return out
    try:
        root = ET.fromstring(xml.encode("utf-8"))
    except ET.ParseError:
        return out
    if root.tag == ATOM + "feed":
        return parse_atom(root, source)
    for it in root.iter("item"):
        title = clean(it.findtext("title"), 300)
        link = (it.findtext("link") or "").strip()
        if not title or not link:
            continue
        if re.search(r"[–-]\s*(video|in pictures|live)$", title, re.I) or "/live/" in link:
            continue
        src = source
        if source == "Google News":
            s = it.find("source")
            if s is not None and s.text:
                src = s.text.strip()
                title = re.sub(r"\s+-\s+" + re.escape(src) + r"$", "", title)
            if gated(src):
                continue
            summary = ""
        else:
            summary = clean(it.findtext("description"))
            link = re.sub(r"\?at_medium=RSS.*$", "", link)
        try:
            dt = parsedate_to_datetime(it.findtext("pubDate")).astimezone(timezone.utc)
        except Exception:
            dt = datetime.now(timezone.utc)
        # BBC feeds include video/sport/iplayer links that age badly; keep articles
        if "bbc." in link and ("/videos/" in link or "/sounds/" in link or "/iplayer/" in link):
            continue
        out.append({"t": title, "u": link, "s": summary, "src": src,
                    "d": dt.isoformat(), "img": pick_image(it, url) if source != "Google News" else None})
    return out


def parse_atom(root, source):
    out = []
    for e in root.iter(ATOM + "entry"):
        title = clean(e.findtext(ATOM + "title"), 300)
        link = ""
        for l in e.findall(ATOM + "link"):
            if l.get("rel", "alternate") == "alternate":
                link = l.get("href", "")
        if not title or not link:
            continue
        body = e.findtext(ATOM + "content") or e.findtext(ATOM + "summary") or ""
        m = re.search(r"<p>(.*?)</p>", body, re.S)
        img = re.search(r'<img[^>]+src="([^"]+)"', body)
        try:
            dt = datetime.fromisoformat((e.findtext(ATOM + "published") or e.findtext(ATOM + "updated")).replace("Z", "+00:00"))
        except Exception:
            dt = datetime.now(timezone.utc)
        out.append({"t": title, "u": link, "s": clean(m.group(1) if m else body), "src": source,
                    "d": dt.astimezone(timezone.utc).isoformat(), "img": html.unescape(img.group(1)) if img else None})
    return out


def looks_like_feed(text):
    head = (text or "")[:1500].lower()
    return "<rss" in head or "<feed" in head or "<rdf:rdf" in head


def find_feed(addr):
    """Turn any web address into a feed address, or None."""
    if not re.match(r"https?://", addr):
        addr = "https://" + addr
    host = urllib.parse.urlparse(addr).netloc.lower()
    if host.endswith(".substack.com") and urllib.parse.urlparse(addr).path in ("", "/"):
        return addr.rstrip("/") + "/feed"
    page = curl(addr)
    if not page:
        return None
    if looks_like_feed(page):
        return addr
    for m in re.finditer(r"<link[^>]+>", page, re.I):
        tag = m.group(0)
        if re.search(r"application/(rss|atom)\+xml", tag, re.I):
            href = re.search(r'href=["\']([^"\']+)', tag)
            if href:
                return urllib.parse.urljoin(addr, html.unescape(href.group(1)))
    base = addr.rstrip("/")
    for tail in ("/feed", "/rss.xml", "/feed.xml", "/rss", "/atom.xml", "/index.xml"):
        if looks_like_feed(curl(base + tail)):
            return base + tail
    return None


def guardian(name, ref):
    if not GUARDIAN_KEY:
        REPORT.append(f"{name}: skipped, no Guardian key set")
        return []
    q = {"api-key": GUARDIAN_KEY, "page-size": "20", "order-by": "newest",
         "show-fields": "thumbnail,trailText", "type": "article"}
    q["tag" if "/" in ref else "section"] = ref
    raw = curl("https://content.guardianapis.com/search?" + urllib.parse.urlencode(q))
    try:
        res = json.loads(raw)["response"]["results"]
    except Exception:
        REPORT.append(f"{name}: Guardian did not answer")
        return []
    out = []
    for r in res:
        f = r.get("fields") or {}
        img = f.get("thumbnail")
        if img:
            img = re.sub(r"/\d+\.jpg$", "/1000.jpg", img)
        out.append({"t": clean(r.get("webTitle"), 300), "u": r["webUrl"], "s": clean(f.get("trailText")),
                    "src": name, "d": datetime.fromisoformat(r["webPublicationDate"].replace("Z", "+00:00")).isoformat(), "img": img, "thumb": f.get("thumbnail")})
    return out


def news_search(name, query):
    url = ("https://www.bing.com/news/search?format=rss&setlang=en-GB&cc=GB&qft=sortbydate%3d%221%22&q="
           + urllib.parse.quote_plus(query))
    raw = curl(url)
    out = []
    try:
        root = ET.fromstring(raw.encode("utf-8"))
    except Exception:
        REPORT.append(f"{name}: search did not answer")
        return out
    cutoff = datetime.now(timezone.utc) - timedelta(days=21)
    # a story must actually mention the search: the quoted phrase if there is one, else the first word
    m = re.search(r'"([^"]+)"', query)
    must = (m.group(1) if m else query.split()[0]).lower()
    for it in root.iter("item"):
        link = it.findtext("link") or ""
        real = urllib.parse.parse_qs(urllib.parse.urlparse(link).query).get("url", [link])[0]
        src = ""
        for child in it:
            if child.tag.endswith("Source"):
                src = (child.text or "").strip()
        src = re.sub(r"\s+on MSN$", "", src)
        if not src or gated(src) or gated(real):
            continue
        text = ((it.findtext("title") or "") + " " + (it.findtext("description") or "")).lower()
        if must not in text:
            continue
        try:
            dt = parsedate_to_datetime(it.findtext("pubDate")).astimezone(timezone.utc)
        except Exception:
            continue
        if dt < cutoff:
            continue
        out.append({"t": clean(it.findtext("title"), 300), "u": real, "s": clean(it.findtext("description")),
                    "src": src, "d": dt.isoformat(), "img": None})
    return out


def fetch(name, addr):
    try:
        if addr.startswith("guardian:"):
            return guardian(name, addr.split(":", 1)[1].strip())
        if addr.startswith("search:"):
            return news_search(name, addr.split(":", 1)[1].strip())
        direct = re.match(r"https?://", addr) and re.search(r"(rss|atom|feed|\.xml)", addr.split("?")[0].lower())
        if direct:
            got = parse(name, addr)
            if got:
                return got
        feed = find_feed(addr)
        if not feed:
            REPORT.append(f"{name}: no feed found at {addr}")
            return []
        got = parse(name, feed)
        if not got:
            REPORT.append(f"{name}: feed empty or unreadable ({feed})")
        return got
    except Exception as e:
        REPORT.append(f"{name}: failed ({e})")
        return []


def norm(t):
    return re.sub(r"[^a-z0-9]", "", t.lower())[:60]


def build_section(sec):
    key, label, feeds, n, cap = sec
    items = []
    for name, addr in feeds:
        ck = f"{key}|{name}|{addr}"
        got = fetch(name, addr)
        if got:
            NEW_CACHE[ck] = {"at": datetime.now(timezone.utc).isoformat(), "items": copy.deepcopy(got)}
        else:
            old = OLD_CACHE.get(ck)
            try:
                fresh = old and datetime.now(timezone.utc) - datetime.fromisoformat(old["at"]) < timedelta(hours=CACHE_HOURS)
            except Exception:
                fresh = False
            if fresh:
                got = copy.deepcopy(old["items"])
                NEW_CACHE[ck] = old
                REPORT.append(f"{name}: showing its stories from the build at {old['at'][11:16]} UTC {old['at'][:10]}")
        got = sorted(got, key=lambda x: x["d"], reverse=True)
        items.extend(got[:cap])
    if key == "diary":
        for x in items:
            m = re.match(r"(?i)country diary(?: \d{4})?:\s*(.*?)(?:\s*\|\s*(.+))?$", x["t"])
            if m:
                x["t"] = m.group(1)
                x["src"] = "Country Diary" + (" · " + m.group(2) if m.group(2) else "")
    else:
        items = [x for x in items if "country-diary" not in x["u"]]
    seen, uniq = set(), []
    for x in sorted(items, key=lambda x: x["d"], reverse=True):
        k = norm(x["t"])
        if k in seen:
            continue
        seen.add(k)
        uniq.append(x)
    # interleave sources so one publisher does not swamp the top (not for searches)
    if len(feeds) > 1 and not any(a.startswith("search:") for _, a in feeds):
        by = {}
        for x in uniq:
            by.setdefault(x["src"], []).append(x)
        lists = list(by.values())
        mixed = []
        while any(lists):
            for l in lists:
                if l:
                    mixed.append(l.pop(0))
        uniq = mixed
    for i, x in enumerate(uniq[:6]):
        if x["img"]:
            uniq.insert(0, uniq.pop(i))
            break
    for x in uniq:
        x.pop("thumb", None)
    return key, label, uniq[:n]


def embed(url, width):
    data = curl(url, binary=True)
    if not data:
        return None
    try:
        im = Image.open(io.BytesIO(data)).convert("RGB")
        if im.width > width:
            im = im.resize((width, round(im.height * width / im.width)), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=58, optimize=True, progressive=True)
        return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
    except Exception:
        return None


def load_cache():
    raw = curl(CACHE_URL)
    try:
        OLD_CACHE.update(json.loads(raw))
    except Exception:
        pass


def main():
    load_cache()
    with ThreadPoolExecutor(8) as ex:
        sections = list(ex.map(build_section, load_sources()))
    seen = set()
    for i, (key, label, items) in enumerate(sections):
        keep = []
        for x in items:
            k = norm(x["t"])
            if k not in seen:
                seen.add(k)
                keep.append(x)
        sections[i] = (key, label, keep)
    jobs = []
    for key, label, items in sections:
        for i, x in enumerate(items):
            if x["img"]:
                jobs.append((x, 760 if i == 0 else 480))
    with ThreadPoolExecutor(12) as ex:
        res = list(ex.map(lambda j: embed(j[0]["img"], j[1]), jobs))
    for (x, _), r in zip(jobs, res):
        x["img"] = r
    data = {"built": datetime.now(timezone.utc).isoformat(),
            "sections": [{"key": k, "label": l, "items": it} for k, l, it in sections]}
    tpl = open(__file__.replace("build.py", "template.html"), encoding="utf-8").read()
    page = tpl.replace("/*__DATA__*/null", json.dumps(data, ensure_ascii=False).replace("</", "<\\/"))
    if STANDALONE:
        page = HEAD + page + "</body></html>"
    open(OUT, "w", encoding="utf-8").write(page)
    total = sum(len(s["items"]) for s in data["sections"])
    print(f"wrote {OUT}: {total} stories, {len(page)//1024} KB")
    for s_ in data["sections"]:
        print(f"  {s_['label']}: {len(s_['items'])}")
    for r in REPORT:
        print("  note:", r)
    with open(os.path.join(os.path.dirname(os.path.abspath(OUT)), "cache.json"), "w", encoding="utf-8") as f:
        json.dump(NEW_CACHE, f, ensure_ascii=False)
    status = os.path.join(os.path.dirname(os.path.abspath(OUT)), "status.txt")
    with open(status, "w", encoding="utf-8") as f:
        f.write(f"The Daybook, built {data['built']}\n\n")
        for s_ in data["sections"]:
            f.write(f"{s_['label']}: {len(s_['items'])} stories\n")
        f.write("\nProblems:\n" + ("\n".join(REPORT) if REPORT else "none") + "\n")


if __name__ == "__main__":
    main()
