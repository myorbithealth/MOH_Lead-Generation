# Outbound runbook

Operational steps for the outbound system. The design and the reasons behind it are in
[outbound-system-plan.md](outbound-system-plan.md). Nothing here sends email until a person
starts the Smartlead campaigns.

## 1. Secrets and variables

GitHub repository secrets (Settings, Secrets and variables, Actions, Secrets):

| Secret | Used by |
| --- | --- |
| `SUPABASE_SERVICE_ROLE_KEY` | portal sync, enrolment rows, reply sweep |
| `SMARTLEAD_API_KEY` | enrol, pull-stats, reply actions |
| `SMARTLEAD_WEBHOOK_SECRET` | shared secret the webhook URL carries as `?token=` |
| `SMARTLEAD_WEBHOOK_URL` | the deployed `smartlead-webhook` Edge Function URL (a variable also works) |
| `CALCOM_API_KEY` | Cal.com v2 (event types, bookings) |
| `HUNTER_API_KEY` and/or `APOLLO_API_KEY` | decision-maker emails |
| `ANTHROPIC_API_KEY` | extraction, personalisation, reply classification, weekly learn |

GitHub repository variables (same page, Variables tab):

| Variable | Value |
| --- | --- |
| `SUPABASE_ANON_KEY` | the portal's anon key (public by design) |
| `SUPABASE_URL` | only if it differs from the default in the workflow |
| `SMARTLEAD_EMAIL_ACCOUNT_IDS` | comma-separated Smartlead mailbox ids for the campaigns |
| `LEADGEN_OUTREACH_POSTAL_ADDRESS` | CAN-SPAM postal address (or set it in the portal, see below) |
| `LEADGEN_OUTREACH_COMPANY_LEGAL_NAME`, `LEADGEN_OUTREACH_SENDER_NAME` | footer and signature |
| `LEADGEN_BOOKING_URL` | shared booking page used in first-touch emails |

Supabase Edge Function secrets (`supabase secrets set NAME=value`, or the dashboard):
`ANTHROPIC_API_KEY`, `SMARTLEAD_API_KEY`, `SMARTLEAD_WEBHOOK_SECRET`, `CALCOM_WEBHOOK_SECRET`.

Never paste a key into an issue, a commit, a workflow file or a chat. Rotate any key that was.

## 2. Before the first send

1. Apply `supabase/migrations/0003_outreach.sql` to the portal.
2. In the portal, set `app_settings` key `outreach`: `postal_address` (enrolment refuses to run
   while it still says `TO BE CONFIRMED`), and `reps` with each rep's profile id and booking link.
3. Deploy the Edge Functions and register the Smartlead and Cal.com webhooks against them.

## 3. First-run order

Run these locally (with the same env vars) or through the workflow, in this order:

```
leadgen outreach sync-campaigns --dry-run   # check the payloads
leadgen outreach sync-campaigns             # creates campaigns in DRAFTED, writes ids to the portal
leadgen outreach plan                       # sendable counts by segment, rejection reasons
leadgen outreach enroll --dry-run           # who would be enrolled, which variant
leadgen outreach enroll --daily-cap 60      # first real enrolment (about 15 contacts)
```

Then start the campaigns in Smartlead (or `sync-campaigns --start`). Starting is always a human
step. Ramp the cap over two to three weeks: 60, 120, 200, 300 sends a day, raising it only while
bounces stay under 2% and spam complaints are zero. `--daily-cap` counts sends, not contacts: a
named contact costs 4 sends, a role mailbox 2.

## 4. Schedules

| Workflow | When | What |
| --- | --- | --- |
| `leadgen.yml` | daily 06:00 UTC, and on dispatch | `leadgen daily`: discover, enrich, retry failed crawls, Hunter people pass, score, sync portal, enroll, classify, pull-stats; on Mondays also `outreach learn --propose 3` |
| `outreach-replies.yml` | every 6 hours, and on dispatch | `leadgen outreach classify --limit 500`, then `leadgen outreach pull-stats` |
| `outreach-replies.yml` | hourly (minute 17) | `leadgen outreach send-approved --limit 100`, then the SendBlue text steps |

The `people` step (`leadgen people --limit 150`, skipped without `HUNTER_API_KEY`) runs Hunter's
Domain Search on enriched leads (score 40 and up) that have no named person email yet, keeps up to
two decision-makers per domain and verifies each address before keeping it: `valid` becomes
`verified`, `accept_all` stays `provider` with the `accept_all` flag, anything else is dropped.
Each lead it checks records `source_detail.hunter` and is not searched again for 90 days. A run
stops cleanly at `--max-credits` (default 300; a search or a verification costs 1 credit each) and
prints leads checked, new person emails, verified, dropped, credits used and estimated coverage.
For the one-off pass over the existing leads, start with `leadgen people --dry-run --limit 1500`,
then run in chunks such as `leadgen people --limit 500 --max-credits 1500`. During `enrich`,
pattern-guessed owner emails are verified the same way when `HUNTER_API_KEY` is set
(`LEADGEN_HUNTER_VERIFY=false` turns that off).

After the Domain Search the daily step runs `leadgen people --finder --limit 100 --max-credits 150`:
Hunter's Email Finder looks up the names we already hold (the owner, then crawled people; honorifics,
middle names and credentials such as ", APRN" are dropped, single-word names are skipped) for leads
that still lack a person email. A found address needs a Hunter score of 70 or more
(`--min-finder-score`), is then verified like above, and fills the Person entry and, for the owner,
`owner_email`. Each attempt is recorded in `source_detail.hunter.finder[name]` (checked_at, outcome,
score) and that name is not looked up again for 90 days; a found address costs 1 credit and its
verification 1 more, misses are free.

`leadgen pull-portal [--since 2026-01-01] [--limit N] [--dry-run]` rebuilds `leads.db` from the
portal's leads and contacts tables, keeps any local row that is newer than its portal row, and
marks the pulled rows synced so `sync portal` does not push them straight back. `leadgen daily`
runs it as its first step whenever the store holds fewer than 50 leads (a fresh runner whose
Actions cache is empty), so the store never has to be committed to git.

Each step of `leadgen daily` is skipped when its keys are missing and isolated from the others.
The run ends with a table of ok / skipped / failed steps (also in the job summary) and exits 1 if
any step failed. The Edge Function handles replies within seconds; the 6-hourly sweep only picks up
events it could not finish.

## 5. Operating it (people and agents)

From the Actions tab, or with `gh workflow run`:

```
gh workflow run leadgen.yml -f enroll=false                 # everything except new enrolments
gh workflow run leadgen.yml -f daily_cap=120                # today's send budget
gh workflow run leadgen.yml -f tool=competitor -f discover_limit=300   # one tool only, no outreach
gh workflow run outreach-replies.yml -f limit=200
```

Useful CLI commands:

```
leadgen daily --no-enroll --no-classify   # pipeline only
leadgen ingest export.csv --source meta_ads   # or --source inbound
leadgen outreach suppress someone@example.com --reason unsubscribe
leadgen outreach report --days 7
leadgen outreach learn --dry-run
leadgen outreach classify --text "please remove me"   # test the classifier on one reply
```

Leads from the FDA warning-letter seed list (`seeds/public_lists_*.txt`) go to the compliance-only `fda_compliance` campaign, never get the price-beat pitch, and the gate rejects them as `fda_list_not_reviewed` until a person has reviewed them. `leadgen outreach review-list [--segment fda_compliance] [--out review.csv]` prints every lead in that segment (domain, company, vertical, score, owner, email, discovered_via) with its current `fda_review` value, and optionally writes the same rows to a CSV. `leadgen outreach review-approve <domain>... [--all-from-file approved.txt] [--reject]` records the decision as `source_detail.fda_review` = `approved` (the lead can then be enrolled) or `rejected` (it never will be).

An agent should prefer `workflow_dispatch` (it uses the repository's secrets and the shared
`leads.db` cache) and read the job summary table. Do not run `sync-campaigns --start` or raise
the cap without a person agreeing.

## 6. What each disposition does

A human sees every task and approves every drafted reply before it is sent.

The portal's Approve button only marks the draft approved; the hourly `outreach-replies.yml` job (`leadgen outreach send-approved --limit 100`) sends it from the Smartlead mailbox that started the thread. A draft Smartlead rejects is marked `send_failed` with the reason, and one that hits a Smartlead outage stays approved for the next run.

| Disposition | Portal effect | Smartlead |
| --- | --- | --- |
| `interested` | routed to a rep, high-priority task, draft reply for approval | category Interested, lead paused |
| `meeting_requested` | as interested, draft offers the rep's booking link | category Interested, paused |
| `meeting_booked` | routed, task | category Meeting Booked, paused |
| `question_objection` | routed, task, draft answer | category Interested, paused |
| `wrong_person_referral` | routed, task naming the referral | paused |
| `maybe_later` | contact snoozed 60 days (or the date they gave); a task only when confidence is low | paused |
| `out_of_office` | contact snoozed 7 days (or their return date) | category Out of Office, paused |
| `not_interested` | lead marked suppressed, domain suppressed for 180 days | category Not Interested, unsubscribed from the campaign |
| `unsubscribe` | email and domain suppressed permanently, contact marked unsubscribed | category Do Not Contact, unsubscribed globally |
| `bounce` | email suppressed, contact marked bounced | left as is |
| `auto_reply` | recorded only | left as is |
| `unclear` | routed to a rep for a look | left as is |

A bare "stop" reply is always treated as `unsubscribe`, because the email footer offers it.
Freemail domains (gmail.com and similar) are never suppressed as a whole domain.

## Live state (2026-11-27)

- Smartlead: API key created (`leadgen-pipeline`); six campaigns exist in DRAFTED state with sequences, settings and webhooks: glp1_competitor 4707751, trt_peptides 4707755, med_spa_clinic 4707756, pharmacy_general 4707757, other 4707759, generic 4707760. No mailboxes are connected yet, so nothing can send.
- Portal (Lovable Cloud): migrations 0009 to 0011 applied; routes live at `https://sales.myorbithealth.com/api/public/{smartlead-webhook,calcom-webhook,smartlead-reply,pipeline-db/<rest-path>}`; pg_cron jobs `outreach_refresh_variants_nightly` (02:00 UTC) and `outreach_stuck_webhooks` (every 15 min). The pipeline reaches the portal through `pipeline-db` with `LEADGEN_PORTAL_PROXY_URL` + `LEADGEN_PORTAL_TOKEN` (hash registered in `api_clients`); no service-role key anywhere in the pipeline.
- Enrolment gate on real data: 89 companies / 98 named contacts pass today; about 460 companies have only a role mailbox (tier B, needs `--allow-generic`); 274 candidates are not yet enriched; 869 are below the score floor.
- Bookings: one Google Calendar appointment page for everyone (the partner@myorbithealth.com calendar); the portal syncs that calendar every 15 minutes through `/api/public/calendar-sync` (job `calendar_sync_partner`) and links each booking to its contact and lead. Cal.com is not used.
- Footer: legal name MyOrbit Health, Inc., 3524 Silverside Rd #35b, Wilmington, DE 19810, United States (set in `app_settings.outreach` and in the pipeline env).
- GitHub Actions: repository secrets SMARTLEAD_API_KEY, SMARTLEAD_WEBHOOK_SECRET, SMARTLEAD_WEBHOOK_URL, LEADGEN_PORTAL_PROXY_URL, LEADGEN_PORTAL_TOKEN and HUNTER_API_KEY are set; variables LEADGEN_BOOKING_URL, LEADGEN_OUTREACH_COMPANY_LEGAL_NAME and LEADGEN_OUTREACH_POSTAL_ADDRESS are set. Scheduled runs do not enrol until the repository variable LEADGEN_ENROLL is "true" (a manual run can pass enroll=true). ANTHROPIC_API_KEY and the SendBlue keys are still to add.
- Hunter pass on 2026-11-27: 1,154 domains checked, 117 leads gained a named decision-maker (11% hit rate on these small brands), 281 search and 563 verification requests used. The enrolment gate then passes 189 companies / 247 named contacts, and the portal holds 1,670 leads after the sync.
- First GitHub Actions run of `leadgen daily` (run 4, 2026-11-27, 8 minutes): 60 new candidates discovered, 30 enriched plus 100 retried, Hunter people pass on 150 leads (57 gained a named email, 164 credits), 879 re-scored, 297 upserted to the portal, enrolment skipped (off until LEADGEN_ENROLL), classification skipped (ANTHROPIC_API_KEY was added after the run). ANTHROPIC_API_KEY is now a repository secret.
- Lead-supply sprint (2026-11-27): fingerprints and search markers verified on live tenant pages for Akute Health, Canvas Medical, Moxie, Zenoti (booking software, not a competitor), WellieMD, Wizlo, Asher, WellSync, UpScript and Hydreight/VSDHOne (docs/tools/competitor.md has the evidence); a public seed list of 104 DTC telehealth domains from FDA GLP-1 warning letters (seeds/public_lists_2026-11-27.txt); and `leadgen people --finder`, a Hunter Email Finder pass over the owner and decision-maker names we already hold (runs daily after Domain Search). Vendors without a detectable tenant footprint (Spakinect, Remedora, LegUp Rx, NimbusRX, Altro, RxPNow, OutfitMD) are only excluded as leads.
- End of day 2026-11-27: store 3,551 candidates (3,390 enriched); portal 2,487 leads; enrolment gate passes 400 companies / 508 named contacts (glp1_competitor 159, med_spa_clinic 143, pharmacy_general 50, other 34, trt_peptides 14), plus 467 companies with only a role mailbox and 50 FDA-list companies held for review. Hunter today: domain search on 1,263 leads and finder on 219, about 900 credits used.
- Hunter Growth is active (10,000 search and 20,000 verification credits a month); the first `leadgen people` pass over the enriched store ran on 2026-11-27.
- Blocked until filled in: Smartlead mailboxes; portal function secrets (`SMARTLEAD_API_KEY`, `SMARTLEAD_WEBHOOK_SECRET`, `CALCOM_WEBHOOK_SECRET`, `ANTHROPIC_API_KEY`); GitHub Actions secrets (`SMARTLEAD_API_KEY`, `SMARTLEAD_WEBHOOK_SECRET`, `SMARTLEAD_WEBHOOK_URL`, `LEADGEN_PORTAL_PROXY_URL`, `LEADGEN_PORTAL_TOKEN`, `ANTHROPIC_API_KEY`, `HUNTER_API_KEY`, `CALCOM_API_KEY`, `SENDBLUE_API_KEY_ID`, `SENDBLUE_API_SECRET_KEY`).
- Email hygiene: every address is cleaned and classified person / role / junk before enrolment; shared addresses across companies, placeholders, platform mailboxes and brand-named boxes never reach the named tier. MX checks are skipped automatically on networks that cannot answer MX for gmail.com.

## Copy voice (2026-11-27)

Every step-1 email is: greeting, a two or three sentence paragraph written by Claude about that client (what they sell and run today, the one cost or friction that setup creates, a short bridge), then the offer block for the variant (price-beat guarantee on consults and medication or we integrate their pharmacy at no charge; one physician fee per patient covering every medication instead of a consult fee per med; no markup on medication; they keep processor, data and margin; multiple refills; everything customisable), the 20-minute ask, the signature and the CAN-SPAM footer. The paragraph is validated before use: 20 to 75 words, no AI filler phrases, no exclamation marks, no questions, no name, no MyOrbit mention, no medical outcome claims; a failed paragraph is regenerated once and then the deterministic fallback is used. Review a sample with `leadgen outreach enroll --dry-run` before raising the daily cap.

## 2026-11-27 evening: mailbox order and launch sequence

- SmartSenders order `SS-3639018916019-681950-30` was placed in the Smartlead UI (Stripe receipt
  #2009-1026, "domain + mailbox", upfront). Smartlead's confirmation email says delivery takes
  24 to 48 hours and that pre-warmed mailboxes need no warm-up ramp. Track it under
  Email Accounts > SmartSender Orders; the API has no order-status endpoint (every
  `/smart-senders/orders*` path is 404).
- API purchases (support request #431448): Smartlead requires a short verification call before
  `place-order` works for an account. Support (Abigail) is scheduling it; our availability
  (PST, any time) and phone are on the thread. The six brand-variant domains stay reserved
  under the account meanwhile. Until then, extra domains are bought in the UI.
- Launch automation: a scheduled task bound to this session
  (`trig_01Rd6GC8DjhwQN3aunqtE5C4`, every 4 h) checks `/email-accounts`. On delivery it runs the
  scratchpad `attach_mailboxes.py` (from_name, 20 sends/day per mailbox, warm-up on, attach to
  all seven "MOH outbound" campaigns), writes `SMARTLEAD_EMAIL_ACCOUNT_IDS` to `.env`, runs
  `outreach sync-campaigns`, then the first real `outreach enroll --daily-cap 60` and reports
  who was enrolled. It disables itself afterwards.
- Dry run of that first enrolment (no model calls): 15 named contacts at 11 companies, all
  glp1_competitor except one med_spa_clinic, 60/60 sends committed, 389 companies over cap and
  waiting for the daily budget.
- Two fixes found by the dry run, both covered by tests:
  - `load_variants` kept only the first built-in arm per step when the portal had no variant
    rows, so every step-1 email would have been `price_beat` and the A/B test could never
    start. Coverage is now decided per step before the built-in copy is added.
  - `_shares_brand` missed boxes that are a long prefix of the brand (`clearpath@clearpathmetabolic.com`);
    those are role mailboxes now. Short first-name prefixes (`chris@christinemedspa.com`) stay people.
- The portal `variants` table is still empty: `sync-campaigns` fills it (the scheduled task runs
  that before enrolling). Once rows exist the portal copy wins over the built-in one.

## 2026-11-27 17:19 UTC: mailboxes delivered, first enrolment loaded

- Order `SS-3639018916019-681950-30` delivered three pre-warmed Google mailboxes on
  `heathstrategy.co` (Smartlead ids 27161838 paul@, 27161830 weston@, 27161828 grant@), each
  15/day as delivered. Configured via the API: from_name "Shubh Dhruv", 20 sends/day, 12 min
  between sends, signature "Shubh Dhruv / Founder, MyOrbit Health / myorbithealth.com", warm-up
  on at 20/day with no ramp (pre-warmed), attached to all seven "MOH outbound" campaigns.
  `SMARTLEAD_EMAIL_ACCOUNT_IDS=27161838,27161830,27161828` is in `.env`; set the same GitHub
  variable before the daily run is allowed to enrol.
- Known trade-off: the local parts are personas (paul@, weston@, grant@) under a domain that is
  not ours, with "Shubh Dhruv" as the display name. The brand-variant domains replace these as
  soon as Smartlead enables API purchases or they are bought in the UI.
- First real enrolment (`outreach enroll --daily-cap 60 --seed 7`): 15 named contacts at 11
  companies, 11 Claude openers, into campaigns 4707751 (glp1_competitor, 14 leads) and 4707756
  (med_spa_clinic, 1 lead). Campaigns were left DRAFTED on purpose: nothing sends until START.
- Bug found on the way: `cli_enroll._sink()` only recognised the service-key settings, so
  sync-campaigns and enroll had run local-only (portal variants 0, no drafts). Fixed, and the
  pending rows were pushed with `retry_pending_portal_rows`: portal now has 40 variants, 11
  enrolled leads, 15 queued step-1 drafts, 15 contacts with Smartlead ids.
- Pre-send checks before START: (1) an Opus review panel fact-checks every rendered email against
  the company's website and the copy rules (workflow `pre-send-email-review`); (2) an end-to-end
  test lead (shubh@myorbithealth.com) in the otherwise empty "other" campaign 4707759, which was
  STARTed at 17:25 UTC to see the rendered plain-text email, the unsubscribe link, and the
  EMAIL_SENT webhook in the portal. Remove the test lead (or pause that campaign) after step 1.
- The 4-hourly delivery check `trig_01Rd6GC8DjhwQN3aunqtE5C4` is disabled (it would have
  enrolled a second batch).

## 2026-11-27 18:00 UTC: pre-send reviews, persona senders, re-render

- Sender identity (user decision): emails are sent and signed by the mailbox persona, never as
  Shubh. Mailboxes are back to their own names (Paul Scott, Weston Lawson, Grant Lewis) with
  signature "<name> / MyOrbit Health / myorbithealth.com". The sign-off and legal footer live in
  the Smartlead sequence template (`%signature%` + footer with `{{company_name_legal}}`,
  `{{postal_address}}` and Smartlead's `%unsubscribe-text%`), so rendered step bodies carry
  neither. Reply drafts drop their `{{sender_name}}` line and go out with the mailbox signature
  (`reply_add_signature` defaults to true). `LEADGEN_OUTREACH_SENDER_NAME` is now empty.
- Review pass 1 (Opus panel, 11 companies, each fact-checked against its website): 7 of 11 had
  blocking issues, almost all one cause: the seeded platform guess (Cuvo for 3 companies, RxAve,
  MD Integrations, "checkout runs on Telegra MD") was written as fact. Also a scraped page title
  as a company name (Rose MedSpa) and step 3 stating every prospect's cost structure as certain.
  Fixes shipped: `lead_platform()` names a platform only when our crawl fingerprinted it;
  opener prompt treats the platform as a guess and rejects "runs on / takes a cut" claims;
  prescriber contacts are not told their consults are not real; step 2/3 hedged; price_beat
  subject is "your per-consult costs"; `display_company_name()` strips page titles.
- Review pass 2 on the re-rendered copy: 8 of 11 clean. Remaining fit problems were practices
  with in-house prescribers (Cache Medical, Rose MedSpa) where "our physicians do the consults"
  reads as replacing the reader, and Luvo, whose pricing page bundles the consult. Hand-fixed per
  lead (coverage in unlicensed states, medication price and out-of-area patients as the angle),
  Brynne (second Cache Medical prescriber) removed so a three-provider clinic hears from us once.
  Lesson for the system: provider-owned practices need their own sequence (capacity, state
  coverage, pharmacy price), not the platform-replacement pitch. Not built yet.
- Second contacts at two-contact companies (Skin Clique, VitalCore, Olive) are paused and get
  resumed with a two-day delay after START, so identical copy does not hit two inboxes at once.
- Live tests to shubh@: test 2 landed in the inbox from grant@ with clean plain-text rendering,
  the persona signature and the footer, but no unsubscribe link despite `unsubscribe_text` and
  `add_unsubscribe_tag`; test 3 carries `%unsubscribe-text%` in the footer to confirm the link.
- Scratch tooling: `rerender_batch.py` (re-render the batch from the store with corrected facts
  and push to Smartlead + portal drafts) and `review/rendered_leads_v*.json` snapshots.
- Follow-ups: the Cuvo PublicWWW signature over-matches (3 false positives in 11): rebuild or
  drop it before the next discovery run; store-wide, leads whose platform came only from
  `publicwww:signature` or a seed file should have `competitor_platform` demoted to a hypothesis
  (copy already ignores unconfirmed guesses); follow-up booking links reuse the step-1 UTM tag.

## 2026-11-27 18:25 UTC: first live sends

- Campaigns 4707751 (glp1_competitor, 13 leads) and 4707756 (med_spa_clinic, 1 lead) set to
  START at 18:25 UTC. First EMAIL_SENT webhooks arrived at 18:32 UTC; Smartlead sends one email
  per campaign every ~10 min (`min_time_btwn_emails`) across the three mailboxes.
- Opt-out: `%unsubscribe-text%` was sent literally (test 3b) and the campaign-level
  `unsubscribe_text` + `add_unsubscribe_tag` added nothing visible (test 2), so the footer uses a
  reply-based opt-out ("Tell me in a reply and I will not write again"). Test 4 on the empty
  "other" campaign tries `{{unsubscribe_link}}`, `%unsubscribe-link%`, `%unsubscribe%`,
  `{{unsubscribe}}` and `{{sl_unsubscribe_link}}` in one body to find a working link tag.
- Stagger lesson: Smartlead's `resume_lead_with_delay_days` does NOT delay a lead's first step.
  The three paused second contacts resumed at once; Randy (VitalCore) and Alexis (Skin Clique)
  went out the same day as their colleagues. Gino (Olive) was paused before his send and a
  one-shot scheduled task (`trig_01Q5LJz1SrobFjc7rs5SsvoX`, Mon 2026-12-01 09:30 ET) resumes
  him. For the pipeline: enrol the second contact of a company N days after the first instead
  of relying on Smartlead delays.
- Smartlead `DELETE /campaigns/{id}/leads/{lead}` answers a plain "success"; the client now
  tolerates non-JSON success bodies.

## 2026-11-27 21:05 UTC: day 1 closed

- All 13 step-1 emails went out between 18:32 and 21:04 UTC (last three: Atara/Nutree 20:12,
  Wade/Cache Medical 20:31, Tara/Rose MedSpa 21:04). Mailbox split for the day: Grant 10,
  Weston 4, Paul 2 (of 20 each; includes the three test sends). No bounces, opens, clicks or
  replies by 21:05 UTC. Smartlead: glp1 12 in progress + Gino paused, med_spa 1 in progress.
  Portal `email_drafts`: 16 step-1 sent (13 live + 3 tests), Gino queued, Brynne send_failed.
- Step 2 is due from Mon 2026-12-01 (day +4) inside the 08:00-17:00 ET window; Gino's step 1
  resumes the same morning via the one-shot scheduled task.
- A lead added to an already ACTIVE campaign mid-day (TEST 4, 18:26 UTC) sat at STARTED for
  2.5 h without a send; a PAUSED -> START cycle at 21:06 UTC re-kicked the scheduler. If that
  pattern repeats, cycle the campaign status after enrolling into a running campaign.
- Unsubscribe tags, settled (TEST 4b, 21:32 UTC): `{{unsubscribe_link}}`, `{{unsubscribe}}` and
  `{{sl_unsubscribe_link}}` render as empty strings (unknown custom fields); `%unsubscribe-link%`
  and `%unsubscribe%` are sent literally. Smartlead gives API-saved sequences no working link tag,
  so the footer stays reply-based; opt-out replies are classified and suppressed by the webhook
  path. A hosted one-click unsubscribe page on the portal is the upgrade if a link is ever wanted.
- The original TEST 4 lead was orphaned: it was added within a minute of the sequence save and
  sat at STARTED for three hours (a PAUSED -> START cycle did not help). Deleting it and adding a
  fresh address sent within four minutes. Rule: save sequences first, add leads after; if a lead
  stays STARTED past one scheduler cycle, delete and re-add it.
- The "other" campaign (4707759) is back on the standard sequence, PAUSED, with no leads.

## 2026-12-10: first reply, a classifier gap, and operating without local secrets

- **Sends so far.** Step 1 on 11-27 (13), step 2 on 11-30 (13), step 3 on 12-04 (12; Randy's
  sequence stopped on his reply). Step 4 (7 days after step 3) is due 12-11. No bounces.
- **First reply.** randy@vitalcore-health.com (Partner, VitalCore) replied on 12-04 18:53 UTC,
  nine minutes after step 3. The portal classified it `unclear` ("the reply text was redacted"):
  the portal stores reply bodies as `[redacted]` before storage (its no-health-data rule) and the
  Python classifier read that placeholder. Fixed in `process_replies.py`: when the stored text is
  redacted the processor fetches the lead's Smartlead message history and classifies the newest
  reply (quoted lines stripped); with no reply in the history yet it records `unclear` with model
  `none` and no model call. Every sweep (`leadgen daily`, `outreach classify`, the 6-hourly job)
  now retries those text-less `unclear` rows (`ReplyProcessor.redo`, in place: same row, task
  retitled). `outreach classify --redo-unclear` / `--event <id>` do it by hand. Randy's reply is
  picked up by the next sweep (6-hourly at 00:00 UTC) once this commit is on the branch.
- **A no stops the colleague too.** A `not_interested` or `unsubscribe` reply now pauses the
  other enrolled contacts at that company in Smartlead (Rick at VitalCore, if Randy said no).
- **Container rebuilt.** The cloud container was recycled over the weekend: `.env`, `.venv` and
  the scratch SQLite store are gone, so this session cannot call Smartlead directly any more. The
  Actions hold the secrets. New `Outreach ops` workflow (workflow_dispatch, Actions tab -> Run
  workflow): `lead-status`, `lead-pause`, `lead-resume` (campaign id + lead id or email),
  `reclassify-unclear`, `reclassify-event`, `classify`, `pull-stats`. The session's GitHub token
  cannot dispatch workflows (403), so a human clicks Run workflow.
- **Gino (Olive) is still paused.** The 12-01 one-shot resume fired into a container without
  `.env`, so nothing ran. Resume him with `Outreach ops` -> `lead-resume`, campaign `4707751`,
  lead `5022294773`. Chance (Olive) is already at step 3; the opener for Gino is the same
  price-beat angle, so one send is enough.
- **Lesson.** A one-shot scheduled task that needs secrets must run in Actions, not in the session.
- **Outcome, 23:00 UTC.** The ops runner (push-triggered request files, approved by Shubh) did
  both: Gino (Olive) is INPROGRESS again (step 1 goes in the next window), and Randy's reply was
  recovered from Smartlead history and reclassified: `out_of_office`, high confidence, "out of the
  office until Monday and suggests a chat on Tuesday or Wednesday of next week" (requested times
  Tue/Wed 12-09/12-10). That is a live conversation, so: a reply draft from Grant's mailbox is in
  the portal as `pending_approval` (proposes Thu/Fri or Monday, booking link, bring your
  per-consult and per-order costs); the rep task is retitled and high priority; both VitalCore
  contacts (Randy 5022294770, Rick 5022294768) are paused so no automated step 4 lands mid-thread.
  Approve the draft in the portal; the hourly `send-approved` job sends it as a threaded reply.
- **Follow-up for the classifier.** An out-of-office that proposes times is a meeting request in
  disguise; treat `out_of_office` with non-empty `requested_times` as `meeting_requested`
  (route to a rep, draft a reply, pause rather than snooze-and-resume).

## 2026-12-10 (evening): "max everything we pay for"

Audit of the paid services against what the pipeline actually uses, from the ops `usage` run
(Smartlead mailboxes and campaign analytics, Hunter `/v2/account`, the gate dry run) and a
read of the code.

- **Smartlead was at about 5% of capacity.** Three mailboxes at 20 sends a day each is 60 a
  weekday, 300 a week. Actual: the 14 contacts loaded by hand on 11-27, about 4 sends a weekday,
  and nothing new since because every scheduled run passes `--no-enroll`. After step 4 on 12-11
  the mailboxes go idle. The gate dry run has 466 sendable named contacts at 321 companies
  waiting (glp1 181, other 110, pharmacy_general 81, med_spa 58, trt 36).
- **Cap and weekday rule.** The default `LEADGEN_OUTREACH_DAILY_CAP` is now 60 (was 300, which
  would commit 75 contacts a day against 15 the mailboxes can carry) and the workflow always
  passes `--daily-cap` (repo variable `LEADGEN_OUTREACH_DAILY_CAP`, else 60), because the portal
  `app_settings.outreach.daily_cap` otherwise wins over the env. That portal value is 60 too now.
  `leadgen daily` enrols Mon-Fri only: Smartlead sends Mon-Fri, and a weekend enrolment would
  stack three days of step 1 on Monday. 15 named contacts a weekday, 60 sends a day at steady
  state, the whole allowance.
- **Campaigns that are not sending are held back.** `enroll()` reads campaign statuses once per
  run; a candidate whose campaign is DRAFTED / PAUSED / STOPPED is skipped and left unenrolled
  (`skipped_inactive` in the summary), so it is retried when the campaign is started. Today that
  is trt_peptides, pharmacy_general (DRAFTED) and other (PAUSED): 227 contacts that will not
  go out until someone reviews that copy and clicks START in Smartlead (or `outreach
  sync-campaigns --start`). glp1_competitor and med_spa_clinic (239 contacts, ~16 weekdays at
  15 a day) carry enrolment until then.
- **Enrolment is still off.** The switch is the repo variable `LEADGEN_ENROLL=true`. Setting it
  from this session was refused, so a human sets it (Settings > Secrets and variables > Actions >
  Variables) or dispatches `Lead generation` with `enroll=true`. Nothing in this commit turns
  sending on by itself.
- **Hunter (Growth, 10,000 credits a month, resets 12-27)**: 1,105 used, 8,894 left, about 17
  days to go, so about 500 a day is affordable against the 17 a day the people pass spent today.
  The limit was never the budget but the pool: enriched leads with score >= 40, no person
  email, not checked in 90 days. Now: min score 30 (`LEADGEN_PEOPLE_MIN_SCORE`), 250 leads a
  pass (`LEADGEN_PEOPLE_LIMIT`), 300 credits for the Domain Search pass and 150 for the finder
  (`LEADGEN_PEOPLE_MAX_CREDITS`), and a Domain Search that came back empty (free) is retried after
  30 days instead of 90.
- **PublicWWW is paid for and unused by the pipeline**: the Actions secret `PUBLICWWW_API_KEY`
  is empty ("skip publicwww: not configured"). Add the token from publicwww.com/profile/api as
  that secret; no code change needed. Meanwhile the marker queue now rotates by day so the
  markers at the end of the list (WellSync, UpScript, Hydreight) get searched, and the generic
  Cuvo image marker (false positives) is gone, leaving the "Medstra Inc DBA Cuvo Health" footer.
- **Template opener** no longer says "{company} runs on {platform}" (a stack claim the opener
  validator rejects, so every fallback opener for a platform lead was failing validation).
- **Not changed, for the record.** Semrush: the account has no API units left, so wiring the key
  into Actions buys nothing until it is topped up. Lovable credits: the usage endpoint returned
  402 (plan). Cal.com and iClosed: no code calls them; SendBlue only texts booked meetings with
  consent. Anthropic is pay-as-you-go, so there is nothing to "max"; the outreach path costs
  about $0.01 per enrolled contact and $0.004 per reply classified, the enrich extraction is
  the real spend (about 230 Sonnet calls a day).

## 2026-12-11: hands-off mode

The reply side now runs without anyone watching the portal. Every hour (minute 17) and every 6
hours, `Outreach replies` does, in order:

1. **Classify** (`leadgen outreach classify`, now on every run, not only the 6-hourly one). Each
   new Smartlead reply is classified, routed and turned into a rep task as before. An
   out-of-office that proposes times now counts as a meeting request in disguise: it goes to a rep
   with a task titled "Reply (out of office, proposed times): ...".
2. **Send approved drafts** (`leadgen outreach send-approved`): every `approved` reply draft,
   auto-approved or approved by a rep, goes out in the lead's Smartlead thread from the persona
   mailbox (Grant) that holds it.
3. **Notify** (`leadgen outreach notify`): every reply_classifications row with `notified_at`
   null is either silenced (not interested, unsubscribe, bounce, auto reply, plain out of office,
   confident maybe later: no email) or forwarded with Smartlead's forward-email endpoint to the
   inboxes in `app_settings.outreach.notify_to`. The forward carries a short summary (company,
   segment, score, contact, what the classifier read) and what already happened, with the lead's
   own message below it. Smartlead 4xx and replies with no Smartlead ids are logged and marked
   notified (the rep task in the portal still stands), and the step then exits 1: the run goes
   red and GitHub's failed-workflow email tells someone to answer that reply from the Smartlead
   master inbox. 5xx / 429 / network errors are retried next hour. A row is claimed (notified_at
   set) before the forward goes out, so overlapping runs never send it twice; a retryable error
   clears the claim. Notify also waits (retries next hour) while the reply's webhook event is not
   processed yet, and while an auto-approved reply is still queued, so the subject tells the real
   outcome: " - auto-replied with the booking link" only once it was sent, " - auto-reply FAILED,
   needs you" when the send failed. Rows are taken newest first; one still unnotified after 14
   days is marked without a forward (counted `expired`, logged as a warning). A reply that
   carries patient or health detail is still forwarded (the inboxes are the team's own), but the
   classifier summary is withheld and the email says to handle it per policy. A reply that is
   re-classified (`--redo-unclear`, `--event`) is notified again with the new outcome.

**Auto-reply policy.** A reply draft is approved without a rep (`email_drafts.status =
'approved'`, `auto_approved = true`) only when all of these hold: auto-reply is on; the reply is
`interested` or `meeting_requested` at high or medium confidence; the reply has no patient or
health detail (`contains_phi` false); and the classifier's draft passes `valid_auto_reply`: it
contains the `{{booking_link}}` placeholder and no other link, is 15 to 180 words, has no "!" or
em dash, no platform claim, medical claim or AI tell (the same lists the cold-email opener linter
uses), and does not mention unsubscribing. Everything else stays `pending_approval` for a rep.
An auto-approved reply still opens a rep task, titled with " - auto-replied with the booking
link", and the notification says the booking link went out and whether it was sent, queued or
failed.

**Turning auto-reply off.** Set `app_settings.outreach.auto_reply` to `false` in the portal (wins
over the environment), or the repository variable `LEADGEN_AUTO_REPLY` to `false` when the portal
setting is absent (both `Outreach replies` and the daily `leadgen` workflow pass it through,
defaulting to `true`). Drafts already approved still go out on the next hourly send; set them back
to `pending_approval` in the portal to stop them.

**Who gets notified.** `app_settings.outreach.notify_to` (a list, or a comma-separated string;
today shubh@ and partner@myorbithealth.com). When it is absent the repo variable
`LEADGEN_NOTIFY_TO` (comma-separated) is used; with neither, notify logs a warning and sends
nothing. `LEADGEN_PORTAL_URL` (default https://sales.myorbithealth.com) is the portal link in the
notification.

**Do not reply to a forwarded notification.** It was sent from the persona mailbox that holds the
thread, so a reply to it reaches that mailbox, not the lead. Answer by approving the draft in the
Sales Portal, or from the Smartlead master inbox as the persona.

**Schema.** `email_drafts.auto_approved` and `reply_classifications.notified_at` were added by
hand to the live portal on 2026-12-11; `supabase/migrations/0004_hands_off_replies.sql` is the
schema of record for a fresh environment. It also backfills `notified_at` on replies from before
2026-12-11, so a fresh or restored environment does not forward old replies as new.
