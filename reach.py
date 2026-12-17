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

ROSTER = json.loads(Path(__file__).with_name("reach_accounts.json").read_text())
ACTORS = {
    "instagram": ("apify~instagram-profile-scraper", "usernames", "followersCount"),
    "tiktok": ("lightmoon~tiktok-profile-info-scraper", "profiles", "followers"),
}
LOG = logging.getLogger(__name__)
CACHE = Path(tempfile.gettempdir()) / "simpmafia-reach-v1.json"
_lock = threading.Lock()
_retry_after = 0


def handles(platform):
    return sorted({key.split(":", 1)[1] for accounts in ROSTER.values()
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


def social_counts(platform):
    actor, field, metric = ACTORS[platform]
    names = handles(platform)
    rows = apify("POST", f"actors/{actor}/run-sync-get-dataset-items",
                 params={"maxTotalChargeUsd": "0.07", "timeout": 150,
                         "fields": "username," + metric},
                 json={field: names}, timeout=170)
    for row in rows:
        name = (row.get("username") or "").lower().lstrip("@")
        if name in names and metric in row:
            yield name, row[metric]


def youtube_counts():
    api_key = os.environ["YOUTUBE_API_KEY"]
    for name in handles("youtube"):
        try:
            result = requests.get("https://www.googleapis.com/youtube/v3/channels",
                                  params={"part": "statistics", "forHandle": "@" + name,
                                          "key": api_key}, timeout=7)
            result.raise_for_status()
            stats = result.json()["items"][0]["statistics"]
            if not stats.get("hiddenSubscriberCount"):
                yield name, int(stats["subscriberCount"])
        except (requests.RequestException, KeyError, IndexError, TypeError, ValueError):
            # Never log URLs containing the YouTube key.
            LOG.warning("YouTube count unavailable for %s", name)


def twitch_counts(twitch_get):
    users = twitch_get("users", login=handles("twitch"))["data"]
    for user in users:
        try:
            result = twitch_get("channels/followers", broadcaster_id=user["id"])
            yield user["login"].lower(), result["total"]
        except Exception as error:
            LOG.warning("Twitch count unavailable for %s (%s)", user["login"], type(error).__name__)


def collect(platform, twitch_get):
    counts = {}
    try:
        if platform == "youtube":
            rows = youtube_counts()
        elif platform == "twitch":
            rows = twitch_counts(twitch_get)
        else:
            rows = social_counts(platform)
        for name, count in rows:
            if type(count) is int and count >= 0:
                counts[f"{platform}:{name}"] = count
    except Exception as error:
        LOG.warning("Reach update failed for %s (%s)", platform, type(error).__name__)
    return counts


def totals(state):
    counts = state.get("counts", {})
    members = {}
    missing = []
    for member, accounts in ROSTER.items():
        unavailable = [key for key in accounts if key not in counts]
        if unavailable:
            missing.extend(unavailable)
            continue
        members[member] = {
            "total": sum(counts[key]["count"] for key in accounts),
            "as_of": min(counts[key]["date"] for key in accounts),
        }
    return {"members": members, "missing": missing, "updated": state.get("updated"),
            "stale": [key for key, value in counts.items()
                      if value["date"] != state.get("updated")]}


def save_local(state):
    tmp = CACHE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(CACHE)


def refresh(day, twitch_get):
    # A named Apify store survives Render restarts. Reserve the day before
    # launching either paid run, even if a request later times out.
    store = apify("POST", "key-value-stores", params={"name": "simpmafia-reach"})
    path = "key-value-stores/{}/records/ROSTER".format(store["data"]["id"])
    state = apify("GET", path)
    if state.get("attempt") == day:
        save_local(state)
        return
    state["attempt"] = day
    apify("PUT", path, json=state)
    save_local(state)
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = [pool.submit(collect, platform, twitch_get)
                for platform in ("twitch", "youtube", "instagram", "tiktok")]
        counts = state.setdefault("counts", {})
        for job in jobs:
            for key, count in job.result().items():
                counts[key] = {"count": count, "date": day}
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
    LOG.info("Updated reach for %d members", len(totals(state)["members"]))


def worker(day, twitch_get):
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
                refresh(day, twitch_get)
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
    day = datetime.now(timezone.utc).date().isoformat()
    state = read_local()
    configured = bool(os.environ.get("APIFY_API_TOKEN"))
    if (configured and state.get("attempt") != day and time.monotonic() >= _retry_after
            and _lock.acquire(blocking=False)):
        threading.Thread(target=worker, args=(day, twitch_get), daemon=True).start()
    return {**totals(state), "pending": configured and state.get("updated") != day}
