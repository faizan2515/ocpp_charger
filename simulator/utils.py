from datetime import datetime, timezone


def utc_now():
    """The current time as OCPP sends it."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def seconds_since(moment):
    return (datetime.now(timezone.utc) - moment).total_seconds()


def seconds_until(moment):
    """Zero for a moment in the past."""
    return max(-seconds_since(moment), 0)
