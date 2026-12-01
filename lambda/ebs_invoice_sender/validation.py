## Checks the canonical invoice JSON before anything is sent to EBS.
import re
from datetime import date
from decimal import Decimal


def is_number(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and Decimal(str(value)).is_finite())


def is_filled(value):
    return is_number(value) or (isinstance(value, str) and value.strip() != "")


def is_iso_date(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        return False
    try:
        date.fromisoformat(value)
        return True
    except ValueError:
        return False


def check_keys_and_dates(obj, where, errors):
    for key, value in obj.items():
        if key != key.lower():
            errors.append(f"{where}{key}: keys must be lower case")
        if key.endswith("_date") and value is not None and not is_iso_date(value):
            errors.append(f"{where}{key}: must be a valid YYYY-MM-DD date")


def validate_invoice(invoice):
    """Returns a list of problems. Empty list = valid. Messages never contain invoice values."""
    if not isinstance(invoice, dict):
        return ["payload must be one JSON object"]
    errors = []
    check_keys_and_dates(invoice, "", errors)

    # kon_external_ref is required here: without it a retry could create a duplicate invoice
    for key in ("kon_external_ref", "invoice_num"):
        if not isinstance(invoice.get(key), str) or not invoice[key].strip():
            errors.append(f"{key}: required text")
    if not any(is_filled(invoice.get(k)) for k in ("vendor_num", "vendor_name", "vendor_id")):
        errors.append("one of vendor_num, vendor_name, vendor_id is required")
    if not any(is_filled(invoice.get(k)) for k in ("vendor_site_code", "vendor_site_id")):
        errors.append("one of vendor_site_code, vendor_site_id is required")
    amount_ok = is_number(invoice.get("invoice_amount"))
    if not amount_ok:
        errors.append("invoice_amount: required number")

    options = invoice.get("options", {})
    if not isinstance(options, dict):
        errors.append("options: must be an object")
    else:
        for key in ("load_interface", "submit_import"):
            if key in options and not isinstance(options[key], bool):
                errors.append(f"options.{key}: must be true or false")

    lines = invoice.get("lines")
    if not isinstance(lines, list) or not lines:
        errors.append("lines: must be a non-empty array")
        return errors
    total, amounts_ok = Decimal(0), True
    for number, line in enumerate(lines, start=1):
        if not isinstance(line, dict):
            errors.append(f"line {number}: must be an object")
            amounts_ok = False
            continue
        check_keys_and_dates(line, f"line {number}: ", errors)
        if is_number(line.get("amount")):
            total += Decimal(str(line["amount"]))
        else:
            errors.append(f"line {number}: amount: required number")
            amounts_ok = False
    if amount_ok and amounts_ok and total != Decimal(str(invoice["invoice_amount"])):
        errors.append("line amounts do not sum to invoice_amount")
    return errors
