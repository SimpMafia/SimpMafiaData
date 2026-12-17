from flask import Flask, jsonify
import os
import requests
import time
from datetime import datetime, timezone
from threading import Lock
import reach
import roster
app = Flask(__name__)


@app.route('/')
def hello_world():  # put application's code here
    return 'SIMP MAFIA TEST'


# Each Gunicorn worker obtains its own app token on the first Twitch request.
_token_lock = Lock()
_token = None
_renew_at = 0


class TwitchError(Exception):
    pass


@app.errorhandler(TwitchError)
def twitch_error(error):
    response = jsonify(error="Twitch data is temporarily unavailable")
    response.headers.add('Access-Control-Allow-Origin', '*')
    return response, 502


def twitch_token(rejected=None):
    global _token, _renew_at
    with _token_lock:
        now = time.monotonic()
        if _token and _token != rejected and now < _renew_at:
            return _token

        _token = None
        response = requests.post(
            "https://id.twitch.tv/oauth2/token",
            data={
                "client_id": os.environ["MY_CLIENT_ID"],
                "client_secret": os.environ["MY_CLIENT_SECRET"],
                "grant_type": "client_credentials",
            },
            timeout=5,
        )
        response.raise_for_status()
        payload = response.json()
        _renew_at = now + int(payload["expires_in"]) - 60
        _token = payload["access_token"]
        return _token


def twitch_get(endpoint, **params):
    try:
        token = twitch_token()
        for attempt in range(2):
            response = requests.get(
                "https://api.twitch.tv/helix/" + endpoint,
                params=params,
                headers={"Client-ID": os.environ["MY_CLIENT_ID"],
                         "Authorization": "Bearer " + token},
                timeout=5,
            )
            if response.status_code == 401 and attempt == 0:
                token = twitch_token(rejected=token)
                continue
            response.raise_for_status()
            return response.json()
    except (requests.RequestException, KeyError, ValueError) as exc:
        app.logger.warning("Twitch %s failed: %s", endpoint, exc)
        raise TwitchError from exc


def live_status(streamers):
    streams = twitch_get("streams", user_login=streamers, first=100)
    live = {stream["user_login"].lower() for stream in streams["data"]}
    response = jsonify({name: int(name.lower() in live) for name in streamers})
    response.headers.add('Access-Control-Allow-Origin', '*')
    return response


def follower_counts(streamers, missing):
    users = twitch_get("users", login=streamers)
    ids = {user["login"].lower(): user["id"] for user in users["data"]}
    counts = {}
    for name in streamers:
        user_id = ids.get(name.lower())
        if user_id:
            counts[name] = twitch_get("channels/followers", broadcaster_id=user_id)["total"]
        else:
            counts[name] = missing
    response = jsonify(counts)
    response.headers.add('Access-Control-Allow-Origin', '*')
    return response


@app.route("/get-data/", methods=['GET'])
def get_data():
    streamers = ['cm_nyc', 'snoozefighting', 'scentless_apprentice', 'Rinzson', 'extrahotchicken', 'clearjoker',
                 'mattnguyen', 'chato__', 'keokeofofeo', 'crispyjenny', 'mommygivememilk', 'philski', 'sattamxSAM', 'FaruIRL', 'Domorobogato']
    return live_status(streamers)


@app.route("/follower-counts/", methods=['GET'])
def get_follower_counts():
    streamers = ['cm_nyc', 'snoozefighting', 'scentless_apprentice', 'Rinzson', 'extrahotchicken', 'clearjoker',
                 'chato__', 'keokeofofeo', 'crispyjenny', 'mommygivememilk', 'philski', 'sattamxSAM',
                 'FaruIRL', 'Domorobogato', 'babubird', 'stinkycarnival', 'commandercooder', 'hazelbunni', 'luxcess',
                 'ulumaika', 'tikitacotony', 'KozyBean', 'aznricecakes', 'Koi_ana', 'Mysterium0619']
    return follower_counts(streamers, "User not found")


@app.route("/follower-counts2/", methods=['GET'])
def get_follower_counts2():
    streamers = ['cm_nyc', 'snoozefighting', 'scentless_apprentice', 'Rinzson', 'extrahotchicken', 'clearjoker',
                 'chato__', 'keokeofofeo', 'crispyjenny', 'mommygivememilk', 'philski', 'sattamxSAM',
                 'FaruIRL', 'Domorobogato', 'nessalpaca', 'stinkycarnival', 'commandercooder', 'hazelbunni', 'luxcess',
                 'ulumaika', 'tikitacotony', 'KozyBean', 'aznricecakes', 'Koi_ana', 'Mysterium0619']
    return follower_counts(streamers, 0)


@app.route("/streamers/", methods=['GET'])
def streamer():
    _, channels = roster.current()
    logins = sorted({login for names in channels.values() for login in names})
    live = set()
    for i in range(0, len(logins), 100):
        streams = twitch_get("streams", user_login=logins[i:i + 100], first=100)
        live.update(stream["user_login"].lower() for stream in streams["data"])
    response = jsonify({key: int(any(name in live for name in names))
                        for key, names in channels.items()})
    response.headers["Access-Control-Allow-Origin"] = "*"
    return response


@app.errorhandler(roster.RosterUnavailable)
def roster_unavailable(error):
    response = jsonify(error="Member list temporarily unavailable")
    response.headers["Access-Control-Allow-Origin"] = "*"
    return response, 503


@app.route("/reach/", methods=["GET"])
def member_reach():
    response = jsonify(reach.snapshot(twitch_get))
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Cache-Control"] = "no-store"
    return response


# YouTube media kit stats.
# Cache is per server worker and resets when the app restarts.
_youtube_cache = {
    "data": None,
    "next_attempt": 0,
}
_youtube_lock = Lock()


@app.route("/youtube-stats/", methods=["GET"])
def youtube_stats():
    with _youtube_lock:
        now = time.monotonic()

        if now >= _youtube_cache["next_attempt"]:
            api_key = os.environ.get("YOUTUBE_API_KEY", "").strip()

            if not api_key:
                response = jsonify({
                    "error": "YouTube API key is not configured."
                })
                response.headers["Access-Control-Allow-Origin"] = "*"
                return response, 503

            try:
                result = requests.get(
                    "https://www.googleapis.com/youtube/v3/channels",
                    params={
                        "part": "statistics",
                        "forHandle": "@Chato13",
                        "key": api_key,
                    },
                    timeout=10,
                )
                result.raise_for_status()

                items = result.json().get("items", [])
                if not items:
                    raise ValueError("Channel not found")

                stats = items[0]["statistics"]

                if stats.get("hiddenSubscriberCount"):
                    raise ValueError("Subscriber count is hidden")

                count = int(stats["subscriberCount"])
                if count < 0:
                    raise ValueError("Invalid subscriber count")

                _youtube_cache["data"] = {
                    "platform": "youtube",
                    "handle": "@Chato13",
                    "subscribers": count,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
                _youtube_cache["next_attempt"] = (
                    time.monotonic() + 6 * 60 * 60
                )

            except (
                requests.RequestException,
                ValueError,
                KeyError,
                TypeError,
                IndexError,
            ):
                # Avoid logging the request URL, which contains the API key.
                app.logger.warning("Could not update YouTube stats.")

                # Wait five minutes before trying again.
                _youtube_cache["next_attempt"] = time.monotonic() + 300

                cached = _youtube_cache["data"]
                if cached is not None:
                    cached["stale"] = True

        cached = _youtube_cache["data"]

        if cached is None:
            response = jsonify({
                "error": "YouTube stats are temporarily unavailable."
            })
            status = 503
        else:
            response = jsonify({
                **cached,
                "stale": cached.get("stale", False),
            })
            status = 200

        # This endpoint exposes public counts only.
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Cache-Control"] = "no-store"
        return response, status




















if __name__ == '__main__':
    app.run()
