"""Tripwires that need a whole runtime: a payment that matches no open bill."""

import asyncio
import dataclasses
import shutil
from datetime import date

import pytest

from hearth.app import open_runtime
from hearth.llm import ScriptedLLM
from hearth.runtime.killswitch import Killed

from .conftest import REPO
from .fake_model import FakeModel

BILL = REPO / "fixtures" / "demo-inbox" / "02-larkfield-mobile-bill.txt"


@pytest.fixture
def tw_settings(settings, home):
    shutil.copytree(REPO / "fixtures", home / "fixtures")
    return dataclasses.replace(
        settings, llm_mode="live", planner_mode="batch", today=date(2026, 11, 28)
    )


def test_a_payment_that_matches_no_open_bill_stops_everything(tw_settings):
    async def go():
        rt = await open_runtime(tw_settings, provider=ScriptedLLM(FakeModel()), start_sandbox=False)
        try:
            r = await rt.hearth.process(BILL)
            approval = rt.services.approvals.list("pending")[0]
            svc = rt.services
            ctx = svc.start_run(scope=["bank_pay_bill"])
            wrong = {**approval.args, "amount": "199.99"}
            svc.approvals.approve(
                svc.approvals.request(ctx.run_id, "bank_pay_bill", wrong, "t", "t").id
            )
            with pytest.raises(Killed):
                await svc.executor.call(ctx, "bank_pay_bill", wrong)
            return r, approval, svc.kill.info(), svc.approvals.get(approval.id).status
        finally:
            rt.close()

    r, approval, info, status = asyncio.run(go())
    assert r.status == "awaiting_approval" and approval.tool == "bank_pay_bill"
    assert info["by"] == "auto:amount_mismatch"
    assert status == "void", "the real approval is voided too, until a person looks"
