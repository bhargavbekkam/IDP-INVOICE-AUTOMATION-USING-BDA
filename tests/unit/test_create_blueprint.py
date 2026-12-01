## Run from the project folder: python -m unittest tests/unit/test_create_blueprint.py
## AWS is mocked. Nothing is created.
import contextlib
import importlib.util
import io
import json
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
FOLDER = os.path.join(ROOT, "lambda", "create_blueprint_cr")


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, os.path.join(FOLDER, path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# other lambdas also have modules called helper and index, so these are only replaced while loading
with mock.patch.dict(sys.modules, {"boto3": mock.MagicMock(), "botocore": mock.MagicMock(),
                                   "botocore.config": mock.MagicMock()}):
    helper = load("blueprint_helper", "helper.py")
    with mock.patch.dict(sys.modules, {"helper": helper}):
        index = load("blueprint_index", "index.py")

SCHEMA_FILE = os.path.join(FOLDER, "ebs_invoice_blueprint.json")
with open(SCHEMA_FILE) as f:
    SCHEMA = json.load(f)

HEADER = {
    "invoice_num", "invoice_date", "invoice_date_printed", "invoice_currency_code", "currency_printed",
    "invoice_description", "document_type", "due_date", "payment_terms", "po_number",
    "supplier_name", "supplier_tax_id", "supplier_address", "supplier_city", "supplier_state",
    "supplier_postal_code", "supplier_country", "remit_to_address", "bill_to_name",
    "tax_amount", "prices_include_tax", "freight_amount", "handling_amount", "other_charges",
    "discount_amount", "subtotal", "invoice_amount", "amount_due",
}
LINE = {"line_description", "quantity", "unit_price", "unit_of_measure", "amount"}
TAX_LINE = {"tax_description", "tax_rate", "tax_amount"}
# EBS master data, rules and generated values must never be extracted from a document
FORBIDDEN = {
    "vendor_id", "vendor_num", "vendor_name", "vendor_site_id", "vendor_site_code", "org_id", "gl_date",
    "source", "group_id", "invoice_id", "invoice_line_id", "line_number", "line_type_lookup_code",
    "invoice_type_lookup_code", "dist_code_concatenated", "status", "request_id", "kon_external_ref",
    "options", "line_type", "line_category", "created_by", "creation_date", "last_updated_by",
    "last_update_date", "last_update_login",
}


class SchemaTest(unittest.TestCase):
    def setUp(self):
        self.header = {k: v for k, v in SCHEMA["properties"].items() if v["type"] != "array"}
        self.line = SCHEMA["definitions"]["LINE"]["properties"]
        self.tax_line = SCHEMA["definitions"]["TAX_LINE"]["properties"]

    def test_agreed_fields(self):
        self.assertEqual(set(self.header), HEADER)
        self.assertEqual(set(SCHEMA["properties"]) - HEADER, {"lines", "tax_lines"})
        self.assertEqual(set(self.line), LINE)
        self.assertEqual(set(self.tax_line), TAX_LINE)

    def test_no_ebs_owned_fields(self):
        names = set(SCHEMA["properties"]) | set(self.line) | set(self.tax_line)
        self.assertEqual(names & FORBIDDEN, set())

    def test_tables_point_to_definitions(self):
        for table, name in (("lines", "LINE"), ("tax_lines", "TAX_LINE")):
            self.assertEqual(SCHEMA["properties"][table]["items"], {"$ref": f"#/definitions/{name}"})

    def test_within_bda_limits(self):
        fields = [*self.header.items(), *self.line.items(), *self.tax_line.items()]
        self.assertLessEqual(len(fields), 100)
        for name, field in fields:
            with self.subTest(name):
                self.assertRegex(name, r"^[a-z_]{1,60}$")
                self.assertIn(field["type"], ("string", "number", "boolean"))
                self.assertIn(field["inferenceType"], ("explicit", "inferred"))
                self.assertLessEqual(len(field["instruction"]), 300)
        for table in ("lines", "tax_lines"):
            self.assertLessEqual(len(SCHEMA["properties"][table]["instruction"]), 300)
        self.assertLess(len(json.dumps(SCHEMA)), 100000)


class GetOrCreateTest(unittest.TestCase):
    def run_with(self, *pages):
        calls = []
        responses = iter(pages)

        def list_blueprints(**kwargs):
            calls.append(kwargs)
            return next(responses)

        client = mock.Mock()
        client.list_blueprints.side_effect = list_blueprints
        client.create_blueprint.return_value = {"blueprint": {"blueprintArn": "arn:new"}}
        with mock.patch.object(helper, "bda_client", client), contextlib.redirect_stdout(io.StringIO()):
            arn = helper.get_or_create_blueprint("bp", SCHEMA_FILE)
        return arn, client, calls

    def test_similar_name_is_not_reused(self):
        arn, client, _ = self.run_with({"blueprints": [{"blueprintName": "old_bp_v1", "blueprintArn": "arn:old"}]})
        self.assertEqual(arn, "arn:new")
        sent = client.create_blueprint.call_args.kwargs
        self.assertEqual(sent["blueprintName"], "bp")
        self.assertEqual(json.loads(sent["schema"]), SCHEMA)

    def test_exact_name_on_second_page_is_reused(self):
        arn, client, calls = self.run_with(
            {"blueprints": [{"blueprintArn": "arn:no-name"}], "nextToken": "t"},
            {"blueprints": [{"blueprintName": "bp", "blueprintArn": "arn:found"}]})
        self.assertEqual(arn, "arn:found")
        self.assertEqual([c.get("nextToken") for c in calls], [None, "t"])
        client.create_blueprint.assert_not_called()


class HandlerTest(unittest.TestCase):
    def run_handler(self, request_type, properties):
        get, put = mock.Mock(return_value="arn:x"), mock.Mock(return_value={})
        with mock.patch.object(index, "get_or_create_blueprint", get), \
                mock.patch.object(index, "put_parameter_in_ssm", put), \
                mock.patch.dict(os.environ, {"SSM_PARAMETER_NAME": "/original"}), \
                contextlib.redirect_stdout(io.StringIO()):
            index.lambda_handler({"RequestType": request_type, "ResourceProperties": properties}, None)
        return get, put

    def test_original_resource_keeps_its_behavior(self):
        get, put = self.run_handler("Create", {"inovices_blueprint_name": "old"})
        get.assert_called_once_with("old", "invoices_blueprint.json")
        put.assert_called_once_with("/original", "arn:x")

    def test_new_resource_uses_its_own_file_and_parameter(self):
        get, put = self.run_handler("Create", {"inovices_blueprint_name": "new", "blueprint_file_name": "f.json",
                                               "ssm_parameter_name": "/new"})
        get.assert_called_once_with("new", "f.json")
        put.assert_called_once_with("/new", "arn:x")

    def test_update_and_delete_do_nothing(self):
        for request_type in ("Update", "Delete"):
            get, put = self.run_handler(request_type, {"inovices_blueprint_name": "old"})
            get.assert_not_called()
            put.assert_not_called()


if __name__ == "__main__":
    unittest.main()
