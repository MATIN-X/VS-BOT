from __future__ import annotations

from collections.abc import Iterable


MAX_VOLUME_GB = 1_000_000
MAX_RATE_TOMAN = 1_000_000_000
MAX_ORDER_TOMAN = 9_000_000_000_000_000_000
MAX_TIERS = 50


def normalize_tiers(tiers: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    normalized = list(tiers)
    if not normalized or len(normalized) > MAX_TIERS:
        raise ValueError("tier_count")
    seen: set[int] = set()
    for min_gb, rate_toman in normalized:
        if type(min_gb) is not int or not 1 <= min_gb <= MAX_VOLUME_GB:
            raise ValueError("tier_volume")
        if type(rate_toman) is not int or not 1 <= rate_toman <= MAX_RATE_TOMAN:
            raise ValueError("tier_rate")
        if min_gb in seen:
            raise ValueError("tier_duplicate")
        seen.add(min_gb)
    normalized.sort(key=lambda item: item[0])
    if normalized[0][0] != 1:
        raise ValueError("tier_first_must_be_one")
    return normalized


def calculate_volume_price(
    volume_gb: int, tiers: Iterable[tuple[int, int]]
) -> tuple[int, int]:
    if type(volume_gb) is not int or not 1 <= volume_gb <= MAX_VOLUME_GB:
        raise ValueError("volume")
    normalized = normalize_tiers(tiers)
    applicable = [tier for tier in normalized if tier[0] <= volume_gb]
    if not applicable:
        raise ValueError("tier_missing")
    rate_toman = applicable[-1][1]
    amount_toman = rate_toman * volume_gb
    if amount_toman > MAX_ORDER_TOMAN:
        raise ValueError("amount_overflow")
    return rate_toman, amount_toman


def calculate_reseller_discount(amount_toman: int, discount_percent: int) -> int:
    if type(amount_toman) is not int or amount_toman < 1:
        raise ValueError("amount")
    if type(discount_percent) is not int or not 1 <= discount_percent <= 90:
        raise ValueError("reseller_discount")
    if amount_toman == 1:
        return 0
    return min(amount_toman - 1, max(1, (amount_toman * discount_percent) // 100))


def parse_tier_lines(text: str) -> list[tuple[int, int]]:
    tiers: list[tuple[int, int]] = []
    digit_translation = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
    for line in text.splitlines():
        stripped = line.translate(digit_translation).strip()
        if not stripped:
            continue
        parts = stripped.replace(":", " ").replace("٬", "").replace(",", " ").split()
        if len(parts) != 2 or not all(part.isdigit() for part in parts):
            raise ValueError("tier_format")
        tiers.append((int(parts[0]), int(parts[1])))
    return normalize_tiers(tiers)
