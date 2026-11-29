"""A reader that lists the bill's own Subtotal, VAT and Total rows as line items must not
turn a correct bill into a dispute; a real discrepancy must still be caught."""

from datetime import date

from hearth.extract.schemas import BillFacts, LineItem
from hearth.household import Household
from hearth.validate.bill import analyse_bill

from .conftest import REPO

HH = Household.load(REPO / "fixtures" / "household")


class NoLedger:
    def find_payment(self, *a, **k):
        return []

    def rows(self, *a, **k):
        return []


def _bill(items, subtotal=18.0, tax=3.6, total=21.6):
    return BillFacts(
        supplier_name="Larkfield Mobile",
        account_reference="LM-889201",
        bill_reference="LM-2611-0447",
        line_items=[LineItem(description=d, amount=a) for d, a in items],
        subtotal=subtotal,
        tax_rate_percent=20,
        tax_amount=tax,
        total_due=total,
        due_date="2026-12-12",
        currency="GBP",
    )


def test_rows_that_repeat_the_bills_own_figures_are_set_aside():
    rows = [
        ("Unlimited calls and texts", 16.0),
        ("Data add-on (5 GB)", 2.0),
        ("Subtotal", 18.0),
        ("VAT at 20%", 3.6),
        ("Total due", 21.6),
    ]
    a = analyse_bill(_bill(rows), HH, NoLedger(), date(2026, 11, 28))
    codes = {f.code for f in a.findings}
    assert a.action == "pay", [f.message for f in a.findings]
    assert "summary_rows_set_aside" in codes and "line_items_mismatch" not in codes


def test_a_real_discrepancy_is_still_caught():
    rows = [("Unlimited calls and texts", 16.0), ("Data add-on (5 GB)", 2.0), ("Roaming", 9.0)]
    a = analyse_bill(_bill(rows), HH, NoLedger(), date(2026, 11, 28))
    assert a.action == "dispute"
    # A "Total" row whose amount is not the stated total is a charge, not a repeat.
    rows = [("Unlimited calls and texts", 16.0), ("Total extras", 2.0)]
    a = analyse_bill(
        _bill(rows, subtotal=16.0, tax=3.2, total=19.2), HH, NoLedger(), date(2026, 11, 28)
    )
    assert a.action == "dispute"
