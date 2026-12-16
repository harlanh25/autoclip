"""AutoClip audio sync worker.

Runs on an hourly systemd timer. For each active audio_sync_config:
  1. Queries the source YouTube playlist for new videos
  2. Skips any already in audio_synced_episodes for this config
  3. Downloads audio, extracts, and uploads to Transistor as a new episode
  4. Records the sync in audio_synced_episodes and usage_monthly
  5. Records the run in audio_sync_runs

Design principles:
  - One config's failure does not stop others
  - Cap enforcement checks user's audio_monthly_cap before syncing
  - Everything logged for observability

Run manually:
    python3 ~/cfb_clip_studio/podcast_sync_worker.py

Run via systemd:
    systemctl start autoclip-sync.service
"""
import os
import sys
import json
import logging
import sqlite3
import subprocess
import tempfile
from pathlib import Path
from datetime import datetime, timezone
import requests

# Buzzsprout sits behind Cloudflare, which blocks the default
# python-requests/x.y User-Agent outright - the request never reaches their
# API and comes back as a 403 HTML block page rather than a JSON error.
# Setting a descriptive default here covers every outbound call in this
# module. Verified harmless for Spreaker (identical 200s with and without)
# and required for Buzzsprout (403 without, 201 with).
requests.utils.default_user_agent = lambda *a, **k: 'AutoClip/1.0 (+https://autoclip.cloud)' 

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "autoclip.db"
LOG_DIR = BASE_DIR / "logs"
LOG_DIR.mkdir(exist_ok=True)

# We rely on YOUTUBE_API_KEY from environment. Falls back to a legacy key path.
YOUTUBE_API_KEY = os.environ.get(
    "YOUTUBE_API_KEY",
    ""  # empty = misconfigured, we'll log and skip
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_DIR / "sync.log"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger(__name__)


# ----------------------------------------------------------------------
# DB helpers
# ----------------------------------------------------------------------

def get_db():
    import db as _db
    conn = _db.get_conn()
    if not _db.is_postgres():
        conn.execute("PRAGMA foreign_keys = ON")
    return conn


def current_period() -> str:
    """Return current calendar-month period key, e.g. '2026-08'."""
    return datetime.now(timezone.utc).strftime("%Y-%m")


# ----------------------------------------------------------------------
# YouTube helpers
# ----------------------------------------------------------------------

def _iso8601_to_seconds(iso):
    """Parse a YouTube ISO-8601 duration (PT1H31M11S) into seconds.

    Returns None on anything unrecognised rather than raising - a duration
    we cannot parse must not stop an episode from syncing, it just means
    the download cannot be length-checked.
    """
    import re as _re
    m = _re.fullmatch(
        r'P(?:(\d+)D)?T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?', iso or '')
    if not m:
        return None
    d, h, mi, sec = (int(x) if x else 0 for x in m.groups())
    total = d * 86400 + h * 3600 + mi * 60 + sec
    return total or None


# Episodes a demo user can sync over the whole trial. Matches the demo
# audio cap shown in plans.AUDIO_TIERS and set at signup in db.py.
DEMO_AUDIO_SYNCS = 3


def fetch_playlist_videos(playlist_id: str, max_results: int = 20):
    """Return newest videos in a playlist. Each item = {videoId, title, publishedAt}."""
    if not YOUTUBE_API_KEY:
        raise RuntimeError("YOUTUBE_API_KEY not set")

    url = "https://www.googleapis.com/youtube/v3/playlistItems"
    params = {
        "part": "snippet,contentDetails",
        "playlistId": playlist_id,
        "maxResults": max_results,
        "key": YOUTUBE_API_KEY,
    }
    resp = requests.get(url, params=params, timeout=30)
    resp.raise_for_status()
    data = resp.json()

    items = []
    for item in data.get("items", []):
        snippet = item.get("snippet", {})
        content = item.get("contentDetails", {})
        items.append({
            "videoId": content.get("videoId"),
            "title": snippet.get("title"),
            "publishedAt": snippet.get("publishedAt"),
        })

    # playlistItems carries the PLAYLIST ITEM's description, which can be
    # stale or truncated. Fetch the real video descriptions in one batched
    # videos.list call (up to 50 ids) and attach them.
    ids = [i["videoId"] for i in items if i.get("videoId")]
    descs = {}
    durations = {}
    for start in range(0, len(ids), 50):
        chunk = ids[start:start + 50]
        try:
            # contentDetails costs no extra quota on a call already being
            # made, and gives the authoritative video length. A live-recorded
            # VOD can download short and silently succeed - one 91-minute
            # show went out to listeners as 16 minutes on 2026-09-28 - so the
            # length is needed to verify the download.
            vr = requests.get(
                "https://www.googleapis.com/youtube/v3/videos",
                params={"part": "snippet,contentDetails", "id": ",".join(chunk),
                        "key": YOUTUBE_API_KEY},
                timeout=30,
            )
            vr.raise_for_status()
            for v in vr.json().get("items", []):
                descs[v.get("id")] = (v.get("snippet") or {}).get("description") or ""
                iso = (v.get("contentDetails") or {}).get("duration")
                if iso:
                    durations[v.get("id")] = _iso8601_to_seconds(iso)
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning(
                "videos.list metadata fetch failed: %s", e)
    for i in items:
        i["description"] = descs.get(i.get("videoId"), "")
        i["durationSec"] = durations.get(i.get("videoId"))
    return items


def _probe_duration(path):
    """Seconds of audio in a local file, or None if ffprobe cannot tell.

    None means unverifiable, not zero. The caller treats that as a failure
    and retries on the next sync rather than publishing an episode whose
    length it could not confirm.
    """
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "quiet", "-show_entries", "format=duration",
             "-of", "csv=p=0", path],
            capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            return None
        return float((r.stdout or "").strip())
    except Exception:
        return None


# Residential proxy for YouTube downloads. The VM's datacenter IP was
# blocked outright on 2026-11-17 - 1,624 bot-detection failures and zero
# successes in 24 hours - and unlike the September block it did not
# recover on its own. YTDLP_PROXY holds a full proxy URL; without it set,
# downloads go direct and will fail while the IP stays flagged.
YTDLP_PROXY = os.environ.get("YTDLP_PROXY", "")


def _proxy_for_this_download():
    """Proxy URL with a fresh sticky session, or '' when none is configured.

    The session id in the username picks which residential IP the request
    exits from. Randomising it per download spreads traffic across the
    pool rather than funnelling every request through one address, which
    is how the datacenter IP got itself flagged.
    """
    if not YTDLP_PROXY:
        return ""
    import re as _re
    import random as _rand
    return _re.sub(r"-session-\d+-",
                   "-session-%d-" % _rand.randint(10000000, 99999999),
                   YTDLP_PROXY)


def download_audio(video_id: str, out_path: str) -> str:
    """Download a video's audio track using yt-dlp. Returns the path to the audio file."""
    # -x = extract audio, --audio-format mp3, quiet output
    cmd = [
        "yt-dlp",
        "-x",
        "--audio-format", "mp3",
        "--audio-quality", "0",
        "-o", out_path,
        "--no-warnings",
        "--quiet",
    ]
    _proxy = _proxy_for_this_download()
    if _proxy:
        cmd += ["--proxy", _proxy]
    cmd += [
        f"https://www.youtube.com/watch?v={video_id}",
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"yt-dlp failed: {result.stderr}")
    return out_path


# ----------------------------------------------------------------------
# Audio-only ads
# ----------------------------------------------------------------------
# Added 2026-12 to pilot podcast-only ads on State of the State. The ad is
# stitched into the MP3 we upload, so it reaches the podcast feed and never
# the YouTube video. Which episodes get an ad is decided by playlist: a
# customer who wants ads on some episodes creates a second sync config with
# its own playlist and turns the audio ad on for that config only. Keeping a video
# out of both playlists is the customer's job - dedup is per config_id, so a
# video in both would publish twice to the same show (accepted 2026-12-15).
#
# Ads are configured per sync as up to MAX_AUDIO_AD_SLOTS "slots" in
# audio_sync_configs.audio_ad_slots (JSON list). Each slot is
#   {"ad_id": <ads.id>, "position": "pre"|"post"|"mid"|"describe",
#    "playlist_id": <YouTube playlist id or "">, "instruction": <text>}
# A slot's playlist videos publish with that slot's ad; a slot with an empty
# playlist_id applies to the main playlist. Main-playlist videos with no such
# slot publish with no ad. Changed on 2026-12-15 from one ad per sync (the
# first rollout, never used in prod) after Harlan asked for an ad playlist
# inside the same sync and up to 3 different ads. 'mid' = pause nearest the
# middle; 'describe' = the customer's words located via a Whisper transcript
# + Claude.
MAX_AUDIO_AD_SLOTS = 3
AUDIO_AD_POSITIONS = ("pre", "post", "mid", "describe")


def audio_ad_slots(config):
    """The config's valid ad slots, at most MAX_AUDIO_AD_SLOTS, in order."""
    import json as _json
    raw = config.get("audio_ad_slots")
    if not raw:
        return []
    try:
        slots = _json.loads(raw) if isinstance(raw, str) else list(raw)
    except Exception:
        log.warning("cfg=%s: unreadable audio_ad_slots, ignoring", config.get("id"))
        return []
    out = []
    for sl in slots[:MAX_AUDIO_AD_SLOTS]:
        if isinstance(sl, dict) and sl.get("ad_id") and sl.get("position") in AUDIO_AD_POSITIONS:
            out.append(sl)
    return out


def _fetch_ad(conn, ad_id, channel_id, dest_path):
    """Download one Ad Library file to dest_path.

    The channel_id match stops a slot from pulling another customer's ad by
    id. A missing ad (deleted from the library) raises rather than
    publishing without it: a sync that asks for an ad should never go out
    ad-free by accident, and a failure retries next sync like any other.
    """
    row = conn.execute(
        "SELECT gcs_key FROM ads WHERE id=? AND channel_id=?",
        (int(ad_id), channel_id),
    ).fetchone()
    if not row:
        raise RuntimeError(
            f"audio ad {ad_id} is set on this sync but is not in channel "
            f"{channel_id}'s Ad Library")
    # Imported here so configs without ads never need the GCS client.
    import gcs_helper
    gcs_helper.download_file(row["gcs_key"], dest_path)
    return dest_path


def _audio_params(path):
    """(sample_rate, channels) of a file's first audio stream."""
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0",
         "-show_entries", "stream=sample_rate,channels", "-of", "csv=p=0", path],
        capture_output=True, text=True, timeout=60)
    try:
        rate, ch = (r.stdout or "").strip().split(",")[:2]
        return int(rate), int(ch)
    except Exception:
        raise RuntimeError(f"could not read audio params of {os.path.basename(path)}")


def insert_audio_ads(episode_path, out_path, preroll=None, postroll=None,
                     midroll=None, mid_at=None):
    """Write episode_path with optional pre/mid/post-roll ads to out_path (MP3).

    Uses the concat *filter* and re-encodes the whole file rather than
    stream-copying with the concat demuxer. Copy-concat of MP3s leaves the
    first file's Xing/VBR header in place, so players and hosts report the
    wrong duration - and the Spreaker duration log is how we caught the
    2026-09-30 truncation, so it has to stay trustworthy. Ads are
    customer-uploaded at any rate/layout (often video files), so each input
    is resampled to the episode's own rate and channel count first.

    A mid-roll splits the episode at mid_at seconds: the episode is opened
    twice and atrim'd into a head and a tail, with the ad between them.
    """
    if midroll and mid_at is None:
        raise RuntimeError("midroll given without mid_at")
    if not (preroll or postroll or midroll):
        raise RuntimeError("insert_audio_ads called with no ads")
    rate, ch = _audio_params(episode_path)
    layout = "mono" if ch == 1 else "stereo"
    af = f"aresample={rate},aformat=sample_fmts=fltp:channel_layouts={layout}"

    inputs = [episode_path]
    chain = []          # (input index, optional atrim) in play order

    def _add(path):
        inputs.append(path)
        return len(inputs) - 1

    if preroll:
        chain.append((_add(preroll), None))
    if midroll:
        chain.append((0, f"atrim=end={mid_at:.3f}"))
        chain.append((_add(midroll), None))
        chain.append((_add(episode_path), f"atrim=start={mid_at:.3f}"))
    else:
        chain.append((0, None))
    if postroll:
        chain.append((_add(postroll), None))

    args = ["ffmpeg", "-y", "-v", "error"]
    for p in inputs:
        args += ["-i", p]
    parts = []
    for k, (i, trim) in enumerate(chain):
        pre = (trim + ",asetpts=PTS-STARTPTS,") if trim else ""
        parts.append(f"[{i}:a:0]{pre}{af}[a{k}]")
    n = len(chain)
    fc = ";".join(parts) + ";" + "".join(f"[a{k}]" for k in range(n)) + \
        f"concat=n={n}:v=0:a=1[out]"
    # -q:a 0 matches what yt-dlp is asked for (--audio-quality 0).
    args += ["-filter_complex", fc, "-map", "[out]",
             "-c:a", "libmp3lame", "-q:a", "0", out_path]
    r = subprocess.run(args, capture_output=True, text=True, timeout=1800)
    if r.returncode != 0:
        raise RuntimeError(f"ffmpeg ad insert failed: {(r.stderr or '')[-500:]}")

    # Same spirit as the 95% download check: never publish a file whose
    # length we cannot account for.
    want = sum((_probe_duration(p) or 0) for p in (episode_path, preroll, midroll, postroll) if p)
    got = _probe_duration(out_path)
    if not got or abs(got - want) > max(2.0, want * 0.01):
        raise RuntimeError(
            f"ad insert length mismatch: got {got}s, expected ~{want:.1f}s")
    return out_path


def _silences(path, start, end, noise="-35dB", min_len=0.5):
    """(silence_start, silence_end) pairs between start and end seconds."""
    import re as _re
    r = subprocess.run(
        ["ffmpeg", "-v", "info", "-ss", f"{start:.3f}", "-t", f"{end - start:.3f}",
         "-i", path, "-vn", "-af", f"silencedetect=noise={noise}:d={min_len}",
         "-f", "null", "-"],
        capture_output=True, text=True, timeout=600)
    starts = [float(x) for x in _re.findall(r"silence_start: (-?\d+\.?\d*)", r.stderr or "")]
    ends = [float(x) for x in _re.findall(r"silence_end: (\d+\.?\d*)", r.stderr or "")]
    return [(start + a, start + b) for a, b in zip(starts, ends)]


def _snap_to_pause(path, target, before=2.0, after=8.0):
    """Middle of the pause nearest target (searching target-before ..
    target+after), or target itself when there is no pause.

    Cutting mid-word is the thing listeners notice, so even a guessed spot
    gets moved into the nearest gap in speech.
    """
    lo = max(0.0, target - before)
    gaps = _silences(path, lo, target + after)
    if not gaps:
        return target
    mids = [(a + b) / 2.0 for a, b in gaps]
    return min(mids, key=lambda m: abs(m - target))


def auto_mid_position(path, duration):
    """'Choose a spot in the middle for me': the pause closest to the
    halfway point, looking within 10% of the episode either side.

    Falls back to the exact midpoint if the window has no pause at all
    (wall-to-wall music, say) - a slightly rough cut beats holding the
    episode back.
    """
    half = duration / 2.0
    span = max(60.0, duration * 0.10)
    gaps = _silences(path, max(0.0, half - span), min(duration, half + span))
    if not gaps:
        return half
    # Prefer longer pauses a little: a 1.5s gap is more likely a segment
    # break than a breath, at the cost of moving a bit further from centre.
    def score(g):
        a, b = g
        return abs((a + b) / 2.0 - half) - 20.0 * min(b - a, 3.0)
    a, b = min(gaps, key=score)
    return (a + b) / 2.0


def _api_key(name):
    """An API key from the environment, else from Secret Manager.

    The VM's sync env has never held OpenAI/Anthropic keys (checked
    2026-12-15) - only the web app used them, from Secret Manager. Reading
    the same secrets here keeps the keys out of plain-text files on the VM
    (the YouTube key in the unit file is already a known exposure) and means
    a rotation only happens in one place. Uses the REST API through
    google-auth, which google-cloud-storage already installs, so no new
    package. Needs roles/secretmanager.secretAccessor for the VM's service
    account on each secret.
    """
    val = os.environ.get(name)
    if val:
        return val
    import base64
    import google.auth
    from google.auth.transport.requests import AuthorizedSession
    creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    url = ("https://secretmanager.googleapis.com/v1/projects/youtube-podcast-sync-502121/"
           f"secrets/{name}/versions/latest:access")
    r = AuthorizedSession(creds).get(url, timeout=30)
    if not r.ok:
        raise RuntimeError(f"could not read {name} from Secret Manager: {r.status_code} {r.text[:200]}")
    return base64.b64decode(r.json()["payload"]["data"]).decode().strip()


# Transcription for the "describe where" option. Same Whisper settings as
# app.py's /api/transcribe so the two behave alike.
def transcribe_for_placement(path, tmpdir):
    """Timestamped Whisper segments [{start, end, text}] for a whole episode.

    Downmixed to 16 kHz mono 32 kbps and cut into 20-minute chunks: the
    Whisper API rejects files over 25 MB, and a 90-minute episode at
    yt-dlp's quality is ~100 MB.
    """
    from openai import OpenAI
    client = OpenAI(api_key=_api_key("OPENAI_API_KEY"))
    dur = _probe_duration(path) or 0.0
    segs, start, i = [], 0.0, 0
    while start < dur:
        chunk = os.path.join(tmpdir, f"wchunk_{i}.mp3")
        r = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-ss", f"{start:.3f}", "-t", "1200",
             "-i", path, "-vn", "-ac", "1", "-ar", "16000", "-b:a", "32k", chunk],
            capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            raise RuntimeError(f"could not cut audio for transcription: {r.stderr[-300:]}")
        with open(chunk, "rb") as f:
            resp = client.audio.transcriptions.create(
                model="whisper-1", file=f, language="en", temperature=0,
                response_format="verbose_json", timestamp_granularities=["segment"])
        for sg in resp.segments:
            txt = (sg.text or "").strip()
            if txt:
                segs.append({"start": sg.start + start, "end": sg.end + start, "text": txt})
        os.remove(chunk)
        start += 1200.0
        i += 1
    return segs


def _norm(t):
    import re as _re
    return _re.sub(r"[^a-z0-9 ]+", "", (t or "").lower()).strip()


def _find_quote_end(segs, quote):
    """End time of the transcript line(s) containing quote, or None.

    Same reasoning as app.py's _snap_to_quote: models are unreliable at
    turning [MM:SS] into seconds (a six-minute drift was seen on a real
    episode), so the model quotes the words and we look up the time.
    """
    q = _norm(quote)
    if len(q) < 12:
        return None
    lines = [(_norm(s["text"]), s) for s in segs]
    for txt, s in lines:
        if q in txt:
            return float(s["end"])
    for i in range(len(lines)):
        joined = lines[i][0]
        for j in range(i + 1, min(i + 6, len(lines))):
            joined += " " + lines[j][0]
            if q in joined:
                return float(lines[j][1]["end"])
    words = q.split()
    if len(words) >= 5:
        tail = " ".join(words[-5:])
        for txt, s in lines:
            if tail in txt:
                return float(s["end"])
    return None


AD_PLACEMENT_MODEL = os.environ.get("AUTOCLIP_AD_PLACEMENT_MODEL", "claude-opus-5-5")


def describe_position(segs, instruction, conn=None, user_id=None):
    """Seconds where the customer's description says the ad goes, or None.

    Claude reads the timestamped transcript and returns the exact words
    spoken just before the spot ("right after the PrizePicks ad read" ->
    the last sentence of that read). None means it could not find the
    spot in this episode; the caller decides what to do then.
    """
    import json as _json
    import anthropic
    lines = []
    for s in segs:
        m, sec = divmod(int(s["start"]), 60)
        lines.append(f"[{m:02d}:{sec:02d}] {s['text']}")
    prompt = (
        "Below is the timestamped transcript of a podcast episode. The show's "
        "producer wants an audio ad inserted into this episode and described "
        "where it should go:\n\n"
        f"<placement_instruction>\n{instruction}\n</placement_instruction>\n\n"
        "Find the moment in this episode that matches the instruction. Return "
        "the last few words spoken immediately BEFORE the ad should start, "
        "copied exactly from one transcript line (at least 6 words, no "
        "timestamp). If nothing in this episode matches the instruction, set "
        "found to false and leave quote empty - do not guess a different "
        "spot.\n\n<transcript>\n" + "\n".join(lines) + "\n</transcript>")
    client = anthropic.Anthropic(api_key=_api_key("ANTHROPIC_API_KEY"))
    resp = client.messages.create(
        model=AD_PLACEMENT_MODEL,
        max_tokens=16000,
        output_config={
            "effort": "medium",
            "format": {"type": "json_schema", "schema": {
                "type": "object",
                "properties": {
                    "found": {"type": "boolean"},
                    "quote": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "required": ["found", "quote", "reason"],
                "additionalProperties": False,
            }},
        },
        messages=[{"role": "user", "content": prompt}],
    )
    if conn is not None and user_id is not None:
        # costs.record_claude_text prices at Sonnet 5 rates; this call may
        # run on Opus 5.5 ($4/$20 per MTok), so record the real figure.
        try:
            import costs
            u = resp.usage
            costs.record(conn, user_id, "gpt_text",
                         u.input_tokens * 4e-6 + u.output_tokens * 20e-6,
                         quantity=u.input_tokens + u.output_tokens, unit="tok",
                         detail=f"{AD_PLACEMENT_MODEL} ad placement in={u.input_tokens} out={u.output_tokens}")
        except Exception:
            log.warning("ad placement cost record failed", exc_info=True)
    if resp.stop_reason != "end_turn":
        log.warning("ad placement: model stopped with %s", resp.stop_reason)
        return None
    text = next((b.text for b in resp.content if b.type == "text"), "")
    data = _json.loads(text)
    log.info("ad placement: found=%s quote=%r reason=%r",
             data.get("found"), data.get("quote"), data.get("reason"))
    if not data.get("found"):
        return None
    return _find_quote_end(segs, data.get("quote") or "")


# ----------------------------------------------------------------------
# Transistor helpers
# ----------------------------------------------------------------------

def transistor_authorize_upload(api_key: str, filename: str, mime: str = "audio/mpeg"):
    """Get a pre-signed S3 URL from Transistor for uploading the audio file."""
    resp = requests.get(
        "https://api.transistor.fm/v1/episodes/authorize_upload",
        headers={"x-api-key": api_key},
        params={"filename": filename},
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()["data"]["attributes"]


def transistor_upload_file(upload_url: str, file_path: str):
    """PUT the audio file to Transistor's S3 URL."""
    with open(file_path, "rb") as f:
        resp = requests.put(
            upload_url,
            data=f,
            headers={"Content-Type": "audio/mpeg"},
            timeout=600,
        )
    resp.raise_for_status()


def transistor_create_episode(api_key: str, show_id: str, title: str, audio_url: str,
                               description: str = "", publish: bool = True):
    """Create an episode on the given Transistor show.

    Transistor rejects status="published" on create - episodes are always
    created as drafts and published via a separate PATCH call. When
    publish=False the episode is left as a draft (used when the destination
    platform has its own ad system that requires the podcaster to approve ads
    before the episode can go live).
    """
    resp = requests.post(
        "https://api.transistor.fm/v1/episodes",
        headers={"x-api-key": api_key, "Content-Type": "application/json"},
        json={
            "episode": {
                "show_id": show_id,
                "title": title,
                "audio_url": audio_url,
                "description": description,
            }
        },
        timeout=60,
    )
    if not resp.ok:
        import logging
        logging.getLogger(__name__).error(
            f"Transistor rejected episode create: {resp.status_code} {resp.text}")
    resp.raise_for_status()
    episode = resp.json()["data"]
    episode_id = episode["id"]

    if not publish:
        return episode  # left as draft

    pub_resp = requests.patch(
        f"https://api.transistor.fm/v1/episodes/{episode_id}/publish",
        headers={"x-api-key": api_key, "Content-Type": "application/json"},
        json={"episode": {"status": "published"}},
        timeout=60,
    )
    if not pub_resp.ok:
        import logging
        logging.getLogger(__name__).error(
            f"Transistor rejected episode publish: {pub_resp.status_code} {pub_resp.text}")
    pub_resp.raise_for_status()
    return pub_resp.json()["data"]


def buzzsprout_create_episode(api_key: str, podcast_id: str, title: str, audio_path: str,
                               description: str = "", publish: bool = True):
    """Upload audio and create an episode on Buzzsprout in a single call.

    Buzzsprout takes the audio file directly (no separate presigned-upload
    step like Transistor) and a private flag controls draft vs. live -
    private=True keeps it unpublished until the podcaster approves ads in
    their own Buzzsprout dashboard.
    """
    with open(audio_path, "rb") as f:
        resp = requests.post(
            f"https://www.buzzsprout.com/api/{podcast_id}/episodes.json",
            headers={"Authorization": f"Token token={api_key}"},
            data={
                "title": title,
                "description": description,
                "private": "false" if publish else "true",
            },
            files={"audio_file": (os.path.basename(audio_path), f, "audio/mpeg")},
            timeout=600,
        )
    if not resp.ok:
        import logging
        logging.getLogger(__name__).error(
            f"Buzzsprout rejected episode create: {resp.status_code} {resp.text}")
    resp.raise_for_status()
    return resp.json()


def spreaker_create_episode(api_key: str, show_id: str, title: str, audio_path: str,
                            description: str = "", publish: bool = True):
    """Create an episode on Spreaker.

    Two paths, because Spreaker's simple upload API publishes immediately
    and its `hidden` flag means "private", not "draft":

      publish=True  -> single POST to /v2/shows/ID/episodes, goes live
      publish=False -> create a DRAFT, then attach audio to it. The episode
                       stays DRAFT until someone sets published_at, so a
                       monetized show can never go live with an empty slot.
    """
    import logging
    log = logging.getLogger(__name__)
    base = "https://api.spreaker.com/v2"
    headers = {"Authorization": "Bearer " + api_key}
    fname = os.path.basename(audio_path)

    def _episode(resp, what):
        if not resp.ok:
            log.error("Spreaker rejected %s: %s %s", what, resp.status_code, resp.text)
        resp.raise_for_status()
        body = resp.json() or {}
        ep = (body.get("response") or {}).get("episode") or {}
        # Log what Spreaker says it received. The download is verified
        # against YouTube's duration before we get here, but a 72-minute
        # verified download appeared on the feed as 21 minutes on
        # 2026-09-30 - and with the local file and the episode both gone
        # there was no way to tell whether the upload or Spreaker lost it.
        # Spreaker reports duration in milliseconds.
        try:
            _ms = ep.get("duration")
            log.info("Spreaker %s: episode_id=%s reported_duration=%s min (sent %.1f MB)",
                     what, ep.get("episode_id"),
                     ("%.1f" % (_ms / 60000.0)) if _ms else "unknown",
                     os.path.getsize(audio_path) / (1024.0 ** 2))
        except Exception:
            log.warning("could not log Spreaker upload result", exc_info=False)
        return ep

    if publish:
        with open(audio_path, "rb") as f:
            r = requests.post(
                base + "/shows/" + str(show_id) + "/episodes",
                headers=headers,
                data={"title": title, "description": description},
                files={"media_file": (fname, f, "audio/mpeg")},
                timeout=600,
            )
        return _episode(r, "episode create")

    r = requests.post(
        base + "/episodes/drafts",
        headers=headers,
        data={"title": title, "show_id": str(show_id), "description": description},
        timeout=60,
    )
    ep = _episode(r, "draft create")
    eid = ep.get("episode_id")
    if not eid:
        raise RuntimeError("Spreaker draft create returned no episode_id")
    with open(audio_path, "rb") as f:
        r2 = requests.post(
            base + "/episodes/" + str(eid),
            headers=headers,
            files={"media_file": (fname, f, "audio/mpeg")},
            timeout=600,
        )
    return _episode(r2, "draft media upload") or ep


def publish_episode(destination_type: str, api_key: str, show_id: str, title: str,
                     audio_path: str, description: str, publish: bool):
    """Dispatch episode creation to the right platform. Returns the episode id or None.

    Every destination handler must accept and honor `publish` - when False,
    the episode is created but left unpublished, because the destination
    platform requires the podcaster to manually approve platform ads before
    an episode can go live.
    """
    if destination_type == "transistor":
        upload_attrs = transistor_authorize_upload(api_key, f"{os.path.basename(audio_path)}")
        transistor_upload_file(upload_attrs["upload_url"], audio_path)
        ep = transistor_create_episode(
            api_key=api_key, show_id=show_id, title=title,
            audio_url=upload_attrs["audio_url"], description=description, publish=publish,
        )
        return ep.get("id") if ep else None
    elif destination_type == "buzzsprout":
        ep = buzzsprout_create_episode(
            api_key=api_key, podcast_id=show_id, title=title,
            audio_path=audio_path, description=description, publish=publish,
        )
        return ep.get("id") if ep else None
    elif destination_type == "spreaker":
        ep = spreaker_create_episode(
            api_key=api_key, show_id=show_id, title=title,
            audio_path=audio_path, description=description, publish=publish,
        )
        return ep.get("episode_id") if ep else None
    else:
        raise ValueError(f"Unsupported destination_type: {destination_type!r}")


# ----------------------------------------------------------------------
# Main loop
# ----------------------------------------------------------------------

def _record_episode(conn, config_id, video_id, title, episode_id, status, error_message):
    """Upsert one row per (config_id, video_id) in audio_synced_episodes.

    Keeps a single row per video so retries update in place instead of
    accumulating duplicate rows. status is 'success' or 'failed'.
    """
    existing = conn.execute(
        "SELECT id FROM audio_synced_episodes WHERE config_id=? AND youtube_video_id=?",
        (config_id, video_id),
    ).fetchone()
    if existing:
        conn.execute(
            "UPDATE audio_synced_episodes SET youtube_video_title=?, "
            "transistor_episode_id=?, status=?, error_message=?, "
            "synced_at=CURRENT_TIMESTAMP WHERE id=?",
            (title, episode_id, status, error_message, existing["id"]),
        )
    else:
        conn.execute(
            "INSERT INTO audio_synced_episodes "
            "(config_id, youtube_video_id, youtube_video_title, transistor_episode_id, status, error_message) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (config_id, video_id, title, episode_id, status, error_message),
        )


def _episode_description(video: dict, video_id: str) -> str:
    """Episode notes: the real YouTube description, with a source link
    appended. Falls back to just the link when the video has no
    description, so an episode is never published with empty notes.
    """
    desc = ((video or {}).get("description") or "").strip()
    link = f"https://www.youtube.com/watch?v={video_id}"
    if not desc:
        return f"Source: {link}"
    return f"{desc}\n\nSource: {link}"


# ----------------------------------------------------------------------
# Live progress for the Audio page
# ----------------------------------------------------------------------
# Added 2026-12-15 so the Audio page can show a progress bar and ETA while a
# sync runs, above all right after a customer presses Sync Now. Before this the
# only feedback was "Queued, starts within a minute" and then nothing until
# the History list changed, which can be 10+ minutes later.
#
# Where it is stored: the 'running' audio_sync_runs row's error_message, as
# JSON prefixed with PROGRESS_PREFIX. Not a new column because the app's DB
# user can't ALTER tables (same reason Sync Now queues a runs row, see
# run_pending_requests), and nothing reads error_message on a running row.
# Every way a run ends overwrites it: success clears it, error/cap/trial-ended
# write their own message. A run killed mid-sync leaves the JSON behind on a
# row stuck at 'running'; the app ignores progress older than
# STALE_PROGRESS_SECONDS (app.py) for exactly that case.
#
# Why its own connection: process_config's connection keeps a transaction
# open between commits (the cost rows and the episode record commit together
# after each publish), so an UPDATE on it would stay invisible to the web app
# until the episode finished, and committing it early would commit those
# half-done rows too. The second connection autocommits each write.
#
# It must never break or stall a sync. Every write is wrapped and swallowed,
# the first failure turns progress off for the rest of the run, and on
# Postgres the connection gets a 2s lock_timeout: if the main connection ever
# held an uncommitted write on the run row, a plain UPDATE here would wait for
# it forever, and since both run in one thread that would hang the sync.
PROGRESS_PREFIX = "progress:"


def _never_raises(fn):
    """Progress is cosmetic. A bug in it must not reach process_config: an
    exception from end_episode(True) would land in the per-episode except and
    record an episode that was just published as failed, which the next sync
    would then publish again."""
    def wrapper(self, *a, **k):
        try:
            return fn(self, *a, **k)
        except Exception as e:
            self.enabled = False
            log.warning(f"[cfg={self.config_id}] progress bug, updates off: {e}")
    return wrapper


class SyncProgress:
    def __init__(self, run_id, config_id):
        self.run_id = run_id
        self.config_id = config_id
        self.conn = None
        self.enabled = run_id is not None
        self.state = {
            "v": 1,
            "stage": "checking",      # checking (playlist) | syncing
            "total": None,            # episodes this run will try
            "done": 0,                # finished, success or failed
            "published": 0,
            "failed": 0,
            "current": None,          # {"title", "index", "step", "audio_sec"}
            "remaining_audio_sec": None,
            "ep_seconds": [],         # wall time of each finished episode
            "ep_audio_sec": [],       # source length of each finished episode
            "ep_started": None,       # unix time the current episode began
            "updated": None,          # unix time of this write
        }

    @_never_raises
    def _write(self):
        if not self.enabled:
            return
        import time
        self.state["updated"] = time.time()
        try:
            if self.conn is None:
                import db as _db
                self.conn = _db.get_conn()
                if _db.is_postgres():
                    self.conn.execute("SET lock_timeout = '2s'")
                    self.conn.execute("SET statement_timeout = '5s'")
                    self.conn.commit()
            self.conn.execute(
                "UPDATE audio_sync_runs SET error_message=? "
                "WHERE id=? AND status='running'",
                (PROGRESS_PREFIX + json.dumps(self.state), self.run_id),
            )
            self.conn.commit()
        except Exception as e:
            self.enabled = False
            log.warning(f"[cfg={self.config_id}] progress updates off for this run: {e}")
            self.close()

    @_never_raises
    def found(self, videos):
        self.state["stage"] = "syncing"
        self.state["total"] = len(videos)
        self.state["remaining_audio_sec"] = sum(int(v.get("durationSec") or 0) for v in videos)
        self._write()

    @_never_raises
    def start_episode(self, index, video):
        import time
        self.state["current"] = {
            "title": (video.get("title") or "")[:200],
            "index": index,
            "step": "downloading",
            "audio_sec": int(video.get("durationSec") or 0),
        }
        self.state["ep_started"] = time.time()
        self._write()

    @_never_raises
    def step(self, name):
        if self.state["current"]:
            self.state["current"]["step"] = name
            self._write()

    @_never_raises
    def end_episode(self, ok):
        import time
        cur = self.state["current"] or {}
        if self.state["ep_started"]:
            self.state["ep_seconds"].append(round(time.time() - self.state["ep_started"], 1))
            self.state["ep_audio_sec"].append(cur.get("audio_sec") or 0)
        if self.state["remaining_audio_sec"] is not None:
            self.state["remaining_audio_sec"] = max(
                0, self.state["remaining_audio_sec"] - (cur.get("audio_sec") or 0))
        self.state["done"] += 1
        self.state["published" if ok else "failed"] += 1
        self.state["current"] = None
        self.state["ep_started"] = None
        self._write()

    @_never_raises
    def close(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = None


def process_config(conn, config: dict) -> int:
    """Process one sync config. Returns number of episodes synced."""
    config_id = config["id"]
    user_id = config["user_id"]
    name = config["name"]

    log.info(f"[cfg={config_id} {name}] Starting sync")

    # Start run record
    import db as _db
    _run_sql = "INSERT INTO audio_sync_runs (config_id, status) VALUES (?, 'running')"
    if _db.is_postgres():
        run_id = conn.insert_returning_id(_run_sql, (config_id,))
    else:
        run_id = conn.execute(_run_sql, (config_id,)).lastrowid
    conn.commit()

    progress = SyncProgress(run_id, config_id)
    synced_count = 0
    try:
        # Check user's monthly cap
        user_row = conn.execute(
            "SELECT audio_monthly_cap FROM users WHERE id=?", (user_id,)
        ).fetchone()
        cap = user_row["audio_monthly_cap"] if user_row else None
        period = current_period()

        # Get current usage
        usage_row = conn.execute(
            "SELECT audio_episodes FROM usage_monthly WHERE user_id=? AND period=?",
            (user_id, period),
        ).fetchone()
        used = usage_row["audio_episodes"] if usage_row else 0

        # Demo users (new signups go straight to demo since Dec 2026) get
        # DEMO_AUDIO_SYNCS episodes for the whole trial, not per month. The
        # monthly cap alone would let a trial that straddles a month boundary
        # sync twice the allowance, and nothing here ever checked trial
        # expiry, so a demo user would have kept getting 3 a month forever.
        is_demo = False
        demo_row = conn.execute(
            "SELECT audio_tier, CASE WHEN trial_expires_at IS NOT NULL "
            "AND trial_expires_at < CURRENT_TIMESTAMP THEN 1 ELSE 0 END AS trial_over "
            "FROM users WHERE id=?", (user_id,)
        ).fetchone()
        if demo_row and demo_row["audio_tier"] == "demo":
            is_demo = True
            if demo_row["trial_over"]:
                log.warning(f"[cfg={config_id}] User {user_id} demo trial has ended. Skipping.")
                conn.execute(
                    "UPDATE audio_sync_runs SET finished_at=CURRENT_TIMESTAMP, status='success', "
                    "episodes_synced=0, error_message='demo trial ended' WHERE id=?",
                    (run_id,),
                )
                conn.commit()
                return 0
            total_row = conn.execute(
                "SELECT COALESCE(SUM(audio_episodes), 0) AS n FROM usage_monthly WHERE user_id=?",
                (user_id,),
            ).fetchone()
            used = int(total_row["n"] or 0)
            cap = DEMO_AUDIO_SYNCS

        if cap is not None and used >= cap:
            log.warning(f"[cfg={config_id}] User {user_id} hit audio cap ({used}/{cap}). Skipping.")
            conn.execute(
                "UPDATE audio_sync_runs SET finished_at=CURRENT_TIMESTAMP, status='success', "
                "episodes_synced=0, error_message='monthly cap reached' WHERE id=?",
                (run_id,),
            )
            conn.commit()
            return 0

        # Fetch playlist items
        videos = fetch_playlist_videos(config["source_playlist_id"])
        log.info(f"[cfg={config_id}] Found {len(videos)} videos in playlist")

        # Ad playlists (see audio_ad_slots). All of them feed this one config,
        # so the already-synced check below means a video in several
        # playlists still publishes exactly once: with the first matching
        # slot's ad, ad playlists ahead of the main playlist. A video already
        # published without an ad is not re-published if it's added to an ad
        # playlist later.
        _slots = audio_ad_slots(config)
        slot_for_video = {}
        main_slot = next((sl for sl in _slots if not (sl.get("playlist_id") or "").strip()), None)
        _seen = {v["videoId"] for v in videos}
        for sl in _slots:
            _pl = (sl.get("playlist_id") or "").strip()
            if not _pl:
                continue
            if _pl == config["source_playlist_id"]:
                # Same as the main playlist: treat as the main-playlist slot.
                main_slot = main_slot or sl
                continue
            _adv = fetch_playlist_videos(_pl)
            log.info(f"[cfg={config_id}] Found {len(_adv)} videos in ad playlist {_pl}")
            for v in _adv:
                if v.get("videoId") and v["videoId"] not in slot_for_video:
                    slot_for_video[v["videoId"]] = sl
                if v.get("videoId") and v["videoId"] not in _seen:
                    videos.append(v)
                    _seen.add(v["videoId"])
        if slot_for_video:
            # Keep newest-first across all lists: the demo cap below keeps
            # the head of the list, and the loop reverses it to run oldest-first.
            videos.sort(key=lambda v: v.get("publishedAt") or "", reverse=True)

        # Filter to those not yet synced for this config
        already = {
            r["youtube_video_id"]
            for r in conn.execute(
                "SELECT youtube_video_id FROM audio_synced_episodes "
                "WHERE config_id=? AND status='success'",
                (config_id,),
            )
        }
        new_videos = [v for v in videos if v["videoId"] not in already]

        # A deleted video never comes back, but it stays in the playlist and
        # was being retried every hour indefinitely - three were, for days.
        # That is pointless load on an IP YouTube already rate-limits.
        # YouTube labels these "Deleted video" in the playlist itself, which
        # is the reliable signal: yt-dlp only reports "Video unavailable",
        # which can also mean a video that is still processing.
        # "Private video" is deliberately NOT skipped - a creator who
        # publishes private and flips to public later needs the retry.
        _deleted = [v for v in new_videos if (v.get("title") or "") == "Deleted video"]
        if _deleted:
            log.info(f"[cfg={config_id}] skipping {len(_deleted)} deleted video(s): "
                     + ", ".join(v["videoId"] for v in _deleted))
            new_videos = [v for v in new_videos if (v.get("title") or "") != "Deleted video"]

        log.info(f"[cfg={config_id}] {len(new_videos)} new videos to sync")

        # A demo user's first sync sees up to 20 unsynced videos, and the loop
        # below runs oldest-first, so the cap would spend all 3 demo episodes on
        # the oldest ones. Keep the top of the playlist instead: newest, as long
        # as the playlist is ordered newest-first (the Audio page asks for that).
        if is_demo:
            _remaining = max(0, cap - used)
            if len(new_videos) > _remaining:
                log.info(f"[cfg={config_id}] demo: keeping the {_remaining} newest of "
                         f"{len(new_videos)} new videos")
                new_videos = new_videos[:_remaining]

        # Process oldest-first so podcast order is chronological
        new_videos.reverse()
        progress.found(new_videos)

        for _ep_index, v in enumerate(new_videos, 1):
            # Re-check cap before each episode
            if cap is not None and (used + synced_count) >= cap:
                log.warning(f"[cfg={config_id}] Cap reached mid-run. Stopping.")
                break

            video_id = v["videoId"]
            title = v["title"] or "Untitled episode"
            log.info(f"[cfg={config_id}]   syncing {video_id} - {title!r}")
            progress.start_episode(_ep_index, v)

            try:
                with tempfile.TemporaryDirectory() as tmpdir:
                    out_template = os.path.join(tmpdir, f"{video_id}.%(ext)s")
                    download_audio(video_id, out_template)
                    # yt-dlp resolves the actual extension; find the mp3
                    mp3_path = os.path.join(tmpdir, f"{video_id}.mp3")
                    if not os.path.exists(mp3_path):
                        # yt-dlp may have written a different extension; grab whatever's in the dir
                        candidates = list(Path(tmpdir).iterdir())
                        if not candidates:
                            raise RuntimeError("yt-dlp produced no output file")
                        mp3_path = str(candidates[0])

                    # Verify the download is the whole show. A live-recorded
                    # VOD can come back truncated with yt-dlp still exiting 0:
                    # a 91-minute episode went out to every feed as 16 minutes
                    # on 2026-09-28. Raising marks the episode failed, and
                    # because dedup only skips status='success' rows the next
                    # hourly sync retries it. Nothing unverified is published -
                    # an episode an hour late beats a truncated one.
                    progress.step("checking_length")
                    _want = v.get("durationSec")
                    _got = _probe_duration(mp3_path)
                    if not _want:
                        raise RuntimeError(
                            "YouTube returned no duration for this video, so the "
                            "download cannot be verified. Will retry next sync.")
                    if _got is None:
                        raise RuntimeError(
                            "could not measure the downloaded audio, so its length "
                            "is unverified. Will retry next sync.")
                    if _got < _want * 0.95:
                        raise RuntimeError(
                            f"truncated download: got {_got/60:.1f} min of "
                            f"{_want/60:.1f} min ({_got/_want*100:.0f}%). "
                            f"Will retry next sync.")
                    log.info(f"[cfg={config_id}]   {video_id}: length OK "
                             f"({_got/60:.1f}/{_want/60:.1f} min)")

                    # Audio-only ads (see insert_audio_ads). Runs after the
                    # length check so that check still measures the raw
                    # YouTube download, not download + ads.
                    _slot = slot_for_video.get(video_id) or main_slot
                    _pos = _slot.get("position") if _slot else None
                    if _pos in AUDIO_AD_POSITIONS:
                        progress.step("adding_ad")
                        _ad = _fetch_ad(conn, _slot["ad_id"], config.get("channel_id"),
                                        os.path.join(tmpdir, "audio_ad"))
                        _with_ads = os.path.join(tmpdir, f"{video_id}_ads.mp3")
                        _mid_at = None
                        if _pos == "describe":
                            _instr = (_slot.get("instruction") or "").strip()
                            _target = None
                            if _instr:
                                _segs = transcribe_for_placement(mp3_path, tmpdir)
                                try:
                                    import costs
                                    costs.record_whisper(conn, user_id, _got / 60.0,
                                                             detail="whisper-1 ad placement")
                                except Exception:
                                    log.warning("whisper cost record failed", exc_info=True)
                                _target = describe_position(_segs, _instr, conn, user_id)
                            if _target is not None:
                                _mid_at = _snap_to_pause(mp3_path, _target)
                                log.info(f"[cfg={config_id}]   {video_id}: described spot "
                                         f"found at {_target/60:.2f} min, cut at {_mid_at/60:.2f}")
                            else:
                                # The described moment is not in this episode (no
                                # PrizePicks read this week, say). Falling back to
                                # the middle keeps the episode on schedule and the
                                # ad sold; failing would re-download, re-transcribe
                                # and re-bill every hour for an episode that will
                                # never match. Decided 2026-12-15; revisit if
                                # customers would rather skip the ad.
                                log.warning(f"[cfg={config_id}]   {video_id}: described ad "
                                            f"spot not found; using auto mid-roll")
                                _mid_at = auto_mid_position(mp3_path, _got)
                        elif _pos == "mid":
                            _mid_at = auto_mid_position(mp3_path, _got)
                        insert_audio_ads(mp3_path, _with_ads,
                                         preroll=_ad if _pos == "pre" else None,
                                         postroll=_ad if _pos == "post" else None,
                                         midroll=_ad if _mid_at is not None else None,
                                         mid_at=_mid_at)
                        log.info(f"[cfg={config_id}]   {video_id}: audio ad {_slot['ad_id']} inserted "
                                 f"({_pos}"
                                 + (f" at {_mid_at/60:.2f} min" if _mid_at is not None else "")
                                 + f", {_probe_duration(_with_ads)/60:.1f} min total)")
                        mp3_path = _with_ads

                    # has_platform_ads: some destinations (Buzzsprout,
                    # Simplecast) require the podcaster to manually approve
                    # ads in their own dashboard before an episode can go
                    # live - the API cannot do this. When set, episodes are
                    # created but left as drafts.
                    should_publish = not config.get("has_platform_ads")
                    progress.step("uploading")
                    episode_id = publish_episode(
                        destination_type=config.get("destination_type", "transistor"),
                        api_key=config["destination_api_key"],
                        show_id=config["destination_show_id"],
                        title=title,
                        audio_path=mp3_path,
                        description=_episode_description(v, video_id),
                        publish=should_publish,
                    )
                    if not should_publish:
                        log.info(f"[cfg={config_id}]   created as DRAFT - ads need approval in destination dashboard")

                # Record success (upsert: one row per config+video)
                _record_episode(conn, config_id, video_id, title, episode_id, 'success', None)
                # Bump usage
                conn.execute(
                    "INSERT INTO usage_monthly (user_id, period, audio_episodes) VALUES (?, ?, 1) "
                    "ON CONFLICT(user_id, period) DO UPDATE SET audio_episodes = usage_monthly.audio_episodes + 1",
                    (user_id, period),
                )
                conn.commit()
                synced_count += 1
                progress.end_episode(True)

            except Exception as ep_err:
                log.error(f"[cfg={config_id}]   FAILED {video_id}: {ep_err}", exc_info=True)
                try:
                    _record_episode(conn, config_id, video_id, title, None, 'failed', str(ep_err)[:1000])
                    conn.commit()
                except Exception as rec_err:
                    log.error(f"[cfg={config_id}]   could not record failure for {video_id}: {rec_err}")
                    # Reset the connection so the next episode can be recorded.
                    try:
                        conn.rollback()
                    except Exception as rb_err:
                        log.error(f"[cfg={config_id}]   rollback failed: {rb_err}")
                progress.end_episode(False)
                # Continue with next episode - don't let one bad video stop the config

        # Mark run success. error_message=NULL clears the live progress JSON
        # (see SyncProgress). The progress connection is closed first so it
        # can't be holding anything on this row.
        progress.close()
        conn.execute(
            "UPDATE audio_sync_runs SET finished_at=CURRENT_TIMESTAMP, status='success', "
            "episodes_synced=?, error_message=NULL WHERE id=?",
            (synced_count, run_id),
        )
        conn.execute(
            "UPDATE audio_sync_configs SET last_synced_at=CURRENT_TIMESTAMP WHERE id=?",
            (config_id,),
        )
        conn.commit()
        log.info(f"[cfg={config_id}] Done. Synced {synced_count} episodes.")

    except Exception as e:
        progress.close()
        log.error(f"[cfg={config_id}] Sync failed entirely: {e}", exc_info=True)
        # Clear any aborted transaction so the status write below can run.
        try:
            conn.rollback()
        except Exception as rb_err:
            log.error(f"[cfg={config_id}] rollback failed: {rb_err}")
        conn.execute(
            "UPDATE audio_sync_runs SET finished_at=CURRENT_TIMESTAMP, status='error', "
            "episodes_synced=?, error_message=? WHERE id=?",
            (synced_count, str(e)[:500], run_id),
        )
        conn.commit()
    finally:
        progress.close()

    return synced_count


# ----------------------------------------------------------------------
# Sync Now queue
# ----------------------------------------------------------------------
# Why this exists: the Sync Now button used to Popen this script from the web
# app. That only worked while the web app ran on the VM. After the Sep 3 2026
# Cloud Run cutover the web container had none of the VM paths, the subprocess
# died instantly, and because output went to DEVNULL and only Popen() was
# checked, the button returned success and did nothing for three months.
#
# Now the web app only inserts an audio_sync_runs row with status='requested'
# (not a new column: the app's DB user can't ALTER tables, see app.py), and a
# one-minute systemd timer on the VM (autoclip-sync-now.timer) runs this
# script with --pending-requests to pick those up. The VM is the only place
# that has the residential proxy, yt-dlp and Deno, so the work has to run here.

LOCK_PATH = LOG_DIR / "sync.lock"


def _take_run_lock(blocking: bool):
    """Serialise every run of this script on the VM.

    Two overlapping runs on the same config both read "what's already synced"
    before either writes, so both would download and publish the same video:
    duplicate episodes on a customer's podcast feed. Before the queue there was
    only one unit, and systemd never starts a oneshot twice, so this was never
    needed. The hourly unit and the Sync Now unit are two units, so it is now.

    The hourly run waits (blocking=True). The Sync Now poller does not: if the
    hourly run holds the lock it exits, leaves the request queued, and the next
    poll a minute later tries again.
    """
    import fcntl
    fh = open(LOCK_PATH, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
    except BlockingIOError:
        fh.close()
        return None
    return fh  # keep a reference: closing the file releases the lock


def run_pending_requests():
    """Process configs whose Sync Now button was pressed. Called every minute."""
    conn = get_db()
    pending = conn.execute(
        "SELECT config_id, MIN(started_at) AS requested_at FROM audio_sync_runs "
        "WHERE status = 'requested' GROUP BY config_id ORDER BY requested_at"
    ).fetchall()
    if not pending:
        # Silent on purpose: this runs 1,440 times a day and an empty poll
        # would otherwise bury the real sync logs in journald.
        conn.close()
        return

    lock = _take_run_lock(blocking=False)
    if lock is None:
        log.warning(f"Sync Now: {len(pending)} request(s) waiting; another sync "
                    "holds the lock. Will retry next minute.")
        conn.close()
        return

    if not YOUTUBE_API_KEY:
        log.error("YOUTUBE_API_KEY environment variable is not set. Aborting.")
        conn.close()
        sys.exit(1)

    try:
        for row in pending:
            config_id = row["config_id"]
            # Claim before running: clearing the flag first means a crash
            # mid-sync drops the request rather than retrying it every minute
            # forever. A dropped request costs nothing, the hourly run still
            # covers the config.
            # The request row is closed as 'picked_up'; process_config writes
            # its own 'running' row for the actual sync.
            claimed = conn.execute(
                "UPDATE audio_sync_runs SET status = 'picked_up', "
                "finished_at = CURRENT_TIMESTAMP "
                "WHERE config_id = ? AND status = 'requested'",
                (config_id,),
            ).rowcount
            conn.commit()
            if not claimed:
                continue
            cfg_row = conn.execute(
                "SELECT c.*, u.has_audio FROM audio_sync_configs c "
                "JOIN users u ON u.id = c.user_id "
                "WHERE c.is_active = 1 AND u.has_audio = 1 AND c.id = ?",
                (config_id,),
            ).fetchone()
            if not cfg_row:
                log.warning(f"Sync Now: config {config_id} is inactive or its "
                            "user has no audio entitlement. Request dropped.")
                continue
            log.warning(f"Sync Now: running requested sync for config {config_id}")
            try:
                process_config(conn, dict(cfg_row))
            except Exception as e:
                log.error(f"Sync Now: unhandled error on config {config_id}: {e}",
                          exc_info=True)
                try:
                    conn.rollback()
                except Exception as rb_err:
                    log.error(f"rollback failed after config {config_id}: {rb_err}")
    finally:
        conn.close()
        lock.close()


def main():
    if '--pending-requests' in sys.argv:
        run_pending_requests()
        return

    # Wait for any Sync Now run in progress rather than overlapping it.
    _lock = _take_run_lock(blocking=True)

    log.info("=" * 60)
    log.info(f"AutoClip audio sync starting @ {datetime.now().isoformat()}")
    log.info("=" * 60)

    if not YOUTUBE_API_KEY:
        log.error("YOUTUBE_API_KEY environment variable is not set. Aborting.")
        sys.exit(1)

    conn = get_db()

    # Optional single-config scoping for the Sync Now button.
    only_config_id = None
    if '--config-id' in sys.argv:
        try:
            only_config_id = int(sys.argv[sys.argv.index('--config-id') + 1])
        except (ValueError, IndexError):
            log.error("--config-id requires an integer argument. Aborting.")
            sys.exit(1)
    if only_config_id is not None:
        active = conn.execute(
            "SELECT c.*, u.has_audio FROM audio_sync_configs c "
            "JOIN users u ON u.id = c.user_id "
            "WHERE c.is_active = 1 AND u.has_audio = 1 AND c.id = ?",
            (only_config_id,),
        ).fetchall()
    else:
        active = conn.execute(
            "SELECT c.*, u.has_audio FROM audio_sync_configs c "
            "JOIN users u ON u.id = c.user_id "
            "WHERE c.is_active = 1 AND u.has_audio = 1"
        ).fetchall()
    log.info(f"Found {len(active)} active configs (users with audio entitlement).")

    total = 0
    for cfg_row in active:
        cfg = dict(cfg_row)
        try:
            total += process_config(conn, cfg)
        except Exception as e:
            log.error(f"Unhandled error on config {cfg.get('id')}: {e}", exc_info=True)
            # Postgres aborts the whole transaction on any failed statement.
            # Without this rollback the connection is unusable and every
            # remaining config fails with InFailedSqlTransaction.
            try:
                conn.rollback()
            except Exception as rb_err:
                log.error(f"rollback failed after config {cfg.get('id')}: {rb_err}")

    log.info(f"Sync complete. Total episodes synced across all configs: {total}")
    conn.close()


if __name__ == "__main__":
    main()
