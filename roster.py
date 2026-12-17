"""Read the published member list as data without executing website scripts."""
import logging
import re
from threading import Lock
import time
from urllib.parse import unquote, urlsplit

import json5
import requests

URL = "https://simpmafia.com/"
DOMAINS = {"twitch": "twitch.tv", "youtube": "youtube.com",
           "instagram": "instagram.com", "tiktok": "tiktok.com", "x": "x.com"}
_lock = Lock()
_cached = None
_next_check = 0


class RosterUnavailable(Exception):
    pass


def account(link):
    platform = link["platform"].lower()
    if platform == "twitter":
        platform = "x"
    if platform not in DOMAINS:
        return None
    url = urlsplit(link["url"].strip())
    domain = DOMAINS[platform]
    hosts = {domain, "www." + domain, "m." + domain}
    if platform == "x":
        hosts.update({"twitter.com", "www.twitter.com", "mobile.twitter.com", "mobile.x.com"})
    if url.scheme not in ("http", "https") or url.hostname not in hosts:
        raise ValueError("Unexpected social URL")
    parts = unquote(url.path).strip("/").split("/")
    name = parts[0].lstrip("@")
    if platform == "x" and not re.fullmatch(r"[A-Za-z0-9_]{1,15}", name):
        raise ValueError("Invalid X handle")
    if platform == "youtube" and parts[0] == "channel":
        if len(parts) < 2 or not re.fullmatch(r"UC[\w-]{22}", parts[1]):
            raise ValueError("Invalid YouTube channel ID")
        return "youtube:id:" + parts[1]
    if platform == "youtube" and parts[0] in ("c", "user", "watch", "shorts"):
        raise ValueError("Use the YouTube @handle or channel ID")
    pattern = r"[a-zA-Z0-9_]{1,50}" if platform == "twitch" else r"[\w.-]{1,100}"
    if not re.fullmatch(pattern, name):
        raise ValueError("Invalid handle")
    return platform + ":" + name.lower()


def parse(page):
    marker = re.search(r"(?m)^\s*(?:const|let|var)\s+membersData\s*=\s*(?=\[)", page)
    if not marker:
        raise ValueError("Missing membersData")
    rows, error, _ = json5.parse(page, start=marker.end(), consume_trailing=False,
                                 allow_duplicate_keys=False)
    if error or not isinstance(rows, list):
        raise ValueError("Invalid membersData")
    reach, live, seen = {}, {}, set()
    for member in rows:
        username = member["username"].strip()
        key = username.lower()
        if not key or key in seen:
            raise ValueError("Missing or duplicate username")
        seen.add(key)
        accounts = []
        incomplete = False
        for link in member.get("socials", []):
            try:
                identity = account(link)
            except (ValueError, KeyError, AttributeError, TypeError):
                logging.warning("Check social links for %s", username)
                incomplete = True
                continue
            if identity and identity not in accounts:
                accounts.append(identity)
        live[username] = [a.split(":", 1)[1] for a in accounts if a.startswith("twitch:")]
        if member.get("showReach", True) and accounts and not incomplete:
            reach[key] = accounts
    return reach, live


def current():
    global _cached, _next_check
    with _lock:
        if time.monotonic() >= _next_check:
            try:
                response = requests.get(URL, headers={"Cache-Control": "no-cache"}, timeout=5)
                response.raise_for_status()
                _cached = parse(response.content.decode("utf-8-sig"))
                _next_check = time.monotonic() + 300
            except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as exc:
                logging.warning("Could not load SimpMafia roster (%s)", type(exc).__name__)
                _next_check = time.monotonic() + 60
        if _cached is None:
            raise RosterUnavailable()
        return _cached
