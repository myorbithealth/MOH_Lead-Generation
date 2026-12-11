"""Sweep unprocessed Smartlead EMAIL_REPLY webhook events: classify, record, route, act.

The portal's `smartlead-webhook` Edge Function normally does all of this inline. This sweep is the
retry path (it runs from `leadgen daily` and `leadgen outreach classify`): any event whose
processed_at is still null is handled here, and every step is safe to repeat:

  * an existing reply_classifications row for the event is reused (no second Claude call),
  * suppressions are checked before insert, tasks are unique on source 'reply:<id>',
  * the reply draft is looked up by reply_classification_id before it is created.

On any failure the event keeps processed_at null and gets `error`, and the sweep moves on.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from bs4 import BeautifulSoup

from ..config import settings
from . import portal_io, routing
from .classify import strip_quoted, unclear_classification
from .ingest import FREEMAIL
from .models import (
    ACTIONABLE_DISPOSITIONS,
    Classification,
    Disposition,
    Objection,
    RepAssignment,
)
from .personalize import _AI_TELLS, _BANNED, _PLATFORM_CLAIMS

log = logging.getLogger(__name__)

# The portal spec says reply drafts are direction 'outbound'. Note they have no variant_id and no
# sequence_step, so the unique (smartlead_lead_id, sequence_step, direction) index never collides,
# but once sent they count as variant-less sends in outreach_funnel. 'reply' is allowed by the
# check constraint if the team prefers to keep them out of the funnel.
REPLY_DRAFT_DIRECTION = "outbound"
NOT_INTERESTED_SUPPRESSION_DAYS = 180
SNOOZE_DEFAULT_DAYS = {Disposition.maybe_later: 60, Disposition.out_of_office: 7}
DEFAULT_SLA_MINUTES = 60

# Hands-off mode: a reply draft that passes valid_auto_reply for a confident interested /
# meeting_requested reply is approved without a rep, and the hourly send-approved sweep sends it.
AUTO_REPLY_DISPOSITIONS = {Disposition.interested, Disposition.meeting_requested}
AUTO_REPLY_CONFIDENCE = {"high", "medium"}
AUTO_REPLY_MIN_WORDS = 15
AUTO_REPLY_MAX_WORDS = 180
AUTO_REPLIED_SUFFIX = " - auto-replied with the booking link"
# Anything that reads as a link: a scheme, "www.", a bare domain on a common TLD, or any
# dotted host followed by a path (evil.example/x). Checked with {{booking_link}} removed.
_URL_RE = re.compile(
    r"(?:\b(?:https?|ftp)://|\bmailto:|\btel:|\bwww\."
    r"|\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|net|org|io|ai|co|health|us|app|me|ly|care|md|clinic"
    r"|dev|info|biz|uk|ca)\b"
    r"|\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}/)",
    re.IGNORECASE,
)

# Smartlead lead categories by name (ids are fetched once per run: the docs disagree on defaults).
SMARTLEAD_CATEGORY = {
    Disposition.interested: "Interested",
    Disposition.meeting_requested: "Interested",
    Disposition.question_objection: "Interested",
    Disposition.meeting_booked: "Meeting Booked",
    Disposition.not_interested: "Not Interested",
    Disposition.unsubscribe: "Do Not Contact",
    Disposition.out_of_office: "Out of Office",
}
NO_PAUSE = {Disposition.auto_reply, Disposition.unclear, Disposition.bounce}

Classifier = Callable[[str, str | None, str | None, dict], tuple[Classification, str]]


# ---------------------------------------------------------------------- payload parsing
@dataclass
class ReplyFacts:
    lead_email: str | None
    reply_text: str
    subject: str | None
    campaign_id: int | None
    smartlead_lead_id: int | None
    stats_id: str | None
    sequence_number: int | None
    replied_at: str | None
    sent_subject: str | None = None
    sent_body: str | None = None


def html_to_text(html: str | None) -> str:
    if not html:
        return ""
    return BeautifulSoup(html, "lxml").get_text("\n").strip()


REDACTED = "[redacted]"
INBOUND_KINDS = ("reply", "inbound", "received")


def is_redacted(text: str | None) -> bool:
    """True when the portal stored only its privacy placeholder ('[redacted]') or nothing at all."""
    return not (text or "").replace(REDACTED, "").strip()


def inbound_text(message: dict) -> str:
    """The text of one Smartlead message-history entry (plain text first, else the HTML converted)."""
    text = str(message.get("text") or "").strip()
    return text or html_to_text(message.get("html") or message.get("email_body"))


def latest_reply_text(history: Any) -> str | None:
    """The newest reply from the lead in a Smartlead message-history response, quoted lines removed.

    The portal redacts reply bodies before storing the webhook, so this is where the classifier
    gets the words from. Smartlead answers {history: [{type: SENT|REPLY, email_body, time}]}.
    """
    if isinstance(history, dict):
        messages = history.get("history") or history.get("messages") or []
    else:
        messages = history or []
    inbound = [
        m
        for m in messages
        if isinstance(m, dict) and str(m.get("type") or m.get("direction") or "").lower() in INBOUND_KINDS
    ]
    if not inbound:
        return None
    newest = max(inbound, key=lambda m: str(m.get("time") or m.get("received_at") or m.get("sent_at") or ""))
    text = strip_quoted(inbound_text(newest)).strip()
    return text or None


REPLY_UNAVAILABLE = (
    "Reply text unavailable: the portal stores reply bodies redacted and the Smartlead message "
    "history has no reply yet. Re-run `leadgen outreach classify --redo-unclear` later."
)


def _int(value: Any) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def extract_reply(payload: dict) -> ReplyFacts:
    """Read the three Smartlead payload shapes seen in their docs (see webhook notes in the plan)."""
    reply_message = payload.get("reply_message") or {}
    old_reply = payload.get("reply") or {}
    old_lead = payload.get("lead") or {}
    sent = payload.get("sent_message") or {}
    text = (
        reply_message.get("text")
        or old_reply.get("body")
        or html_to_text(reply_message.get("html"))
        or html_to_text(payload.get("reply_body"))
        or payload.get("preview_text")
        or ""
    )
    lead_email = (
        payload.get("sl_lead_email")
        or payload.get("lead_email")
        or old_lead.get("email")
        or payload.get("to_email")
    )
    return ReplyFacts(
        lead_email=(lead_email or "").strip().lower() or None,
        reply_text=str(text).strip(),
        subject=payload.get("subject")
        or old_reply.get("subject")
        or (payload.get("email") or {}).get("subject"),
        campaign_id=_int(payload.get("campaign_id")),
        smartlead_lead_id=_int(payload.get("sl_email_lead_id") or payload.get("lead_id")),
        stats_id=str(payload["stats_id"]) if payload.get("stats_id") else None,
        sequence_number=_int(payload.get("sequence_number")),
        replied_at=reply_message.get("time")
        or payload.get("time_replied")
        or old_reply.get("received_at")
        or payload.get("event_timestamp"),
        sent_subject=sent.get("subject"),
        sent_body=sent.get("text") or html_to_text(sent.get("html")) or None,
    )


def classification_from_row(row: dict) -> Classification:
    """Rebuild the Classification stored on a reply_classifications row (retry path)."""
    return Classification(
        disposition=Disposition(row["disposition"]),
        confidence=row.get("confidence") or "low",
        summary=row.get("summary") or "",
        snooze_until=row.get("snooze_until"),
        referral=row.get("referral"),
        requested_times=row.get("requested_times") or [],
        objection=row.get("objection") or Objection.none,
        draft_reply=row.get("draft_reply"),
        contains_phi=bool(row.get("contains_phi")),
    )


def fill_placeholders(text: str, assignment: RepAssignment | None) -> str:
    if assignment is None:
        return text
    if assignment.booking_link:
        text = text.replace("{{booking_link}}", assignment.booking_link)
    if assignment.rep_name and assignment.rep_name != "unassigned":
        text = text.replace("{{sender_name}}", assignment.rep_name)
    return text


def needs_rep(c: Classification) -> bool:
    """A human looks at positives, questions, referrals, unclear replies and unsure maybe-laters.

    An out-of-office that proposes times is a meeting request in disguise, so it goes to a rep too.
    """
    if c.disposition in ACTIONABLE_DISPOSITIONS or c.disposition == Disposition.unclear:
        return True
    if c.disposition == Disposition.out_of_office and c.requested_times:
        return True
    return c.disposition == Disposition.maybe_later and c.confidence == "low"


def disposition_words(c: Classification) -> str:
    """The disposition as words for titles and subjects ('out of office, proposed times')."""
    words = c.disposition.value.replace("_", " ")
    if c.disposition == Disposition.out_of_office and c.requested_times:
        words += ", proposed times"
    return words


def valid_auto_reply(text: str | None) -> bool:
    """True when a classifier draft is safe to send without a rep looking at it.

    The only link is the {{booking_link}} placeholder; 15-180 words; no '!' or em dash; none of the
    platform claims, medical claims or AI tells the cold-email linter rejects; no unsubscribe talk.
    """
    text = (text or "").strip()
    if not text or "{{booking_link}}" not in text:
        return False
    if not AUTO_REPLY_MIN_WORDS <= len(text.split()) <= AUTO_REPLY_MAX_WORDS:
        return False
    if "!" in text or "\u2014" in text or _URL_RE.search(text.replace("{{booking_link}}", " ")):
        return False
    if _PLATFORM_CLAIMS.search(text) or _BANNED.search(text) or _AI_TELLS.search(text):
        return False
    return "unsubscribe" not in text.lower()


def _reply_subject(subject: str | None) -> str:
    subject = (subject or "").strip() or "your note"
    return subject if subject.lower().startswith("re:") else f"Re: {subject}"


# ---------------------------------------------------------------------- processor
class ReplyProcessor:
    def __init__(
        self, portal, classifier: Classifier | None = None, smartlead=None, today: date | None = None
    ):
        self.portal = portal
        self.classifier = classifier or self._default_classifier
        self._smartlead = smartlead
        self._smartlead_loaded = smartlead is not None
        self._categories: dict[str, Any] | None = None
        self.today = today or date.today()
        self._outreach: dict | None = None

    # -- dependencies, created lazily so a dry run needs no keys
    @staticmethod
    def _default_classifier(text, subject, body, ctx):
        from .classify import classify_reply_with_model

        return classify_reply_with_model(text, subject, body, ctx)

    @property
    def smartlead(self):
        if not self._smartlead_loaded:
            self._smartlead_loaded = True
            try:
                from .smartlead import SmartleadClient  # written by the enrolment work

                self._smartlead = SmartleadClient()
            except (ImportError, RuntimeError) as exc:
                log.warning("Smartlead client unavailable, skipping pause/category: %s", exc)
        return self._smartlead

    @property
    def outreach_settings(self) -> dict:
        if self._outreach is None:
            try:
                self._outreach = portal_io.get_app_setting(self.portal, "outreach")
            except Exception as exc:  # noqa: BLE001
                log.warning("could not read app_settings.outreach: %s", exc)
                self._outreach = {}
        return self._outreach

    # -- the sweep
    def run(self, limit: int = 200) -> dict[str, int]:
        return self._sweep(portal_io.unprocessed_reply_events(self.portal, limit))

    def redo(
        self, event_ids: list[str] | None = None, *, limit: int = 50, only_missing_text: bool = True
    ) -> dict[str, int]:
        """Classify again: the given events, or the 'unclear' ones that never saw the reply's words.

        The portal stores reply bodies redacted, so a reply classified before Smartlead's message
        history had it comes out 'unclear' with a summary that says so (or model 'none'). Those are
        redone each sweep until the words are there; `only_missing_text=False` redoes every
        'unclear' reply. The classification row is updated in place.
        """
        if event_ids:
            targets = list(event_ids)
        else:
            rows = self.portal.select(
                "reply_classifications", {"disposition": "eq.unclear"}, order="created_at.asc", limit=limit
            )
            if only_missing_text:
                rows = [
                    r
                    for r in rows
                    if r.get("model") == "none" or "redact" in (r.get("summary") or "").lower()
                ]
            targets = [row["webhook_event_id"] for row in rows if row.get("webhook_event_id")]
        events = [
            event
            for eid in targets
            for event in self.portal.select("webhook_events", {"id": f"eq.{eid}"}, limit=1)
        ]
        return self._sweep(events, redo=True)

    def _sweep(self, events: list[dict], *, redo: bool = False) -> dict[str, int]:
        stats = {"events": 0, "processed": 0, "failed": 0}
        for event in events:
            stats["events"] += 1
            try:
                disposition = self.process_event(event, redo=redo)
                portal_io.mark_event(self.portal, event["id"])
                stats["processed"] += 1
                stats[disposition] = stats.get(disposition, 0) + 1
            except Exception as exc:
                log.exception("reply event %s failed", event.get("id"))
                stats["failed"] += 1
                try:
                    portal_io.mark_event(self.portal, event["id"], error=f"{type(exc).__name__}: {exc}")
                except Exception:
                    log.exception("could not record error on event %s", event.get("id"))
        return stats

    def process_event(self, event: dict, *, redo: bool = False) -> str:
        facts = extract_reply(event.get("payload") or {})
        contact, draft, lead_domain = self._resolve(facts)
        lead = portal_io.get_lead(self.portal, lead_domain) if lead_domain else None

        unavailable = False
        if is_redacted(facts.reply_text):
            recovered = self._recover_reply_text(facts, contact)
            if recovered:
                facts.reply_text = recovered
            else:
                unavailable = True

        existing = portal_io.classification_for_event(self.portal, event["id"])
        if existing and not redo:
            c = classification_from_row(existing)
            rc = existing
            assignment = self._route(c, lead_domain, contact, lead) if needs_rep(c) else None
        else:
            if unavailable:
                c, model = unclear_classification(REPLY_UNAVAILABLE), "none"
            else:
                c, model = self.classifier(
                    facts.reply_text,
                    (draft or {}).get("subject") or facts.sent_subject or facts.subject,
                    (draft or {}).get("body") or facts.sent_body,
                    self._lead_context(lead),
                )
            assignment = self._route(c, lead_domain, contact, lead) if needs_rep(c) else None
            row = self._classification_row(event, c, model, contact, draft, lead_domain, assignment)
            if existing:
                rc = self._replace_classification(existing, row, c, contact, lead_domain, lead)
            else:
                rc = self._insert_classification(event, row)

        self._update_records(c, facts, contact, draft, lead_domain, lead, assignment)
        self._write_suppressions(c, facts, lead_domain)
        if assignment and assignment.rep_id:
            auto_replied = False
            if c.draft_reply:
                auto_replied = self._create_draft(c, rc, facts, contact, draft, lead_domain, assignment)
            self._create_task(c, rc, contact, lead_domain, lead, assignment, auto_replied=auto_replied)
        self._update_smartlead(c, facts, contact, lead_domain)
        return c.disposition.value

    def _recover_reply_text(self, facts: ReplyFacts, contact: dict | None) -> str | None:
        """The reply's words from Smartlead's message history (the portal stores them redacted)."""
        campaign_id = facts.campaign_id or (contact or {}).get("smartlead_campaign_id")
        lead_id = facts.smartlead_lead_id or (contact or {}).get("smartlead_lead_id")
        if not campaign_id or not lead_id or self.smartlead is None:
            return None
        try:
            history = self.smartlead.message_history(int(campaign_id), int(lead_id))
        except Exception as exc:  # noqa: BLE001
            log.warning("Smartlead message history failed for lead %s: %s", lead_id, exc)
            return None
        text = latest_reply_text(history)
        if text:
            log.info("recovered the redacted reply from %s via Smartlead message history", facts.lead_email)
        return text

    # -- lookups
    def _resolve(self, facts: ReplyFacts) -> tuple[dict | None, dict | None, str | None]:
        """(contact, the outbound draft replied to, lead domain)."""
        draft = portal_io.find_outbound_draft(
            self.portal,
            smartlead_lead_id=facts.smartlead_lead_id,
            sequence_step=facts.sequence_number,
            to_email=facts.lead_email,
        )
        contact = None
        if draft and draft.get("contact_id"):
            contact = portal_io.get_contact(self.portal, draft["contact_id"])
        if contact is None and facts.lead_email:
            contact = portal_io.find_contact_by_email(self.portal, facts.lead_email)
        if draft is None and contact is not None:
            draft = portal_io.find_outbound_draft(self.portal, contact_id=contact["id"])
        lead_domain = (contact or {}).get("lead_domain") or (draft or {}).get("lead_domain")
        if not lead_domain and facts.lead_email and "@" in facts.lead_email:
            domain = facts.lead_email.split("@", 1)[1]
            lead_domain = None if domain in FREEMAIL else domain
        return contact, draft, lead_domain

    @staticmethod
    def _lead_context(lead: dict | None) -> dict:
        lead = lead or {}
        keys = ("company_name", "vertical", "competitor_platform", "score", "segment", "legitscript_status")
        return {k: lead.get(k) for k in keys if lead.get(k) is not None}

    def _route(self, c: Classification, lead_domain, contact, lead) -> RepAssignment:
        return routing.route(
            lead_domain, c.disposition.value, self.portal, contact_id=(contact or {}).get("id"), lead=lead
        )

    # -- writes
    @staticmethod
    def _classification_row(event, c: Classification, model, contact, draft, lead_domain, assignment) -> dict:
        return {
            "webhook_event_id": event["id"],
            "contact_id": (contact or {}).get("id"),
            "lead_domain": lead_domain,
            "email_draft_id": (draft or {}).get("id"),
            "disposition": c.disposition.value,
            "confidence": c.confidence,
            "summary": c.summary,
            "objection": c.objection.value,
            "snooze_until": c.snooze_until.isoformat() if c.snooze_until else None,
            "referral": c.referral.model_dump() if c.referral else None,
            "requested_times": c.requested_times,
            "draft_reply": c.draft_reply,
            "contains_phi": c.contains_phi,
            "model": model,
            "routed_to": assignment.rep_id if assignment else None,
        }

    def _insert_classification(self, event, row: dict):
        inserted = portal_io.insert_ignoring_duplicates(self.portal, "reply_classifications", row)
        return inserted or portal_io.classification_for_event(self.portal, event["id"]) or row

    def _replace_classification(self, existing: dict, row: dict, c, contact, lead_domain, lead) -> dict:
        """Update the stored classification in place (redo) and retitle the rep task it opened."""
        # notified_at cleared: the re-classified reply is notified again with the new outcome
        self.portal.patch(
            "reply_classifications", {"id": f"eq.{existing['id']}"}, {**row, "notified_at": None}
        )
        rc = {**existing, **row, "notified_at": None}
        title = self._task_title(c, contact, lead_domain, lead)
        if not needs_rep(c):
            title += " (handled automatically on re-classification)"
        elif self._has_auto_approved_draft(existing["id"]):
            title += AUTO_REPLIED_SUFFIX
        self.portal.patch(
            "tasks",
            {"source": f"eq.reply:{existing['id']}"},
            {"title": title[:300], "priority": self._task_priority(c)},
        )
        return rc

    def _snooze_until(self, c: Classification) -> date | None:
        if c.disposition not in SNOOZE_DEFAULT_DAYS:
            return None
        return c.snooze_until or self.today + timedelta(days=SNOOZE_DEFAULT_DAYS[c.disposition])

    def _update_records(self, c, facts, contact, draft, lead_domain, lead, assignment) -> None:
        now = portal_io.now_iso()
        if lead:
            values: dict[str, Any] = {"disposition": c.disposition.value}
            if c.disposition in (Disposition.not_interested, Disposition.unsubscribe):
                values |= {"suppressed_at": now, "suppression_reason": c.disposition.value}
            self.portal.patch("leads", {"domain": f"eq.{lead['domain']}"}, values)
        if contact:
            values = {"last_replied_at": facts.replied_at or now}
            if assignment and assignment.rep_id:
                values["routed_to"] = assignment.rep_id
            snooze = self._snooze_until(c)
            if snooze:
                values["snooze_until"] = snooze.isoformat()
            if c.disposition == Disposition.unsubscribe:
                values["unsubscribed_at"] = now
            if c.disposition == Disposition.bounce:
                values["bounced_at"] = now
            self.portal.patch("contacts", {"id": f"eq.{contact['id']}"}, values)
        if draft and not draft.get("replied_at"):
            self.portal.patch(
                "email_drafts", {"id": f"eq.{draft['id']}"}, {"replied_at": now, "status": "replied"}
            )

    def _write_suppressions(self, c: Classification, facts: ReplyFacts, lead_domain: str | None) -> None:
        email = facts.lead_email
        domain = lead_domain if lead_domain and lead_domain not in FREEMAIL else None
        source = "reply_classifier"
        if c.disposition == Disposition.not_interested and domain:
            expires = datetime.now(UTC) + timedelta(days=NOT_INTERESTED_SUPPRESSION_DAYS)
            portal_io.add_suppression(
                self.portal,
                email=None,
                domain=domain,
                reason="not_interested",
                source=source,
                expires_at=expires,
            )
        elif c.disposition == Disposition.unsubscribe:
            if email:
                portal_io.add_suppression(
                    self.portal, email=email, domain=domain, reason="unsubscribe", source=source
                )
            if domain:
                portal_io.add_suppression(
                    self.portal, email=None, domain=domain, reason="unsubscribe", source=source
                )
        elif c.disposition == Disposition.bounce and email:
            portal_io.add_suppression(self.portal, email=email, domain=domain, reason="bounce", source=source)

    @staticmethod
    def _task_title(c: Classification, contact, lead_domain, lead) -> str:
        company = (lead or {}).get("company_name") or lead_domain or (contact or {}).get("email") or "unknown"
        title = f"Reply ({disposition_words(c)}): {company}"
        if c.referral and (c.referral.name or c.referral.email):
            title += f" - referral {c.referral.name or ''} {c.referral.email or ''}".rstrip()
        return title

    @staticmethod
    def _task_priority(c: Classification) -> str:
        return (
            "high" if c.disposition in (Disposition.meeting_requested, Disposition.interested) else "normal"
        )

    def _create_task(
        self, c: Classification, rc: dict, contact, lead_domain, lead, assignment, *, auto_replied=False
    ) -> None:
        sla = int(self.outreach_settings.get("reply_sla_minutes") or DEFAULT_SLA_MINUTES)
        title = self._task_title(c, contact, lead_domain, lead)
        if auto_replied:
            # keep the suffix when the 300-char cut applies
            title = title[: 300 - len(AUTO_REPLIED_SUFFIX)] + AUTO_REPLIED_SUFFIX
        portal_io.insert_ignoring_duplicates(
            self.portal,
            "tasks",
            {
                "title": title[:300],
                "due_at": (datetime.now(UTC) + timedelta(minutes=sla)).isoformat(),
                "priority": self._task_priority(c),
                "assignee_id": assignment.rep_id,
                "company_id": (contact or {}).get("company_id"),
                "contact_id": (contact or {}).get("id"),
                "lead_domain": lead_domain,
                "source": f"reply:{rc.get('id') or rc.get('webhook_event_id')}",
            },
        )

    def _has_auto_approved_draft(self, rc_id) -> bool:
        rows = self.portal.select("email_drafts", {"reply_classification_id": f"eq.{rc_id}"}, limit=1)
        return bool(rows and rows[0].get("auto_approved"))

    def _auto_approve(self, c: Classification, body: str | None) -> bool:
        """Hands-off mode: send the classifier's booking-link reply without waiting for a rep."""
        enabled = self.outreach_settings.get("auto_reply", settings.auto_reply)
        if isinstance(enabled, str):  # a hand-edited setting may hold "false"
            enabled = enabled.strip().lower() in {"true", "1", "yes", "on"}
        return bool(
            enabled
            and c.disposition in AUTO_REPLY_DISPOSITIONS
            and c.confidence in AUTO_REPLY_CONFIDENCE
            and not c.contains_phi
            and valid_auto_reply(body)
        )

    def _create_draft(self, c, rc: dict, facts: ReplyFacts, contact, draft, lead_domain, assignment) -> bool:
        """Insert the reply draft once. Returns True when the (new or existing) draft is auto-approved."""
        rc_id = rc.get("id")
        if rc_id:
            existing = self.portal.select("email_drafts", {"reply_classification_id": f"eq.{rc_id}"}, limit=1)
            if existing:
                return bool(existing[0].get("auto_approved"))
        to_email = facts.lead_email or (contact or {}).get("email")
        if not to_email:
            return False
        # Checked on the classifier's text, before placeholders are filled: the only link allowed
        # is {{booking_link}}.
        auto = self._auto_approve(c, c.draft_reply)
        if auto:
            log.info("reply classification %s: draft auto-approved (booking link reply)", rc_id)
        self.portal.insert(
            "email_drafts",
            {
                "to_email": to_email,
                "subject": _reply_subject(facts.subject or (draft or {}).get("subject")),
                "body": fill_placeholders(c.draft_reply, assignment),
                "status": "approved" if auto else "pending_approval",
                "auto_approved": auto,
                "approver_id": assignment.rep_id,
                "contact_id": (contact or {}).get("id"),
                "lead_domain": lead_domain,
                "direction": REPLY_DRAFT_DIRECTION,
                "smartlead_campaign_id": facts.campaign_id or (contact or {}).get("smartlead_campaign_id"),
                "smartlead_lead_id": facts.smartlead_lead_id or (contact or {}).get("smartlead_lead_id"),
                "smartlead_stats_id": facts.stats_id or (draft or {}).get("smartlead_stats_id"),
                "reply_classification_id": rc_id,
            },
        )
        return auto

    # -- Smartlead
    def _category_id(self, name: str):
        if self._categories is None:
            self._categories = {}
            try:
                for cat in self.smartlead.fetch_categories() or []:
                    self._categories[str(cat.get("name", "")).strip().lower()] = cat.get("id")
            except Exception as exc:  # noqa: BLE001
                log.warning("could not fetch Smartlead categories: %s", exc)
        return self._categories.get(name.lower())

    def _update_smartlead(self, c: Classification, facts: ReplyFacts, contact, lead_domain=None) -> None:
        if c.disposition in NO_PAUSE or self.smartlead is None:
            return
        campaign_id = facts.campaign_id or (contact or {}).get("smartlead_campaign_id")
        lead_id = facts.smartlead_lead_id or (contact or {}).get("smartlead_lead_id")
        if not campaign_id or not lead_id:
            log.info("no Smartlead campaign/lead id for %s; not pausing", facts.lead_email)
            return
        try:
            name = SMARTLEAD_CATEGORY.get(c.disposition)
            category_id = self._category_id(name) if name else None
            if c.disposition == Disposition.out_of_office:
                self._snooze_ooo(c, campaign_id, lead_id, category_id)
                return
            if category_id is not None:
                self.smartlead.set_lead_category(campaign_id, lead_id, category_id, pause=True)
            else:
                self.smartlead.pause_lead(campaign_id, lead_id)
            if c.disposition == Disposition.unsubscribe:
                self.smartlead.unsubscribe_lead_globally(lead_id)
            elif c.disposition == Disposition.not_interested:
                self.smartlead.unsubscribe_lead(campaign_id, lead_id)
            if c.disposition in (Disposition.unsubscribe, Disposition.not_interested):
                self._pause_colleagues(lead_domain, lead_id)
        except Exception:
            # Opt-outs must reach Smartlead, so fail the event and let the next sweep retry. For the
            # rest, Smartlead's stop-on-reply already paused the lead; the portal rows are what count.
            if c.disposition in (Disposition.unsubscribe, Disposition.not_interested):
                raise
            log.warning("Smartlead update failed for lead %s", lead_id, exc_info=True)

    def _pause_colleagues(self, lead_domain: str | None, lead_id) -> None:
        """A no from one person stops the sequence for everyone else at that company too.

        Smartlead's stop-on-reply only knows the replying lead; the colleague enrolled alongside
        would keep getting follow-ups. Pausing (not unsubscribing) leaves the rep a way back.
        """
        if not lead_domain or lead_domain in FREEMAIL:
            return
        rows = self.portal.select(
            "contacts", {"lead_domain": f"eq.{lead_domain}", "smartlead_lead_id": "not.is.null"}
        )
        for row in rows:
            other, campaign = row.get("smartlead_lead_id"), row.get("smartlead_campaign_id")
            if not other or not campaign or int(other) == int(lead_id):
                continue
            try:
                self.smartlead.pause_lead(int(campaign), int(other))
                log.info(
                    "paused colleague %s at %s after a no from lead %s",
                    row.get("email"),
                    lead_domain,
                    lead_id,
                )
            except Exception:
                log.warning(
                    "could not pause colleague %s at %s", row.get("email"), lead_domain, exc_info=True
                )

    def _snooze_ooo(self, c: Classification, campaign_id, lead_id, category_id) -> None:
        """Out of office: keep the sequence, resuming at the same step once the person is back.

        Plan 6.5: pause until snooze_until, then resume. A plain pause would never be lifted
        (nothing else resumes leads), so the lead is resumed with Smartlead's own delay instead.
        """
        if category_id is not None:
            self.smartlead.set_lead_category(campaign_id, lead_id, category_id, pause=False)
        snooze = self._snooze_until(c) or self.today
        delay_days = max(1, (snooze - self.today).days)
        self.smartlead.resume_lead(campaign_id, lead_id, delay_days=delay_days)


def process_replies(
    portal, limit: int = 200, *, classifier: Classifier | None = None, smartlead=None
) -> dict:
    """Entry point for `leadgen daily` and `leadgen outreach classify`.

    New replies first; then the ones left 'unclear' for want of text are tried again, since
    Smartlead's message history may have the reply by now.
    """
    if classifier is None and not settings.anthropic_key:
        log.warning("ANTHROPIC_API_KEY not set; reply sweep skipped")
        return {"events": 0, "processed": 0, "failed": 0, "skipped_no_key": 1}
    processor = ReplyProcessor(portal, classifier=classifier, smartlead=smartlead)
    stats = processor.run(limit)
    redone = processor.redo(limit=20)
    stats["redone"] = redone["processed"]
    stats["redo_failed"] = redone["failed"]
    return stats
