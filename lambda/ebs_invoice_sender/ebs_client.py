## EBS REST API client: POST/GET, TLS, timeouts, retries and response handling. Knows nothing about BDA.
import json
import os
import ssl
import time

import urllib3
from urllib3.exceptions import ConnectTimeoutError, HTTPError, NewConnectionError, SSLError

CONNECT_TIMEOUT = 5
READ_TIMEOUT = 30
MAX_ATTEMPTS = 3
BACKOFF_SECONDS = (1, 2)
DEFAULT_CERT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "certs", "ebs_server.pem")


def flag(name):
    return os.environ.get(name, "false").strip().lower() == "true"


def build_pool(cert_file=DEFAULT_CERT):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    options = {}
    if flag("EBS_TLS_DISABLE_VERIFY_POC_ONLY"):
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        options = {"cert_reqs": "CERT_NONE", "assert_hostname": False}
    else:
        # trust only the EBS server certificate, not the public CAs
        context.load_verify_locations(cafile=cert_file)
        if flag("EBS_TLS_SKIP_NAME_CHECK_POC_ONLY"):
            context.check_hostname = False
            options = {"assert_hostname": False}
    return urllib3.PoolManager(
        ssl_context=context, retries=False,
        timeout=urllib3.Timeout(connect=CONNECT_TIMEOUT, read=READ_TIMEOUT), **options)


def parse_body(response):
    try:
        body = json.loads(response.data)
        return body if isinstance(body, dict) else {}
    except ValueError:
        return {}


def request(pool, method, url, body=None):
    """Retries network errors, timeouts and 5xx with the same body.
    Returns (http_status, json_body, info). http_status is None if the last attempt got no response."""
    info = {"attempts": 0, "maybe_received": False, "error": None, "error_id": None}
    headers = {"Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    status, data = None, {}
    for attempt in range(1, MAX_ATTEMPTS + 1):
        info["attempts"] = attempt
        status, data, info["error"] = None, {}, None
        try:
            response = pool.request(method, url, body=body, headers=headers, redirect=False)
            status, data = response.status, parse_body(response)
            info["error_id"] = data.get("error_id") or info["error_id"]
            if status < 500:
                return status, data, info
            info["maybe_received"] = True
        except SSLError as e:
            info["error"] = type(e).__name__
            return None, {}, info  # identity or TLS problem: a retry cannot fix it
        except (NewConnectionError, ConnectTimeoutError) as e:
            info["error"] = type(e).__name__  # never connected, so nothing was sent
        except HTTPError as e:
            info["error"] = type(e).__name__  # EBS may have received it
            info["maybe_received"] = True
        if attempt < MAX_ATTEMPTS:
            time.sleep(BACKOFF_SECONDS[attempt - 1])
    return status, data, info


def build_result(outcome, status, data, info):
    return {
        "outcome": outcome,
        "http_status": status,
        "kon_invoice_id": data.get("kon_invoice_id"),
        "error_id": data.get("error_id") or info["error_id"],
        "attempts": info["attempts"],
        "error": info["error"],
        "ebs_response": data,
    }


def post_invoice(base_url, invoice, pool):
    body = json.dumps(invoice).encode("utf-8")
    status, data, info = request(pool, "POST", f"{base_url}/invoices", body)
    if status is None:
        if info["maybe_received"]:
            outcome = "UNKNOWN"
        else:
            outcome = "TLS_ERROR" if info["error"] == "SSLError" else "UNREACHABLE"
    elif status == 201:
        outcome = "SUCCESS" if data.get("kon_invoice_id") is not None else "UNEXPECTED_RESPONSE"
    elif status == 400:
        outcome = "VALIDATION_ERROR"
    elif status == 409:
        outcome = "ALREADY_RECEIVED" if info["maybe_received"] else "DUPLICATE"
    elif status >= 500:
        outcome = "EBS_ERROR"
    else:
        outcome = "UNEXPECTED_RESPONSE"
    result = build_result(outcome, status, data, info)
    if outcome == "VALIDATION_ERROR":
        result["external_ref_used_up"] = data.get("kon_invoice_id") is not None
    return result


def get_invoice(base_url, kon_invoice_id, pool):
    status, data, info = request(pool, "GET", f"{base_url}/invoices/{kon_invoice_id}")
    if status is None:
        if info["error"] == "SSLError":
            outcome = "TLS_ERROR"
        else:
            outcome = "NO_RESPONSE" if info["maybe_received"] else "UNREACHABLE"
    elif status == 200:
        outcome = "FOUND"
    elif status == 404:
        outcome = "NOT_FOUND"
    elif status >= 500:
        outcome = "EBS_ERROR"
    else:
        outcome = "UNEXPECTED_RESPONSE"
    return build_result(outcome, status, data, info)
