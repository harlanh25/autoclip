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
