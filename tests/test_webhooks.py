"""Проверки подписи и параллельной обработки событий на PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import hmac
import importlib.util
import json
from pathlib import Path
from threading import Barrier
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

from app.database import database_url, engine
from app.webhooks import process_event, verify_event


class WebhookTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema = "test_webhook_" + uuid4().hex
        with engine.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{cls.schema}"'))
        cls.db = create_engine(database_url, connect_args={"options": f"-csearch_path={cls.schema}"})
        try:
            with cls.db.begin() as connection:
                with Operations.context(MigrationContext.configure(connection)):
                    for name in ("20261228_01_initial_schema.py", "20261228_02_topup_request_id.py"):
                        path = Path("alembic/versions") / name
                        spec = importlib.util.spec_from_file_location(name.removesuffix('.py'), path)
                        migration = importlib.util.module_from_spec(spec)
                        spec.loader.exec_module(migration)
                        migration.upgrade()
        except Exception:
            cls.db.dispose()
            with engine.begin() as connection:
                connection.execute(text(f'DROP SCHEMA "{cls.schema}" CASCADE'))
            raise

    @classmethod
    def tearDownClass(cls):
        cls.db.dispose()
        with engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{cls.schema}" CASCADE'))

    def setUp(self):
        self.intent_id = "pi_" + uuid4().hex
        self.request_id = uuid4()
        with self.db.begin() as connection:
            user_id = connection.execute(text("""
                INSERT INTO users (email, name) VALUES (:email, 'Покупатель') RETURNING id
            """), {"email": f"{uuid4()}@example.com"}).scalar_one()
            self.wallet_id = connection.execute(text("""
                INSERT INTO wallets (user_id, currency) VALUES (:id, 'usd') RETURNING id
            """), {"id": user_id}).scalar_one()
            self.topup_id = connection.execute(text("""
                INSERT INTO topups (wallet_id, currency, amount, stripe_payment_intent_id, request_id)
                VALUES (:wallet, 'usd', 1000, :intent, :request) RETURNING id
            """), {"wallet": self.wallet_id, "intent": self.intent_id, "request": self.request_id}).scalar_one()

    def event(self):
        return {"id": "evt_" + uuid4().hex, "type": "payment_intent.succeeded", "livemode": False,
                "data": {"object": {"id": self.intent_id, "object": "payment_intent", "livemode": False,
                                    "status": "succeeded", "amount": 1000, "amount_received": 1000,
                                    "currency": "usd", "metadata": {"topup_id": str(self.topup_id),
                                                                       "topup_request_id": str(self.request_id)},
                                    "client_secret": "не сохранять"}}}

    def amounts(self):
        with self.db.connect() as connection:
            balance = connection.execute(text("SELECT balance FROM wallets WHERE id = :id"),
                                         {"id": self.wallet_id}).scalar_one()
            count = connection.execute(text("SELECT count(*) FROM ledger_entries WHERE topup_id = :id"),
                                       {"id": self.topup_id}).scalar_one()
            return balance, count

    def test_signature_checks_original_bytes(self):
        payload = json.dumps(self.event()).encode()
        now = int(time.time())
        secret = "whsec_тест".encode()
        digest = hmac.new(secret, str(now).encode() + b"." + payload, hashlib.sha256).hexdigest()
        signature = f"t={now},v1={digest}"
        verify_event(payload, signature, secret.decode())
        with self.assertRaises(HTTPException) as error:
            verify_event(payload + b" ", signature, secret.decode())
        self.assertEqual(error.exception.status_code, 400)

    def test_same_and_distinct_events_are_credited_only_once_concurrently(self):
        first = self.event()
        second = self.event()
        barrier = Barrier(4)

        def deliver(event):
            barrier.wait(timeout=10)
            return process_event(event, self.db)

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(deliver, [first, first, second, second]))
        self.assertEqual(sorted(results), ["duplicate", "duplicate", "processed", "processed"])
        self.assertEqual(self.amounts(), (1000, 1))
        with self.db.connect() as connection:
            row = connection.execute(text("""
                SELECT payload #>> '{data,object,client_secret}' FROM webhook_events WHERE stripe_event_id = :id
            """), {"id": first["id"]}).scalar_one()
            self.assertEqual(row, "[скрыто]")

    def test_wrong_amount_currency_or_mode_do_not_credit(self):
        for field, value in [("amount", 999), ("amount_received", 999), ("currency", "eur"),
                             ("livemode", True), ("status", "processing")]:
            event = self.event()
            event["data"]["object"][field] = value
            self.assertEqual(process_event(event, self.db), "error")
        self.assertEqual(self.amounts(), (0, 0))

    def test_unlinked_intent_requires_matching_request_id(self):
        with self.db.begin() as connection:
            connection.execute(text("UPDATE topups SET stripe_payment_intent_id = NULL WHERE id = :id"),
                               {"id": self.topup_id})
        event = self.event()
        event["data"]["object"]["metadata"]["topup_request_id"] = str(uuid4())
        self.assertEqual(process_event(event, self.db), "error")
        legacy = self.event()
        del legacy["data"]["object"]["metadata"]["topup_request_id"]
        self.assertEqual(process_event(legacy, self.db), "error")
        self.assertEqual(self.amounts(), (0, 0))
        self.assertEqual(process_event(self.event(), self.db), "processed")
        self.assertEqual(self.amounts(), (1000, 1))

    def test_legacy_event_with_known_intent_remains_supported(self):
        event = self.event()
        del event["data"]["object"]["metadata"]["topup_request_id"]
        self.assertEqual(process_event(event, self.db), "processed")
        self.assertEqual(self.amounts(), (1000, 1))

    def test_processing_failure_rolls_back_event_and_allows_retry(self):
        event = self.event()
        with patch("app.webhooks.apply_successful_topup", side_effect=RuntimeError("Сбой")):
            with self.assertRaises(RuntimeError):
                process_event(event, self.db)
        self.assertEqual(self.amounts(), (0, 0))
        self.assertEqual(process_event(event, self.db), "processed")
        self.assertEqual(self.amounts(), (1000, 1))

    def test_database_failure_after_ledger_insert_rolls_back_everything(self):
        event = self.event()
        with self.db.begin() as connection:
            connection.execute(text("UPDATE wallets SET balance = 9223372036854775807 WHERE id = :id"),
                               {"id": self.wallet_id})
        with self.assertRaises(DBAPIError):
            process_event(event, self.db)
        with self.db.connect() as connection:
            entry_count = connection.execute(text("SELECT count(*) FROM ledger_entries WHERE topup_id = :id"),
                                             {"id": self.topup_id}).scalar_one()
            event_count = connection.execute(text("SELECT count(*) FROM webhook_events WHERE stripe_event_id = :id"),
                                             {"id": event["id"]}).scalar_one()
            status = connection.execute(text("SELECT status FROM topups WHERE id = :id"),
                                        {"id": self.topup_id}).scalar_one()
        self.assertEqual((entry_count, event_count, status), (0, 0, "pending"))
        with self.db.begin() as connection:
            connection.execute(text("UPDATE wallets SET balance = 0 WHERE id = :id"), {"id": self.wallet_id})
        self.assertEqual(process_event(event, self.db), "processed")
        self.assertEqual(self.amounts(), (1000, 1))


if __name__ == "__main__":
    unittest.main()
