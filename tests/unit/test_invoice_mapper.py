## Run from the project folder: python -m unittest tests/unit/test_invoice_mapper.py
## AWS and EBS are mocked. Nothing is sent. The invoices are made up.
import contextlib
import copy
import hashlib
import importlib.util
import io
import json
import os
import sys
import unittest
from decimal import Decimal
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class ClientError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


def load(name, *path):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, "lambda", *path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mapper = load("invoice_mapper_mapper", "invoice_mapper", "mapper.py")
sender_validation = load("invoice_mapper_validation", "ebs_invoice_sender", "validation.py")
# other lambdas also have a module called index, so the replacements only exist while loading
with mock.patch.dict(sys.modules, {"mapper": mapper, "boto3": mock.MagicMock(), "botocore": mock.MagicMock(),
                                   "botocore.config": mock.MagicMock(),
                                   "botocore.exceptions": mock.MagicMock(ClientError=ClientError)}):
    index = load("invoice_mapper_index", "invoice_mapper", "index.py")

DEFAULTS = {"vendor_num": "1", "vendor_site_code": "SITE", "org_id": 204, "dist_code_concatenated": "01-000"}
# same shape as a real BDA result, including "" for missing values and the blank tax row
BDA = {
    "invoice_num": "INV-1", "document_type": "INVOICE", "invoice_date": "2026-11-13",
    "invoice_date_printed": "11/13/2026", "invoice_currency_code": "USD", "currency_printed": "$",
    "invoice_description": "Consulting - October", "invoice_amount": 1200, "amount_due": "", "subtotal": "",
    "tax_amount": "", "freight_amount": "", "handling_amount": "", "other_charges": "", "discount_amount": "",
    "prices_include_tax": False, "po_number": "", "payment_terms": "Net 30", "due_date": "2026-12-13",
    "supplier_name": "Acme", "supplier_tax_id": "", "supplier_address": "1 Main St", "bill_to_name": "Buyer Inc",
    "lines": [{"line_description": "Consulting - October", "quantity": 10, "unit_price": 120,
               "unit_of_measure": "", "amount": 1200}],
    "tax_lines": [{"tax_amount": "", "tax_description": "", "tax_rate": ""}],
}


def bda(**changes):
    return {**copy.deepcopy(BDA), **changes}


def line(amount, quantity="", unit_price="", description="Item"):
    return {"line_description": description, "quantity": quantity, "unit_price": unit_price, "amount": amount}


class MapperTest(unittest.TestCase):
    def map(self, invoice, **kwargs):
        result = mapper.map_invoice(invoice, "REF", DEFAULTS, **kwargs)
        # everything the mapper produces must pass the check of the sender, after a JSON round trip
        self.assertEqual(sender_validation.validate_invoice(json.loads(json.dumps(result))), [])
        return result

    def amounts(self, invoice):
        return [(x["line_type_lookup_code"], x["amount"]) for x in self.map(invoice)["lines"]]

    def review(self, part, invoice, **kwargs):
        with self.assertRaises(mapper.ReviewRequired) as caught:
            mapper.map_invoice(invoice, "REF", DEFAULTS, **kwargs)
        self.assertIn(part, str(caught.exception))

    def test_exact_payload(self):
        self.assertEqual(self.map(bda()), {
            "kon_external_ref": "REF", "invoice_num": "INV-1", "invoice_type_lookup_code": "STANDARD",
            "invoice_date": "2026-11-13", "invoice_amount": 1200, "invoice_currency_code": "USD",
            "description": "Consulting - October", "vendor_num": "1", "vendor_site_code": "SITE", "org_id": 204,
            "lines": [{"line_number": 1, "line_type_lookup_code": "ITEM", "amount": 1200,
                       "description": "Consulting - October", "dist_code_concatenated": "01-000",
                       "quantity_invoiced": 10, "unit_price": 120}],
            "options": {"load_interface": False, "submit_import": False}})

    def test_options_cannot_be_turned_on_by_the_document_or_the_defaults(self):
        result = mapper.map_invoice(bda(options={"load_interface": True}), "REF",
                                    {**DEFAULTS, "options": {"load_interface": True}})
        self.assertEqual(result["options"], {"load_interface": False, "submit_import": False})

    def test_unknown_fields_are_never_copied(self):
        self.assertEqual(self.map(bda(vendor_name="X", source="X", group_id="X")), self.map(bda()))

    def test_description_falls_back_to_first_line_and_is_cut_to_240_bytes(self):
        long_text = "é" * 300
        result = self.map(bda(invoice_description="", lines=[line(1200, description=long_text)]))
        self.assertEqual(result["description"], "é" * 120)
        self.assertEqual(result["lines"][0]["description"], "é" * 120)

    def test_tax_freight_handling_other_and_discount_become_lines(self):
        self.assertEqual(
            self.amounts(bda(tax_amount=Decimal("96.50"), freight_amount=20, handling_amount=5, other_charges=Decimal("-0.5"),
                             discount_amount=100, invoice_amount=1221)),
            [("ITEM", 1200), ("MISCELLANEOUS", 96.5), ("FREIGHT", 20), ("MISCELLANEOUS", 5),
             ("MISCELLANEOUS", -0.5), ("MISCELLANEOUS", -100)])

    def test_negative_printed_discount_is_still_a_discount(self):
        self.assertEqual(self.amounts(bda(discount_amount=-200, invoice_amount=1000))[1], ("MISCELLANEOUS", -200))

    def test_cents_are_exact(self):
        lines = [line(Decimal("0.1")), line(Decimal("0.2"))]
        self.assertEqual(len(self.amounts(bda(lines=lines, invoice_amount=Decimal("0.3")))), 2)

    def test_tax_from_tax_lines(self):
        rows = [{"tax_amount": 60}, {"tax_amount": 40}]
        self.assertEqual(self.amounts(bda(tax_lines=rows, invoice_amount=1300))[1], ("MISCELLANEOUS", 100))
        self.review("tax lines", bda(tax_lines=rows, tax_amount=99, invoice_amount=1299))

    def test_included_tax_is_not_added_again(self):
        self.assertEqual(self.amounts(bda(prices_include_tax=True, tax_amount=200)), [("ITEM", 1200)])

    def test_quantity_and_price_are_left_out_if_they_do_not_match_the_amount(self):
        result = self.map(bda(lines=[line(1200, 10, 119)]))["lines"][0]
        self.assertNotIn("quantity_invoiced", result)
        self.assertNotIn("unit_price", result)

    def test_credit_memo_is_always_negative(self):
        positive = bda(document_type="CREDIT_MEMO", tax_amount=100, invoice_amount=1300)
        negative_total = {**positive, "invoice_amount": -1300}
        all_negative = {**negative_total, "tax_amount": -100, "lines": [line(-1200, -10, 120)]}
        for invoice in (positive, negative_total, all_negative):
            result = self.map(invoice)
            self.assertEqual(result["invoice_type_lookup_code"], "CREDIT")
            self.assertEqual(result["invoice_amount"], -1300)
            self.assertEqual([x["amount"] for x in result["lines"]], [-1200, -100])
            self.assertEqual(result["lines"][0]["quantity_invoiced"], -10)

    def test_text_only_row_is_skipped(self):
        self.assertEqual(self.amounts(bda(lines=[line("", description="Phase 1"), line(1200)])), [("ITEM", 1200)])

    def test_currency(self):
        for code, printed in (("USD", "$"), ("USD", "US$"), ("USD", "usd"), ("EUR", "€"), ("AUD", "AUD")):
            self.assertEqual(self.map(bda(invoice_currency_code=code, currency_printed=printed))["invoice_currency_code"], code)
        for code, printed in (("AUD", "$"), ("USD", "A$"), ("USD", ""), ("", "$")):
            self.review("invoice_currency_code", bda(invoice_currency_code=code, currency_printed=printed))

    def test_date(self):
        for iso, printed in (("2026-03-04", "03/04/2026"), ("2026-03-04", "3/4/26"), ("2026-11-13", "13.11.2026"),
                             ("2026-11-13", "November 13, 2026")):
            self.assertEqual(self.map(bda(invoice_date=iso, invoice_date_printed=printed))["invoice_date"], iso)
        for iso, printed in (("2026-04-03", "03/04/2026"), ("", "11/13/2026"), ("2026-02-30", ""), ("11/13/2026", "")):
            self.review("invoice_date", bda(invoice_date=iso, invoice_date_printed=printed))

    def test_held_for_review(self):
        self.review("PO invoices", bda(po_number="PO1"))
        self.review("document_type", bda(document_type="OTHER"))
        self.review("document_type", bda(document_type=""))
        self.review("invoice_num", bda(invoice_num=""))
        self.review("invoice_num", bda(invoice_num="X" * 51))
        self.review("invoice_amount", bda(invoice_amount=""))
        self.review("invoice_amount", bda(invoice_amount=0))
        self.review("negative", bda(invoice_amount=-1200))
        self.review("add up", bda(invoice_amount=1201))
        self.review("not a number", bda(invoice_amount="1,200.00 USD"))
        self.review("not a number", bda(freight_amount="NaN"))
        self.review("lines", bda(lines=[]))
        self.review("more pages", bda(), truncated=True)
        self.review("invoice_num", {"ID": "1", "TOTAL": 5})  # output of the old blueprint

    def test_missing_default_is_an_error(self):
        with self.assertRaises(ValueError):
            mapper.map_invoice(bda(), "REF", {**DEFAULTS, "vendor_num": ""})


class FakeS3:
    def __init__(self, objects):
        self.objects, self.metadata = objects, {}

    def get_object(self, Bucket, Key):
        if (Bucket, Key) not in self.objects:
            raise ClientError("NoSuchKey")
        return {"Body": io.BytesIO(self.objects[Bucket, Key]), "Metadata": self.metadata}

    def put_object(self, Bucket, Key, Body, **_):
        self.objects[Bucket, Key] = Body


class HandlerTest(unittest.TestCase):
    DOC = "invoices/My invoice+1.pdf"
    REF = "BDA-" + hashlib.sha256(b"pdf").hexdigest()

    def setUp(self):
        self.s3 = FakeS3({("in", self.DOC): b"pdf",
                          ("out", f"bda_json/inference_results/{self.DOC}.json"): json.dumps(BDA).encode()})
        self.client = mock.Mock()
        self.send_returns({"outcome": "SUCCESS", "http_status": 201, "kon_invoice_id": 7})

    def send_returns(self, result, **extra):
        body = json.dumps({"kon_external_ref": self.REF, **result}).encode()
        self.client.invoke.side_effect = lambda **_: {"Payload": io.BytesIO(body), **extra}

    def run_handler(self, key=None, send="true"):
        key = key or "bda_json/inference_results/invoices/My+invoice%2B1.pdf.json"
        event = {"Records": [{"s3": {"bucket": {"name": "out"}, "object": {"key": key}}}]}
        env = {"INPUT_BUCKET": "in", "SENDER_FUNCTION_NAME": "sender", "SEND_TO_EBS": send,
               "EBS_DEFAULTS": json.dumps(DEFAULTS)}
        clients = {"s3": self.s3, "lambda": self.client}
        output = io.StringIO()
        with mock.patch.object(index.boto3, "client", lambda name, **_: clients[name]), \
                mock.patch.dict(os.environ, env), contextlib.redirect_stdout(output):
            index.lambda_handler(event, None)
        return output.getvalue()

    def saved(self, kind):
        body = self.s3.objects.get(("out", f"ebs_json/{kind}/{self.DOC}.json"))
        return json.loads(body) if body else None

    def test_maps_sends_and_saves(self):
        log = self.run_handler()
        self.client.invoke.assert_called_once()
        sent = json.loads(self.client.invoke.call_args.kwargs["Payload"])
        self.assertEqual(sent, self.saved("payload"))
        self.assertEqual(sent["kon_external_ref"], self.REF)
        self.assertEqual(self.saved("result")["kon_invoice_id"], 7)
        self.assertNotIn("INV-1", log)
        self.assertNotIn("Consulting", log)

    def test_reference_fits_the_ebs_column(self):
        self.assertLessEqual(len(self.REF), 240)

    def test_same_file_is_not_sent_twice(self):
        self.run_handler()
        self.run_handler()
        self.client.invoke.assert_called_once()

    def test_changed_file_with_the_same_name_is_sent(self):
        self.run_handler()
        self.s3.objects["in", self.DOC] = b"new pdf"
        self.run_handler()
        self.assertEqual(self.client.invoke.call_count, 2)

    def test_review_is_saved_and_not_sent(self):
        key = ("out", f"bda_json/inference_results/{self.DOC}.json")
        self.s3.objects[key] = json.dumps(bda(po_number="PO1")).encode()
        self.run_handler()
        self.client.invoke.assert_not_called()
        self.assertEqual(self.saved("review")["outcome"], "REVIEW_REQUIRED")

    def test_truncated_document_is_not_sent(self):
        self.s3.metadata = {"truncated": "true"}
        self.run_handler()
        self.client.invoke.assert_not_called()

    def test_sending_can_be_switched_off(self):
        for value in ("false", "", "True"):
            self.run_handler(send=value)
        self.client.invoke.assert_not_called()
        self.assertIsNotNone(self.saved("payload"))

    def test_final_answers_do_not_fail(self):
        for outcome in ("DUPLICATE", "ALREADY_RECEIVED", "VALIDATION_ERROR", "INVALID_INPUT"):
            self.send_returns({"outcome": outcome})
            self.run_handler()
            self.assertEqual(self.saved("result")["outcome"], outcome)

    def test_unconfirmed_invoice_fails_once_and_keeps_the_result(self):
        for outcome in ("UNKNOWN", "UNREACHABLE", "TLS_ERROR", "EBS_ERROR", "UNEXPECTED_RESPONSE"):
            self.client.invoke.reset_mock()
            self.send_returns({"outcome": outcome})
            with self.assertRaises(RuntimeError):
                self.run_handler()
            self.client.invoke.assert_called_once()
            self.assertEqual(self.saved("result")["outcome"], outcome)

    def test_crash_of_the_sender_fails(self):
        self.send_returns({}, FunctionError="Unhandled")
        with self.assertRaises(RuntimeError):
            self.run_handler()
        self.assertIsNone(self.saved("result"))

    def test_own_output_is_ignored(self):
        self.run_handler(key="ebs_json/payload/invoices/a.pdf.json")
        self.client.invoke.assert_not_called()


if __name__ == "__main__":
    unittest.main()
