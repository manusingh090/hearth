"""Autonomy levels: config can loosen only down to the floor code sets."""

from hearth.policy.autonomy import Autonomy


def test_levels_floors_and_defaults(tmp_path):
    path = tmp_path / "autonomy.toml"
    path.write_text(
        '[actions]\nbank_pay_bill = "L0"\noutbox_send = "L1"\nnotify_household = "l0"\n'
        'portal_confirm_switch = "L9"\n',
        encoding="utf-8",
    )
    a = Autonomy.load(path)
    assert a.level("bank_pay_bill") == "L2", "a payment never runs unasked and unruled"
    assert a.level("outbox_send") == "L1" and a.undo_window("outbox_send")
    assert a.level("notify_household") == "L0"
    assert a.level("portal_confirm_switch") == "L3", "unknown level: the strictest"
    assert a.level("something_new") == "L3", "unlisted: ask every time"
    assert a.allows_rules("bank_pay_bill") and not a.allows_rules("portal_confirm_switch")
    assert len(a.problems) == 2


def test_the_shipped_config(settings):
    a = Autonomy.load(settings.config_dir / "autonomy.toml")
    assert a.problems == []
    assert a.level("bank_pay_bill") == "L2" and a.level("outbox_send") == "L1"
    assert a.level("portal_confirm_switch") == "L3"
    assert {r["tool"] for r in a.describe()} >= {"bank_pay_bill", "outbox_send"}
