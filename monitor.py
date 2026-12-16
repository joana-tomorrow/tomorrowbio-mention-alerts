#!/usr/bin/env python3
"""Watch X for new posts on our topics and email them.

Topics ("watches"):
  brand  - mentions of Tomorrow Bio in any spelling
  cryo   - cryonics / cryopreservation talk, minus fertility (eggs, IVF...) posts

Uses only the Python standard library. Configuration comes from environment
variables (set them as GitHub Actions secrets/variables):

  X_BEARER_TOKEN   X API v2 bearer token                         (required)
  SMTP_HOST        e.g. smtp.gmail.com                            (required)
  SMTP_PORT        465 (SSL) or 587 (STARTTLS); default 465
  SMTP_USER        SMTP login                                     (required)
  SMTP_PASSWORD    SMTP password / app password                   (required)
  ALERT_TO         comma-separated recipient addresses            (required)
  ALERT_FROM       sender address; defaults to SMTP_USER
  X_HANDLE         company handle without @; default "tomorrowbio"
  X_QUERY          full custom search query for "brand" (overrides the default)
  CRYO_QUERY       full custom search query for "cryo" (overrides the default)
  MIN_FOLLOWERS_BRAND  only alert on brand posts from accounts with at least
                       this many followers; default 1000
  MIN_FOLLOWERS_CRYO   same for cryo posts; default 2000
  CRYO_REPLIES     "yes" = also include replies in cryo; default: replies skipped
  STATE_FILE       where the last-seen post id is kept; default state.json
  DRY_RUN          "1" = print alerts instead of emailing
"""

from __future__ import annotations

import html
import json
import os
import re
import smtplib
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from email.message import EmailMessage
from pathlib import Path

SEARCH_URL = "https://api.x.com/2/tweets/search/recent"
MAX_PAGES = 5  # safety cap: at most 500 posts per run, bounds API spend


def build_query(handle: str) -> str:
    terms = [
        f"@{handle}",
        handle,
        f"#{handle}",
        '"tomorrow bio"',
        '"tomorrow.bio"',
        '"tomorrow biostasis"',
        "url:tomorrow.bio",
    ]
    # Skip the company's own posts and plain retweets (the original is caught).
    return f"({' OR '.join(terms)}) -from:{handle} -is:retweet"


# Words that, next to "cryopreservation", almost always mean fertility/medical
# posts rather than cryonics. Add more here if unwanted posts slip through.
CRYO_BLOCKED_WORDS = [
    "egg", "eggs", "oocyte", "oocytes", "ovary", "ovaries", "ovarian",
    "embryo", "embryos", "ivf", "fertility", "infertility", "sperm", "semen",
    '"cord blood"', "pregnancy", "pregnant",
]


def build_cryo_query(handle: str, include_replies: bool = False) -> str:
    always = ["cryonics", "cryonicist", "cryonicists", "biostasis", "cryostasis"]
    filtered = ["cryopreservation", "cryopreserved", "cryopreserve", '"cryo preservation"']
    blocked = " ".join(f"-{w}" for w in CRYO_BLOCKED_WORDS)
    return (
        f"({' OR '.join(always)} OR (({' OR '.join(filtered)}) {blocked}))"
        f" -from:{handle} -is:retweet" + ("" if include_replies else " -is:reply")
    )


# X's search ignores punctuation, so "tomorrow, bio final" matches "tomorrow bio".
# Double-check brand hits against the real text before alerting.
BRAND_TEXT = re.compile(r"tomorrow(?:[ \t]+|-|\.|)bio(?:stasis)?\b", re.IGNORECASE)


def full_text(post: dict) -> str:
    """The post's whole visible text (long posts keep it in note_tweet)."""
    return (post.get("note_tweet") or {}).get("text") or post.get("text", "")


def brand_match(post: dict, handle: str):
    """Why this post is a real Tomorrow Bio mention, or None if it isn't."""
    m = BRAND_TEXT.search(full_text(post))
    if m:
        return f'"{m.group(0)}"'
    ents = post.get("entities") or {}
    for mm in ents.get("mentions", []):
        if mm.get("username", "").lower() == handle.lower():
            return f"@{handle}"
    for u in ents.get("urls", []):
        if "tomorrow.bio" in (u.get("expanded_url") or u.get("unwound_url") or "").lower():
            return "link to tomorrow.bio"
    return None


# X's search also matches words hidden in links, link previews and image
# descriptions. We only alert when a keyword is in the post's own text.
CRYO_ALWAYS = re.compile(r"\b(cryonics|cryonicists?|biostasis|cryostasis)\b", re.IGNORECASE)
CRYO_FILTERED = re.compile(r"\b(cryopreserv\w*|cryo[ -]preservation)\b", re.IGNORECASE)


def cryo_match(post: dict):
    """Which cryo keyword is in the post's own text, or None."""
    text = full_text(post)
    m = CRYO_ALWAYS.search(text)
    if m:
        return f'"{m.group(0)}"'
    m = CRYO_FILTERED.search(text)
    if m:
        lowered = text.lower()
        for w in CRYO_BLOCKED_WORDS:
            w = w.strip('"')
            if re.search(rf"\b{re.escape(w)}\b", lowered):
                return None
        return f'"{m.group(0)}"'
    return None


def followers_of(post: dict, users: dict) -> int:
    u = users.get(post.get("author_id"), {})
    return int(u.get("public_metrics", {}).get("followers_count") or 0)


def env_int(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").replace(",", "").replace(".", "").strip()
    return int(raw) if raw.isdigit() else default


def id_for_now() -> str:
    """A post id matching the current time (X ids embed a timestamp)."""
    import time
    return str((int(time.time() * 1000) - 1288834974657) << 22)


def load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(path: Path, state: dict) -> None:
    path.write_text(json.dumps(state, indent=2) + "\n")


def x_get(params: dict, token: str) -> dict:
    import time
    url = f"{SEARCH_URL}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {token}", "User-Agent": "mention-monitor/1.0"},
    )
    waits = [15, 45]  # X is sometimes briefly down (503): retry before giving up
    for attempt in range(len(waits) + 1):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            if e.code == 429:
                print(f"Rate limited by X API; will retry next run. {body}", file=sys.stderr)
                sys.exit(0)
            if e.code < 500:
                # 401/402/403...: a real problem (token, credit) -> fail loudly.
                sys.exit(f"X API error {e.code}: {body}")
            problem = f"X API error {e.code}: {body}"
        except (urllib.error.URLError, TimeoutError) as e:
            problem = f"Could not reach X: {e}"
        if attempt < len(waits):
            print(f"{problem} - retrying in {waits[attempt]}s", file=sys.stderr)
            time.sleep(waits[attempt])
    # Still down: not our fault. Nothing is lost; the next run catches up.
    print(f"X is temporarily unavailable ({problem}). The next run will catch up.")
    sys.exit(0)


def fetch_new_posts(query: str, since_id: str | None, token: str):
    """Return (posts oldest-first, users-by-id, newest_id)."""
    params = {
        "query": query,
        "max_results": "100",
        "tweet.fields": "created_at,author_id,public_metrics,lang,entities,note_tweet",
        "expansions": "author_id",
        "user.fields": "username,name,public_metrics,verified",
    }
    if since_id:
        params["since_id"] = since_id
    else:
        # First run: only fetch the single latest post to set a baseline.
        params["max_results"] = "10"

    posts, users, newest_id = [], {}, None
    for _ in range(MAX_PAGES):
        data = x_get(params, token)
        meta = data.get("meta", {})
        if newest_id is None:
            newest_id = meta.get("newest_id")
        posts.extend(data.get("data", []))
        for u in data.get("includes", {}).get("users", []):
            users[u["id"]] = u
        token_next = meta.get("next_token")
        if not token_next or not since_id:
            break
        params["next_token"] = token_next

    posts.sort(key=lambda p: int(p["id"]))
    return posts, users, newest_id


def post_url(post: dict, users: dict) -> str:
    user = users.get(post.get("author_id"), {})
    return f"https://x.com/{user.get('username', 'i')}/status/{post['id']}"


def format_email(posts: list, users: dict, topic: str) -> EmailMessage:
    n = len(posts)
    msg = EmailMessage()
    if n == 1:
        u = users.get(posts[0].get("author_id"), {})
        msg["Subject"] = f"[X alert] {topic}: new post by @{u.get('username', '?')}"
    else:
        msg["Subject"] = f"[X alert] {topic}: {n} new posts"

    text_parts, html_parts = [], []
    for p in posts:
        u = users.get(p.get("author_id"), {})
        followers = f"{followers_of(p, users):,}"
        who = f"{u.get('name', '?')} (@{u.get('username', '?')}, {followers} followers)"
        url = post_url(p, users)
        matched = f"Matched: {p['_matched']}" if p.get("_matched") else ""
        text_parts.append(f"{who}\n{p.get('created_at', '')}  {matched}\n\n{full_text(p)}\n\n{url}\n")
        html_parts.append(
            "<div style='border-left:3px solid #888;padding:6px 12px;margin:12px 0'>"
            f"<b>{html.escape(who)}</b><br><small>{html.escape(p.get('created_at', ''))}</small>"
            f" &middot; <small>{html.escape(matched)}</small>"
            f"<p style='white-space:pre-wrap'>{html.escape(full_text(p))}</p>"
            f"<a href='{html.escape(url)}'>Open on X</a></div>"
        )

    msg.set_content("\n" + ("\n" + "-" * 40 + "\n").join(text_parts))
    msg.add_alternative("<html><body>" + "".join(html_parts) + "</body></html>", subtype="html")
    return msg


def send_email(msg: EmailMessage) -> None:
    host = os.environ["SMTP_HOST"]
    port = int(os.environ.get("SMTP_PORT") or "465")
    user = os.environ["SMTP_USER"]
    password = os.environ["SMTP_PASSWORD"]
    recipients = [a.strip() for a in os.environ["ALERT_TO"].split(",") if a.strip()]
    msg["From"] = os.environ.get("ALERT_FROM") or user
    msg["To"] = ", ".join(recipients)

    ctx = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=ctx, timeout=30) as s:
            s.login(user, password)
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=30) as s:
            s.starttls(context=ctx)
            s.login(user, password)
            s.send_message(msg)


def run_watch(name, topic, query, state_key, state, token, skip_ids, dry_run, keep=None):
    """Check one topic. Returns ids of posts alerted on."""
    since_id = state.get(state_key)
    if since_id == "0":  # older baseline format
        since_id = id_for_now()
    posts, users, newest_id = fetch_new_posts(query, since_id, token)

    if not since_id:
        state[state_key] = newest_id or id_for_now()
        print(f"[{name}] Baseline set. Alerts start from the next run.")
        return set()

    new = [p for p in posts if p["id"] not in skip_ids]
    if keep:
        for p in new:
            p["_matched"] = keep(p, users)
        dropped = [p for p in new if not p["_matched"]]
        new = [p for p in new if p["_matched"]]
        if dropped:
            print(f"[{name}] Skipped {len(dropped)} post(s) (small account or false match).")
    # Biggest accounts first.
    new.sort(key=lambda p: followers_of(p, users), reverse=True)
    if new:
        msg = format_email(new, users, topic)
        if dry_run:
            print(msg)
        else:
            send_email(msg)
        print(f"[{name}] Alerted on {len(new)} new post(s).")
    else:
        print(f"[{name}] Nothing new.")

    # Only advance after the email went out, so failures are retried.
    if posts:
        state[state_key] = newest_id or posts[-1]["id"]
    return {p["id"] for p in new}


def main() -> None:
    token = os.environ.get("X_BEARER_TOKEN") or sys.exit("X_BEARER_TOKEN is not set")
    handle = (os.environ.get("X_HANDLE") or "tomorrowbio").lstrip("@")
    state_path = Path(os.environ.get("STATE_FILE") or "state.json")
    dry_run = os.environ.get("DRY_RUN") == "1"

    min_brand = env_int("MIN_FOLLOWERS_BRAND", 1000)
    min_cryo = env_int("MIN_FOLLOWERS_CRYO", 2000)
    cryo_replies = (os.environ.get("CRYO_REPLIES") or "").strip().lower() in ("yes", "true", "1")
    print(f"Minimum followers: brand {min_brand:,}, cryo {min_cryo:,}. "
          f"Cryo replies: {'included' if cryo_replies else 'skipped'}.")

    watches = [
        # (name, email topic, query, state key, extra check)
        ("brand", "Tomorrow Bio mention",
         os.environ.get("X_QUERY") or build_query(handle), "since_id",
         lambda p, users: followers_of(p, users) >= min_brand and brand_match(p, handle)),
        ("cryo", "Cryonics / cryopreservation",
         os.environ.get("CRYO_QUERY") or build_cryo_query(handle, cryo_replies), "cryo_since_id",
         lambda p, users: followers_of(p, users) >= min_cryo and cryo_match(p)),
    ]

    state = load_state(state_path)
    seen: set = set()
    for name, topic, query, key, keep in watches:
        # A post that mentions Tomorrow Bio AND cryonics is only emailed once.
        seen |= run_watch(name, topic, query, key, state, token, seen, dry_run, keep)
        save_state(state_path, state)


if __name__ == "__main__":
    main()
