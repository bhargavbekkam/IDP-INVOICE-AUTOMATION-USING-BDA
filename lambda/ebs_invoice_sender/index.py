## POC: sends one canonical invoice JSON to the Oracle EBS REST API, or reads one back.
## Send: the event is the canonical invoice JSON itself.
## Read: the event is {"action": "get_invoice", "kon_invoice_id": 123}.
import json
import os
import time

import ebs_client
from invoice_input import parse_event
from validation import validate_invoice

LOGGED_FIELDS = ("kon_external_ref", "outcome", "http_status", "kon_invoice_id",
                 "error_id", "attempts", "error", "duration_ms")


def process(event):
    try:
        action, value = parse_event(event)
    except ValueError as e:
        return None, {"outcome": "INVALID_INPUT", "errors": [str(e)]}

    base_url = os.environ["EBS_BASE_URL"].rstrip("/")
    if action == "get":
        return None, ebs_client.get_invoice(base_url, value, ebs_client.build_pool())

    external_ref = value.get("kon_external_ref") if isinstance(value, dict) else None
    errors = validate_invoice(value)
    if errors:
        return external_ref, {"outcome": "INVALID_INPUT", "errors": errors}
    return external_ref, ebs_client.post_invoice(base_url, value, ebs_client.build_pool())


def lambda_handler(event, context):
    start = time.monotonic()
    external_ref, result = process(event)
    result = {"kon_external_ref": external_ref, **result,
              "duration_ms": int((time.monotonic() - start) * 1000)}
    # never log the invoice or the full EBS response
    print(json.dumps({k: result.get(k) for k in LOGGED_FIELDS}))
    return result
