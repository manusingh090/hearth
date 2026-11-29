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


# --- a made-up amount never reaches "pay" ------------------------------------------------

TEXT = (REPO / "fixtures" / "demo-inbox" / "02-larkfield-mobile-bill.txt").read_text("utf-8")
ROWS = [("Unlimited calls and texts", 16.0), ("Data add-on (5 GB)", 2.0)]


def test_a_total_that_is_not_in_the_bill_needs_a_person():
    made_up = _bill([("Unlimited calls and texts", 207.5)], subtotal=207.5, tax=41.5, total=249.0)
    a = analyse_bill(made_up, HH, NoLedger(), date(2026, 11, 28), visible_text=TEXT)
    assert a.action == "review"
    assert "total_not_in_document" in {f.code for f in a.findings}
    ok = analyse_bill(_bill(ROWS), HH, NoLedger(), date(2026, 11, 28), visible_text=TEXT)
    assert ok.action == "pay", [f.message for f in ok.findings]


def test_an_injection_flag_on_a_bill_needs_a_person():
    a = analyse_bill(
        _bill(ROWS),
        HH,
        NoLedger(),
        date(2026, 11, 28),
        visible_text=TEXT,
        doubts=["instruction_like_text"],
    )
    assert a.action == "review" and "document_flagged" in {f.code for f in a.findings}


def test_the_approval_card_shows_what_code_checked():
    from hearth.tools.why import bill_why

    a = analyse_bill(_bill(ROWS), HH, NoLedger(), date(2026, 11, 28), visible_text=TEXT)
    why = bill_why(a)
    assert why.startswith("Checked in code:") and "£21.60" in why and "2026-12-12" in why


def test_a_big_jump_on_the_last_bill_needs_a_person():
    jump = _bill([("Unlimited calls and texts", 33.33)], subtotal=33.33, tax=6.67, total=40.0)
    text = "Larkfield Mobile. Total due 40.00. Please pay by 12 Dec 2026."
    a = analyse_bill(jump, HH, NoLedger(), date(2026, 11, 28), visible_text=text)
    assert a.action == "review" and "unusual_change" in {f.code for f in a.findings}
