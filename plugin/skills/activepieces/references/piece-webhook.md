# `@activepieces/piece-webhook`

Snapshot: the platform-installed piece-webhook v0.1.36 (newer catalog versions do not apply). Source: `./activepieces/packages/pieces/core/webhook/src/lib/triggers/catch-hook.ts`.

**Not the candidate flow's trigger.** Candidate flows use the Hegl piece's `marcus_triggered` trigger (HMAC-validated). This piece is the root of trigger flows for external callers. For a caller that can POST, do not build it by hand: `create_trigger_flow(webhook: true)` installs the `catch_webhook` root (`authType: "none"`) and returns `webhookUrl` (`https://<dashboard host>/webhooks/triggers/<token>`). Give the user that URL, never an `activepieces.hegl.ai` one. Keep the root; add steps after it (typically `trigger_flow`).

## Identity

- **pieceName:** `@activepieces/piece-webhook`
- **pieceVersion:** `0.1.36`
- **Connection required:** no — webhook has no AP-level auth (per-flow auth is configured inline as a prop, see below).
- **Surface:** triggers only, no actions.

## Triggers

| triggerName | Props | Notes |
|---|---|---|
| `catch_webhook` | `authType`, `authFields` | Generic webhook trigger. Root of webhook and inbound-email trigger flows. Not the candidate flow's trigger. |

### `catch_webhook` — minimal (no auth)

```json
{
  "type": "PIECE_TRIGGER",
  "name": "trigger",
  "displayName": "Webhook",
  "valid": true,
  "settings": {
    "pieceName": "@activepieces/piece-webhook",
    "pieceVersion": "0.1.36",
    "triggerName": "catch_webhook",
    "input": {
      "authType": "none"
    },
    "propertySettings": {
      "authType": { "type": "MANUAL" }
    }
  }
}
```

`authType: "none"` is the right choice for the platform webhook URL, the inbound-email path and other genuinely external sources where the caller cannot share a secret with Hegl. For candidate flows, use the Hegl piece's `marcus_triggered` trigger instead — `authType: "none"` on a candidate flow would leave anyone with the AP flow id able to fire it, which the HMAC trigger exists to prevent.

### `catch_webhook` — with HMAC auth

For webhooks called by an external system that signs requests:

```json
{
  "settings": {
    "pieceName": "@activepieces/piece-webhook",
    "pieceVersion": "0.1.36",
    "triggerName": "catch_webhook",
    "input": {
      "authType": "hmac",
      "authFields": {
        "hmacHeaderName": "x-signature",
        "hmacSecret": "<shared-secret-string>",
        "hmacAlgorithm": "sha256",
        "hmacEncoding": "hex",
        "hmacSignaturePrefix": "sha256="
      }
    },
    "propertySettings": {
      "authType": { "type": "MANUAL" },
      "authFields": { "type": "MANUAL" }
    }
  }
}
```

`authType` accepts `"none"`, `"basic"`, `"header"`, `"hmac"`. `authFields` is `DynamicProperties` that refreshes when `authType` changes — pass the field set matching the selected auth type.

## Runtime payload

`{{ trigger.output.body }}` is the POST body: parsed for JSON, a string for `text/plain`, absent for an empty body with no `Content-Type`. The raw text is `{{ trigger.output.rawBody }}`. Write `trigger.output.body`: in steps added with `ADD_ACTION`, `{{ trigger.body }}` renders `""`. Headers are available at `{{ trigger.output.headers }}`. Query string params at `{{ trigger.output.queryParams }}`. Hegl's `DispatchFlowTriggerJob` sends a body of the form `{ flow_trigger_id, trigger, inputs }` — `flow_trigger_id` is what step_1's `startFlowRun` mutation needs as `flowTriggerId`.

## URL appendages

AP URLs only; the platform webhook URL answers 404 to these.

- `<webhook_url>/sync` — synchronous mode. The webhook caller blocks until the flow returns a response (must include a "Return Response" action). Useful for request/response style integrations.
- `<webhook_url>/test` — fires the webhook in test mode (generates sample data without triggering the published flow).

## Platform webhook URL

Answers: unknown token 404; flow not published 409 (a published version must support the trigger flow); AP 400 (unparseable JSON/XML), 413 (over 25 MB) and 415 (non-empty body without `Content-Type`, or a type AP cannot parse) pass through; any other failure 502. The caller is anonymous and the body is untrusted: take the record id from it and re-read the record through the agent's connection before acting. Users can rotate the link in the dashboard ("Generate a new link"); the old URL then 404s.

## Source

`./activepieces/packages/pieces/core/webhook/src/lib/triggers/catch-hook.ts`.
