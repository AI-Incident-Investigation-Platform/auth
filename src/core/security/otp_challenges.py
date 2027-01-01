import hashlib
import json
from datetime import datetime
from uuid import UUID

from src.core.cache.service import CacheService
from src.core.config import cfg
from src.core.security.dto import OtpChallenge
from src.core.security.enums import OtpPurpose


class OtpChallenges:
    """Challenge кода из письма в кэше: живёт не дольше otp_challenge_ttl_seconds.

    Запись [число ошибок, снимок выпуска] имеет один TTL. Скрипты сравнивают
    только снимок: параллельные ошибки должны суммироваться в том же выпуске.
    Ожидание подтверждения RabbitMQ не удерживает блокировку Dragonfly.
    """

    def __init__(self, cache: CacheService) -> None:
        self._cache = cache

    async def _transition(
        self, script: str, keys: list[str], expected: OtpChallenge | None, *args: str | int
    ) -> int:
        return await self._cache.evaluate(
            """
            local raw = redis.call('GET', KEYS[1])
            local attempts = 0
            if raw then
                local count, snapshot = string.match(raw, '^%[(%d+), *(.+)%]$')
                if snapshot ~= ARGV[1] then return 0 end
                attempts = tonumber(count)
            elseif ARGV[1] ~= '' then
                return 0
            end
            local function record(count, snapshot)
                return '[' .. count .. ', ' .. snapshot .. ']'
            end
            """
            + script,
            keys,
            self._dump(expected) if expected else "",
            *args,
        )

    async def save(
        self, challenge: OtpChallenge, previous: OtpChallenge | None = None
    ) -> int | None:
        """Резервирует письма и меняет код вместе со сбросом попыток.

        Returns:
            Число прежних попыток для компенсации, отрицательный Retry-After
            при отказе квоты или None при смене снимка.
        """
        keys = [self._key(challenge.challenge_id)]
        for address in (challenge.email, challenge.new_email):
            if address is not None:
                digest = hashlib.sha256(address.encode()).hexdigest()
                keys.append(f"{cfg.cache.key_prefix}otp-sends:{digest}")
        result = await self._transition(
            """
            for i = 2, #KEYS do
                if tonumber(redis.call('GET', KEYS[i]) or '0') >= tonumber(ARGV[4]) then
                    return -math.max(1, redis.call('TTL', KEYS[i]))
                end
            end
            for i = 2, #KEYS do
                if redis.call('INCR', KEYS[i]) == 1 then
                    redis.call('EXPIRE', KEYS[i], ARGV[5])
                end
            end
            local issued = record(0, ARGV[2])
            if raw then
                redis.call('SET', KEYS[1], issued, 'KEEPTTL')
            else
                redis.call('SET', KEYS[1], issued, 'EX', ARGV[3])
            end
            return attempts + 1
            """,
            keys,
            previous,
            self._dump(challenge),
            cfg.auth.otp_challenge_ttl_seconds,
            cfg.auth.otp_sends_per_email_per_hour,
            cfg.auth.otp_sends_quota_window_seconds,
        )
        if result == 0:
            return None
        return result - 1 if result > 0 else result

    async def get(self, challenge_id: str) -> OtpChallenge | None:
        raw = await self._cache.get_value(self._key(challenge_id))
        return self._load(challenge_id, raw) if raw is not None else None

    async def compensate(
        self, issued: OtpChallenge, previous: OtpChallenge | None, attempts: int
    ) -> None:
        """При отказе публикации не воскрешает погашенный код и не трогает новый.

        Попытки до повтора и во время публикации складываются при откате.
        Квота писем остаётся потраченной: подтверждение могло потеряться.
        """
        await self._transition(
            """
            local ttl = redis.call('PTTL', KEYS[1])
            local used = tonumber(ARGV[3]) + attempts
            if ARGV[2] == '' or ttl <= 0 or used >= tonumber(ARGV[4]) then
                return redis.call('DEL', KEYS[1])
            end
            redis.call('SET', KEYS[1], record(used, ARGV[2]), 'KEEPTTL')
            return 1
            """,
            [self._key(issued.challenge_id)],
            issued,
            self._dump(previous) if previous else "",
            attempts,
            cfg.auth.otp_max_attempts,
        )

    async def attempt(self, challenge: OtpChallenge, valid: bool) -> int:
        """Номер попытки, 0 при смене снимка, -1 при истечении кода."""
        return await self._transition(
            """
            local now = redis.call('TIME')
            local expired = now[1] * 1000000 + now[2] >= tonumber(ARGV[2])
            attempts = attempts + 1
            if (not expired and ARGV[3] == '1') or attempts >= tonumber(ARGV[4]) then
                redis.call('DEL', KEYS[1])
            else
                redis.call('SET', KEYS[1], record(attempts, ARGV[1]), 'KEEPTTL')
            end
            if expired then return -1 end
            return attempts
            """,
            [self._key(challenge.challenge_id)],
            challenge,
            int(challenge.code_expires_at.timestamp() * 1_000_000),
            int(valid),
            cfg.auth.otp_max_attempts,
        )

    @staticmethod
    def _key(challenge_id: str) -> str:
        return f"{cfg.cache.key_prefix}otp-v2:{challenge_id}"

    @staticmethod
    def _dump(challenge: OtpChallenge) -> str:
        return json.dumps(
            {
                "purpose": challenge.purpose.value,
                "email": challenge.email,
                "code_digest": challenge.code_digest,
                "code_expires_at": challenge.code_expires_at.isoformat(),
                "resend_available_at": challenge.resend_available_at.isoformat(),
                "resends": challenge.resends,
                "user_id": str(challenge.user_id) if challenge.user_id else None,
                "new_email": challenge.new_email,
                "new_code_digest": challenge.new_code_digest,
                **({"session_id": str(challenge.session_id)} if challenge.session_id else {}),
                **({"email_version": challenge.email_version} if challenge.email_version else {}),
            }
        )

    @staticmethod
    def _load(challenge_id: str, raw: str) -> OtpChallenge | None:
        record = json.loads(raw)
        if not isinstance(record, list) or len(record) != 2:
            return None
        attempts, data = record
        if type(attempts) is not int or not 0 <= attempts < cfg.auth.otp_max_attempts:
            return None
        if not isinstance(data, dict):
            return None
        user_id = data.get("user_id")
        session_id = data.get("session_id")
        return OtpChallenge(
            challenge_id=challenge_id,
            purpose=OtpPurpose(data["purpose"]),
            email=str(data["email"]),
            code_digest=str(data["code_digest"]),
            code_expires_at=datetime.fromisoformat(data["code_expires_at"]),
            resend_available_at=datetime.fromisoformat(data["resend_available_at"]),
            resends=int(data["resends"]),
            user_id=UUID(user_id) if user_id else None,
            session_id=UUID(session_id) if session_id else None,
            email_version=data.get("email_version"),
            new_email=data.get("new_email"),
            new_code_digest=data.get("new_code_digest"),
        )
