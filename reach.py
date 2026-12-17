"""Daily public follower totals. Only the server-side roster can start lookups."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import tempfile
import threading
import time

import requests

import roster

# These public accounts belong to the media kit only. Shared handles are fetched once.
FACEBOOK_ID = "61572203404549"
MEDIA_KIT = {
    "youtube": "youtube:chato13",
    "instagram": "instagram:xhatoid",
    "tiktok": "tiktok:simpmafia",
    "facebook": "facebook:" + FACEBOOK_ID,
}

ACTORS = {
    "instagram": ("apify~instagram-profile-scraper", "usernames", "followersCount", "0.06"),
    "tiktok": ("lightmoon~tiktok-profile-info-scraper", "profiles", "followers", "0.07"),
    "x": ("automly~x-twitter-user-profile-scraper", "usernames", "followers", "0.01"),
}
LOG = logging.getLogger(__name__)
CACHE = Path(tempfile.gettempdir()) / "simpmafia-reach-v1.json"
_lock = threading.Lock()
_retry_after = 0


def handles(platform, accounts_by_member):
    return sorted({key.split(":", 1)[1] for accounts in accounts_by_member.values()
                   for key in accounts if key.startswith(platform + ":")})


def apify(method, path, timeout=10, **kwargs):
    response = requests.request(
        method, "https://api.apify.com/v2/" + path,
        headers={"Authorization": "Bearer " + os.environ["APIFY_API_TOKEN"]},
        timeout=timeout, **kwargs)
    if method == "GET" and response.status_code == 404:
        return {}
    response.raise_for_status()
    return response.json() if method != "PUT" else None


def social_counts(platform, accounts_by_member):
    actor, field, metric, budget = ACTORS[platform]
    names = handles(platform, accounts_by_member)
    rows = apify("POST", f"actors/{actor}/run-sync-get-dataset-items",
                 params={"maxTotalChargeUsd": budget, "timeout": 150,
                         "fields": "username," + metric},
                 json={field: names}, timeout=170)
    for row in rows:
        name = (row.get("username") or "").lower().lstrip("@")
        if name in names and metric in row:
            yield name, row[metric]


def facebook_counts():
    page = f"https://www.facebook.com/people/Simp-Mafia/{FACEBOOK_ID}/"
    rows = apify("POST", "actors/apify~facebook-pages-scraper/run-sync-get-dataset-items",
                 params={"maxTotalChargeUsd": "0.015", "timeout": 150,
                         "fields": "pageId,facebookUrl,followers"},
                 json={"startUrls": [{"url": page}]}, timeout=170)
    for row in rows:
        page_id = row.get("pageId")
        if str(page_id) == FACEBOOK_ID or (not page_id and row.get("facebookUrl") == page):
            yield FACEBOOK_ID, row.get("followers")
            return


def youtube_counts(accounts_by_member):
    api_key = os.environ["YOUTUBE_API_KEY"]
    for name in handles("youtube", accounts_by_member):
        try:
            lookup = {"id": name[3:]} if name.startswith("id:") else {"forHandle": "@" + name}
            result = requests.get("https://www.googleapis.com/youtube/v3/channels",
                                  params={"part": "statistics", "key": api_key, **lookup}, timeout=7)
            result.raise_for_status()
            stats = result.json()["items"][0]["statistics"]
            if not stats.get("hiddenSubscriberCount"):
                yield name, int(stats["subscriberCount"])
        except (requests.RequestException, KeyError, IndexError, TypeError, ValueError):
            # Never log URLs containing the YouTube key.
            LOG.warning("YouTube count unavailable for %s", name)


def twitch_counts(twitch_get, accounts_by_member):
    names = handles("twitch", accounts_by_member)
    users = []
    for i in range(0, len(names), 100):
        users.extend(twitch_get("users", login=names[i:i + 100])["data"])
    for user in users:
        try:
            result = twitch_get("channels/followers", broadcaster_id=user["id"])
            yield user["login"].lower(), result["total"]
        except Exception as error:
            LOG.warning("Twitch count unavailable for %s (%s)", user["login"], type(error).__name__)


def collect(platform, twitch_get, accounts_by_member):
    counts = {}
    if not handles(platform, accounts_by_member):
        return counts
    try:
        if platform == "youtube":
            rows = youtube_counts(accounts_by_member)
        elif platform == "facebook":
            rows = facebook_counts()
        elif platform == "twitch":
            rows = twitch_counts(twitch_get, accounts_by_member)
        else:
            rows = social_counts(platform, accounts_by_member)
        for name, count in rows:
            if type(count) is int and count >= 0:
                counts[f"{platform}:{name}"] = count
    except Exception as error:
        LOG.warning("Reach update failed for %s (%s)", platform, type(error).__name__)
    return counts


def totals(state, accounts_by_member):
    active = {key for group in accounts_by_member.values() for key in group}
    counts = {k: v for k, v in state.get("counts", {}).items() if k in active}
    members = {}
    missing = []
    for member, accounts in accounts_by_member.items():
        unavailable = [key for key in accounts if key not in counts]
        if unavailable:
            missing.extend(unavailable)
            continue
        members[member] = {
            "total": sum(counts[key]["count"] for key in accounts),
            "as_of": min(counts[key]["date"] for key in accounts),
        }
    saved = state.get("counts", {})
    media_kit = {platform: saved[key] for platform, key in MEDIA_KIT.items() if key in saved}
    # Keep media kit accounts out of member totals and roster diagnostics.
    return {"members": members, "accounts": counts, "media_kit": media_kit,
            "missing": missing, "updated": state.get("updated"),
            "stale": [key for key, value in counts.items()
                      if value["date"] != state.get("updated")]}


def save_local(state):
    tmp = CACHE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(CACHE)


def refresh(day, twitch_get, accounts_by_member):
    # A named Apify store survives Render restarts. Reserve the day before
    # launching paid runs, even if a request later times out.
    store = apify("POST", "key-value-stores", params={"name": "simpmafia-reach"})
    path = "key-value-stores/{}/records/ROSTER".format(store["data"]["id"])
    state = apify("GET", path)
    targets = {**accounts_by_member, "_media_kit": list(MEDIA_KIT.values())}
    platforms = ("twitch", "youtube", "facebook", *ACTORS)
    if state.get("attempt") == day:
        # On the first deployment, collect just the new kit accounts if the
        # roster has already run. A restart cannot trigger a second paid run.
        if state.get("updated") != day or state.get("kit_attempt") == day:
            save_local(state)
            return
        missing = [key for key in MEDIA_KIT.values() if key not in state.get("counts", {})]
        if not missing:
            save_local(state)
            return
        targets = {"_media_kit": missing}
        platforms = sorted({key.split(":", 1)[0] for key in missing})
    state["attempt"] = day
    state["kit_attempt"] = day
    state["kit_started"] = time.time()
    apify("PUT", path, json=state)
    save_local(state)
    with ThreadPoolExecutor(max_workers=len(platforms)) as pool:
        jobs = [pool.submit(collect, platform, twitch_get, targets)
                for platform in platforms]
        counts = state.setdefault("counts", {})
        for job in jobs:
            for key, count in job.result().items():
                counts[key] = {"count": count, "date": day}
    state["kit_started"] = 0
    state["updated"] = day
    # Keep the completed snapshot available even if the final remote write fails.
    save_local(state)
    for delay in (0, 2, 8):
        try:
            time.sleep(delay)
            apify("PUT", path, json=state)
            break
        except requests.RequestException:
            if delay == 8:
                raise
    LOG.info("Updated reach for %d members", len(totals(state, accounts_by_member)["members"]))


def worker(day, twitch_get, accounts_by_member):
    global _retry_after
    try:
        # Render runs Linux. Coordinate Gunicorn workers on the same instance.
        with CACHE.with_suffix(".lock").open("a") as file:
            if os.name == "posix":
                import fcntl
                try:
                    fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return
            if read_local().get("attempt") != day:
                refresh(day, twitch_get, accounts_by_member)
    except Exception as error:
        _retry_after = time.monotonic() + 300
        LOG.warning("Reach storage unavailable (%s)", type(error).__name__)
    finally:
        _lock.release()


def read_local():
    try:
        return json.loads(CACHE.read_text())
    except (OSError, ValueError):
        return {}


def snapshot(twitch_get):
    accounts_by_member, _ = roster.current()
    day = datetime.now(timezone.utc).date().isoformat()
    state = read_local()
    configured = bool(os.environ.get("APIFY_API_TOKEN"))
    if (configured and state.get("attempt") != day and time.monotonic() >= _retry_after
            and _lock.acquire(blocking=False)):
        threading.Thread(target=worker, args=(day, twitch_get, accounts_by_member), daemon=True).start()
    pending = state.get("updated") != day or (
        time.time() - state.get("kit_started", 0) < 200)
    return {**totals(state, accounts_by_member), "pending": configured and pending}
