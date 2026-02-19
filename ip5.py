#!/usr/bin/env python3
"""
ip5: pick-from-5 Instapaper triage tool (xAuth, fail-fast)

Dependencies (UV-friendly):
  uv run --with requests --with requests-oauthlib ip5.py

Auth (Instapaper Full API, xAuth):
  - Requires consumer key/secret (approved Instapaper API access).
  - First run: set IP_USER and IP_PASS env vars (or you will be prompted).
  - Tokens are cached in: $XDG_CONFIG_HOME/ip5/config.ini

Env vars:
  IP_CONSUMER_KEY, IP_CONSUMER_SECRET
  IP_TOKEN, IP_TOKEN_SECRET                  (optional override)
  IP_USER, IP_PASS                           (for xAuth bootstrap)
  BROWSER                                    (optional; otherwise uses xdg-open)
"""

from __future__ import annotations

import argparse
import configparser
import os
import random
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass
from getpass import getpass
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Tuple

import requests
from requests_oauthlib import OAuth1


API_BASE = "https://www.instapaper.com/api/1"
OAUTH_ACCESS_TOKEN_URL = f"{API_BASE}/oauth/access_token"
BOOKMARKS_LIST_URL = f"{API_BASE}/bookmarks/list"
BOOKMARK_ARCHIVE_URL = f"{API_BASE}/bookmarks/archive"
BOOKMARK_DELETE_URL = f"{API_BASE}/bookmarks/delete"


@dataclass(frozen=True)
class Bookmark:
    bookmark_id: int
    title: str
    description: str
    url: str


class InstapaperError(RuntimeError):
    pass


def xdg_config_dir() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")))


def config_path() -> Path:
    return xdg_config_dir() / "ip5" / "config.ini"


def load_config() -> configparser.ConfigParser:
    cfg = configparser.ConfigParser()
    p = config_path()
    if p.exists():
        cfg.read(p)
    return cfg


def save_config(cfg: configparser.ConfigParser) -> None:
    p = config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("w", encoding="utf-8") as f:
        cfg.write(f)


def env(name: str) -> Optional[str]:
    v = os.environ.get(name)
    return v.strip() if v and v.strip() else None


def require_env(name: str) -> str:
    v = env(name)
    if not v:
        raise InstapaperError(f"Missing required env var: {name}")
    return v


def parse_qs_kv(body: str) -> dict:
    # Instapaper returns OAuth token response as querystring: oauth_token=...&oauth_token_secret=...
    out: dict[str, str] = {}
    for part in body.split("&"):
        if not part:
            continue
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        out[k] = v
    return out


def get_oauth_credentials(cfg: configparser.ConfigParser) -> Tuple[str, str, str, str]:
    consumer_key = env("IP_CONSUMER_KEY") or cfg.get("auth", "consumer_key", fallback=None)
    consumer_secret = env("IP_CONSUMER_SECRET") or cfg.get("auth", "consumer_secret", fallback=None)
    if not consumer_key or not consumer_secret:
        raise InstapaperError(
            "Missing consumer credentials. Set IP_CONSUMER_KEY and IP_CONSUMER_SECRET "
            "(or store them in config.ini)."
        )

    # Token override via env
    token = env("IP_TOKEN") or cfg.get("auth", "token", fallback=None)
    token_secret = env("IP_TOKEN_SECRET") or cfg.get("auth", "token_secret", fallback=None)

    return consumer_key, consumer_secret, (token or ""), (token_secret or "")


def xauth_bootstrap(
    consumer_key: str,
    consumer_secret: str,
    username: str,
    password: str,
) -> Tuple[str, str]:
    """
    xAuth: POST /oauth/access_token with OAuth1 consumer signing + x_auth_* params.
    Response is querystring with oauth_token and oauth_token_secret.
    """
    auth = OAuth1(consumer_key, consumer_secret)
    data = {
        "x_auth_username": username,
        "x_auth_password": password,
        "x_auth_mode": "client_auth",
    }
    r = requests.post(OAUTH_ACCESS_TOKEN_URL, data=data, auth=auth, timeout=30)
    if r.status_code != 200:
        raise InstapaperError(f"xAuth failed: HTTP {r.status_code}: {r.text.strip()[:200]}")
    kv = parse_qs_kv(r.text.strip())
    tok = kv.get("oauth_token")
    sec = kv.get("oauth_token_secret")
    if not tok or not sec:
        raise InstapaperError(f"xAuth response missing token fields: {r.text.strip()[:200]}")
    return tok, sec


def ensure_token(cfg: configparser.ConfigParser) -> Tuple[str, str, str, str]:
    consumer_key, consumer_secret, token, token_secret = get_oauth_credentials(cfg)

    if token and token_secret:
        return consumer_key, consumer_secret, token, token_secret

    # Bootstrap via xAuth
    username = env("IP_USER") or cfg.get("auth", "username", fallback=None)
    if not username:
        username = input("Instapaper username/email: ").strip()

    password = env("IP_PASS")
    if not password:
        password = getpass("Instapaper password: ")

    tok, sec = xauth_bootstrap(consumer_key, consumer_secret, username, password)

    if "auth" not in cfg:
        cfg["auth"] = {}
    cfg["auth"]["consumer_key"] = consumer_key
    cfg["auth"]["consumer_secret"] = consumer_secret
    cfg["auth"]["username"] = username
    cfg["auth"]["token"] = tok
    cfg["auth"]["token_secret"] = sec
    save_config(cfg)

    return consumer_key, consumer_secret, tok, sec


def ip_post_json(url: str, auth: OAuth1, data: dict) -> dict:
    r = requests.post(url, data=data, auth=auth, timeout=30)
    if r.status_code != 200:
        raise InstapaperError(f"HTTP {r.status_code} calling {url}: {r.text.strip()[:200]}")
    try:
        return r.json()
    except Exception as e:
        raise InstapaperError(f"Invalid JSON from {url}: {e}")


def list_unread(auth: OAuth1, limit: int) -> List[Bookmark]:
    payload = {"limit": str(limit), "folder_id": "unread"}
    obj = ip_post_json(BOOKMARKS_LIST_URL, auth, payload)

    # Instapaper Full API may return:
    # 1) dict: {"user":{...}, "bookmarks":[...], "highlights":[...], "delete_ids":[...]}
    # 2) list: [{"type":"user",...}, {"type":"bookmark",...}, ...]
    if isinstance(obj, dict):
        items = obj.get("bookmarks", [])
    elif isinstance(obj, list):
        items = obj
    else:
        raise InstapaperError(f"Unexpected response type from list: {type(obj).__name__}")

    out: List[Bookmark] = []
    for it in items:
        if not isinstance(it, dict):
            continue

        # In list-form responses, bookmarks are mixed with user objects etc.
        if it.get("type") not in (None, "bookmark"):
            continue

        # Some payloads may omit 'type' on bookmark dicts; we accept those too.
        try:
            bid = int(it["bookmark_id"])
            title = str(it.get("title") or "").strip()
            desc = str(it.get("description") or "").strip()
            url = str(it.get("url") or "").strip()
        except Exception:
            continue

        if not bid or not url:
            continue

        out.append(Bookmark(bookmark_id=bid, title=title, description=desc, url=url))

    return out


def normalize_excerpt(s: str, max_chars: int = 80) -> str:
    s = re.sub(r"\s+", " ", (s or "").strip())
    if len(s) <= max_chars:
        return s
    return s[: max_chars - 1].rstrip() + "…"


def open_urls(urls: Sequence[str], browser_cmd: Optional[str]) -> None:
    if not urls:
        return
    if browser_cmd:
        base = shlex.split(browser_cmd)
        for u in urls:
            # fail-fast: if browser exits non-zero, propagate
            subprocess.run(base + [u], check=True)
        return

    # Default: xdg-open per URL
    for u in urls:
        subprocess.run(["xdg-open", u], check=True)


def parse_selection(raw: str, n_items: int) -> List[int]:
    raw = raw.strip()
    if not raw:
        return []
    if raw.lower() in {"q", "quit"}:
        return [-1]
    parts = re.split(r"[,\s]+", raw)
    idxs: List[int] = []
    for p in parts:
        if not p:
            continue
        if not p.isdigit():
            raise ValueError(f"Invalid token: {p}")
        v = int(p)
        if v < 1 or v > n_items:
            raise ValueError(f"Out of range: {v}")
        idxs.append(v)
    # Deduplicate preserving order
    seen = set()
    out: List[int] = []
    for v in idxs:
        if v in seen:
            continue
        seen.add(v)
        out.append(v)
    return out


def confirm(prompt: str, default_no: bool = True) -> bool:
    suffix = "[y/N]" if default_no else "[Y/n]"
    ans = input(f"{prompt} {suffix}: ").strip().lower()
    if not ans:
        return not default_no
    return ans in {"y", "yes"}


def archive_one(auth: OAuth1, bookmark: Bookmark) -> None:
    # Full API: POST /bookmarks/archive bookmark_id=...
    ip_post_json(BOOKMARK_ARCHIVE_URL, auth, {"bookmark_id": str(bookmark.bookmark_id)})


def delete_one(auth: OAuth1, bookmark: Bookmark) -> None:
    # Full API: POST /bookmarks/delete bookmark_id=...
    ip_post_json(BOOKMARK_DELETE_URL, auth, {"bookmark_id": str(bookmark.bookmark_id)})


def main(argv: Sequence[str]) -> int:
    ap = argparse.ArgumentParser(prog="ip5", description="Pick 5 random unread Instapaper bookmarks to keep.")
    ap.add_argument("-n", "--count", type=int, default=5, help="number of random items to show (1–20)")
    ap.add_argument("-k", "--max-fetch", type=int, default=100, help="max unread items to fetch before shuffling (5–500)")
    ap.add_argument("--no-open", action="store_true", help="do not open URLs")
    ap.add_argument("--no-delete", action="store_true", help="do not delete unselected")
    ap.add_argument("--no-confirm", action="store_true", help="skip confirmation prompt")
    ap.add_argument("--dry-run", action="store_true", help="print plan only (no archive/open/delete)")
    ap.add_argument("--browser", type=str, default=None, help="browser command (overrides xdg-open)")
    args = ap.parse_args(argv)

    if args.count < 1 or args.count > 20:
        print("Invalid --count (must be 1–20)", file=sys.stderr)
        return 2
    if args.max_fetch < 5 or args.max_fetch > 500:
        print("Invalid --max-fetch (must be 5–500)", file=sys.stderr)
        return 2

    cfg = load_config()
    try:
        consumer_key, consumer_secret, token, token_secret = ensure_token(cfg)
    except InstapaperError as e:
        print(f"ERROR(auth): {e}", file=sys.stderr)
        return 3

    auth = OAuth1(consumer_key, consumer_secret, token, token_secret)

    try:
        unread = list_unread(auth, limit=args.max_fetch)
    except InstapaperError as e:
        print(f"ERROR(list): {e}", file=sys.stderr)
        return 3

    if not unread:
        print("No unread bookmarks.")
        return 0

    random.shuffle(unread)
    chosen = unread[: min(args.count, len(unread))]
    n_items = len(chosen)

    # Display
    for i, bm in enumerate(chosen, start=1):
        title = bm.title or "(untitled)"
        excerpt = normalize_excerpt(bm.description, 80)
        print(f"{i}) {title}")
        if excerpt:
            print(f"   {excerpt}")
        print(f"   {bm.url}")
        print()

    # Prompt loop
    while True:
        raw = input(f"Pick articles to keep (1-{n_items}, e.g. '1 3 5' or '2,4'), or 'q' to quit:\n> ")
        try:
            sel = parse_selection(raw, n_items)
        except ValueError as e:
            print(f"Invalid input: {e}")
            continue

        if sel == [-1]:
            return 1
        if not sel:
            # empty input => reprompt
            continue
        break

    keep_idx = sel
    keep = [chosen[i - 1] for i in keep_idx]
    keep_set = {b.bookmark_id for b in keep}
    drop = [b for b in chosen if b.bookmark_id not in keep_set]

    print(f"Keep (archive{' + open' if not args.no_open else ''}): {', '.join(map(str, keep_idx))}")
    if args.no_delete:
        print("Delete: (disabled)")
    else:
        # show indices for drop
        drop_idx = [i for i, b in enumerate(chosen, start=1) if b.bookmark_id not in keep_set]
        print(f"Delete: {', '.join(map(str, drop_idx)) if drop_idx else '(none)'}")

    if args.dry_run:
        print("Dry-run: no changes made.")
        return 0

    if not args.no_confirm and not args.no_delete and drop:
        if not confirm("Proceed?", default_no=True):
            return 1
    elif not args.no_confirm and (args.no_delete or not drop):
        # still confirm overall plan (optional), but keep simple: no confirm needed
        pass

    # Execute (fail-fast): archive -> open -> delete
    try:
        for idx, bm in zip(keep_idx, keep):
            archive_one(auth, bm)

        if not args.no_open:
            open_urls([b.url for b in keep], browser_cmd=args.browser or env("BROWSER"))

        if not args.no_delete:
            for bm in drop:
                delete_one(auth, bm)

    except (InstapaperError, subprocess.CalledProcessError) as e:
        # Best available context; keep fail-fast semantics
        print(f"ERROR(run): {e}", file=sys.stderr)
        return 4

    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
