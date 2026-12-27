"""Two requests for one domain on real PostgreSQL: one paid order, whatever InboxKit answers."""
import asyncio
import os

import httpx
import pytest
import respx
from sqlalchemy import select

from app.models import Domain
from tests.test_send import run

pytestmark = pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="needs TEST_DATABASE_URL")
ORDERS = "https://api.inboxkit.com/v1/api/orders"
BODY = {"domain": "acme-mail.com", "brand_id": "b1", "mailbox_count": 1, "usernames": ["alex"]}


@pytest.mark.parametrize("answer, first, left", [
    (httpx.ReadTimeout("slow"), 502, ["unconfirmed"]),
    (httpx.Response(503), 502, ["unconfirmed"]),
    (httpx.Response(201, json=[{"order_id": "ord_1"}]), 201, ["ordered"]),
])
@pytest.mark.parametrize("gap", [0, 0.2])
def test_two_requests_send_one_order(client, answer, first, left, gap):
    async def go(Session):
        async def scenario(c):
            async def slow(request):
                await asyncio.sleep(0.6)
                if isinstance(answer, Exception):
                    raise answer
                return answer

            async def later():
                await asyncio.sleep(gap)
                return await c.post("/api/v1/domains", json=BODY)
            with respx.mock(assert_all_called=False) as mock:
                order = mock.post(ORDERS).mock(side_effect=slow)
                got = await asyncio.gather(c.post("/api/v1/domains", json=BODY), later())
                third = await c.post("/api/v1/domains", json=BODY)
            assert sorted(r.status_code for r in got) == sorted([first, 409]), [r.text for r in got]
            assert third.status_code == 409 and order.call_count == 1
            async with Session() as s:
                assert list((await s.execute(select(Domain.status))).scalars()) == left
        await client(Session, scenario)
    run(go)


def test_a_webhook_during_the_order_is_not_undone(client, monkeypatch):
    async def go(Session):
        import app.db.postgres as pg
        from app.api.v1 import inboxkit_webhooks as wh
        monkeypatch.setattr(pg, "async_session_maker", Session)

        async def scenario(c):
            async def slow(request):
                await wh._persist_domain_state(type("R", (), {
                    "uid": "dom_1", "name": "acme-mail.com", "status": "ready", "native_status": "active"}))
                return httpx.Response(201, json=[{"order_id": "ord_1"}])
            with respx.mock(assert_all_called=False) as mock:
                mock.post(ORDERS).mock(side_effect=slow)
                assert (await c.post("/api/v1/domains", json=BODY)).status_code == 201
            async with Session() as s:
                d = (await s.execute(select(Domain))).scalar_one()
                assert (d.status, d.inboxkit_domain_uid, d.inboxkit_order_uid) == ("ready", "dom_1", "ord_1")
        await client(Session, scenario)
    run(go)
