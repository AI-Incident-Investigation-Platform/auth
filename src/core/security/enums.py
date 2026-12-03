from enum import StrEnum


class OtpPurpose(StrEnum):
    """Зачем выдан код: от этого зависят письмо и ручка, которая его принимает."""

    LOGIN = "login"
    REGISTER = "register"
    EMAIL_CHANGE = "email_change"
