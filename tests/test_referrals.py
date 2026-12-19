from __future__ import annotations

import unittest

from vpnshop.referrals import calculate_reseller_commission, normalize_iranian_iban, referral_from_start_payload


class ReferralTests(unittest.TestCase):
    def test_referral_payload_requires_exact_code_shape(self) -> None:
        self.assertEqual(referral_from_start_payload("ref_a1b2c3d4e5"), "A1B2C3D4E5")
        self.assertIsNone(referral_from_start_payload("ref_A1B2C3D4E5_extra"))

    def test_iranian_iban_format_and_checksum(self) -> None:
        account = "0000000000000000000000"
        remainder = int(account + "182700") % 97
        check_digits = 98 - remainder
        iban = f"IR{check_digits:02d}{account}"
        self.assertEqual(normalize_iranian_iban(f"{iban[:6]} {iban[6:]}").replace(" ", ""), iban)
        with self.assertRaises(ValueError):
            normalize_iranian_iban("IR00000000000000000000000000")
        with self.assertRaises(ValueError):
            normalize_iranian_iban("IR00" + "0" * 22)

    def test_commission_uses_snapshotted_percent_of_final_amount(self) -> None:
        self.assertEqual(calculate_reseller_commission(99_000, 10), 9_900)
        self.assertEqual(calculate_reseller_commission(99_000, 0), 0)
        with self.assertRaises(ValueError):
            calculate_reseller_commission(10_000, 91)


if __name__ == "__main__":
    unittest.main()
