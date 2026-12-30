# frontend/_shared/coaches_page.py — the public /coaches page shows what is in each coach's PROFILE.
#
# The coaches used to be typed into coaches.html by hand, so a new coach never appeared and a bio
# edited in the app changed nothing on the site. The API decides who is published (photo + bio, active,
# not hidden: coach.repositories.publish_status); this file only draws them into the page server-side,
# so Google reads the same words a visitor does.
#
# coaches.html keeps a hand-written copy between the markers. It is the FALLBACK, shown only when the
# API has not answered since this process started — a slow API must never blank the page.

import json
import logging
import re
import threading
import time
from html import escape

import requests

log = logging.getLogger("courtflow.web.coaches")

TTL_SECONDS = 60
_cache = {}                 # club slug -> {"at": monotonic, "coaches": list | None}
_lock = threading.Lock()    # one refresh at a time; everyone else serves what we have

_TEAM = re.compile(r"(<!--coaches:team-->).*?(<!--/coaches:team-->)", re.S)
_FEATURE = re.compile(r"<!--coach:(?P<name>[^>]+?)-->.*?<!--/coach-->", re.S)
# A hand-written card that stays until that coach's own profile is live (then their words replace it).
_KEEP = re.compile(r"<!--keep-until-live:(?P<name>[^>]+?)-->(?P<card>.*?)<!--/keep-->", re.S)
_LD = re.compile(r'(<script type="application/ld\+json">)(\s*\{.*?"ItemList".*?)(</script>)', re.S)


def _refresh(api_base, slug):
    if not _lock.acquire(blocking=False):
        return
    try:
        old = (_cache.get(slug) or {}).get("coaches")
        try:
            r = requests.get(f"{api_base}/api/public/coaches", params={"club": slug}, timeout=(2, 4))
            r.raise_for_status()
            coaches = r.json()["coaches"]
        except Exception as e:
            log.warning("coaches refresh failed, keeping the last good list: %s", e)
            coaches = old
        _cache[slug] = {"at": time.monotonic(), "coaches": coaches}
    finally:
        _lock.release()


def published(api_base, slug):
    """The published coaches, or None if we have never had an answer. Only the first request after a
    deploy waits for the API; after that a stale list is served while a thread refreshes it."""
    if not api_base:
        return None
    hit = _cache.get(slug)
    if hit is None:
        _refresh(api_base, slug)
    elif time.monotonic() - hit["at"] > TTL_SECONDS:
        threading.Thread(target=_refresh, args=(api_base, slug), daemon=True).start()
    return (_cache.get(slug) or {}).get("coaches")


def bio_html(bio, p_class=""):
    """A coach's plain text -> safe HTML. Blank line = new paragraph; a line starting "- " = bullet."""
    out, para, items = [], [], []
    cls = f' class="{p_class}"' if p_class else ""

    def flush():
        if para:
            out.append(f"<p{cls}>" + "<br>".join(para) + "</p>")
            para.clear()
        if items:
            out.append("<ul>" + "".join(f"<li>{i}</li>" for i in items) + "</ul>")
            items.clear()

    for line in (bio or "").replace("\r", "").split("\n"):
        line = line.strip()
        bullet = re.match(r"^[-•*]\s+(.*)$", line)
        if not line:
            flush()
        elif bullet:
            if para:
                flush()
            items.append(escape(bullet.group(1)))
        else:
            if items:
                flush()
            para.append(escape(line))
    flush()
    return "".join(out)


def _meta(c):
    bits = []
    if c.get("years_experience"):
        bits.append(f"<span>Experience <b>{int(c['years_experience'])} years</b></span>")
    for label, key in (("Languages", "languages"), ("Qualifications", "qualifications"),
                       ("Specialties", "specialties")):
        if c.get(key):
            bits.append(f"<span>{label} <b>{escape(', '.join(c[key]))}</b></span>")
    return f'<div class="mk-bio-meta">{"".join(bits)}</div>' if bits else ""


def _book(c, extra=""):
    if not c.get("is_bookable"):
        return ""
    first = escape((c.get("display_name") or "").split(" ")[0])
    return f'<a class="mk-btn mk-btn--green mk-mag" href="/login#/sign-up">Book with {first}{extra}</a>'


def _card(c):
    name = escape(c["display_name"] or "Coach")
    return f"""<article class="cf-slide mk-coach-card">
          <div class="mk-coach-photo"><img loading="lazy" decoding="async" src="{escape(c['photo_url'])}" width="820" height="820" alt="Coach {name}"></div>
          <div class="mk-coach-body">
            <h3>{name}</h3>
            <div class="mk-coach-role">{escape(c.get('headline') or 'Coach')}</div>
            <div class="mk-coach-bio">{bio_html(c.get('bio'))}</div>
            <button type="button" class="mk-coach-more" hidden>Read more</button>
            {_book(c)}
          </div>
        </article>"""


def _feature(c):
    """The large founder layout: photo and role stay in the page, the words come from the profile."""
    cred = f'<div class="mk-bio-cred">{escape(c["headline"])}</div>' if c.get("headline") else ""
    arrow = ' <span class="mk-arr" aria-hidden="true">→</span>'
    return (f"<h2>{escape(c['display_name'])}</h2>{cred}{bio_html(c.get('bio'), 'mk-bio-phil')}"
            f"{_meta(c)}{_book(c, arrow)}")


def _structured_data(html, coaches):
    """Keep Google's list in step: whoever is hand-written and NOT a live coach (the program
    director), then every live coach."""
    m = _LD.search(html)
    if not m:
        return html
    data = json.loads(m.group(2))
    static = [e["item"] for e in data["itemListElement"] if e["item"].get("jobTitle") == "Program Director"]
    people = static + [{
        "@type": "Person", "name": c["display_name"], "jobTitle": c.get("headline") or "Coach",
        "image": c["photo_url"] if c["photo_url"].startswith("https://")
        else "https://nextpointtennis.com" + c["photo_url"],
        "worksFor": {"@type": "SportsActivityLocation", "name": "NextPoint Tennis"},
    } for c in coaches]
    data["itemListElement"] = [{"@type": "ListItem", "position": i, "item": p}
                               for i, p in enumerate(people, 1)]
    # "<" is escaped so a bio can never close the script tag.
    body = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")
    return html[:m.start(2)] + body + html[m.end(2):]


def render(html, coaches):
    """`html` with the live coaches drawn in. No live list -> the page exactly as written."""
    if not coaches:
        return html
    featured = {n.strip().lower() for n in _FEATURE.findall(html)}
    by_name = {(c["display_name"] or "").strip().lower(): c for c in coaches}

    def feature(m):
        c = by_name.get(m.group("name").strip().lower())
        return _feature(c) if c else m.group(0)

    kept = [m.group("card").strip() for m in _KEEP.finditer(html)
            if m.group("name").strip().lower() not in by_name]
    html = _FEATURE.sub(feature, html)
    cards = "\n        ".join([_card(c) for c in coaches
                               if (c["display_name"] or "").strip().lower() not in featured] + kept)
    html = _TEAM.sub(lambda m: m.group(1) + "\n        " + cards + "\n        " + m.group(2), html)
    return _structured_data(html, coaches)
