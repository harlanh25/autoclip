-- Audio-only ads (podcast feed only, never YouTube). Added 2026-12-15 for the
-- State of the State pilot; see insert_audio_ads() in podcast_sync_worker.py.
--
-- Each column holds an id from the per-channel Ad Library (`ads`). NULL on
-- both = the sync behaves exactly as before, which is every existing config.
--
-- Deliberately no FOREIGN KEY ... ON DELETE SET NULL: if someone deletes the
-- ad from the library, silently publishing ad-free would break what the
-- customer set up without anyone noticing. With no FK the sync fails loudly
-- ("audio ad N not found") and retries until the config is fixed.
--
-- Run on the VM against Postgres (production). IF NOT EXISTS makes a re-run
-- harmless.
ALTER TABLE audio_sync_configs ADD COLUMN IF NOT EXISTS audio_preroll_ad_id INTEGER;
ALTER TABLE audio_sync_configs ADD COLUMN IF NOT EXISTS audio_postroll_ad_id INTEGER;
