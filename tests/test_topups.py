"""Проверки повторов создания пополнения на PostgreSQL."""

import unittest
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import stripe
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import HTTPException, Response
from sqlalchemy import text

from app.topups import TopupRequest, create_topup
from tests import test_webhooks


class TopupTests(unittest.TestCase):
    def setUp(self):
        test_webhooks.WebhookTests.setUpClass.__func__(self)
        self.addCleanup(test_webhooks.WebhookTests.tearDownClass.__func__, self)
        path = Path("alembic/versions/20261228_02_topup_request_id.py")
        spec = importlib.util.spec_from_file_location("topup_migration", path)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        with self.db.begin() as connection:
            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()
            user_id = connection.execute(text("""
                INSERT INTO users (email, name) VALUES ('demo@example.com', 'Покупатель') RETURNING id
            """)).scalar_one()
            connection.execute(text("INSERT INTO wallets (user_id, currency) VALUES (:id, 'usd')"), {"id": user_id})
        self.request_id = uuid4()
        self.request = TopupRequest(request_id=self.request_id, amount=1000)
        self.settings = patch("app.topups.settings", return_value=("test", "test"))
        self.settings.start()
        self.addCleanup(self.settings.stop)
        self.database = patch("app.topups.engine", self.db)
        self.database.start()
        self.addCleanup(self.database.stop)

    def fake_intent(self, **kwargs):
        return SimpleNamespace(id="pi_" + self.request_id.hex, livemode=False, amount=kwargs["amount"],
                               currency=kwargs["currency"], metadata=kwargs["metadata"],
                               status="requires_payment_method", client_secret="test-only")

    @patch("app.topups.stripe.PaymentIntent.retrieve")
    @patch("app.topups.stripe.PaymentIntent.create")
    def test_retry_reuses_local_topup_and_intent(self, create, retrieve):
        create.side_effect = self.fake_intent
        first = create_topup(self.request, Response())
        retrieve.return_value = create.return_value = self.fake_intent(
            amount=1000, currency="usd", metadata={"topup_id": str(first["id"])}
        )
        second = create_topup(self.request, Response())
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(create.call_count, 1)
        self.assertEqual(retrieve.call_count, 1)
        with self.assertRaises(HTTPException) as error:
            create_topup(TopupRequest(request_id=self.request_id, amount=2000), Response())
        self.assertEqual(error.exception.status_code, 409)

    @patch("app.topups.stripe.PaymentIntent.create")
    def test_failed_request_is_retried_with_same_idempotency_key(self, create):
        create.side_effect = [stripe.APIConnectionError("Ошибка соединения"), None]
        with self.assertRaises(HTTPException) as error:
            create_topup(self.request, Response())
        self.assertEqual(error.exception.status_code, 502)
        create.side_effect = self.fake_intent
        create_topup(self.request, Response())
        self.assertEqual(create.call_args_list[0].kwargs["idempotency_key"],
                         create.call_args_list[1].kwargs["idempotency_key"])

    @patch("app.topups.stripe.PaymentIntent.create")
    def test_old_uncertain_request_is_not_recreated(self, create):
        create.side_effect = stripe.APIConnectionError("Ошибка соединения")
        with self.assertRaises(HTTPException):
            create_topup(self.request, Response())
        with self.db.begin() as connection:
            connection.execute(text("""
                UPDATE topups SET created_at = now() - interval '24 hours' WHERE request_id = :id
            """), {"id": self.request_id})
        with self.assertRaises(HTTPException) as error:
            create_topup(self.request, Response())
        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(create.call_count, 1)


if __name__ == "__main__":
    unittest.main()
