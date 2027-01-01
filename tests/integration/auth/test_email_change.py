import asyncio
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import UUID

import aio_pika
import pytest
from aiip_kit.messaging.message import MessageV1
from aiip_kit.outbox.relay import OutboxRelay
from fastapi import FastAPI
from httpx import AsyncClient, Response
from redis.asyncio import Redis
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import cfg
from src.core.db.exc import DatabaseUnavailableError
from src.core.db.models import User, outbox
from src.core.db.repositories.user import UserRepository
from src.core.db.uow import UnitOfWork
from src.core.rabbitmq.client import RabbitmqClient
from src.core.rabbitmq.exc import RabbitmqUnavailableError
from src.main import container
from tests.support.auth import (
    Account,
    Letter,
    Mailbox,
    UserEvents,
    client_with_cookies,
    error_code,
    register,
    sign_in,
    start_login,
    verify,
)


async def start_change(client: AsyncClient, new_email: str) -> Response:
    return await client.post("/api/v1/auth/email/change", json={"new_email": new_email})


async def confirm_change(
    client: AsyncClient, challenge_id: str, code: str, new_code: str
) -> Response:
    return await client.post(
        "/api/v1/auth/email/change/verify",
        json={"challenge_id": challenge_id, "code": code, "new_code": new_code},
    )


async def letters_by_template(mailbox: Mailbox, count: int) -> dict[str, Letter]:
    letters = [await mailbox.next_letter() for _ in range(count)]
    return {str(letter.body["template"]): letter for letter in letters}


def other_code(code: str) -> str:
    return "000000" if code != "000000" else "111111"


async def resend_change(client: AsyncClient, cid: str) -> Response:
    cache = await container.get(Redis)
    key = f"{cfg.cache.key_prefix}otp-v2:{cid}"
    raw = await cache.get(key)
    assert raw is not None
    attempts, data = json.loads(raw)
    data["resend_available_at"] = datetime.now(UTC).isoformat()
    assert await cache.set(key, json.dumps([attempts, data]), xx=True, keepttl=True)
    return await client.post("/api/v1/auth/otp/resend", json={"challenge_id": cid})


@pytest.mark.case(id="AUTH-EMAIL-008")
async def test_second_letter_failure_preserves_previous_pair(
    client: AsyncClient, account: Account, mailbox: Mailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = await start_change(client, "new@example.com")
    cid = started.json()["challenge_id"]
    letters = await letters_by_template(mailbox, 2)
    code = letters["auth.email_change_current_code"].code
    new_code = letters["auth.email_change_new_code"].code
    assert (await confirm_change(client, cid, code, other_code(new_code))).status_code == 401
    publish = RabbitmqClient.publish
    sent = 0

    async def fail_second(
        self: RabbitmqClient,
        exchange: str,
        exchange_type: aio_pika.ExchangeType,
        message: aio_pika.Message,
        routing_key: str,
    ) -> None:
        nonlocal sent
        if sent:
            raise RabbitmqUnavailableError
        await publish(self, exchange, exchange_type, message, routing_key)
        sent += 1

    with monkeypatch.context() as patch:
        patch.setattr(RabbitmqClient, "publish", fail_second)
        failed = await resend_change(client, cid)
    assert failed.status_code == 503
    assert (await mailbox.next_letter()).body["to"] == account.email
    assert await mailbox.is_empty()
    retry = await confirm_change(client, cid, code, other_code(new_code))
    assert retry.json()["error"]["details"]["attempts_left"] == cfg.auth.otp_max_attempts - 2
    assert (await confirm_change(client, cid, code, new_code)).status_code == 200


@pytest.mark.case(id="AUTH-EMAIL-004")
@pytest.mark.parametrize("resend", [False, True])
async def test_change_is_bound_to_initiating_session(
    app: FastAPI,
    client: AsyncClient,
    account: Account,
    mailbox: Mailbox,
    user_events: UserEvents,
    resend: bool,
) -> None:
    await user_events.next_event()
    async with client_with_cookies(app, {}) as sibling:
        assert (await sign_in(sibling, mailbox, account.email)).status_code == 200
        started = await start_change(client, "new@example.com")
        letters = await letters_by_template(mailbox, 2)
        if resend:
            sent = await resend_change(client, started.json()["challenge_id"])
            assert sent.status_code == 202
            letters = await letters_by_template(mailbox, 2)
        pair = (
            started.json()["challenge_id"],
            letters["auth.email_change_current_code"].code,
            letters["auth.email_change_new_code"].code,
        )
        foreign = await confirm_change(sibling, *pair)
        assert foreign.status_code == 410
        assert error_code(foreign) == "auth.challenge_invalid"
        assert (await client.get("/api/v1/auth/me")).json()["email"] == account.email
        assert await mailbox.is_empty()
        assert (await confirm_change(client, *pair)).status_code == 200
        assert (await confirm_change(client, *pair)).status_code == 410
        assert (await sibling.get("/api/v1/auth/me")).status_code == 401
        assert (await sibling.post("/api/v1/auth/refresh")).status_code == 401
    assert (await client.post("/api/v1/auth/refresh")).status_code == 204
    assert (await client.get("/api/v1/auth/me")).json()["email"] == "new@example.com"
    assert (await user_events.next_event()).aggregate_version == 2
    assert await user_events.is_empty()


@pytest.mark.case(id="AUTH-EMAIL-006")
@pytest.mark.parametrize("missing", ["session_id", "email_version"])
async def test_unbound_change_cannot_be_claimed(
    client: AsyncClient, account: Account, mailbox: Mailbox, missing: str
) -> None:
    started = await start_change(client, "new@example.com")
    letters = await letters_by_template(mailbox, 2)
    cid = started.json()["challenge_id"]
    cache = await container.get(Redis)
    key = f"{cfg.cache.key_prefix}otp-v2:{cid}"
    raw = await cache.get(key)
    assert raw is not None
    attempts, data = json.loads(raw)
    data.pop(missing, None)
    assert await cache.set(key, json.dumps([attempts, data]), xx=True, keepttl=True)
    result = await confirm_change(
        client,
        cid,
        letters["auth.email_change_current_code"].code,
        letters["auth.email_change_new_code"].code,
    )
    assert result.status_code == 410
    assert error_code(result) == "auth.challenge_invalid"
    assert (await client.get("/api/v1/auth/me")).json()["email"] == account.email
    assert await mailbox.is_empty()


@pytest.mark.case(id="AUTH-EMAIL-009")
@pytest.mark.parametrize("resend", [False, True])
async def test_change_does_not_survive_return_to_original_address(
    client: AsyncClient,
    account: Account,
    mailbox: Mailbox,
    user_events: UserEvents,
    db: AsyncSession,
    resend: bool,
) -> None:
    await user_events.next_event()
    initial = await start_change(client, "stale@example.com")
    cid = initial.json()["challenge_id"]
    old = await letters_by_template(mailbox, 2)
    for version, address in enumerate(("middle@example.com", account.email), start=2):
        started = await start_change(client, address)
        letters = await letters_by_template(mailbox, 2)
        confirmed = await confirm_change(
            client,
            started.json()["challenge_id"],
            letters["auth.email_change_current_code"].code,
            letters["auth.email_change_new_code"].code,
        )
        assert confirmed.status_code == 200
        assert (await user_events.next_event()).aggregate_version == version
        assert (await mailbox.next_letter()).body["data"]["template"] == "auth.email_changed"
    if resend:
        assert (await resend_change(client, cid)).status_code == 202
        old = await letters_by_template(mailbox, 2)
    rejected = await confirm_change(
        client,
        cid,
        old["auth.email_change_current_code"].code,
        old["auth.email_change_new_code"].code,
    )
    assert rejected.status_code == 410
    assert error_code(rejected) == "auth.challenge_invalid"
    assert (await client.get("/api/v1/auth/me")).json()["email"] == account.email
    assert await db.scalar(select(User.email_source_version)) == 3
    assert await db.scalar(select(func.count()).select_from(outbox)) == 5
    assert await mailbox.is_empty()
    assert await user_events.is_empty()


@pytest.mark.case(id="AUTH-EMAIL-007")
async def test_login_code_does_not_follow_reassigned_address(
    app: FastAPI, client: AsyncClient, account: Account, mailbox: Mailbox
) -> None:
    started = await start_login(client, account.email)
    old_code = (await mailbox.next_letter()).code
    change = await start_change(client, "new@example.com")
    letters = await letters_by_template(mailbox, 2)
    changed = await confirm_change(
        client,
        change.json()["challenge_id"],
        letters["auth.email_change_current_code"].code,
        letters["auth.email_change_new_code"].code,
    )
    assert changed.status_code == 200
    assert await mailbox.is_empty()
    async with client_with_cookies(app, {}) as replacement:
        assert (await register(replacement, mailbox, account.email)).status_code == 200
    async with client_with_cookies(app, {}) as late:
        response = await verify(late, started.json()["challenge_id"], old_code)
        assert response.status_code == 410
        assert error_code(response) == "auth.challenge_invalid"
        assert not late.cookies


@pytest.mark.case(id="AUTH-EMAIL-005")
@pytest.mark.parametrize("login_first", [True, False])
async def test_login_and_change_serialize_on_account(
    app: FastAPI,
    client: AsyncClient,
    account: Account,
    mailbox: Mailbox,
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    login_first: bool,
) -> None:
    login = await start_login(client, account.email)
    code = (await mailbox.next_letter()).code
    started = await start_change(client, "new@example.com")
    letters = await letters_by_template(mailbox, 2)
    locked = asyncio.Event()
    follower_started = asyncio.Event()
    release = asyncio.Event()
    pids: list[int] = []
    original_login = UserRepository.lock_for_login
    original_lock = UserRepository.get_for_update

    async def identify(repo: UserRepository) -> None:
        pid = await repo._session.scalar(text("SELECT pg_backend_pid()"))
        assert isinstance(pid, int)
        pids.append(pid)
        if len(pids) == 2:
            follower_started.set()

    async def lock_login(self: UserRepository, email: str) -> User | None:
        await identify(self)
        user = await original_login(self, email)
        if login_first:
            locked.set()
            await release.wait()
        return user

    async def lock_user(self: UserRepository, user_id: UUID) -> User | None:
        await identify(self)
        user = await original_lock(self, user_id)
        if not login_first:
            locked.set()
            await release.wait()
        return user

    monkeypatch.setattr(UserRepository, "lock_for_login", lock_login)
    monkeypatch.setattr(UserRepository, "get_for_update", lock_user)
    async with (
        client_with_cookies(app, {}) as sibling,
        asyncio.timeout(10),
        asyncio.TaskGroup() as tasks,
    ):

        async def change() -> Response:
            return await confirm_change(
                client,
                started.json()["challenge_id"],
                letters["auth.email_change_current_code"].code,
                letters["auth.email_change_new_code"].code,
            )

        async def sign_in_again() -> Response:
            return await verify(sibling, login.json()["challenge_id"], code)

        first, second = (sign_in_again, change) if login_first else (change, sign_in_again)
        leader = tasks.create_task(first())
        await locked.wait()
        follower = tasks.create_task(second())
        await follower_started.wait()
        holder, waiter = pids
        assert holder != waiter
        blocked = text("SELECT :holder = ANY(pg_blocking_pids(:waiter))")
        while not await db.scalar(blocked, {"holder": holder, "waiter": waiter}):
            # Пауза между проверками лишь ограничивает частоту запросов к наблюдателю.
            done, _ = await asyncio.wait({follower}, timeout=0.01)
            assert not done, "Второй запрос завершился без ожидания первого"
        release.set()
        results = await asyncio.gather(leader, follower)
        signed, changed = results if login_first else results[::-1]
        access = await sibling.get("/api/v1/auth/me")
        refresh = await sibling.post("/api/v1/auth/refresh")
    assert changed.status_code == 200
    assert signed.status_code == (200 if login_first else 404)
    assert access.status_code == refresh.status_code == 401
    assert (await client.get("/api/v1/auth/me")).json()["email"] == "new@example.com"


@pytest.mark.case(id="AUTH-EMAIL-001")
async def test_email_change_needs_both_codes_and_closes_other_sessions(
    app: FastAPI,
    client: AsyncClient,
    account: Account,
    mailbox: Mailbox,
    user_events: UserEvents,
) -> None:
    registered = await user_events.next_event()
    async with client_with_cookies(app, {}) as other_device:
        assert (await sign_in(other_device, mailbox, account.email)).status_code == 200

        started = await start_change(client, "New@Example.com")
        letters = await letters_by_template(mailbox, 2)
        current = letters["auth.email_change_current_code"]
        new = letters["auth.email_change_new_code"]
        confirmed = await confirm_change(
            client, started.json()["challenge_id"], current.code, new.code
        )
        event = await user_events.next_event()
        notice = await mailbox.next_message()
        other_refresh = await other_device.post("/api/v1/auth/refresh")

    assert started.status_code == 202
    assert started.json()["masked_email"] == "u***@example.com"
    assert started.json()["masked_new_email"] == "n***@example.com"
    assert current.body["to"] == account.email
    assert current.body["params"]["new_email"] == "new@example.com"
    assert new.body["to"] == "new@example.com"
    assert confirmed.status_code == 200
    assert confirmed.json()["email"] == "new@example.com"
    assert event.type == "user.email_changed"
    assert event.data == {
        "user_id": registered.data["user_id"],
        "email": "new@example.com",
        "source_version": 2,
    }
    assert event.aggregate_version == 2
    command = MessageV1.model_validate_json(notice.body)
    assert command.kind == "command" and command.type == "letter.send"
    assert notice.routing_key == cfg.email.transactional_routing_key
    assert notice.exchange == cfg.email.exchange
    assert notice.message_id == str(command.message_id) == command.data["message_id"]
    assert command.expires_at == command.occurred_at + timedelta(
        seconds=cfg.auth.email_changed_letter_ttl_seconds
    )
    assert datetime.fromisoformat(command.data["expires_at"]) == command.expires_at
    assert datetime.fromisoformat(command.data["created_at"]) == command.occurred_at
    assert command.data["template"] == "auth.email_changed"
    assert command.data["to"] == account.email
    assert command.data["params"] == {"new_email": "new@example.com"}
    assert command.data["locale"] == cfg.email.locale
    assert other_refresh.status_code == 401
    assert (await client.get("/api/v1/auth/me")).json()["email"] == "new@example.com"
    assert (await start_login(client, account.email)).status_code == 404
    assert (await start_login(client, "new@example.com")).status_code == 202


@pytest.mark.case(id="AUTH-EMAIL-010")
@pytest.mark.parametrize("rollback", [False, True])
async def test_notice_is_atomic_and_retries_with_original_identity(
    client: AsyncClient,
    account: Account,
    mailbox: Mailbox,
    user_events: UserEvents,
    db: AsyncSession,
    rollback: bool,
) -> None:
    await user_events.next_event()
    started = await start_change(client, "new@example.com")
    letters = await letters_by_template(mailbox, 2)
    pair = (
        started.json()["challenge_id"],
        letters["auth.email_change_current_code"].code,
        letters["auth.email_change_new_code"].code,
    )
    if rollback:
        with patch.object(UnitOfWork, "commit", side_effect=DatabaseUnavailableError()):
            response = await confirm_change(client, *pair)
        assert response.status_code == 503
        assert await db.scalar(select(User.email)) == account.email
        assert await db.scalar(select(func.count()).select_from(outbox)) == 1
        assert await mailbox.is_empty()
        assert await user_events.is_empty()
        return

    assert (await confirm_change(client, *pair)).status_code == 200
    assert await mailbox.is_empty()
    assert await db.scalar(select(User.email)) == "new@example.com"
    assert await db.scalar(select(func.count()).select_from(outbox)) == 3
    publish = RabbitmqClient.publish

    async def lose_confirm(
        self: RabbitmqClient,
        exchange: str,
        exchange_type: aio_pika.ExchangeType,
        message: aio_pika.Message,
        routing_key: str,
    ) -> None:
        await publish(self, exchange, exchange_type, message, routing_key)
        raise RabbitmqUnavailableError()

    relay = await container.get(OutboxRelay)
    with patch.object(RabbitmqClient, "publish", lose_confirm):
        assert await relay.run_once() == 1
        assert await relay.run_once() == 1
    first = await mailbox.next_message()
    pending = (await db.execute(select(outbox).where(outbox.c.delivered_at.is_(None)))).one()
    assert pending.parked_at is None and pending.attempts == 1
    assert first.message_id == str(pending.message_id)
    await db.execute(
        update(outbox)
        .where(outbox.c.message_id == pending.message_id)
        .values(available_at=func.now())
    )
    await db.commit()
    assert await relay.run_once() == 1
    second = await mailbox.next_message()
    assert second.message_id == first.message_id
    assert second.body == first.body
    assert isinstance(second.expiration, (int, float))
    assert isinstance(first.expiration, (int, float))
    assert 0 < second.expiration <= first.expiration <= cfg.auth.email_changed_letter_ttl_seconds
    assert await db.scalar(select(func.count()).where(outbox.c.delivered_at.is_(None))) == 0


@pytest.mark.case(id="AUTH-EMAIL-002")
async def test_email_change_codes_are_not_interchangeable(
    app: FastAPI, client: AsyncClient, account: Account, mailbox: Mailbox
) -> None:
    started = await start_change(client, "new@example.com")
    challenge_id = started.json()["challenge_id"]
    letters = await letters_by_template(mailbox, 2)
    code = letters["auth.email_change_current_code"].code
    new_code = letters["auth.email_change_new_code"].code

    swapped = await confirm_change(client, challenge_id, new_code, code)
    one_wrong = await confirm_change(client, challenge_id, code, other_code(new_code))
    as_login = await client.post(
        "/api/v1/auth/otp/verify", json={"challenge_id": challenge_id, "code": code}
    )
    async with client_with_cookies(app, {}) as stranger:
        assert (await register(stranger, mailbox, "stranger@example.com")).status_code == 200
        foreign = await confirm_change(stranger, challenge_id, code, new_code)
    confirmed = await confirm_change(client, challenge_id, code, new_code)

    assert swapped.status_code == one_wrong.status_code == 401
    assert error_code(swapped) == error_code(one_wrong) == "auth.otp_invalid"
    assert as_login.status_code == foreign.status_code == 410
    assert error_code(as_login) == error_code(foreign) == "auth.challenge_invalid"
    assert confirmed.status_code == 200


@pytest.mark.case(id="AUTH-EMAIL-003")
async def test_email_change_rejects_taken_same_and_anonymous(
    app: FastAPI, client: AsyncClient, account: Account, mailbox: Mailbox
) -> None:
    async with client_with_cookies(app, {}) as other:
        assert (await register(other, mailbox, "taken@example.com")).status_code == 200

    taken = await start_change(client, "taken@example.com")
    same = await start_change(client, account.email.upper())
    async with client_with_cookies(app, {}) as anonymous:
        unauthenticated = await start_change(anonymous, "new@example.com")

    assert taken.status_code == 409
    assert error_code(taken) == "auth.email_taken"
    assert same.status_code == 422
    assert error_code(same) == "auth.email_unchanged"
    assert unauthenticated.status_code == 401
    assert await mailbox.is_empty()
