from __future__ import annotations

import re


_START_REFERRAL = re.compile(r"^ref_([A-Z0-9]{10})$", re.IGNORECASE)
_IRANIAN_IBAN = re.compile(r"^IR[0-9]{24}$")


def referral_from_start_payload(payload: str) -> str | None:
    match = _START_REFERRAL.fullmatch(payload.strip())
    return match.group(1).upper() if match else None


def normalize_iranian_iban(value: str) -> str:
    iban = re.sub(r"[\s-]", "", value).upper()
    if not _IRANIAN_IBAN.fullmatch(iban):
        raise ValueError("iban_format")
    rearranged = iban[4:] + "1827" + iban[2:4]
    remainder = 0
    for digit in rearranged:
        remainder = (remainder * 10 + int(digit)) % 97
    if remainder != 1:
        raise ValueError("iban_checksum")
    return iban


def calculate_reseller_commission(amount_toman: int, commission_percent: int) -> int:
    if type(amount_toman) is not int or amount_toman < 1:
        raise ValueError("amount")
    if type(commission_percent) is not int or not 0 <= commission_percent <= 90:
        raise ValueError("commission_percent")
    return (amount_toman * commission_percent) // 100
