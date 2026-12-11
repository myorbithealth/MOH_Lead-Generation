"""Hands-off mode: replies that need a human are forwarded to the team inboxes through Smartlead."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from test_outreach_replies_fakes import FakePortal, FakeSmartlead

from moh_leadgen.config import settings
from moh_leadgen.outreach.notify import ReplyNotifier, notify_replies
from moh_leadgen.outreach.smartlead import SmartleadClient, SmartleadError

NOW = datetime(2026, 12, 11, 15, 0, tzinfo=UTC)
NOTIFY_TO = ["shubh@myorbithealth.com", "partner@myorbithealth.com"]
DRAFT_TEXT = "Thanks Dana. Here is a link to pick a time that suits you: https://cal.example/grant"


def _rc(**overrides) -> dict:
    base = {
        "id": "rc1",
        "webhook_event_id": "ev1",
        "contact_id": "c1",
        "lead_domain": "brandrx.com",
        "disposition": "interested",
        "confidence": "high",
        "summary": "Wants pricing and a call next week.",
        "objection": "none",
        "requested_times": [],
        "referral": None,
        "draft_reply": None,
        "contains_phi": False,
        "notified_at": None,
        "created_at": "2026-12-11T14:00:00+00:00",
    }
    return {**base, **overrides}


def _payload(**overrides) -> dict:
    base = {
        "event_type": "EMAIL_REPLY",
        "campaign_id": 77,
        "sl_email_lead_id": 555,
        "stats_id": "st-1",
        "message_id": "<reply-1@brandrx.com>",
        "to_email": "dana@brandrx.com",
        "subject": "Re: launch",
        "reply_message": {"text": "[redacted]"},
    }
    return {**base, **overrides}


def _draft(**overrides) -> dict:
    base = {
        "id": "rd1",
        "reply_classification_id": "rc1",
        "direction": "outbound",
        "status": "sent",
        "auto_approved": True,
        "sent_at": "2026-12-11T14:17:00+00:00",
        "body": DRAFT_TEXT,
        "created_at": "2026-12-11T14:01:00+00:00",
    }
    return {**base, **overrides}


def _portal(*rcs, drafts=(), payload=None, outreach=None, contact=None) -> FakePortal:
    return FakePortal(
        {
            "reply_classifications": list(rcs) or [_rc()],
            "webhook_events": [{"id": "ev1", "payload": payload if payload is not None else _payload()}],
            "email_drafts": list(drafts),
            "contacts": [
                contact
                or {
                    "id": "c1",
                    "first_name": "Dana",
                    "last_name": "Lee",
                    "title": "Founder",
                    "email": "dana@brandrx.com",
                    "smartlead_campaign_id": 77,
                    "smartlead_lead_id": 555,
                }
            ],
            "leads": [
                {
                    "domain": "brandrx.com",
                    "company_name": "BrandRx",
                    "segment": "glp1_competitor",
                    "score": 72,
                    "competitor_platform": "healthie",
                }
            ],
            "app_settings": [
                {"key": "outreach", "value": outreach if outreach is not None else {"notify_to": NOTIFY_TO}}
            ],
        }
    )


def _forwards(sl: FakeSmartlead) -> list[tuple]:
    return [call for call in sl.calls if call[0] == "forward"]


def _run(portal, sl=None, **kwargs) -> dict:
    return ReplyNotifier(portal, sl if sl is not None else FakeSmartlead(), now=NOW, **kwargs).run()


def test_auto_replied_lead_is_forwarded_once_with_the_send_status():
    portal = _portal(drafts=[_draft()])
    sl = FakeSmartlead()
    stats = _run(portal, sl)
    assert stats["sent"] == 1 and stats["pending"] == 1
    [(_, campaign_id, kwargs)] = _forwards(sl)
    assert campaign_id == 77
    assert kwargs["message_id"] == "<reply-1@brandrx.com>" and kwargs["stats_id"] == "st-1"
    assert kwargs["to_emails"] == NOTIFY_TO
    assert kwargs["subject"] == ("Lead replied (interested): BrandRx - auto-replied with the booking link")
    body = kwargs["body_html"]
    assert "Wants pricing and a call next week." in body
    assert "answered with the reply below (automatically)" in body and "Needs you" not in body
    assert "sent at 2026-12-11T14:17:00+00:00" in body
    assert "https://cal.example/grant" in body and "Dana Lee" in body and "Founder" in body
    assert "glp1_competitor" in body and "healthie" in body
    assert body.rstrip().endswith("The lead's message is below.</p>")
    assert portal.tables["reply_classifications"][0]["notified_at"] == NOW.isoformat()

    # A second run finds nothing pending.
    assert _run(portal, sl)["pending"] == 0
    assert len(_forwards(sl)) == 1


def test_forward_email_joins_recipients_for_the_api():
    seen = []

    class Client(SmartleadClient):
        def request(self, method, path, *, params=None, json=None):
            seen.append((method, path, json))
            return {"ok": True}

    Client(api_key="k").forward_email(
        77, message_id="m", stats_id="s", to_emails=NOTIFY_TO, subject="Lead replied", body_html="<p>x</p>"
    )
    Client(api_key="k").forward_email(77, message_id="m", stats_id="s", to_emails="a@x.com")
    assert seen[0] == (
        "POST",
        "/campaigns/77/forward-email",
        {
            "message_id": "m",
            "stats_id": "s",
            "to_emails": "shubh@myorbithealth.com,partner@myorbithealth.com",
            "forward_email_subject": "Lead replied",
            "forward_email_body": "<p>x</p>",
        },
    )
    assert seen[1][2] == {"message_id": "m", "stats_id": "s", "to_emails": "a@x.com"}


def test_rep_approved_draft_is_reported_as_answered_not_needs_you():
    """A draft a rep approved in the portal (not auto) that already went out must not read as pending."""
    portal = _portal(
        _rc(disposition="out_of_office", requested_times=["Tuesday next week"]),
        drafts=[_draft(auto_approved=False, status="sent")],
    )
    sl = FakeSmartlead()
    assert _run(portal, sl)["sent"] == 1
    kwargs = _forwards(sl)[0][2]
    assert kwargs["subject"] == "Lead replied (out of office, proposed times): BrandRx"
    body = kwargs["body_html"]
    assert "after approval in the Sales Portal" in body and "sent at 2026-12-11T14:17:00+00:00" in body
    assert "Needs you" not in body and "https://cal.example/grant" in body


def test_failed_send_asks_for_a_human():
    portal = _portal(
        drafts=[_draft(status="send_failed", sent_at=None, send_error="Smartlead 400: no thread")],
    )
    sl = FakeSmartlead()
    assert _run(portal, sl)["sent"] == 1
    body = _forwards(sl)[0][2]["body_html"]
    assert "Needs you. The reply approved automatically did not go out" in body
    assert "send failed: Smartlead 400: no thread" in body


def test_pending_draft_says_needs_you_with_the_draft_text():
    portal = _portal(
        _rc(disposition="question_objection", objection="price"),
        drafts=[
            _draft(
                status="pending_approval",
                auto_approved=False,
                sent_at=None,
                body="Hi Dana,\nGood question <price>",
            )
        ],
    )
    sl = FakeSmartlead()
    assert _run(portal, sl)["sent"] == 1
    kwargs = _forwards(sl)[0][2]
    assert kwargs["subject"] == "Lead replied (question objection): BrandRx"
    body = kwargs["body_html"]
    assert "Needs you" in body and "Do not reply to this email" in body
    assert "Hi Dana,<br>Good question &lt;price&gt;" in body
    assert "Objection:</b> price" in body
    assert settings.portal_url in body and "app.smartlead.ai/app/master-inbox" in body


def test_no_draft_says_answer_from_the_master_inbox():
    portal = _portal(_rc(disposition="unclear", confidence="low"))
    sl = FakeSmartlead()
    assert _run(portal, sl)["sent"] == 1
    assert "no draft was written" in _forwards(sl)[0][2]["body_html"]


@pytest.mark.parametrize(
    ("disposition", "confidence"),
    [
        ("not_interested", "high"),
        ("unsubscribe", "high"),
        ("bounce", "high"),
        ("auto_reply", "high"),
        ("out_of_office", "high"),
        ("maybe_later", "medium"),
    ],
)
def test_replies_nobody_acts_on_are_silenced(disposition, confidence):
    portal = _portal(_rc(disposition=disposition, confidence=confidence))
    sl = FakeSmartlead()
    stats = _run(portal, sl)
    assert stats["silenced"] == 1 and stats["sent"] == 0
    assert _forwards(sl) == []
    assert portal.tables["reply_classifications"][0]["notified_at"] == NOW.isoformat()


def test_out_of_office_with_proposed_times_is_forwarded():
    portal = _portal(_rc(disposition="out_of_office", requested_times=["Tue 12-15 2pm", "Wed 12-16"]))
    sl = FakeSmartlead()
    assert _run(portal, sl)["sent"] == 1
    kwargs = _forwards(sl)[0][2]
    assert kwargs["subject"] == "Lead replied (out of office, proposed times): BrandRx"
    assert "Tue 12-15 2pm, Wed 12-16" in kwargs["body_html"]


def test_smartlead_4xx_marks_notified_and_counts_failed():
    portal = _portal()
    sl = FakeSmartlead()
    sl.forward_error = SmartleadError("bad request", status=400)
    stats = _run(portal, sl)
    assert stats["failed"] == 1 and stats["sent"] == 0
    assert portal.tables["reply_classifications"][0]["notified_at"] == NOW.isoformat()


@pytest.mark.parametrize("status", [503, 429, None])
def test_smartlead_outage_leaves_the_row_for_the_next_run(status):
    portal = _portal()
    sl = FakeSmartlead()
    sl.forward_error = SmartleadError("unavailable", status=status)
    stats = _run(portal, sl)
    assert stats["retry"] == 1 and stats["failed"] == 0
    assert portal.tables["reply_classifications"][0]["notified_at"] is None


def test_dry_run_sends_and_writes_nothing():
    portal = _portal(_rc(), _rc(id="rc2", webhook_event_id="ev1", disposition="not_interested"))
    sl = FakeSmartlead()
    stats = _run(portal, sl, dry_run=True)
    assert stats["would_send"] == ["Lead replied (interested): BrandRx"]
    assert stats["silenced"] == 1
    assert _forwards(sl) == []
    assert all(r["notified_at"] is None for r in portal.tables["reply_classifications"])


def test_recipients_from_app_settings_else_env(monkeypatch):
    monkeypatch.setattr(settings, "notify_to", "ops@myorbithealth.com, second@myorbithealth.com")
    portal = _portal(outreach={"notify_to": "a@myorbithealth.com,b@myorbithealth.com"})
    assert ReplyNotifier(portal).recipients == ["a@myorbithealth.com", "b@myorbithealth.com"]
    portal = _portal(outreach={})
    assert ReplyNotifier(portal).recipients == ["ops@myorbithealth.com", "second@myorbithealth.com"]
    sl = FakeSmartlead()
    _run(portal, sl)
    assert _forwards(sl)[0][2]["to_emails"] == ["ops@myorbithealth.com", "second@myorbithealth.com"]
    assert ReplyNotifier(portal, to=["x@y.com"]).recipients == ["x@y.com"]

    monkeypatch.setattr(settings, "notify_to", "")
    sl = FakeSmartlead()
    portal = _portal(outreach={})
    assert _run(portal, sl) == {"skipped_no_recipients": 1}
    assert portal.tables["reply_classifications"][0]["notified_at"] is None


def test_message_ids_recovered_from_message_history():
    history = {
        "history": [
            {"type": "SENT", "message_id": "<sent-1>", "stats_id": "st-0", "time": "2026-12-10T10:00:00Z"},
            {"type": "REPLY", "message_id": "<reply-9>", "stats_id": "st-9", "time": "2026-12-11T13:00:00Z"},
        ]
    }
    portal = _portal(payload=_payload(message_id=None, stats_id=None, reply_message={"text": "[redacted]"}))
    sl = FakeSmartlead(history=history)
    assert _run(portal, sl)["sent"] == 1
    assert ("history", 77, 555) in sl.calls
    kwargs = _forwards(sl)[0][2]
    assert (kwargs["message_id"], kwargs["stats_id"]) == ("<reply-9>", "st-9")


def test_no_campaign_id_anywhere_is_unroutable():
    contact = {"id": "c1", "first_name": "Dana", "email": "dana@brandrx.com"}
    portal = _portal(payload=_payload(campaign_id=None), contact=contact)
    sl = FakeSmartlead()
    stats = _run(portal, sl)
    assert stats["unroutable"] == 1 and stats["sent"] == 0
    assert _forwards(sl) == []
    assert portal.tables["reply_classifications"][0]["notified_at"] == NOW.isoformat()


def test_notify_replies_without_a_key_is_skipped(monkeypatch):
    monkeypatch.setattr(settings, "smartlead_api_key", "")
    assert notify_replies(_portal()) == {"skipped_no_key": 1}
