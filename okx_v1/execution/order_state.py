"""Allowed order lifecycle transitions used by the execution layer."""

ORDER_STATES = {
    "created": {"submitted", "rejected"},
    "submitted": {"partially_filled", "filled", "canceled", "rejected", "unknown"},
    "partially_filled": {"partially_filled", "filled", "canceled", "unknown"},
    "unknown": {"submitted", "partially_filled", "filled", "canceled", "rejected"},
    "filled": set(),
    "canceled": set(),
    "rejected": set(),
}


def transition(current, event):
    """Return the next state, rejecting impossible lifecycle changes."""
    if current not in ORDER_STATES:
        raise ValueError(f"Unknown order state: {current}")
    if event not in ORDER_STATES[current]:
        raise ValueError(f"Invalid order transition: {current} -> {event}")
    return event
