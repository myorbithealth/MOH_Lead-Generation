"""Reply-side commands: classify, route, report, learn."""

from __future__ import annotations

import json

import typer
from rich.console import Console
from rich.table import Table

from .cli import outreach_app

console = Console()


def _portal():
    from .portal_io import PortalClient

    try:
        return PortalClient()
    except RuntimeError as exc:
        raise typer.BadParameter(str(exc)) from exc


@outreach_app.command("classify")
def classify_cmd(
    limit: int = typer.Option(200, help="Most webhook events to process this run"),
    text: str | None = typer.Option(
        None, "--text", help="Classify this reply text only (dry run, prints JSON)"
    ),
    subject: str | None = typer.Option(None, help="With --text: the subject of our last email"),
    body: str | None = typer.Option(None, help="With --text: the body of our last email"),
    redo_unclear: bool = typer.Option(
        False, "--redo-unclear", help="Classify again every reply whose stored disposition is 'unclear'"
    ),
    event: list[str] = typer.Option(
        None, "--event", help="Classify this webhook event id again (repeatable)"
    ),
):
    """Classify unprocessed Smartlead replies in the portal (or one --text reply as a dry run).

    Reply bodies reach the portal redacted; the classifier reads the words from Smartlead's
    message history, so a reply classified 'unclear' before that lookup existed is redone with
    --redo-unclear (or --event <id>).
    """
    from ..config import settings

    if not settings.anthropic_key:
        raise typer.BadParameter("ANTHROPIC_API_KEY is required to classify replies")
    if text is not None:
        from .classify import classify_reply_with_model

        result, model = classify_reply_with_model(text, subject, body, {})
        console.print_json(json.dumps({"model": model, **result.model_dump(mode="json")}))
        return
    from .process_replies import ReplyProcessor, process_replies

    if redo_unclear or event:
        stats = ReplyProcessor(_portal()).redo(list(event) if event else None, limit=limit)
        console.print(f"outreach classify (redo): {stats}")
        return
    stats = process_replies(_portal(), limit)
    console.print(stats)


@outreach_app.command("route")
def route_cmd(
    domain: str = typer.Option(..., help="Lead domain"),
    disposition: str = typer.Option(..., help="A Disposition value, e.g. interested"),
    contact_id: str | None = typer.Option(None, help="Portal contact id for the booking link"),
    offline: bool = typer.Option(False, help="Use the built-in rules without calling the portal"),
):
    """Print which rep a reply would go to, and why."""
    from .models import Disposition
    from .routing import route

    try:
        Disposition(disposition.lower())
    except ValueError as exc:
        raise typer.BadParameter(f"unknown disposition {disposition!r}") from exc
    portal = None if offline else _portal()
    console.print_json(route(domain, disposition.lower(), portal, contact_id=contact_id).model_dump_json())


@outreach_app.command("report")
def report_cmd(
    days: int = typer.Option(30, help="Window in days (0 = all time, from the outreach_funnel view)"),
):
    """Funnel per segment / variant / step with positive rate and P(best)."""
    from .metrics import funnel, report_rows

    portal = _portal()
    names = {v["id"]: v["name"] for v in portal.select_all("variants", columns="id,name")}
    table = Table(title=f"Outreach funnel ({'all time' if not days else f'last {days} days'})")
    for col in (
        "segment",
        "variant",
        "step",
        "sends",
        "replies",
        "positive",
        "meetings",
        "held",
        "pos rate",
        "P(best)",
    ):
        table.add_column(col, justify="left" if col in ("segment", "variant") else "right")
    for r in report_rows(funnel(portal, days or None), names):
        table.add_row(
            str(r.get("segment") or "-"),
            str(r["variant"]),
            str(r.get("sequence_step") or "-"),
            str(r.get("sends") or 0),
            str(r.get("replies") or 0),
            str(r.get("positive_replies") or 0),
            str(r.get("meetings") or 0),
            str(r.get("held") or 0),
            f"{r['positive_rate']:.1%}",
            "-" if r["p_best"] is None else f"{r['p_best']:.2f}",
        )
    console.print(table)


@outreach_app.command("learn")
def learn_cmd(
    propose: int = typer.Option(3, help="New step-1 variants to propose per segment (0 = none)"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show decisions and proposals; write nothing"),
    activate: bool = typer.Option(False, "--activate", help="Insert proposals as active instead of proposed"),
):
    """Weekly loop: retire/promote variants and ask Claude for new step-1 variants."""
    from .metrics import learn

    report = learn(_portal(), propose=propose, dry_run=dry_run, activate=activate)
    for vid, action, reason in report["decisions"]:
        if action != "keep":
            console.print(f"[bold]{action}[/bold] {vid}: {reason}")
    for row in report["proposed"]:
        console.print(f"[green]proposed[/green] {row['segment']}/{row['name']}: {row['hypothesis']}")
    for note in report["rejected"]:
        console.print(f"[yellow]rejected[/yellow] {note}")
    suffix = " (dry run, nothing written)" if dry_run else f"; {report['applied']} status change(s) applied"
    console.print(f"{len(report['proposed'])} proposal(s){suffix}")


@outreach_app.command("send-approved")
def send_approved_cmd(
    limit: int = typer.Option(100, help="Most approved drafts to send this run"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would be sent; send and write nothing"),
):
    """Send reply drafts approved in the portal through Smartlead, in the lead's existing thread."""
    from .send_replies import send_approved
    from .smartlead import SmartleadClient

    portal = _portal()
    try:
        smartlead = SmartleadClient()
    except RuntimeError as exc:
        raise typer.BadParameter(str(exc)) from exc
    stats = send_approved(portal, smartlead, limit=limit, dry_run=dry_run)
    console.print(stats)
    if dry_run:
        console.print("(dry run, nothing sent or written)")


@outreach_app.command("notify")
def notify_cmd(
    limit: int = typer.Option(100, help="Most reply classifications to notify about this run"),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show what would be forwarded; send and write nothing"
    ),
):
    """Forward replies that need a human to the notify_to inboxes (Smartlead forward-email).

    Exits 1 when a reply could not be forwarded (unroutable, or refused by Smartlead), so the
    Actions step goes red and GitHub's failure email reaches someone.
    """
    from .notify import notify_replies

    stats = notify_replies(_portal(), limit=limit, dry_run=dry_run)
    console.print(stats)
    if dry_run:
        console.print("(dry run, nothing sent or written)")
    if stats.get("unroutable") or stats.get("failed"):
        console.print("some replies were not forwarded; answer them from the Smartlead master inbox")
        raise typer.Exit(1)
