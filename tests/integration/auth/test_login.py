import asyncio
import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import aio_pika
import pytest
from aiip_kit.outbox.relay import OutboxRelay
from fastapi import FastAPI
from httpx import AsyncClient, Response
from redis.asyncio import Redis
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import cfg
from src.core.db.exc import DatabaseUnavailableError
from src.core.db.models import Session, User, outbox
from src.core.db.uow import UnitOfWork
from src.core.rabbitmq.client import RabbitmqClient
from src.core.rabbitmq.exc import RabbitmqUnavailableError
from src.core.rabbitmq.publisher import OutboxPublisher
from src.core.security.dto import OtpChallenge
from src.core.security.otp_challenges import OtpChallenges
from src.main import container
from tests.support.auth import (
    Account,
    Mailbox,
    UserEvents,
    client_with_cookies,
    error_code,
    sign_in,
    start_login,
    start_registration,
    verify,
)


async def shift_challenge(
    challenge_id: str,
    code_expires_at: datetime | None = None,
    resend_available_at: datetime | None = None,
) -> None:
    cache = await container.get(Redis)
    key = f"{cfg.cache.key_prefix}otp-v2:{challenge_id}"
    raw = await cache.get(key)
    assert raw is not None
    attempts, data = json.loads(raw)
    if code_expires_at:
        data["code_expires_at"] = code_expires_at.isoformat()
    if resend_available_at:
        data["resend_available_at"] = resend_available_at.isoformat()
    assert await cache.set(key, json.dumps([attempts, data]), xx=True, keepttl=True)


@pytest.mark.case(id="AUTH-LOGIN-010")
@pytest.mark.parametrize(
    ("paused_action", "winner", "expected"),
    [
        ("resend", "resend", 429),
        ("verify", "resend", 410),
        ("wrong", "resend", 410),
        ("resend", "verify", 410),
        ("verify", "verify", 410),
    ],
)
async def test_challenge_races(
    client: AsyncClient,
    mailbox: Mailbox,
    monkeypatch: pytest.MonkeyPatch,
    paused_action: str,
    winner: str,
    expected: int,
    db: AsyncSession,
) -> None:
    started = await start_registration(client, "user@example.com")
    cid = started.json()["challenge_id"]
    code = (await mailbox.next_letter()).code
    wrong = "000000" if code != "000000" else "111111"
    await shift_challenge(cid, resend_available_at=datetime.now(UTC))
    if paused_action == "wrong":
        for _ in range(cfg.auth.otp_max_attempts - 1):
            assert (await verify(client, cid, wrong)).status_code == 401
    read = asyncio.Event()
    resume = asyncio.Event()
    original = OtpChallenges.get

    async def pause_first(self: OtpChallenges, challenge_id: str) -> OtpChallenge | None:
        challenge = await original(self, challenge_id)
        if not read.is_set():
            read.set()
            await resume.wait()
        return challenge

    async def act(action: str) -> Response:
        if action == "resend":
            return await client.post("/api/v1/auth/otp/resend", json={"challenge_id": cid})
        return await verify(client, cid, wrong if action == "wrong" else code)

    monkeypatch.setattr(OtpChallenges, "get", pause_first)
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        paused = tasks.create_task(act(paused_action))
        await read.wait()
        completed = await act(winner)
        resume.set()
    assert completed.status_code == (202 if winner == "resend" else 200)
    assert paused.result().status_code == expected
    if expected == 429:
        assert int(paused.result().headers["retry-after"]) > 0
    if winner == "resend":
        fresh = (await mailbox.next_letter()).code
        assert (await verify(client, cid, fresh)).status_code == 200
    cache = await container.get(Redis)
    digest = hashlib.sha256(b"user@example.com").hexdigest()
    sends = await cache.get(f"{cfg.cache.key_prefix}otp-sends:{digest}")
    assert sends is not None
    assert int(sends) == (2 if winner == "resend" else 1)
    assert not await cache.exists(f"{cfg.cache.key_prefix}otp-v2:{cid}")
    assert await mailbox.is_empty()
    assert await db.scalar(select(func.count()).select_from(User)) == 1


@pytest.mark.case(id="AUTH-LOGIN-011")
@pytest.mark.parametrize("used", [1, 2, 4])
async def test_failed_resend_preserves_attempts(
    client: AsyncClient, mailbox: Mailbox, used: int
) -> None:
    started = await start_registration(client, "user@example.com")
    cid = started.json()["challenge_id"]
    code = (await mailbox.next_letter()).code
    wrong = "000000" if code != "000000" else "111111"
    await shift_challenge(cid, resend_available_at=datetime.now(UTC))
    for _ in range(used):
        assert (await verify(client, cid, wrong)).status_code == 401
    cache = await container.get(Redis)
    key = f"{cfg.cache.key_prefix}otp-v2:{cid}"
    assert await cache.expire(key, 120)
    await mailbox.detach()
    failed = await client.post("/api/v1/auth/otp/resend", json={"challenge_id": cid})
    assert failed.status_code == 503
    assert error_code(failed) == "email.unavailable"
    assert 0 < await cache.ttl(key) <= 120
    retry = await verify(client, cid, wrong)
    remaining = cfg.auth.otp_max_attempts - used - 1
    assert retry.json()["error"]["details"]["attempts_left"] == remaining
    assert (await verify(client, cid, code)).status_code == (200 if remaining else 410)


@pytest.mark.case(id="AUTH-LOGIN-014")
async def test_unbound_login_needs_new_challenge(
    client: AsyncClient, account: Account, mailbox: Mailbox
) -> None:
    client.cookies.clear()
    started = await start_login(client, account.email)
    cid = started.json()["challenge_id"]
    code = (await mailbox.next_letter()).code
    cache = await container.get(Redis)
    key = f"{cfg.cache.key_prefix}otp-v2:{cid}"
    raw = await cache.get(key)
    assert raw is not None
    attempts, data = json.loads(raw)
    data["user_id"] = None
    data.pop("email_version", None)
    assert await cache.set(key, json.dumps([attempts, data]), xx=True, keepttl=True)
    response = await verify(client, cid, code)
    assert response.status_code == 410
    assert error_code(response) == "auth.challenge_invalid"
    assert not client.cookies
    assert (await sign_in(client, mailbox, account.email)).status_code == 200


@pytest.mark.case(id="AUTH-LOGIN-012")
async def test_late_publish_failure_cannot_restore_old_code(
    client: AsyncClient, mailbox: Mailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = await start_registration(client, "user@example.com")
    cid = started.json()["challenge_id"]
    await mailbox.next_letter()
    await shift_challenge(cid, resend_available_at=datetime.now(UTC))
    publishing = asyncio.Event()
    resume = asyncio.Event()
    original = RabbitmqClient.publish

    async def delay_first(
        self: RabbitmqClient,
        exchange: str,
        exchange_type: aio_pika.ExchangeType,
        message: aio_pika.Message,
        routing_key: str,
    ) -> None:
        if not publishing.is_set():
            publishing.set()
            await resume.wait()
            raise RabbitmqUnavailableError
        await original(self, exchange, exchange_type, message, routing_key)

    monkeypatch.setattr(RabbitmqClient, "publish", delay_first)
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        first = tasks.create_task(
            client.post("/api/v1/auth/otp/resend", json={"challenge_id": cid})
        )
        await publishing.wait()
        await shift_challenge(cid, resend_available_at=datetime.now(UTC))
        second = await client.post("/api/v1/auth/otp/resend", json={"challenge_id": cid})
        fresh = (await mailbox.next_letter()).code
        wrong = "000000" if fresh != "000000" else "111111"
        assert (await verify(client, cid, wrong)).status_code == 401
        resume.set()
    assert first.result().status_code == 503
    assert second.status_code == 202
    current = await (await container.get(OtpChallenges)).get(cid)
    assert current is not None
    assert current.resends == 2
    retry = await verify(client, cid, wrong)
    assert retry.json()["error"]["details"]["attempts_left"] == cfg.auth.otp_max_attempts - 2
    assert (await verify(client, cid, fresh)).status_code == 200
    assert (await verify(client, cid, fresh)).status_code == 410


@pytest.mark.case(id="AUTH-LOGIN-015")
@pytest.mark.parametrize(
    ("before", "during", "consume"),
    [(0, 5, False), (2, 3, False), (1, 2, False), (0, 4, False), (1, 1, True)],
)
async def test_attempts_during_failed_resend(
    client: AsyncClient,
    mailbox: Mailbox,
    monkeypatch: pytest.MonkeyPatch,
    db: AsyncSession,
    before: int,
    during: int,
    consume: bool,
) -> None:
    started = await start_registration(client, "user@example.com")
    cid = started.json()["challenge_id"]
    old = (await mailbox.next_letter()).code
    await shift_challenge(cid, resend_available_at=datetime.now(UTC))
    for _ in range(before):
        wrong = "000000" if old != "000000" else "111111"
        assert (await verify(client, cid, wrong)).status_code == 401

    published = asyncio.Event()
    fail = asyncio.Event()
    publish = RabbitmqClient.publish

    async def lose_confirmation(
        self: RabbitmqClient,
        exchange: str,
        exchange_type: aio_pika.ExchangeType,
        message: aio_pika.Message,
        routing_key: str,
    ) -> None:
        await publish(self, exchange, exchange_type, message, routing_key)
        published.set()
        await fail.wait()
        raise RabbitmqUnavailableError

    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        monkeypatch.setattr(RabbitmqClient, "publish", lose_confirmation)
        sending = tasks.create_task(
            client.post("/api/v1/auth/otp/resend", json={"challenge_id": cid})
        )
        await published.wait()
        fresh = (await mailbox.next_letter()).code
        wrong = next(code for code in ("000000", "111111", "222222") if code not in (old, fresh))
        for _ in range(during):
            assert (await verify(client, cid, wrong)).status_code == 401
        if consume:
            assert (await verify(client, cid, fresh)).status_code == 200
        fail.set()
    assert sending.result().status_code == 503
    remaining = cfg.auth.otp_max_attempts - before - during
    cache = await container.get(Redis)
    key = f"{cfg.cache.key_prefix}otp-v2:{cid}"
    if remaining and not consume:
        raw = await cache.get(key)
        assert raw is not None
        assert json.loads(raw)[0] == before + during
        assert 0 < await cache.pttl(key) <= cfg.auth.otp_challenge_ttl_seconds * 1000
        assert (await verify(client, cid, old)).status_code == 200
    assert not await cache.exists(key)
    assert (await verify(client, cid, old)).status_code == 410
    assert (await verify(client, cid, fresh)).status_code == 410
    assert await db.scalar(select(func.count()).select_from(User)) == int(consume or remaining > 0)


@pytest.mark.case(id="AUTH-LOGIN-013")
async def test_last_attempt_is_atomic(
    client: AsyncClient, mailbox: Mailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = await start_registration(client, "user@example.com")
    cid = started.json()["challenge_id"]
    code = (await mailbox.next_letter()).code
    wrong = "000000" if code != "000000" else "111111"
    readers = asyncio.Barrier(cfg.auth.otp_max_attempts + 1)
    original = OtpChallenges.get

    async def all_read(self: OtpChallenges, challenge_id: str) -> OtpChallenge | None:
        challenge = await original(self, challenge_id)
        await readers.wait()
        return challenge

    with monkeypatch.context() as patch:
        patch.setattr(OtpChallenges, "get", all_read)
        async with asyncio.timeout(10):
            replies = await asyncio.gather(
                *(verify(client, cid, wrong) for _ in range(readers.parties))
            )
    left = sorted(
        r.json()["error"]["details"]["attempts_left"] for r in replies if r.status_code == 401
    )
    assert left == list(range(cfg.auth.otp_max_attempts))
    assert sum(r.status_code == 410 for r in replies) == 1
    assert (await verify(client, cid, code)).status_code == 410


@pytest.mark.case(id="AUTH-LOGIN-001")
async def test_login_code_goes_only_to_registered_email(
    client: AsyncClient, account: Account, mailbox: Mailbox
) -> None:
    client.cookies.clear()

    known = await start_login(client, account.email.upper())
    letter = await mailbox.next_letter()
    unknown = await start_login(client, "newcomer@example.com")

    assert known.status_code == 202
    assert known.json()["masked_email"] == "u***@example.com"
    assert known.json()["delivery_status"] == "queued"
    assert known.json()["expires_in"] == cfg.auth.otp_code_ttl_seconds
    assert known.json()["resend_after"] == cfg.auth.otp_resend_interval_seconds
    assert "set-cookie" not in known.headers and "set-cookie" not in unknown.headers
    assert letter.body["template"] == "auth.login_code"
    assert letter.body["to"] == account.email
    assert letter.body["collapse_key"] == f"auth.login_code:{account.email}"
    assert "created_at" in letter.body
    assert len(letter.code) == 6 and letter.code.isdigit()
    assert letter.message.message_id == letter.body["message_id"]
    assert letter.message.expiration is not None
    assert unknown.status_code == 404
    assert error_code(unknown) == "auth.email_not_registered"
    assert await mailbox.is_empty()


@pytest.mark.case(id="AUTH-REGISTER-001")
async def test_registration_creates_account_once_and_announces_it(
    app: FastAPI,
    client: AsyncClient,
    db: AsyncSession,
    mailbox: Mailbox,
    user_events: UserEvents,
) -> None:
    started = await start_registration(client, "Newcomer@Example.com")
    letter = await mailbox.next_letter()
    registered = await verify(client, started.json()["challenge_id"], letter.code)
    event = await user_events.next_event()
    again = await start_registration(client, "newcomer@example.com")
    async with client_with_cookies(app, {}) as other_device:
        signed_in = await sign_in(other_device, mailbox, "newcomer@example.com")

    user = registered.json()["user"]
    assert started.status_code == 202
    assert letter.body["template"] == "auth.register_code"
    assert registered.status_code == 200
    assert registered.json()["account_created"] is True
    assert user["email"] == "newcomer@example.com"
    assert {"access_token", "refresh_token"} <= set(client.cookies.keys())
    assert event.type == "user.registered"
    assert event.data == {
        "user_id": user["id"],
        "email": "newcomer@example.com",
        "source_version": 1,
    }
    assert again.status_code == 409
    assert error_code(again) == "auth.email_taken"
    assert signed_in.status_code == 200
    assert signed_in.json()["account_created"] is False
    assert signed_in.json()["user"]["id"] == user["id"]
    assert await db.scalar(select(func.count()).select_from(User)) == 1


@pytest.mark.case(id="AUTH-REGISTER-003")
@pytest.mark.parametrize("rollback", [False, True])
async def test_registration_failure_leaves_no_account_session_or_event(
    client: AsyncClient, mailbox: Mailbox, user_events: UserEvents, db: AsyncSession, rollback: bool
) -> None:
    started = await start_registration(client, "newcomer@example.com")
    cid = started.json()["challenge_id"]
    code = (await mailbox.next_letter()).code
    await (await container.get(OutboxPublisher)).check_events()
    if rollback:
        with patch.object(UnitOfWork, "commit", side_effect=DatabaseUnavailableError()):
            response = await verify(client, cid, code)
    else:
        # Даже прогретый exchange требует ответа RabbitMQ.
        with patch.object(aio_pika.Exchange, "declare", side_effect=TimeoutError):
            response = await verify(client, cid, code)
    assert response.status_code == 503
    assert error_code(response) == ("db.unavailable" if rollback else "events.unavailable")
    assert not client.cookies
    assert (await verify(client, cid, code)).status_code == 410
    assert await db.scalar(select(func.count()).select_from(User)) == 0
    assert await db.scalar(select(func.count()).select_from(Session)) == 0
    assert await db.scalar(select(func.count()).select_from(outbox)) == 0
    assert await user_events.is_empty()


@pytest.mark.case(id="AUTH-REGISTER-004")
async def test_login_verify_does_not_require_event_broker(
    client: AsyncClient, mailbox: Mailbox, account: Account
) -> None:
    started = await start_login(client, account.email)
    code = (await mailbox.next_letter()).code
    with patch.object(RabbitmqClient, "check_exchange", side_effect=RabbitmqUnavailableError()):
        response = await verify(client, started.json()["challenge_id"], code)
    assert response.status_code == 200
    assert response.json()["account_created"] is False


@pytest.mark.case(id="AUTH-REGISTER-002")
async def test_unconfirmed_registration_event_is_retried_after_commit(
    client: AsyncClient, db: AsyncSession, mailbox: Mailbox, user_events: UserEvents
) -> None:
    started = await start_registration(client, "newcomer@example.com")
    letter = await mailbox.next_letter()
    await user_events.detach()

    response = await verify(client, started.json()["challenge_id"], letter.code)

    assert response.status_code == 200
    assert "access_token" in client.cookies
    assert await db.scalar(select(func.count()).select_from(User)) == 1
    relay = await container.get(OutboxRelay)
    assert await relay.run_once() == 1
    pending = (await db.execute(select(outbox))).one()
    assert pending.delivered_at is None and pending.attempts == 1
    # Пропускаем ожидание backoff, проверяя реальную повторную доставку.
    await db.execute(update(outbox).values(available_at=func.now()))
    await db.commit()
    async with await aio_pika.connect(cfg.rabbitmq.url) as connection:
        channel = await connection.channel()
        exchange = await channel.get_exchange(cfg.events.exchange)
        queue = await channel.declare_queue(exclusive=True)
        await queue.bind(exchange, routing_key="user.*")
        events = UserEvents(connection, queue, relay)
        assert (await events.next_event()).message_id == pending.message_id
    assert await db.scalar(select(outbox.c.delivered_at)) is not None


@pytest.mark.case(id="AUTH-LOGIN-003")
async def test_wrong_code_counts_attempts_and_exhaustion_kills_challenge(
    client: AsyncClient, mailbox: Mailbox
) -> None:
    started = await start_registration(client, "user@example.com")
    challenge_id = started.json()["challenge_id"]
    code = (await mailbox.next_letter()).code
    wrong = "000000" if code != "000000" else "111111"

    left = []
    cache = await container.get(Redis)
    for index in range(cfg.auth.otp_max_attempts):
        if index == cfg.auth.otp_max_attempts - 1:
            # В старом формате вытеснение счётчика возвращало все попытки.
            await cache.expire(f"{cfg.cache.key_prefix}otp:{challenge_id}:attempts", 0)
        response = await verify(client, challenge_id, wrong)
        assert response.status_code == 401
        assert error_code(response) == "auth.otp_invalid"
        left.append(response.json()["error"]["details"]["attempts_left"])
    after = await verify(client, challenge_id, code)

    assert left == list(range(cfg.auth.otp_max_attempts - 1, -1, -1))
    assert after.status_code == 410
    assert error_code(after) == "auth.challenge_invalid"
    assert "access_token" not in client.cookies


@pytest.mark.case(id="AUTH-LOGIN-016")
async def test_lost_record_cannot_fall_back_to_legacy_challenge(
    client: AsyncClient, mailbox: Mailbox
) -> None:
    started = await start_registration(client, "user@example.com")
    cid = started.json()["challenge_id"]
    code = (await mailbox.next_letter()).code
    cache = await container.get(Redis)
    key = f"{cfg.cache.key_prefix}otp-v2:{cid}"
    raw = await cache.get(key)
    assert raw is not None
    attempts, snapshot = json.loads(raw)
    assert attempts == 0
    legacy = f"{cfg.cache.key_prefix}otp:{cid}"
    assert await cache.set(legacy, json.dumps(snapshot), ex=cfg.auth.otp_challenge_ttl_seconds)
    assert await cache.expire(key, 0)
    assert (await verify(client, cid, code)).status_code == 410
    resend = await client.post("/api/v1/auth/otp/resend", json={"challenge_id": cid})
    assert resend.status_code == 410
    assert not client.cookies
    assert await mailbox.is_empty()


@pytest.mark.case(id="AUTH-LOGIN-004")
async def test_code_works_once_and_only_until_it_expires(
    app: FastAPI, client: AsyncClient, mailbox: Mailbox
) -> None:
    started = await start_registration(client, "user@example.com")
    challenge_id = started.json()["challenge_id"]
    code = (await mailbox.next_letter()).code
    assert (await verify(client, challenge_id, code)).status_code == 200
    async with client_with_cookies(app, {}) as replay:
        repeated = await verify(replay, challenge_id, code)

    expiring = await start_login(client, "user@example.com")
    expiring_code = (await mailbox.next_letter()).code
    await shift_challenge(
        expiring.json()["challenge_id"], code_expires_at=datetime.now(UTC) - timedelta(seconds=1)
    )
    expired = await verify(client, expiring.json()["challenge_id"], expiring_code)

    assert repeated.status_code == 410
    assert error_code(repeated) == "auth.challenge_invalid"
    assert expired.status_code == 410
    assert error_code(expired) == "auth.otp_expired"


@pytest.mark.case(id="AUTH-LOGIN-005")
async def test_resend_respects_interval_and_replaces_code(
    client: AsyncClient, mailbox: Mailbox
) -> None:
    started = await start_registration(client, "user@example.com")
    challenge_id = started.json()["challenge_id"]
    old_code = (await mailbox.next_letter()).code
    wrong = "000000" if old_code != "000000" else "111111"
    assert (await verify(client, challenge_id, wrong)).status_code == 401

    too_early = await client.post("/api/v1/auth/otp/resend", json={"challenge_id": challenge_id})
    await shift_challenge(challenge_id, resend_available_at=datetime.now(UTC))
    resent = await client.post("/api/v1/auth/otp/resend", json={"challenge_id": challenge_id})
    new_code = (await mailbox.next_letter()).code
    invalid = old_code if old_code != new_code else wrong
    old = await verify(client, challenge_id, invalid)
    fresh = await verify(client, challenge_id, new_code)

    assert too_early.status_code == 429
    assert error_code(too_early) == "auth.otp_rate_limited"
    assert 0 < int(too_early.headers["retry-after"]) <= cfg.auth.otp_resend_interval_seconds
    assert resent.status_code == 202
    assert resent.json()["challenge_id"] == challenge_id
    assert old.status_code == 401
    assert old.json()["error"]["details"]["attempts_left"] == cfg.auth.otp_max_attempts - 1
    assert fresh.status_code == 200


@pytest.mark.case(id="AUTH-LOGIN-006")
async def test_letters_per_email_are_limited(
    client: AsyncClient, mailbox: Mailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cfg.auth, "otp_sends_per_email_per_hour", 2)

    accepted = [await start_registration(client, "user@example.com") for _ in range(2)]
    limited = await start_registration(client, "USER@example.com")
    other = await start_registration(client, "other@example.com")

    assert [response.status_code for response in accepted] == [202, 202]
    assert limited.status_code == 429
    assert error_code(limited) == "auth.otp_rate_limited"
    assert 0 < int(limited.headers["retry-after"]) <= 3600
    assert other.status_code == 202


@pytest.mark.case(id="AUTH-LOGIN-007")
async def test_unroutable_letter_is_503_and_leaves_no_challenge(
    client: AsyncClient, mailbox: Mailbox
) -> None:
    challenges = await container.get(OtpChallenges)
    await mailbox.detach()

    with patch.object(challenges, "save", wraps=challenges.save) as saved:
        response = await start_registration(client, "user@example.com")

    assert response.status_code == 503
    assert error_code(response) == "email.unavailable"
    saved.assert_awaited_once()
    assert saved.await_args is not None
    assert await challenges.get(saved.await_args.args[0].challenge_id) is None


@pytest.mark.case(id="AUTH-LOGIN-008")
async def test_parallel_registration_of_one_email_creates_one_account(
    app: FastAPI, db: AsyncSession, mailbox: Mailbox
) -> None:
    async with (
        client_with_cookies(app, {}) as first,
        client_with_cookies(app, {}) as second,
    ):
        first_started = await start_registration(first, "newcomer@example.com")
        first_code = (await mailbox.next_letter()).code
        second_started = await start_registration(second, "newcomer@example.com")
        second_code = (await mailbox.next_letter()).code

        responses = await asyncio.gather(
            verify(first, first_started.json()["challenge_id"], first_code),
            verify(second, second_started.json()["challenge_id"], second_code),
        )

    assert sorted(response.status_code for response in responses) == [200, 409]
    assert {error_code(r) for r in responses if r.status_code == 409} == {"auth.email_taken"}
    assert await db.scalar(select(func.count()).select_from(User)) == 1


@pytest.mark.case(id="AUTH-LOGIN-009")
async def test_code_and_challenge_never_reach_logs(
    client: AsyncClient, mailbox: Mailbox, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="src")

    started = await start_registration(client, "user@example.com")
    challenge_id = started.json()["challenge_id"]
    code = (await mailbox.next_letter()).code
    await verify(client, challenge_id, "000000" if code != "000000" else "111111")
    signed_in = await verify(client, challenge_id, code)

    assert signed_in.status_code == 200
    logged = " ".join(f"{record.getMessage()} {record.__dict__}" for record in caplog.records)
    assert challenge_id not in logged
    assert f"'{code}'" not in logged and f'"{code}"' not in logged
    assert any(record.message == "Пользователь зарегистрировался" for record in caplog.records)
