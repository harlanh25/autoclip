#!/usr/bin/env python3
"""
CFB Clip Studio
A content production pipeline for College Football Addiction.
Upload a live show, clip segments, add ads, generate titles/descriptions, upload to YouTube.
"""

import os
import time
import json
import uuid
import subprocess
from pathlib import Path
import re
import gcs_storage
import tempfile
import gcs_helper
import plans
import costs
from flask import Flask, render_template, request, jsonify, send_from_directory, redirect, url_for
from openai import OpenAI
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
import google.auth.transport.requests
import db as autoclip_db


def _recent_cutoff_30min():
    """SQL literal for 'thirty minutes ago', per backend."""
    if autoclip_db.is_postgres():
        return "NOW() - INTERVAL '30 minutes'"
    return "datetime('now', '-30 minutes')"

import auth as autoclip_auth
from flask import session as flask_session

app = Flask(__name__)

# Cloud Run terminates TLS at its front end and forwards to the container over
# plain HTTP, so Flask sees http:// in request.url. oauthlib then refuses the
# token exchange with (insecure_transport) OAuth 2 MUST utilize https. Trusting
# one hop of X-Forwarded-* fixes request.url for the whole app, not just OAuth.
# One hop only: on Cloud Run every request passes through Google's front end,
# so a client cannot spoof these headers past it.
from werkzeug.middleware.proxy_fix import ProxyFix as _ProxyFix
app.wsgi_app = _ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

# --- Multi-tenant additions ---
app.secret_key = os.environ.get('AUTOCLIP_SECRET_KEY', 'dev-key-CHANGE-IN-PROD')
app.config['SESSION_COOKIE_SECURE'] = True
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['PERMANENT_SESSION_LIFETIME'] = 60 * 60 * 24 * 30  # 30 days
autoclip_db.init_app(app)
app.register_blueprint(autoclip_auth.bp)


PUBLIC_PATH_PREFIXES = ('/static/', '/login', '/logout', '/auth/', '/pending-approval')
PUBLIC_EXACT_PATHS = {'/', '/pricing', '/privacy', '/terms'}

@app.before_request
def _enforce_auth_globally():
    from flask import request as _rq, redirect as _rd, url_for as _uf, jsonify as _jf
    path = _rq.path
    if path in PUBLIC_EXACT_PATHS:
        return
    if any(path.startswith(p) for p in PUBLIC_PATH_PREFIXES):
        return
    # Worker callbacks use X-Worker-Secret auth, not session cookies
    if path.startswith('/api/publish_jobs/') and (
            path.endswith('/worker_update') or path.endswith('/finish')):
        return
    # Stripe webhooks come from Stripe's servers - authenticated by signature
    if path == '/api/stripe/webhook':
        return
    user = autoclip_auth.get_current_user()
    if not user:
        if path.startswith('/api/'):
            return _jf({'error': 'not authenticated'}), 401
        return _rd(_uf('auth.login'))
    if not user['is_approved']:
        if path.startswith('/api/'):
            return _jf({'error': 'pending approval'}), 403
        return _rd(_uf('auth.pending_approval'))


# __TRIAL_UI_V1__
TRIAL_GATE_EXEMPT_EXACT = {'/pricing', '/account', '/logout', '/login', '/favicon.ico'}
TRIAL_GATE_EXEMPT_PREFIX = ('/static/', '/auth/', '/api/admin/', '/api/stripe/', '/api/checkout/', '/api/billing_portal')


# GCS lifecycle deletes clips/ and uploads/ at 30 days, composed/ at 7.
# Nothing in the app knew that, so an expired session still rendered a video
# tag pointing at a deleted object - a broken player with no explanation.
CLIP_RETENTION_DAYS = 30
def clip_expiry(segment):
    """Return (is_expired, days_left) for a segment's clip.

    Age comes from clip_version, the unix timestamp written at both cut sites,
    so this costs nothing per request. days_left is None when unknown.
    """
    cv = (segment or {}).get('clip_version')
    if not cv:
        return (False, None)
    try:
        age_days = (time.time() - float(cv)) / 86400.0
    except (TypeError, ValueError):
        return (False, None)
    left = CLIP_RETENTION_DAYS - age_days
    return (left <= 0, int(left) if left > 0 else 0)
@app.template_filter('clip_expired')
def _tf_clip_expired(segment):
    return clip_expiry(segment)[0]
@app.template_filter('clip_days_left')
def _tf_clip_days_left(segment):
    return clip_expiry(segment)[1]
@app.context_processor
def _inject_current_user():
    """Make `current_user` available in every template. Never raises.

    _nav.html keys the signed-in state off current_user, but it was only
    passed by routes that happened to remember, so pages like /clips showed
    a Sign in link to authenticated users.
    """
    try:
        return {'current_user': autoclip_auth.get_current_user()}
    except Exception:
        return {'current_user': None}
@app.context_processor
def _inject_trial_context():
    """Make `trial` available in every template. Never raises."""
    try:
        import plans as _plans
        u = autoclip_auth.get_current_user()
        if not u:
            return {'trial': {'authed': False}}
        try:
            _db = autoclip_db.get_db()
        except Exception:
            _db = None
        return {'trial': _plans.usage_context(u, _db)}
    except Exception:
        return {'trial': {'authed': False}}


@app.before_request
def _gate_expired_trials():
    """Hard gate: expired demo users get the upgrade wall."""
    from flask import request as _rq, jsonify as _jf
    path = _rq.path
    if path in PUBLIC_EXACT_PATHS or path in TRIAL_GATE_EXEMPT_EXACT:
        return
    if any(path.startswith(p) for p in PUBLIC_PATH_PREFIXES):
        return
    if any(path.startswith(p) for p in TRIAL_GATE_EXEMPT_PREFIX):
        return
    if path.startswith('/api/publish_jobs/') and (
            path.endswith('/worker_update') or path.endswith('/finish')):
        return
    try:
        import plans as _plans
        u = autoclip_auth.get_current_user()
        if not u or u.get('role') == 'admin':
            return
        if not _plans.video_trial_state(u)['expired']:
            return
        if path.startswith('/api/'):
            return _jf({'error': 'Your free trial has ended. Please upgrade to continue.',
                        'upgrade_url': '/pricing'}), 402
        return render_template('trial_expired.html'), 402
    except Exception:
        return  # never lock anyone out on an internal error


def _user_can_access_session(user, session):
    """Admin, the session's owner, or anyone granted its channel.

    Channel access is included so a co-host granted a channel (TJ on the
    founder channels) keeps working on sessions someone else uploaded.
    Sessions with neither an owner nor a channel predate multi-tenancy and
    are admin-only.
    """
    if not user or not session:
        return False
    if user.get('role') == 'admin':
        return True
    owner = session.get('owner_user_id')
    if owner is not None and str(owner) == str(user['id']):
        return True
    yt = session.get('channel_youtube_id')
    if yt and autoclip_db.user_has_channel_access_by_yt_id(user['id'], yt):
        return True
    return False


@app.before_request
def _enforce_session_ownership():
    """Every route with <session_id> in its URL is limited to people allowed
    on that session.

    Until Dec 2026 load_session() was a plain lookup and none of the session
    routes (studio, clips, transcribe, detect_segments, execute_all, ...)
    checked who was asking. Any approved user who saw a session id in a URL
    could read its transcript or start paid Whisper/GPT/image work on it.
    Done here, once, so a new session route can't forget it.

    Answers 404 rather than 403 so ids of other people's sessions can't be
    confirmed by probing. Runs after _enforce_auth_globally, so the user is
    signed in by now.
    """
    from flask import request as _rq, jsonify as _jf
    sid = (_rq.view_args or {}).get('session_id')
    if not sid:
        return
    user = autoclip_auth.get_current_user()
    if not user:
        return  # the auth gate already handled this
    session = load_session(sid)
    if session is None:
        return  # let the route return its own not-found
    if _user_can_access_session(user, session):
        return
    app.logger.warning(f'session access denied: user {user["id"]} -> session {sid} ({_rq.path})')
    if _rq.path.startswith('/api/'):
        return _jf({'error': 'Session not found'}), 404
    return "Session not found", 404



# __STRIPE_BP__
try:
    import stripe_integration
    app.register_blueprint(stripe_integration.bp)
    app.logger.info('stripe blueprint registered')
except Exception as _e:
    app.logger.error('stripe blueprint NOT registered: %s', _e)

# --- End multi-tenant additions ---

app.config['MAX_CONTENT_LENGTH'] = 10 * 1024 * 1024 * 1024  # 10GB max upload

# ─────────────────────────────────────────
#  CONFIGURATION
# ─────────────────────────────────────────
OPENAI_API_KEY   = os.environ.get("OPENAI_API_KEY", "")
if not OPENAI_API_KEY:
    raise RuntimeError("OPENAI_API_KEY environment variable not set — configure it in systemd unit or /etc/environment")
# gpt-image-1 is removed from the OpenAI API on 2026-10-23.
# gpt-image-2 at 1536x1024/high is ~1.9x slower (95s vs 51s) but clearly
# better, especially at rendering text. ~$0.165/image.
# Note: gpt-image-2 rejects input_fidelity - it always uses high fidelity.
# Founder/admin accounts excluded from revenue totals by default -
# they pay nothing, so counting their tier as revenue would be fiction.
ADMIN_USER_IDS = {1, 2}
IMAGE_MODEL = os.environ.get('AUTOCLIP_IMAGE_MODEL', 'gpt-image-2')

BASE_DIR         = Path(__file__).parent
UPLOAD_DIR       = BASE_DIR / "static" / "uploads"
ADS_DIR          = BASE_DIR / "static" / "ads"
THUMBS_DIR       = BASE_DIR / "static" / "thumbnails"
CLIPS_DIR        = BASE_DIR / "static" / "clips"
SESSIONS_DIR     = BASE_DIR / "sessions"

for d in [UPLOAD_DIR, ADS_DIR, THUMBS_DIR, CLIPS_DIR, SESSIONS_DIR]:
    d.mkdir(parents=True, exist_ok=True)

client = OpenAI(api_key=OPENAI_API_KEY)
# --- Anthropic (segment detection) ---
# Lazy + fail-soft: a missing key or SDK must not stop the app from booting.
# detect_segments falls back to gpt-4o when this is None.
ANTHROPIC_API_KEY = os.environ.get('ANTHROPIC_API_KEY', '')
SEGMENT_MODEL = os.environ.get('AUTOCLIP_SEGMENT_MODEL', 'claude-sonnet-5')
anthropic_client = None
if ANTHROPIC_API_KEY:
    try:
        import anthropic as _anthropic
        anthropic_client = _anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    except Exception as _ae:
        print(f'Anthropic client init failed, falling back to OpenAI: {_ae}')
        anthropic_client = None

# Audio-only ads (2026-12-15). A sync holds up to MAX_AUDIO_AD_SLOTS slots in
# audio_sync_configs.audio_ad_slots (JSON); podcast_sync_worker.py reads them.
# Each slot: its own ad playlist, its own Audio Ad and its own placement.
MAX_AUDIO_AD_SLOTS = 3
MAX_AUDIO_ADS_PER_CHANNEL = 3
AUDIO_AD_POSITIONS = ('pre', 'post', 'mid', 'describe')


def _clean_audio_ad_slots(db, raw, channel_id, main_playlist_id):
    """Validate the form's slots. Returns (json_text_or_None, error_or_None).

    Every ad must be in this channel's library and marked Audio Ad, so a
    slot can't reach another customer's ad by id. At most one slot may use
    the main playlist (empty playlist_id), and no two slots share a playlist,
    since a video can only carry one slot's ad.
    """
    import json as _json
    if raw in (None, '', []):
        return None, None
    if not isinstance(raw, list):
        return None, 'audio_ad_slots must be a list'
    if len(raw) > MAX_AUDIO_AD_SLOTS:
        return None, f'at most {MAX_AUDIO_AD_SLOTS} audio ads per sync'
    out, seen_pl = [], set()
    for i, sl in enumerate(raw, 1):
        if not isinstance(sl, dict):
            return None, f'audio ad {i}: invalid'
        pos = sl.get('position')
        if pos not in AUDIO_AD_POSITIONS:
            return None, f'audio ad {i}: choose a placement'
        try:
            ad_id = int(sl.get('ad_id'))
        except (TypeError, ValueError):
            return None, f'audio ad {i}: choose an ad'
        ok = db.execute("SELECT 1 FROM ads WHERE id=? AND channel_id=? AND is_audio_ad=1",
                        (ad_id, channel_id)).fetchone()
        if not ok:
            return None, f'audio ad {i}: that ad is not marked Audio Ad in this channel\'s Ad Library'
        pl = (sl.get('playlist_id') or '').strip()
        if pl == (main_playlist_id or ''):
            pl = ''
        if pl in seen_pl:
            return None, (f'audio ad {i}: another audio ad already uses '
                          + ('the main playlist' if not pl else 'that playlist'))
        seen_pl.add(pl)
        instr = (sl.get('instruction') or '').strip()[:500]   # goes into a prompt per episode
        if pos == 'describe' and not instr:
            return None, f'audio ad {i}: describe where the ad should go'
        out.append({'ad_id': ad_id, 'position': pos, 'playlist_id': pl,
                    'instruction': instr if pos == 'describe' else ''})
    return (_json.dumps(out) if out else None), None


# Title style guide for AI generation
TITLE_STYLE_GUIDE = """
Generate YouTube titles for a college football podcast channel. Follow these rules exactly:
- Use ALL CAPS for key words (team names, power words)
- Use power words like: ADMITS, REVEALS, SECRET, BOMBSHELL, MUST SEE, TRUTH, LEAKS, EXPOSED, SHOCKING
- Include the team or conference name
- End with ! or ?
- Keep under 70 characters
- Examples:
  "LSU Expert Says Tigers' SECRET WEAPON Will HELP Lane Kiffin!"
  "Miami Hurricanes KEEPING A SECRET on ELITE Recruit? 👀"
  "Clemson RIVAL Admits Something EVERY Tiger MUST SEE!"
  "BYU Source LEAKS BOMBSHELL That Changed EVERYTHING for the Cougars!"
"""


# ─────────────────────────────────────────
#  ROUTES — Pages
# ─────────────────────────────────────────

@app.route('/')
def landing():
    """Public marketing page. Signed-in users are redirected to dashboard."""
    user = autoclip_auth.get_current_user()
    if user and user['is_approved']:
        return redirect(url_for('dashboard'))
    return render_template('landing.html')

@app.route('/terms')
def terms():
    """Public terms of service. Required for the YouTube API audit form."""
    return render_template('terms.html')


@app.route('/api/_diag/claude')
def _diag_claude():
    """Admin-only. Reports whether the Anthropic client actually initialized."""
    user = autoclip_auth.get_current_user()
    if not user or user.get('role') != 'admin':
        return jsonify({'error': 'admin only'}), 403
    return jsonify({
        'key_present': bool(ANTHROPIC_API_KEY),
        'key_prefix': (ANTHROPIC_API_KEY[:10] + '...') if ANTHROPIC_API_KEY else None,
        'client_initialized': anthropic_client is not None,
        'segment_model': SEGMENT_MODEL,
    })


@app.route('/privacy')
def privacy():
    """Public privacy policy. Required for Google OAuth verification."""
    return render_template('privacy.html')


@app.route('/dashboard')
def dashboard():
    """Signed-in dashboard — the AutoClip upload page."""
    user = autoclip_auth.get_current_user()
    channels = autoclip_db.list_channels_for_user(user['id']) if user['role'] != 'admin' else autoclip_db.list_all_channels()
    return render_template('index.html', current_user=user, channels=channels)

# __AUTOCLIP_MY_SESSIONS_V42__
@app.route('/sessions')
def list_sessions():
    """Dashboard of all sessions owned by the current user.

    Reads the sessions table. This used to glob sessions/*.json, which
    returns nothing in a container - that directory is not shipped, and
    sessions moved to Postgres in Phase 3.5a.
    """
    user = autoclip_auth.get_current_user()
    if not user:
        return redirect(url_for('auth.login'))
    db = autoclip_db.get_db()
    if user['role'] == 'admin':
        cur = db.execute(
            "SELECT s.session_id, s.updated_at, s.data, c.title AS chan_title "
            "FROM sessions s "
            "LEFT JOIN channels c "
            "  ON c.youtube_channel_id = s.data->>'channel_youtube_id' "
            "ORDER BY s.updated_at DESC"
        )
    else:
        cur = db.execute(
            "SELECT s.session_id, s.updated_at, s.data, c.title AS chan_title "
            "FROM sessions s "
            "LEFT JOIN channels c "
            "  ON c.youtube_channel_id = s.data->>'channel_youtube_id' "
            "WHERE s.data->>'owner_user_id' = ? "
            "ORDER BY s.updated_at DESC",
            (str(user['id']),)
        )
    rows = []
    for r in cur.fetchall():
        d = r['data']
        if isinstance(d, str):
            d = json.loads(d)
        segments = d.get('segments') or []
        rows.append({
            'id': d.get('id') or r['session_id'],
            'show_name': d.get('show_name') or 'Untitled show',
            'channel_name': r['chan_title'] or '(no channel)',
            'segment_count': len(segments),
            'published_count': sum(1 for x in segments if x.get('youtube_video_id')),
            'mtime': r['updated_at'],
        })
    return render_template('sessions.html', sessions=rows, current_user=user)


@app.route('/studio/<session_id>')
def studio(session_id):
    session = load_session(session_id)
    if not session:
        return "Session not found", 404
    return render_template('studio.html', session=session, session_id=session_id)

@app.route('/clips/<session_id>')
def clips_page(session_id):
    session = load_session(session_id)
    if not session:
        return "Session not found", 404
    return render_template('clips.html', session=session, session_id=session_id)

@app.route('/ads')
def ads_page():
    user = autoclip_auth.get_current_user()
    db = autoclip_db.get_db()
    if user['role'] == 'admin':
        channels = db.execute(
            "SELECT id, youtube_channel_id, title, handle FROM channels ORDER BY title"
        ).fetchall()
    else:
        channels = db.execute(
            "SELECT c.id, c.youtube_channel_id, c.title, c.handle "
            "FROM channels c "
            "JOIN user_channels uc ON uc.channel_id = c.id "
            "WHERE uc.user_id = ? "
            "ORDER BY c.title",
            (user['id'],)
        ).fetchall()
    return render_template(
        'ads.html',
        current_user=user,
        channels=[dict(c) for c in channels]
    )

@app.route('/thumbnails')
def thumbnails_page():
    user = autoclip_auth.get_current_user()
    db = autoclip_db.get_db()
    if user['role'] == 'admin':
        channels = db.execute(
            "SELECT id, youtube_channel_id, title, handle FROM channels ORDER BY title"
        ).fetchall()
    else:
        channels = db.execute(
            "SELECT c.id, c.youtube_channel_id, c.title, c.handle "
            "FROM channels c "
            "JOIN user_channels uc ON uc.channel_id = c.id "
            "WHERE uc.user_id = ? "
            "ORDER BY c.title",
            (user['id'],)
        ).fetchall()
    return render_template(
        'thumbnails.html',
        current_user=user,
        channels=[dict(c) for c in channels]
    )


# ─────────────────────────────────────────
#  ROUTES — API
# ─────────────────────────────────────────


# Removed Dec 2026: /api/pull_latest_video, /api/upload/signed-url and
# /api/upload/complete. Nothing in templates/ or static/ called them - the
# upload page uses /api/upload/chunks/* - but they were still live, and they
# were the reason new signups couldn't skip manual approval:
#   - pull_latest_video ran yt-dlp in the web container on ANY channel id
#     from the request body (hardcoded CFB channels from the single-tenant
#     days), up to an hour per call, with no entitlement or demo-cap check.
#     It also downloaded third-party content, which contradicts the use case
#     we attested to YouTube.
#   - upload/signed-url handed out unbounded GCS PUT URLs with no
#     has_clipping check.
#   - upload/complete was the ONLY place the 3-session demo cap was enforced,
#     so the cap silently did nothing on the real (chunked) upload path. That
#     check now lives in upload_chunks_init/complete.

@app.route('/api/transcribe/<session_id>', methods=['POST'])
def transcribe(session_id):
    """Transcribe the video using OpenAI Whisper API with chunking for large files."""
    # Transcription is synchronous and bills per minute. The studio page
    # auto-starts it on load, so a refresh mid-run would fire a second paid
    # Whisper job. Return an existing transcript instead of redoing it, and
    # reject re-entry while one is in flight (45min > slowest real run).
    _pre = load_session(session_id) or {}
    if _pre.get("transcript"):
        return jsonify({"status": "transcribed",
                        "segments_count": len(_pre["transcript"]),
                        "transcript": _pre["transcript"]})
    _started = _pre.get("transcribe_started_at")
    if _started and (time.time() - float(_started)) < 2700:
        return jsonify({"error": "Transcription already in progress for this session."}), 409
    if _pre:
        _pre["transcribe_started_at"] = time.time()
        save_session(session_id, _pre)
    session = load_session(session_id)
    if not session:
        return jsonify({'error': 'Session not found'}), 404

    # Phase 3.5b: stream the source instead of downloading it. On Cloud Run
    # UPLOAD_DIR is tmpfs, so pulling a multi-GB source into it counts against
    # the instance memory limit and OOMs. ffmpeg reads the signed URL over
    # HTTPS and writes only the extracted audio. Transcription needs the whole
    # audio track, so this does not reduce bytes transferred - it removes the
    # local copy, which is what actually breaks.
    video_path = get_video_input(session)

    # Extract audio using ffmpeg - low bitrate mono to minimize file size
    audio_path = str(UPLOAD_DIR / f"{session_id}_audio.mp3")
    subprocess.run([
        'ffmpeg', '-i', video_path,
        '-vn', '-acodec', 'mp3', '-ab', '32k',
        '-ac', '1',
        '-ar', '16000',
        '-y', audio_path
    ], capture_output=True)

    # Leading silence poisons Whisper's context for the whole chunk: it
    # emits filler, conditions on it, and never recovers until the next
    # chunk boundary. Detect where speech actually starts and skip to it,
    # then offset every timestamp back so they match the source video.
    lead_offset = 0.0
    try:
        _sd = subprocess.run([
            'ffmpeg', '-i', audio_path, '-af',
            'silencedetect=noise=-40dB:d=2', '-f', 'null', '-'
        ], capture_output=True, text=True)
        _lines = [l for l in _sd.stderr.splitlines() if 'silence_end' in l]
        if _lines:
            _first = _lines[0].split('silence_end:')[1].strip().split()[0]
            _cand = float(_first)
            _ss = _sd.stderr.split('silence_start:')
            _starts_at_zero = len(_ss) > 1 and float(_ss[1].strip().split()[0]) < 1.0
            if _starts_at_zero and 0 < _cand < 600:
                lead_offset = max(0.0, _cand - 1.0)
    except Exception:
        app.logger.exception('leading-silence detect failed; using full audio')
        lead_offset = 0.0
    if lead_offset > 0:
        _trimmed = str(UPLOAD_DIR / f"{session_id}_audio_trim.mp3")
        _tr = subprocess.run([
            'ffmpeg', '-ss', str(lead_offset), '-i', audio_path,
            '-acodec', 'mp3', '-ab', '32k', '-ac', '1', '-ar', '16000',
            '-y', _trimmed
        ], capture_output=True)
        if _tr.returncode == 0 and os.path.exists(_trimmed):
            os.remove(audio_path)
            audio_path = _trimmed
            app.logger.info('trimmed %.1fs of leading silence', lead_offset)
        else:
            lead_offset = 0.0
    # Get audio duration in seconds
    probe = subprocess.run([
        'ffprobe', '-v', 'error', '-show_entries', 'format=duration',
        '-of', 'default=noprint_wrappers=1:nokey=1', audio_path
    ], capture_output=True, text=True)
    duration = float(probe.stdout.strip())

    # Split into 20-minute chunks to stay well under 25MB
    chunk_duration = 1200
    chunks = []
    start = 0
    chunk_index = 0

    while start < duration:
        chunk_path = str(UPLOAD_DIR / f"{session_id}_chunk_{chunk_index}.mp3")
        subprocess.run([
            'ffmpeg', '-i', audio_path,
            '-ss', str(start),
            '-t', str(chunk_duration),
            '-c', 'copy',
            '-y', chunk_path
        ], capture_output=True)
        chunks.append((chunk_path, start))
        start += chunk_duration
        chunk_index += 1

    # Transcribe each chunk and offset timestamps
    all_segments = []
    full_text = ""

    for chunk_path, time_offset in chunks:
        with open(chunk_path, 'rb') as f:
            response = client.audio.transcriptions.create(
                model="whisper-1",
                file=f,
                language="en",
                temperature=0,
                response_format="verbose_json",
                timestamp_granularities=["segment"]
            )
        _kept_text = []
        for seg in response.segments:
            _nsp = getattr(seg, "no_speech_prob", 0.0) or 0.0
            _alp = getattr(seg, "avg_logprob", 0.0) or 0.0
            if _nsp > 0.6 and _alp < -0.4:
                continue
            _txt = seg.text.strip()
            if not _txt:
                continue
            all_segments.append({
                'start': seg.start + time_offset + lead_offset,
                'end': seg.end + time_offset + lead_offset,
                'text': _txt
            })
            _kept_text.append(_txt)
        full_text += " ".join(_kept_text) + " "
        os.remove(chunk_path)

    os.remove(audio_path)

    session['transcript'] = all_segments
    session['full_text'] = full_text.strip()

    # Cost: whisper bills per minute; last segment end == audio duration
    try:
        _owner = session.get('owner_user_id')
        if _owner and all_segments:
            _mins = max(float(sg['end']) for sg in all_segments) / 60.0
            costs.record_whisper(autoclip_db.get_db(), _owner, _mins,
                                 session_id=session_id, detail='whisper-1')
    except Exception:
        app.logger.exception('whisper cost record failed')
    save_session(session_id, session)

    return jsonify({
        'status': 'transcribed',
        'segments_count': len(all_segments),
        'transcript': all_segments
    })


def _snap_to_quote(transcript_segments, quote, which='start'):
    """Find the transcript line containing `quote` and return its real timestamp.

    Models are unreliable at converting [MM:SS] to seconds - a six-minute drift
    was observed on a real episode. Asking for a verbatim quote and looking up
    the timestamp ourselves removes the arithmetic from the model entirely.

    Returns None when no confident match is found; the caller falls back to the
    model's numeric estimate.
    """
    if not quote or not isinstance(quote, str):
        return None

    def norm(t):
        return re.sub(r'[^a-z0-9 ]+', '', (t or '').lower()).strip()

    q = norm(quote)
    if len(q) < 12:
        return None

    # Build a normalized rolling text with an index back to each line.
    lines = []
    for ln in transcript_segments:
        lines.append((norm(ln.get('text', '')), ln))

    # 1. Direct containment in a single line.
    for txt, ln in lines:
        if q and q in txt:
            return float(ln['start'] if which == 'start' else ln.get('end', ln['start']))

    # 2. The quote may span consecutive lines - join a sliding window.
    for i in range(len(lines)):
        joined = lines[i][0]
        for j in range(i + 1, min(i + 6, len(lines))):
            joined = joined + ' ' + lines[j][0]
            if q in joined:
                if which == 'start':
                    return float(lines[i][1]['start'])
                return float(lines[j][1].get('end', lines[j][1]['start']))

    # 3. Loose match on the first several words.
    words = q.split()
    if len(words) >= 5:
        head = ' '.join(words[:5])
        for txt, ln in lines:
            if head in txt:
                return float(ln['start'] if which == 'start' else ln.get('end', ln['start']))
    return None
@app.route('/api/detect_segments/<session_id>', methods=['POST'])
def detect_segments(session_id):
    """
    Detect segments by having GPT-4o read the full timestamped transcript.

    Request body may include:
      { "topics": ["Ohio State season outlook", "Miami football preview", ...] }
    If topics are provided, GPT is asked to locate each one. If omitted, GPT
    is asked to auto-discover the show's segments.
    """
    app.logger.info('DETECT_TRACE 1 entered session=%s', session_id)
    session = load_session(session_id)
    if not session:
        return jsonify({'error': 'Session not found'}), 404

    transcript_segments = session.get('transcript', [])
    if not transcript_segments:
        return jsonify({'error': 'No transcript available'}), 400

    body = request.get_json(silent=True) or {}
    topics = [t.strip() for t in body.get('topics', []) if t and t.strip()]

    # Build a compact timestamped transcript for the model.
    # Format: "[MM:SS] text" per line. Keeps tokens down vs. JSON.
    def fmt_ts(sec):
        m = int(sec) // 60
        s = int(sec) % 60
        return f"{m:02d}:{s:02d}"

    lines = []
    for seg in transcript_segments:
        lines.append(f"[{fmt_ts(seg['start'])}] {seg['text'].strip()}")
    transcript_text = "\n".join(lines)

    total_duration = transcript_segments[-1]['end']
    total_mmss = fmt_ts(total_duration)

    # Two prompt variants based on whether topics were provided.
    if topics:
        topics_list = "\n".join(f"- {t}" for t in topics)
        prompt = f"""You are analyzing a college football podcast transcript. Each line is prefixed with the timestamp when it was spoken, in [MM:SS] format. Total duration: {total_mmss}.

The user has listed the topics that were discussed, in the order they appear in the show. For EACH topic, find:
1. The moment the host begins discussing it (start_time in seconds).
2. The moment the host stops discussing it and moves to the next topic (end_time in seconds).

Rules:
- Do NOT assume topics are contiguous. A topic ENDS when the hosts actually stop discussing it, which is often BEFORE the next topic begins. Ad reads, sponsor segments, merch/housekeeping talk and channel promos sit BETWEEN topics and belong to NO topic. Leaving a gap between one topic's end_time and the next topic's start_time is correct and expected.
- Do NOT stretch the first topic back to 00:00 unless it genuinely begins there.
- STRONG SIGNAL: the hosts on this show reliably mark segment boundaries with phrases like "transition to", "let's transition", "transition over to", "our next segment", "final segment", "let's talk about", "let's jump to", "moving on to". When you see any of these, treat the timestamp AFTER the transition phrase completes as a very likely segment boundary.
- If a strong signal phrase doesn't appear near where you'd expect a topic to start, fall back to content-based judgment (a shift in team names, subject, or discussion focus).
- Ignore ad reads, sponsor mentions, and channel promos - these are not topics.
- Timestamps must be in seconds (integers). Convert from [MM:SS] format: 2:06 = 126, 20:47 = 1247, etc.
- The final topic ends when the hosts stop discussing it - typically BEFORE the outro, sign-off, sponsor thanks and subscribe reminders. Do not extend it to the end of the show just to fill time.

Topics to locate (in order):
{topics_list}

Transcript:
{transcript_text}

Return ONLY a JSON object with this structure:
{{
  "segments": [
    {{"topic": "...", "start_time": 0, "end_time": 126, "start_quote": "...", "end_quote": "...", "summary": "2-3 sentence summary of what was actually discussed"}}
  ]
}}

start_quote and end_quote are MANDATORY and must be copied VERBATIM from the transcript above - do not paraphrase, do not reword, do not add or remove words. Copy 6-12 consecutive words exactly as they appear.
- start_quote: the first words spoken in this topic.
- end_quote: the last words spoken in this topic.
These quotes are used to locate the exact timestamps, so an inexact copy will place the clip in the wrong spot.

Return exactly {len(topics)} segments, one per topic listed, in the same order."""
    else:
        prompt = f"""You are analyzing a college football podcast transcript. Each line is prefixed with the timestamp when it was spoken, in [MM:SS] format. Total duration: {total_mmss}.

Identify the distinct topical segments of the show. A segment is a sustained discussion of one team, matchup, story, or theme. Skip:
- Intros, outros, and channel promos
- Ad reads and sponsor mentions
- Brief tangents that return to the main topic

Segments are NOT contiguous. Ad reads, sponsor segments, merch/housekeeping and channel promos sit BETWEEN segments and belong to no segment - leave gaps.

LENGTH AND SELECTIVITY - these matter more than coverage:
- A segment MUST run at least 6 minutes (360 seconds). 8 minutes or more is strongly preferred.
- This is a filter, NOT a target. Do NOT stretch a segment's boundaries to reach 6 minutes. If a genuinely good discussion only runs 4 minutes, DISCARD it rather than padding it with surrounding material.
- The ONLY exception: a shorter segment may be included if it is exceptional on its own - a complete, self-contained take with a clear beginning and payoff that would stand alone as a video.
- Be selective. Returning 2 or 3 strong segments is a BETTER result than returning 6 mediocre ones. Do not try to cover the whole show.
- Skip discussion that is mostly agreement, list-reading, score recitation, or repetition of a point already made.
- Prefer segments with a genuine argument, disagreement, prediction, or reveal - something a viewer would want to hear the end of.

For each real segment, provide:
1. A short topic name (3-6 words)
2. start_time in seconds (integer)
3. end_time in seconds (integer)
4. start_quote: 6-12 words copied VERBATIM from the transcript, the first words of the segment
5. end_quote: 6-12 words copied VERBATIM from the transcript, the last words of the segment
6. A 2-3 sentence summary

The quotes are used to locate exact timestamps, so copy them exactly - no paraphrasing.

Transcript:
{transcript_text}

Return ONLY a JSON object:
{{
  "segments": [
    {{"topic": "Short topic name", "start_time": 0, "end_time": 126, "start_quote": "...", "end_quote": "...", "summary": "..."}}
  ]
}}"""

    # Segment detection runs on Claude when available, falling back to gpt-4o.
    # The Messages API has no response_format=json_object; prefilling the
    # assistant turn with '{' is the equivalent - Claude continues the object
    # and we prepend the brace back before parsing.
    raw_segs = None
    _detect_err = None
    app.logger.info('DETECT_TRACE 3 anthropic_client=%s', anthropic_client is not None)
    if anthropic_client is not None:
        try:
            app.logger.info('DETECT_TRACE 4 calling tracked_claude')
            _resp = tracked_claude(
                _session_id=session_id,
                model=SEGMENT_MODEL,
                max_tokens=16000,
                messages=[
                    {"role": "user", "content": prompt},
                ],
            )
            if getattr(_resp, 'stop_reason', None) == 'max_tokens':
                app.logger.error(
                    'detect_segments: response TRUNCATED at max_tokens - '
                    'segments will be incomplete. Raise max_tokens.')
            # claude-sonnet-5 rejects assistant prefill, so the reply is a
            # normal message. Strip any markdown fence and slice from the
            # first brace to the last so stray preamble cannot break parsing.
            # content[0] may be a ThinkingBlock on reasoning models, so take
            # the first block that actually carries text.
            _txt = ""
            for _blk in _resp.content:
                if getattr(_blk, "type", None) == "text" or hasattr(_blk, "text"):
                    _cand = getattr(_blk, "text", "") or ""
                    if _cand.strip():
                        _txt = _cand
                        break
            _txt = _txt.strip()
            if _txt.startswith("```"):
                _txt = _txt.split("\n", 1)[1] if "\n" in _txt else _txt[3:]
            if _txt.endswith("```"):
                _txt = _txt[:-3]
            _txt = _txt.strip()
            _i, _j = _txt.find("{"), _txt.rfind("}")
            if _i != -1 and _j != -1:
                _txt = _txt[_i:_j + 1]
            raw_segs = json.loads(_txt).get('segments', [])
            app.logger.info(
                f'detect_segments: {SEGMENT_MODEL} returned {len(raw_segs)} segments '
                f'(in={_resp.usage.input_tokens} out={_resp.usage.output_tokens})')
        except Exception as e:
            _detect_err = e
            app.logger.warning(f'Claude detection failed, falling back to gpt-4o: {e}')
            raw_segs = None
    if raw_segs is None:
        try:
            response = tracked_chat(
                model="gpt-4o",
                messages=[{"role": "user", "content": prompt}],
                response_format={"type": "json_object"},
                temperature=0.2,
            )
            result = json.loads(response.choices[0].message.content)
            raw_segs = result.get('segments', [])
        except Exception as e:
            _msg = f'AI detection failed: {e}'
            if _detect_err:
                _msg += f' (Claude also failed: {_detect_err})'
            return jsonify({'error': _msg}), 500

    # Normalize and generate a suggested title per segment (second, cheap call each).
    segments = []
    for i, seg in enumerate(raw_segs):
        try:
            start_time = float(seg.get('start_time', 0))
            end_time = float(seg.get('end_time', start_time + 60))
        except (TypeError, ValueError):
            start_time = 0.0
            end_time = 60.0
        # Prefer real transcript timestamps found via the model's verbatim
        # quotes over its own arithmetic, which drifts badly on long shows.
        _snap_s = _snap_to_quote(transcript_segments, seg.get('start_quote'), 'start')
        _snap_e = _snap_to_quote(transcript_segments, seg.get('end_quote'), 'end')
        _how = []
        if _snap_s is not None:
            _how.append(f'start {start_time:.0f}->{_snap_s:.0f}')
            start_time = _snap_s
        else:
            _how.append(f'start {start_time:.0f} (model)')
        if _snap_e is not None and _snap_e > start_time:
            _how.append(f'end {end_time:.0f}->{_snap_e:.0f}')
            end_time = _snap_e
        else:
            _how.append(f'end {end_time:.0f} (model)')
        app.logger.info(f'segment {i}: ' + ', '.join(_how))
        if end_time <= start_time:
            end_time = start_time + 60.0
        topic = seg.get('topic', f'Segment {i+1}')
        summary = seg.get('summary', '')

        # Generate title from topic + summary.
        title_prompt = f"""Generate a YouTube video title for a college football podcast segment.

Topic: {topic}
Summary: {summary}

Style: power words in ALL CAPS for emphasis, team names included, ends with ! or ? for engagement. 50-70 characters ideal.

Return ONLY JSON: {{"title": "..."}}"""
        try:
            title_resp = tracked_chat(
                model="gpt-4o-mini",
                messages=[{"role": "user", "content": title_prompt}],
                response_format={"type": "json_object"},
                temperature=0.7,
            )
            title = json.loads(title_resp.choices[0].message.content).get('title', topic)
        except Exception:
            title = topic

        segments.append({
            'topic': topic,
            'start_time': start_time,
            'end_time': end_time,
            'summary': summary,
            'title': title,
            # Kept for auditing: shows what the model anchored to and whether
            # the timestamp came from a quote match or its own estimate.
            'start_quote': seg.get('start_quote') or '',
            'end_quote': seg.get('end_quote') or '',
            'snap_start': _snap_s is not None,
            'snap_end': _snap_e is not None,
        })

    session['segments'] = segments
    save_session(session_id, session)
    return jsonify({'status': 'detected', 'segments': segments})


@app.route('/api/generate_metadata/<session_id>', methods=['POST'])
def generate_metadata(session_id):
    """Generate title and description for a specific segment."""
    session = load_session(session_id)
    if not session:
        return jsonify({'error': 'Session not found'}), 404

    data = request.json
    segment_index = data.get('segment_index', 0)
    segment = session['segments'][segment_index]

    prompt = f"""You are a YouTube content creator for a college football podcast.

{TITLE_STYLE_GUIDE}

Segment topic: {segment.get('topic', '')}
Segment summary: {segment.get('summary', '')}

Generate a title and description. Return ONLY JSON:
{{
  "title": "...",
  "description": "..."
}}

For the description:
- Start with a compelling 2-3 sentence hook about the topic
- Include relevant hashtags at the end (#CollegeFootball #CFB etc)
- Mention to like, subscribe, and turn on notifications
- Keep it under 500 words"""

    response = tracked_chat(
        model="gpt-4o",
        messages=[{"role": "user", "content": prompt}],
        response_format={"type": "json_object"}
    )

    result = json.loads(response.choices[0].message.content)

    session['segments'][segment_index]['title'] = result.get('title', '')
    session['segments'][segment_index]['description'] = result.get('description', '')
    save_session(session_id, session)

    return jsonify({'status': 'generated', 'title': result.get('title'), 'description': result.get('description')})


def get_video_input(session):
    """Return an ffmpeg-readable input for the session's source video.

    Phase 3.5b: returns a signed GCS URL rather than a local path when
    the source lives in GCS. ffmpeg reads it over HTTPS with range
    requests, so a cut with -ss before -i transfers only the bytes it
    needs instead of downloading the whole file. Measured: a 30s clip
    from 20 minutes into a 4GB source took 1.0s and never touched disk.

    Callers must not os.path.exists() the result -- it may be a URL.
    """
    if session.get('gcs_key'):
        return gcs_storage.signed_url(session['gcs_key'], expires_seconds=7200)
    return session.get('video_path')

def get_local_video_path(session):
    """Return a local filesystem path to the session's video, downloading from GCS if needed."""
    if 'gcs_key' in session:
        ext = Path(session['gcs_key']).suffix or '.mp4'
        local = str(UPLOAD_DIR / f"{session['id']}{ext}")
        if not Path(local).exists():
            gcs_helper.download_file(session['gcs_key'], local)
        _sweep_uploads_dir()  # opportunistic LRU sweep
        return local
    return session['video_path']


# __AUTOCLIP_UPLOADS_SWEEP_V42__
def _sweep_uploads_dir(max_age_hours=1, min_free_gb=2.0):
    """Delete files in UPLOAD_DIR older than max_age_hours.

    Also does an emergency sweep (delete ANY files) if disk free is under min_free_gb.
    Silent — never raises. Runs on every session-video-fetch.
    """
    import time
    import shutil as _sh
    try:
        cutoff = time.time() - (max_age_hours * 3600)
        # Emergency mode: if free space is critical, be more aggressive
        try:
            free_gb = _sh.disk_usage(str(UPLOAD_DIR)).free / (1024 ** 3)
        except Exception:
            free_gb = 999.0
        emergency = free_gb < min_free_gb
        for f in Path(UPLOAD_DIR).iterdir():
            if not f.is_file():
                continue
            try:
                mtime = f.stat().st_mtime
                if emergency or mtime < cutoff:
                    f.unlink()
                    app.logger.info(f'uploads sweep: removed {f.name} (age={int((time.time()-mtime)/60)}min emergency={emergency})')
            except Exception as _e:
                app.logger.warning(f'uploads sweep: failed to remove {f.name}: {_e}')
    except Exception as _e:
        app.logger.warning(f'uploads sweep failed: {_e}')

@app.errorhandler(Exception)
def _log_unhandled(e):
    """Force unhandled exceptions into the log with a full traceback.

    Tracebacks were not reaching journald, so 500s were opaque. Re-raises
    HTTP exceptions untouched so 404/403 behave normally.
    """
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException):
        return e
    import traceback as _tb
    app.logger.error(
        'UNHANDLED %s %s\n%s',
        request.method, request.path, _tb.format_exc())
    return jsonify({'error': f'{type(e).__name__}: {e}'}), 500
@app.route('/api/clip/<session_id>', methods=['POST'])
def create_clip(session_id):
    """Cut a clip from the source. Writes to GCS, deletes local temp."""
    session = load_session(session_id)
    if not session:
        return jsonify({'error': 'Session not found'}), 404
    data = request.get_json() or {}
    segment_index = int(data.get('segment_index', 0))
    if segment_index >= len(session.get('segments', [])):
        return jsonify({'error': 'segment_index out of range'}), 400

    segment = session['segments'][segment_index]
    yt_channel_id = session.get('channel_youtube_id')
    if not yt_channel_id:
        return jsonify({'error': 'Session has no channel_youtube_id. Legacy session — reupload to a channel.'}), 400

    start = float(segment.get('start_time') or segment.get('start') or 0)
    end = float(segment.get('end_time') or segment.get('end') or 0)
    duration = end - start

    # Cut into a temp file, then upload to GCS, then clean up local.
    with tempfile.NamedTemporaryFile(suffix='.mp4', delete=False) as tmp:
        clip_tmp = tmp.name
    try:
        result = subprocess.run([
            'ffmpeg',
            '-ss', str(start),
            '-i', get_video_input(session),
            '-t', str(duration),
            '-c:v', 'copy',
            '-c:a', 'copy',
            '-avoid_negative_ts', 'make_zero',
            '-y', clip_tmp
        ], capture_output=True, text=True)
        if result.returncode != 0:
            return jsonify({'error': f'ffmpeg failed: {result.stderr[-500:]}'}), 500

        # Upload to GCS
        gcs_key = gcs_storage.clip_key(yt_channel_id, session_id, segment_index)
        gcs_storage.upload_file_to_gcs(clip_tmp, gcs_key, content_type='video/mp4')

        segment['clip_gcs_key'] = gcs_key
        segment['clip_file'] = f'{session_id}_clip_{segment_index}.mp4'  # kept for backward-compat URL routing
        # Version stamp: clip_gcs_key is deterministic, so a re-cut writes the
        # same key and the browser serves its cached video. This changes the
        # preview URL only when the clip actually changes.
        segment['clip_version'] = int(time.time())
        # Retire local clip_path — no longer stored locally
        segment['clip_path'] = None
    finally:
        try:
            os.unlink(clip_tmp)
        except Exception:
            pass

    save_session(session_id, session)

    # Bump usage counter (same logic as before)
    try:
        _u = autoclip_auth.get_current_user()
        if _u:
            _period = _current_period()
            _db = autoclip_db.get_db()
            _db.execute(
                'INSERT INTO usage_monthly (user_id, period, clipping_clips) VALUES (?, ?, 1) '
                'ON CONFLICT(user_id, period) DO UPDATE SET clipping_clips = usage_monthly.clipping_clips + 1',
                (_u['id'], _period)
            )
            _db.commit()
    except Exception:
        pass

    return jsonify({'status': 'clipped', 'clip_file': segment['clip_file']})

@app.route('/api/insert_ad/<session_id>', methods=['POST'])
def insert_ad(session_id):
    """Insert an ad read into a clip at the best spot in the first 3 minutes."""
    session = load_session(session_id)
    if not session:
        return jsonify({'error': 'Session not found'}), 404

    data = request.json
    segment_index = data.get('segment_index', 0)
    ad_filename = data.get('ad_filename')

    segment = session['segments'][segment_index]
    clip_path = segment.get('clip_path')
    ad_path = str(ADS_DIR / ad_filename)

    if not clip_path or not os.path.exists(clip_path):
        return jsonify({'error': 'Clip not found. Create clip first.'}), 400

    if not os.path.exists(ad_path):
        return jsonify({'error': 'Ad file not found'}), 400

    # Find best insertion point using silence detection in first 3 minutes
    silence_result = subprocess.run([
        'ffmpeg', '-i', clip_path,
        '-t', '180',  # First 3 minutes
        '-af', 'silencedetect=noise=-30dB:d=0.5',
        '-f', 'null', '-'
    ], capture_output=True, text=True)

    # Parse silence points from ffmpeg output
    import re
    silence_ends = re.findall(r'silence_end: (\d+\.?\d*)', silence_result.stderr)
    
    # Pick the last silence point in first 3 min, default to 60s
    insert_point = 60.0
    if silence_ends:
        candidates = [float(t) for t in silence_ends if float(t) < 170]
        if candidates:
            insert_point = candidates[-1]

    # Build the final clip with ad inserted using ffmpeg concat
    output_filename = f"{session_id}_clip_{segment_index}_with_ad.mp4"
    output_path = str(CLIPS_DIR / output_filename)

    # Split clip at insert point, concatenate with ad
    part1 = str(CLIPS_DIR / f"temp_{session_id}_{segment_index}_part1.mp4")
    part2 = str(CLIPS_DIR / f"temp_{session_id}_{segment_index}_part2.mp4")
    concat_list = str(CLIPS_DIR / f"temp_{session_id}_{segment_index}_concat.txt")

    # Cut part 1
    subprocess.run(['ffmpeg', '-i', clip_path, '-t', str(insert_point), '-c', 'copy', '-y', part1], capture_output=True)
    # Cut part 2
    subprocess.run(['ffmpeg', '-i', clip_path, '-ss', str(insert_point), '-c', 'copy', '-y', part2], capture_output=True)

    # Write concat file
    with open(concat_list, 'w') as f:
        f.write(f"file '{part1}'\n")
        f.write(f"file '{ad_path}'\n")
        f.write(f"file '{part2}'\n")

    # Concatenate
    result = subprocess.run([
        'ffmpeg', '-f', 'concat', '-safe', '0',
        '-i', concat_list,
        '-c:v', 'libx264', '-c:a', 'aac',
        '-y', output_path
    ], capture_output=True, text=True)

    # Clean up temp files
    for f in [part1, part2, concat_list]:
        if os.path.exists(f):
            os.remove(f)

    if result.returncode != 0:
        return jsonify({'error': f'Ad insertion failed: {result.stderr}'}), 500

    segment['clip_with_ad'] = output_filename
    segment['clip_with_ad_path'] = output_path
    segment['ad_insert_point'] = insert_point
    save_session(session_id, session)

    return jsonify({
        'status': 'ad_inserted',
        'insert_point': insert_point,
        'output_file': output_filename
    })




# ============================================================================
# YouTube publish settings helper
# ============================================================================

# Standard YouTube category IDs. Full list at:
# https://developers.google.com/youtube/v3/docs/videoCategories/list
YT_CATEGORIES = {
    '17': 'Sports',
    '24': 'Entertainment',
    '25': 'News & Politics',
    '27': 'Education',
    '20': 'Gaming',
    '22': 'People & Blogs',
    '23': 'Comedy',
    '10': 'Music',
    '15': 'Pets & Animals',
    '19': 'Travel & Events',
    '28': 'Science & Technology',
}


def _apply_publish_settings(data, snippet, status_dict):
    """Mutate snippet and status_dict based on user-provided publish settings.

    Data fields consumed:
      - category_id (string, default '17')
      - tags (list of strings, or comma-separated string)
      - made_for_kids (bool)
      - publish_at (ISO 8601 datetime string, e.g. '2026-08-15T14:00:00Z')
      - monetize (bool)

    Returns a dict of "post-upload actions" to run after upload:
      - playlist_ids (list of str)
    """
    # Category
    cat = str(data.get('category_id', '17')).strip()
    if cat and cat in YT_CATEGORIES:
        snippet['categoryId'] = cat
    else:
        snippet['categoryId'] = '17'  # Sports default

    # Tags — accept list or comma-separated string
    tags = data.get('tags', [])
    if isinstance(tags, str):
        tags = [t.strip() for t in tags.split(',') if t.strip()]
    if tags:
        snippet['tags'] = tags[:500]  # YouTube max 500 char total, ~15 tags realistically

    # Made for Kids
    status_dict['selfDeclaredMadeForKids'] = bool(data.get('made_for_kids', False))

    # Scheduled publish — if set, force privacy to private and set publishAt
    publish_at = data.get('publish_at', '').strip() if isinstance(data.get('publish_at'), str) else None
    if publish_at:
        status_dict['privacyStatus'] = 'private'
        status_dict['publishAt'] = publish_at

    # Monetization — API sets monetizationDetails.access; server-side review still runs
    # Only relevant for channels in YPP.
    post_actions = {
        'playlist_ids': data.get('playlist_ids', []) or [],
        'monetize': bool(data.get('monetize', False)),
    }
    return post_actions


# ============================================================================
# __AUTOCLIP_COMPOSE_HELPERS_V3B__
# Ad composition at publish time. Called by /api/upload_youtube.
# ============================================================================

def _probe_has_video(media_path):
    """Return True if the file has a video stream (not audio-only)."""
    try:
        r = subprocess.run(
            ['ffprobe', '-v', 'error', '-select_streams', 'v:0',
             '-show_entries', 'stream=codec_type', '-of', 'csv=p=0', media_path],
            capture_output=True, text=True, timeout=15
        )
        return r.stdout.strip() == 'video'
    except Exception:
        return False


def _wrap_audio_as_video(audio_path, out_path, target_w=1920, target_h=1080, target_fps=30):
    """Convert an audio-only ad to a black-background video for concat compatibility."""
    subprocess.run([
        'ffmpeg',
        '-f', 'lavfi', '-i', f'color=c=black:s={target_w}x{target_h}:r={target_fps}',
        '-i', audio_path,
        '-map', '0:v', '-map', '1:a',
        '-c:v', 'libx264', '-preset', 'medium', '-crf', '23',
        '-c:a', 'aac', '-b:a', '192k',
        '-pix_fmt', 'yuv420p',
        '-shortest', '-y', out_path
    ], capture_output=True, check=True, timeout=300)
    return out_path


def _find_silence_split(clip_path, window_secs=180, fallback=60.0):
    """Find the last silence-end point in the first `window_secs` of the clip.
    Falls back to 60s if no silence found or ffmpeg errors."""
    import re as _re
    try:
        r = subprocess.run(
            ['ffmpeg', '-i', clip_path,
             '-t', str(window_secs),
             '-af', 'silencedetect=noise=-30dB:d=0.5',
             '-f', 'null', '-'],
            capture_output=True, text=True, timeout=120
        )
        ends = _re.findall(r'silence_end: (\d+\.?\d*)', r.stderr or '')
        candidates = [float(t) for t in ends if float(t) < window_secs - 10]
        if candidates:
            return candidates[-1]
    except Exception:
        pass
    return fallback


def _compose_clip_with_ads(session, segment_index, clip_path, work_dir):
    """If the segment has intro/outro/mid ad IDs set, produce a composed MP4
    with the ads baked in and return its path. Return None if no ads set.

    Raises RuntimeError with a truncated ffmpeg stderr on failure.
    """
    segment = session['segments'][segment_index]
    intro_ad_id = segment.get('intro_ad_id')
    outro_ad_id = segment.get('outro_ad_id')
    mid_ad_id = segment.get('mid_ad_id')
    mid_pos = segment.get('mid_ad_position_sec')

    if not (intro_ad_id or outro_ad_id or mid_ad_id):
        return None

    if not os.path.exists(clip_path):
        raise RuntimeError(f'clip file not found: {clip_path}')

    os.makedirs(work_dir, exist_ok=True)
    db = autoclip_db.get_db()

    def _fetch_and_normalize(ad_id, tag):
        if not ad_id:
            return None
        row = db.execute("SELECT * FROM ads WHERE id=?", (ad_id,)).fetchone()
        if not row:
            raise RuntimeError(f'{tag} ad_id={ad_id} not found in DB')
        gcs_key = row['gcs_key']
        ext = os.path.splitext(gcs_key)[1] or '.mp4'
        raw = os.path.join(work_dir, f'ad_{tag}_raw{ext}')
        try:
            gcs_storage.download_from_gcs(gcs_key, raw)
        except Exception as e:
            raise RuntimeError(f'{tag} GCS download failed: {e}')
        if _probe_has_video(raw):
            return raw
        video_path = os.path.join(work_dir, f'ad_{tag}_video.mp4')
        try:
            _wrap_audio_as_video(raw, video_path)
        except subprocess.CalledProcessError as e:
            tail = (e.stderr or b'')[-500:].decode('utf-8', errors='replace')
            raise RuntimeError(f'{tag} audio-to-video failed: {tail}')
        return video_path

    intro_path = _fetch_and_normalize(intro_ad_id, 'intro')
    mid_path   = _fetch_and_normalize(mid_ad_id, 'mid')
    outro_path = _fetch_and_normalize(outro_ad_id, 'outro')

    # Determine mid split position
    if mid_path and (mid_pos is None or mid_pos == ''):
        mid_pos = _find_silence_split(clip_path)

    # Split the clip if mid ad present; re-encode both halves for clean cuts
    if mid_path:
        part1 = os.path.join(work_dir, 'clip_part1.mp4')
        part2 = os.path.join(work_dir, 'clip_part2.mp4')
        try:
            subprocess.run(
                ['ffmpeg', '-i', clip_path, '-t', str(mid_pos),
                 '-c:v', 'libx264', '-preset', 'medium', '-crf', '23',
                 '-c:a', 'aac', '-b:a', '192k',
                 '-pix_fmt', 'yuv420p',
                 '-y', part1],
                capture_output=True, check=True, timeout=1800
            )
            subprocess.run(
                ['ffmpeg', '-i', clip_path, '-ss', str(mid_pos),
                 '-c:v', 'libx264', '-preset', 'medium', '-crf', '23',
                 '-c:a', 'aac', '-b:a', '192k',
                 '-pix_fmt', 'yuv420p',
                 '-y', part2],
                capture_output=True, check=True, timeout=1800
            )
        except subprocess.CalledProcessError as e:
            tail = (e.stderr or b'')[-500:].decode('utf-8', errors='replace')
            raise RuntimeError(f'clip split failed: {tail}')
        clip_segments = [part1, mid_path, part2]
    else:
        clip_segments = [clip_path]

    ordered = []
    if intro_path: ordered.append(intro_path)
    ordered.extend(clip_segments)
    if outro_path: ordered.append(outro_path)

    if len(ordered) <= 1:
        # Nothing to compose (shouldn't happen given the early-return above, but safe)
        return None

    output_path = os.path.join(work_dir, 'composed.mp4')
    input_args = []
    for p in ordered:
        input_args.extend(['-i', p])
    n = len(ordered)
    stream_pairs = ''.join(f'[{i}:v:0][{i}:a:0]' for i in range(n))
    filter_str = f'{stream_pairs}concat=n={n}:v=1:a=1[outv][outa]'

    try:
        subprocess.run(
            ['ffmpeg', *input_args,
             '-filter_complex', filter_str,
             '-map', '[outv]', '-map', '[outa]',
             '-c:v', 'libx264', '-preset', 'medium', '-crf', '23',
             '-c:a', 'aac', '-b:a', '192k',
             '-pix_fmt', 'yuv420p',
             '-y', output_path],
            capture_output=True, check=True, timeout=1800
        )
    except subprocess.CalledProcessError as e:
        tail = (e.stderr or b'')[-500:].decode('utf-8', errors='replace')
        raise RuntimeError(f'ad+clip concat failed: {tail}')

    return output_path





# __AUTOCLIP_YT_FINISHER_V42__
# ============================================================================
# Phase 4.2 — Background YouTube finisher
# ============================================================================
# The Cloud Run worker composes the video (with NVENC on GPU) but can't
# upload to YouTube because YouTube OAuth tokens live only on the VM.
# So the worker marks the job stage='compose_done' and uploads the composed
# mp4 to GCS. This background thread watches for those jobs and finishes
# them: downloads composed, uploads to YouTube, updates DB, cleans up GCS.

import threading as _threading_v42y
import time as _time_v42y
import tempfile as _tempfile_v42y
import os as _os_v42y
import json as _json_v42y
import traceback as _traceback_v42y

_YT_FINISHER_STARTED = False
_YT_FINISHER_LOCK = _threading_v42y.Lock()
# How long a job can go without a heartbeat before it is treated as dead.
# Was 240, sized against two jobs that took ~100 minutes on 2026-09-29 -
# but the timing logs showed only 4.6 and 6.6 minutes of that was actual
# transfer; the rest was waiting for a container to exist at all.
# min-instances=1 removed that wait and publishes now finish in a couple
# of minutes, so 240 just meant a stalled clip sat for four hours.
# 45 still leaves wide margin: heartbeat_at only updates at stage
# transitions, so a large download looks frozen for its whole transfer.
STALE_JOB_MINUTES = 45


def _finish_publish_job(job_id):
    """Download composed mp4 from GCS, upload to YouTube, mark job done."""
    with app.app_context():
        db = autoclip_db.get_db()
        row = db.execute(
            "SELECT id, session_id, segment_index, user_id, privacy, publish_payload, "
            "       composed_gcs_key, composed_gcs_bucket "
            "FROM publish_jobs WHERE id=?", (job_id,)
        ).fetchone()
        if not row:
            app.logger.warning(f'finisher: job {job_id} vanished')
            return
        job = dict(row)

        composed_key = job['composed_gcs_key']
        composed_bucket = job['composed_gcs_bucket'] or 'autoclip-uploads'
        if not composed_key:
            db.execute(
                "UPDATE publish_jobs SET status='failed', error=?, finished_at=CURRENT_TIMESTAMP WHERE id=?",
                ('No composed_gcs_key on job', job_id))
            db.commit()
            return

        try:
            session = load_session(job['session_id'])
            segment = session['segments'][job['segment_index']]
            payload = _json_v42y.loads(job['publish_payload'] or '{}')

            # Download the composed file
            db.execute("UPDATE publish_jobs SET stage='downloading_composed', progress_pct=93, heartbeat_at=CURRENT_TIMESTAMP WHERE id=?", (job_id,))
            db.commit()

            _tmp = _tempfile_v42y.mkdtemp(prefix='autoclip_finisher_')
            local_composed = _os_v42y.path.join(_tmp, 'composed.mp4')
            # Timed so a slow publish can be attributed. created_at to
            # finished_at hides whether the time went on the download, the
            # YouTube upload, or waiting in the queue.
            _dl_t0 = _time_v42y.time()
            gcs_storage.download_from_gcs(composed_key, local_composed)
            _dl_secs = _time_v42y.time() - _dl_t0
            _mb = _os_v42y.path.getsize(local_composed) / (1024 ** 2)
            app.logger.warning(
                'PUBLISH_TIMING job=%s phase=download mb=%.1f secs=%.1f mbps=%.1f',
                job_id, _mb, _dl_secs, (_mb / _dl_secs) if _dl_secs else 0)

            # Cost: pulling the composed file out of GCS is billable egress
            try:
                _gb = _os_v42y.path.getsize(local_composed) / (1024 ** 3)
                _uid = job.get('user_id') if hasattr(job, 'get') else job['user_id']
                if _uid:
                    costs.record_egress(db, _uid, _gb,
                                        session_id=job['session_id'],
                                        segment_index=job['segment_index'],
                                        detail='composed->youtube')
            except Exception:
                app.logger.exception('egress cost record failed')

            # Do the YouTube upload — mirror worker.py logic
            db.execute("UPDATE publish_jobs SET stage='uploading_youtube', progress_pct=95, heartbeat_at=CURRENT_TIMESTAMP WHERE id=?", (job_id,))
            db.commit()

            import googleapiclient.discovery
            import google.oauth2.credentials
            import google.auth.transport.requests
            from googleapiclient.http import MediaFileUpload

            yt_channel_id = session.get('channel_youtube_id')
            if not yt_channel_id:
                raise RuntimeError('Session has no channel_youtube_id')

            ch = db.execute(
                "SELECT * FROM channels WHERE youtube_channel_id=?", (yt_channel_id,)
            ).fetchone()
            if not ch:
                raise RuntimeError(f'Channel {yt_channel_id} not found')
            token_data = load_channel_token(yt_channel_id)
            if not token_data:
                raise RuntimeError(f'No stored token for channel {yt_channel_id}')
            creds = google.oauth2.credentials.Credentials(
                token=token_data.get('token'),
                refresh_token=token_data.get('refresh_token'),
                token_uri=token_data.get('token_uri'),
                client_id=token_data.get('client_id'),
                client_secret=token_data.get('client_secret'),
                scopes=token_data.get('scopes'),
            )
            if not creds.valid:
                creds.refresh(google.auth.transport.requests.Request())
                token_data['token'] = creds.token
                save_channel_token(yt_channel_id, token_data)

            yt = googleapiclient.discovery.build('youtube', 'v3', credentials=creds)

            # __AUTOCLIP_FINISHER_FULL_YT_V42__
            # Pull the rich YT settings the frontend saved on the segment
            _yt = segment.get('youtube', {}) or {}

            title = payload.get('title') or _yt.get('title') or segment.get('title') or 'Untitled'
            # AI/user text, then compose with ad blurbs + channel base description
            _ai_desc = payload.get('description') or _yt.get('description') or segment.get('description') or ''
            try:
                description = compose_youtube_description(session, segment, ai_text=_ai_desc)
            except Exception as _e:
                app.logger.error('description compose failed, using raw: %s', _e)
                description = _ai_desc
            privacy = payload.get('privacy') or _yt.get('privacy') or job.get('privacy') or 'private'
            tags = payload.get('tags') or _yt.get('tags') or []
            category_id = str(payload.get('category_id') or _yt.get('category_id') or 22)
            made_for_kids = bool(_yt.get('made_for_kids', False))
            monetize = bool(_yt.get('monetize', False))
            publish_at = _yt.get('publish_at')  # ISO-8601 string like "2025-08-15T12:00:00Z"
            _playlist_ids_final = _yt.get('playlist_ids') or []

            body = {
                'snippet': {
                    'title': title[:100],
                    'description': description,
                    'tags': tags,
                    'categoryId': category_id,
                },
                'status': {
                    'privacyStatus': privacy,
                    'selfDeclaredMadeForKids': made_for_kids,
                }
            }
            # Scheduled publish: only meaningful when video is Private and publish_at is set
            if publish_at and privacy == 'private':
                body['status']['publishAt'] = publish_at
            # Monetization is NOT settable via videos.insert. Sending
            # monetizationDetails makes the client library derive
            # part=...,monetization_details, which the API rejects with
            # 400 unexpectedPart and fails the whole upload. It is a
            # YouTube Studio / Content Owner setting. We record the user's
            # intent and surface it in the UI instead.
            if monetize:
                app.logger.info(
                    'Job %s: monetize requested - not settable via API, '
                    'user must enable it in YouTube Studio', job_id)

            media = MediaFileUpload(local_composed, mimetype='video/mp4', resumable=True, chunksize=8*1024*1024)
            req = yt.videos().insert(part='snippet,status', body=body, media_body=media)

            _ul_t0 = _time_v42y.time()
            response = None
            last_pct = 95
            while response is None:
                status_, response = req.next_chunk()
                if status_:
                    p = int(95 + status_.progress() * 4)
                    if p != last_pct:
                        db.execute("UPDATE publish_jobs SET progress_pct=?, heartbeat_at=CURRENT_TIMESTAMP WHERE id=?", (p, job_id))
                        db.commit()
                        last_pct = p

            _ul_secs = _time_v42y.time() - _ul_t0
            app.logger.warning(
                'PUBLISH_TIMING job=%s phase=youtube_upload mb=%.1f secs=%.1f mbps=%.1f',
                job_id, _mb, _ul_secs, (_mb / _ul_secs) if _ul_secs else 0)

            video_id = response.get('id')
            if not video_id:
                raise RuntimeError(f'YouTube returned no video id: {response}')

            # Persist video_id on segment
            session = load_session(job['session_id'])
            session['segments'][job['segment_index']]['youtube_video_id'] = video_id
            save_session(job['session_id'], session)

            # Set the custom thumbnail. YouTube requires a separate API call
            # after upload - this was never implemented in the async path, so
            # every clip published with the auto-generated YouTube frame.
            try:
                _seg_t = session['segments'][job['segment_index']]
                _tkey = _seg_t.get('thumbnail_gcs_key')
                if _tkey:
                    _tdir = _tempfile_v42y.mkdtemp(prefix='autoclip_thumb_')
                    _tlocal = _os_v42y.path.join(
                        _tdir, 'thumb' + (_os_v42y.path.splitext(_tkey)[1] or '.png'))
                    gcs_storage.download_from_gcs(_tkey, _tlocal)
                    yt.thumbnails().set(
                        videoId=video_id,
                        media_body=MediaFileUpload(_tlocal)
                    ).execute()
                    app.logger.info('Finisher: thumbnail set on %s from %s',
                                    video_id, _tkey)
                    try:
                        import shutil as _sh_t
                        _sh_t.rmtree(_tdir, ignore_errors=True)
                    except Exception:
                        pass
                else:
                    app.logger.info('Finisher: no thumbnail_gcs_key on segment, skipping')
            except Exception as _te:
                app.logger.error('Finisher: thumbnail set failed for %s: %s', video_id, _te)

            db.execute(
                "UPDATE publish_jobs "
                "SET status='done', stage='complete', progress_pct=100, "
                "    youtube_video_id=?, finished_at=CURRENT_TIMESTAMP, heartbeat_at=CURRENT_TIMESTAMP "
                "WHERE id=?", (video_id, job_id))
            db.commit()
            app.logger.info(f'Finisher: job {job_id} done, video_id={video_id}')

            # Add to playlists (best-effort, ignore failures)
            if _playlist_ids_final:
                for _pid in _playlist_ids_final:
                    try:
                        yt.playlistItems().insert(
                            part='snippet',
                            body={
                                'snippet': {
                                    'playlistId': _pid,
                                    'resourceId': {
                                        'kind': 'youtube#video',
                                        'videoId': video_id,
                                    }
                                }
                            }
                        ).execute()
                        app.logger.info(f'Added job {job_id} video {video_id} to playlist {_pid}')
                    except Exception as _pe:
                        app.logger.warning(f'Failed to add to playlist {_pid}: {_pe}')

            # Cleanup GCS temp composed.
            # GUARD: the no-ads passthrough path sets composed_gcs_key to the
            # segment's own clip_gcs_key. Deleting that destroys the user's clip.
            _skip_cleanup = (composed_key == (segment.get('clip_gcs_key') or '__no_clip__'))
            if _skip_cleanup:
                app.logger.info(f'job {job_id}: passthrough publish, not deleting source clip {composed_key}')
            try:
                if not _skip_cleanup:
                    gcs_storage.delete_from_gcs(composed_key, bucket_name=composed_bucket)
            except AttributeError:
                # If delete helper doesn't exist, cleanup manually via client
                try:
                    from google.cloud import storage as _storage
                    _storage.Client().bucket(composed_bucket).blob(composed_key).delete()
                except Exception as _de:
                    app.logger.warning(f'Failed to delete GCS temp {composed_key}: {_de}')
            except Exception as _de:
                app.logger.warning(f'Failed to delete GCS temp: {_de}')

            # Cleanup local temp
            try:
                import shutil as _sh
                _sh.rmtree(_tmp, ignore_errors=True)
            except Exception:
                pass

        except Exception as _e:
            tb = _traceback_v42y.format_exc()
            app.logger.exception(f'Finisher: job {job_id} FAILED')
            try:
                db.execute(
                    "UPDATE publish_jobs SET status='failed', error=?, finished_at=CURRENT_TIMESTAMP WHERE id=?",
                    (f'YouTube upload failed: {_e}\n{tb[-1500:]}', job_id))
                db.commit()
            except Exception:
                app.logger.exception('Also failed to update job status')
        finally:
            # The in-try cleanup above is skipped whenever the upload raises,
            # which leaked a full composed video (1.5 GB) per failed publish.
            # _tmp may be unbound if we failed before mkdtemp, hence locals().
            _t = locals().get('_tmp')
            if _t:
                try:
                    import shutil as _sh2
                    _sh2.rmtree(_t, ignore_errors=True)
                except Exception:
                    pass


def _sweep_stale_temp_dirs(max_age_hours=2):
    """Delete orphaned autoclip temp dirs in /tmp.

    The finally block above covers exceptions, but not a hard kill (OOM,
    systemctl restart mid-publish, VM reboot). Those leak a full composed
    video each. Runs once at startup. Silent - never raises.
    """
    import glob as _glob
    import shutil as _sh3
    cutoff = time.time() - (max_age_hours * 3600)
    freed = 0
    for pat in ('/tmp/autoclip_finisher_*', '/tmp/autoclip_execall_*',
                '/tmp/autoclip_thumb_refs_*'):
        for d in _glob.glob(pat):
            try:
                if os.path.getmtime(d) < cutoff:
                    _sh3.rmtree(d, ignore_errors=True)
                    freed += 1
            except Exception:
                pass
    if freed:
        app.logger.info(f'startup sweep: removed {freed} stale temp dir(s)')
def _reap_stale_publish_jobs(db):
    """Recover publish jobs whose container vanished mid-step.

    The finisher runs as a daemon thread inside a web container. Cloud Run
    picks traffic-free instances to scale down, and a thread doing work
    does not count as traffic - so an instance quietly downloading a 600MB
    file looks idle and gets killed. The thread dies with no handler
    reached and no status written, leaving the job 'running' forever. Five
    accumulated silently between Sep 11 and Sep 24 before anyone noticed.

    Jobs that died before reaching YouTube are requeued: the composed file
    is still in GCS, so it costs nothing but the upload. Jobs that died
    mid-upload are failed instead - bytes may already have arrived, and
    retrying one on Sep 9 put three copies of a clip on a customer's
    channel.

    This treats the symptom. The cause is that long work lives in a
    request-serving container.
    """
    if not autoclip_db.is_postgres():
        return
    try:
        rows = db.execute(
            "SELECT id, stage, composed_gcs_key FROM publish_jobs "
            "WHERE status='running' "
            "  AND heartbeat_at < CURRENT_TIMESTAMP - INTERVAL '%d minutes'"
            % STALE_JOB_MINUTES
        ).fetchall()
        for r in rows:
            # Safe to retry only before anything reached YouTube. A job that
            # died during uploading_youtube may already have pushed bytes;
            # retrying one on Sep 9 put three copies of a clip on a
            # customer's channel. Those get failed for a human to look at.
            if r['stage'] in ('claimed', 'downloading_composed') and r['composed_gcs_key']:
                db.execute(
                    "UPDATE publish_jobs SET stage='compose_done', progress_pct=90, "
                    "heartbeat_at=CURRENT_TIMESTAMP WHERE id=?", (r['id'],))
                app.logger.warning(
                    'REQUEUED stale publish job %s from %s - composed file still in GCS',
                    r['id'], r['stage'])
            else:
                db.execute(
                    "UPDATE publish_jobs SET status='failed', "
                    "error=?, finished_at=CURRENT_TIMESTAMP WHERE id=?",
                    ('Publishing stopped partway through the YouTube upload and could '
                     'not be resumed automatically. Check the channel before retrying, '
                     'in case part of the video was received.', r['id']))
                app.logger.error(
                    'FAILED stale publish job %s at stage %s - not safe to auto-retry',
                    r['id'], r['stage'])
        # Also requeue jobs that failed outright at downloading_composed.
        # Transient GCS transport errors kill these, and resetting them by
        # hand has worked every time - so do it automatically. Only this
        # stage: a job that died during uploading_youtube may already have
        # sent bytes, and retrying one on Sep 9 put three copies of a clip
        # on a customer's channel.
        #
        # publish_jobs has no attempt column, so the retry marker lives in
        # the error text. A job that has already been auto-retried once is
        # left alone for a human, rather than looping forever on something
        # permanently broken.
        failed = db.execute(
            "SELECT id, error FROM publish_jobs "
            "WHERE status='failed' AND stage='downloading_composed' "
            "  AND composed_gcs_key IS NOT NULL "
            "  AND youtube_video_id IS NULL "
            "  AND finished_at > CURRENT_TIMESTAMP - INTERVAL '24 hours' "
            "  AND COALESCE(error,'') NOT LIKE '[auto-retried]%'"
        ).fetchall()
        for r in failed:
            db.execute(
                "UPDATE publish_jobs SET status='running', stage='compose_done', "
                "progress_pct=90, finished_at=NULL, error=?, "
                "heartbeat_at=CURRENT_TIMESTAMP WHERE id=?",
                ('[auto-retried] ' + (r['error'] or '')[:800], r['id']))
            app.logger.warning(
                'AUTO-RETRY publish job %s - failed at downloading_composed, '
                'composed file still in GCS', r['id'])
        if rows or failed:
            db.commit()
    except Exception:
        app.logger.exception('stale job reaper failed')


def _yt_finisher_loop():
    """Poll for compose_done jobs, run finisher on each."""
    app.logger.info('YT finisher thread started')
    while True:
        try:
            with app.app_context():
                db = autoclip_db.get_db()
                _reap_stale_publish_jobs(db)
                # Claim atomically. A plain SELECT let several finisher
                # threads - one per Cloud Run instance - pick the same job
                # and upload it to YouTube two or three times, putting
                # duplicates on the customer's channel and burning the
                # daily videos.insert quota. Moving the row out of the pool
                # in the same statement that reads it makes that impossible.
                if autoclip_db.is_postgres():
                    row = db.execute(
                        "UPDATE publish_jobs SET stage='claimed', "
                        "heartbeat_at=CURRENT_TIMESTAMP "
                        "WHERE id = ("
                        "  SELECT id FROM publish_jobs "
                        "  WHERE stage='compose_done' AND status='running' "
                        "  ORDER BY created_at ASC LIMIT 1 "
                        "  FOR UPDATE SKIP LOCKED"
                        ") RETURNING id"
                    ).fetchone()
                    db.commit()
                else:
                    row = db.execute(
                        "SELECT id FROM publish_jobs "
                        "WHERE stage='compose_done' AND status='running' "
                        "ORDER BY created_at ASC LIMIT 1"
                    ).fetchone()
                if row:
                    _finish_publish_job(row['id'])
                else:
                    _time_v42y.sleep(5)
        except Exception:
            app.logger.exception('YT finisher loop error')
            _time_v42y.sleep(10)


def _start_yt_finisher_once():
    global _YT_FINISHER_STARTED
    with _YT_FINISHER_LOCK:
        if _YT_FINISHER_STARTED:
            return
        _YT_FINISHER_STARTED = True
        try:
            _sweep_stale_temp_dirs()
        except Exception:
            app.logger.exception('startup temp sweep failed')
        t = _threading_v42y.Thread(target=_yt_finisher_loop, name='yt-finisher', daemon=True)
        t.start()


# Start the finisher on first HTTP request (Flask 3.x compatible pattern)
@app.before_request
def _yt_finisher_startup_hook():
    _start_yt_finisher_once()


# __AUTOCLIP_CLOUD_TASKS_V42__
# ============================================================================
# Phase 4.2 — Cloud Tasks + Cloud Run worker integration
# ============================================================================
import os as _os_v42
import json as _json_v42


def _enqueue_publish_task(job_id, session_id, segment_index, segment, session):
    """Push a task to Cloud Tasks that will call our Cloud Run worker.

    The task payload contains all GCS keys the worker needs to fetch inputs.
    """
    from google.cloud import tasks_v2

    project = _os_v42.environ.get('CLOUD_TASKS_PROJECT', 'youtube-podcast-sync-502121')
    location = _os_v42.environ.get('CLOUD_TASKS_LOCATION', 'us-east4')
    queue = _os_v42.environ.get('CLOUD_TASKS_QUEUE', 'autoclip-jobs')
    worker_url = _os_v42.environ.get('CLOUD_RUN_WORKER_URL', '').rstrip('/')
    invoker_sa = _os_v42.environ.get('CLOUD_TASKS_INVOKER_SA', '')

    if not worker_url or not invoker_sa:
        raise RuntimeError('CLOUD_RUN_WORKER_URL and CLOUD_TASKS_INVOKER_SA env vars required')

    # Resolve ad GCS keys via DB
    db = autoclip_db.get_db()
    def _ad_key(ad_id):
        if not ad_id:
            return None
        row = db.execute("SELECT gcs_key FROM ads WHERE id=?", (ad_id,)).fetchone()
        return row['gcs_key'] if row else None

    payload = {
        'job_id': job_id,
        'session_id': session_id,
        'segment_index': segment_index,
        'clip_gcs_key': segment.get('clip_gcs_key'),
        'intro_ad_gcs_key': _ad_key(segment.get('intro_ad_id')),
        'mid_ad_gcs_key': _ad_key(segment.get('mid_ad_id')),
        'outro_ad_gcs_key': _ad_key(segment.get('outro_ad_id')),
        'mid_ad_position_sec': segment.get('mid_ad_position_sec'),
        'extra_mid_ad_gcs_keys': [
            _ad_key(a) for a in (segment.get('extra_mid_ad_ids') or [])
        ],
        'extra_mid_positions': segment.get('extra_mid_positions') or [],
    }

    client = tasks_v2.CloudTasksClient()
    parent = client.queue_path(project, location, queue)

    task = {
        'http_request': {
            'http_method': tasks_v2.HttpMethod.POST,
            'url': worker_url + '/',
            'headers': {'Content-Type': 'application/json'},
            'body': _json_v42.dumps(payload).encode('utf-8'),
            'oidc_token': {
                'service_account_email': invoker_sa,
                'audience': worker_url,
            },
        },
        'dispatch_deadline': {'seconds': 1800},
    }

    resp = client.create_task(parent=parent, task=task)
    app.logger.info(f'Cloud Task enqueued: {resp.name} for job {job_id}')
    return resp.name


@app.route('/api/publish_jobs/<int:job_id>/finish', methods=['POST'])
def publish_job_finish(job_id):
    """Run the YouTube publish step. Called by Cloud Tasks, not by a browser.

    Same shared secret as worker_update. Returning 5xx makes Cloud Tasks
    retry, which is what we want on a dropped connection mid-transfer -
    those used to surface to the user as a failed clip.
    """
    secret = _os_v42.environ.get('WORKER_SHARED_SECRET', '')
    if not secret or request.headers.get('X-Worker-Secret', '') != secret:
        app.logger.warning('Rejected finish for job %s: bad secret', job_id)
        return jsonify({'error': 'unauthorized'}), 401

    db = autoclip_db.get_db()
    row = db.execute(
        "SELECT status, stage, youtube_video_id FROM publish_jobs WHERE id=?",
        (job_id,)
    ).fetchone()
    if not row:
        return jsonify({'error': 'no such job'}), 404
    # Already published - a Cloud Tasks retry must not upload a second copy.
    if row['youtube_video_id']:
        app.logger.info('finish: job %s already has a video id, skipping', job_id)
        return jsonify({'status': 'already published'}), 200

    try:
        _finish_publish_job(job_id)
    except Exception:
        app.logger.exception('finish task failed for job %s', job_id)
        return jsonify({'error': 'finish failed'}), 500
    return jsonify({'status': 'ok'}), 200


def _enqueue_finish_task(job_id):
    """Queue the YouTube publish step as a Cloud Task calling back into this app.

    The finisher used to run in a daemon thread. Cloud Run picks traffic-free
    instances to scale down and a thread does not count as traffic, so an
    instance quietly moving a 600MB file looked idle and got killed - jobs
    then sat 'running' forever with nothing written. As a real HTTP request
    the instance stays up, and Cloud Tasks retries a failure instead of
    leaving it stranded.
    """
    from google.cloud import tasks_v2

    project = _os_v42.environ.get('CLOUD_TASKS_PROJECT', 'youtube-podcast-sync-502121')
    location = _os_v42.environ.get('CLOUD_TASKS_LOCATION', 'us-east4')
    queue = _os_v42.environ.get('CLOUD_TASKS_QUEUE', 'autoclip-jobs')
    base = _os_v42.environ.get('PUBLIC_BASE_URL', '').rstrip('/')
    secret = _os_v42.environ.get('WORKER_SHARED_SECRET', '')

    if not base or not secret:
        raise RuntimeError('PUBLIC_BASE_URL and WORKER_SHARED_SECRET required')

    client = tasks_v2.CloudTasksClient()
    parent = client.queue_path(project, location, queue)
    task = {
        'http_request': {
            'http_method': tasks_v2.HttpMethod.POST,
            'url': f'{base}/api/publish_jobs/{job_id}/finish',
            'headers': {'Content-Type': 'application/json',
                        'X-Worker-Secret': secret},
            'body': b'{}',
        },
        'dispatch_deadline': {'seconds': 1800},
    }
    resp = client.create_task(parent=parent, task=task)
    app.logger.info('finish task enqueued: %s for job %s', resp.name, job_id)
    return resp.name


@app.route('/api/publish_jobs/<int:job_id>/worker_update', methods=['POST'])
def publish_job_worker_update(job_id):
    """Callback endpoint the Cloud Run worker uses to report status.

    Auth via X-Worker-Secret header (matches env var WORKER_SHARED_SECRET).
    """
    secret = _os_v42.environ.get('WORKER_SHARED_SECRET', '')
    got = request.headers.get('X-Worker-Secret', '')
    if not secret or got != secret:
        app.logger.warning(f'Rejected worker_update for job {job_id}: bad secret')
        return jsonify({'error': 'unauthorized'}), 401

    fields = request.get_json(silent=True) or {}
    allowed = {'status', 'stage', 'progress_pct', 'error',
               'composed_gcs_key', 'composed_gcs_bucket',
               'youtube_video_id', 'heartbeat_at'}
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return jsonify({'error': 'no valid fields'}), 400

    # Always bump heartbeat
    updates['heartbeat_at'] = 'CURRENT_TIMESTAMP'

    # Auto-set started_at the first time the worker reports real work.
    # Without it, created_at to finished_at conflates queue time with work
    # time, so there is no way to tell whether a slow publish was waiting
    # on a busy worker or genuinely moving a large file. COALESCE keeps the
    # first value - later updates must not reset it.
    if updates.get('status') == 'running' or updates.get('stage') == 'downloading_clip':
        updates['started_at'] = 'COALESCE(started_at, CURRENT_TIMESTAMP)'

    # Auto-set finished_at when reaching a terminal status
    if updates.get('status') in ('done', 'failed'):
        updates['finished_at'] = 'CURRENT_TIMESTAMP'

    db = autoclip_db.get_db()
    pieces = []
    vals = []
    for k, v in updates.items():
        if v in ('CURRENT_TIMESTAMP', 'COALESCE(started_at, CURRENT_TIMESTAMP)'):
            pieces.append(f'{k}={v}')
        else:
            pieces.append(f'{k}=?')
            vals.append(v)
    vals.append(job_id)
    n = db.execute(
        f'UPDATE publish_jobs SET {", ".join(pieces)} WHERE id=?',
        vals
    ).rowcount
    db.commit()

    if n == 0:
        return jsonify({'error': 'job not found'}), 404

    # Compose is done, so hand the YouTube publish to Cloud Tasks rather than
    # waiting for the daemon thread to notice. Enqueued after the commit so
    # the row already reads compose_done when the task arrives. A failure
    # here is not fatal - the finisher thread still polls for the same jobs,
    # and the atomic claim means only one of them wins.
    if updates.get('stage') == 'compose_done':
        try:
            _enqueue_finish_task(job_id)
        except Exception:
            app.logger.exception(
                'could not enqueue finish task for job %s; the finisher '
                'thread will pick it up instead', job_id)

    app.logger.info(f'worker_update job {job_id}: {list(updates.keys())}')
    return jsonify({'ok': True})


# __AUTOCLIP_ASYNC_PUBLISH_V41__
# ============================================================================
# Phase 4.1 — Async publish endpoints
# ============================================================================

@app.route('/api/publish_async/<session_id>', methods=['POST'])
def publish_async_create(session_id):
    """Enqueue a publish job. Returns {job_id} immediately.

    Body (JSON, all optional):
      segment_index (default 0)
      title, description, tags, category_id, privacy
    """
    import json as _json
    user = autoclip_auth.get_current_user()

    # __AUTOCLIP_TRIAL_GATE_PUBLISH_V1__
    _db_gate = autoclip_db.get_db()
    _month_count = plans.video_usage_this_month(_db_gate, user["id"])
    _ok, _reason = plans.can_publish_video(user, _month_count)
    if not _ok:
        return jsonify({"error": _reason, "upgrade_url": "/pricing"}), 402

    payload = request.get_json(silent=True) or {}
    segment_index = int(payload.get('segment_index', 0))

    session = load_session(session_id)
    if not session:
        return jsonify({'error': 'Session not found'}), 404
    if segment_index < 0 or segment_index >= len(session.get('segments', [])):
        return jsonify({'error': 'segment_index out of range'}), 400

    # Access check via channel
    channel_yt_id = session.get('channel_youtube_id')
    if channel_yt_id and user['role'] != 'admin':
        _db = autoclip_db.get_db()
        _ch = _db.execute(
            "SELECT id FROM channels WHERE youtube_channel_id=?", (channel_yt_id,)
        ).fetchone()
        if _ch and not autoclip_db.user_has_channel_access(user['id'], _ch['id']):
            return jsonify({'error': 'forbidden'}), 403

    # Persist the YouTube publish settings onto the segment so the finisher
    # can read them. publishAsync used to send only title/description/privacy,
    # so segment['youtube'] stayed empty and monetization, playlists,
    # category, tags and scheduling were all silently dropped.
    try:
        _seg = session['segments'][segment_index]
        _ytset = dict(_seg.get('youtube') or {})
        if 'title' in payload and payload['title'] is not None:
            _ytset['title'] = payload['title']
        if 'description' in payload and payload['description'] is not None:
            _ytset['description'] = payload['description']
        if payload.get('privacy'):
            _ytset['privacy'] = payload['privacy']
        if payload.get('category_id'):
            _ytset['category_id'] = str(payload['category_id'])
        if 'made_for_kids' in payload:
            _ytset['made_for_kids'] = bool(payload['made_for_kids'])
        if 'monetize' in payload:
            _ytset['monetize'] = bool(payload['monetize'])
        if payload.get('publish_at'):
            _ytset['publish_at'] = payload['publish_at']
        if 'playlist_ids' in payload:
            _ytset['playlist_ids'] = [p for p in (payload.get('playlist_ids') or []) if p]
        if 'tags' in payload:
            _raw = payload.get('tags')
            if isinstance(_raw, str):
                _raw = [t.strip() for t in _raw.split(',')]
            _ytset['tags'] = [t for t in (_raw or []) if t][:15]
        _seg['youtube'] = _ytset
        save_session(session_id, session)
    except Exception:
        app.logger.exception('failed to persist youtube settings on segment')

    db = autoclip_db.get_db()

    # Reject duplicate: same segment already pending/running
    existing = db.execute(
        "SELECT id, status FROM publish_jobs "
        "WHERE session_id=? AND segment_index=? "
        "  AND status IN ('pending','running')",
        (session_id, segment_index)
    ).fetchone()
    if existing:
        return jsonify({
            'error': 'A publish job is already in progress for this segment',
            'existing_job_id': existing['id'],
            'existing_status': existing['status']
        }), 409

    _sql = (
        "INSERT INTO publish_jobs "
        "(session_id, segment_index, user_id, status, privacy, publish_payload) "
        "VALUES (?, ?, ?, 'pending', ?, ?)"
    )
    _params = (
        session_id,
        segment_index,
        user['id'],
        payload.get('privacy', 'private'),
        _json.dumps(payload)
    )
    if autoclip_db.is_postgres():
        job_id = db.insert_returning_id(_sql, _params)
    else:
        job_id = db.execute(_sql, _params).lastrowid
    db.commit()
    app.logger.info(f'Inserted publish job {job_id} for session {session_id} segment {segment_index}')

    # Enqueue Cloud Task so GPU worker picks it up
    segment = session['segments'][segment_index]
    # No ads selected -> nothing to compose. Skip the GPU worker entirely and
    # hand the finisher the clip's own GCS key. The worker would raise
    # RuntimeError('nothing to compose (no ads set)') on this input.
    # Editing a segment's times clears clip_gcs_key so execute_all re-cuts from
    # the new boundaries. Publishing before that re-cut used to enqueue a task
    # with clip_gcs_key=None and crash the worker on None.startswith('gs://').
    # Checked here so it covers both the GPU path and the passthrough path.
    _clip_key = segment.get('clip_gcs_key')
    if not _clip_key:
        _msg = ('This segment has no clip yet. Its start or end time changed, '
                'so it needs to be re-cut before publishing.')
        db.execute(
            "UPDATE publish_jobs SET status='failed', error=?, finished_at=CURRENT_TIMESTAMP WHERE id=?",
            (_msg, job_id))
        db.commit()
        app.logger.warning(
            f'job {job_id}: publish blocked, segment {segment_index} has no clip_gcs_key')
        return jsonify({'error': _msg, 'job_id': job_id}), 400
    _has_ads = bool(
        segment.get('intro_ad_id') or segment.get('mid_ad_id')
        or segment.get('outro_ad_id') or (segment.get('extra_mid_ad_ids') or [])
    )
    if not _has_ads:
        db.execute(
            "UPDATE publish_jobs SET status='running', stage='compose_done', "
            "progress_pct=90, composed_gcs_key=?, composed_gcs_bucket=? WHERE id=?",
            (_clip_key, 'autoclip-uploads', job_id))
        db.commit()
        app.logger.info(f'job {job_id}: no ads, passthrough publish of {_clip_key}')
        _start_yt_finisher_once()
        return jsonify({'job_id': job_id, 'status': 'pending'})
    try:
        _enqueue_publish_task(job_id, session_id, segment_index, segment, session)
    except Exception as _te:
        db.execute(
            "UPDATE publish_jobs SET status='failed', error=?, finished_at=CURRENT_TIMESTAMP WHERE id=?",
            (f'Failed to enqueue Cloud Task: {_te}', job_id)
        )
        db.commit()
        app.logger.exception(f'Failed to enqueue Cloud Task for job {job_id}')
        return jsonify({'error': f'Enqueue failed: {_te}', 'job_id': job_id}), 500

    return jsonify({'job_id': job_id, 'status': 'pending'})


@app.route('/api/publish_jobs/<int:job_id>')
def publish_job_status(job_id):
    """Return status of a single publish job."""
    user = autoclip_auth.get_current_user()
    db = autoclip_db.get_db()
    row = db.execute(
        "SELECT id, session_id, segment_index, user_id, status, stage, "
        "       progress_pct, error, youtube_video_id, privacy, "
        "       created_at, started_at, heartbeat_at, finished_at "
        "FROM publish_jobs WHERE id=?",
        (job_id,)
    ).fetchone()
    if not row:
        return jsonify({'error': 'not found'}), 404
    d = dict(row)
    # Admin sees all; regular user must own the job
    if user['role'] != 'admin' and d.get('user_id') != user['id']:
        return jsonify({'error': 'forbidden'}), 403
    return jsonify(d)


@app.route('/api/publish_jobs')
def publish_jobs_list():
    """List publish jobs. Optional filter by session_id."""
    user = autoclip_auth.get_current_user()
    session_id = request.args.get('session_id')
    db = autoclip_db.get_db()

    where = []
    params = []
    if user['role'] != 'admin':
        where.append("user_id = ?")
        params.append(user['id'])
    if session_id:
        where.append("session_id = ?")
        params.append(session_id)
    sql = (
        "SELECT id, session_id, segment_index, user_id, status, stage, "
        "       progress_pct, error, youtube_video_id, privacy, "
        "       created_at, started_at, heartbeat_at, finished_at "
        "FROM publish_jobs"
    )
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY created_at DESC LIMIT 50"
    rows = db.execute(sql, params).fetchall()
    return jsonify({'jobs': [dict(r) for r in rows]})


@app.route('/api/upload_youtube/<session_id>', methods=['POST'])
def upload_to_youtube(session_id):
    """Upload a clip to YouTube."""

    # Read new YouTube publish settings from request (called for side effect below)
    _yt_data = request.get_json() or {}
    _yt_category = str(_yt_data.get('category_id', '17'))
    _yt_tags = _yt_data.get('tags', [])
    if isinstance(_yt_tags, str):
        _yt_tags = [t.strip() for t in _yt_tags.split(',') if t.strip()]
    _yt_made_for_kids = bool(_yt_data.get('made_for_kids', False))
    _yt_publish_at = str(_yt_data.get('publish_at', '')).strip() or None
    _yt_playlist_ids = _yt_data.get('playlist_ids', []) or []
    _yt_monetize = bool(_yt_data.get('monetize', False))
    # Download clip from GCS to /tmp if not already local (multi-tenant GCS storage)
    session_data_gcs = load_session(session_id)
    if session_data_gcs:
        _data_gcs = request.get_json() or {}
        _seg_idx_gcs = int(_data_gcs.get('segment_index', 0))
        if _seg_idx_gcs < len(session_data_gcs.get('segments', [])):
            _seg_gcs = session_data_gcs['segments'][_seg_idx_gcs]
            _gcs_key = _seg_gcs.get('clip_with_ad_gcs_key') or _seg_gcs.get('clip_gcs_key')
            if _gcs_key:
                _tmp_dir = tempfile.mkdtemp(prefix='autoclip_pub_')
                _local = os.path.join(_tmp_dir, f'{session_id}_clip_{_seg_idx_gcs}.mp4')
                gcs_storage.download_from_gcs(_gcs_key, _local)
                # Set clip_path so the rest of the route finds it
                _seg_gcs['clip_path'] = _local
                _seg_gcs['_tmp_dir_for_publish'] = _tmp_dir
                save_session(session_id, session_data_gcs)
    session = load_session(session_id)
    if not session:
        return jsonify({'error': 'Session not found'}), 404

    data = request.json
    segment_index = data.get('segment_index', 0)
    privacy_status = data.get('privacy_status', 'private')
    scheduled_time = data.get('scheduled_time', None)
    channel_id = data.get('channel_id', 'UCEsOcvBbXtO8AyyY2tZYJpg')  # Default: Power 2

    segment = session['segments'][segment_index]

    # Use clip with ad if available, otherwise use regular clip
    video_path = segment.get('clip_with_ad_path') or segment.get('clip_path')
    if not video_path or not os.path.exists(video_path):
        return jsonify({'error': 'No clip found. Create clip first.'}), 400

    # __AUTOCLIP_COMPOSE_CALL_V3B__
    # If any per-segment ad slot is set, compose intro+clip+mid+outro into a
    # single MP4 and publish that instead of the raw clip. No-op otherwise.
    if any(segment.get(k) for k in ('intro_ad_id', 'outro_ad_id', 'mid_ad_id')):
        _compose_work = os.path.dirname(video_path)
        if not _compose_work or not os.path.isdir(_compose_work):
            _compose_work = tempfile.mkdtemp(prefix='autoclip_compose_')
        try:
            _composed = _compose_clip_with_ads(session, segment_index, video_path, _compose_work)
            if _composed:
                app.logger.info(f'Publishing composed clip (ads baked in): {_composed}')
                video_path = _composed
        except Exception as _ce:
            app.logger.exception('ad composition failed')
            return jsonify({'error': f'Ad composition failed: {str(_ce)[:500]}'}), 500

    title = segment.get('title', 'Untitled')
    description = segment.get('description', '')

    # Multi-tenant: load token for the session's channel
    _channel_yt_id = session.get('channel_youtube_id')
    if not _channel_yt_id:
        return jsonify({'error': 'This session predates multi-tenant channels and has no channel attached. Re-create it from the dashboard.'}), 400
    creds_path = BASE_DIR / 'credentials' / 'tokens' / f'{_channel_yt_id}.json'
    if not creds_path.exists():
        return jsonify({'error': f'YouTube credentials not found for this channel ({_channel_yt_id or "none"}). Visit /channels to connect it.'}), 400

    with open(creds_path) as f:
        creds_data = json.load(f)

    creds = Credentials(
        token=creds_data['token'],
        refresh_token=creds_data['refresh_token'],
        token_uri='https://oauth2.googleapis.com/token',
        client_id=creds_data['client_id'],
        client_secret=creds_data['client_secret']
    )

    if creds.expired:
        creds.refresh(google.auth.transport.requests.Request())
        with open(creds_path, 'w') as f:
            json.dump({
                'token': creds.token,
                'refresh_token': creds.refresh_token,
                'client_id': creds.client_id,
                'client_secret': creds.client_secret
            }, f)

    youtube = build('youtube', 'v3', credentials=creds)

    body = {
        'snippet': {
            'title': title,
            'description': description,
            'categoryId': '17'  # Sports
        },
        'status': {
            'privacyStatus': privacy_status
        }
    }

    if scheduled_time and privacy_status == 'private':
        body['status']['publishAt'] = scheduled_time
        body['status']['privacyStatus'] = 'private'

    # Apply the extra YouTube publish settings from the request
    body['snippet']['categoryId'] = _yt_category
    if _yt_tags:
        body['snippet']['tags'] = _yt_tags[:15]
    body['status']['selfDeclaredMadeForKids'] = _yt_made_for_kids
    if _yt_publish_at:
        body['status']['privacyStatus'] = 'private'
        body['status']['publishAt'] = _yt_publish_at
    media = MediaFileUpload(video_path, mimetype='video/mp4', resumable=True)

    request_yt = youtube.videos().insert(
        part='snippet,status',
        body=body,
        media_body=media
    )

    response = request_yt.execute()
    video_id = response['id']

    segment['youtube_video_id'] = video_id
    segment['youtube_url'] = f"https://www.youtube.com/watch?v={video_id}"
    save_session(session_id, session)

    # Add to playlists after upload (uses same yt client if in scope)
    try:
        if _yt_playlist_ids:
            _uploaded_video_id = None
            # Try common variable names for the upload response
            for _v in ('response', 'video', 'upload_response', 'result'):
                _r = locals().get(_v)
                if isinstance(_r, dict) and 'id' in _r:
                    _uploaded_video_id = _r['id']
                    break
            _yt_client = locals().get('yt') or locals().get('youtube')
            if _uploaded_video_id and _yt_client:
                for _pid in _yt_playlist_ids:
                    try:
                        _yt_client.playlistItems().insert(
                            part='snippet',
                            body={
                                'snippet': {
                                    'playlistId': _pid,
                                    'resourceId': {
                                        'kind': 'youtube#video',
                                        'videoId': _uploaded_video_id,
                                    }
                                }
                            }
                        ).execute()
                    except Exception as _pe:
                        app.logger.warning(f'Failed to add to playlist {_pid}: {_pe}')
    except Exception as _e:
        app.logger.warning(f'Playlist post-actions failed: {_e}')
    return jsonify({
        'status': 'uploaded',
        'video_id': video_id,
        'url': f"https://www.youtube.com/watch?v={video_id}"
    })



@app.route('/api/ads', methods=['GET'])
def get_ads():
    return jsonify(load_ads())

@app.route('/api/ads/upload', methods=['POST'])
def upload_ad():
    if 'ad' not in request.files:
        return jsonify({'error': 'No file provided'}), 400

    file = request.files['ad']
    name = request.form.get('name', file.filename)
    sponsor = request.form.get('sponsor', '')

    filename = f"{uuid.uuid4()[:8]}_{file.filename}"
    file.save(str(ADS_DIR / filename))

    ads = load_ads()
    ads.append({'name': name, 'sponsor': sponsor, 'filename': filename})
    save_ads(ads)

    return jsonify({'status': 'uploaded', 'filename': filename})

@app.route('/api/ads/delete', methods=['POST'])
def delete_ad():
    data = request.json
    filename = data.get('filename')
    ad_path = ADS_DIR / filename
    if ad_path.exists():
        ad_path.unlink()
    ads = [a for a in load_ads() if a['filename'] != filename]
    save_ads(ads)
    return jsonify({'status': 'deleted'})


# ─────────────────────────────────────────
#  ROUTES — Thumbnails
# ─────────────────────────────────────────

@app.route('/api/thumbnails/upload', methods=['POST'])
def upload_thumbnail():
    if 'thumbnail' not in request.files:
        return jsonify({'error': 'No file'}), 400
    file = request.files['thumbnail']
    file.save(str(THUMBS_DIR / file.filename))
    return jsonify({'status': 'uploaded'})


# __AUTOCLIP_THUMB_RESIZE_V2_NOCROP__
def _resize_thumbnail_to_youtube(image_bytes):
    """Downscale to YouTube 1280x720 with NO cropping.

    gpt-image-1 outputs 1536x1024. YouTube wants 16:9 (1280x720).
    We downscale directly — aspect changes 1.5 -> 1.78, ~19% horizontal
    stretch. Deterministic and content-preserving, which is the right
    tradeoff for a commercial product: never chop text.
    """
    try:
        from PIL import Image
        import io as _io
        src_img = Image.open(_io.BytesIO(image_bytes))
        resized = src_img.resize((1280, 720), Image.LANCZOS)
        out = _io.BytesIO()
        resized.save(out, format='PNG', optimize=True)
        return out.getvalue()
    except Exception as _e:
        app.logger.warning(f'thumbnail resize failed, using original bytes: {_e}')
        return image_bytes


@app.route('/api/generate_thumbnail', methods=['POST'])
def _channel_thumbnail_style(yt_channel_id):
    """Return the channel's saved thumbnail style text, or '' if none.

    Prepended to the prompt at every generation site so the style applies to
    single, bulk and refs paths alike. Never raises - a missing style must not
    break generation.
    """
    if not yt_channel_id:
        return ''
    try:
        row = autoclip_db.get_db().execute(
            "SELECT thumbnail_style FROM channels WHERE youtube_channel_id=?",
            (yt_channel_id,)
        ).fetchone()
        return (dict(row).get('thumbnail_style') or '').strip() if row else ''
    except Exception as _e:
        app.logger.warning(f'thumbnail style lookup failed: {_e}')
        return ''
def generate_thumbnail():
    """Generate a thumbnail image via gpt-image-1, save to GCS, register in library."""
    data = request.json or {}
    title = data.get('title', '')
    topic = data.get('topic', '')
    guidance = (data.get('guidance') or '').strip()
    session_id = data.get('session_id')
    segment_index = data.get('segment_index')

    _u = autoclip_auth.get_current_user()
    _db = autoclip_db.get_db()
    _ok, _why = plans.can_generate_thumbnail(
        _u, _db, session_id,
        int(segment_index) if segment_index is not None else None)
    if not _ok:
        return jsonify({'error': _why, 'upgrade_url': '/pricing'}), 402

    yt_channel_id = None
    if session_id and segment_index is not None:
        sess = load_session(session_id)
        if sess and int(segment_index) < len(sess.get('segments', [])):
            seg = sess['segments'][int(segment_index)]
            title = title or seg.get('title', '')
            topic = topic or seg.get('description', '')[:200]
            yt_channel_id = sess.get('channel_youtube_id')

    base_prompt = (
        'Generate a YouTube thumbnail for a college football podcast video.\n'
        f'Title: {title}\n'
        f'Topic: {topic}\n'
        'Style: Bold, high energy sports thumbnail. Dark or team-colored background. '
        'Dramatic lighting. Text overlay space. No people required, focus on energy and drama. '
        'Make it look like a premium college football YouTube thumbnail.\n'
        'CRITICAL - NO LOGOS: Do NOT invent, draw, or include any logos, wordmarks, network bugs, team marks, helmet logos, or brand insignia of any kind. Generated logos look fake and are not the real channel branding. Use color, lighting, and typography for energy instead of logo-like marks.\n'
        'IMPORTANT LAYOUT: Keep ALL text and important faces inside the center 87% '
        'horizontally and 87% vertically - the image will be cropped to 16:9 for YouTube, '
        'so anything within ~7% of any edge WILL be cut off. Leave those edges as background.'
    )
    _style = _channel_thumbnail_style(yt_channel_id)
    if _style:
        base_prompt = f'CHANNEL STYLE (apply to all thumbnails): {_style}\n' + base_prompt
    prompt = (guidance + '. ' + base_prompt) if guidance else base_prompt

    response = client.images.generate(
        model=IMAGE_MODEL,
        prompt=prompt,
        size='1536x1024',
        quality='high',
        n=1
    )
    plans.log_thumbnail_generation(
        _db, _u['id'], session_id,
        int(segment_index) if segment_index is not None else None,
        IMAGE_MODEL, 'high')
    import base64
    image_b64 = response.data[0].b64_json
    image_bytes = base64.b64decode(image_b64)
    image_bytes = _resize_thumbnail_to_youtube(image_bytes)  # 1280x720 for YouTube

    # If we know the channel, save to GCS; else fall back to legacy local save
    if yt_channel_id:
        import hashlib
        digest = hashlib.md5(image_bytes).hexdigest()[:12]
        gcs_key = gcs_storage.thumbnail_key(yt_channel_id, digest, ext='png')
        gcs_storage.upload_bytes_to_gcs(image_bytes, gcs_key, content_type='image/png')
        thumbnail_url = f'/api/thumbnail-url?key={gcs_key}'

        # Register in library
        try:
            internal_ch = autoclip_db.get_db().execute(
                'SELECT id FROM channels WHERE youtube_channel_id=?', (yt_channel_id,)
            ).fetchone()
            if internal_ch:
                _u = autoclip_auth.get_current_user()
                autoclip_db.get_db().execute(
                    autoclip_db.insert_or_ignore(
                        'INSERT OR IGNORE INTO thumbnails_library (channel_id, gcs_key, source_type, source_session_id, source_segment_index, created_by_user_id) '
                        'VALUES (?, ?, ?, ?, ?, ?)'),
                    (internal_ch['id'], gcs_key, 'generated', session_id, segment_index, _u['id'] if _u else None)
                )
                autoclip_db.get_db().commit()
        except Exception as _e:
            app.logger.warning(f'Failed to register thumbnail in library: {_e}')

        # Save on session segment if applicable
        if session_id and segment_index is not None:
            sess = load_session(session_id)
            if sess and int(segment_index) < len(sess.get('segments', [])):
                sess['segments'][int(segment_index)]['thumbnail_gcs_key'] = gcs_key
                sess['segments'][int(segment_index)]['thumbnail_url'] = thumbnail_url
                save_session(session_id, sess)
    else:
        # Legacy fallback: local disk (session has no channel)
        filename = f'thumb_{uuid.uuid4().hex[:8]}.png'
        filepath = THUMBS_DIR / filename
        with open(filepath, 'wb') as f:
            f.write(image_bytes)
        thumbnail_url = f'/static/thumbnails/{filename}'

    return jsonify({'status': 'generated', 'image_url': thumbnail_url, 'thumbnail_url': thumbnail_url})

# ─────────────────────────────────────────
#  HELPERS
# ─────────────────────────────────────────

def _signin_client_config():
    """OAuth client config for the sign-in client.

    Prefers the AUTOCLIP_SIGNIN_CLIENT env var (JSON, from Secret Manager)
    so the container needs no credentials/ directory. Falls back to the
    file on the VM, which has no such env var set. The file branch goes
    away with the VM.
    """
    raw = os.environ.get('AUTOCLIP_SIGNIN_CLIENT')
    if raw:
        return json.loads(raw)
    from pathlib import Path as _P
    with open(str(_P.home() / "cfb_clip_studio" / "credentials" / "autoclip_signin_client.json")) as f:
        return json.load(f)

def load_channel_token(yt_channel_id):
    """Read a channel's OAuth token from channels.token_data.

    Tokens moved off local disk in Phase 3.5c: they are per-tenant data
    with a lifecycle tied to channel connect/disconnect, so they live in
    the row they belong to rather than in credentials/tokens/*.json.
    Returns None when the channel has never been connected.
    """
    row = autoclip_db.get_db().execute(
        "SELECT token_data FROM channels WHERE youtube_channel_id=?",
        (yt_channel_id,)
    ).fetchone()
    if not row or not row['token_data']:
        return None
    data = row['token_data']
    if isinstance(data, str):
        data = json.loads(data)
    return data

def save_channel_token(yt_channel_id, data):
    """Persist a channel's OAuth token. Called on connect and after every
    refresh, so the stored access token stays current.
    """
    db = autoclip_db.get_db()
    db.execute(
        "UPDATE channels SET token_data=?::jsonb, updated_at=CURRENT_TIMESTAMP "
        "WHERE youtube_channel_id=?",
        (json.dumps(data), yt_channel_id)
    )
    db.commit()

def load_session(session_id):
    """Read session state from Postgres. Sessions moved off local disk in
    Phase 3.5a so that multiple Cloud Run instances share one source of
    truth; the old sessions/*.json files are no longer consulted.
    """
    row = autoclip_db.get_db().execute(
        "SELECT data FROM sessions WHERE session_id=?", (session_id,)
    ).fetchone()
    if not row:
        return None
    data = row['data']
    if isinstance(data, str):
        data = json.loads(data)
    return data

def save_session(session_id, data):
    """Upsert session state into Postgres. The row write is atomic, so a
    concurrent reader sees either the whole old value or the whole new one.

    Note this does NOT make read-modify-write safe: two requests that both
    load, mutate, and save the same session will still lose one set of
    changes. That race exists on local disk today; it gets more likely with
    more instances.
    """
    db = autoclip_db.get_db()
    db.execute(
        "INSERT INTO sessions (session_id, data) VALUES (?, ?::jsonb) "
        "ON CONFLICT (session_id) DO UPDATE SET data=EXCLUDED.data, "
        "updated_at=CURRENT_TIMESTAMP",
        (session_id, json.dumps(data))
    )
    db.commit()

def load_ads():
    path = ADS_DIR / 'ads.json'
    if path.exists():
        with open(path) as f:
            return json.load(f)
    return []

def save_ads(ads):
    """Atomic write - see save_session for rationale."""
    import os as _os, tempfile as _tempfile
    path = ADS_DIR / 'ads.json'
    fd, tmp = _tempfile.mkstemp(dir=str(ADS_DIR), prefix=".ads.", suffix=".tmp")
    try:
        with _os.fdopen(fd, 'w') as f:
            json.dump(ads, f, indent=2)
            f.flush()
            _os.fsync(f.fileno())
        _os.replace(tmp, path)
    except Exception:
        try:
            _os.unlink(tmp)
        except OSError:
            pass
        raise



# ─────────────────────────────────────────
#  YOUTUBE OAUTH CALLBACK
# ─────────────────────────────────────────

def _oauth_redirect_uri():
    """The OAuth callback URL for whichever host is serving this request.

    /authorize and /oauth2callback must produce the identical string or
    Google rejects the callback, so both call this. Every value it can
    return must also be registered on the OAuth client in the console.
    """
    base = _os_v42.environ.get('PUBLIC_BASE_URL', '').rstrip('/')
    if not base:
        base = request.url_root.rstrip('/').replace('http://', 'https://', 1)
    return base + '/oauth2callback'


OAUTH_REDIRECT   = 'https://autoclip.cloud/oauth2callback'


@app.route('/authorize')
def authorize():
    """Kick off YouTube OAuth to connect a channel. User must be signed in."""
    from google_auth_oauthlib.flow import Flow
    from pathlib import Path

    user = autoclip_auth.get_current_user()
    if not user:
        return redirect(url_for('auth.login'))

    flow = Flow.from_client_config(
        _signin_client_config(),
        scopes=[
            'https://www.googleapis.com/auth/youtube.upload',
            'https://www.googleapis.com/auth/youtube.readonly',
            'https://www.googleapis.com/auth/youtube',
            # This flow uses the sign-in OAuth client, and
            # include_granted_scopes='true' makes Google return the identity
            # scopes already granted at login. Declare them so the library's
            # scope-match check passes instead of raising on the union.
            'openid',
            'https://www.googleapis.com/auth/userinfo.email',
            'https://www.googleapis.com/auth/userinfo.profile',
        ]
    )
    flow.redirect_uri = _oauth_redirect_uri()

    auth_url, state = flow.authorization_url(
        access_type='offline',
        include_granted_scopes='true',
        prompt='consent select_account',
    )
    flask_session['yt_oauth_state'] = state
    flask_session['yt_oauth_code_verifier'] = getattr(flow, 'code_verifier', None)
    return redirect(auth_url)

@app.route('/oauth2callback')
def oauth2callback():
    """YouTube OAuth callback. Detects channel and saves per-channel token."""
    from google_auth_oauthlib.flow import Flow
    import json
    from pathlib import Path

    user = autoclip_auth.get_current_user()
    if not user:
        return redirect(url_for('auth.login'))

    # Load state saved during /authorize
    state = flask_session.get('yt_oauth_state')
    if not state:
        return "Missing OAuth state. Please retry from /channels.", 400

    flow = Flow.from_client_config(
        _signin_client_config(),
        scopes=[
            'https://www.googleapis.com/auth/youtube.upload',
            'https://www.googleapis.com/auth/youtube.readonly',
            'https://www.googleapis.com/auth/youtube',
            # This flow uses the sign-in OAuth client, and
            # include_granted_scopes='true' makes Google return the identity
            # scopes already granted at login. Declare them so the library's
            # scope-match check passes instead of raising on the union.
            'openid',
            'https://www.googleapis.com/auth/userinfo.email',
            'https://www.googleapis.com/auth/userinfo.profile',
        ],
        state=state,
    )
    flow.redirect_uri = _oauth_redirect_uri()

    saved_verifier = flask_session.pop('yt_oauth_code_verifier', None)
    if saved_verifier:
        flow.code_verifier = saved_verifier

    try:
        flow.fetch_token(authorization_response=request.url)
    except Exception as e:
        return f"OAuth token exchange failed: {e}", 400

    creds = flow.credentials

    # Ask YouTube which channel this token authorizes
    from googleapiclient.discovery import build
    yt = build('youtube', 'v3', credentials=creds)
    resp = yt.channels().list(part='snippet,status', mine=True).execute()
    items = resp.get('items', [])
    if not items:
        return "No YouTube channels returned. Did you pick a channel with content?", 400

    ch = items[0]
    channel_id = ch['id']
    title = ch['snippet']['title']
    long_uploads = ch.get('status', {}).get('longUploadsStatus') == 'allowed'

    handle = title.lower()
    handle = ''.join(c if c.isalnum() or c in '- ' else '' for c in handle)
    handle = '-'.join(handle.split())

    # Save token per channel
    tokens_dir = Path.home() / "cfb_clip_studio" / "credentials" / "tokens"
    tokens_dir.mkdir(parents=True, exist_ok=True)
    token_path_abs = tokens_dir / f"{channel_id}.json"
    with open(token_path_abs, 'w') as f:
        f.write(creds.to_json())

    token_path_rel = f"credentials/tokens/{channel_id}.json"

    # Register or update the channel in DB, assigning current user as owner
    existing = autoclip_db.get_channel_by_youtube_id(channel_id)
    if existing:
        autoclip_db.get_db().execute(
            "UPDATE channels SET title=?, handle=?, token_path=?, long_uploads_enabled=?, disconnected_at=NULL, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (title, handle, token_path_rel, 1 if long_uploads else 0, existing['id'])
        )
        autoclip_db.get_db().commit()
        # If the channel is unclaimed, assign to current user
        if existing['owner_user_id'] is None:
            autoclip_db.update_channel_owner(existing['id'], user['id'])
        else:
            # Existing owner - just grant current user access if they aren't owner
            if existing['owner_user_id'] != user['id']:
                autoclip_db.grant_channel_access(user['id'], existing['id'], 'uploader')
    else:
        ch_row = autoclip_db.create_channel(channel_id, title, handle, token_path_rel, owner_user_id=user['id'], long_uploads=long_uploads)
        autoclip_db.grant_channel_access(user['id'], ch_row['id'], 'owner')
    # Phase 3.5c: token of record is channels.token_data. Written after the
    # row exists so this covers both the update and the create branch. The
    # file above is still written as a rollback and is not read anymore.
    save_channel_token(channel_id, json.loads(creds.to_json()))

    return redirect(url_for('channels_page'))

@app.route('/clip-file/<filename>')
def serve_clip(filename):
    """Redirect to a signed GCS URL for the clip file. Parses filename to find session/segment."""
    # Filename shape: <session_id>_clip_<N>[.<suffix>].mp4
    m = re.match(r'([a-f0-9-]+)_clip_(\d+)(?:\.(ad))?\.mp4', filename)
    if not m:
        return 'Bad filename', 404
    session_id, seg_idx_str, ad_suffix = m.group(1), m.group(2), m.group(3)
    seg_idx = int(seg_idx_str)
    session = load_session(session_id)
    if not session or seg_idx >= len(session.get('segments', [])):
        return 'Session or segment not found', 404
    segment = session['segments'][seg_idx]

    # Access check — user must have channel access, or admin
    user = autoclip_auth.get_current_user()
    if not user:
        return redirect(url_for('auth.login'))
    if user['role'] != 'admin':
        ch_pk = session.get('channel_id')
        if ch_pk and not autoclip_db.user_has_channel_access(user['id'], ch_pk):
            return 'Forbidden', 403

    gcs_key = segment.get('clip_with_ad_gcs_key') if ad_suffix == 'ad' else segment.get('clip_gcs_key')
    if not gcs_key:
        # Legacy fallback: file still local
        legacy = BASE_DIR / 'static' / 'clips' / filename
        if legacy.exists():
            return send_from_directory(str(legacy.parent), legacy.name)
        return 'Clip not found', 404

    try:
        # ?download=1 signs with a Content-Disposition so the browser saves the
        # file instead of streaming it inline in the <video> element.
        if request.args.get('download'):
            _seg_title = (segment.get('title') or f'clip_{seg_idx + 1}')
            _safe = re.sub(r'[^A-Za-z0-9 ._-]', '', _seg_title).strip()[:80] or f'clip_{seg_idx + 1}'
            url = gcs_storage.signed_url(
                gcs_key, expires_seconds=3600, download_name=f'{_safe}.mp4')
        else:
            url = gcs_storage.signed_url(gcs_key, expires_seconds=3600)
        # A re-cut writes the same deterministic gcs_key, so without this the
        # browser reuses its cached redirect and shows the old video.
        _r = redirect(url)
        _r.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        _r.headers['Pragma'] = 'no-cache'
        return _r
    except Exception as e:
        return f'Failed to sign URL: {e}', 500

# ============================================================================
# Multi-tenant routes
# ============================================================================

@app.route('/api/channels/<int:channel_id>/disconnect', methods=['POST'])
def disconnect_channel(channel_id):
    """Owner-only. Revoke Google access and stop all activity for a channel.

    Does not delete the channel row, thumbnails, ads, or publish history -
    clips age out via the normal retention cycle, so reconnecting within
    that window restores the channel intact.
    """
    import requests as _rq
    user = autoclip_auth.get_current_user()
    if not user:
        return jsonify({'error': 'Not signed in'}), 401
    _is_admin = user.get('role') == 'admin'
    if not _is_admin and not autoclip_db.user_is_channel_owner(user['id'], channel_id):
        return jsonify({'error': 'Only the channel owner or an admin can disconnect it.'}), 403

    row = autoclip_db.get_db().execute(
        "SELECT youtube_channel_id, title FROM channels WHERE id=?", (channel_id,)
    ).fetchone()
    if not row:
        return jsonify({'error': 'Channel not found'}), 404
    yt_id = row['youtube_channel_id']

    # 1. Revoke at Google. Best effort - an already-invalid token still
    #    needs the local cleanup below to run.
    tok_path = BASE_DIR / 'credentials' / 'tokens' / ('%s.json' % yt_id)
    revoked = False
    if tok_path.exists():
        try:
            with open(tok_path) as f:
                _t = json.load(f)
            _secret = _t.get('refresh_token') or _t.get('token')
            if _secret:
                _resp = _rq.post('https://oauth2.googleapis.com/revoke',
                                 params={'token': _secret},
                                 headers={'content-type': 'application/x-www-form-urlencoded'},
                                 timeout=10)
                revoked = _resp.status_code == 200
        except Exception:
            app.logger.exception('revoke failed for channel %s', channel_id)

    # 2. Remove the local token
    try:
        if tok_path.exists():
            tok_path.unlink()
    except Exception:
        app.logger.exception('token unlink failed for channel %s', channel_id)

    # 3+4. Deactivate syncs and flag the channel, in one commit
    autoclip_db.mark_channel_disconnected(channel_id)
    app.logger.info('channel %s (%s) disconnected by user %s, revoked=%s',
                    channel_id, row['title'], user['id'], revoked)
    return jsonify({'status': 'disconnected', 'revoked_at_google': revoked})


@app.route('/api/channels/<int:channel_id>/delete', methods=['POST'])
def delete_channel(channel_id):
    """Admin-only, permanent. Requires the channel to be disconnected first.

    Deletes the channel row; FK cascades remove thumbnails_library, ads,
    channel_ad_config and user_channels. Sync configs are deleted
    explicitly first - their channel_id is ON DELETE SET NULL, so they
    would otherwise survive with a live playlist and API key.
    """
    user = autoclip_auth.get_current_user()
    if not user:
        return jsonify({'error': 'Not signed in'}), 401
    if user.get('role') != 'admin':
        return jsonify({'error': 'Admin only.'}), 403

    db = autoclip_db.get_db()
    row = db.execute(
        "SELECT title, disconnected_at FROM channels WHERE id=?", (channel_id,)
    ).fetchone()
    if not row:
        return jsonify({'error': 'Channel not found'}), 404
    if not row['disconnected_at']:
        return jsonify({'error': 'Disconnect the channel before deleting it.'}), 400

    db.execute("DELETE FROM audio_sync_configs WHERE channel_id=?", (channel_id,))
    db.execute("DELETE FROM channels WHERE id=?", (channel_id,))
    db.commit()
    app.logger.warning('channel %s (%s) PERMANENTLY DELETED by admin %s',
                       channel_id, row['title'], user['id'])
    return jsonify({'status': 'deleted'})


@app.route('/channels')
def channels_page():
    """User's channels list + connect new."""
    user = autoclip_auth.get_current_user()
    if user['role'] == 'admin':
        channels = autoclip_db.list_all_channels()
    else:
        channels = autoclip_db.list_channels_for_user(user['id'])
    return render_template('channels.html', current_user=user, channels=channels)



# __ADMIN_COSTS_V1__
@app.route('/admin/costs')
def admin_costs():
    """Admin-only: per-user cost, revenue and margin for a month."""
    user = autoclip_auth.get_current_user()
    if not user or user['role'] != 'admin':
        return "Forbidden", 403
    db = autoclip_db.get_db()
    month = request.args.get('month') or None
    exclude_founders = request.args.get('founders') != 'include'

    report = costs.margin_report(db, plans, month)

    if exclude_founders:
        keep = [u for u in report['users'] if u['id'] not in ADMIN_USER_IDS]
        rev = sum(u['revenue'] for u in keep)
        cost = sum(u['cost'] for u in keep)
        gross = rev - cost
        net = gross - costs.FIXED_MONTHLY
        paying = [u for u in keep if u['is_paying']]
        report = {
            'month': report['month'],
            'users': keep,
            'summary': {
                'revenue': rev, 'variable_cost': cost,
                'gross_profit': gross,
                'gross_margin_pct': (gross / rev * 100) if rev else None,
                'fixed_cost': costs.FIXED_MONTHLY,
                'net_profit': net,
                'net_margin_pct': (net / rev * 100) if rev else None,
                'paying_users': len(paying),
                'free_users': len(keep) - len(paying),
                'free_user_cost': sum(u['cost'] for u in keep if not u['is_paying']),
                'breakeven_users': None,
                # Carried over - this block rebuilds the summary from
                # scratch, so anything margin_report adds must be copied
                # here or it vanishes on the default view.
                'avg_publish': report['summary'].get('avg_publish'),
                'is_all_time': report['summary'].get('is_all_time'),
            },
        }

    return render_template(
        'admin_costs.html',
        current_user=user,
        report=report,
        months=costs.available_months(db),
        selected_month=month,
        exclude_founders=exclude_founders,
    )


@app.route('/api/admin/costs/<int:target_user_id>')
def admin_user_cost_detail(target_user_id):
    """Admin-only: one user's cost broken down by kind."""
    user = autoclip_auth.get_current_user()
    if not user or user['role'] != 'admin':
        return jsonify({'error': 'forbidden'}), 403
    db = autoclip_db.get_db()
    month = request.args.get('month') or None
    return jsonify(costs.user_costs(db, target_user_id, month))


@app.route('/admin/users')
def admin_users():
    """Admin: manage users."""
    user = autoclip_auth.get_current_user()
    if user['role'] != 'admin':
        return "Forbidden", 403
    users = autoclip_db.list_users()
    return render_template('admin_users.html', current_user=user, users=users)


@app.route('/api/admin/users/<int:user_id>/approve', methods=['POST'])
def admin_approve_user(user_id):
    user = autoclip_auth.get_current_user()
    if user['role'] != 'admin':
        return jsonify({'error': 'admin only'}), 403
    autoclip_db.set_user_approved(user_id, True)
    return jsonify({'status': 'approved'})


# __ADMIN_SET_TIER_V1__
@app.route('/api/admin/users/<int:user_id>/tier', methods=['POST'])
def admin_set_user_tier(user_id):
    user = autoclip_auth.get_current_user()
    if user['role'] != 'admin':
        return jsonify({'error': 'admin only'}), 403
    data = request.get_json() or {}
    video_tier = data.get('video_tier')
    audio_tier = data.get('audio_tier')
    if not video_tier and not audio_tier:
        return jsonify({'error': 'video_tier or audio_tier required'}), 400
    try:
        autoclip_db.set_user_tier(user_id, video_tier=video_tier, audio_tier=audio_tier)
    except AssertionError as _e:
        return jsonify({'error': str(_e)}), 400
    return jsonify({'status': 'ok'})


@app.route('/api/admin/users/<int:user_id>/unapprove', methods=['POST'])
def admin_unapprove_user(user_id):
    user = autoclip_auth.get_current_user()
    if user['role'] != 'admin':
        return jsonify({'error': 'admin only'}), 403
    autoclip_db.set_user_approved(user_id, False)
    return jsonify({'status': 'unapproved'})


# Admin "Delete" button for spam signups (2026-12-15). GET returns what a
# delete would remove plus anything blocking it, for the confirm dialog;
# POST deletes. The blockers (self, admins, live Stripe subscription,
# owned channels, running publish jobs) are re-checked inside
# autoclip_db.delete_user, so the dialog is not the only guard.
@app.route('/api/admin/users/<int:user_id>/delete', methods=['GET', 'POST'])
def admin_delete_user(user_id):
    user = autoclip_auth.get_current_user()
    if not user or user['role'] != 'admin':
        return jsonify({'error': 'admin only'}), 403
    if request.method == 'GET':
        plan = autoclip_db.user_delete_plan(user_id, user['id'])
        if plan is None:
            return jsonify({'error': 'User not found'}), 404
        return jsonify({k: plan[k] for k in ('user', 'blockers', 'counts')})
    try:
        plan = autoclip_db.delete_user(user_id, user['id'])
    except LookupError:
        return jsonify({'error': 'User not found'}), 404
    except ValueError as e:
        return jsonify({'error': str(e)}), 409
    except Exception as e:
        app.logger.exception('delete user %s failed', user_id)
        return jsonify({'error': 'Delete failed, nothing was changed: %s' % e}), 500
    # warning, not info: info is discarded in production and this is the
    # only record of who deleted whom.
    app.logger.warning('USER DELETED: id=%s email=%s by admin %s, counts=%s',
                       user_id, plan['user']['email'], user['id'], plan['counts'])
    return jsonify({'status': 'deleted', 'counts': plan['counts']})


# "Mark as spam" (2026-12-15): Harlan's ask after the Delete button - a
# deleted spammer could sign straight back in and get a new demo trial.
# Same purge and blockers as delete, but the row stays, blocked.
@app.route('/api/admin/users/<int:user_id>/spam', methods=['POST'])
def admin_mark_user_spam(user_id):
    user = autoclip_auth.get_current_user()
    if not user or user['role'] != 'admin':
        return jsonify({'error': 'admin only'}), 403
    try:
        plan = autoclip_db.mark_user_spam(user_id, user['id'])
    except LookupError:
        return jsonify({'error': 'User not found'}), 404
    except ValueError as e:
        return jsonify({'error': str(e)}), 409
    except Exception as e:
        app.logger.exception('mark spam %s failed', user_id)
        return jsonify({'error': 'Failed, nothing was changed: %s' % e}), 500
    app.logger.warning('USER MARKED SPAM: id=%s email=%s by admin %s, counts=%s',
                       user_id, plan['user']['email'], user['id'], plan['counts'])
    return jsonify({'status': 'blocked', 'counts': plan['counts']})


@app.route('/api/admin/users/<int:user_id>/unblock', methods=['POST'])
def admin_unblock_user(user_id):
    user = autoclip_auth.get_current_user()
    if not user or user['role'] != 'admin':
        return jsonify({'error': 'admin only'}), 403
    autoclip_db.unblock_user(user_id)
    app.logger.warning('USER UNBLOCKED: id=%s by admin %s', user_id, user['id'])
    return jsonify({'status': 'unblocked'})


@app.route('/api/admin/users/<int:user_id>/role', methods=['POST'])
def admin_set_user_role(user_id):
    user = autoclip_auth.get_current_user()
    if user['role'] != 'admin':
        return jsonify({'error': 'admin only'}), 403
    data = request.get_json() or {}
    role = data.get('role')
    if role not in ('member', 'admin'):
        return jsonify({'error': 'invalid role'}), 400
    autoclip_db.set_user_role(user_id, role)
    return jsonify({'status': 'updated', 'role': role})


@app.route('/admin/channels')
def admin_channels():
    """Admin: manage channels + assign owners."""
    user = autoclip_auth.get_current_user()
    if user['role'] != 'admin':
        return "Forbidden", 403
    channels = autoclip_db.list_all_channels()
    users = autoclip_db.list_users()
    # Enrich channels with owner info + user_channel list
    enriched = []
    for c in channels:
        owner = autoclip_db.get_user_by_id(c['owner_user_id']) if c['owner_user_id'] else None
        members = autoclip_db.list_users_for_channel(c['id'])
        enriched.append({**c, 'owner': owner, 'members': members})
    return render_template('admin_channels.html', current_user=user, channels=enriched, users=users)


@app.route('/api/admin/channels/<int:channel_id>/owner', methods=['POST'])
def admin_set_channel_owner(channel_id):
    user = autoclip_auth.get_current_user()
    if user['role'] != 'admin':
        return jsonify({'error': 'admin only'}), 403
    data = request.get_json() or {}
    new_owner_id = data.get('owner_user_id')
    if new_owner_id is None:
        return jsonify({'error': 'owner_user_id required'}), 400
    autoclip_db.update_channel_owner(channel_id, int(new_owner_id))
    return jsonify({'status': 'updated'})


@app.route('/api/admin/channels/<int:channel_id>/grant', methods=['POST'])
def admin_grant_channel(channel_id):
    user = autoclip_auth.get_current_user()
    if user['role'] != 'admin':
        return jsonify({'error': 'admin only'}), 403
    data = request.get_json() or {}
    target_user_id = data.get('user_id')
    role = data.get('role', 'uploader')
    if not target_user_id:
        return jsonify({'error': 'user_id required'}), 400
    autoclip_db.grant_channel_access(int(target_user_id), channel_id, role)
    return jsonify({'status': 'granted'})


@app.route('/api/admin/channels/<int:channel_id>/revoke', methods=['POST'])
def admin_revoke_channel(channel_id):
    user = autoclip_auth.get_current_user()
    if user['role'] != 'admin':
        return jsonify({'error': 'admin only'}), 403
    data = request.get_json() or {}
    target_user_id = data.get('user_id')
    if not target_user_id:
        return jsonify({'error': 'user_id required'}), 400
    autoclip_db.revoke_channel_access(int(target_user_id), channel_id)
    return jsonify({'status': 'revoked'})


# ============================================================================
# Usage helpers
# ============================================================================

def _current_period():
    """Calendar-month YYYY-MM."""
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime('%Y-%m')


def _get_usage(user_id, period=None):
    """Return {'clipping_shows', 'clipping_clips', 'audio_episodes'} for a user in a period."""
    period = period or _current_period()
    row = autoclip_db.get_db().execute(
        "SELECT clipping_shows, clipping_clips, audio_episodes FROM usage_monthly WHERE user_id=? AND period=?",
        (user_id, period)
    ).fetchone()
    if not row:
        return {'clipping_shows': 0, 'clipping_clips': 0, 'audio_episodes': 0}
    return dict(row)


def _increment_usage(user_id, field, amount=1):
    """Increment a usage counter. Auto-creates the row if missing."""
    period = _current_period()
    db = autoclip_db.get_db()
    db.execute(
        f"INSERT INTO usage_monthly (user_id, period, {field}) VALUES (?, ?, ?) "
        f"ON CONFLICT(user_id, period) DO UPDATE SET {field} = usage_monthly.{field} + ?",
        (user_id, period, amount, amount)
    )
    db.commit()


def _check_clipping_cap(user):
    """Return (ok, message). ok=False if user hit their monthly clipping cap."""
    if not user['has_clipping']:
        return False, "You don't have an active clipping subscription."
    cap = user.get('clipping_monthly_cap')
    if cap is None:
        return True, None  # unlimited
    usage = _get_usage(user['id'])
    if usage['clipping_shows'] >= cap:
        return False, f"You've reached this month's cap of {cap} shows."
    return True, None


# ============================================================================
# Account / usage routes
# ============================================================================

@app.route('/pricing')
def pricing_page():
    """Public pricing page. Shows tiers for video, audio, and bundles."""
    user = autoclip_auth.get_current_user()
    return render_template(
        'pricing.html',
        current_user=user,
        video_tiers=plans.VIDEO_TIERS,
        audio_tiers=plans.AUDIO_TIERS,
        bundle_tiers=plans.BUNDLE_TIERS,
        plan=plans.user_plan_summary(user) if user else {},
    )


@app.route('/account')
def account_page():
    """Show current user their subscription and usage."""
    user = autoclip_auth.get_current_user()
    usage = _get_usage(user['id'])
    audio_config_count = autoclip_db.get_db().execute(
        "SELECT COUNT(*) FROM audio_sync_configs WHERE user_id=?", (user['id'],)
    ).fetchone()[0]
    return render_template(
        'account.html',
        current_user=user,
        usage=usage,
        period=_current_period(),
        audio_config_count=audio_config_count,
        plan=plans.user_plan_summary(user),
    )


# ============================================================================
# Audio sync routes
# ============================================================================

def _audio_gate(user):
    """Return (ok, response) for audio route access."""
    if not user['has_audio']:
        from flask import request as _rq
        if _rq.path.startswith('/api/'):
            return False, (jsonify({'error': 'audio subscription required'}), 403)
        return False, render_template('feature_gated.html', current_user=user, feature='Audio Sync')
    return True, None


@app.route('/audio')
def audio_page():
    """List user's audio sync configs."""
    user = autoclip_auth.get_current_user()
    ok, resp = _audio_gate(user)
    if not ok:
        return resp
    if user['role'] == 'admin':
        configs = autoclip_db.get_db().execute(
            "SELECT c.*, u.email AS owner_email FROM audio_sync_configs c "
            "JOIN users u ON u.id = c.user_id ORDER BY c.created_at DESC"
        ).fetchall()
    else:
        configs = autoclip_db.get_db().execute(
            "SELECT * FROM audio_sync_configs WHERE user_id=? ORDER BY created_at DESC",
            (user['id'],)
        ).fetchall()
    configs = [dict(c) for c in configs]
    for c in configs:   # for the "Audio Ads: N" badge
        try:
            c['audio_ad_count'] = len(json.loads(c.get('audio_ad_slots') or '[]'))
        except Exception:
            c['audio_ad_count'] = 0
    channels = autoclip_db.list_channels_for_user(user['id']) if user['role'] != 'admin' else autoclip_db.list_all_channels()
    return render_template('audio.html', current_user=user, configs=configs, channels=channels)


@app.route('/api/audio/configs', methods=['POST'])
def create_audio_config():
    user = autoclip_auth.get_current_user()
    ok, resp = _audio_gate(user)
    if not ok:
        return resp
    data = request.get_json() or {}
    name = (data.get('name') or '').strip()
    channel_id = data.get('channel_id')
    playlist_id = (data.get('source_playlist_id') or '').strip()
    api_key = (data.get('destination_api_key') or '').strip()
    show_id = (data.get('destination_show_id') or '').strip()
    show_name = (data.get('destination_show_name') or '').strip()
    destination_type = (data.get('destination_type') or 'transistor').strip().lower()
    has_platform_ads = 1 if data.get('has_platform_ads') else 0
    ALLOWED_DESTINATIONS = ('transistor', 'buzzsprout', 'spreaker')
    if destination_type not in ALLOWED_DESTINATIONS:
        return jsonify({'error': 'unsupported destination_type; must be transistor, buzzsprout or spreaker'}), 400
    if not (name and channel_id and playlist_id and api_key and show_id):
        return jsonify({'error': 'name, channel_id, source_playlist_id, destination_api_key, destination_show_id required'}), 400
    ch = autoclip_db.get_channel_by_id(int(channel_id))
    if not ch:
        return jsonify({'error': 'channel not found'}), 400
    if user['role'] != 'admin' and not autoclip_db.user_has_channel_access(user['id'], ch['id']):
        return jsonify({'error': 'no access to that channel'}), 403
    db = autoclip_db.get_db()
    _sql = (
        "INSERT INTO audio_sync_configs "
        "(user_id, name, channel_id, source_youtube_channel_id, source_playlist_id, "
        " destination_type, destination_api_key, destination_show_id, destination_show_name, has_platform_ads, is_active) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)"
    )
    _params = (user['id'], name, ch['id'], ch['youtube_channel_id'], playlist_id,
               destination_type, api_key, show_id, show_name, has_platform_ads)
    if autoclip_db.is_postgres():
        new_id = db.insert_returning_id(_sql, _params)
    else:
        new_id = db.execute(_sql, _params).lastrowid
    # Set separately so the INSERT above stays as it was. NULL = no audio ads.
    _slots, _err = _clean_audio_ad_slots(db, data.get('audio_ad_slots'), ch['id'], playlist_id)
    if _err:
        db.rollback()
        return jsonify({'error': _err}), 400
    if _slots:
        db.execute("UPDATE audio_sync_configs SET audio_ad_slots=? WHERE id=?", (_slots, new_id))
    db.commit()
    return jsonify({'id': new_id, 'status': 'created'})


@app.route('/api/audio/configs/<int:config_id>', methods=['POST'])
def update_audio_config(config_id):
    user = autoclip_auth.get_current_user()
    ok, resp = _audio_gate(user)
    if not ok:
        return resp
    db = autoclip_db.get_db()
    row = db.execute("SELECT * FROM audio_sync_configs WHERE id=?", (config_id,)).fetchone()
    if not row:
        return jsonify({'error': 'config not found'}), 404
    if row['user_id'] != user['id'] and user['role'] != 'admin':
        return jsonify({'error': 'forbidden'}), 403
    data = request.get_json() or {}
    # Only update fields that were provided
    fields = []
    values = []
    for key in ('name', 'source_playlist_id', 'destination_api_key', 'destination_show_id', 'destination_show_name'):
        if key in data:
            fields.append(f"{key}=?")
            values.append(data[key])
    if 'is_active' in data:
        fields.append("is_active=?")
        values.append(1 if data['is_active'] else 0)
    if 'has_platform_ads' in data:
        fields.append("has_platform_ads=?")
        values.append(1 if data['has_platform_ads'] else 0)
    if 'audio_ad_slots' in data:
        _slots, _err = _clean_audio_ad_slots(
            db, data['audio_ad_slots'], row['channel_id'],
            data.get('source_playlist_id') or row['source_playlist_id'])
        if _err:
            return jsonify({'error': _err}), 400
        fields.append("audio_ad_slots=?")
        values.append(_slots)
    if not fields:
        return jsonify({'error': 'nothing to update'}), 400
    fields.append("updated_at=CURRENT_TIMESTAMP")
    values.append(config_id)
    db.execute(f"UPDATE audio_sync_configs SET {', '.join(fields)} WHERE id=?", values)
    db.commit()
    return jsonify({'status': 'updated'})


@app.route('/api/audio/configs/<int:config_id>/delete', methods=['POST'])
def delete_audio_config(config_id):
    user = autoclip_auth.get_current_user()
    db = autoclip_db.get_db()
    row = db.execute("SELECT * FROM audio_sync_configs WHERE id=?", (config_id,)).fetchone()
    if not row:
        return jsonify({'error': 'config not found'}), 404
    if row['user_id'] != user['id'] and user['role'] != 'admin':
        return jsonify({'error': 'forbidden'}), 403
    db.execute("DELETE FROM audio_sync_configs WHERE id=?", (config_id,))
    db.commit()
    return jsonify({'status': 'deleted'})


@app.route('/api/audio/configs/<int:config_id>/episodes', methods=['GET'])
def list_audio_episodes(config_id):
    """Recent synced-episode rows for one config, newest first."""
    user = autoclip_auth.get_current_user()
    ok, resp = _audio_gate(user)
    if not ok:
        return resp
    db = autoclip_db.get_db()
    row = db.execute("SELECT * FROM audio_sync_configs WHERE id=?", (config_id,)).fetchone()
    if not row:
        return jsonify({'error': 'config not found'}), 404
    if row['user_id'] != user['id'] and user['role'] != 'admin':
        return jsonify({'error': 'forbidden'}), 403
    rows = db.execute(
        "SELECT youtube_video_id, youtube_video_title, transistor_episode_id, "
        "status, error_message, synced_at "
        "FROM audio_synced_episodes WHERE config_id=? "
        "ORDER BY synced_at DESC LIMIT 50",
        (config_id,)
    ).fetchall()
    episodes = [{
        'youtube_video_id': r['youtube_video_id'],
        'video_title': r['youtube_video_title'],
        'episode_id': r['transistor_episode_id'],
        'status': r['status'] or 'success',
        'error_message': r['error_message'],
        'synced_at': r['synced_at'],
    } for r in rows]
    return jsonify({'episodes': episodes})


@app.route('/api/audio/configs/<int:config_id>/sync_now', methods=['POST'])
def sync_audio_config_now(config_id):
    """Queue a one-off sync for a single config.

    This used to Popen podcast_sync_worker.py with VM paths. After the Sep 3
    2026 Cloud Run cutover those paths didn't exist in the container, the
    subprocess died instantly, output went to DEVNULL, and only Popen() was
    checked, so the button reported success and did nothing until Dec 2026.
    The sync can't run here anyway: the proxy, yt-dlp and Deno live on the VM.
    So this only inserts an audio_sync_runs row with status='requested', and
    autoclip-sync-now.timer on the VM picks it up within a minute
    (podcast_sync_worker.py --pending-requests).

    Why a runs row and not a new column: the first version added
    audio_sync_configs.sync_requested_at, but the app's DB user (autoclip_app)
    doesn't own the tables (postgres does), so the ALTER was refused in prod on
    Dec 15 2026. Inserting rows needs no schema change, and nothing else reads
    audio_sync_runs except the 'running' check below.
    """
    user = autoclip_auth.get_current_user()
    ok, resp = _audio_gate(user)
    if not ok:
        return resp
    db = autoclip_db.get_db()
    row = db.execute("SELECT * FROM audio_sync_configs WHERE id=?", (config_id,)).fetchone()
    if not row:
        return jsonify({'error': 'config not found'}), 404
    if row['user_id'] != user['id'] and user['role'] != 'admin':
        return jsonify({'error': 'forbidden'}), 403
    # Run-lock: refuse if a run for this config started recently and is still 'running'.
    running = db.execute(
        "SELECT id FROM audio_sync_runs WHERE config_id=? AND status='running' "
        "AND started_at >= " + _recent_cutoff_30min() + " LIMIT 1",
        (config_id,)
    ).fetchone()
    if running:
        return jsonify({'error': 'A sync is already running for this config. Try again in a few minutes.'}), 409
    if not row['is_active']:
        return jsonify({'error': 'This sync is paused. Turn it on before syncing.'}), 409
    already = db.execute(
        "SELECT id FROM audio_sync_runs WHERE config_id=? AND status='requested' LIMIT 1",
        (config_id,)
    ).fetchone()
    if already:
        # Double-click or impatient re-press: one queued request is enough.
        return jsonify({'status': 'queued'})
    try:
        db.execute(
            "INSERT INTO audio_sync_runs (config_id, status) VALUES (?, 'requested')",
            (config_id,)
        )
        db.commit()
    except Exception as e:
        # warning, not info: info is discarded on Cloud Run.
        try:
            db.rollback()  # Postgres leaves the connection unusable otherwise
        except Exception:
            pass
        app.logger.warning(f"sync_now: could not queue config {config_id}: {e}")
        return jsonify({'error': 'could not queue sync'}), 500
    app.logger.warning(f"sync_now: queued config {config_id} for user {user['id']}")
    return jsonify({'status': 'queued'})


# ----------------------------------------------------------------------
# Live sync status for the Audio page (progress bar + ETA)
# ----------------------------------------------------------------------
# Added 2026-12-15. Sync Now used to answer "Queued, starts within a minute"
# and then go silent until the History list changed, often 10+ minutes later,
# so a customer couldn't tell a slow sync from a broken one (and for three
# months it really was broken, see sync_audio_config_now). The worker writes
# progress JSON into the running audio_sync_runs row's error_message (see
# SyncProgress in podcast_sync_worker.py for why that column); this reads it.
#
# Read-only: nothing here writes to the database, so it cannot change what the
# sync does.

# A progress write older than this means the worker died mid-run (SIGKILL, VM
# reboot) and left its row at 'running' forever. 45 min because one episode's
# download is a single step with no writes in between, and a 3-hour episode
# through the residential proxy can take a long time.
STALE_PROGRESS_SECONDS = 45 * 60
# A running row with no progress at all: either the VM still has the worker
# from before progress existed, or it crashed in the first seconds. Rows like
# that were already being left behind before this feature, so cap how long we
# keep saying "Syncing".
STALE_NO_PROGRESS_SECONDS = 2 * 60 * 60
# Sync Now waits for the VM's one-minute timer. Past this, it is almost
# certainly waiting for the hourly run to release the lock.
QUEUE_NORMAL_SECONDS = 150
_PROGRESS_PREFIX = "progress:"   # must match podcast_sync_worker.PROGRESS_PREFIX


def _historical_seconds_per_episode(db, config_id):
    """Average wall time per published episode over recent successful runs,
    or None. Includes playlist fetching, so it runs a little high, which is
    the right direction for an ETA."""
    rows = db.execute(
        "SELECT episodes_synced, "
        + autoclip_db.epoch_age_expr('started_at') + " AS s_age, "
        + autoclip_db.epoch_age_expr('finished_at') + " AS f_age "
        "FROM audio_sync_runs WHERE config_id=? AND status='success' "
        "AND episodes_synced > 0 AND finished_at IS NOT NULL "
        "ORDER BY id DESC LIMIT 10",
        (config_id,)
    ).fetchall()
    total_s, total_eps = 0.0, 0
    for r in rows:
        try:
            dur = float(r['s_age']) - float(r['f_age'])
        except (TypeError, ValueError):
            continue
        if dur > 0:
            total_s += dur
            total_eps += int(r['episodes_synced'])
    return (total_s / total_eps) if total_eps else None


def _sync_status_for(db, config_id):
    out = {'config_id': config_id, 'state': 'idle'}

    last = db.execute(
        "SELECT status, episodes_synced, error_message, "
        + autoclip_db.epoch_age_expr('finished_at') + " AS ago "
        "FROM audio_sync_runs WHERE config_id=? AND status IN ('success','error') "
        "AND finished_at IS NOT NULL ORDER BY id DESC LIMIT 1",
        (config_id,)
    ).fetchone()
    if last:
        msg = last['error_message'] or ''
        out['last'] = {
            'status': last['status'],
            'episodes_synced': last['episodes_synced'] or 0,
            'message': '' if msg.startswith(_PROGRESS_PREFIX) else msg[:300],
            'ago_s': int(float(last['ago'] or 0)),
        }

    running = db.execute(
        "SELECT id, error_message, "
        + autoclip_db.epoch_age_expr('started_at') + " AS age "
        "FROM audio_sync_runs WHERE config_id=? AND status='running' "
        "ORDER BY id DESC LIMIT 1",
        (config_id,)
    ).fetchone()
    if running:
        age = float(running['age'] or 0)
        msg = running['error_message'] or ''
        prog = None
        if msg.startswith(_PROGRESS_PREFIX):
            try:
                prog = json.loads(msg[len(_PROGRESS_PREFIX):])
            except ValueError:
                prog = None
        now = time.time()
        if prog and now - float(prog.get('updated') or 0) < STALE_PROGRESS_SECONDS:
            out['state'] = 'running'
            out['running'] = _running_view(db, config_id, prog, age, now)
        elif not prog and age < STALE_NO_PROGRESS_SECONDS:
            out['state'] = 'running'
            out['running'] = {'elapsed_s': int(age), 'stage': 'checking',
                              'total': None, 'percent': None, 'eta_s': None}

    if out['state'] != 'running':
        queued = db.execute(
            "SELECT " + autoclip_db.epoch_age_expr('started_at') + " AS age "
            "FROM audio_sync_runs WHERE config_id=? AND status='requested' "
            "ORDER BY id LIMIT 1",
            (config_id,)
        ).fetchone()
        if queued:
            qage = int(float(queued['age'] or 0))
            out['state'] = 'queued'
            out['queued'] = {'age_s': qage,
                             'waiting_on_other_sync': qage > QUEUE_NORMAL_SECONDS}
    return out


def _running_view(db, config_id, prog, age, now):
    """Turn the worker's raw counters into a percent and an ETA.

    ETA basis, best first: this run's own seconds per minute of audio (download
    and upload time scale with episode length), then this run's seconds per
    episode, then recent runs' seconds per episode. With none of those, no ETA:
    a made-up number is worse than "estimating".
    """
    total = prog.get('total')
    done = int(prog.get('done') or 0)
    cur = prog.get('current') or None
    ep_secs = [float(x) for x in (prog.get('ep_seconds') or [])]
    ep_audio = [float(x) for x in (prog.get('ep_audio_sec') or [])]
    cur_elapsed = (now - float(prog['ep_started'])) if prog.get('ep_started') else 0.0
    remaining_eps = max(0, (total or 0) - done)

    per_ep_est = None      # expected wall seconds for the current episode
    eta = None
    basis = None
    if ep_secs and sum(ep_audio) > 0 and prog.get('remaining_audio_sec'):
        rate = sum(ep_secs) / sum(ep_audio)
        eta = rate * float(prog['remaining_audio_sec']) - cur_elapsed
        if cur and cur.get('audio_sec'):
            per_ep_est = rate * float(cur['audio_sec'])
        basis = 'this_run'
    elif ep_secs:
        per_ep_est = sum(ep_secs) / len(ep_secs)
        eta = per_ep_est * remaining_eps - cur_elapsed
        basis = 'this_run'
    else:
        hist = _historical_seconds_per_episode(db, config_id)
        if hist:
            per_ep_est = hist
            eta = hist * remaining_eps - cur_elapsed
            basis = 'history'

    percent = None
    if total:
        frac = 0.0
        if cur and per_ep_est:
            # Cap the current episode at 95% so the bar never claims done early.
            frac = min(cur_elapsed / per_ep_est, 0.95)
        percent = round(100.0 * (done + frac) / total, 1)
    elif total == 0:
        percent = 100.0

    return {
        'elapsed_s': int(age),
        'stage': prog.get('stage') or 'checking',
        'total': total,
        'done': done,
        'published': int(prog.get('published') or 0),
        'failed': int(prog.get('failed') or 0),
        'current': ({'title': cur.get('title') or '', 'index': cur.get('index'),
                     'step': cur.get('step') or ''} if cur else None),
        'percent': percent,
        # 0 when we've overrun the estimate; the page says "finishing up".
        'eta_s': (max(0, int(eta)) if eta is not None and remaining_eps else None),
        'eta_basis': basis,
    }


@app.route('/api/audio/sync_status', methods=['GET'])
def audio_sync_status():
    """Live sync state for the given configs (?ids=1,2,3). Polled by the Audio
    page every few seconds while a sync is queued or running."""
    user = autoclip_auth.get_current_user()
    ok, resp = _audio_gate(user)
    if not ok:
        return resp
    try:
        ids = [int(x) for x in (request.args.get('ids') or '').split(',') if x.strip()][:50]
    except ValueError:
        return jsonify({'error': 'bad ids'}), 400
    db = autoclip_db.get_db()
    out = []
    for cid in ids:
        row = db.execute("SELECT user_id FROM audio_sync_configs WHERE id=?", (cid,)).fetchone()
        if not row or (row['user_id'] != user['id'] and user['role'] != 'admin'):
            continue
        try:
            out.append(_sync_status_for(db, cid))
        except Exception as e:
            # warning, not info: info is discarded on Cloud Run.
            app.logger.warning(f"sync_status: config {cid} failed: {e}")
            try:
                db.rollback()   # keep the connection usable for the next id
            except Exception:
                pass
    return jsonify({'configs': out})


@app.route('/api/audio/transistor/shows', methods=['POST'])
def list_transistor_shows():
    """Given a Transistor API key, return the shows it can access.
    Used during config creation so the user picks from a dropdown."""
    user = autoclip_auth.get_current_user()
    ok, resp = _audio_gate(user)
    if not ok:
        return resp
    import requests as _rq
    data = request.get_json() or {}
    api_key = (data.get('api_key') or '').strip()
    if not api_key:
        return jsonify({'error': 'api_key required'}), 400
    try:
        r = _rq.get('https://api.transistor.fm/v1/shows',
                    headers={'x-api-key': api_key}, timeout=15)
        r.raise_for_status()
        payload = r.json()
        shows = []
        for item in payload.get('data', []):
            shows.append({
                'id': item['id'],
                'title': item.get('attributes', {}).get('title', 'Untitled'),
            })
        return jsonify({'shows': shows})
    except Exception as e:
        return jsonify({'error': f'Transistor API call failed: {e}'}), 400


# ============================================================================
# Admin: manage entitlements per user
# ============================================================================

@app.route('/api/admin/users/<int:user_id>/entitlements', methods=['POST'])
def admin_set_entitlements(user_id):
    user = autoclip_auth.get_current_user()
    if user['role'] != 'admin':
        return jsonify({'error': 'admin only'}), 403
    data = request.get_json() or {}
    fields, values = [], []
    for key in ('has_clipping', 'has_audio'):
        if key in data:
            fields.append(f"{key}=?")
            values.append(1 if data[key] else 0)
    for key in ('clipping_monthly_cap', 'audio_monthly_cap'):
        if key in data:
            fields.append(f"{key}=?")
            values.append(int(data[key]) if data[key] not in (None, '', 'null') else None)
    if not fields:
        return jsonify({'error': 'nothing to update'}), 400
    values.append(user_id)
    autoclip_db.get_db().execute(
        f"UPDATE users SET {', '.join(fields)} WHERE id=?", values
    )
    autoclip_db.get_db().commit()
    return jsonify({'status': 'updated'})



# ============================================================================
# Clip editor helpers + routes
# ============================================================================

def _get_youtube_api_key():
    """Read YouTube Data API v3 key from the credentials directory."""
    p = BASE_DIR / 'credentials' / 'youtube_api_key.txt'
    if p.exists():
        return p.read_text().strip()
    return None


def _fetch_channel_recent_content(youtube_channel_id, max_results=15):
    """Return (titles, descriptions) as two lists of strings. Empty on failure."""
    import requests as _rq
    api_key = _get_youtube_api_key()
    if not api_key or not youtube_channel_id:
        return [], []
    try:
        # First get the uploads playlist id
        r1 = _rq.get('https://www.googleapis.com/youtube/v3/channels',
                     params={'part': 'contentDetails', 'id': youtube_channel_id, 'key': api_key},
                     timeout=15)
        r1.raise_for_status()
        items = r1.json().get('items', [])
        if not items:
            return [], []
        uploads_playlist = items[0]['contentDetails']['relatedPlaylists']['uploads']

        # Then get recent items
        r2 = _rq.get('https://www.googleapis.com/youtube/v3/playlistItems',
                     params={'part': 'snippet', 'playlistId': uploads_playlist,
                             'maxResults': max_results, 'key': api_key},
                     timeout=15)
        r2.raise_for_status()
        items = r2.json().get('items', [])
        titles = [it['snippet'].get('title', '') for it in items if it.get('snippet')]
        descs = [it['snippet'].get('description', '')[:500] for it in items if it.get('snippet')]
        return titles, descs
    except Exception as e:
        app.logger.warning(f"Failed to fetch channel content: {e}")
        return [], []




# __DESCRIPTION_COMPOSER_V1__
DESCRIPTION_ORDERS = {
    'ai_ads_base': ('ai', 'ads', 'base'),
    'base_ai_ads': ('base', 'ai', 'ads'),
    'ai_base_ads': ('ai', 'base', 'ads'),
}


def compose_youtube_description(session, segment, ai_text=None, channel_row=None):
    """
    Assemble the final YouTube description from three parts:
      ai   - AI-generated text about this specific clip
      ads  - description_text of whichever intro/mid/outro ads are selected
      base - the channel's base_description boilerplate

    Order is per-channel (channels.description_order). Missing parts are
    skipped, not left as blank gaps. Result is clamped to YouTube's 5000
    char limit.
    """
    d = autoclip_db.get_db()

    if channel_row is None:
        cid = session.get('channel_id')
        if cid:
            channel_row = d.execute(
                "SELECT base_description, description_order FROM channels WHERE id=?",
                (cid,)
            ).fetchone()
    ch = dict(channel_row) if channel_row else {}

    order_key = (ch.get('description_order') or 'ai_ads_base')
    order = DESCRIPTION_ORDERS.get(order_key, DESCRIPTION_ORDERS['ai_ads_base'])

    # AI part: explicit arg wins, else whatever is already on the segment
    ai = (ai_text if ai_text is not None else segment.get('description')) or ''
    ai = ai.strip()

    # Ads part: the segment's explicitly-chosen description ads.
    # Deliberately NOT intro/mid/outro - video placement and description
    # blurbs are independent choices.
    ad_ids = list(segment.get('description_ad_ids') or [])
    ad_texts, seen = [], set()
    for aid in ad_ids:
        if not aid or aid in seen:
            continue
        seen.add(aid)
        row = d.execute("SELECT description_text FROM ads WHERE id=?", (aid,)).fetchone()
        if row:
            t = (dict(row).get('description_text') or '').strip()
            if t and t not in ad_texts:
                ad_texts.append(t)
    ads = "\n\n".join(ad_texts)

    base = (ch.get('base_description') or '').strip()

    parts = {'ai': ai, 'ads': ads, 'base': base}
    chunks = [parts[k] for k in order if parts.get(k)]
    out = "\n\n".join(chunks).strip()
    return out[:5000]



# __TRACKED_CHAT_V1__
def tracked_chat(_user_id=None, _session_id=None, _segment_index=None, **kwargs):
    """
    client.chat.completions.create with automatic cost recording.
    Cost tracking never breaks the call - a logging failure is swallowed.
    """
    resp = client.chat.completions.create(**kwargs)
    try:
        if _user_id is None:
            # All call sites are inside request handlers, so the session
            # cookie identifies the user without threading ids through.
            try:
                _u = autoclip_auth.get_current_user()
                _user_id = _u['id'] if _u else None
            except Exception:
                _user_id = None
        if _user_id:
            costs.record_gpt_text(
                autoclip_db.get_db(), _user_id, resp,
                model=kwargs.get('model', 'gpt-4o'),
                session_id=_session_id, segment_index=_segment_index)
    except Exception:
        app.logger.exception('gpt cost record failed')
    return resp


def tracked_claude(_user_id=None, _session_id=None, _segment_index=None, **kwargs):
    """anthropic_client.messages.create with automatic cost recording.

    Mirrors tracked_chat. Cost tracking never breaks the call.
    """
    resp = anthropic_client.messages.create(**kwargs)
    try:
        if _user_id is None:
            try:
                _u = autoclip_auth.get_current_user()
                _user_id = _u['id'] if _u else None
            except Exception:
                _user_id = None
        if _user_id:
            costs.record_claude_text(
                autoclip_db.get_db(), _user_id, resp,
                model=kwargs.get('model', SEGMENT_MODEL),
                session_id=_session_id, segment_index=_segment_index)
            app.logger.info('CLAUDE_COST recorded user=%s session=%s in=%s out=%s',
                            _user_id, _session_id,
                            getattr(getattr(resp, 'usage', None), 'input_tokens', '?'),
                            getattr(getattr(resp, 'usage', None), 'output_tokens', '?'))
        else:
            app.logger.warning('CLAUDE_COST skipped: no user_id resolved, session=%s', _session_id)
    except Exception:
        app.logger.exception('claude cost record failed')
    return resp
# __SEGMENT_TRANSCRIPT_V1__
def segment_transcript_text(session, segment, max_chars=3000):
    """
    Return the transcript text spoken inside a segment's time window.

    Segments do NOT carry their own 'transcript' key - the transcript lives
    at the session root as a list of {start, end, text} lines. Every AI
    prompt used to read segment.get('transcript') and silently get '',
    so titles/descriptions were generated with no knowledge of the clip.
    """
    lines = session.get('transcript') or []
    if not lines:
        return (session.get('full_text') or '')[:max_chars]

    start = float(segment.get('start_time') or segment.get('start') or 0)
    end = float(segment.get('end_time') or segment.get('end') or 0)
    if end <= start:
        return (session.get('full_text') or '')[:max_chars]

    out = []
    for ln in lines:
        try:
            ls = float(ln.get('start', 0))
            le = float(ln.get('end', ls))
        except (TypeError, ValueError):
            continue
        # any overlap with the window
        if le >= start and ls <= end:
            t = (ln.get('text') or '').strip()
            if t:
                out.append(t)
    text = " ".join(out).strip()
    if not text:
        return (session.get('full_text') or '')[:max_chars]
    return text[:max_chars]


@app.route('/api/regenerate_title/<session_id>', methods=['POST'])
def regenerate_title(session_id):
    """Generate 3 alternate title options for a segment, matching channel style."""
    session = load_session(session_id)
    if not session:
        return jsonify({'error': 'Session not found'}), 404
    data = request.get_json() or {}
    segment_index = int(data.get('segment_index', 0))
    segment = session['segments'][segment_index]

    # Get channel's recent titles for style matching
    channel_yt_id = session.get('channel_youtube_id')
    titles, _ = _fetch_channel_recent_content(channel_yt_id) if channel_yt_id else ([], [])

    # Build the prompt
    transcript_snippet = segment_transcript_text(session, segment, 2000)
    style_examples = "\n".join(f"- {t}" for t in titles[:10]) if titles else "(no examples available)"

    prompt = f"""Generate 3 YouTube video title options for this clip segment.

Match the style of these recent titles from the same channel:
{style_examples}

Segment transcript excerpt:
{transcript_snippet}

Return ONLY a JSON array of 3 title strings. No preamble, no markdown, just the JSON array.
Example format: ["Title one", "Title two", "Title three"]
"""

    # Uses global `client`
    try:
        resp = tracked_chat(
            model="gpt-4o",
            messages=[{"role": "user", "content": prompt}],
            temperature=0.9,
        )
        text = resp.choices[0].message.content.strip()
        # Strip markdown fences if the model added them
        # Strip markdown fences robustly (handles ```json ... ``` and ``` ... ```)
        text = text.strip()
        if text.startswith('```'):
            # Remove opening fence line (```json or just ```)
            text = text.split('\n', 1)[1] if '\n' in text else text[3:]
        if text.endswith('```'):
            text = text[:-3]
        text = text.strip()
        options = json.loads(text)
        if not isinstance(options, list) or len(options) < 1:
            raise ValueError("Bad response format")
        return jsonify({'options': options[:3]})
    except Exception as e:
        return jsonify({'error': f'Title generation failed: {e}'}), 500


@app.route('/api/regenerate_description/<session_id>', methods=['POST'])
def regenerate_description(session_id):
    """Generate 3 alternate description options for a segment."""
    session = load_session(session_id)
    if not session:
        return jsonify({'error': 'Session not found'}), 404
    data = request.get_json() or {}
    segment_index = int(data.get('segment_index', 0))
    segment = session['segments'][segment_index]

    channel_yt_id = session.get('channel_youtube_id')
    _, descs = _fetch_channel_recent_content(channel_yt_id) if channel_yt_id else ([], [])

    transcript_snippet = segment_transcript_text(session, segment, 3000)
    style_examples = "\n---\n".join(descs[:5]) if descs else "(no examples available)"

    prompt = f"""Generate 3 YouTube video description options for this clip segment.

Match the style, length, and formatting of these recent descriptions from the same channel:
{style_examples}

Segment transcript:
{transcript_snippet}

Return ONLY a JSON array of 3 description strings. No preamble, no markdown.
"""

    # Uses global `client`
    try:
        resp = tracked_chat(
            model="gpt-4o",
            messages=[{"role": "user", "content": prompt}],
            temperature=0.85,
        )
        text = resp.choices[0].message.content.strip()
        # Strip markdown fences robustly (handles ```json ... ``` and ``` ... ```)
        text = text.strip()
        if text.startswith('```'):
            # Remove opening fence line (```json or just ```)
            text = text.split('\n', 1)[1] if '\n' in text else text[3:]
        if text.endswith('```'):
            text = text[:-3]
        text = text.strip()
        options = json.loads(text)
        if not isinstance(options, list):
            raise ValueError("Bad response")
        return jsonify({'options': options[:3]})
    except Exception as e:
        return jsonify({'error': f'Description generation failed: {e}'}), 500


@app.route('/api/update_segment/<session_id>', methods=['POST'])
def update_segment(session_id):
    """Update fields on a segment (start, end, title, description)."""
    session = load_session(session_id)
    if not session:
        return jsonify({'error': 'Session not found'}), 404
    data = request.get_json() or {}
    segment_index = int(data.get('segment_index', 0))
    if segment_index >= len(session['segments']):
        return jsonify({'error': 'segment_index out of range'}), 400

    segment = session['segments'][segment_index]
    # Capture the pre-edit boundaries so we can tell an actual time change from
    # a save that merely echoes the existing start/end back (which every
    # title/description/thumbnail save does).
    try:
        _old_s = float(segment.get('start_time') if segment.get('start_time') is not None else segment.get('start') or 0)
        _old_e = float(segment.get('end_time') if segment.get('end_time') is not None else segment.get('end') or 0)
    except (TypeError, ValueError):
        _old_s = _old_e = None
    for key in ('start', 'end', 'title', 'description'):
        if key in data:
            segment[key] = data[key]
    # Also write to *_time canonical names used elsewhere
    if 'start' in data:
        segment['start_time'] = float(data['start'])
    if 'end' in data:
        segment['end_time'] = float(data['end'])
    # A time change invalidates any clip already cut from the old boundaries.
    # execute_all only cuts when clip_gcs_key is missing, so clearing it here
    # is what makes the re-cut happen. Without this the user edits the times,
    # sees them saved, and still publishes the original cut.
    _times_changed = False
    if ('start' in data or 'end' in data) and _old_s is not None:
        try:
            _times_changed = (
                abs(float(segment.get('start_time') or 0) - _old_s) > 0.001
                or abs(float(segment.get('end_time') or 0) - _old_e) > 0.001
            )
        except (TypeError, ValueError):
            _times_changed = True
    if 'start' in data or 'end' in data:
        try:
            _s = float(segment.get('start_time') or 0)
            _e = float(segment.get('end_time') or 0)
        except (TypeError, ValueError):
            return jsonify({'error': 'start/end must be numeric'}), 400
        if _e <= _s:
            return jsonify({'error': f'end ({_e}) must be greater than start ({_s})'}), 400
        if _times_changed and (segment.get('clip_gcs_key') or segment.get('clip_path')):
            app.logger.info(
                f'segment {segment_index} of {session_id}: times changed, '
                f'invalidating clip for re-cut')
            segment['clip_gcs_key'] = None
            segment['clip_path'] = None
            segment['clip_file'] = None

    save_session(session_id, session)
    return jsonify({'status': 'updated', 'segment': segment})


@app.route('/api/upload_custom_thumbnail/<session_id>', methods=['POST'])
def upload_custom_thumbnail(session_id):
    """Accept a user-uploaded image as the thumbnail for a segment. Saves to GCS."""
    session = load_session(session_id)
    if not session:
        return jsonify({'error': 'Session not found'}), 404
    if 'file' not in request.files:
        return jsonify({'error': 'No file uploaded'}), 400
    f = request.files['file']
    if not f.filename:
        return jsonify({'error': 'Empty file'}), 400
    segment_index = int(request.form.get('segment_index', 0))
    if segment_index >= len(session['segments']):
        return jsonify({'error': 'segment_index out of range'}), 400

    yt_channel_id = session.get('channel_youtube_id')
    ext = f.filename.rsplit('.', 1)[-1].lower() if '.' in f.filename else 'png'
    if ext not in ('png', 'jpg', 'jpeg', 'webp'):
        ext = 'png'

    file_bytes = f.read()
    # Normalize user-uploaded thumbnails to YouTube's 1280x720 (same as AI-generated)
    file_bytes = _resize_thumbnail_to_youtube(file_bytes)
    ext = 'png'  # helper always returns PNG bytes

    if yt_channel_id:
        import hashlib
        digest = hashlib.md5(file_bytes).hexdigest()[:12]
        gcs_key = gcs_storage.thumbnail_key(yt_channel_id, f'{digest}_upload', ext=ext)
        content_type = 'image/png'
        gcs_storage.upload_bytes_to_gcs(file_bytes, gcs_key, content_type=content_type)
        thumbnail_url = f'/api/thumbnail-url?key={gcs_key}'

        # Register in library
        try:
            internal_ch = autoclip_db.get_db().execute(
                'SELECT id FROM channels WHERE youtube_channel_id=?', (yt_channel_id,)
            ).fetchone()
            if internal_ch:
                _u = autoclip_auth.get_current_user()
                autoclip_db.get_db().execute(
                    autoclip_db.insert_or_ignore(
                        'INSERT OR IGNORE INTO thumbnails_library (channel_id, gcs_key, source_type, source_session_id, source_segment_index, created_by_user_id) '
                        'VALUES (?, ?, ?, ?, ?, ?)'),
                    (internal_ch['id'], gcs_key, 'uploaded', session_id, segment_index, _u['id'] if _u else None)
                )
                autoclip_db.get_db().commit()
        except Exception:
            pass

        session['segments'][segment_index]['thumbnail_gcs_key'] = gcs_key
    else:
        # Legacy local fallback
        fname = f'custom_{session_id}_{segment_index}.{ext}'
        thumb_path = BASE_DIR / 'static' / 'thumbnails' / fname
        thumb_path.parent.mkdir(parents=True, exist_ok=True)
        with open(thumb_path, 'wb') as out:
            out.write(file_bytes)
        thumbnail_url = f'/static/thumbnails/{fname}'

    session['segments'][segment_index]['thumbnail_url'] = thumbnail_url
    save_session(session_id, session)
    return jsonify({'status': 'uploaded', 'thumbnail_url': thumbnail_url})

@app.route('/api/execute_all/<session_id>', methods=['POST'])
def execute_all(session_id):
    """For each segment: cut clip if missing, generate title/description/thumbnail if missing.

    __AUTOCLIP_EXECUTE_ALL_V2__

    Sequential, blocking. Returns a summary of what was done and any errors.
    Requires the session to have channel_youtube_id (post-Phase-1 sessions).
    Legacy sessions without a channel bail with a clear message.
    """
    session = load_session(session_id)
    if not session:
        return jsonify({'error': 'Session not found'}), 404

    channel_yt_id = session.get('channel_youtube_id')
    summary = {
        'cut': 0, 'titles': 0, 'descriptions': 0, 'thumbnails': 0,
        'skipped': 0, 'errors': []
    }

    if not channel_yt_id:
        return jsonify({
            'status': 'error',
            'summary': summary,
            'error': ('This session has no channel assigned. Execute All requires a '
                      'channel — reupload the source video through /channels or use '
                      'the manual per-segment buttons instead.')
        }), 400

    # Style examples fetched once per session (title + description generation)
    try:
        _titles_examples, _descs_examples = _fetch_channel_recent_content(channel_yt_id)
    except Exception as _e:
        app.logger.warning(f'Style-example fetch failed: {_e}')
        _titles_examples, _descs_examples = [], []
    _title_style = "\n".join(f"- {t}" for t in _titles_examples[:10]) if _titles_examples else "(no examples available)"
    _desc_style = "\n---\n".join(_descs_examples[:5]) if _descs_examples else "(no examples available)"

    import base64
    import hashlib

    for i, segment in enumerate(session.get('segments', [])):
        # Canonical field names, with legacy fallback
        start = segment.get('start_time')
        if start is None:
            start = segment.get('start')
        end = segment.get('end_time')
        if end is None:
            end = segment.get('end')

        if start is None or end is None:
            summary['errors'].append(f'Segment {i+1}: missing start_time/end_time')
            summary['skipped'] += 1
            continue

        # -- 1. Cut clip if missing --
        has_gcs = bool(segment.get('clip_gcs_key'))
        _local = segment.get('clip_path')
        has_local = bool(_local) and os.path.exists(_local) if _local else False

        if not has_gcs and not has_local:
            try:
                source_video = get_video_input(session)
                _is_url = bool(source_video) and str(source_video).startswith('http')
                if not source_video or (not _is_url and not os.path.exists(source_video)):
                    summary['errors'].append(
                        f'Segment {i+1} cut: source video not found on disk')
                    continue

                duration = float(end) - float(start)
                if duration <= 0:
                    summary['errors'].append(
                        f'Segment {i+1} cut: non-positive duration {duration}')
                    continue

                _tmp_dir = tempfile.mkdtemp(prefix='autoclip_execall_')
                _local_clip = os.path.join(_tmp_dir, f'{session_id}_clip_{i}.mp4')

                proc = subprocess.run([
                    'ffmpeg',
                    '-ss', str(start),
                    '-i', source_video,
                    '-t', str(duration),
                    '-c:v', 'copy',
                    '-c:a', 'copy',
                    '-avoid_negative_ts', 'make_zero',
                    '-y', _local_clip
                ], capture_output=True, text=True, timeout=1800)

                if proc.returncode != 0:
                    summary['errors'].append(
                        f'Segment {i+1} cut: ffmpeg exit {proc.returncode}: {(proc.stderr or "")[-200:]}')
                    try:
                        import shutil as _sh
                        _sh.rmtree(_tmp_dir, ignore_errors=True)
                    except Exception:
                        pass
                    continue

                gcs_key = gcs_storage.clip_key(channel_yt_id, session_id, i)
                gcs_storage.upload_file_to_gcs(_local_clip, gcs_key, content_type='video/mp4')

                segment['clip_gcs_key'] = gcs_key
                segment['clip_file'] = f'{session_id}_clip_{i}.mp4'
                segment['clip_path'] = None
                segment['clip_version'] = int(time.time())
                summary['cut'] += 1

                try:
                    import shutil as _sh
                    _sh.rmtree(_tmp_dir, ignore_errors=True)
                except Exception:
                    pass
            except Exception as e:
                summary['errors'].append(f'Segment {i+1} cut: {e}')
                continue

        # -- 2. Title if missing --
        if not segment.get('title'):
            try:
                transcript_snippet = segment_transcript_text(session, segment, 2000)
                prompt = (
                    "Generate a single YouTube video title for this clip segment.\n\n"
                    "Match the style of these recent titles from the same channel:\n"
                    f"{_title_style}\n\n"
                    "Segment transcript excerpt:\n"
                    f"{transcript_snippet}\n\n"
                    "Return ONLY the title text, no quotes, no markdown, no preamble."
                )
                resp = tracked_chat(
                    model="gpt-4o",
                    messages=[{"role": "user", "content": prompt}],
                    temperature=0.7,
                )
                new_title = resp.choices[0].message.content.strip()
                if len(new_title) >= 2 and new_title[0] in ('"', "'") and new_title[-1] == new_title[0]:
                    new_title = new_title[1:-1]
                segment['title'] = new_title[:100]
                summary['titles'] += 1
            except Exception as e:
                summary['errors'].append(f'Segment {i+1} title: {e}')

        # -- 3. Description if missing --
        if not segment.get('description'):
            try:
                transcript_snippet = segment_transcript_text(session, segment, 3000)
                prompt = (
                    "Generate a YouTube video description (2-3 sentences) for this clip segment.\n\n"
                    "Match the style, length, and formatting of these recent descriptions from the same channel:\n"
                    f"{_desc_style}\n\n"
                    "Segment transcript:\n"
                    f"{transcript_snippet}\n\n"
                    "Return ONLY the description text, no markdown, no preamble."
                )
                resp = tracked_chat(
                    model="gpt-4o",
                    messages=[{"role": "user", "content": prompt}],
                    temperature=0.7,
                )
                segment['description'] = resp.choices[0].message.content.strip()
                summary['descriptions'] += 1
            except Exception as e:
                summary['errors'].append(f'Segment {i+1} description: {e}')

        # -- 4. Thumbnail if missing --
        has_thumb = bool(segment.get('thumbnail_gcs_key')) or bool(segment.get('thumbnail_url'))
        if not has_thumb:
            try:
                _title = segment.get('title', '') or ''
                _topic = (segment.get('description', '') or '')[:200]
                thumb_prompt = (
                    "Generate a YouTube thumbnail for a college football podcast video.\n"
                    f"Title: {_title}\n"
                    f"Topic: {_topic}\n"
                    "Style: Bold, high energy sports thumbnail. Dark or team-colored background. "
                    "Dramatic lighting. Text overlay space. No people required, focus on energy and drama. "
                    "Make it look like a premium college football YouTube thumbnail. "
                    "CRITICAL - NO LOGOS: Do NOT invent, draw, or include any logos, wordmarks, network bugs, team marks, helmet logos, or brand insignia of any kind. Generated logos look fake and are not the real channel branding. Use color, lighting, and typography for energy instead of logo-like marks."
                )
                _bstyle = _channel_thumbnail_style(channel_yt_id)
                if _bstyle:
                    thumb_prompt = (
                        f"CHANNEL STYLE (apply to all thumbnails): {_bstyle}\n"
                        + thumb_prompt)
                _bu = autoclip_auth.get_current_user()
                _bdb = autoclip_db.get_db()
                _bok, _bwhy = plans.can_generate_thumbnail(_bu, _bdb, session_id, i)
                if not _bok:
                    summary['errors'].append(f'Segment {i+1} thumbnail: {_bwhy}')
                    raise RuntimeError(_bwhy)
                img_resp = client.images.generate(
                    model=IMAGE_MODEL,
                    prompt=thumb_prompt,
                    size='1536x1024',
                    quality='high',
                    n=1
                )
                plans.log_thumbnail_generation(_bdb, _bu['id'], session_id, i,
                                               IMAGE_MODEL, 'high')
                image_bytes = base64.b64decode(img_resp.data[0].b64_json)
                image_bytes = _resize_thumbnail_to_youtube(image_bytes)
                digest = hashlib.md5(image_bytes).hexdigest()[:12]
                thumb_key = gcs_storage.thumbnail_key(channel_yt_id, digest, ext='png')
                gcs_storage.upload_bytes_to_gcs(image_bytes, thumb_key, content_type='image/png')

                # Register in library (best-effort)
                try:
                    _ch_row = autoclip_db.get_db().execute(
                        'SELECT id FROM channels WHERE youtube_channel_id=?', (channel_yt_id,)
                    ).fetchone()
                    if _ch_row:
                        _u = autoclip_auth.get_current_user()
                        autoclip_db.get_db().execute(
                            autoclip_db.insert_or_ignore(
                                'INSERT OR IGNORE INTO thumbnails_library '
                                '(channel_id, gcs_key, source_type, source_session_id, source_segment_index, created_by_user_id) '
                                'VALUES (?, ?, ?, ?, ?, ?)'),
                            (_ch_row['id'], thumb_key, 'generated', session_id, i, _u['id'] if _u else None)
                        )
                        autoclip_db.get_db().commit()
                except Exception as _re:
                    app.logger.warning(f'thumbnail library register failed (seg {i}): {_re}')

                segment['thumbnail_gcs_key'] = thumb_key
                segment['thumbnail_url'] = f'/api/thumbnail-url?key={thumb_key}'
                summary['thumbnails'] += 1
            except Exception as e:
                summary['errors'].append(f'Segment {i+1} thumbnail: {e}')

    # Persist all changes
    try:
        save_session(session_id, session)
    except Exception as e:
        summary['errors'].append(f'Session save: {e}')
        return jsonify({'status': 'error', 'summary': summary}), 500

    return jsonify({'status': 'ok', 'summary': summary})


# ============================================================================
# End clip editor routes
# ============================================================================


# ============================================================================
# GCS-backed URL + library routes
# ============================================================================

@app.route('/api/thumbnail-url')
def thumbnail_signed_redirect():
    """Redirect the caller to a fresh signed URL for a thumbnail GCS key."""
    key = request.args.get('key', '')
    if not key or not key.startswith('thumbnails/'):
        return 'Bad key', 400
    user = autoclip_auth.get_current_user()
    if not user:
        return redirect(url_for('auth.login'))
    # Access check: key format = thumbnails/<yt_channel_id>/thumb_<hash>.png
    parts = key.split('/')
    if len(parts) < 3:
        return 'Bad key', 400
    yt_channel_id = parts[1]
    if user['role'] != 'admin':
        if not autoclip_db.user_has_channel_access_by_yt_id(user['id'], yt_channel_id):
            return 'Forbidden', 403
    try:
        url = gcs_storage.signed_url(key, expires_seconds=3600)
        return redirect(url)
    except Exception as e:
        return f'Failed: {e}', 500


@app.route('/api/thumbnail-download')
def thumbnail_key_download():
    """Stream a thumbnail by GCS key with an attachment header so the browser
    saves it instead of navigating to it. Mirrors the auth of
    /api/thumbnail-url. The library route is keyed on thumbnails_library.id,
    which the clips page does not have - it only has the key."""
    key = request.args.get('key', '')
    if not key or not key.startswith('thumbnails/'):
        return 'Bad key', 400
    user = autoclip_auth.get_current_user()
    if not user:
        return redirect(url_for('auth.login'))
    parts = key.split('/')
    if len(parts) < 3:
        return 'Bad key', 400
    yt_channel_id = parts[1]
    if user['role'] != 'admin':
        if not autoclip_db.user_has_channel_access_by_yt_id(user['id'], yt_channel_id):
            return 'Forbidden', 403
    try:
        import io as _io
        from flask import send_file as _send_file
        data = gcs_storage.download_bytes(key)
        ext = os.path.splitext(key)[1].lower() or '.png'
        mime = {'.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
                '.webp': 'image/webp'}.get(ext, 'application/octet-stream')
        base = os.path.basename(key)
        base = re.sub(r'[^A-Za-z0-9._-]+', '_', base) or ('thumbnail' + ext)
        name = request.args.get('name', '').strip()
        if name:
            name = re.sub(r'[^A-Za-z0-9._-]+', '_', name)
            base = name if name.lower().endswith(ext) else name + ext
        return _send_file(_io.BytesIO(data), mimetype=mime,
                          as_attachment=True, download_name=base)
    except Exception as e:
        app.logger.exception('thumbnail key download failed')
        return f'Failed: {e}', 500
@app.route('/api/thumbnails/library')
def thumbnails_library_list():
    """List thumbnails visible to the current user.

    Query params:
      channel_id       Optional. Filter to a single internal channels.id.
      style_ref_only   Optional. '1' returns only rows tagged is_style_reference.
    Response items include a short-lived signed display_url.
    """
    user = autoclip_auth.get_current_user()
    channel_id = request.args.get('channel_id')
    style_only = request.args.get('style_ref_only') == '1'
    db = autoclip_db.get_db()

    where = []
    params = []
    joins = "JOIN channels c ON c.id = t.channel_id"
    if user['role'] != 'admin':
        joins += " JOIN user_channels uc ON uc.channel_id = c.id"
        where.append("uc.user_id = ?")
        params.append(user['id'])
    if channel_id:
        where.append("t.channel_id = ?")
        try:
            params.append(int(channel_id))
        except (TypeError, ValueError):
            return jsonify({'error': 'channel_id must be int'}), 400
    if style_only:
        where.append("COALESCE(t.is_style_reference, 0) = 1")

    where_clause = ("WHERE " + " AND ".join(where)) if where else ""
    sql = (
        "SELECT t.*, c.title AS channel_title FROM thumbnails_library t "
        + joins + " " + where_clause +
        " ORDER BY t.created_at DESC"
    )
    rows = db.execute(sql, params).fetchall()

    result = []
    for r in rows:
        d = dict(r)
        try:
            d['display_url'] = gcs_storage.signed_url(
                d['gcs_key'], expires_seconds=3600
            )
        except Exception as e:
            app.logger.warning(f"signed_url failed for {d.get('gcs_key')}: {e}")
            d['display_url'] = None
        result.append(d)
    return jsonify({'thumbnails': result})


@app.route('/api/thumbnails/<int:thumb_id>/delete', methods=['POST'])
def thumbnails_library_delete(thumb_id):
    user = autoclip_auth.get_current_user()
    db = autoclip_db.get_db()
    row = db.execute("SELECT * FROM thumbnails_library WHERE id=?", (thumb_id,)).fetchone()
    if not row:
        return jsonify({'error': 'not found'}), 404
    # Access check
    if user['role'] != 'admin':
        if not autoclip_db.user_has_channel_access(user['id'], row['channel_id']):
            return jsonify({'error': 'forbidden'}), 403
    # Delete from GCS
    try:
        gcs_storage.delete_from_gcs(row['gcs_key'])
    except Exception as e:
        app.logger.warning(f'GCS delete failed for {row["gcs_key"]}: {e}')
    db.execute("DELETE FROM thumbnails_library WHERE id=?", (thumb_id,))
    db.commit()
    return jsonify({'status': 'deleted'})


@app.route('/api/thumbnails/<int:thumb_id>/download')
def thumbnails_library_download(thumb_id):
    """Redirect to a signed URL flagged as attachment (browser will download)."""
    user = autoclip_auth.get_current_user()
    db = autoclip_db.get_db()
    row = db.execute("SELECT * FROM thumbnails_library WHERE id=?", (thumb_id,)).fetchone()
    if not row:
        return 'not found', 404
    if user['role'] != 'admin':
        if not autoclip_db.user_has_channel_access(user['id'], row['channel_id']):
            return 'forbidden', 403
    # Stream with an attachment header. Redirecting to a signed URL just
    # navigates the browser to the image, which renders it instead of saving.
    try:
        import io as _io
        from flask import send_file as _send_file
        d = dict(row)
        key = d['gcs_key']
        data = gcs_storage.download_bytes(key)
        ext = os.path.splitext(key)[1].lower() or '.png'
        mime = {'.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
                '.webp': 'image/webp', '.gif': 'image/gif'}.get(ext, 'application/octet-stream')
        base = (d.get('display_name') or f'thumbnail_{thumb_id}').strip()
        base = re.sub(r'[^A-Za-z0-9._-]+', '_', base) or f'thumbnail_{thumb_id}'
        if not base.lower().endswith(ext):
            base += ext
        return _send_file(_io.BytesIO(data), mimetype=mime,
                          as_attachment=True, download_name=base)
    except Exception as e:
        app.logger.exception('thumbnail download failed')
        return f'Failed: {e}', 500


@app.route('/api/thumbnails/library/upload', methods=['POST'])
def thumbnails_library_upload():
    """Upload a thumbnail image directly to the library (GCS-backed)."""
    user = autoclip_auth.get_current_user()
    channel_id_raw = request.form.get('channel_id')
    if not channel_id_raw:
        return jsonify({'error': 'channel_id required'}), 400
    try:
        channel_id = int(channel_id_raw)
    except (TypeError, ValueError):
        return jsonify({'error': 'channel_id must be int'}), 400

    if user['role'] != 'admin':
        if not autoclip_db.user_has_channel_access(user['id'], channel_id):
            return jsonify({'error': 'forbidden'}), 403

    if 'file' not in request.files:
        return jsonify({'error': 'file required (multipart field "file")'}), 400
    f = request.files['file']
    if not f or not f.filename:
        return jsonify({'error': 'empty file'}), 400

    ext = f.filename.rsplit('.', 1)[-1].lower() if '.' in f.filename else 'png'
    if ext == 'jpg':
        ext = 'jpeg'
    if ext not in ('png', 'jpeg', 'webp'):
        return jsonify({'error': f'unsupported extension {ext}'}), 400
    content_type = f'image/{ext}'

    db = autoclip_db.get_db()
    ch = db.execute(
        "SELECT youtube_channel_id FROM channels WHERE id=?", (channel_id,)
    ).fetchone()
    if not ch:
        return jsonify({'error': 'channel not found'}), 404
    yt_channel_id = ch['youtube_channel_id']

    import hashlib
    data = f.read()
    if not data:
        return jsonify({'error': 'file is empty'}), 400
    if len(data) > 20 * 1024 * 1024:
        return jsonify({'error': 'file too large (max 20MB)'}), 400
    digest = hashlib.md5(data).hexdigest()[:12]
    store_ext = 'png' if ext == 'jpeg' else ext  # normalize ext used in GCS key
    gcs_key = gcs_storage.thumbnail_key(yt_channel_id, digest, ext=store_ext)

    try:
        gcs_storage.upload_bytes_to_gcs(data, gcs_key, content_type=content_type)
    except Exception as e:
        app.logger.exception('GCS upload failed')
        return jsonify({'error': f'gcs upload failed: {e}'}), 500

    try:
        _sql = autoclip_db.insert_or_ignore(
            "INSERT OR IGNORE INTO thumbnails_library "
            "(channel_id, gcs_key, source_type, source_session_id, source_segment_index, "
            "created_by_user_id, is_style_reference) "
            "VALUES (?, ?, 'uploaded', NULL, NULL, ?, 1)"
        )
        _params = (channel_id, gcs_key, user['id'])
        if autoclip_db.is_postgres():
            # ON CONFLICT DO NOTHING returns no row when ignored -> None,
            # which falls through to the SELECT below, same as sqlite's 0.
            thumb_id = db.insert_returning_id(_sql, _params)
        else:
            thumb_id = db.execute(_sql, _params).lastrowid
        db.commit()
        if not thumb_id:
            row = db.execute(
                "SELECT id FROM thumbnails_library WHERE gcs_key=?", (gcs_key,)
            ).fetchone()
            thumb_id = row['id'] if row else None
    except Exception as e:
        app.logger.exception('DB insert failed')
        return jsonify({'error': f'db insert failed: {e}'}), 500

    return jsonify({'status': 'uploaded', 'id': thumb_id, 'gcs_key': gcs_key})


@app.route('/api/thumbnails/<int:thumb_id>/toggle_style_ref', methods=['POST'])
def thumbnails_library_toggle_style_ref(thumb_id):
    """Flip the is_style_reference flag on a library thumbnail.

    Body (JSON, optional): {"is_style_reference": true|false}
    If omitted, toggles the current value.
    """
    user = autoclip_auth.get_current_user()
    db = autoclip_db.get_db()
    row = db.execute(
        "SELECT * FROM thumbnails_library WHERE id=?", (thumb_id,)
    ).fetchone()
    if not row:
        return jsonify({'error': 'not found'}), 404
    if user['role'] != 'admin':
        if not autoclip_db.user_has_channel_access(user['id'], row['channel_id']):
            return jsonify({'error': 'forbidden'}), 403
    payload = request.get_json(silent=True) or {}
    if 'is_style_reference' in payload:
        new_val = 1 if payload['is_style_reference'] else 0
    else:
        new_val = 0 if (row['is_style_reference'] or 0) else 1
    db.execute(
        "UPDATE thumbnails_library SET is_style_reference=? WHERE id=?",
        (new_val, thumb_id)
    )
    db.commit()
    return jsonify({'status': 'ok', 'is_style_reference': new_val})


# ============================================================================
# ADS LIBRARY — GCS-backed, channel-scoped (Phase 3a)
# ============================================================================

@app.route('/api/ads/library')
def ads_library_list():
    """List ads for a channel + current intro/outro assignments."""
    user = autoclip_auth.get_current_user()
    channel_id = request.args.get('channel_id')
    if not channel_id:
        return jsonify({'ads': [], 'intro_ad_id': None, 'outro_ad_id': None,
                        'mid_ad_id': None, 'audio_ad_ids': [],
                        'max_audio_ads': MAX_AUDIO_ADS_PER_CHANNEL})
    try:
        channel_id = int(channel_id)
    except (TypeError, ValueError):
        return jsonify({'error': 'channel_id must be int'}), 400

    db = autoclip_db.get_db()
    if user['role'] != 'admin':
        if not autoclip_db.user_has_channel_access(user['id'], channel_id):
            return jsonify({'error': 'forbidden'}), 403

    rows = db.execute(
        "SELECT a.*, c.title AS channel_title FROM ads a "
        "JOIN channels c ON c.id = a.channel_id "
        "WHERE a.channel_id = ? ORDER BY a.created_at DESC",
        (channel_id,)
    ).fetchall()

    cfg = db.execute(
        "SELECT intro_ad_id, outro_ad_id, mid_ad_id "
        "FROM channel_ad_config WHERE channel_id=?",
        (channel_id,)
    ).fetchone()
    intro_id = cfg['intro_ad_id'] if cfg else None
    outro_id = cfg['outro_ad_id'] if cfg else None
    mid_id = cfg['mid_ad_id'] if cfg else None

    result = []
    for r in rows:
        d = dict(r)
        try:
            d['display_url'] = gcs_storage.signed_url(d['gcs_key'], expires_seconds=3600)
        except Exception as e:
            app.logger.warning(f"signed_url failed for {d.get('gcs_key')}: {e}")
            d['display_url'] = None
        if d['id'] == intro_id:
            d['role'] = 'intro'
        elif d['id'] == outro_id:
            d['role'] = 'outro'
        elif d['id'] == mid_id:
            d['role'] = 'mid'
        else:
            d['role'] = 'none'
        result.append(d)

    return jsonify({
        'ads': result,
        'intro_ad_id': intro_id,
        'outro_ad_id': outro_id,
        'mid_ad_id': mid_id,
        # Audio Ad is a per-ad flag (up to MAX_AUDIO_ADS_PER_CHANNEL), not a
        # single channel role, so it travels on each ad as is_audio_ad.
        'audio_ad_ids': [d['id'] for d in result if d.get('is_audio_ad')],
        'max_audio_ads': MAX_AUDIO_ADS_PER_CHANNEL,
    })


@app.route('/api/ads/library/signed-url', methods=['POST'])
def ads_library_signed_url():
    """Mint a signed PUT URL so the browser uploads an ad straight to GCS.

    Cloud Run caps a request body at 32MB, so the multipart path below
    fails on anything larger. Here the bytes never touch the app: the
    browser PUTs to GCS and then calls /register. The key uses a random
    token rather than a content hash, since the server never sees the file.
    """
    user = autoclip_auth.get_current_user()
    data = request.get_json(silent=True) or {}
    try:
        channel_id = int(data.get('channel_id'))
    except (TypeError, ValueError):
        return jsonify({'error': 'channel_id must be int'}), 400
    if user['role'] != 'admin':
        if not autoclip_db.user_has_channel_access(user['id'], channel_id):
            return jsonify({'error': 'forbidden'}), 403
    filename = (data.get('filename') or 'ad.mp4').strip()
    display_name = (data.get('display_name') or filename).strip() or filename
    ext = filename.rsplit('.', 1)[-1].lower() if '.' in filename else 'mp4'
    if ext not in ('mp3', 'mp4', 'wav', 'm4a', 'mpeg', 'webm', 'aac', 'ogg'):
        return jsonify({'error': f'unsupported extension {ext}'}), 400
    ct_map = {
        'mp3': 'audio/mpeg', 'mpeg': 'audio/mpeg', 'wav': 'audio/wav',
        'mp4': 'video/mp4', 'm4a': 'audio/mp4', 'webm': 'video/webm',
        'aac': 'audio/aac', 'ogg': 'audio/ogg',
    }
    content_type = ct_map.get(ext, 'application/octet-stream')
    row = autoclip_db.get_db().execute(
        "SELECT youtube_channel_id FROM channels WHERE id=?", (channel_id,)
    ).fetchone()
    if not row:
        return jsonify({'error': 'channel not found'}), 404
    slug = ''.join(c if c.isalnum() else '_' for c in display_name)[:40].strip('_') or 'ad'
    token = uuid.uuid4().hex[:10]
    gcs_key = f"ads/{row['youtube_channel_id']}/{slug}_{token}.{ext}"
    return jsonify({
        'gcs_key': gcs_key,
        'content_type': content_type,
        'signed_url': gcs_helper.generate_upload_url(gcs_key, content_type),
    })


@app.route('/api/ads/library/register', methods=['POST'])
def ads_library_register():
    """Register an ad the browser already PUT to GCS via a signed URL.

    ffprobe reads the signed read URL over HTTPS rather than a local file,
    so a large ad is never downloaded into the container.
    """
    user = autoclip_auth.get_current_user()
    data = request.get_json(silent=True) or {}
    try:
        channel_id = int(data.get('channel_id'))
    except (TypeError, ValueError):
        return jsonify({'error': 'channel_id must be int'}), 400
    if user['role'] != 'admin':
        if not autoclip_db.user_has_channel_access(user['id'], channel_id):
            return jsonify({'error': 'forbidden'}), 403
    gcs_key = (data.get('gcs_key') or '').strip()
    if not gcs_key.startswith('ads/'):
        return jsonify({'error': 'bad gcs_key'}), 400
    display_name = (data.get('display_name') or gcs_key.rsplit('/', 1)[-1]).strip()
    content_type = data.get('content_type') or 'application/octet-stream'

    # The browser knows the size from the File object and sends it, which
    # avoids a metadata round trip to GCS just to record one number.
    try:
        size_bytes = int(data.get('file_size_bytes') or 0) or None
    except (TypeError, ValueError):
        size_bytes = None

    duration = None
    try:
        import json as _json
        _read = gcs_storage.signed_url(gcs_key, expires_seconds=900)
        proc = subprocess.run(
            ['ffprobe', '-v', 'quiet', '-print_format', 'json',
             '-show_format', _read],
            capture_output=True, text=True, timeout=60
        )
        if proc.returncode == 0:
            dur_str = (_json.loads(proc.stdout or '{}')
                       .get('format', {}).get('duration'))
            if dur_str:
                duration = float(dur_str)
    except Exception as e:
        app.logger.warning('ffprobe over signed URL failed for ad: %s', e)

    db = autoclip_db.get_db()
    try:
        _sql = autoclip_db.insert_or_ignore(
            "INSERT OR IGNORE INTO ads "
            "(channel_id, gcs_key, display_name, duration_sec, file_size_bytes, "
            "content_type, created_by_user_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)"
        )
        _params = (channel_id, gcs_key, display_name, duration, size_bytes,
                   content_type, user['id'])
        if autoclip_db.is_postgres():
            ad_id = db.insert_returning_id(_sql, _params)
        else:
            ad_id = db.execute(_sql, _params).lastrowid
        db.commit()
        if not ad_id:
            row = db.execute("SELECT id FROM ads WHERE gcs_key=?", (gcs_key,)).fetchone()
            ad_id = row['id'] if row else None
    except Exception as e:
        app.logger.exception('DB insert failed for ad register')
        return jsonify({'error': f'db insert failed: {e}'}), 500

    return jsonify({
        'status': 'uploaded',
        'id': ad_id,
        'gcs_key': gcs_key,
        'display_name': display_name,
        'duration_sec': duration,
        'file_size_bytes': size_bytes,
        'content_type': content_type,
    })


@app.route('/api/ads/library/upload', methods=['POST'])
def ads_library_upload():
    """Upload a new ad file to GCS + register in DB with ffprobe duration."""
    user = autoclip_auth.get_current_user()
    channel_id_raw = request.form.get('channel_id')
    if not channel_id_raw:
        return jsonify({'error': 'channel_id required'}), 400
    try:
        channel_id = int(channel_id_raw)
    except (TypeError, ValueError):
        return jsonify({'error': 'channel_id must be int'}), 400

    if user['role'] != 'admin':
        if not autoclip_db.user_has_channel_access(user['id'], channel_id):
            return jsonify({'error': 'forbidden'}), 403

    if 'file' not in request.files:
        return jsonify({'error': 'file required'}), 400
    f = request.files['file']
    if not f or not f.filename:
        return jsonify({'error': 'empty file'}), 400

    display_name = (request.form.get('display_name') or f.filename).strip()
    if not display_name:
        display_name = f.filename

    ext = f.filename.rsplit('.', 1)[-1].lower() if '.' in f.filename else 'mp4'
    if ext not in ('mp3', 'mp4', 'wav', 'm4a', 'mpeg', 'webm', 'aac', 'ogg'):
        return jsonify({'error': f'unsupported extension {ext}'}), 400

    ct_map = {
        'mp3': 'audio/mpeg', 'mpeg': 'audio/mpeg',
        'wav': 'audio/wav',
        'mp4': 'video/mp4', 'm4a': 'audio/mp4',
        'webm': 'video/webm',
        'aac': 'audio/aac',
        'ogg': 'audio/ogg',
    }
    content_type = ct_map.get(ext, 'application/octet-stream')

    db = autoclip_db.get_db()
    ch = db.execute(
        "SELECT youtube_channel_id FROM channels WHERE id=?", (channel_id,)
    ).fetchone()
    if not ch:
        return jsonify({'error': 'channel not found'}), 404
    yt_channel_id = ch['youtube_channel_id']

    import hashlib
    data = f.read()
    if not data:
        return jsonify({'error': 'file is empty'}), 400
    if len(data) > 200 * 1024 * 1024:
        return jsonify({'error': 'file too large (max 200MB)'}), 400
    digest = hashlib.md5(data).hexdigest()[:10]
    slug = ''.join(c if c.isalnum() else '_' for c in display_name)[:40].strip('_') or 'ad'
    gcs_key = f"ads/{yt_channel_id}/{slug}_{digest}.{ext}"

    # Best-effort duration via ffprobe
    duration = None
    import tempfile, subprocess, json as _json
    tmp_fd, tmp_path = tempfile.mkstemp(suffix=f'.{ext}', prefix='autoclip_ad_probe_')
    try:
        with os.fdopen(tmp_fd, 'wb') as tmp_f:
            tmp_f.write(data)
        proc = subprocess.run(
            ['ffprobe', '-v', 'quiet', '-print_format', 'json', '-show_format', tmp_path],
            capture_output=True, text=True, timeout=15
        )
        if proc.returncode == 0:
            parsed = _json.loads(proc.stdout or '{}')
            dur_str = parsed.get('format', {}).get('duration')
            if dur_str:
                duration = float(dur_str)
    except Exception as e:
        app.logger.warning(f'ffprobe failed for ad: {e}')
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass

    try:
        gcs_storage.upload_bytes_to_gcs(data, gcs_key, content_type=content_type)
    except Exception as e:
        app.logger.exception('GCS upload failed for ad')
        return jsonify({'error': f'gcs upload failed: {e}'}), 500

    try:
        _sql = autoclip_db.insert_or_ignore(
            "INSERT OR IGNORE INTO ads "
            "(channel_id, gcs_key, display_name, duration_sec, file_size_bytes, "
            "content_type, created_by_user_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)"
        )
        _params = (channel_id, gcs_key, display_name, duration, len(data),
                   content_type, user['id'])
        if autoclip_db.is_postgres():
            ad_id = db.insert_returning_id(_sql, _params)
        else:
            ad_id = db.execute(_sql, _params).lastrowid
        db.commit()
        if not ad_id:
            row = db.execute("SELECT id FROM ads WHERE gcs_key=?", (gcs_key,)).fetchone()
            ad_id = row['id'] if row else None
    except Exception as e:
        app.logger.exception('DB insert failed for ad')
        return jsonify({'error': f'db insert failed: {e}'}), 500

    return jsonify({
        'status': 'uploaded',
        'id': ad_id,
        'gcs_key': gcs_key,
        'display_name': display_name,
        'duration_sec': duration,
        'file_size_bytes': len(data),
        'content_type': content_type
    })


@app.route('/api/ads/library/<int:ad_id>/delete', methods=['POST'])
def ads_library_delete(ad_id):
    """Delete an ad from GCS and DB. FK cascade auto-clears intro/outro roles."""
    user = autoclip_auth.get_current_user()
    db = autoclip_db.get_db()
    row = db.execute("SELECT * FROM ads WHERE id=?", (ad_id,)).fetchone()
    if not row:
        return jsonify({'error': 'not found'}), 404
    if user['role'] != 'admin':
        if not autoclip_db.user_has_channel_access(user['id'], row['channel_id']):
            return jsonify({'error': 'forbidden'}), 403
    # A sync whose audio ad slot points at a deleted ad fails every episode
    # (by design, so it never publishes ad-free by accident), so refuse the
    # delete while a sync still uses it and say which one.
    import json as _json
    for c in db.execute("SELECT name, audio_ad_slots FROM audio_sync_configs "
                        "WHERE channel_id=? AND audio_ad_slots IS NOT NULL",
                        (row['channel_id'],)).fetchall():
        try:
            if any(int(s.get('ad_id') or 0) == ad_id for s in _json.loads(c['audio_ad_slots'])):
                return jsonify({'error': f'This ad is used by the audio sync "{c["name"]}". '
                                         'Remove it there first.'}), 400
        except Exception:
            continue
    try:
        gcs_storage.delete_from_gcs(row['gcs_key'])
    except Exception as e:
        app.logger.warning(f'GCS delete failed for {row["gcs_key"]}: {e}')
    db.execute("DELETE FROM ads WHERE id=?", (ad_id,))
    db.commit()
    return jsonify({'status': 'deleted'})



# __DESCRIPTION_TEXT_ENDPOINTS_V1__
@app.route('/api/ads/library/<int:ad_id>/description', methods=['POST'])
def ads_library_set_description(ad_id):
    """Set the description blurb injected into YouTube descriptions when this
    ad is selected on a segment. Body: {"description_text": "..."}"""
    user = autoclip_auth.get_current_user()
    payload = request.get_json(silent=True) or {}
    text = (payload.get('description_text') or '').strip()
    if len(text) > 2000:
        return jsonify({'error': 'description_text max 2000 chars'}), 400
    db = autoclip_db.get_db()
    row = db.execute("SELECT * FROM ads WHERE id=?", (ad_id,)).fetchone()
    if not row:
        return jsonify({'error': 'not found'}), 404
    if user['role'] != 'admin':
        if not autoclip_db.user_has_channel_access(user['id'], row['channel_id']):
            return jsonify({'error': 'forbidden'}), 403
    db.execute("UPDATE ads SET description_text=? WHERE id=?", (text or None, ad_id))
    db.commit()
    return jsonify({'ok': True, 'ad_id': ad_id, 'description_text': text})


@app.route('/api/channels/<int:channel_id>/description_settings', methods=['GET', 'POST'])
def channel_description_settings(channel_id):
    """GET or set a channel's base description and description assembly order."""
    user = autoclip_auth.get_current_user()
    db = autoclip_db.get_db()
    row = db.execute("SELECT * FROM channels WHERE id=?", (channel_id,)).fetchone()
    if not row:
        return jsonify({'error': 'not found'}), 404
    if user['role'] != 'admin':
        if not autoclip_db.user_has_channel_access(user['id'], channel_id):
            return jsonify({'error': 'forbidden'}), 403

    if request.method == 'GET':
        d = dict(row)
        return jsonify({
            'channel_id': channel_id,
            'base_description': d.get('base_description') or '',
            'description_order': d.get('description_order') or 'ai_ads_base',
            'orders': list(DESCRIPTION_ORDERS.keys()),
        })

    payload = request.get_json(silent=True) or {}
    base = (payload.get('base_description') or '').strip()
    order = payload.get('description_order') or 'ai_ads_base'
    if order not in DESCRIPTION_ORDERS:
        return jsonify({'error': f'description_order must be one of {list(DESCRIPTION_ORDERS)}'}), 400
    if len(base) > 4000:
        return jsonify({'error': 'base_description max 4000 chars'}), 400
    db.execute(
        "UPDATE channels SET base_description=?, description_order=?, "
        "updated_at=CURRENT_TIMESTAMP WHERE id=?",
        (base or None, order, channel_id)
    )
    db.commit()
    return jsonify({'ok': True, 'base_description': base, 'description_order': order})


@app.route('/api/channels/<int:channel_id>/logo', methods=['POST', 'DELETE'])
def channel_logo(channel_id):
    """Upload or remove a channel's logo image (multipart field name: file)."""
    user = autoclip_auth.get_current_user()
    db = autoclip_db.get_db()
    row = db.execute("SELECT * FROM channels WHERE id=?", (channel_id,)).fetchone()
    if not row:
        return jsonify({'error': 'not found'}), 404
    if user['role'] != 'admin':
        if not autoclip_db.user_has_channel_access(user['id'], channel_id):
            return jsonify({'error': 'forbidden'}), 403
    d = dict(row)
    if request.method == 'DELETE':
        old_key = d.get('logo_gcs_key')
        db.execute("UPDATE channels SET logo_gcs_key=NULL, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                   (channel_id,))
        db.commit()
        if old_key:
            try:
                gcs_storage.delete_from_gcs(old_key)
            except Exception as _e:
                app.logger.warning(f'logo delete failed for {old_key}: {_e}')
        return jsonify({'ok': True, 'has_logo': False})
    f = request.files.get('file')
    if not f or not f.filename:
        return jsonify({'error': 'no file'}), 400
    ext = f.filename.rsplit('.', 1)[-1].lower() if '.' in f.filename else 'png'
    if ext not in ('png', 'jpg', 'jpeg', 'webp'):
        return jsonify({'error': 'logo must be png, jpg or webp'}), 400
    data = f.read()
    if len(data) > 5 * 1024 * 1024:
        return jsonify({'error': 'logo must be under 5 MB'}), 400
    mime = {'png': 'image/png', 'jpg': 'image/jpeg',
            'jpeg': 'image/jpeg', 'webp': 'image/webp'}[ext]
    yt_id = d.get('youtube_channel_id') or str(channel_id)
    key = f"logos/{yt_id}/logo.{ext}"
    gcs_storage.upload_bytes_to_gcs(data, key, content_type=mime)
    old_key = d.get('logo_gcs_key')
    db.execute("UPDATE channels SET logo_gcs_key=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
               (key, channel_id))
    db.commit()
    if old_key and old_key != key:
        try:
            gcs_storage.delete_from_gcs(old_key)
        except Exception as _e:
            app.logger.warning(f'old logo delete failed for {old_key}: {_e}')
    return jsonify({'ok': True, 'has_logo': True,
                    'logo_url': f'/api/thumbnail-logo-url?channel_id={channel_id}'})
@app.route('/api/thumbnail-logo-url')
def channel_logo_url():
    """Redirect to a short-lived signed URL for a channel's logo."""
    user = autoclip_auth.get_current_user()
    if not user:
        return redirect(url_for('auth.login'))
    try:
        channel_id = int(request.args.get('channel_id', '0'))
    except ValueError:
        return 'Bad channel_id', 400
    db = autoclip_db.get_db()
    row = db.execute("SELECT logo_gcs_key FROM channels WHERE id=?", (channel_id,)).fetchone()
    if not row or not row['logo_gcs_key']:
        return 'not found', 404
    if user['role'] != 'admin':
        if not autoclip_db.user_has_channel_access(user['id'], channel_id):
            return 'Forbidden', 403
    try:
        return redirect(gcs_storage.signed_url(row['logo_gcs_key'], expires_seconds=3600))
    except Exception as e:
        return f'Failed: {e}', 500
@app.route('/api/channels/<int:channel_id>/thumbnail_settings', methods=['GET', 'POST'])
def channel_thumbnail_settings(channel_id):
    """GET or set a channel's thumbnail style description.

    The style text is prepended to the prompt server-side at every generation
    site, so it applies to single, bulk and refs paths alike. Per-segment
    guidance still layers on top of it.
    """
    user = autoclip_auth.get_current_user()
    db = autoclip_db.get_db()
    row = db.execute("SELECT * FROM channels WHERE id=?", (channel_id,)).fetchone()
    if not row:
        return jsonify({'error': 'not found'}), 404
    if user['role'] != 'admin':
        if not autoclip_db.user_has_channel_access(user['id'], channel_id):
            return jsonify({'error': 'forbidden'}), 403
    d = dict(row)
    if request.method == 'GET':
        return jsonify({
            'channel_id': channel_id,
            'thumbnail_style': d.get('thumbnail_style') or '',
            'has_logo': bool(d.get('logo_gcs_key')),
            'logo_url': (f"/api/thumbnail-logo-url?channel_id={channel_id}"
                         if d.get('logo_gcs_key') else None),
        })
    payload = request.get_json(silent=True) or {}
    style = (payload.get('thumbnail_style') or '').strip()
    if len(style) > 2000:
        return jsonify({'error': 'thumbnail_style max 2000 chars'}), 400
    db.execute(
        "UPDATE channels SET thumbnail_style=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
        (style or None, channel_id)
    )
    db.commit()
    return jsonify({'ok': True, 'thumbnail_style': style})
@app.route('/api/ads/library/<int:ad_id>/set_role', methods=['POST'])
def ads_library_set_role(ad_id):
    """Assign this ad a role for its channel, or clear.

    Body: {"role": "intro" | "outro" | "mid" | "audio" | "none"}

    'mid' and 'audio' added 2026-12-15. 'mid' holds one ad per channel like
    intro/outro. 'audio' marks a podcast-only ad (ads.is_audio_ad) that a
    sync's audio ad slots can use; up to MAX_AUDIO_ADS_PER_CHANNEL per
    channel, and it can sit alongside intro/outro/mid. 'none' clears every
    role, Audio Ad included.
    """
    user = autoclip_auth.get_current_user()
    payload = request.get_json(silent=True) or {}
    role = payload.get('role', 'none')
    if role not in ('intro', 'outro', 'mid', 'audio', 'none'):
        return jsonify({'error': "role must be 'intro', 'outro', 'mid', 'audio', or 'none'"}), 400

    db = autoclip_db.get_db()
    row = db.execute("SELECT * FROM ads WHERE id=?", (ad_id,)).fetchone()
    if not row:
        return jsonify({'error': 'not found'}), 404
    if user['role'] != 'admin':
        if not autoclip_db.user_has_channel_access(user['id'], row['channel_id']):
            return jsonify({'error': 'forbidden'}), 403

    ch_id = row['channel_id']
    db.execute(
        autoclip_db.insert_or_ignore(
            "INSERT OR IGNORE INTO channel_ad_config (channel_id) VALUES (?)"), (ch_id,)
    )
    if role == 'intro':
        db.execute(
            "UPDATE channel_ad_config SET intro_ad_id=?, updated_at=CURRENT_TIMESTAMP "
            "WHERE channel_id=?", (ad_id, ch_id)
        )
    elif role == 'outro':
        db.execute(
            "UPDATE channel_ad_config SET outro_ad_id=?, updated_at=CURRENT_TIMESTAMP "
            "WHERE channel_id=?", (ad_id, ch_id)
        )
    elif role == 'mid':
        db.execute(
            "UPDATE channel_ad_config SET mid_ad_id=?, updated_at=CURRENT_TIMESTAMP "
            "WHERE channel_id=?", (ad_id, ch_id)
        )
    elif role == 'audio':
        if not row['is_audio_ad']:
            n = db.execute("SELECT COUNT(*) FROM ads WHERE channel_id=? AND is_audio_ad=1",
                           (ch_id,)).fetchone()[0]
            if n >= MAX_AUDIO_ADS_PER_CHANNEL:
                db.rollback()
                return jsonify({'error': f'A channel can have at most {MAX_AUDIO_ADS_PER_CHANNEL} '
                                         'Audio Ads. Set one back to None first.'}), 400
        db.execute("UPDATE ads SET is_audio_ad=1 WHERE id=?", (ad_id,))
    else:  # 'none' — clear whichever role this ad currently holds
        db.execute(
            "UPDATE channel_ad_config "
            "SET intro_ad_id = CASE WHEN intro_ad_id=? THEN NULL ELSE intro_ad_id END, "
            "    outro_ad_id = CASE WHEN outro_ad_id=? THEN NULL ELSE outro_ad_id END, "
            "    mid_ad_id = CASE WHEN mid_ad_id=? THEN NULL ELSE mid_ad_id END, "
            "    updated_at = CURRENT_TIMESTAMP "
            "WHERE channel_id=?", (ad_id, ad_id, ad_id, ch_id)
        )
        db.execute("UPDATE ads SET is_audio_ad=0 WHERE id=?", (ad_id,))
    db.commit()
    return jsonify({'status': 'ok', 'role': role, 'channel_id': ch_id, 'ad_id': ad_id})


@app.route('/api/ads/library/<int:ad_id>/download')
def ads_library_download(ad_id):
    """Redirect to a signed URL for downloading the ad file."""
    user = autoclip_auth.get_current_user()
    db = autoclip_db.get_db()
    row = db.execute("SELECT * FROM ads WHERE id=?", (ad_id,)).fetchone()
    if not row:
        return 'not found', 404
    if user['role'] != 'admin':
        if not autoclip_db.user_has_channel_access(user['id'], row['channel_id']):
            return 'forbidden', 403
    # Ads can be large video files, so redirect rather than streaming through
    # the VM - but ask GCS for an attachment disposition so the browser saves
    # the file instead of navigating to it.
    try:
        d = dict(row)
        key = d['gcs_key']
        ext = os.path.splitext(key)[1].lower() or '.mp4'
        base = (d.get('display_name') or f'ad_{ad_id}').strip()
        base = re.sub(r'[^A-Za-z0-9._-]+', '_', base) or f'ad_{ad_id}'
        if not base.lower().endswith(ext):
            base += ext
        url = gcs_storage.signed_url(key, expires_seconds=600, download_name=base)
        return redirect(url)
    except Exception as e:
        app.logger.exception('ad download failed')
        return f'Failed: {e}', 500


@app.route('/api/sessions/<session_id>/segments/<int:segment_index>/ads', methods=['POST'])
def save_segment_ads(session_id, segment_index):
    """Save intro/outro/mid ad assignments for a specific segment.

    Body (JSON): any subset of
      {"intro_ad_id": int|null,
       "outro_ad_id": int|null,
       "mid_ad_id": int|null,
       "mid_ad_position_sec": float|null,     (null = AI auto-places)
       "extra_mid_ad_ids": [int, ...],        (max 3 beyond the first)
       "extra_mid_positions": [float|null, ...],
       "description_ad_ids": [int, ...]}      (independent of video placement)

    Only keys present in the body are updated; omitted keys are untouched.
    Each ad_id must belong to the same channel as the session.
    """
    user = autoclip_auth.get_current_user()
    payload = request.get_json(silent=True) or {}

    session = load_session(session_id)
    if not session:
        return jsonify({'error': 'session not found'}), 404
    if segment_index < 0 or segment_index >= len(session.get('segments', [])):
        return jsonify({'error': 'segment not found'}), 404

    channel_id = session.get('channel_id')
    if not channel_id:
        return jsonify({'error': 'session has no channel; cannot assign ads'}), 400
    channel_id = int(channel_id)

    if user['role'] != 'admin':
        if not autoclip_db.user_has_channel_access(user['id'], channel_id):
            return jsonify({'error': 'forbidden'}), 403

    db = autoclip_db.get_db()

    def _validate_ad(ad_id):
        if ad_id is None or ad_id == '':
            return (None, None)
        try:
            ad_id = int(ad_id)
        except (TypeError, ValueError):
            return (None, 'not an integer')
        row = db.execute("SELECT channel_id FROM ads WHERE id=?", (ad_id,)).fetchone()
        if not row:
            return (None, f'ad id {ad_id} not found')
        if row['channel_id'] != channel_id:
            return (None, f'ad id {ad_id} belongs to a different channel')
        return (ad_id, None)

    updates = {}
    for key in ('intro_ad_id', 'outro_ad_id', 'mid_ad_id'):
        if key in payload:
            val, err = _validate_ad(payload[key])
            if err:
                return jsonify({'error': f'{key}: {err}'}), 400
            updates[key] = val

    for pkey in ('mid_ad_position_sec',):
        if pkey in payload:
            raw = payload[pkey]
            if raw is None or (isinstance(raw, str) and raw.strip() == ''):
                updates[pkey] = None
            else:
                try:
                    pos = float(raw)
                    if pos < 0:
                        return jsonify({'error': f'{pkey} must be >= 0'}), 400
                    updates[pkey] = pos
                except (TypeError, ValueError):
                    return jsonify({'error': f'{pkey} must be a number'}), 400

    # Additional mid-roll ads beyond the first. Max 3 extra (4 total mids).
    MAX_EXTRA_MIDS = 3
    if 'extra_mid_ad_ids' in payload:
        raw = payload['extra_mid_ad_ids'] or []
        if not isinstance(raw, list):
            return jsonify({'error': 'extra_mid_ad_ids must be a list'}), 400
        if len(raw) > MAX_EXTRA_MIDS:
            return jsonify({'error': f'at most {MAX_EXTRA_MIDS} extra mid ads'}), 400
        clean = []
        for aid in raw:
            val, err = _validate_ad(aid)
            if err:
                return jsonify({'error': f'extra_mid_ad_ids: {err}'}), 400
            clean.append(val)
        updates['extra_mid_ad_ids'] = clean
    if 'extra_mid_positions' in payload:
        raw = payload['extra_mid_positions'] or []
        if not isinstance(raw, list):
            return jsonify({'error': 'extra_mid_positions must be a list'}), 400
        clean = []
        for p in raw[:MAX_EXTRA_MIDS]:
            if p is None or (isinstance(p, str) and p.strip() == ''):
                clean.append(None)
            else:
                try:
                    fp = float(p)
                    if fp < 0:
                        return jsonify({'error': 'extra_mid_positions must be >= 0'}), 400
                    clean.append(fp)
                except (TypeError, ValueError):
                    return jsonify({'error': 'extra_mid_positions must be numbers'}), 400
        updates['extra_mid_positions'] = clean

    # Description ads are INDEPENDENT of video ad placement. This is the list
    # whose description_text gets appended to the YouTube description.
    if 'description_ad_ids' in payload:
        raw = payload['description_ad_ids'] or []
        if not isinstance(raw, list):
            return jsonify({'error': 'description_ad_ids must be a list'}), 400
        clean = []
        for aid in raw:
            val, err = _validate_ad(aid)
            if err:
                return jsonify({'error': f'description_ad_ids: {err}'}), 400
            if val is not None and val not in clean:
                clean.append(val)
        updates['description_ad_ids'] = clean

    segment = session['segments'][segment_index]
    for k, v in updates.items():
        segment[k] = v
    save_session(session_id, session)

    return jsonify({
        'status': 'ok',
        'session_id': session_id,
        'segment_index': segment_index,
        'updates': updates
    })





# ============================================================================
# Chunked parallel upload routes
# ============================================================================

CHUNK_SIZE_BYTES = 32 * 1024 * 1024  # 32 MB

# Largest source video we accept. Matches MAX_CONTENT_LENGTH. Before Dec 2026
# file_size was taken from the client unchecked, so one request could ask for
# thousands of signed chunk URLs. A 3-hour 1080p show is roughly 5-8 GB.
MAX_UPLOAD_BYTES = 10 * 1024 * 1024 * 1024
MAX_UPLOAD_CHUNKS = (MAX_UPLOAD_BYTES + CHUNK_SIZE_BYTES - 1) // CHUNK_SIZE_BYTES


@app.route('/api/upload/chunks/init', methods=['POST'])
def upload_chunks_init():
    """Start a chunked upload. Returns signed PUT URLs the browser will hit in parallel.

    Request JSON:
        {
          "filename": "myshow.mp4",
          "content_type": "video/mp4",
          "file_size": 2823456789
        }

    Response JSON:
        {
          "session_id": "<uuid>",
          "chunk_size": 33554432,
          "chunk_count": 85,
          "chunks": [
            {"index": 0, "gcs_key": "uploads/chunks/<sid>/part_0.bin", "upload_url": "https://..."},
            ...
          ]
        }
    """
    user = autoclip_auth.get_current_user()
    if not user['has_clipping']:
        return jsonify({'error': 'clipping subscription required'}), 403

    data = request.get_json() or {}
    filename = data.get('filename', 'video.mp4')
    content_type = data.get('content_type', 'video/mp4')
    file_size = int(data.get('file_size', 0))
    if file_size <= 0:
        return jsonify({'error': 'file_size must be positive'}), 400
    if file_size > MAX_UPLOAD_BYTES:
        return jsonify({'error': f'File is too large. The limit is '
                                 f'{MAX_UPLOAD_BYTES // (1024 ** 3)} GB.'}), 413

    # Demo session cap + trial expiry. This used to run only in the old
    # /api/upload/complete route, which the upload page stopped calling, so
    # demo users had no session limit at all. Checked here so a capped user
    # is refused before uploading gigabytes, and again in complete.
    ok, reason = plans.can_create_session(user)
    if not ok:
        return jsonify({'error': reason, 'upgrade_url': '/pricing'}), 402

    session_id = uuid.uuid4().hex[:8]

    # Ceil division for chunk count
    chunk_count = (file_size + CHUNK_SIZE_BYTES - 1) // CHUNK_SIZE_BYTES

    try:
        chunks = gcs_storage.chunk_upload_urls(session_id, chunk_count, expires_seconds=3600)
    except Exception as e:
        return jsonify({'error': f'Failed to prepare chunks: {e}'}), 500

    return jsonify({
        'session_id': session_id,
        'chunk_size': CHUNK_SIZE_BYTES,
        'chunk_count': chunk_count,
        'chunks': chunks,
        'content_type': content_type,
        'filename': filename,
        'file_size': file_size,
    })


@app.route('/api/upload/chunks/complete', methods=['POST'])
def upload_chunks_complete():
    """Compose the uploaded chunks into the final GCS object, then create the AutoClip session.

    Request JSON:
        {
          "session_id": "<same as init>",
          "channel_id": <int, from user's channels>,
          "show_name": "My Show — Aug 8",
          "content_type": "video/mp4",
          "chunk_count": 85
        }
    """
    user = autoclip_auth.get_current_user()
    if not user['has_clipping']:
        return jsonify({'error': 'clipping subscription required'}), 403

    data = request.get_json() or {}
    session_id = data.get('session_id')
    channel_db_id = data.get('channel_id')
    show_name = data.get('show_name', 'Live Show')
    content_type = data.get('content_type', 'video/mp4')
    chunk_count = int(data.get('chunk_count', 0))

    if not session_id or chunk_count <= 0 or not channel_db_id:
        return jsonify({'error': 'session_id, channel_id, chunk_count required'}), 400
    if chunk_count > MAX_UPLOAD_CHUNKS:
        return jsonify({'error': 'too many chunks'}), 413

    ok, reason = plans.can_create_session(user)
    if not ok:
        return jsonify({'error': reason, 'upgrade_url': '/pricing'}), 402

    # session_id comes from the client and save_session() upserts, so without
    # this a caller could overwrite another user's session by reusing its id.
    _existing = load_session(session_id)
    if _existing and _existing.get('owner_user_id') != user['id']:
        return jsonify({'error': 'session id already in use'}), 409

    # Access check
    ch = autoclip_db.get_channel_by_id(int(channel_db_id))
    if not ch:
        return jsonify({'error': 'channel not found'}), 400
    if user['role'] != 'admin' and not autoclip_db.user_has_channel_access(user['id'], ch['id']):
        return jsonify({'error': 'no access to selected channel'}), 403

    # Compose chunks into the final object
    final_key = gcs_storage.source_key(ch['youtube_channel_id'], session_id)
    try:
        gcs_storage.compose_chunks(session_id, chunk_count, final_key, content_type=content_type)
    except Exception as e:
        return jsonify({'error': f'compose failed: {e}'}), 500

    # The signed chunk URLs don't limit bytes per PUT, so a client can send
    # chunks bigger than CHUNK_SIZE_BYTES. Check the real composed size.
    try:
        _final_blob = gcs_storage.get_bucket().get_blob(final_key)
        _final_size = _final_blob.size if _final_blob else 0
    except Exception as e:
        app.logger.warning(f'could not read size of {final_key}: {e}')
        _final_size = 0
    if _final_size > MAX_UPLOAD_BYTES:
        app.logger.warning(f'upload {session_id} by user {user["id"]} is '
                           f'{_final_size} bytes, over the cap; deleting')
        try:
            _final_blob.delete()
            gcs_storage.delete_chunks(session_id)
        except Exception as e:
            app.logger.warning(f'cleanup of oversized upload {session_id} failed: {e}')
        return jsonify({'error': f'File is too large. The limit is '
                                 f'{MAX_UPLOAD_BYTES // (1024 ** 3)} GB.'}), 413

    # Clean up chunk objects
    try:
        gcs_storage.delete_chunks(session_id)
    except Exception as e:
        app.logger.warning(f'Failed to delete chunks for {session_id}: {e}')
        # Not fatal — GCS lifecycle will clean them up eventually

    # Create the session (same shape as /api/upload/complete)
    session = {
        'id': session_id,
        'show_name': show_name,
        'gcs_key': final_key,
        'gcs_uri': f'gs://{gcs_storage.BUCKET_NAME}/{final_key}',
        'owner_user_id': user['id'],
        'channel_id': int(channel_db_id),
        'channel_youtube_id': ch['youtube_channel_id'],
        'transcript': None,
        'segments': [],
        'clips': []
    }
    save_session(session_id, session)

    # Bump usage: this counts as one "show" processed
    try:
        _period = _current_period()
        _db = autoclip_db.get_db()
        _db.execute(
            "INSERT INTO usage_monthly (user_id, period, clipping_shows) VALUES (?, ?, 1) "
            "ON CONFLICT(user_id, period) DO UPDATE SET clipping_shows = usage_monthly.clipping_shows + 1",
            (user['id'], _period)
        )
        _db.commit()
    except Exception:
        pass

    # Demo cap counter. Moved here from the removed /api/upload/complete,
    # which was the only place it was bumped.
    try:
        _db = autoclip_db.get_db()
        _db.execute(
            "UPDATE users SET sessions_created_count = COALESCE(sessions_created_count, 0) + 1 WHERE id=?",
            (user['id'],)
        )
        _db.commit()
    except Exception as _ce:
        app.logger.warning(f'Failed to bump sessions_created_count for user {user["id"]}: {_ce}')

    return jsonify({'session_id': session_id, 'status': 'uploaded'})



@app.route('/api/youtube/playlists/<int:channel_pk>')
def list_youtube_playlists(channel_pk):
    """List the playlists on a channel the current user has access to.

    Uses the channel-specific OAuth token to hit the YouTube Data API.
    """
    user = autoclip_auth.get_current_user()
    if not user:
        return jsonify({'error': 'not authenticated'}), 401

    ch = autoclip_db.get_channel_by_id(channel_pk)
    if not ch:
        return jsonify({'error': 'channel not found'}), 404
    if user['role'] != 'admin' and not autoclip_db.user_has_channel_access(user['id'], ch['id']):
        return jsonify({'error': 'no access to this channel'}), 403

    creds_data = load_channel_token(ch['youtube_channel_id'])
    if not creds_data:
        return jsonify({'error': 'no token for this channel', 'playlists': []}), 400

    try:
        creds = Credentials(
            token=creds_data['token'],
            refresh_token=creds_data.get('refresh_token'),
            token_uri='https://oauth2.googleapis.com/token',
            client_id=creds_data.get('client_id'),
            client_secret=creds_data.get('client_secret'),
        )
        yt = build('youtube', 'v3', credentials=creds)
        # mine=true means "belonging to the authenticated user"
        resp = yt.playlists().list(part='snippet,status', mine=True, maxResults=50).execute()
        playlists = [
            {
                'id': p['id'],
                'title': p['snippet']['title'],
                'privacy_status': p.get('status', {}).get('privacyStatus', 'unknown'),
            }
            for p in resp.get('items', [])
        ]
        return jsonify({'playlists': playlists})
    except Exception as e:
        return jsonify({'error': f'YouTube API call failed: {e}', 'playlists': []}), 500



@app.route('/api/generate_thumbnail_with_refs', methods=['POST'])
def generate_thumbnail_with_refs():
    """Generate a thumbnail using OpenAI images.edit with reference images.

    multipart/form-data:
      - session_id (required)
      - segment_index (required)
      - guidance (optional text steering the AI)
      - image_0, image_1, ... image_4 (up to 5 reference image files)

    Returns JSON same shape as /api/generate_thumbnail.
    """
    session_id = request.form.get('session_id')
    segment_index = request.form.get('segment_index')
    guidance = (request.form.get('guidance') or '').strip()

    if not session_id or segment_index is None:
        return jsonify({'error': 'session_id and segment_index required'}), 400
    segment_index = int(segment_index)

    session = load_session(session_id)
    if not session or segment_index >= len(session.get('segments', [])):
        return jsonify({'error': 'session or segment not found'}), 404
    segment = session['segments'][segment_index]

    _ru = autoclip_auth.get_current_user()
    _rdb = autoclip_db.get_db()
    _rok, _rwhy = plans.can_generate_thumbnail(_ru, _rdb, session_id, segment_index)
    if not _rok:
        return jsonify({'error': _rwhy, 'upgrade_url': '/pricing'}), 402

    yt_channel_id = session.get('channel_youtube_id')
    if not yt_channel_id:
        return jsonify({'error': 'session has no channel_youtube_id'}), 400

    # Collect uploaded reference image files (up to 5 inline slots)
    ref_files = []
    for i in range(5):
        f = request.files.get(f'image_{i}')
        if f and f.filename:
            ref_files.append(f)

    # Collect library thumbnail IDs (comma-separated) and validate access
    library_ids_raw = (request.form.get('library_thumb_ids') or '').strip()
    library_ids = []
    if library_ids_raw:
        try:
            library_ids = [int(x) for x in library_ids_raw.split(',') if x.strip()]
        except ValueError:
            return jsonify({'error': 'library_thumb_ids must be comma-separated ints'}), 400

    include_logo = (request.form.get('include_channel_logo') or '').strip().lower() in ('1', 'true', 'yes')
    logo_gcs_key = None
    if include_logo:
        _lrow = _rdb.execute(
            'SELECT logo_gcs_key FROM channels WHERE youtube_channel_id=?', (yt_channel_id,)
        ).fetchone()
        logo_gcs_key = _lrow['logo_gcs_key'] if _lrow else None
        if not logo_gcs_key:
            include_logo = False  # checkbox on but no logo uploaded - fall through, don't error

    if not ref_files and not library_ids and not logo_gcs_key:
        return jsonify({'error': 'at least one reference image or library pick required (use /api/generate_thumbnail for text-only)'}), 400

    MAX_REFS = 16
    total_refs = len(ref_files) + len(library_ids)
    if total_refs > MAX_REFS:
        return jsonify({'error': f'too many references: {total_refs} (max {MAX_REFS})'}), 400

    # Look up + access-check library refs
    library_records = []
    if library_ids:
        _u = autoclip_auth.get_current_user()
        _db = autoclip_db.get_db()
        for tid in library_ids:
            _row = _db.execute(
                "SELECT * FROM thumbnails_library WHERE id=?", (tid,)
            ).fetchone()
            if not _row:
                return jsonify({'error': f'library thumbnail {tid} not found'}), 404
            if _u['role'] != 'admin':
                if not autoclip_db.user_has_channel_access(_u['id'], _row['channel_id']):
                    return jsonify({'error': f'forbidden: no access to library thumbnail {tid}'}), 403
            library_records.append(dict(_row))

    # Save uploaded files to temp so we can pass file handles to OpenAI
    import tempfile
    tmp_dir = tempfile.mkdtemp(prefix='autoclip_thumb_refs_')
    tmp_paths = []
    try:
        for i, f in enumerate(ref_files):
            ext = f.filename.rsplit('.', 1)[-1].lower() if '.' in f.filename else 'png'
            if ext not in ('png', 'jpg', 'jpeg', 'webp'):
                ext = 'png'
            path = os.path.join(tmp_dir, f'ref_{i}.{ext}')
            f.save(path)
            tmp_paths.append(path)
        # Download library refs from GCS into the same tmp_dir
        for j, _rec in enumerate(library_records):
            _key = _rec['gcs_key']
            _ext = _key.rsplit('.', 1)[-1].lower() if '.' in _key else 'png'
            if _ext not in ('png', 'jpg', 'jpeg', 'webp'):
                _ext = 'png'
            _lib_path = os.path.join(tmp_dir, f'lib_{j}.{_ext}')
            gcs_storage.download_from_gcs(_key, _lib_path)
            tmp_paths.append(_lib_path)
        if logo_gcs_key:
            _logo_ext = logo_gcs_key.rsplit('.', 1)[-1].lower() if '.' in logo_gcs_key else 'png'
            if _logo_ext not in ('png', 'jpg', 'jpeg', 'webp'):
                _logo_ext = 'png'
            _logo_path = os.path.join(tmp_dir, f'channel_logo.{_logo_ext}')
            gcs_storage.download_from_gcs(logo_gcs_key, _logo_path)
            tmp_paths.append(_logo_path)

        # Build the prompt
        title = segment.get('title', '')
        topic = segment.get('description', '')[:200]
        base_prompt = (
            "Generate a YouTube thumbnail for a college football podcast video. "
            f"Title: {title}. "
            f"Topic: {topic}. "
            "Bold, high energy sports style with dramatic lighting. "
            "Use the provided reference images as visual references for the people, "
            "logos, or objects that should appear in the thumbnail. "
            "CRITICAL - LOGOS: Reproduce ONLY logos that appear in the supplied "
            "reference images. Do NOT invent, draw, or add any additional logos, "
            "wordmarks, network bugs, team marks, or brand insignia that are not "
            "present in the references."
            + (" One of the reference images is the channel's official logo - place "
               "it tastefully in a corner of the thumbnail (e.g. bottom right), small "
               "enough not to obscure the main subject." if logo_gcs_key else "")
        )
        _rstyle = _channel_thumbnail_style(session.get('channel_youtube_id'))
        if _rstyle:
            base_prompt = (f"CHANNEL STYLE (apply to all thumbnails): {_rstyle} "
                           + base_prompt)
        prompt = (guidance + " " + base_prompt) if guidance else base_prompt

        # Open files as binary for the API call
        file_handles = [open(p, 'rb') for p in tmp_paths]
        try:
            response = client.images.edit(
                model=IMAGE_MODEL,
                image=file_handles if len(file_handles) > 1 else file_handles[0],
                prompt=prompt,
                size="1536x1024",
                quality="high",
                n=1
            )
            plans.log_thumbnail_generation(_rdb, _ru['id'], session_id,
                                           segment_index, IMAGE_MODEL, 'high')
        finally:
            for fh in file_handles:
                try:
                    fh.close()
                except Exception:
                    pass

        # Decode the output
        import base64, hashlib
        image_b64 = response.data[0].b64_json
        image_bytes = base64.b64decode(image_b64)
        image_bytes = _resize_thumbnail_to_youtube(image_bytes)  # 1280x720 for YouTube

        # Save to GCS
        digest = hashlib.md5(image_bytes).hexdigest()[:12]
        gcs_key = gcs_storage.thumbnail_key(yt_channel_id, digest, ext='png')
        gcs_storage.upload_bytes_to_gcs(image_bytes, gcs_key, content_type='image/png')
        thumbnail_url = f'/api/thumbnail-url?key={gcs_key}'

        # Register in library
        try:
            internal_ch = autoclip_db.get_db().execute(
                'SELECT id FROM channels WHERE youtube_channel_id=?', (yt_channel_id,)
            ).fetchone()
            if internal_ch:
                _u = autoclip_auth.get_current_user()
                autoclip_db.get_db().execute(
                    autoclip_db.insert_or_ignore(
                        'INSERT OR IGNORE INTO thumbnails_library (channel_id, gcs_key, source_type, source_session_id, source_segment_index, created_by_user_id) '
                        'VALUES (?, ?, ?, ?, ?, ?)'),
                    (internal_ch['id'], gcs_key, 'generated_with_refs', session_id, segment_index, _u['id'] if _u else None)
                )
                autoclip_db.get_db().commit()
        except Exception as _e:
            app.logger.warning(f'Failed to register thumbnail: {_e}')

        # Save on segment
        session['segments'][segment_index]['thumbnail_gcs_key'] = gcs_key
        session['segments'][segment_index]['thumbnail_url'] = thumbnail_url
        save_session(session_id, session)

        return jsonify({
            'status': 'generated',
            'image_url': thumbnail_url,
            'thumbnail_url': thumbnail_url,
            'ref_count': len(ref_files)
        })
    except Exception as e:
        app.logger.error(f"Thumbnail with refs failed: {e}", exc_info=True)
        return jsonify({'error': f'Generation failed: {e}'}), 500
    finally:
        # Clean up temp files
        import shutil
        try:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        except Exception:
            pass


if __name__ == '__main__':
    ssl_cert = '/etc/letsencrypt/live/autoclip.cloud/fullchain.pem'
    ssl_key  = '/etc/letsencrypt/live/autoclip.cloud/privkey.pem'
    import os
    if os.path.exists(ssl_cert):
        app.run(host='0.0.0.0', port=443, debug=False,
                ssl_context=(ssl_cert, ssl_key))
    else:
        app.run(host='0.0.0.0', port=5000, debug=False)
