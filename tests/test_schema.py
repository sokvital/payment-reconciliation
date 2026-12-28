"""Проверки ограничений схемы на настоящей базе PostgreSQL."""

import unittest
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from tests import test_webhooks


class SchemaTests(unittest.TestCase):
    def setUp(self):
        test_webhooks.WebhookTests.setUpClass.__func__(self)
        self.addCleanup(test_webhooks.WebhookTests.tearDownClass.__func__, self)
        self.connection = self.db.connect()
        self.transaction = self.connection.begin()
        user_id = self.connection.execute(text("""
            INSERT INTO users (email, name) VALUES (:email, 'Проверка') RETURNING id
        """), {"email": f"{uuid4()}@example.com"}).scalar_one()
        self.wallet_id = self.connection.execute(text("""
            INSERT INTO wallets (user_id, currency) VALUES (:user_id, 'usd') RETURNING id
        """), {"user_id": user_id}).scalar_one()

    def tearDown(self):
        self.transaction.rollback()
        self.connection.close()

    def execute(self, sql, **params):
        return self.connection.execute(text(sql), params)

    def assert_rejected(self, sql, **params):
        with self.assertRaises(DBAPIError):
            with self.connection.begin_nested():
                self.execute(sql, **params)

    def test_negative_balance_and_invalid_amount_are_rejected(self):
        self.assert_rejected("UPDATE wallets SET balance = -1 WHERE id = :id", id=self.wallet_id)
        self.assert_rejected("""
            INSERT INTO orders (wallet_id, currency, title, amount)
            VALUES (:wallet, 'usd', 'Заказ', 0)
        """, wallet=self.wallet_id)
        self.assert_rejected("""
            INSERT INTO topups (wallet_id, currency, amount)
            VALUES (:wallet, 'eur', 100)
        """, wallet=self.wallet_id)

    def test_topup_and_event_cannot_be_credited_twice(self):
        intent = f"pi_{uuid4().hex}"
        event = f"evt_{uuid4().hex}"
        topup_id = self.execute("""
            INSERT INTO topups (wallet_id, currency, amount, stripe_payment_intent_id)
            VALUES (:wallet, 'usd', 1000, :intent) RETURNING id
        """, wallet=self.wallet_id, intent=intent).scalar_one()
        self.assert_rejected("""
            INSERT INTO topups (wallet_id, currency, amount, stripe_payment_intent_id)
            VALUES (:wallet, 'usd', 1000, :intent)
        """, wallet=self.wallet_id, intent=intent)
        self.execute("""
            INSERT INTO ledger_entries (wallet_id, topup_id, amount)
            VALUES (:wallet, :topup, 1000)
        """, wallet=self.wallet_id, topup=topup_id)
        self.assert_rejected("""
            INSERT INTO ledger_entries (wallet_id, topup_id, amount)
            VALUES (:wallet, :topup, 1000)
        """, wallet=self.wallet_id, topup=topup_id)
        self.execute("""
            INSERT INTO webhook_events (stripe_event_id, event_type, payload)
            VALUES (:event, 'payment_intent.succeeded', '{}')
        """, event=event)
        self.assert_rejected("""
            INSERT INTO webhook_events (stripe_event_id, event_type, payload)
            VALUES (:event, 'payment_intent.succeeded', '{}')
        """, event=event)
        self.assert_rejected("DELETE FROM ledger_entries WHERE topup_id = :topup", topup=topup_id)

    def test_order_cannot_be_paid_twice_or_from_another_wallet(self):
        other_user_id = self.execute("""
            INSERT INTO users (email, name) VALUES (:email, 'Другой покупатель') RETURNING id
        """, email=f"{uuid4()}@example.com").scalar_one()
        other_wallet_id = self.execute("""
            INSERT INTO wallets (user_id, currency) VALUES (:user_id, 'usd') RETURNING id
        """, user_id=other_user_id).scalar_one()
        order_id = self.execute("""
            INSERT INTO orders (wallet_id, currency, title, amount)
            VALUES (:wallet, 'usd', 'Заказ', 8000) RETURNING id
        """, wallet=self.wallet_id).scalar_one()
        self.assert_rejected("""
            INSERT INTO ledger_entries (wallet_id, order_id, amount)
            VALUES (:wallet, :order, -8000)
        """, wallet=other_wallet_id, order=order_id)
        self.execute("""
            INSERT INTO ledger_entries (wallet_id, order_id, amount)
            VALUES (:wallet, :order, -8000)
        """, wallet=self.wallet_id, order=order_id)
        self.assert_rejected("""
            INSERT INTO ledger_entries (wallet_id, order_id, amount)
            VALUES (:wallet, :order, -8000)
        """, wallet=self.wallet_id, order=order_id)
        self.assert_rejected("UPDATE ledger_entries SET amount = -1 WHERE order_id = :order", order=order_id)


if __name__ == "__main__":
    unittest.main()
