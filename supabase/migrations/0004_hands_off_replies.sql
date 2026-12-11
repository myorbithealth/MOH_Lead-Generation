-- 0004_hands_off_replies.sql
-- Hands-off reply mode (docs/outbound-runbook.md, "2026-12-11: hands-off mode").
--
-- Both columns were already added by hand to the live portal on 2026-12-11; this file is the
-- schema of record for a fresh environment. Additive and re-runnable.
--
--   * email_drafts.auto_approved: the reply draft was approved by the auto-reply policy, not a rep.
--   * reply_classifications.notified_at: when `leadgen outreach notify` forwarded (or silenced)
--     the reply; null means not handled yet.

alter table public.email_drafts add column if not exists auto_approved boolean not null default false;
alter table public.reply_classifications add column if not exists notified_at timestamptz;

-- backfill: replies handled before hands-off mode must not be forwarded as new
update public.reply_classifications set notified_at = now() where notified_at is null and created_at < '2026-12-11';
