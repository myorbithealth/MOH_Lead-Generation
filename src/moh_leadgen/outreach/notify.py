"""Forward every reply that needs a human to the team inboxes, through Smartlead.

Hands-off mode (`leadgen outreach notify`, hourly after classify and send-approved): each
reply_classifications row with notified_at null is either

  * silenced (no email): replies nobody has to act on (not interested, unsubscribe, bounce,
    auto replies, plain out-of-office, confident maybe-later), or
  * forwarded with Smartlead's forward-email endpoint to app_settings.outreach.notify_to, with a
    short summary above the lead's own message: who they are, what the classifier read, and what
    already happened (Grant's mailbox answered with the booking link, or a draft waits for
    approval, or nobody has answered yet).

The forward goes out from the persona mailbox that holds the thread, so replying to the
notification would reach that mailbox, not the lead; the body says so.

A row is claimed (notified_at set) before the forward goes out, so two overlapping runs never
forward it twice; a retryable Smartlead error (5xx, 429, network) clears the claim again.

Outcomes per row: sent / silenced / unroutable (no Smartlead ids anywhere) / failed (Smartlead
4xx) / expired (still unnotified after EXPIRE_DAYS) all leave notified_at set; retry leaves it
null for the next run: Smartlead was unavailable, the classify sweep has not finished the reply's
webhook event, or an auto-approved reply is still queued (the notification waits for the real
send outcome). skipped means another run claimed the row first. Reply bodies are never logged.
"""

from __future__ import annotations

import html
import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from ..config import settings
from . import portal_io
from .models import Disposition, Objection
from .process_replies import (
    AUTO_REPLIED_SUFFIX,
    classification_from_row,
    disposition_words,
    extract_reply,
    needs_rep,
)
from .send_replies import body_to_html, latest_inbound
from .smartlead import SmartleadError

log = logging.getLogger(__name__)

MASTER_INBOX_URL = "https://app.smartlead.ai/app/master-inbox"
AUTO_REPLY_FAILED_SUFFIX = " - auto-reply FAILED, needs you"
SUBJECT_MAX = 200
EXPIRE_DAYS = 14
PHI_NOTICE = (
    "<b>Contains patient or health detail:</b> handle per policy; the classifier summary is withheld."
)
_SUBJECT_JUNK_RE = re.compile(r"[\x00-\x1f\x7f\s]+")


def _int(value: Any) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _split(value: Any) -> list[str]:
    """A list or a comma-separated string of addresses, trimmed and de-duplicated."""
    if not value:
        return []
    items = value if isinstance(value, list | tuple) else str(value).split(",")
    out: list[str] = []
    for item in items:
        address = str(item or "").strip()
        if address and address.lower() not in {a.lower() for a in out}:
            out.append(address)
    return out


def _esc(value: Any) -> str:
    return body_to_html("" if value is None else str(value))


def _retryable(exc: SmartleadError) -> bool:
    return exc.status is None or exc.status == 429 or exc.status >= 500


def _one_line(value: Any) -> str:
    """Control characters and runs of whitespace collapsed to single spaces (for a subject)."""
    return _SUBJECT_JUNK_RE.sub(" ", "" if value is None else str(value)).strip()


def _parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _draft_sent(draft: dict | None) -> bool:
    return bool(draft) and (draft.get("status") == "sent" or bool(draft.get("sent_at")))


def payload_ids(payload: dict) -> tuple[str | None, str | None]:
    """(message_id, stats_id) of the lead's reply when the stored webhook payload kept them."""
    reply_message = payload.get("reply_message") if isinstance(payload.get("reply_message"), dict) else {}
    message_id = payload.get("message_id") or reply_message.get("message_id")
    stats_id = extract_reply(payload).stats_id or payload.get("email_stats_id")
    return (str(message_id) if message_id else None, str(stats_id) if stats_id else None)


class ReplyNotifier:
    def __init__(
        self,
        portal,
        smartlead=None,
        *,
        to: list[str] | None = None,
        dry_run: bool = False,
        now: Callable[[], datetime] | datetime | None = None,
    ):
        self.portal = portal
        self.smartlead = smartlead
        self._to = to
        self.dry_run = dry_run
        if isinstance(now, datetime):
            fixed = now
            self.now = lambda: fixed
        else:
            self.now = now or (lambda: datetime.now(UTC))
        self._outreach: dict | None = None

    @property
    def outreach(self) -> dict:
        if self._outreach is None:
            try:
                self._outreach = portal_io.get_app_setting(self.portal, "outreach")
            except Exception as exc:  # noqa: BLE001 - fall back to the env settings
                log.warning("could not read app_settings.outreach: %s", exc)
                self._outreach = {}
        return self._outreach

    @property
    def recipients(self) -> list[str]:
        if self._to:
            return _split(self._to)
        return _split(self.outreach.get("notify_to")) or _split(settings.notify_to)

    # ------------------------------------------------------------------ the sweep
    def pending(self, limit: int) -> list[dict]:
        # newest first: a backlog of rows that keep failing cannot starve new replies
        return self.portal.select(
            "reply_classifications", {"notified_at": "is.null"}, order="created_at.desc", limit=limit
        )

    def _expired(self, row: dict) -> bool:
        created = _parse_time(row.get("created_at"))
        return created is not None and created < self.now() - timedelta(days=EXPIRE_DAYS)

    def run(self, limit: int = 100) -> dict:
        recipients = self.recipients
        if not recipients:
            log.warning("no notify_to in app_settings.outreach or LEADGEN_NOTIFY_TO; not notifying")
            return {"skipped_no_recipients": 1}
        stats: dict[str, Any] = {
            "pending": 0,
            "sent": 0,
            "silenced": 0,
            "unroutable": 0,
            "failed": 0,
            "retry": 0,
            "expired": 0,
        }
        if self.dry_run:
            stats["would_send"] = []
        for row in self.pending(limit):
            stats["pending"] += 1
            if self._expired(row):
                log.warning(
                    "reply classification %s still unnotified after %d days; marked without forwarding",
                    row.get("id"),
                    EXPIRE_DAYS,
                )
                self._mark(row["id"])
                stats["expired"] += 1
                continue
            try:
                outcome, subject = self.notify_one(row, recipients)
            except Exception:
                log.exception("reply classification %s could not be notified", row.get("id"))
                outcome, subject = "retry", None
            if outcome == "would_send":
                stats["would_send"].append(subject)
            else:
                stats[outcome] = stats.get(outcome, 0) + 1
        return stats

    def notify_one(self, row: dict, recipients: list[str]) -> tuple[str, str | None]:
        rc_id = row["id"]
        event = self._event(row.get("webhook_event_id"))
        if event is not None and not event.get("processed_at"):
            log.info("reply classification %s: webhook event not processed yet, will retry", rc_id)
            return "retry", None
        c = classification_from_row(row)
        draft = self._draft(rc_id)
        auto = bool((draft or {}).get("auto_approved"))
        if not (needs_rep(c) or auto):
            self._mark(rc_id)
            return "silenced", None
        if auto and not _draft_sent(draft) and (draft or {}).get("status") == "approved":
            # queued: send-approved runs first in the same job, so Smartlead was down; tell the
            # team the real outcome next hour instead of "auto-replied" for a reply not yet sent
            log.info("reply classification %s: auto-approved reply not sent yet, will retry", rc_id)
            return "retry", None

        contact = portal_io.get_contact(self.portal, row["contact_id"]) if row.get("contact_id") else None
        lead = portal_io.get_lead(self.portal, row["lead_domain"]) if row.get("lead_domain") else None
        payload = (event or {}).get("payload")
        payload = payload if isinstance(payload, dict) else {}
        facts = extract_reply(payload)
        contact_ = contact or {}
        campaign_id = facts.campaign_id or _int(contact_.get("smartlead_campaign_id"))
        lead_id = facts.smartlead_lead_id or _int(contact_.get("smartlead_lead_id"))
        message_id, stats_id = payload_ids(payload)
        if campaign_id and lead_id and not (message_id and stats_id):
            try:
                inbound = self._latest_inbound(campaign_id, lead_id)
            except SmartleadError as exc:
                log.warning(
                    "reply classification %s: message history unavailable, will retry: %s", rc_id, exc
                )
                return "retry", None
            if inbound:
                found_message = inbound.get("message_id") or inbound.get("id")
                found_stats = inbound.get("stats_id") or inbound.get("email_stats_id")
                message_id = message_id or (str(found_message) if found_message else None)
                stats_id = stats_id or (str(found_stats) if found_stats else None)
        if not campaign_id or not (message_id and stats_id):
            log.error(
                "reply classification %s: no Smartlead campaign/message/stats id; "
                "not forwarded (the rep task in the portal still stands)",
                rc_id,
            )
            self._mark(rc_id)
            return "unroutable", None

        subject = self.subject(c, row, lead, draft)
        body = self.body(c, row, contact, lead, draft)
        if self.dry_run:
            log.info("dry run: would forward reply classification %s to %d inbox(es)", rc_id, len(recipients))
            return "would_send", subject
        # claim the row before sending, so an overlapping run cannot forward it a second time
        if not self._mark(rc_id):
            log.info("reply classification %s: already claimed by another run", rc_id)
            return "skipped", None
        try:
            self.smartlead.forward_email(
                int(campaign_id),
                message_id=message_id,
                stats_id=stats_id,
                to_emails=recipients,
                subject=subject,
                body_html=body,
            )
        except SmartleadError as exc:
            if _retryable(exc):
                log.warning("reply classification %s: Smartlead unavailable, will retry: %s", rc_id, exc)
                self._unmark(rc_id)
                return "retry", None
            log.error("reply classification %s: Smartlead refused the forward: %s", rc_id, exc)
            return "failed", None
        except Exception as exc:  # noqa: BLE001 - unknown whether it went out: keep the claim
            log.error(
                "reply classification %s: forward failed (%s); left marked notified, the rep task "
                "in the portal still stands",
                rc_id,
                type(exc).__name__,
            )
            return "failed", None
        log.info("reply classification %s forwarded to %d inbox(es)", rc_id, len(recipients))
        return "sent", subject

    # ------------------------------------------------------------------ lookups
    def _draft(self, rc_id) -> dict | None:
        return portal_io.first(
            self.portal.select(
                "email_drafts",
                {"reply_classification_id": f"eq.{rc_id}"},
                order="created_at.desc",
                limit=1,
            )
        )

    def _event(self, event_id) -> dict | None:
        if not event_id:
            return None
        return portal_io.first(self.portal.select("webhook_events", {"id": f"eq.{event_id}"}, limit=1))

    def _latest_inbound(self, campaign_id: int, lead_id: int) -> dict | None:
        if self.smartlead is None:
            return None
        try:
            return latest_inbound(self.smartlead.message_history(int(campaign_id), int(lead_id)))
        except SmartleadError as exc:
            if _retryable(exc):
                raise
            log.warning("message history for lead %s unavailable: %s", lead_id, exc)
            return None

    def _mark(self, rc_id) -> bool:
        """Set notified_at if still null. False when another run got there first."""
        if self.dry_run:
            return True
        return bool(
            self.portal.patch(
                "reply_classifications",
                {"id": f"eq.{rc_id}", "notified_at": "is.null"},
                {"notified_at": self.now().isoformat()},
            )
        )

    def _unmark(self, rc_id) -> None:
        """Release a claim after a retryable failure. If that fails too, the row stays marked:
        a lost notification beats a duplicate one, and the rep task in the portal still stands."""
        try:
            self.portal.patch("reply_classifications", {"id": f"eq.{rc_id}"}, {"notified_at": None})
        except Exception as exc:  # noqa: BLE001
            log.error(
                "reply classification %s: could not clear notified_at after a failed forward (%s); "
                "it will not be retried",
                rc_id,
                type(exc).__name__,
            )

    # ------------------------------------------------------------------ the email
    @staticmethod
    def subject(c, row: dict, lead: dict | None, draft: dict | None = None) -> str:
        company = (
            _one_line((lead or {}).get("company_name"))
            or _one_line(row.get("lead_domain"))
            or "unknown company"
        )
        subject = f"Lead replied ({disposition_words(c)}): {company}"
        suffix = ""
        if (draft or {}).get("auto_approved"):
            if _draft_sent(draft):
                suffix = AUTO_REPLIED_SUFFIX
            elif draft.get("status") == "send_failed":
                suffix = AUTO_REPLY_FAILED_SUFFIX
        return subject[: SUBJECT_MAX - len(suffix)] + suffix

    def body(self, c, row: dict, contact: dict | None, lead: dict | None, draft: dict | None) -> str:
        lead, contact = lead or {}, contact or {}
        parts: list[str] = []

        def line(label: str, value: Any) -> None:
            if value not in (None, "", []):
                parts.append(f"<b>{html.escape(label)}:</b> {_esc(value)}<br>")

        parts.append("<p>")
        line("Company", lead.get("company_name"))
        line("Domain", lead.get("domain") or row.get("lead_domain"))
        line("Segment", lead.get("segment"))
        line("Score", lead.get("score"))
        line("Platform", lead.get("competitor_platform"))
        parts.append("</p><p>")
        name = " ".join(p for p in (contact.get("first_name"), contact.get("last_name")) if p)
        line("Contact", name or contact.get("full_name") or contact.get("name"))
        line("Title", contact.get("title"))
        line("Email", contact.get("email"))
        parts.append("</p><p>")
        line("Reply", disposition_words(c))
        if c.contains_phi:
            parts.append(f"{PHI_NOTICE}<br>")
        else:
            line("Summary", c.summary)
        line("Confidence", c.confidence)
        line("Requested times", ", ".join(c.requested_times) if c.requested_times else None)
        if c.objection != Objection.none:
            line("Objection", c.objection.value.replace("_", " "))
        if c.referral and (c.referral.name or c.referral.email):
            referral = " ".join(
                p for p in (c.referral.name, c.referral.email and f"<{c.referral.email}>") if p
            )
            line("Referral", referral)
        parts.append("</p>")

        parts.append("<p><b>What happened</b><br>")
        status = (draft or {}).get("status")
        answered = bool(draft) and (
            draft.get("auto_approved")
            or status in ("sent", "approved", "send_failed")
            or draft.get("sent_at")
        )
        if answered:
            how = "automatically" if draft.get("auto_approved") else "after approval in the Sales Portal"
            if status == "send_failed":
                parts.append(
                    f"Needs you. The reply approved {how} did not go out "
                    f"({_esc(self._send_status(draft))}). Answer from the Smartlead master inbox as the "
                    "persona.</p>"
                )
            else:
                parts.append(
                    f"The persona mailbox that holds the thread answered with the reply below ({how}). "
                    f"Status: {_esc(self._send_status(draft))}.</p>"
                )
            parts.append(f"<blockquote>{_esc(draft.get('body'))}</blockquote>")
        elif draft:
            parts.append(
                "Needs you. Suggested reply below; approve it in the Sales Portal (it goes out from "
                "the persona mailbox that holds the thread) or answer from the Smartlead master inbox "
                "as that persona. Do not reply to this email: it would reach the persona mailbox, "
                "not the lead.</p>"
            )
            parts.append(f"<blockquote>{_esc(draft.get('body'))}</blockquote>")
        else:
            parts.append(
                "Needs you: no draft was written for this kind of reply. Answer from the Smartlead "
                "master inbox as the persona.</p>"
            )
        if c.disposition == Disposition.unclear:
            parts.append("<p>The classifier could not read this reply; check it yourself.</p>")

        portal_url = html.escape(settings.portal_url or "", quote=True)
        inbox_url = html.escape(MASTER_INBOX_URL, quote=True)
        links = []
        if portal_url:
            links.append(f'<a href="{portal_url}">Sales Portal</a>')
        links.append(f'<a href="{inbox_url}">Smartlead master inbox</a>')
        parts.append(f"<p>{' | '.join(links)}</p>")
        parts.append("<p>The lead's message is below.</p>")
        return "\n".join(parts)

    @staticmethod
    def _send_status(draft: dict) -> str:
        status = draft.get("status")
        if status == "sent" or draft.get("sent_at"):
            return f"sent at {draft.get('sent_at') or 'unknown time'}"
        if status == "send_failed":
            reason = draft.get("send_error")
            if not reason:
                notes = [n for n in str(draft.get("notes") or "").splitlines() if "send failed" in n]
                reason = notes[-1] if notes else "unknown reason"
            return f"send failed: {reason}"
        if status == "approved":
            return "queued for the next hourly send"
        return str(status or "unknown")


def notify_replies(portal, smartlead=None, *, limit: int = 100, dry_run: bool = False) -> dict:
    """Entry point for `leadgen outreach notify`. Returns counts per outcome."""
    if smartlead is None:
        if not settings.smartlead_api_key:
            log.warning("SMARTLEAD_API_KEY not set; reply notifications skipped")
            return {"skipped_no_key": 1}
        from .smartlead import SmartleadClient

        smartlead = SmartleadClient()
    return ReplyNotifier(portal, smartlead, dry_run=dry_run).run(limit)
