import tempfile
import unittest
from pathlib import Path

from vpnshop.db import Database


class VolumeOrderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp_dir.name) / "shop.sqlite3")
        await self.db.initialize()

    async def asyncTearDown(self) -> None:
        self.temp_dir.cleanup()

    async def _make_plan(self) -> int:
        return await self.db.add_volume_plan(
            "پلن حجمی",
            "تعرفه نمونه",
            actor_id=9001,
            provider_key="rebecca",
            duration_days=30,
            tiers=[(1, 7000), (51, 6000)],
        )

    async def _verified_user(self, user_id: int, username: str | None = None) -> None:
        await self.db.upsert_user(user_id, username)
        await self.db.save_verified_phone(user_id, "encrypted-test-phone")

    async def test_order_keeps_chosen_volume_rate_and_panel_limit(self) -> None:
        plan_id = await self._make_plan()
        user_id = 123456
        await self._verified_user(user_id, "buyer")

        status, order = await self.db.create_order(user_id, plan_id, 20, requested_gb=51)
        self.assertEqual(status, "created")
        self.assertIsNotNone(order)
        assert order is not None
        self.assertEqual(order["amount_toman"], 306000)
        self.assertEqual(order["price_per_gb_toman"], 6000)
        self.assertEqual(order["requested_gb"], 51)

        order_id = int(order["id"])
        self.assertEqual(await self.db.submit_receipt(order_id, user_id, "text", "receipt"), "submitted")
        await self.db.set_volume_plan_tiers(plan_id, [(1, 8000)], actor_id=9001)

        pending = await self.db.pending_orders()
        self.assertEqual(pending[0]["price_per_gb_toman"], 6000)
        admin_order = await self.db.order_for_admin(order_id)
        self.assertIsNotNone(admin_order)
        assert admin_order is not None
        self.assertEqual(admin_order["price_per_gb_toman"], 6000)

        panel_order = await self.db.claim_panel_order(order_id, admin_id=9001)
        self.assertIsNotNone(panel_order)
        assert panel_order is not None
        self.assertEqual(panel_order["data_limit_gb"], 51)
        self.assertEqual(panel_order["requested_gb"], 51)

    async def test_volume_is_required_and_fixed_plan_rejects_it(self) -> None:
        volume_plan_id = await self._make_plan()
        fixed_plan_id = await self.db.add_plan(
            "پلن ثابت", "", 140000, actor_id=9001,
            provider_key="rebecca", duration_days=30, data_limit_gb=20,
        )
        await self._verified_user(100001)

        status, order = await self.db.create_order(100001, volume_plan_id, 20)
        self.assertEqual((status, order), ("volume_required", None))
        status, order = await self.db.create_order(100001, fixed_plan_id, 20, requested_gb=20)
        self.assertEqual((status, order), ("volume_not_applicable", None))

    async def test_price_change_between_quote_and_order_is_rejected(self) -> None:
        plan_id = await self._make_plan()
        await self._verified_user(100002)
        await self.db.set_volume_plan_tiers(plan_id, [(1, 8000)], actor_id=9001)

        status, order = await self.db.create_order(
            100002, plan_id, 20, requested_gb=51, expected_volume_rate_toman=6000,
        )
        self.assertEqual((status, order), ("price_changed", None))

        status, order = await self.db.create_order(
            100002, plan_id, 20, requested_gb=51, expected_volume_rate_toman=8000,
        )
        self.assertEqual(status, "created")
        assert order is not None
        self.assertEqual(order["amount_toman"], 408000)

    async def test_unverified_user_cannot_create_order(self) -> None:
        plan_id = await self._make_plan()
        await self.db.upsert_user(100003, None)
        status, order = await self.db.create_order(100003, plan_id, 20, requested_gb=1)
        self.assertEqual((status, order), ("phone_required", None))

    async def test_volume_plan_cannot_be_inventory_backed(self) -> None:
        with self.assertRaises(ValueError):
            await self.db.add_volume_plan(
                "نامعتبر", "", actor_id=9001, provider_key="inventory",
                duration_days=30, tiers=[(1, 7000)],
            )


if __name__ == "__main__":
    unittest.main()
