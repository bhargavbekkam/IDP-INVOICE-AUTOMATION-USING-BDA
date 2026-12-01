## Run from the project folder: python -m unittest tests/unit/test_ebs_invoice_sender.py
## The EBS API is mocked. Nothing is sent over the network.
import contextlib
import copy
import io
import json
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "lambda", "ebs_invoice_sender"))

import ebs_client
import index
from urllib3.exceptions import ConnectTimeoutError, ProtocolError, ReadTimeoutError, SSLError
from validation import validate_invoice

with open(os.path.join(ROOT, "tests", "fixtures", "ebs_invoice_aws_poc_0001.json")) as f:
    FIXTURE = json.load(f)

READ_TIMEOUT = ReadTimeoutError(None, "/", "read timed out")
CONNECT_TIMEOUT = ConnectTimeoutError(None, "connect timed out")
CREATED = (201, {"status": "STAGED", "kon_invoice_id": 7, "lines_received": 2})
DUPLICATE = (409, {"error": "DUPLICATE"})
ERROR_500 = (500, {"error": "INTERNAL_ERROR", "error_id": 99})


class FakePool:
    def __init__(self, *replies):
        self.replies, self.calls = list(replies), []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs.get("body")))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        body = reply[1] if isinstance(reply[1], bytes) else json.dumps(reply[1]).encode()
        return mock.Mock(status=reply[0], data=body)


def invoke(event, *replies):
    pool, out = FakePool(*replies), io.StringIO()
    with mock.patch.object(ebs_client, "build_pool", return_value=pool), \
            mock.patch.object(ebs_client.time, "sleep"), \
            mock.patch.dict(os.environ, {"EBS_BASE_URL": "https://ebs.test/v1"}), \
            contextlib.redirect_stdout(out):
        result = index.lambda_handler(event, None)
    return result, pool, out.getvalue()


class SendTests(unittest.TestCase):
    def check(self, outcome, attempts, *replies):
        result, pool, log = invoke(FIXTURE, *replies)
        self.assertEqual(result["outcome"], outcome)
        self.assertEqual(len(pool.calls), attempts)
        self.assertEqual(len({body for _, _, body in pool.calls}), 1)  # same ref and body every time
        self.assertEqual(json.loads(log)["kon_external_ref"], "AWS-POC-0001")
        return result, pool, log

    def test_201(self):
        result, pool, log = self.check("SUCCESS", 1, CREATED)
        self.assertEqual(result["kon_invoice_id"], 7)
        self.assertEqual(pool.calls[0][:2], ("POST", "https://ebs.test/v1/invoices"))
        self.assertEqual(json.loads(pool.calls[0][2]), FIXTURE)
        self.assertNotIn("OFFICESUPPLIES", log)

    def test_201_without_id(self):
        self.check("UNEXPECTED_RESPONSE", 1, (201, b"<html>"))

    def test_400(self):
        self.assertFalse(self.check("VALIDATION_ERROR", 1, (400, {}))[0]["external_ref_used_up"])

    def test_400_ref_used_up(self):
        result, _, _ = self.check("VALIDATION_ERROR", 1, (400, {"kon_invoice_id": 8}))
        self.assertTrue(result["external_ref_used_up"])

    def test_409_first_attempt(self):
        self.check("DUPLICATE", 1, DUPLICATE)

    def test_409_after_timeout(self):
        self.check("ALREADY_RECEIVED", 2, READ_TIMEOUT, DUPLICATE)

    def test_409_after_dropped_response(self):
        self.check("ALREADY_RECEIVED", 2, ProtocolError("dropped"), DUPLICATE)

    def test_409_after_500_keeps_error_id(self):
        result, _, _ = self.check("ALREADY_RECEIVED", 2, ERROR_500, DUPLICATE)
        self.assertEqual(result["error_id"], 99)

    def test_409_after_connect_failure_is_a_real_duplicate(self):
        self.check("DUPLICATE", 2, CONNECT_TIMEOUT, DUPLICATE)

    def test_500(self):
        self.assertEqual(self.check("EBS_ERROR", 3, *[ERROR_500] * 3)[0]["error_id"], 99)

    def test_500_then_201(self):
        self.check("SUCCESS", 2, ERROR_500, CREATED)

    def test_timeout(self):
        self.check("UNKNOWN", 3, *[READ_TIMEOUT] * 3)

    def test_unreachable(self):
        self.check("UNREACHABLE", 3, *[CONNECT_TIMEOUT] * 3)

    def test_tls_error_is_not_retried(self):
        self.check("TLS_ERROR", 1, SSLError("bad certificate"))

    def test_other_statuses_are_not_retried(self):
        for status in (302, 401, 404):
            self.check("UNEXPECTED_RESPONSE", 1, (status, b""))


class GetTests(unittest.TestCase):
    def test_found_and_not_found(self):
        for status, outcome in ((200, "FOUND"), (404, "NOT_FOUND")):
            result, pool, _ = invoke({"action": "get_invoice", "kon_invoice_id": 7}, (status, {}))
            self.assertEqual(result["outcome"], outcome)
            self.assertEqual(pool.calls, [("GET", "https://ebs.test/v1/invoices/7", None)])

    def test_bad_id_is_not_sent(self):
        for bad in ("7/../x", "", None):
            result, pool, _ = invoke({"action": "get_invoice", "kon_invoice_id": bad})
            self.assertEqual((result["outcome"], pool.calls), ("INVALID_INPUT", []))


class ValidationTests(unittest.TestCase):
    def test_fixture_is_valid(self):
        self.assertEqual(validate_invoice(FIXTURE), [])

    def test_decimal_sum(self):
        invoice = copy.deepcopy(FIXTURE)
        invoice["invoice_amount"] = 0.3
        invoice["lines"][0]["amount"], invoice["lines"][1]["amount"] = 0.1, 0.2
        self.assertEqual(validate_invoice(invoice), [])

    def test_invalid_is_never_sent(self):
        changes = [{"invoice_num": ""}, {"kon_external_ref": None}, {"vendor_num": " "},
                   {"vendor_site_code": None}, {"invoice_amount": "1296"}, {"invoice_amount": True},
                   {"invoice_amount": float("nan")}, {"invoice_amount": 1}, {"lines": []},
                   {"lines": [1]}, {"lines": [{}]}, {"gl_date": "11/23/2026"}, {"gl_date": "2026-02-30"},
                   {"Invoice_Num": "x"}, {"options": []}, {"options": {"load_interface": "false"}}]
        for event in [{**FIXTURE, **change} for change in changes] + [{}, [], None]:
            result, pool, _ = invoke(event)
            self.assertEqual((result["outcome"], pool.calls), ("INVALID_INPUT", []), event)


if __name__ == "__main__":
    unittest.main()
