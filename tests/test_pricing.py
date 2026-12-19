import unittest

from vpnshop.pricing import calculate_reseller_discount, calculate_volume_price, normalize_tiers, parse_tier_lines


class VolumePricingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tiers = [(1, 7000), (51, 6000), (101, 5000)]

    def test_selected_tier_rate_applies_to_entire_volume(self) -> None:
        self.assertEqual(calculate_volume_price(50, self.tiers), (7000, 350000))
        self.assertEqual(calculate_volume_price(51, self.tiers), (6000, 306000))
        self.assertEqual(calculate_volume_price(100, self.tiers), (6000, 600000))
        self.assertEqual(calculate_volume_price(101, self.tiers), (5000, 505000))

    def test_tiers_are_sorted_and_persian_digits_are_accepted(self) -> None:
        self.assertEqual(normalize_tiers([(51, 6000), (1, 7000)]), [(1, 7000), (51, 6000)])
        self.assertEqual(parse_tier_lines("۱ ۷۰۰۰\n۵۱ ۶۰۰۰"), [(1, 7000), (51, 6000)])

    def test_invalid_tier_sets_are_rejected(self) -> None:
        invalid_sets = [
            [],
            [(2, 7000)],
            [(1, 7000), (1, 6000)],
            [(1.5, 7000)],
            [(1, True)],
            [(1, 0)],
            [(1, 1_000_000_001)],
        ]
        for tiers in invalid_sets:
            with self.subTest(tiers=tiers), self.assertRaises(ValueError):
                normalize_tiers(tiers)

    def test_volume_bounds_and_malformed_input_are_rejected(self) -> None:
        for volume in (0, -1, 1_000_001, True, 1.5):
            with self.subTest(volume=volume), self.assertRaises(ValueError):
                calculate_volume_price(volume, self.tiers)
        for text in ("", "1 7000 30", "1,000 7000", "1 abc"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_tier_lines(text)


class ResellerDiscountTests(unittest.TestCase):
    def test_percent_discount_is_capped_below_full_order_amount(self) -> None:
        self.assertEqual(calculate_reseller_discount(100_000, 10), 10_000)
        self.assertEqual(calculate_reseller_discount(3, 90), 2)
        self.assertEqual(calculate_reseller_discount(1, 90), 0)

    def test_invalid_reseller_discount_is_rejected(self) -> None:
        for amount, percent in ((0, 10), (100, 0), (100, 91), (True, 10), (100, True)):
            with self.subTest(amount=amount, percent=percent), self.assertRaises(ValueError):
                calculate_reseller_discount(amount, percent)


if __name__ == "__main__":
    unittest.main()
