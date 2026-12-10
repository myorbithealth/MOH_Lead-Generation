# Outreach ops requests

Commit a small JSON file here and the `Outreach ops` workflow runs it with the repository
secrets (no Smartlead key needed locally). One request per file, named `<date>-<what>.json`.

```json
{"action": "lead-resume", "campaign_id": 4707751, "lead_id": 5022294773}
{"action": "lead-status", "campaign_id": 4707751, "email": "someone@example.com"}
{"action": "reclassify-event", "event_id": "<portal webhook_events.id>"}
{"action": "reclassify-unclear", "limit": 20}
{"action": "pull-stats"}
```

Files are run once, when the push that adds or changes them lands; re-run one by editing it
(a `"note"` field is fine). The same actions are available as "Run workflow" inputs.
