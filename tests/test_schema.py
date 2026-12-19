from __future__ import annotations

import ast
import sqlite3
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def initial_schema_sql() -> str:
    tree = ast.parse((ROOT / "vpnshop" / "db.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "executescript"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            return node.args[0].value
    raise AssertionError("Database initialization schema was not found")


def active_resellers_sql() -> str:
    tree = ast.parse((ROOT / "vpnshop" / "db.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "execute"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and "WITH selected_resellers" in node.args[0].value
        ):
            return node.args[0].value
    raise AssertionError("Active reseller query was not found")


class FreshSchemaTests(unittest.TestCase):
    def test_schema_creates_payment_and_reseller_tables(self) -> None:
        db = sqlite3.connect(":memory:")
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(initial_schema_sql())
        tables = {
            row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        self.assertTrue({
            "bale_payment_intents", "bale_link_codes", "reseller_applications", "resellers",
            "reseller_plan_discounts", "reseller_commissions", "reseller_payout_requests",
            "reseller_payout_commissions",
        }.issubset(tables))
        order_columns = {row[1] for row in db.execute("PRAGMA table_info(orders)")}
        self.assertIn("payment_method", order_columns)
        self.assertIn("reseller_discount_toman", order_columns)
        self.assertTrue({"commission_reseller_user_id", "commission_percent", "commission_toman"}.issubset(order_columns))
        reseller_columns = {row[1] for row in db.execute("PRAGMA table_info(resellers)")}
        self.assertTrue({"commission_percent", "referral_code"}.issubset(reseller_columns))
        intent_columns = {row[1] for row in db.execute("PRAGMA table_info(bale_payment_intents)")}
        self.assertTrue({"payload_hash", "expected_amount_irr", "telegram_charge_id", "state"}.issubset(intent_columns))
        db.close()

    def test_active_reseller_query_returns_plan_overrides(self) -> None:
        db = sqlite3.connect(":memory:")
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(initial_schema_sql())
        db.execute("INSERT INTO users(user_id, username, created_at) VALUES (10, 'partner', 'now')")
        db.execute("INSERT INTO plans(name, price_toman, created_at) VALUES ('Plan A', 100000, 'now')")
        db.execute("INSERT INTO resellers(user_id, discount_percent, created_by, created_at, updated_at) VALUES (10, 10, 1, 'now', 'now')")
        db.execute("INSERT INTO reseller_plan_discounts(user_id, plan_id, discount_percent, active, updated_by, updated_at) VALUES (10, 1, 25, 1, 1, 'now')")
        rows = db.execute(active_resellers_sql(), (200,)).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0][0], rows[0][1], rows[0][9], rows[0][10], rows[0][11]), (10, 10, 1, 25, "Plan A"))
        db.close()


if __name__ == "__main__":
    unittest.main()
