## Turns the BDA blueprint output into the canonical invoice JSON of the EBS API.
## No AWS and no network here. Only an approved list of fields is copied, so a helper field can never
## end up in an EBS interface column. Anything doubtful raises ReviewRequired and is not sent.
import re
from datetime import date
from decimal import Decimal, InvalidOperation

MAX_DESCRIPTION_BYTES = 240  # AP interface column sizes
MAX_INVOICE_NUM_BYTES = 50
SYMBOL_CURRENCY = {"$": "USD", "US$": "USD", "€": "EUR", "£": "GBP"}
REQUIRED_DEFAULTS = ("vendor_num", "vendor_site_code", "org_id", "dist_code_concatenated")


class ReviewRequired(Exception):
    def __init__(self, reasons):
        super().__init__("; ".join(reasons))
        self.reasons = reasons


def text(value):
    """BDA returns "" for a value that is not printed."""
    return " ".join(str(value).split()) if value is not None else ""


def number(value, name, reasons):
    """Returns a Decimal, or None if not printed."""
    if isinstance(value, bool):
        reasons.append(f"{name}: not a number")
        return None
    cleaned = text(value)
    if not cleaned:
        return None
    try:
        result = Decimal(cleaned)
        if result.is_finite():
            return result
    except InvalidOperation:
        pass
    reasons.append(f"{name}: not a number")
    return None


def to_json_number(value):
    return int(value) if value == value.to_integral_value() else float(value)


def cut(value, max_bytes):
    return value.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore").strip()


def check_date(invoice, reasons):
    iso, printed = text(invoice.get("invoice_date")), text(invoice.get("invoice_date_printed"))
    try:
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", iso):
            raise ValueError
        value = date.fromisoformat(iso)
    except ValueError:
        reasons.append("invoice_date: missing or not a valid date")
        return iso
    # all-numeric dates: month first (US), unless the first number cannot be a month
    match = re.fullmatch(r"([0-9]{1,2})[/.-]([0-9]{1,2})[/.-]([0-9]{4}|[0-9]{2})", printed)
    if match:
        first, second, year = (int(part) for part in match.groups())
        month, day = (second, first) if first > 12 else (first, second)
        year += 2000 if year < 100 else 0
        if (value.year, value.month, value.day) != (year, month, day):
            reasons.append("invoice_date: does not match the printed date")
    return iso


def check_currency(invoice, reasons):
    code, printed = text(invoice.get("invoice_currency_code")).upper(), text(invoice.get("currency_printed")).upper()
    if not re.fullmatch(r"[A-Z]{3}", code):
        reasons.append("invoice_currency_code: missing or not a 3-letter code")
    elif SYMBOL_CURRENCY.get(printed, printed) != code:
        reasons.append("invoice_currency_code: not confirmed by the printed currency")
    return code


def get_tax(invoice, reasons):
    tax = number(invoice.get("tax_amount"), "tax_amount", reasons)
    rows = [number(row.get("tax_amount"), "tax_lines.tax_amount", reasons)
            for row in invoice.get("tax_lines") or []]
    rows = [row for row in rows if row is not None]  # BDA returns one blank row if there is no tax
    if rows and tax is not None and sum(rows) != tax:
        reasons.append("tax_amount: does not match the tax lines")
    return tax if tax is not None else (sum(rows) if rows else None)


def map_item_lines(invoice, dist_code, reasons):
    lines = []
    for position, row in enumerate(invoice.get("lines") or [], start=1):
        where = f"line {position}"
        amount = number(row.get("amount"), f"{where}: amount", reasons)
        quantity = number(row.get("quantity"), f"{where}: quantity", reasons)
        price = number(row.get("unit_price"), f"{where}: unit_price", reasons)
        if amount is None:
            continue  # a text-only row; if it was a real charge, the totals check below fails
        line = {"line_type_lookup_code": "ITEM", "amount": amount,
                "description": cut(text(row.get("line_description")), MAX_DESCRIPTION_BYTES) or f"Invoice line {position}",
                "dist_code_concatenated": dist_code}
        # EBS expects quantity x price = amount, so they are only sent if that is true
        if quantity is not None and price is not None and round(quantity * price, 2) == round(amount, 2):
            line.update(quantity_invoiced=quantity, unit_price=price)
        lines.append(line)
    return lines


def map_charge_lines(invoice, tax, dist_code, reasons):
    charges = [
        # tax that is already inside the line amounts must not be added again
        ("MISCELLANEOUS", "Tax as stated on invoice", None if invoice.get("prices_include_tax") is True else tax),
        ("FREIGHT", "Freight as stated on invoice", number(invoice.get("freight_amount"), "freight_amount", reasons)),
        ("MISCELLANEOUS", "Handling as stated on invoice", number(invoice.get("handling_amount"), "handling_amount", reasons)),
        ("MISCELLANEOUS", "Other charges as stated on invoice", number(invoice.get("other_charges"), "other_charges", reasons)),
    ]
    discount = number(invoice.get("discount_amount"), "discount_amount", reasons)
    if discount is not None:
        charges.append(("MISCELLANEOUS", "Discount as stated on invoice", -abs(discount)))
    return [{"line_type_lookup_code": line_type, "amount": amount, "description": description,
             "dist_code_concatenated": dist_code}
            for line_type, description, amount in charges if amount]  # skips None and 0


def map_invoice(invoice, external_ref, defaults, truncated=False):
    """Returns the canonical invoice, or raises ReviewRequired. Reasons never contain invoice values."""
    missing = [key for key in REQUIRED_DEFAULTS if not defaults.get(key)]
    if missing:
        raise ValueError(f"defaults missing: {', '.join(missing)}")

    reasons = []
    if truncated:
        reasons.append("document has more pages than were processed")
    document_type = text(invoice.get("document_type")).upper()
    if document_type not in ("INVOICE", "CREDIT_MEMO"):
        reasons.append("document_type: not an invoice or credit memo")
    if text(invoice.get("po_number")):
        reasons.append("po_number: PO invoices are not supported")
    invoice_num = text(invoice.get("invoice_num"))
    if not invoice_num or len(invoice_num.encode("utf-8")) > MAX_INVOICE_NUM_BYTES:
        reasons.append("invoice_num: missing or too long")
    invoice_date = check_date(invoice, reasons)
    currency = check_currency(invoice, reasons)

    item_lines = map_item_lines(invoice, defaults["dist_code_concatenated"], reasons)
    if not item_lines:
        reasons.append("lines: no line with an amount")
    tax = get_tax(invoice, reasons)
    lines = item_lines + map_charge_lines(invoice, tax, defaults["dist_code_concatenated"], reasons)

    total = number(invoice.get("invoice_amount"), "invoice_amount", reasons)
    is_credit = document_type == "CREDIT_MEMO"
    if not total:
        reasons.append("invoice_amount: missing or zero")
    else:
        if is_credit:
            total = -abs(total)  # EBS credits are negative; suppliers print them with or without a minus
            if sum(line["amount"] for line in lines) == -total:
                for line in lines:
                    line["amount"] = -line["amount"]
                    if "quantity_invoiced" in line:
                        line["quantity_invoiced"] = -line["quantity_invoiced"]
        elif total < 0:
            reasons.append("invoice_amount: negative on a document that is not a credit memo")
        if sum(line["amount"] for line in lines) != total:
            reasons.append("lines, tax and charges do not add up to invoice_amount")
    if reasons:
        raise ReviewRequired(list(dict.fromkeys(reasons)))

    description = text(invoice.get("invoice_description")) or item_lines[0]["description"]
    return {
        "kon_external_ref": external_ref,
        "invoice_num": invoice_num,
        "invoice_type_lookup_code": "CREDIT" if is_credit else "STANDARD",
        "invoice_date": invoice_date,
        "invoice_amount": to_json_number(total),
        "invoice_currency_code": currency,
        "description": cut(description, MAX_DESCRIPTION_BYTES),
        # POC defaults: to be replaced by the supplier, site and GL lookups in EBS
        "vendor_num": defaults["vendor_num"],
        "vendor_site_code": defaults["vendor_site_code"],
        "org_id": defaults["org_id"],
        "lines": [{"line_number": i, **{k: to_json_number(v) if isinstance(v, Decimal) else v for k, v in line.items()}}
                  for i, line in enumerate(lines, start=1)],
        # fixed in code on purpose: with a default supplier an invoice must never leave the staging tables
        "options": {"load_interface": False, "submit_import": False},
    }
