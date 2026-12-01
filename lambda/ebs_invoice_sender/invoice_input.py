## Gets the canonical invoice JSON. Today it is the event payload itself.
## The future BDA mapper produces the same JSON, so nothing after this module changes.
import re


def parse_event(event):
    """Returns ("get", kon_invoice_id) or ("send", invoice)."""
    if isinstance(event, dict) and event.get("action") == "get_invoice":
        kon_invoice_id = str(event.get("kon_invoice_id", ""))
        if not re.fullmatch(r"[0-9]+", kon_invoice_id):
            raise ValueError("kon_invoice_id must be a whole number")
        return "get", kon_invoice_id
    return "send", event
