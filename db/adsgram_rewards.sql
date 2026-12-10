-- Additive, server-only AdsGram attempt and reward ledger.
BEGIN;
CREATE SCHEMA IF NOT EXISTS moodly_ads;
REVOKE ALL ON SCHEMA moodly_ads FROM PUBLIC, anon, authenticated, service_role;
CREATE TABLE IF NOT EXISTS moodly_ads.attempts (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    telegram_id bigint NOT NULL,
    started_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL,
    next_attempt_at timestamptz NOT NULL,
    confirmed_at timestamptz,
    reward_day date,
    postcard_awarded boolean NOT NULL DEFAULT false,
    CHECK (expires_at > started_at AND next_attempt_at >= expires_at),
    CHECK ((confirmed_at IS NULL) = (reward_day IS NULL)),
    CHECK (NOT postcard_awarded OR confirmed_at IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS adsgram_attempts_user_latest
    ON moodly_ads.attempts (telegram_id, id DESC);
CREATE INDEX IF NOT EXISTS adsgram_attempts_user_day
    ON moodly_ads.attempts (telegram_id, reward_day) WHERE confirmed_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS adsgram_attempts_user_awards
    ON moodly_ads.attempts (telegram_id, confirmed_at DESC) WHERE postcard_awarded;
ALTER TABLE moodly_ads.attempts ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE moodly_ads.attempts FROM PUBLIC, anon, authenticated, service_role;
COMMIT;
