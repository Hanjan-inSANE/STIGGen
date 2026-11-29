"""ADM-07: Lossless call activity projection; no model-generated descriptions or outcome inference."""
import copy


def protect_credentials(value, secrets):
    """ADM-01/07: Replace configured credentials only; label every replacement explicitly."""
    if isinstance(value, str):
        for secret in sorted((s for s in secrets if s), key=len, reverse=True):
            value = value.replace(secret, "[REDACTED CREDENTIAL]")
        return value
    if isinstance(value, dict):
        return {protect_credentials(k, secrets): protect_credentials(v, secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [protect_credentials(v, secrets) for v in value]
    return value


def protect_activity(event, secrets):
    """ADM-01/07: Redact untrusted payloads, preserving trusted routing/correlation metadata."""
    protected = copy.deepcopy(event)
    for field in ("arguments", "raw_arguments", "arguments_error", "result", "error"):
        if field in protected:
            protected[field] = protect_credentials(protected[field], secrets)
    return protected


def merge_activity(rows, event):
    """ADM-07: Join start/end by unique invocation ID, retaining exact arguments and response."""
    previous = rows.get(event["id"], {})
    rows[event["id"]] = {**previous, **copy.deepcopy(event),
                         "started_at": previous.get("started_at", event["ts"])}


def activity_view(rows, active, generation, running):
    """ADM-07: Only this process's active invocations are live; missing completion is never success."""
    items = []
    for row in rows.values():
        item = dict(row)
        item["live"] = running and active.get(row["id"]) == generation and row["phase"] == "started"
        items.append(item)
    return sorted(items, key=lambda row: row["started_at"], reverse=True)
