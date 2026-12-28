#!/usr/bin/env python3
"""
Site monitor: watches web pages, WordPress REST endpoints, sitemaps and RSS feeds,
and sends a Discord message when something changes.

    python monitor.py run [--only NAME] [--dry-run]
    python monitor.py test NAME            # show what a watcher currently sees
    python monitor.py list                 # show all watchers and whether they're enabled
    python monitor.py match KEYWORD TEXT   # check how a keyword matches a piece of text

Configuration lives in config.yaml, state in state/*.json (committed back by the workflow).
"""
from __future__ import annotations

import argparse
import difflib
import gzip
import hashlib
import html as htmllib
import json
import os
import re
import signal
import sys
import threading
import time
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, quote, unquote, urlencode, urljoin, urlparse, urlunparse

import feedparser
import requests
import yaml
from bs4 import BeautifulSoup, Comment
from lxml import etree
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("MONITOR_CONFIG", ROOT / "config.yaml"))
STATE_DIR = Path(os.environ.get("MONITOR_STATE_DIR", ROOT / "state"))

DEFAULT_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0 Safari/537.36 site-monitor"
)
MAX_STORED_TEXT = 60_000
COLORS = {"page": 0xF1C40F, "wordpress": 0x3498DB, "rss": 0xE67E22, "sitemap": 0x2ECC71, "pdf": 0x9B59B6, "json": 0x1ABC9C,
          "error": 0xE74C3C, "status": 0x95A5A6}

# Name and picture of the Discord bot. These are the defaults; `bot_name:` / `bot_avatar:` under `defaults:` in
# config.yaml override them (so a new monitor.py can never reset them).
BOT = {"username": "Tall Top Tipster", "avatar_url": "https://i.ibb.co/YTXt6c1x/mg.png"}


def configure_bot(defaults: dict) -> None:
    if defaults.get("bot_name"):
        BOT["username"] = str(defaults["bot_name"])[:80]
    if defaults.get("bot_avatar"):
        BOT["avatar_url"] = str(defaults["bot_avatar"])


def now() -> datetime:
    return datetime.now(timezone.utc)


def log(msg: str) -> None:
    print(f"[{now():%H:%M:%S}] {msg}", flush=True)


# --------------------------------------------------------------------------- helpers

@dataclass
class Note:
    title: str
    body: str = ""
    url: str | None = None
    color: int | None = None
    image: str | None = None  # small thumbnail shown in the message (click to enlarge)
    image_file: tuple[bytes, str] | None = None  # (data, content type): picture uploaded with the message (thumbnails: upload)


def label(w: dict) -> str:
    """Name shown in Discord. `label:` if set, otherwise `name:`."""
    return str(w.get("label") or w["name"])


html_unescape = htmllib.unescape


def clean(s, limit: int = 200) -> str:
    """Strip HTML/whitespace and make text safe to embed in a Discord markdown link."""
    if s is None:
        return ""
    s = htmllib.unescape(re.sub(r"<[^>]+>", "", str(s)))
    s = " ".join(s.split()).replace("[", "(").replace("]", ")")
    return s[:limit]


def cut(s, limit: int = 350) -> str:
    """Like clean(), but when the text has to be shortened it ends on a whole word followed by '…'."""
    s = clean(s, 100000)
    if len(s) <= limit:
        return s
    head = s[:limit]
    if " " in head:
        head = head.rsplit(" ", 1)[0]
    return head.rstrip(" ,;:.-–—") + "…"


def md_link(text: str, url: str | None) -> str:
    if not url:
        return text
    return f"[{text}]({url.replace(' ', '%20').replace(')', '%29')})"


def bullets(prefix: str, items: list[str], limit: int = 15) -> list[str]:
    out = [f"{prefix} {x}" for x in items[:limit]]
    if len(items) > limit:
        out.append(f"… and {len(items) - limit} more")
    return out


def short_ts(ts: str | None) -> str:
    """Compact display of a lastmod/modified value. Handles ISO ('2026-11-12T16:29:00+00:00'),
    '2026-11-12 16:29 +00:00' and free-form values like '16 May 2026 20:14'."""
    if not ts:
        return "–"
    m = re.match(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})(?::\d{2}(?:\.\d+)?)?\s*(Z|[+-]\d{2}:?\d{2})?", ts)
    if m:
        return " ".join(x for x in (m.group(1), m.group(2), m.group(3)) if x)
    return ts[:40]


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def _word_diff(old: str, new: str, width: int) -> list[str] | None:
    """One changed line -> short -/+ line pairs, one pair per changed spot: a few words of context around it and the
    changed words in [brackets]. None when the line was rewritten (little in common): show it in full instead."""
    a, b = old.split(), new.split()
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    if not a or not b or sm.ratio() < 0.5:
        return None
    merged: list[list[int]] = []  # [old start, old end, new start, new end] (in words) of each changed spot
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        if merged and i1 - merged[-1][1] <= 2:  # changes only 1-2 words apart belong together
            merged[-1][1], merged[-1][3] = i2, j2
        else:
            merged.append([i1, i2, j1, j2])
    ctx, seg_max = 4, max(40, width - 70)

    def show(tokens: list[str], i1: int, i2: int) -> str:
        mid = " ".join(tokens[i1:i2])
        if len(mid) > seg_max:
            mid = mid[:seg_max].rstrip() + "…"
        start, end = max(0, i1 - ctx), min(len(tokens), i2 + ctx)
        return ("…" if start > 0 else "") + " ".join(tokens[start:i1] + [f"[{mid}]"] + tokens[i2:end]) + ("…" if end < len(tokens) else "")

    out = []
    for i1, i2, j1, j2 in merged:
        out.append("-" + show(a, i1, i2)[:width])
        out.append("+" + show(b, j1, j2)[:width])
    return out


def diff_lines(old: str, new: str, limit: int = 6, width: int = 160, keep=None) -> list[str]:
    # keep(text), if given, decides from the whole line whether a change is wanted (used for keywords);
    # an edited line is kept when its old or its new version is wanted
    ol, nl = old.splitlines(), new.splitlines()
    d: list[str] = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, ol, nl, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        if tag == "replace" and i2 - i1 == j2 - j1:  # edited lines: point at the words that changed
            for o, n in zip(ol[i1:i2], nl[j1:j2]):
                if keep and not (keep(o) or keep(n)):
                    continue
                d += _word_diff(o, n, width) or [f"-{o}"[:width], f"+{n}"[:width]]
            continue
        d += [f"-{x}"[:width] for x in ol[i1:i2] if not keep or keep(x)]
        d += [f"+{x}"[:width] for x in nl[j1:j2] if not keep or keep(x)]
    shown = [x.replace("```", "'''") for x in d[:limit]]
    if len(d) > limit:
        shown.append(f"… {len(d) - limit} more changed lines")
    return shown


def diff_block(lines: list[str]) -> str:
    return "```diff\n" + "\n".join(lines) + "\n```"


# --------------------------------------------------------------------------- keywords

_TRANSLIT = str.maketrans({"ø": "o", "ł": "l", "đ": "d", "ð": "d", "æ": "ae", "œ": "oe", "ı": "i", "þ": "th"})


def norm(s: str) -> str:
    """Lowercase and strip accents, so 'Eurovīzija', 'EUROVIZIJA' and 'eurovizija' look the same."""
    s = unicodedata.normalize("NFKD", str(s).casefold()).translate(_TRANSLIT)
    return "".join(ch for ch in s if not unicodedata.combining(ch))


class _AllOf:
    """A keyword like 'festival+kenges': every part must match somewhere in the text."""

    def __init__(self, pats: list[re.Pattern]):
        self.pats = pats

    def search(self, hay: str):
        return all(p.search(hay) for p in self.pats)


def _kw_pattern(k: str) -> re.Pattern | None:
    k = k.strip()
    if k.startswith("="):
        body, pat = k[1:].strip(), None
        pat = r"(?<!\w)" + re.escape(body) + r"(?!\w)"
    elif k.startswith("*"):
        body = k[1:].strip()
        pat = re.escape(body)
    else:
        body = k
        pat = r"(?<!\w)" + re.escape(body)
    return re.compile(pat) if body else None


def compile_keywords(w: dict) -> list[re.Pattern] | None:
    """keywords: ['eurovizij', '*songfestival', '=esc', 'festival+kenges']
        plain word   → matches any word that STARTS with it (any ending): eurovizij → Eurovizijos, Eurovizijoje
        *word        → matches anywhere inside a word:  *songfestival → Eurosongfestival
        =word        → matches only that exact whole word: =esc → ESC, but not 'escalator'
        a+b          → ALL parts must appear (any order, anything in between); each part follows the rules above
    A keyword may be several words ("festivali i kenges" = that phrase). Case and accents are ignored."""
    kws = w.get("keywords")
    if not kws:
        return None
    if isinstance(kws, str):
        kws = [kws]
    pats = []
    for k in kws:
        parts = [x for x in norm(k).split("+") if x.strip()]
        compiled = [c for c in (_kw_pattern(x) for x in parts) if c]
        if len(compiled) == 1:
            pats.append(compiled[0])
        elif compiled:
            pats.append(_AllOf(compiled))
    return pats or None


def kw_ok(pats: list[re.Pattern] | None, *texts) -> bool:
    """True if there are no keywords, or any keyword matches any of the texts."""
    if not pats:
        return True
    hay = norm(" ".join(str(t) for t in texts if t)).replace("_", " ")
    return any(p.search(hay) for p in pats)


# --------------------------------------------------------------------------- dedupe + pictures

_TRACKING = re.compile(r"^(utm_|fbclid$|gclid$|mc_|igshid$|ref$|ref_src$|amp$|outputType$)", re.I)


def canon_url(url: str | None) -> str:
    """Same article, same key: ignores http/https, 'www.', tracking parameters, #fragment and a trailing slash."""
    if not url:
        return ""
    try:
        u = urlparse(url.strip())
    except ValueError:
        return ""
    host = u.netloc.lower().removeprefix("www.")
    path = re.sub(r"/amp/?$", "", u.path).rstrip("/")
    q = sorted((k, v) for k, v in parse_qsl(u.query, keep_blank_values=True) if not _TRACKING.match(k))
    return f"{host}{path}" + (("?" + urlencode(q)) if q else "")


def title_key(title: str | None) -> str:
    """Normalised headline, so the same headline from an RSS feed and from a page matches. Short titles
    ('News', 'Eurovision') are too general to compare, so they give no key. Only the first 60 characters
    count, because one source may cut a long headline shorter than another."""
    t = re.sub(r"[^a-z0-9]+", " ", norm(title or "")).strip()
    return t[:60].strip() if len(t) >= 15 else ""


_SECOND_LEVEL = {"co", "com", "org", "net", "gov", "ac", "edu", "or", "ne"}


def site_domain(host: str) -> str:
    """The main domain of a host: 'festivali.rtsh.al' and 'www.rtsh.al' both give 'rtsh.al';
    'news.bbc.co.uk' gives 'bbc.co.uk'."""
    parts = [p for p in host.lower().split(":")[0].split(".") if p]
    if len(parts) <= 2:
        return ".".join(parts)
    if len(parts[-1]) == 2 and parts[-2] in _SECOND_LEVEL:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def site_path_key(url: str | None) -> str:
    """Same article on another sub-domain of the same site (festivali.rtsh.al/<slug> and rtsh.al/<slug>):
    main domain + path, but only for a long, specific article address (last part at least 20 characters).
    Short paths like /news or /eurovision are never treated as the same article."""
    if not url:
        return ""
    try:
        u = urlparse(url.strip())
    except ValueError:
        return ""
    path = re.sub(r"/amp/?$", "", u.path).rstrip("/").lower()
    slug = path.rsplit("/", 1)[-1]
    if len(slug) < 20 or not u.netloc:
        return ""
    return f"{site_domain(u.netloc)}{path}"


def dedupe_keys(url: str | None, title: str | None) -> list[str]:
    keys = []
    if canon_url(url):
        keys.append("u:" + canon_url(url))
    if site_path_key(url):
        keys.append("s:" + site_path_key(url))
    if title_key(title):
        keys.append("t:" + title_key(title))
    return keys


_IMG_EXT = re.compile(r"\.(?:jpe?g|png|webp|gif)(?:$|\?)", re.I)
_BAD_IMG = re.compile(r"pixel|spacer|blank|1x1|/emoji|gravatar|feedburner|doubleclick|\.svg(?:$|\?)|/icons?/|"
                      r"/logo|avatar|badge|/ads?/", re.I)


def _abs_image(src: str | None, base: str | None) -> str | None:
    if not src:
        return None
    src = html_unescape(str(src)).strip()
    if src.startswith("//"):
        src = "https:" + src
    u = urljoin(base or "", src)
    return u if u.startswith(("http://", "https://")) and len(u) < 1500 else None


def rss_image(e, base: str | None) -> str | None:
    """Picture that belongs to a feed item: media tags and image enclosures first, then the first real <img>
    inside the item's own text. None if the feed carries no picture for it."""
    def width(m) -> int:
        try:
            return int(m.get("width") or 0)
        except (TypeError, ValueError):
            return 0

    # media tags: the widest one that declares its size comes first (the original rather than a small thumbnail)
    media = [m for m in e.get("media_content") or []
             if m.get("medium") == "image" or str(m.get("type", "")).startswith("image") or _IMG_EXT.search(m.get("url", ""))]
    media += list(e.get("media_thumbnail") or [])
    media.sort(key=lambda m: -width(m))  # stable: without sizes, media:content stays before media:thumbnail
    cands: list[str | None] = [m.get("url") for m in media]
    for l in list(e.get("links") or []) + list(e.get("enclosures") or []):
        if (l.get("rel") in (None, "enclosure")) and str(l.get("type", "")).startswith("image"):
            cands.append(l.get("href") or l.get("url"))
    im = e.get("image")
    if isinstance(im, dict):
        cands.append(im.get("href") or im.get("url"))
    for c in cands:
        u = _abs_image(c, base)
        if u:
            return u
    html_parts = [c.get("value") for c in (e.get("content") or [])] + [e.get("summary")]
    for part in html_parts:
        if not part or "<img" not in part.lower():
            continue
        for img in BeautifulSoup(part, "lxml").find_all("img"):
            try:
                if min(int(img.get("width") or 99), int(img.get("height") or 99)) <= 3:
                    continue  # tracking pixel
            except ValueError:
                pass
            u = _abs_image(img.get("src") or img.get("data-src"), base)
            if u and not _BAD_IMG.search(u):
                return u
    return None


class Ctx:
    """Shared HTTP session."""

    def __init__(self, defaults: dict):
        self.defaults = defaults
        self.timeout = defaults.get("timeout", 30)
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": defaults.get("user_agent", DEFAULT_UA),
            "Accept-Language": "en,*;q=0.5",
            "Cache-Control": "no-cache",
        })
        # respect_retry_after_header=False: a site that says "come back in 3 hours" must not stall the whole run
        retry = Retry(total=2, backoff_factor=2, status_forcelist=[429, 500, 502, 503, 504],
                      allowed_methods=["GET"], respect_retry_after_header=False)
        self.session.mount("https://", HTTPAdapter(max_retries=retry))
        self.session.mount("http://", HTTPAdapter(max_retries=retry))
        self.dead_hosts: dict[str, str] = {}              # host -> short cause, for sites we could not connect to this run
        self.skipped: dict[str, int] = {}                  # host -> number of checks skipped because of that
        self.fail_alerts: list[tuple[dict, int, str]] = []  # (watcher, failures in a row, short cause), sent as one message
        self.recovered: list[dict] = []                    # watchers that work again after an alert
        self._tr_key = os.environ.get("GOOGLE_TRANSLATE_API_KEY", "").strip()
        self._tr_cache: dict[str, str] | None = None  # "lang|text" -> translation ("" = no translation needed)
        self._tr_new = False
        self._tr_off = False   # set after a quota/key error so we stop asking for the rest of the run
        self._tr_warned = False
        self._tr_count = 0
        self._ann: dict[str, dict[str, float]] | None = None  # dedupe: group -> {key: time first announced}
        self._pending: list[tuple[str, str]] = []              # keys of the watcher being checked, saved once it is delivered
        self._ann_new = False
        self.dedupe_skipped = 0
        self.dedupe_list: list[str] = []  # 'watcher: title (why)' of every skipped duplicate in this run
        self._meta: dict[str, dict] = {}                       # article url -> {image, title, description} (this run)
        self._meta_bad: set[str] = set()                       # hosts whose article pages failed in this run
        self._meta_fetches: dict[str, int] = {}                # watcher -> article pages opened in this run
        self._img_bad: set[str] = set()                        # hosts whose pictures could not be downloaded in this run

    # ---- dedupe: the same article from two sources is announced once ---------------------------------
    def _dedupe_group(self, w: dict) -> str | None:
        v = w.get("dedupe", self.defaults.get("dedupe"))
        return None if not v else ("default" if v is True else str(v))

    def _ann_load(self) -> dict[str, dict[str, float]]:
        if self._ann is None:
            try:
                self._ann = json.loads((STATE_DIR / "_announced.json").read_text("utf-8")).get("groups", {})
            except (OSError, ValueError, AttributeError):
                self._ann = {}
        return self._ann

    def fresh(self, w: dict, url: str | None, title: str | None = None) -> bool:
        """True if this item has not been announced by any watcher of the same `dedupe:` group. Watchers without
        `dedupe:` always get True. Keys are remembered once the watcher's messages were delivered (commit_dedupe)."""
        group = self._dedupe_group(w)
        if not group:
            return True
        keys = dedupe_keys(url, title)
        pat = w.get("dedupe_id", self.defaults.get("dedupe_id"))
        if pat and url:  # the article number inside the address: stays the same when the words in the address change
            try:
                m = re.search(str(pat), url)
            except re.error:
                m = None
            if m:
                keys.append("i:" + (m.group(1) if m.groups() else m.group(0)).lower())
        if not keys:
            return True
        seen = self._ann_load().get(group, {})
        hit = next((k for k in keys if k in seen), None)
        self._pending += [(group, k) for k in keys]  # also remember the other spelling of a duplicate
        if hit:
            why = {"u": "same address", "s": "same address on another sub-domain", "t": "same headline",
                   "i": "same article number"}.get(hit[0], "same item")
            self.dedupe_skipped += 1
            self.dedupe_list.append(f"{w.get('name', '?')}: {clean(title or url, 70)} ({why})")
            log(f"    = not announced again (already sent by another source, {why}): {clean(title or url, 90)}")
        return not hit

    def commit_dedupe(self) -> None:
        if not self._pending:
            return
        ann = self._ann_load()
        t = time.time()
        for group, k in self._pending:
            ann.setdefault(group, {}).setdefault(k, t)
        self._pending = []
        self._ann_new = True

    def save_announced(self) -> None:
        if not self._ann_new or self._ann is None:
            return
        cutoff, out = time.time() - 60 * 86400, {}
        for group, keys in self._ann.items():
            kept = sorted(((k, t) for k, t in keys.items() if t >= cutoff), key=lambda kv: kv[1])[-4000:]
            if kept:
                out[group] = dict(kept)
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        (STATE_DIR / "_announced.json").write_text(
            json.dumps({"v": 1, "groups": out}, ensure_ascii=False, separators=(",", ":")), "utf-8")

    # ---- pictures --------------------------------------------------------------------------------------
    def thumbs_on(self, w: dict) -> bool:
        return bool(w.get("thumbnails", self.defaults.get("thumbnails", False)))

    def thumbs_upload(self, w: dict) -> bool:
        """thumbnails: upload -> the monitor downloads the picture and attaches it to the Discord message."""
        return str(w.get("thumbnails", self.defaults.get("thumbnails", ""))).strip().lower() == "upload"

    def attach_image(self, w: dict, n: Note) -> None:
        """Download the picture of a notification so it can be uploaded with the message. On any problem the
        notification keeps the picture's address (Discord then tries to load it itself)."""
        if not n.image or n.image_file:
            return
        host = urlparse(n.image).netloc.lower()
        if host in self._img_bad:
            return
        limit = int(float(w.get("upload_max_mb", 5)) * 1_000_000)
        try:
            site = urlparse(w["url"])
            headers = {"Accept": "image/avif,image/webp,image/*,*/*;q=0.8", "Referer": f"{site.scheme}://{site.netloc}/"}
            headers.update(w.get("headers", {}))
            if w.get("user_agent"):
                headers["User-Agent"] = w["user_agent"]
            with self.session.get(n.image, headers=headers, timeout=min(20, self.timeout), stream=True) as r:
                r.raise_for_status()
                ctype = r.headers.get("content-type", "").split(";")[0].strip().lower()
                if ctype in ("", "application/octet-stream", "binary/octet-stream"):  # server did not say: go by the extension
                    ext = urlparse(n.image).path.rsplit(".", 1)[-1].lower()
                    ctype = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "gif": "image/gif",
                             "webp": "image/webp"}.get(ext, ctype)
                if ctype not in THUMB_TYPES:
                    raise ValueError(f"not a usable picture ({ctype or 'unknown type'})")
                if int(r.headers.get("content-length") or 0) > limit:
                    raise ValueError(f"picture is larger than {limit // 1_000_000} MB")
                data = b""
                for chunk in r.iter_content(65536):
                    data += chunk
                    if len(data) > limit:
                        raise ValueError(f"picture is larger than {limit // 1_000_000} MB")
            n.image_file = (data, ctype)
        except Exception as e:  # never let a picture break a watcher
            log(f"    (picture not uploaded, its link is used instead: {n.image[:70]}: {short_error(e)[0]})")
            if isinstance(e, requests.RequestException) and not (
                    isinstance(e, requests.HTTPError) and e.response is not None and e.response.status_code in (404, 410)):
                self._img_bad.add(host)  # host blocks or cannot be reached: do not try its other pictures this run

    def page_meta(self, w: dict, url: str) -> dict:
        """{'image', 'title', 'description'} of an article page (og: tags). {} when the page can't be read or after
        too many page loads for this watcher in one run (thumbnails_max, default 5). Never raises."""
        if url in self._meta:
            return self._meta[url]
        host = urlparse(url).netloc.lower()
        n = self._meta_fetches.get(w["name"], 0)
        if host in self._meta_bad or host in self.dead_hosts or n >= int(w.get("thumbnails_max", 5)):
            why = ("limit of %d page loads for this watcher reached (thumbnails_max)" % int(w.get("thumbnails_max", 5))
                   if n >= int(w.get("thumbnails_max", 5)) and host not in self._meta_bad and host not in self.dead_hosts
                   else f"{host} was unreachable earlier in this run")
            log(f"    (no picture lookup for {url[:80]}: {why})")
            return {}
        self._meta_fetches[w["name"]] = n + 1
        meta: dict = {}
        try:
            fw = {"headers": w.get("headers", {}), "user_agent": w.get("user_agent"), "timeout": min(15, self.timeout)}
            soup = BeautifulSoup(self.get(url, fw).content[:600_000], "lxml")

            def tag(*names):
                for nm in names:
                    el = soup.find("meta", attrs={"property": nm}) or soup.find("meta", attrs={"name": nm})
                    if el and el.get("content", "").strip():
                        return el["content"].strip()
                return None

            meta["image"] = _abs_image(tag("og:image:secure_url", "og:image", "twitter:image", "twitter:image:src"), url)
            meta["title"] = clean(tag("og:title", "twitter:title") or (soup.title.get_text() if soup.title else ""), 250)
            meta["description"] = clean(tag("og:description", "description", "twitter:description"), 600)
        except Exception as e:  # a missing picture must never break a watcher
            log(f"    (no picture: {url[:80]}: {short_error(e)[0]})")
            if not (isinstance(e, requests.HTTPError) and e.response is not None and e.response.status_code in (404, 410)):
                self._meta_bad.add(host)  # blocked or down: don't try its other pages in this run
        self._meta[url] = meta
        return meta

    # ---- translation (Google Cloud Translation Basic v2) -------------------------------------------
    def _tr_target(self, w: dict) -> str | None:
        v = w.get("translate", self.defaults.get("translate"))
        if not v:
            return None
        return "en" if v is True else str(v)

    def _tr_load(self) -> dict[str, str]:
        if self._tr_cache is None:
            try:
                self._tr_cache = json.loads((STATE_DIR / "_translations.json").read_text("utf-8"))
            except (OSError, ValueError):
                self._tr_cache = {}
        return self._tr_cache

    def tr(self, w: dict, text: str) -> str | None:
        """Translation of a short text (a headline) into the language set by `translate:`, or None
        (translation off, already in that language, nothing to translate, or the service failed)."""
        target = self._tr_target(w)
        text = " ".join((text or "").split())[:300]
        if not target or not text or not any(ch.isalpha() for ch in text):
            return None
        cache = self._tr_load()
        key = f"{target}|{text}"
        if key in cache:
            return cache[key] or None
        if self._tr_off:
            return None
        if not self._tr_key:
            if not self._tr_warned:
                log("  ! translate is on but GOOGLE_TRANSLATE_API_KEY is not set: sending without translations")
                self._tr_warned = True
            return None
        try:
            r = requests.post("https://translation.googleapis.com/language/translate/v2",
                              headers={"X-goog-api-key": self._tr_key},  # not in the URL, so it can't leak into logs
                              json={"q": text, "target": target, "format": "text"}, timeout=20)
        except requests.RequestException as e:
            log(f"  ! translation request failed ({type(e).__name__}): sending without translations")
            return None
        if r.status_code != 200:
            try:
                msg = r.json().get("error", {}).get("message", "")
            except ValueError:
                msg = ""
            log(f"  ! translation service answered {r.status_code}: {msg[:200]}")
            if r.status_code in (400, 401, 403, 429):  # bad key, API not enabled, quota reached: don't hammer it
                self._tr_off = True
            return None
        try:
            t = r.json()["data"]["translations"][0]
            out, det = html_unescape(t["translatedText"]).strip(), str(t.get("detectedSourceLanguage", ""))
        except (ValueError, KeyError, IndexError):
            return None
        self._tr_count += len(text)
        same = det.split("-")[0].lower() == target.split("-")[0].lower() or norm(out) == norm(text)
        cache[key] = "" if same else out
        self._tr_new = True
        return None if same else out

    def tline(self, w: dict, text: str) -> str:
        """'\n🌐 *translation*' to append under a headline in a list, or '' when there is nothing to add."""
        t = self.tr(w, text)
        return f"\n🌐 *{clean(t, 220).replace('*', '')}*" if t else ""

    def save_translations(self) -> None:
        if not self._tr_new or self._tr_cache is None:
            return
        cache = dict(list(self._tr_cache.items())[-3000:])
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        (STATE_DIR / "_translations.json").write_text(json.dumps(cache, ensure_ascii=False, indent=0), "utf-8")

    def get(self, url: str, w: dict | None = None, params: dict | None = None) -> requests.Response:
        headers = {}
        timeout = self.timeout
        if w:
            headers.update(w.get("headers", {}))
            if w.get("user_agent"):
                headers["User-Agent"] = w["user_agent"]
            timeout = w.get("timeout", timeout)
        r = self.session.get(url, params=params, headers=headers, timeout=timeout)
        r.raise_for_status()
        return r


# --------------------------------------------------------------------------- sitemap

def parse_sitemap(content: bytes) -> tuple[str, dict[str, str | None]]:
    """Return ('urlset' | 'sitemapindex', {loc: lastmod})."""
    if content[:2] == b"\x1f\x8b":  # .xml.gz
        content = gzip.decompress(content)
    parser = etree.XMLParser(resolve_entities=False, no_network=True, recover=True, huge_tree=True)
    root = etree.fromstring(content, parser)
    if root is None:
        raise ValueError("response is not XML")
    kind = etree.QName(root).localname
    if kind not in ("urlset", "sitemapindex"):
        raise ValueError(f"unexpected root <{kind}>: not a sitemap (blocked or redirected to an HTML page?)")
    entries: dict[str, str | None] = {}
    for el in root:
        if not isinstance(el.tag, str):
            continue
        loc = lastmod = None
        for c in el:
            if not isinstance(c.tag, str):
                continue
            name = etree.QName(c).localname
            if name == "loc":
                loc = (c.text or "").strip()
            elif name == "lastmod":
                lastmod = (c.text or "").strip() or None
        if loc:
            entries[loc] = lastmod
    return kind, entries


def page_text(ctx: Ctx, w: dict, url: str) -> str:
    """Fetch one page and return its visible text (used for sitemap snapshots)."""
    pw = {
        "name": w["name"], "url": url, "mode": "text",
        "selector": w.get("snapshot_selector"),
        "exclude_selectors": w.get("snapshot_exclude_selectors", ["header", "footer", "nav", "aside"]),
        "ignore_patterns": w.get("snapshot_ignore_patterns", []),
    }
    text = extract(ctx.get(url, w).content, pw)
    return text[: int(w.get("snapshot_max_text", 5000))]


def check_sitemap(w: dict, prev: dict | None, ctx: Ctx):
    deep = w.get("deep", True)
    inc = [re.compile(p) for p in w.get("include_children", [])]
    exc = [re.compile(p) for p in w.get("exclude_children", [])]
    ign = [re.compile(p) for p in w.get("ignore_urls", [])]
    max_children = w.get("max_children", 80)
    notify_removed = w.get("notify_removed", False)
    kw = compile_keywords(w)
    snap_on = bool(w.get("snapshots")) and deep
    snap_pat = [re.compile(p) for p in w.get("snapshot_urls", [])]
    ignored = lambda u: any(p.search(u) for p in ign)  # noqa: E731
    snappable = lambda u: not ignored(u) and (not snap_pat or any(p.search(u) for p in snap_pat))  # noqa: E731

    old_children = (prev or {}).get("children", {})
    kind, top = parse_sitemap(ctx.get(w["url"], w).content)
    cur: dict[str, dict] = {}
    if kind == "urlset":
        cur[w["url"]] = {"lastmod": None, "urls": top}
    else:
        locs = [(loc, lm) for loc, lm in top.items()
                if (not inc or any(p.search(loc) for p in inc)) and not any(p.search(loc) for p in exc)]
        if len(locs) > max_children:
            log(f"  ! {len(locs)} child sitemaps, only checking the first {max_children} (max_children)")
            locs = locs[:max_children]
        for loc, lm in locs:
            old = old_children.get(loc)
            if not deep:
                cur[loc] = {"lastmod": lm, "urls": {}}
            elif old and lm and old.get("lastmod") == lm:
                cur[loc] = old  # child unchanged: no need to download it again
            else:
                try:
                    _, urls = parse_sitemap(ctx.get(loc, w).content)
                    cur[loc] = {"lastmod": lm, "urls": urls}
                except Exception as e:  # one broken child must not break the whole watcher
                    log(f"  ! child sitemap {loc}: {e}")
                    if old:
                        cur[loc] = old

    # ---- page snapshots (optional): remember the text of pages so a change can be shown as a diff
    snaps: dict[str, str] = dict((prev or {}).get("snaps", {})) if snap_on else {}
    had_snaps = bool(snaps)

    def remember(u: str, text: str) -> None:
        snaps.pop(u, None)
        snaps[u] = text
        keep = int(w.get("snapshot_keep", 100))
        while len(snaps) > keep:
            snaps.pop(next(iter(snaps)))

    def baseline_snaps(skip=()) -> None:
        """Silently snapshot the most recently modified pages, so the next change has a 'before'."""
        rows = sorted(((m or "", u) for c in cur.values() for u, m in c["urls"].items() if snappable(u)),
                      reverse=True)
        for _, u in rows[: int(w.get("snapshot_limit", 30))]:
            if u in skip or u in snaps:
                continue
            try:
                remember(u, page_text(ctx, w, u))
            except Exception as e:
                log(f"  ! snapshot {u}: {e}")
            time.sleep(0.3)

    def state_out() -> dict:
        st = {"children": cur}
        if snap_on:
            st["snaps"] = snaps
        return st

    if prev is None:
        if snap_on:
            baseline_snaps()
        return state_out(), []

    # ---- what changed, per child sitemap
    has_urls = deep or kind == "urlset"
    changes = []
    for loc, c in cur.items():
        old = old_children.get(loc)
        old_urls = old["urls"] if old else {}
        ch = {"loc": loc, "name": loc.rsplit("/", 1)[-1] if loc != w["url"] else "sitemap",
              "new": [], "upd": [], "gone": [], "info": [], "extra_upd": 0, "fresh": old is None and has_urls}
        lastmod_changed = old is None or old.get("lastmod") != c.get("lastmod")
        if has_urls:
            ch["new"] = [u for u in c["urls"] if u not in old_urls and not ignored(u) and kw_ok(kw, u)
                         and ctx.fresh(w, u)]
            ch["upd"] = [(u, old_urls[u], m) for u, m in c["urls"].items()
                         if u in old_urls and m != old_urls[u] and not ignored(u) and kw_ok(kw, u)]
            if notify_removed:
                ch["gone"] = [u for u in old_urls if u not in c["urls"] and not ignored(u) and kw_ok(kw, u)]
            if not (ch["new"] or ch["upd"] or ch["gone"]) and old is not None and not kw \
                    and c["urls"] == old_urls and lastmod_changed:
                ch["info"].append(f"ℹ️ sitemap lastmod changed ({short_ts(old.get('lastmod'))} → "
                                  f"{short_ts(c.get('lastmod'))}) but no URL differences found")
        elif lastmod_changed and not kw:
            ch["info"].append(f"✏️ lastmod {short_ts(old.get('lastmod') if old else None)} → {short_ts(c.get('lastmod'))}"
                              + (" (new sitemap)" if old is None else ""))
            ch["extra_upd"] = 1
        changes.append(ch)

    # ---- pictures (opt-in): a new page that has its own picture gets its own message, with title and picture
    rich: dict[str, dict] = {}
    if ctx.thumbs_on(w):
        for ch in changes:
            for u in list(ch["new"]):
                m = ctx.page_meta(w, u)  # opens the page; at most `thumbnails_max` (default 5) per run
                if m.get("image") and len(rich) < int(w.get("thumbnails_max", 5)):
                    rich[u] = m
                    ch["new"].remove(u)

    # ---- fetch the changed pages and compare with their snapshots
    detail: dict[str, tuple] = {}
    skipped = 0
    if snap_on:
        targets = ([u for ch in changes for u in ch["new"] + [x[0] for x in ch["upd"]] if snappable(u)]
                   + [u for u in rich if snappable(u)])
        budget = int(w.get("snapshot_max_fetch", 15))
        skipped = max(0, len(targets) - budget)
        for u in targets[:budget]:
            try:
                text = page_text(ctx, w, u)
            except Exception as e:
                detail[u] = ("err", str(e)[:80])
                continue
            finally:
                time.sleep(0.3)
            old_text = snaps.get(u)
            remember(u, text)
            if old_text is None:
                detail[u] = ("first", text)
            elif old_text == text:
                detail[u] = ("same", None)
            else:
                detail[u] = ("diff", diff_lines(old_text, text))
        if not had_snaps:  # snapshots were just switched on for an existing watcher
            baseline_snaps(skip=set(detail))

    def annotate(u: str, is_new: bool) -> list[str]:
        d = detail.get(u)
        if not d:
            return []
        kind_, val = d
        if kind_ == "diff":
            return [diff_block(val)]
        if kind_ == "same":
            return ["└ _no visible text change on the page_"]
        if kind_ == "first":
            if is_new:
                ex = re.sub(r"[_*`]", " ", " ".join(val.split()))[:200]
                return [f"└ _{ex}_"] if ex else []
            return ["└ _no earlier snapshot, saved now_"]
        return [f"└ _couldn't open the page ({clean(val, 80)})_"]

    sections = []  # (name, lines, n_new, n_upd, single_url, loc, fresh)
    for ch in changes:
        lines: list[str] = []
        for u in ch["new"][:15]:
            lines.append(f"🆕 {u}")
            lines += annotate(u, True)
        if len(ch["new"]) > 15:
            lines.append(f"… and {len(ch['new']) - 15} more new")
        for u, a, b in ch["upd"][:15]:
            lines.append(f"✏️ {u} ({short_ts(a)} → {short_ts(b)})")
            lines += annotate(u, False)
        if len(ch["upd"]) > 15:
            lines.append(f"… and {len(ch['upd']) - 15} more updated")
        lines += bullets("🗑️", ch["gone"])
        lines += ch["info"]
        if not lines:
            continue
        one = (ch["new"] + [x[0] for x in ch["upd"]]) if len(ch["new"]) + len(ch["upd"]) == 1 else []
        sections.append((ch["name"], lines, len(ch["new"]), len(ch["upd"]) + ch["extra_upd"],
                         one[0] if one else None, ch["loc"], ch["fresh"]))
    if notify_removed:
        for loc in old_children:
            if loc not in cur and loc not in top:  # no longer listed in the index at all
                sections.append((loc.rsplit("/", 1)[-1], ["🗑️ sitemap removed"], 0, 0, None, loc, False))
    def rich_notes() -> list[Note]:
        out = []
        for u, m in rich.items():
            title = m.get("title") or u
            tr = ctx.tr(w, title)
            desc = cut(m.get("description"), 300) or "\n".join(annotate(u, True))
            body = (f"🌐 **{clean(tr, 220).replace('*', '')}**" + ("\n\n" if desc else "") if tr else "") + desc
            out.append(Note(clean(title, 250), body.strip(), u, image=m.get("image")))
        return out

    if not sections:
        return state_out(), rich_notes()

    def summary(n_new: int, n_upd: int) -> str:
        parts = []
        if n_new:
            parts.append(f"{n_new} new")
        if n_upd:
            parts.append(f"{n_upd} updated")
        return ", ".join(parts)

    if snap_on:  # one message per child sitemap, so page diffs get room
        notes = []
        for name, lines, n_new, n_upd, one, loc, _fresh in sections:
            s = summary(n_new, n_upd)
            notes.append(Note(f"{name} · {s}" if s else name, "\n".join(lines), one or loc))
        if skipped:
            notes[-1].body += f"\n… page diffs skipped for {skipped} more page(s) (snapshot_max_fetch)"
        return state_out(), notes + rich_notes()

    total_new = sum(s[2] for s in sections)
    total_upd = sum(s[3] for s in sections)
    singles = [s[4] for s in sections if s[4]]
    link = singles[0] if (total_new + total_upd == 1 and singles) else w["url"]
    body = "\n\n".join(f"**{name}**" + (" _(new sitemap)_" if fresh else "") + "\n" + "\n".join(lines)
                       for name, lines, _n, _u, _o, _l, fresh in sections)
    return state_out(), [Note(summary(total_new, total_upd) or "Sitemap changed", body, link)] + rich_notes()


# --------------------------------------------------------------------------- WordPress REST

WP_FIELDS = "id,date,modified,modified_gmt,link,slug,title,status,source_url,mime_type"
THUMB_TYPES = ("image/jpeg", "image/png", "image/gif", "image/webp")


def wp_thumb(media: dict) -> str | None:
    """Address of a small version of a WordPress media item (medium size if it exists), or None if it isn't a
    picture Discord can show."""
    if (media.get("mime_type") or "") not in THUMB_TYPES:
        return None
    details = media.get("media_details") or {}
    sizes = details.get("sizes") or {}
    original = media.get("source_url") or (sizes.get("full") or {}).get("source_url")
    filesize = details.get("filesize")
    # the largest version: the original file, unless it is huge (Discord stops showing pictures above ~10 MB)
    if original and not (isinstance(filesize, int) and filesize > 8_000_000):
        return original
    for name in ("large", "medium_large", "medium"):
        u = (sizes.get(name) or {}).get("source_url")
        if u:
            return u
    return original or None


def wp_text(it: dict, fields: list[str]) -> str:
    parts = []
    for f in fields:
        v = it.get(f)
        if isinstance(v, dict):
            v = v.get("rendered")
        if v:
            soup = BeautifulSoup(str(v), "lxml")
            for t in soup(["script", "style"]):
                t.decompose()
            parts.append(block_text(soup.body or soup))
    return "\n".join(parts)


def check_wp(w: dict, prev: dict | None, ctx: Ctx):
    base, _, qs = w["url"].partition("?")
    only_text = bool(w.get("only_text_changes"))  # modified items are only announced when their text really changed
    report_mod = w.get("report_modified", True) not in (False, "false", "no", 0)
    diff_on = bool(w.get("diff")) or only_text
    dfields = list(w.get("diff_fields", ["content"]))
    thumbs_on = ctx.thumbs_on(w)
    fields = (w.get("fields", WP_FIELDS) + ("," + ",".join(dfields) if diff_on else "")
              + (",media_details,featured_media" if thumbs_on else ""))
    params = {"per_page": 100, "orderby": "modified", "order": "desc", "_fields": fields}
    params.update(dict(parse_qsl(qs)))
    params.update(w.get("params", {}))
    per_page = int(params["per_page"])
    max_text = int(w.get("snapshot_max_text", 6000))
    keep_text = int(w.get("snapshot_keep", 50))
    kw = compile_keywords(w)
    ign = [re.compile(p) for p in w.get("ignore_patterns", [])]
    cur: dict[str, dict] = {}
    media_ids: set[str] = set()    # ids of media items (they have a file), only for this run
    thumbs: dict[str, str] = {}    # id -> small picture (media items), kept only for this run
    featured: dict[str, int] = {}  # id -> featured image id (posts and pages), kept only for this run
    total = None
    for page in range(1, int(w.get("pages", 1)) + 1):
        p = dict(params, page=page)
        if w.get("cache_bust"):
            p["_cb"] = str(int(time.time()))
        r = ctx.get(base, w, params=p)
        try:
            data = r.json()
        except ValueError:
            raise ValueError(f"response is not JSON (content-type {r.headers.get('content-type')}); "
                             "REST API disabled or blocked?") from None
        if isinstance(data, dict):
            if "code" in data and "id" not in data:
                raise ValueError(f"WordPress error {data.get('code')}: {data.get('message')}")
            data = [data]
        total = r.headers.get("X-WP-Total", total)
        for it in data:
            if not isinstance(it, dict) or "id" not in it:
                continue
            t = it.get("title")
            t = t.get("rendered") if isinstance(t, dict) else t
            media_file = it.get("source_url") if it.get("mime_type") else None  # media item: the file itself
            if media_file:
                media_ids.add(str(it["id"]))
            # a media item's own 'link' is an attachment page that many sites switch off (404): link the file instead,
            # and when the item has no title show the file name instead of its numeric slug
            cur[str(it["id"])] = {
                "modified": it.get("modified_gmt") or it.get("modified"),
                "link": media_file or it.get("link") or it.get("source_url"),
                "title": clean(t, 100) or (clean(unquote(urlparse(media_file).path.rsplit("/", 1)[-1]), 100) if media_file else "")
                         or it.get("slug") or "",
            }
            if thumbs_on:
                tu = wp_thumb(it)
                if tu:
                    thumbs[str(it["id"])] = tu
                elif isinstance(it.get("featured_media"), int) and it["featured_media"] > 0:
                    featured[str(it["id"])] = it["featured_media"]
            if diff_on:
                txt = "\n".join(l for l in wp_text(it, dfields).splitlines() if not any(x.search(l) for x in ign))
                cur[str(it["id"])]["text"] = txt[:max_text]
        if len(data) < per_page:
            break

    seen = dict((prev or {}).get("items", {}))
    merged = {**seen, **cur}
    max_tracked = w.get("max_tracked", 3000)
    if len(merged) > max_tracked:
        merged = dict(sorted(merged.items(), key=lambda kv: kv[1].get("modified") or "", reverse=True)[:max_tracked])
    if diff_on:  # keep text only for the most recently modified items, so the state file stays small
        order = sorted(merged, key=lambda i: merged[i].get("modified") or "", reverse=True)
        for i in order[keep_text:]:
            merged[i].pop("text", None)
    state = {"items": merged, "total": total}
    if prev is None:
        return state, []

    # media items are compared by their file address only: a picture often has the same title as the post it belongs to,
    # and must not make that post look like a duplicate
    new = [(i, v) for i, v in cur.items() if i not in seen and kw_ok(kw, v["title"], v["link"], v.get("text"))
           and ctx.fresh(w, v["link"], None if i in media_ids else v["title"])]
    mod = [(i, v, seen[i]) for i, v in cur.items()
           if report_mod and i in seen and v["modified"] != seen[i].get("modified")
           and kw_ok(kw, v["title"], v["link"], v.get("text"))]
    if only_text:  # saved again, but the text is the same as before: not worth a message (the new date is still stored)
        mod = [(i, v, old) for i, v, old in mod if old.get("text") is None or old["text"] != v.get("text")]
    # opt-in pictures: every new item that has a picture gets its own block (title, picture), at most thumbnails_max
    # per run; the others (no picture, or over the maximum) stay in the list message below
    rich_notes: list[Note] = []
    if thumbs_on and new:
        cap = int(w.get("thumbnails_max", 5))              # posts/pages: one extra request per picture
        media_cap = int(w.get("thumbnails_max", 25))       # media: the pictures are already in the list, no extra request
        rest, lookups = [], 0
        for i, v in new:
            image = None
            if len(rich_notes) < (media_cap if i in thumbs else cap):
                if i in thumbs:
                    image = thumbs[i]
                elif i in featured and lookups < cap:  # a post or page: look up its featured image (one small request)
                    lookups += 1
                    try:
                        m = ctx.get(base.rsplit("/", 1)[0] + f"/media/{featured[i]}", w,
                                    params={"_fields": "mime_type,source_url,media_details"}).json()
                        image = wp_thumb(m) if isinstance(m, dict) else None
                    except (requests.RequestException, ValueError):
                        image = None
            if not image:
                rest.append((i, v))
                continue
            tr = ctx.tr(w, v["title"])
            ex = re.sub(r"[_*`]", " ", " ".join(v["text"].split()))[:200] if diff_on and v.get("text") else ""
            body = (f"🌐 **{clean(tr, 220).replace('*', '')}**" + ("\n\n" if ex else "") if tr else "") + (f"_{ex}_" if ex else "")
            rich_notes.append(Note(clean(v["title"], 250) or f"#{i}", body.strip(), v["link"], image=image))
        new = rest
    limit = 10 if diff_on else 15
    lines: list[str] = []
    for i, v in new[:limit]:
        lines.append(f"🆕 {md_link(v['title'] or '#' + i, v['link'])} · #{i}" + ctx.tline(w, v["title"]))
        if diff_on and v.get("text"):
            ex = re.sub(r"[_*`]", " ", " ".join(v["text"].split()))[:200]
            lines.append(f"└ _{ex}_")
    if len(new) > limit:
        lines.append(f"… and {len(new) - limit} more new")
    for i, v, old in mod[:limit]:
        lines.append(f"✏️ {md_link(v['title'] or '#' + i, v['link'])} · #{i} "
                     f"({short_ts(old.get('modified'))} → {short_ts(v['modified'])})")
        if diff_on:
            if old.get("text") is None:
                lines.append("└ _no earlier snapshot of the text_")
            elif old["text"] == v.get("text"):
                lines.append("└ _no visible text change_")
            else:
                lines.append(diff_block(diff_lines(old["text"], v.get("text", ""), 5, 140)))
    if len(mod) > limit:
        lines.append(f"… and {len(mod) - limit} more modified")
    prev_total = prev.get("total")
    if total and prev_total and total != prev_total and not kw and (new or mod or not rich_notes):
        lines.append(f"🔢 total items: {prev_total} → {total}")  # not on its own next to the pictures that explain it
    if not lines:
        return state, rich_notes
    parts = []
    if new:
        parts.append(f"{len(new)} new")
    if mod:
        parts.append(f"{len(mod)} modified")
    if not parts:
        parts.append("item count changed")
    link = (new[0][1]["link"] if len(new) == 1 and not mod else mod[0][1]["link"] if len(mod) == 1 and not new else w["url"])
    return state, [Note(", ".join(parts), "\n".join(lines), link)] + rich_notes


# --------------------------------------------------------------------------- RSS / Atom

def rss_text(e) -> str:
    parts = [e.get("title"), e.get("summary")]
    parts += [c.get("value") for c in (e.get("content") or [])]
    parts += [t.get("term") for t in (e.get("tags") or [])]
    return " ".join(clean(p, 20000) for p in parts if p)


def _with_param(url: str, key: str, value) -> str:
    u = urlparse(url)
    q = [(k, v) for k, v in parse_qsl(u.query, keep_blank_values=True) if k != key] + [(key, str(value))]
    return urlunparse(u._replace(query=urlencode(q)))


def check_rss(w: dict, prev: dict | None, ctx: Ctx):
    feed = feedparser.parse(ctx.get(w["url"], w).content)
    if not feed.entries:
        if feed.get("bozo"):
            raise ValueError(f"cannot parse feed: {feed.get('bozo_exception')}")
        return (prev or {"seen": []}), []
    all_entries = list(feed.entries)
    # pages: N reads ?paged=2..N as well (WordPress feeds with one item per page). Page 1 must work; if a later
    # page fails or is empty, we stop and use what we have.
    for n in range(2, int(w.get("pages", 1)) + 1):
        try:
            more = feedparser.parse(ctx.get(_with_param(w["url"], w.get("page_param", "paged"), n), w).content).entries
        except requests.RequestException:
            break
        if not more:
            break
        all_entries += more
    kw = compile_keywords(w)
    ids, entries = [], {}
    for e in all_entries:
        eid = e.get("id") or e.get("link") or e.get("title")
        if eid and eid not in entries:
            ids.append(eid)
            entries[eid] = e
    seen = (prev or {}).get("seen", [])
    seen_set, id_set = set(seen), set(ids)
    new_ids = [i for i in ids if i not in seen_set]
    state = {"seen": (ids + [s for s in seen if s not in id_set])[:1000]}  # every item counts as seen, matching or not
    if prev is None or not new_ids:
        return state, []
    new_ids = [i for i in new_ids if kw_ok(kw, rss_text(entries[i]))]
    new_ids = [i for i in new_ids if ctx.fresh(w, entries[i].get("link"), clean(entries[i].get("title"), 250))]
    if not new_ids:
        return state, []
    max_n = w.get("max_per_run", 10)
    notes = []
    pics = ctx.thumbs_on(w)
    for eid in reversed(new_ids[:max_n]):  # oldest first
        e = entries[eid]
        body = cut(e.get("summary"), 350)
        tr = ctx.tr(w, clean(e.get("title"), 250))
        if tr:  # bold translation, then an empty line, then the original summary
            body = f"🌐 **{clean(tr, 220).replace('*', '')}**" + ("\n\n" + body if body else "")
        if e.get("published"):
            body += f"\n_{e['published']}_"
        image = None
        if pics:  # the item's own picture from the feed; if the feed has none, the article page's og:image
            image = rss_image(e, e.get("link") or w["url"])
            src = "feed" if image else ""
            meta = None
            if not image and e.get("link"):
                meta = ctx.page_meta(w, e["link"])
                image = meta.get("image")
                src = "article page (og:image)" if image else ""
            if image:
                log(f"    picture from {src}: {image[:110]}")
            else:
                log("    picture: none - the feed has none and " + (
                    "the article has no og:image" if meta else ("the article page was not read (see the line above)"
                                                                 if e.get("link") else "the item has no link")))
        notes.append(Note(clean(e.get("title"), 250) or "(untitled)", body.strip(), e.get("link"), image=image))
    if len(new_ids) > max_n:
        notes.append(Note(f"… and {len(new_ids) - max_n} more new items", "", w["url"]))
    return state, notes


# --------------------------------------------------------------------------- generic page / element

def _kill(tags) -> None:
    for t in tags:
        if not getattr(t, "decomposed", False):
            t.decompose()


_BLOCKS = ["p", "div", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "td", "th", "table",
           "blockquote", "br", "section", "article", "header", "footer", "main", "aside", "nav", "figure",
           "figcaption", "dt", "dd", "pre", "form"]


_BLOCKS_ROWS = [b for b in _BLOCKS if b not in ("td", "th")]


def block_text(node, rows: bool = False) -> str:
    """Visible text with one line per block (paragraph, list item, heading…). Inline tags like <b> or <a>
    stay inside their line, and line breaks in the HTML source don't split sentences.
    rows=True keeps each table row on ONE line, cells separated by ' | ' (so '11:00 | Name' stays together)."""
    if rows:
        for tr in node.find_all("tr"):
            cells = tr.find_all(["td", "th"], recursive=False)
            for c in cells[:-1]:
                c.insert_after(" | ")
    for t in node.find_all(_BLOCKS_ROWS if rows else _BLOCKS):
        t.insert_before("\u2029")
        t.insert_after("\u2029")
    raw = node.get_text("").replace("\n", " ").replace("\u2029", "\n")
    return "\n".join(l for l in (" ".join(x.split()) for x in raw.splitlines()) if l)


def extract(content: bytes, w: dict):
    """Return text (mode text/html) or {href: text} (mode links) for the selected part of the page."""
    soup = BeautifulSoup(content, "lxml")
    _kill(soup(["script", "style", "noscript", "template", "svg"]))
    for c in soup.find_all(string=lambda s: isinstance(s, Comment)):
        c.extract()
    for sel in w.get("exclude_selectors", []):
        _kill(soup.select(sel))
    sel = w.get("selector")
    nodes = soup.select(sel) if sel else [soup.body or soup]
    if not nodes:
        raise ValueError(f"selector {sel!r} matched nothing. Content loaded by JavaScript? "
                         f"Try: python monitor.py test {w['name']!r}")
    ign = [re.compile(p) for p in w.get("ignore_patterns", [])]
    mode = w.get("mode", "text")
    if mode == "links":
        links: dict[str, str] = {}
        for n in nodes:
            anchors = ([n] if n.name == "a" and n.has_attr("href") else []) + n.find_all("a", href=True)
            for a in anchors:
                href = a["href"].strip()
                if href.startswith(("#", "javascript:", "mailto:", "tel:")):
                    continue
                href = urljoin(w["url"], href)
                text = " ".join(a.get_text(" ", strip=True).split())[:120]
                if any(p.search(f"{href} {text}") for p in ign):
                    continue
                if not links.get(href):
                    links[href] = text
        return links
    if mode == "html":
        raw = "\n".join(n.prettify() for n in nodes)
    else:
        raw = "\n".join(block_text(n, bool(w.get("table_rows"))) for n in nodes)
    lines = [" ".join(l.split()) for l in raw.splitlines()]
    return "\n".join(l for l in lines if l and not any(p.search(l) for p in ign))


def _item_info(content: bytes, base: str) -> tuple[str, str, str]:
    """(title, link, text) of a small fetched item: the first link in it (or the first line) is the title."""
    soup = BeautifulSoup(content, "lxml")
    _kill(soup(["script", "style", "noscript", "template", "svg"]))
    text = block_text(soup.body or soup)
    a = soup.find("a", href=True)
    link = urljoin(base, a["href"].strip()) if a else base
    title = " ".join(a.get_text(" ", strip=True).split()) if a else ""
    return clean(title or next(iter(text.splitlines()), ""), 120), link, text


def _unjson(v: str) -> str:
    """Decode text taken from JSON inside a script: \\u0119 -> ę and \\/ -> /."""
    if "\\" not in v:
        return v.strip()
    try:
        return json.loads(f'"{v}"').strip()
    except ValueError:
        return v.replace("\\/", "/").strip()


def check_matches(w: dict, prev: dict | None, ctx: Ctx):
    """mode: matches. Finds items in the page's RAW source (scripts and HTML comments included) with a regex
    and reports new ones. The pattern may use the groups (?P<id>...), (?P<title>...) and (?P<url>...); without
    names, group 1 is the ID. The ID defaults to the url, then to the title. With item_url, new IDs are opened
    to get a title/link and to apply `keywords`."""
    pat = w.get("pattern")
    if not pat:
        raise ValueError("mode: matches needs a `pattern:` (a regex; group 1, or named groups id/title/url)")
    rx = re.compile(pat)
    names = set(rx.groupindex)
    html = ctx.get(w["url"], w).text
    items: dict[str, tuple[str, str]] = {}  # id -> (title, url)
    for m in rx.finditer(html):
        g = (lambda n: _unjson(m.group(n) or "") if n in names else "")
        title, url = g("title"), g("url")
        if url:
            url = urljoin(w["url"], url)
        iid = g("id") or url or title or _unjson(m.group(1) if rx.groups else m.group(0))
        if iid and iid not in items:
            items[iid] = (title, url)
    if not items:
        raise ValueError(f"pattern {pat!r} matched nothing in the page source "
                         f"(is it loaded by JavaScript? Try: python monitor.py test {w['name']!r})")
    seen = dict((prev or {}).get("ids", {}))
    if prev is None:  # first run: everything that exists now is the baseline, silently
        return {"ids": {i: t for i, (t, _) in items.items()}}, []
    tmpl, kw = w.get("item_url"), compile_keywords(w)
    fetch = bool(tmpl) and w.get("fetch_items", True)
    budget, found = int(w.get("max_fetch", 15)), []
    for i, (title, url) in items.items():
        if i in seen:
            continue
        link, text = url or (tmpl.replace("{id}", i) if tmpl else w["url"]), ""
        if fetch and not title:
            if budget <= 0:
                continue  # picked up on the next run
            budget -= 1
            try:
                title, link2, text = _item_info(ctx.get(link, w).content, link)
                link = url or link2
            except requests.HTTPError as e:
                if e.response is not None and e.response.status_code in (404, 410):
                    seen[i] = ""  # item doesn't exist: stop retrying
                continue  # any other error: try again next run
            except requests.RequestException:
                continue
        seen[i] = title
        if kw_ok(kw, text, title, i) and ctx.fresh(w, link if link != w["url"] else None, title):
            found.append(md_link(clean(title) or i, link) + (ctx.tline(w, title) if len(found) < 20 else ""))
    if len(seen) > 3000:
        seen = dict(list(seen.items())[-3000:])
    state = {"ids": seen}
    if not found:
        return state, []
    return state, [Note(f"{len(found)} new item(s)", "\n".join(bullets("🆕", found, 20)), w["url"])]


_NUM = re.compile(r"\d+")


def _strip_text(text: str | None, pats: list[re.Pattern]) -> str:
    for p in pats:
        text = p.sub("", text or "")
    return " ".join((text or "").split())


def _title_change(old: str, new: str, url: str) -> str:
    """'old → [new](url)'. Long titles that start the same are cut around the first difference,
    so the message shows what actually changed instead of two identical beginnings."""
    o, n = clean(old, 2000), clean(new, 2000)
    k = 0
    while k < min(len(o), len(n)) and o[k] == n[k]:
        k += 1
    if k > 60:  # the first 100 characters would look identical
        start = max(0, k - 30)
        o, n = "…" + o[start:start + 90], "…" + n[start:start + 90]
    else:
        o, n = o[:100], n[:100]
    return f"{o} → {md_link(n, url)}"


def check_page(w: dict, prev: dict | None, ctx: Ctx):
    if w.get("mode") == "matches":
        return check_matches(w, prev, ctx)
    cur = extract(ctx.get(w["url"], w).content, w)
    kw = compile_keywords(w)
    if w.get("mode") == "links":
        strip = [re.compile(p, re.I) for p in w.get("strip_patterns", [])]
        if strip:  # cut things like "28 minutes ago" out of the link text, before anything is compared or shown
            cur = {u: _strip_text(t, strip) for u, t in cur.items()}
        seen = dict((prev or {}).get("links", {}))
        new = {u: t for u, t in cur.items() if u not in seen}
        merged = {**seen, **new}
        # opt-in: same URL, different link text (e.g. a live blog that gets a new title)
        changed: dict[str, tuple[str, str]] = {}
        if w.get("notify_title_changes"):
            for u, t in cur.items():
                old = _strip_text(seen.get(u), strip) if strip else seen.get(u)
                if u in seen and old and t and old != t:  # ignore links that had/have no text
                    # "28 minutes ago" -> "38 minutes ago" is not a new title: skip changes that are only numbers
                    # (title_numbers: true brings them back, e.g. for a score in a headline)
                    if not w.get("title_numbers") and _NUM.sub("#", old) == _NUM.sub("#", t):
                        continue
                    changed[u] = (old, t)
                    merged[u] = t
        if len(merged) > 3000:
            merged = dict(list(merged.items())[-3000:])
        state = {"links": merged}  # every link counts as seen, matching the keywords or not
        new = {u: t for u, t in new.items() if kw_ok(kw, t, u)}
        changed = {u: ot for u, ot in changed.items() if kw_ok(kw, ot[0], ot[1], u)}
        if prev is None:
            return state, []
        new = {u: t for u, t in new.items() if ctx.fresh(w, u, t)}  # not announced yet by another source
        # opt-in pictures: a new link whose page has a picture gets its own message (title, picture, description)
        rich_notes: list[Note] = []
        if ctx.thumbs_on(w):
            for u, t in list(new.items()):
                if len(rich_notes) >= int(w.get("thumbnails_max", 5)):
                    break
                m = ctx.page_meta(w, u)  # opens the page; at most `thumbnails_max` (default 5) per run
                if not m.get("image"):
                    continue
                title = t or m.get("title") or u
                tr = ctx.tr(w, title)
                desc = cut(m.get("description"), 300)
                body = (f"🌐 **{clean(tr, 220).replace('*', '')}**" + ("\n\n" if desc else "") if tr else "") + desc
                rich_notes.append(Note(clean(title, 250), body.strip(), u, image=m["image"]))
                del new[u]
        if not (new or changed):
            return state, rich_notes
        lines = bullets("🆕", [md_link(t or u, u) + (ctx.tline(w, t) if i < 20 else "")
                               for i, (u, t) in enumerate(new.items())], 20)
        lines += bullets("✏️", [_title_change(o, n, u) + (ctx.tline(w, n) if i < 10 else "")
                                for i, (u, (o, n)) in enumerate(changed.items())], 10)
        parts = ([f"{len(new)} new link(s)"] if new else []) + ([f"{len(changed)} title change(s)"] if changed else [])
        return state, [Note(", ".join(parts), "\n".join(lines), w["url"])] + rich_notes

    digest = hashlib.sha256(cur.encode()).hexdigest()
    state = {"hash": digest, "text": cur[:MAX_STORED_TEXT]}
    if prev is None or prev.get("hash") == digest:
        return state, []
    # only report changed lines that contain a keyword (if keywords are set)
    shown = diff_lines(prev.get("text", ""), cur, 25, 200, keep=(lambda t: kw_ok(kw, t)) if kw else None)
    if kw and not shown:
        return state, []
    body = diff_block(shown) if shown else "Content changed."
    return state, [Note("Page changed", body, w["url"])]


# --------------------------------------------------------------------------- PDF

def pdf_text(content: bytes, w: dict) -> tuple[str, int]:
    """Readable text of a PDF as one sentence per line, so re-wrapped paragraphs don't look like changes.
    Returns (text, number_of_pages). Text is '' for scanned PDFs or if the file can't be read."""
    try:
        from pypdf import PdfReader
    except ImportError:
        raise RuntimeError("the 'pypdf' package is not installed: add a line 'pypdf' to requirements.txt") from None
    import io
    import logging
    from collections import Counter
    logging.getLogger("pypdf").setLevel(logging.ERROR)
    try:
        reader = PdfReader(io.BytesIO(content))
        if reader.is_encrypted:
            reader.decrypt("")
        n_pages = len(reader.pages)
        parts = []
        for page in list(reader.pages)[: int(w.get("max_pages", 300))]:
            try:
                parts.append(page.extract_text() or "")
            except Exception:
                parts.append("")
    except Exception as e:
        log(f"  ! could not read the PDF text ({e}); only file changes can be reported")
        return "", 0

    page_lines = [[l.strip() for l in p.splitlines() if l.strip()] for p in parts]
    key = lambda l: re.sub(r"\d+", "#", l)  # noqa: E731
    if len(page_lines) >= 3:  # drop headers/footers/page numbers: short lines at the very top or bottom of a
        # page that repeat (ignoring digits) on at least half of the pages
        edge = lambda lines: lines[:2] + lines[-2:]  # noqa: E731
        counts = Counter(k for lines in page_lines for k in {key(l) for l in edge(lines)})
        cut = max(2, len(page_lines) * 0.5)
        page_lines = [[l for i, l in enumerate(lines)
                       if not ((i < 2 or i >= len(lines) - 2) and len(l) < 80 and counts[key(l)] >= cut)]
                      for lines in page_lines]
    raw = "\n".join("\n".join(lines) for lines in page_lines)
    raw = re.sub(r"(?<=[a-z])-\n(?=[a-z])", "", raw)  # words hyphenated at the end of a line
    raw = " ".join(raw.split())

    ign = [re.compile(p) for p in w.get("ignore_patterns", [])]
    out, carry = [], ""
    for piece in re.split(r"(?<=[.!?;:])\s+", raw):
        piece = (carry + " " + piece).strip()
        carry = ""
        if not piece:
            continue
        if re.fullmatch(r"[\(\[]?\w{1,4}(?:\.\d+)*[.\)\]:;]?", piece):  # a bare clause number like "2.1." or "(a)"
            carry = piece
            continue
        if not any(p.search(piece) for p in ign):
            out.append(piece)
    if carry and not any(p.search(carry) for p in ign):
        out.append(carry)
    return "\n".join(out), n_pages


def size_str(n: int | None) -> str:
    n = n or 0
    return f"{n / 1048576:.1f} MB" if n >= 1048576 else f"{n / 1024:.0f} KB"


def check_pdf(w: dict, prev: dict | None, ctx: Ctx):
    r = ctx.get(w["url"], w)
    content = r.content
    if len(content) > int(w.get("max_size_mb", 25)) * 1048576:
        raise ValueError(f"file is {size_str(len(content))}, over max_size_mb")
    if b"%PDF-" not in content[:1024]:
        raise ValueError(f"not a PDF (content-type {r.headers.get('content-type')}); "
                         "blocked, or redirected to a web page?")
    text, n_pages = pdf_text(content, w)
    keep = text[: int(w.get("snapshot_max_text", 60000))]
    state = {"hash": hashlib.sha256(content).hexdigest(), "text_hash": hashlib.sha256(text.encode()).hexdigest(),
             "text": keep, "pages": n_pages, "size": len(content)}
    if prev is None:
        if not text:
            log("  ! no readable text in this PDF (a scanned image?): only file changes can be reported")
        return state, []
    if prev.get("hash") == state["hash"]:
        return state, []

    facts = f"Size {size_str(prev.get('size'))} → {size_str(len(content))}"
    if prev.get("pages") != n_pages:
        facts += f" · pages {prev.get('pages')} → {n_pages}"
    old_text = prev.get("text", "")
    if not text and not old_text:
        return state, [Note("PDF file changed", "This PDF has no readable text (a scanned image?), so only the file "
                            f"change can be reported. {facts}", w["url"])]
    if prev.get("text_hash") == state["text_hash"]:
        if w.get("text_only") or w.get("keywords"):  # a re-exported file with the same text: not interesting
            return state, []
        return state, [Note("PDF file changed (text identical)",
                            f"The file was replaced, but its readable text is the same. {facts}", w["url"])]

    kw = compile_keywords(w)
    shown = diff_lines(old_text, keep, 25, 200, keep=(lambda t: kw_ok(kw, t)) if kw else None)  # keywords: only those lines
    if not shown:
        if kw:
            return state, []
        return state, [Note("PDF changed", "The text changed beyond the part that is stored for comparison "
                            f"(snapshot_max_text). {facts}", w["url"])]
    return state, [Note("PDF changed", f"{diff_block(shown)}\n{facts}", w["url"])]


# --------------------------------------------------------------------------- pages/files that come and go

def excerpt(data: dict | None, limit: int = 300) -> str:
    t = (data or {}).get("text") or ""
    return re.sub(r"[_*`]", " ", " ".join(t.split()))[:limit]


def missing_aware(fn):
    """`allow_missing: true` makes a 404/410 answer a normal state ('not online'), not an error.
    You get a message when the page or file appears, and (unless `notify_removed: false`) when it disappears.
    The last version we saw is kept, so when it returns you can see whether it changed in the meantime."""

    def run(w: dict, prev: dict | None, ctx: Ctx):
        if not w.get("allow_missing"):
            return fn(w, prev, ctx)
        was_missing = bool(prev and prev.get("missing"))
        last = {k: v for k, v in (prev or {}).items() if k != "missing"} or None
        try:
            data, notes = fn(w, last, ctx)
        except requests.HTTPError as e:
            code = e.response.status_code if e.response is not None else None
            if code not in (404, 410):
                raise
            notes = []
            if last and not was_missing and w.get("notify_removed", True):
                notes.append(Note(f"🔴 No longer online ({code})",
                                  f"It used to be available, but now answers '{code}'. "
                                  "The last version we saw is kept for comparison.", w["url"]))
            elif prev is None:
                log(f"  ! {w['name']}: answers {code}, treated as 'not online yet' (allow_missing)")
            return {**(last or {}), "missing": True}, notes
        if was_missing:
            body = ""
            if "size" in data:
                body = f"{size_str(data.get('size'))}, {data.get('pages')} page(s)"
            elif "links" in data:
                body = f"{len(data['links'])} links on the page"
            if last:
                body += ("\nSame content as the last version we saw." if not notes else
                         "\nIt changed while it was offline, see the next message.")
            ex = excerpt(data)
            if ex:
                body += f"\n_{ex}_"
            notes.insert(0, Note("🟢 Online again" if last else "🟢 Now online", body.strip(), w["url"]))
        return data, notes

    return run


# --------------------------------------------------------------------------- JSON (any API that returns JSON)

def _json_nodes(root, path: str) -> list[tuple[dict, list[dict]]]:
    """Items at a path like 'layout.widgets[*].items[*]' as (item, [outer objects it sits in]). `[*]` = every element."""
    cur: list[tuple[object, list]] = [(root, [])]
    for tok in re.findall(r"\[\*\]|[^.\[\]]+", path):
        nxt: list[tuple[object, list]] = []
        for node, chain in cur:
            if tok == "[*]":
                if isinstance(node, list):
                    nxt += [(x, chain) for x in node]
            elif isinstance(node, dict) and tok in node:
                nxt.append((node[tok], chain + [node]))
            elif isinstance(node, list) and tok.isdigit() and int(tok) < len(node):
                nxt.append((node[int(tok)], chain))
        cur = nxt
    return [(n, c) for n, c in cur if isinstance(n, dict)]


def _json_get(item: dict, chain: list[dict], name: str):
    """Field of an item: 'name', 'resume_from.title', or '^title' = field of the object around it ('^^' = one further out)."""
    up = len(name) - len(name.lstrip("^"))
    obj = item if up == 0 else (chain[-up] if len(chain) >= up else {})
    for part in name.lstrip("^").split("."):
        obj = obj.get(part) if isinstance(obj, dict) else None
        if obj is None:
            return None
    return obj


def _json_first(item: dict, chain: list[dict], names) -> str:
    for n in ([names] if isinstance(names, str) else names):
        v = _json_get(item, chain, n)
        if v not in (None, "", [], {}):
            return str(v) if not isinstance(v, (dict, list)) else json.dumps(v, ensure_ascii=False)
    return ""


def _json_image_url(w: dict, pic: str) -> str:
    """The full address of a picture found in JSON: `image_replace` swaps placeholders (e.g. $recipe -> 640xn),
    `image_base` is put in front of a path (a base ending in // such as https:// is simply put in front)."""
    for old, new in (w.get("image_replace") or {}).items():
        pic = pic.replace(str(old), str(new))
    base = w.get("image_base", "")
    if not base:
        return pic
    return base + pic if base.endswith("//") else urljoin(base, pic)


def check_json(w: dict, prev: dict | None, ctx: Ctx):
    path = w.get("items")
    if not path:
        raise ValueError("type json needs `items:`, the path to the list, for example layout.widgets[*].items[*]")
    r = ctx.get(w["url"], w, params=w.get("params"))
    try:
        doc = r.json()
    except ValueError:
        raise ValueError(f"response is not JSON (content-type {r.headers.get('content-type')})") from None
    nodes = _json_nodes(doc, path)
    if not nodes:
        hint = f" The API says: {clean(json.dumps({k: doc[k] for k in ('error', 'error_code', 'message') if k in doc}), 120)}" \
            if isinstance(doc, dict) and any(k in doc for k in ("error", "error_code", "message")) else ""
        raise ValueError(f"nothing found at items: {path}.{hint} (changed API, or headers/token rejected?)")
    id_f = w.get("id", ["id", "uuid", "slug", "link", "url"])
    title_f = w.get("title", ["name", "title", "headline", "link"])
    watch = [w["watch"]] if isinstance(w.get("watch"), str) else list(w.get("watch", []))
    summary_f = w.get("summary", "description")
    kw = compile_keywords(w)

    def fill(tpl: str, item: dict, chain: list[dict]) -> str:
        """The template with its {fields} filled in, or '' when one of them has no value for this item."""
        vals = [_json_first(item, chain, m.strip()) for m in re.findall(r"\{([^{}]+)\}", tpl)]
        if not all(vals):
            return ""
        return re.sub(r"\{([^{}]+)\}", lambda m: _json_first(item, chain, m.group(1).strip()), tpl)

    image_f = w.get("image")
    images: dict[str, str] = {}  # id -> picture address, only for this run

    cur: dict[str, dict] = {}
    for item, chain in nodes:
        ident = _json_first(item, chain, id_f)
        if not ident:
            continue
        title = clean(_json_first(item, chain, title_f), 150) or ident
        own = (fill(w["link"], item, chain) if w.get("link") else "") or _json_first(item, chain, ["link", "url"])
        link = own or w.get("link_fallback") or w["url"]  # no address of its own: the page a person should open
        group = clean(_json_first(item, chain, w["group"]), 80) if w.get("group") else ""
        pic = _json_first(item, chain, image_f) if image_f else ""
        if pic:
            images[ident] = _json_image_url(w, pic)
        cur[ident] = {"title": title, "link": link, "own": bool(own), "group": group,
                      "summary": clean(_json_first(item, chain, summary_f), 160) if summary_f else "",
                      "watch": {f: clean(_json_first(item, chain, f), 120) for f in watch}}
    if prev is not None and "items" not in prev:  # state of an earlier watcher type under this name: start fresh
        prev = None
    seen = dict((prev or {}).get("items", {}))
    state = {"items": dict(list({**seen, **cur}.items())[-int(w.get("max_tracked", 3000)):])}
    if prev is None:
        return state, []

    def head(v: dict) -> str:
        if re.match(r"https?://\S+$", v["title"]):  # an item without a name: its address, clickable as it is
            return v["title"] + (f" · _{v['group'].replace('_', ' ')}_" if v["group"] else "")
        return md_link(v["title"], v["link"]) + (f" · _{v['group'].replace('_', ' ')}_" if v["group"] else "")

    new = [(i, v) for i, v in cur.items() if i not in seen and kw_ok(kw, v["title"], v["link"], v["summary"])
           and ctx.fresh(w, v["link"] if v.get("own") else None, v["title"])]
    changed = []
    for i, v in cur.items():
        old = seen.get(i)
        if old and kw_ok(kw, v["title"], v["link"]):
            for f in watch:
                a, b = (old.get("watch") or {}).get(f, ""), v["watch"].get(f, "")
                if a != b:
                    changed.append((i, v, f, a, b))
    gone = [(i, v) for i, v in seen.items() if i not in cur] if w.get("report_removed") else []
    rich_notes: list[Note] = []
    if image_f and ctx.thumbs_on(w) and new:  # no extra request needed: the pictures are in the data
        cap = int(w.get("thumbnails_max", 25))
        rest = []
        for i, v in new:
            if i in images and len(rich_notes) < cap:
                tr = ctx.tr(w, v["title"])
                body = "\n".join(x for x in (f"_{v['group'].replace('_', ' ')}_" if v["group"] else "",
                                             v["summary"], f"🌐 **{clean(tr, 220).replace('*', '')}**" if tr else "") if x)
                rich_notes.append(Note(v["title"], body, v["link"], image=images[i]))
            else:
                rest.append((i, v))
        new = rest
    lines: list[str] = []
    for i, v in new[:15]:
        lines.append(f"🆕 {head(v)}" + (f"\n└ _{v['summary']}_" if v["summary"] else "") + ctx.tline(w, v["title"]))
    if len(new) > 15:
        lines.append(f"… and {len(new) - 15} more new")
    for i, v, f, a, b in changed[:10]:
        lines.append(f"✏️ {head(v)}\n└ {f}: {a or '–'} → {b or '–'}")
    if len(changed) > 10:
        lines.append(f"… and {len(changed) - 10} more changed")
    for i, v in gone[:10]:
        lines.append(f"🗑️ gone: {head(v)}")
    if not lines:
        return state, rich_notes
    parts = [f"{len(n)} {label}" for n, label in ((new, "new"), (changed, "changed"), (gone, "gone")) if n]
    link = new[0][1]["link"] if len(new) == 1 and not changed and not gone else w["url"]
    return state, [Note(", ".join(parts), "\n".join(lines), link)] + rich_notes


CHECKERS = {"sitemap": check_sitemap, "wordpress": check_wp, "rss": check_rss, "json": check_json,
            "page": missing_aware(check_page), "pdf": missing_aware(check_pdf)}


# --------------------------------------------------------------------------- Discord

def fit(body: str, limit: int = 3900) -> str:
    if len(body) <= limit:
        return body
    body = body[:limit].rsplit("\n", 1)[0] + "\n…"
    if body.count("```") % 2:
        body += "\n```"
    return body


def encode_url(u: str) -> str:
    """Discord refuses a whole message when a link in it contains a space or a non-ASCII character. Browsers fix such
    addresses silently ('Bogdan Nigai' -> 'Bogdan%20Nigai'); we do the same. Existing %xx escapes stay as they are."""
    return quote(u, safe="%/:?#[]@!$&'()*+,;=~-._")


UNDELIVERED: list[tuple[str, str, str, str]] = []  # (source, title, link, reason) of messages Discord kept refusing


_IMG_EXT_OF = {"image/jpeg": "jpg", "image/png": "png", "image/gif": "gif", "image/webp": "webp"}
MAX_UPLOAD_PER_MESSAGE = 8_000_000  # bytes of pictures attached to one Discord message


def send_discord(webhook: str, source: str, wtype: str, notes: list[Note]) -> None:
    items = []  # (embed, size, (filename, data, content type) or None, picture address)
    n_files = 0
    for n in notes:
        e = {
            "author": {"name": source[:256]},
            "title": n.title[:256],
            "description": fit(n.body),
            "color": n.color or COLORS.get(wtype, 0x95A5A6),
            "timestamp": now().isoformat(),
        }
        if n.url:
            e["url"] = encode_url(n.url)
        f = None
        if n.image_file:  # the picture travels with the message, Discord does not have to fetch it
            n_files += 1
            data, ctype = n.image_file
            f = (f"picture{n_files}.{_IMG_EXT_OF.get(ctype, 'jpg')}", data, ctype)
            e["thumbnail"] = {"url": f"attachment://{f[0]}"}
        elif n.image:
            e["thumbnail"] = {"url": encode_url(n.image)}
        items.append((e, len(e["title"]) + len(e["description"]) + len(e["author"]["name"]), f, n.image))
    # Discord allows max 10 embeds and ~6000 characters in total per message
    batches, cur, size, fbytes = [], [], 0, 0
    for it in items:
        fb = len(it[2][1]) if it[2] else 0
        if cur and (len(cur) >= 10 or size + it[1] > 5500 or fbytes + fb > MAX_UPLOAD_PER_MESSAGE):
            batches.append(cur)
            cur, size, fbytes = [], 0, 0
        cur.append(it)
        size += it[1]
        fbytes += fb
    if cur:
        batches.append(cur)

    def post(batch: list, with_files: bool) -> requests.Response:
        embeds = []
        for e, _, f, url in batch:
            e = dict(e)
            if f and not with_files:  # fall back to the picture's own address
                e.pop("thumbnail", None)
                if url:
                    e["thumbnail"] = {"url": encode_url(url)}
            embeds.append(e)
        payload = {"embeds": embeds, "username": BOT["username"], "avatar_url": BOT["avatar_url"],
                   "allowed_mentions": {"parse": []}}
        files = [it[2] for it in batch if it[2]] if with_files else []
        if files:
            return requests.post(webhook, data={"payload_json": json.dumps(payload)},
                                 files={f"files[{i}]": f for i, f in enumerate(files)}, timeout=60)
        return requests.post(webhook, json=payload, timeout=20)

    def send_batch(batch: list, allow_split: bool = True) -> None:
        refusal = ""
        with_files = any(it[2] for it in batch)
        for _ in range(4):
            r = post(batch, with_files)
            if r.status_code == 429:
                wait = float(r.json().get("retry_after", 2)) + 0.5
                log(f"    Discord rate limit: waiting {wait:.1f}s before sending again")
                time.sleep(wait)
                continue
            if with_files and r.status_code in (400, 413):  # refused with the pictures attached: send without them
                log(f"    (Discord refused the attached pictures: HTTP {r.status_code}; sent with picture links instead)")
                with_files = False
                continue
            if r.status_code >= 400:  # say why Discord refused the message (it names the field that is wrong)
                log(f"    Discord answered HTTP {r.status_code}: {clean(r.text, 600)}")
                refusal = f"Discord answered HTTP {r.status_code}: {r.text}"
            if r.status_code == 400 and allow_split:
                # show what was sent, then make sure one bad message cannot block the others (or itself) forever
                for k, (e, _sz, _f, url) in enumerate(batch):
                    log(f"    message {k}: title={e['title'][:70]!r} link={e.get('url')} "
                        f"picture={(e.get('thumbnail') or {}).get('url', '-')} text={len(e['description'])} characters")
                if len(batch) > 1:
                    log("    sending the messages one by one")
                    for it in batch:
                        send_batch([it])
                    return
                e, sz, f, url = batch[0]
                if "thumbnail" in e or f:
                    log("    trying again without the picture")
                    e = {k: v for k, v in e.items() if k != "thumbnail"}
                    try:
                        send_batch([(e, sz, None, None)], allow_split=False)
                    except requests.HTTPError as err:
                        log(f"    ✗ this message could not be delivered, skipped: {short_error(err)[0]}")
                        UNDELIVERED.append((source, e["title"], e.get("url", ""), clean(refusal, 200)))
                    return
                log("    ✗ this message could not be delivered, skipped")
                UNDELIVERED.append((source, e["title"], e.get("url", ""), clean(refusal, 200)))
                return
            r.raise_for_status()
            return
        raise RuntimeError("Discord rate limit: gave up")

    for batch in batches:
        send_batch(batch)
        time.sleep(0.4)


def deliver(w: dict, notes: list[Note], dry_run: bool) -> None:
    if not notes:
        return
    if dry_run:
        for n in notes:
            print(f"\n--- would notify: [{label(w)}] {n.title}\n{n.url or ''}\n{n.body}\n"
                  + (f"[thumbnail: {n.image}]\n" if n.image else ""))
        return
    webhook = os.environ.get("DISCORD_WEBHOOK_URL")
    if not webhook:
        raise RuntimeError("DISCORD_WEBHOOK_URL is not set")
    t0 = time.time()
    send_discord(webhook, label(w), w["type"], notes)
    log(f"    sent to Discord ({len(notes)} message(s), {time.time() - t0:.1f}s)")


# --------------------------------------------------------------------------- state + runner

def state_path(name: str) -> Path:
    return STATE_DIR / f"{slug(name)}.json"


def load_state(name: str) -> dict | None:
    p = state_path(name)
    if p.exists():
        try:
            return json.loads(p.read_text("utf-8"))
        except ValueError:
            log(f"  ! corrupt state for {name}, starting over")
    return None


def save_state(name: str, st: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    state_path(name).write_text(json.dumps(st, ensure_ascii=False, separators=(",", ":")), "utf-8")


class WatcherTimeout(BaseException):
    """A watcher took longer than its time limit. BaseException on purpose: the many 'except Exception' blocks
    around single requests must not swallow it."""

    def __init__(self, seconds: int):
        super().__init__(f"took longer than {seconds} s")
        self.seconds = seconds


@contextmanager
def time_limit(seconds: int):
    """Stops whatever is running inside the block after `seconds` (also a request that is waiting or receiving very
    slowly) by raising WatcherTimeout. Needs Linux/macOS; elsewhere, or with 0, there is no limit."""
    if not seconds or seconds <= 0 or not hasattr(signal, "setitimer") or threading.current_thread() is not threading.main_thread():
        yield
        return

    def on_alarm(signum, frame):
        raise WatcherTimeout(int(seconds))

    old = signal.signal(signal.SIGALRM, on_alarm)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


class HostDown(Exception):
    """Raised instead of a request when the same site already failed to connect in this run."""


def host_of(w: dict) -> str:
    return urlparse(w["url"]).netloc.lower()


def short_error(e: Exception, timeout=30) -> tuple[str, bool]:
    """(short readable cause, True if no connection to the site could be made at all: DNS, refused, SSL, connect timeout)."""
    if isinstance(e, WatcherTimeout):  # the site is so slow that the whole check was stopped: skip its other checks too
        return f"⏱️ Stopped after {e.seconds} s (the site answers extremely slowly or keeps us waiting)", True
    s = str(e)
    low = s.lower()
    if isinstance(e, requests.HTTPError) and e.response is not None:
        code = e.response.status_code
        what = {401: "login required", 403: "access denied (the site may block this server)", 404: "page not found",
                410: "page removed", 429: "too many requests (rate limited)"}.get(code, "server error" if code >= 500 else "error")
        return f"🚫 HTTP {code}: {what}", False
    m = re.search(r"too many (\d{3}) error", low)
    if isinstance(e, requests.exceptions.RetryError) or m:
        return f"🛠️ Server error (HTTP {m.group(1) if m else '5xx'})", False
    if isinstance(e, requests.exceptions.ConnectTimeout) or "connecttimeout" in low:
        return f"⏱️ Could not connect (no answer within {timeout} s)", True
    if isinstance(e, requests.Timeout) or "timed out" in low or "timeouterror" in low:
        return f"⏱️ Timed out (no answer within {timeout} s)", False
    if any(x in low for x in ("name or service not known", "nameresolution", "getaddrinfo", "name resolution")):
        return "🌐 Site not found (DNS error)", True
    if re.search(r"\bssl|certificate", low):
        return "🔒 SSL / certificate problem", True
    if "connection refused" in low:
        return "🔌 Connection refused", True
    if isinstance(e, HostDown):
        return s, True
    if isinstance(e, requests.ConnectionError) or "connection" in low:
        return "🔌 Connection failed or dropped", False
    return (clean(s, 220) if isinstance(e, ValueError) else f"{type(e).__name__}: {clean(s, 200)}"), False


def run_watcher(w: dict, ctx: Ctx, dry_run: bool) -> None:
    name = w["name"]
    st = load_state(name) or {}
    prev = st.get("data")
    fails = st.get("fails", 0)
    threshold = w.get("fail_alert_after", ctx.defaults.get("fail_alert_after", 3))
    host = host_of(w)
    if host in ctx.dead_hosts:
        # No connection to this site could be made a moment ago: don't wait for it again. This is neutral: it is
        # not counted as a failure of this watcher, and its state is left alone.
        log(f"  - {name}: skipped, {host} could not be reached in this run ({ctx.dead_hosts[host]})")
        ctx.skipped[host] = ctx.skipped.get(host, 0) + 1
        return
    ctx._pending = []
    limit = int(w.get("watcher_timeout", ctx.defaults.get("watcher_timeout", 120)))
    try:
        with time_limit(limit):
            data, notes = CHECKERS[w["type"]](w, prev, ctx)
    except (Exception, WatcherTimeout) as e:
        ctx._pending = []
        if isinstance(e, WatcherTimeout):
            ctx.session.close()  # drop connections that were interrupted half-way
        fails += 1
        short, unreachable = short_error(e, ctx.timeout)
        log(f"  ✗ {name}: {short} (failure #{fails})  [{clean(str(e), 300)}]")
        if unreachable:
            ctx.dead_hosts[host] = short
        if dry_run:
            return
        if fails == threshold:
            ctx.fail_alerts.append((w, fails, short))
        save_state(name, {**st, "fails": fails})
        return

    if prev is None:
        log(f"  • {name}: baseline recorded")
    elif notes:
        log(f"  ✓ {name}: {len(notes)} notification(s)")
    else:
        log(f"  · {name}: no changes")
    try:
        if notes and not dry_run and ctx.thumbs_upload(w):
            try:
                with time_limit(60):  # all pictures of this watcher together
                    for n in notes:
                        ctx.attach_image(w, n)
            except WatcherTimeout:
                ctx.session.close()
                log("    (picture download took too long; pictures that are not ready are sent as links)")
        deliver(w, notes, dry_run)
    except Exception as e:
        ctx._pending = []
        log(f"  ✗ {name}: notification failed ({e}); will retry next run")
        return  # state not saved, so the change is reported again next time
    ctx.commit_dedupe()  # delivered (or nothing to deliver): these items now count as announced for other sources
    if not dry_run:
        save_state(name, {"v": 1, "fails": 0, "checked": now().isoformat(timespec="seconds"), "data": data})
        if fails >= threshold:  # an alert was sent earlier: tell that it works again
            ctx.recovered.append(w)


def flush_alerts(ctx: Ctx) -> None:
    """Send all failure alerts and 'working again' messages of this run, grouped per site and cause."""
    notes: list[Note] = []
    groups: dict[tuple[str, str], list[tuple[dict, int]]] = {}
    for w, fails, short in ctx.fail_alerts:
        groups.setdefault((host_of(w), short), []).append((w, fails))
    for (host, short), items in groups.items():
        runs = max(f for _, f in items)
        extra = (f"\n{ctx.skipped[host]} other check(s) on this site were skipped" if ctx.skipped.get(host) else "")
        if len(items) == 1:
            w = items[0][0]
            notes.append(Note(f"⚠️ {label(w)}: check failing", f"{short}\nFailed {runs}× in a row{extra}", w["url"], COLORS["error"]))
        else:
            lines = [f"• {label(w)}" for w, _ in items[:15]] + ([f"… and {len(items) - 15} more"] if len(items) > 15 else [])
            notes.append(Note(f"⚠️ {host}: {len(items)} checks failing",
                              f"{short}\nFailed {runs}× in a row\n" + "\n".join(lines) + extra, items[0][0]["url"], COLORS["error"]))
    ok: dict[str, list[dict]] = {}
    for w in ctx.recovered:
        ok.setdefault(host_of(w), []).append(w)
    for host, ws in ok.items():
        if len(ws) == 1:
            notes.append(Note(f"✅ {label(ws[0])}: working again", "", ws[0]["url"], 0x2ECC71))
        else:
            notes.append(Note(f"✅ {host}: {len(ws)} checks working again",
                              "\n".join(f"• {label(w)}" for w in ws[:15]), ws[0]["url"], 0x2ECC71))
    ctx.fail_alerts.clear()
    ctx.recovered.clear()
    if UNDELIVERED:  # messages that were skipped: they will not be sent again, so say so
        lines = [f"• **{clean(src, 60)}**: {clean(title, 120)}\n  `{clean(link, 200)}`\n  {why}" for src, title, link, why in UNDELIVERED[:8]]
        if len(UNDELIVERED) > 8:
            lines.append(f"… and {len(UNDELIVERED) - 8} more")
        notes.append(Note(f"⚠️ {len(UNDELIVERED)} message(s) could not be delivered",
                          "Discord refused these messages, so they were skipped and will not be sent again:\n" + "\n".join(lines),
                          None, COLORS["error"]))
        UNDELIVERED.clear()
    if not notes:
        return
    webhook = os.environ.get("DISCORD_WEBHOOK_URL")
    try:
        if not webhook:
            raise RuntimeError("DISCORD_WEBHOOK_URL is not set")
        send_discord(webhook, "Monitor status", "error", notes)
    except Exception as e:
        log(f"  ✗ could not send status messages: {e}")


def load_config() -> tuple[dict, list[dict]]:
    cfg = yaml.safe_load(CONFIG_PATH.read_text("utf-8")) or {}
    watchers = cfg.get("watchers") or []
    seen = set()
    for w in watchers:
        for key in ("name", "type", "url"):
            if not w.get(key):
                sys.exit(f"config error: every watcher needs '{key}' (problem near {w})")
        if w["type"] not in CHECKERS:
            sys.exit(f"config error: unknown type {w['type']!r} for {w['name']} (use {', '.join(CHECKERS)})")
        if slug(w["name"]) in seen:
            sys.exit(f"config error: duplicate watcher name {w['name']!r}")
        seen.add(slug(w["name"]))
        for key in _LIST_KEYS:  # a single value instead of a list is fine: treat it as a list of one
            if isinstance(w.get(key), str):
                w[key] = [w[key]]
    return cfg.get("defaults", {}), watchers


_LIST_KEYS = ("exclude_selectors", "ignore_patterns", "ignore_urls", "include_children", "exclude_children",
              "snapshot_urls", "diff_fields", "keywords", "strip_patterns")


def announce_watchers(watchers: list[dict], defaults: dict, dry_run: bool) -> None:
    """One-off Discord messages when a watcher is added, paused, switched back on or removed in config.yaml, so
    everyone in the channel knows it was a deliberate change. The first time this runs it only records the
    current list, without messages."""
    path = STATE_DIR / "_watchers.json"
    now_set = {w["name"]: {"label": label(w), "url": w["url"], "type": w["type"], "mode": w.get("mode", ""),
                           "enabled": bool(w.get("enabled", True))} for w in watchers}
    try:
        old = json.loads(path.read_text("utf-8")).get("watchers")
        if not isinstance(old, dict):
            old = None
    except (OSError, ValueError, AttributeError):
        old = None

    def save() -> None:
        if not dry_run:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"v": 1, "watchers": now_set}, ensure_ascii=False, indent=0), "utf-8")

    if old is None:
        save()
        return
    added = [i for n, i in now_set.items() if i["enabled"] and n not in old]
    resumed = [i for n, i in now_set.items() if i["enabled"] and n in old and not old[n].get("enabled", True)]
    paused = [i for n, i in now_set.items() if not i["enabled"] and n in old and old[n].get("enabled", True)]
    removed = [o for n, o in old.items() if n not in now_set and o.get("enabled", True)]
    # a watcher that only got another name (same address, type and mode) is neither new nor removed
    ident = lambda i: (i["url"], i["type"], i.get("mode", ""))  # noqa: E731
    gone = {ident(o) for o in removed}
    renamed = {ident(i) for i in added} & gone
    added = [i for i in added if ident(i) not in renamed]
    removed = [o for o in removed if ident(o) not in renamed]
    if old == now_set:
        return
    if not (added or resumed or paused or removed) or defaults.get("announce_changes", True) is False:
        save()
        return

    def note(items: list[dict], icon: str, one: str, many: str, what: str, color: int) -> Note | None:
        if not items:
            return None
        if len(items) == 1:
            i = items[0]
            return Note(f"{icon} {one}: {i['label']}", f"{i['url']}\n{what}", i["url"], color)
        extra = "\nMany sources changed at once. If you did not expect this, check the history of config.yaml on GitHub." \
            if len(items) >= 5 and icon in ("⏸️", "🗑️") else ""
        lines = [f"• {md_link(i['label'], i['url'])}" for i in items[:20]]
        if len(items) > 20:
            lines.append(f"… and {len(items) - 20} more")
        return Note(f"{icon} {many.format(n=len(items))}", "\n".join(lines) + f"\n{what}{extra}", None, color)

    notes = [n for n in (
        note(added, "🆕", "Now tracking", "Now tracking {n} new sources", "A new source was added to config.yaml.", 0x2ECC71),
        note(resumed, "▶️", "Tracking switched back on", "Tracking switched back on for {n} sources",
             "Switched back on in config.yaml.", 0x2ECC71),
        note(paused, "⏸️", "Tracking paused", "Tracking paused for {n} sources",
             "Switched off in config.yaml (`enabled: false`). This was a deliberate change, not an error.", 0x95A5A6),
        note(removed, "🗑️", "Tracking stopped", "Tracking stopped for {n} sources",
             "Removed from config.yaml. This was a deliberate change, not an error.", 0x95A5A6),
    ) if n]
    if dry_run:
        for n in notes:
            print(f"\n--- would announce: {n.title}\n{n.body}\n")
        return
    webhook = os.environ.get("DISCORD_WEBHOOK_URL")
    try:
        if not webhook:
            raise RuntimeError("DISCORD_WEBHOOK_URL is not set")
        send_discord(webhook, "Monitor status", "status", notes)
    except Exception as e:
        log(f"  ✗ could not announce the changed watcher list ({e}); will retry next run")
        return  # list not saved, so it is announced again next run
    log(f"announced: {len(added)} added, {len(resumed)} switched on, {len(paused)} paused, {len(removed)} removed")
    save()


def cmd_run(args) -> None:
    defaults, watchers = load_config()
    configure_bot(defaults)
    ctx = Ctx(defaults)
    if not args.only:
        announce_watchers(watchers, defaults, args.dry_run)
    todo = [w for w in watchers if w.get("enabled", True)]
    if args.only:
        todo = [w for w in watchers if w["name"] == args.only]
        if not todo:
            sys.exit(f"no watcher named {args.only!r}")
    log(f"{len(todo)} watcher(s) to check" if args.only else
        f"{len(todo)} active watcher(s), {len(watchers) - len(todo)} disabled")
    for w in todo:
        log(f"→ {w['name']} ({w['type']})")
        try:
            run_watcher(w, ctx, args.dry_run)
        except Exception as e:  # last line of defence: never let one watcher stop the others
            log(f"  ✗ {w['name']}: unexpected error: {e!r}")
    flush_alerts(ctx)
    if not args.dry_run:
        ctx.save_translations()
        ctx.save_announced()
    if ctx.dedupe_skipped:
        log(f"{ctx.dedupe_skipped} duplicate item(s) not announced again:")
        for line in ctx.dedupe_list[:15]:
            log(f"  - {line}")
    if ctx._tr_count:
        log(f"translated {ctx._tr_count} characters this run")
    if not args.dry_run and not args.only:
        y, wk, _ = now().isocalendar()
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        (STATE_DIR / "heartbeat.txt").write_text(f"{y}-W{wk:02d}\n")  # one commit/week keeps the schedule alive


def cmd_list(_args) -> None:
    _, watchers = load_config()
    for w in watchers:
        flag = "on " if w.get("enabled", True) else "OFF"
        extra = "  [keywords]" if w.get("keywords") else ""
        print(f"[{flag}] {w['name']:<32} {w['type']:<10} {w['url']}{extra}")


def cmd_match(args) -> None:
    pats = compile_keywords({"keywords": [args.keyword]})
    ok = kw_ok(pats, args.text)
    print(f"keyword {args.keyword!r}  vs  {args.text!r}  →  {'MATCH' if ok else 'no match'}")


def cmd_test(args) -> None:
    defaults, watchers = load_config()
    w = next((x for x in watchers if x["name"] == args.name), None)
    if not w:
        sys.exit(f"no watcher named {args.name!r}. Try: python monitor.py list")
    ctx = Ctx(defaults)
    data, _ = CHECKERS[w["type"]](w, None, ctx)
    if data.get("missing"):
        print(f"\n'{w['name']}' currently answers 404/410. With allow_missing it counts as 'not online yet': "
              "you'll get a message when it appears.")
        return
    kw = compile_keywords(w)
    print(f"\n=== What '{w['name']}' currently sees ===")
    if kw:
        print(f"(keywords: {w['keywords']}; ✓ = would be reported when new)")
    print()
    if w["type"] == "sitemap":
        for loc, c in data["children"].items():
            print(f"{loc}\n    lastmod: {c['lastmod']}   urls: {len(c['urls'])}")
            for u, lm in list(c["urls"].items())[:3]:
                print(f"      {'✓ ' if kw_ok(kw, u) else '  '}{u}  ({lm})")
        if w.get("snapshots"):
            print(f"\nsnapshots: {len(data.get('snaps', {}))} page(s) saved as the 'before' version")
    elif w["type"] == "wordpress":
        print(f"X-WP-Total header: {data.get('total')}   items returned: {len(data['items'])}\n")
        for i, v in list(data["items"].items())[:10]:
            has = f"  [text: {len(v['text'])} chars]" if "text" in v else ""
            print(f"{'✓ ' if kw_ok(kw, v['title'], v['link'], v.get('text')) else '  '}#{i}  "
                  f"{short_ts(v['modified'])}  {v['title']}  {v['link']}{has}")
    elif w["type"] == "json":
        print(f"{len(data['items'])} item(s) found at {w['items']}:\n")
        for i, v in list(data["items"].items())[:40]:
            print(f"{'✓ ' if kw_ok(kw, v['title'], v['link'], v['summary']) else '  '}{v['title']}"
                  + (f"   [{v['group']}]" if v["group"] else "") + f"\n      id: {i}   {v['link']}")
        if w.get("image"):
            print("\nPictures (the address each item's picture would have):")
            for item, chain in _json_nodes(ctx.get(w["url"], w, params=w.get("params")).json(), w["items"])[:12]:
                pic = _json_first(item, chain, w["image"])
                print("   ", _json_image_url(w, pic) if pic else "(no picture)")
    elif w["type"] == "rss":
        feed = feedparser.parse(ctx.get(w["url"], w).content)
        print(f"{len(feed.entries)} entries in the feed:")
        for e in feed.entries[:25]:
            print(f"  {'✓' if kw_ok(kw, rss_text(e)) else '·'} {clean(e.get('title'), 90)}")
    elif w["type"] == "pdf":
        text = data.get("text", "")
        print(f"{data.get('pages')} page(s), {size_str(data.get('size'))}, "
              f"{len(text)} characters of readable text, {len(text.splitlines())} sentences/lines\n")
        if not text:
            print("No readable text found: this looks like a scanned image. Only file changes can be reported.")
        else:
            print(text[:1500] + ("\n…" if len(text) > 1500 else ""))
    elif w.get("mode") == "matches":
        ids = data["ids"]
        print(f"{len(ids)} item(s) found by the pattern" + (" (opening the first 10 without a title):" if w.get("item_url") else ":"))
        opened = 0
        for i, title in list(ids.items())[:40]:
            text = ""
            if not title and w.get("item_url") and opened < 10:
                opened += 1
                try:
                    title, _, text = _item_info(ctx.get(w["item_url"].replace("{id}", i), w).content, w["url"])
                except requests.RequestException as e:
                    title = f"(could not open: {e})"
            print(f"  {'✓' if kw_ok(kw, text, title, i) else '·'} {title or '(no title)'}   [{i[:90]}]")
    elif w.get("mode") == "links":
        print(f"{len(data['links'])} links:")
        for u, t in list(data["links"].items())[:40]:
            print(f"  {'✓' if kw_ok(kw, t, u) else '·'} {t[:60]:<60} {u}")
    else:
        text = data.get("text", "")
        print(text[:3000] or "(empty)")
        print(f"\n[{len(text)} characters]")


def cmd_translate(args) -> None:
    """python monitor.py translate "some text": checks that the translation setup works."""
    defaults, _ = load_config()
    ctx = Ctx(defaults)
    ctx._tr_cache = {}  # don't read or write the real cache
    w = {"translate": args.to}
    out = ctx.tr(w, args.text)
    if out:
        print(f"{args.text}\n  → {out}")
    elif ctx._tr_key and not ctx._tr_off:
        print("(no translation needed: the text already seems to be in that language)")
    else:
        sys.exit("Translation did not work: see the message above.")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd")
    r = sub.add_parser("run", help="check all enabled watchers")
    r.add_argument("--only", metavar="NAME")
    r.add_argument("--dry-run", action="store_true", help="print notifications, send nothing, save nothing")
    t = sub.add_parser("test", help="show what a watcher currently sees")
    t.add_argument("name")
    sub.add_parser("list", help="list watchers")
    m = sub.add_parser("match", help="check how a keyword matches a text")
    m.add_argument("keyword")
    m.add_argument("text")
    tt = sub.add_parser("translate", help="test the translation setup with a text")
    tt.add_argument("text")
    tt.add_argument("--to", default="en")
    args = ap.parse_args()
    cmd = args.cmd or "run"
    if cmd == "run":
        args.only = getattr(args, "only", None)
        args.dry_run = getattr(args, "dry_run", False)
    {"run": cmd_run, "list": cmd_list, "test": cmd_test, "match": cmd_match, "translate": cmd_translate}[cmd](args)


if __name__ == "__main__":
    main()
