import math
from datetime import UTC, datetime


def mask_email(email: str) -> str:
    local, _, domain = email.partition("@")
    return f"{local[0]}***@{domain}"


def seconds_until(moment: datetime) -> int:
    return math.ceil((moment - datetime.now(UTC)).total_seconds())
