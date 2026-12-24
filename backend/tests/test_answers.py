"""`answer: true`: a person writes back to someone who replied, at once and a little over the cap."""
from __future__ import annotations

import pytest
from sqlalchemy import update

from app.models import Domain, EmailAccount
from app.services import send as svc
from tests.test_send_idempotency import BODY, Smtp, _env, install, post, state  # noqa: F401
from tests.test_send import run, seed

pytestmark = pytest.mark.skipif(not __import__("os").environ.get("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL not set")


async def first(Session, monkeypatch):
    smtp = Smtp()
    install(Session, monkeypatch, smtp)
    sent = (await post(BODY)).json()["message_id"]
    rows, _ = await state(Session)
    return smtp, {**BODY, "mailbox_id": str(rows[0].mailbox_id), "in_reply_to": sent, "answer": True}


async def change(Session, model, **values):
    async with Session() as s:
        await s.execute(update(model).values(**values))
        await s.commit()


def test_an_answer_waits_for_no_gap_and_goes_over_the_cap_up_to_a_limit(monkeypatch):
    async def go(Session):
        await seed(Session)
        smtp, answer = await first(Session, monkeypatch)
        assert (await post({**BODY, "mailbox_id": answer["mailbox_id"]})).json()["code"] == "throttled"
        assert (await post(answer)).status_code == 200
        assert (await state(Session))[1] == 2  # it counts as a send of the day
        await change(Session, EmailAccount, daily_send_limit=2, next_send_at=None)
        capped = await post({**BODY, "mailbox_id": answer["mailbox_id"]})
        assert capped.json()["code"] == "daily_cap"
        assert (await post(answer)).status_code == 200
        await change(Session, EmailAccount, sent_today=2 + svc.ANSWERS_OVER_CAP)
        over = await post(answer)
        assert over.status_code == 429 and over.json()["code"] == "daily_cap"
        assert len(smtp.sent) == 3
    run(go)


def test_only_the_mailbox_that_wrote_before_can_answer(monkeypatch):
    async def go(Session):
        await seed(Session)
        smtp, answer = await first(Session, monkeypatch)
        made_up = await post({**answer, "in_reply_to": "made-up@acme-mail.com"})
        assert made_up.status_code == 409 and made_up.json()["code"] == "not_an_answer"
        for missing in ("mailbox_id", "in_reply_to"):
            assert (await post({k: v for k, v in answer.items() if k != missing})).status_code == 422
        assert (await post({**answer, "canary": True})).status_code == 422
        assert len(smtp.sent) == 1
    run(go)


@pytest.mark.parametrize("model,values", [
    (EmailAccount, {"status": "paused"}), (EmailAccount, {"is_active": False}),
    (Domain, {"send_status": "paused"}), (Domain, {"blacklisted": True}),
])
def test_a_hold_stops_an_answer_too(monkeypatch, model, values):
    async def go(Session):
        await seed(Session)
        smtp, answer = await first(Session, monkeypatch)
        await change(Session, model, **values)
        assert (await post(answer)).status_code == 409
        assert len(smtp.sent) == 1
    run(go)


def test_one_key_sends_one_answer(monkeypatch):
    async def go(Session):
        await seed(Session)
        smtp, answer = await first(Session, monkeypatch)
        answer["idempotency_key"] = "answer-1"
        one, two = await post(answer), await post(answer)
        assert one.json() == two.json() and len(smtp.sent) == 2
    run(go)
