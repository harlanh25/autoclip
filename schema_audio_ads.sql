-- Audio-only ads (podcast feed only, never YouTube). Added 2026-12-15 for the
-- State of the State pilot; see insert_audio_ads() in podcast_sync_worker.py.
--
-- Run as the `postgres` user (Cloud Shell: gcloud sql connect autoclip-db
-- --user=postgres, then \c autoclip). autoclip_app does not own these tables,
-- so the same ALTER from the VM env is refused - that is what broke the first
-- Sync Now migration on 2026-12-15.
--
-- Must run BEFORE the web deploy: the Ad Library list endpoint selects
-- mid_ad_id/audio_ad_id and would 500 without them. The VM worker is safe
-- either way (it reads config.get('audio_ad_position') from SELECT c.*).
-- IF NOT EXISTS makes a re-run harmless.

-- Ad Library roles, one ad per channel each, like intro/outro.
-- No FK ... ON DELETE SET NULL on audio_ad_id on purpose: if the ad is gone,
-- the sync fails loudly and retries instead of silently publishing ad-free.
ALTER TABLE channel_ad_config ADD COLUMN IF NOT EXISTS mid_ad_id INTEGER;
ALTER TABLE channel_ad_config ADD COLUMN IF NOT EXISTS audio_ad_id INTEGER;

-- Per sync: where the channel's Audio Ad goes. NULL = off (every existing
-- config). The "which episodes" choice is made by giving the ad episodes
-- their own playlist and their own sync.
-- 'mid' = pause nearest the halfway point; 'describe' = the customer's own
-- words in audio_ad_instruction ("right after the PrizePicks ad read"),
-- located with a Whisper transcript + Claude.
ALTER TABLE audio_sync_configs ADD COLUMN IF NOT EXISTS audio_ad_position TEXT
    CHECK (audio_ad_position IN ('pre', 'post', 'mid', 'describe'));
ALTER TABLE audio_sync_configs ADD COLUMN IF NOT EXISTS audio_ad_instruction TEXT;

-- ---------------------------------------------------------------------------
-- Second rollout, 2026-12-15: up to 3 audio ads per sync, each with its own
-- ad playlist (Harlan's ask, replacing "one ad per sync + a second sync for
-- the ad episodes"). Run as postgres like the block above.
--
-- ads.is_audio_ad: up to 3 ads per channel can be Audio Ads (enforced in
-- app.py). Replaces channel_ad_config.audio_ad_id, which only held one.
ALTER TABLE ads ADD COLUMN IF NOT EXISTS is_audio_ad INTEGER NOT NULL DEFAULT 0;
-- audio_sync_configs.audio_ad_slots: JSON list of up to 3
-- {ad_id, position, playlist_id, instruction}; NULL = no ads. Replaces
-- audio_ad_position / audio_ad_instruction (never set in prod; left in
-- place, unused, because dropping columns isn't worth a second postgres
-- session). JSON in a TEXT column rather than a slots table because
-- autoclip_app can't create tables and this keeps it to one ALTER.
ALTER TABLE audio_sync_configs ADD COLUMN IF NOT EXISTS audio_ad_slots TEXT;
