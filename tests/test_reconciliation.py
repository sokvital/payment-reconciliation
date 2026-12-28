"""Сверка пропусков, повторов и гонок в отдельной схеме PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date
import importlib.util
from pathlib import Path
from threading import Barrier
import unittest
from unittest.mock import patch
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
import stripe

from app.reconciliation import BusyError, get_run, recent_runs, run_reconciliation
from app.webhooks import process_event
from tests import test_webhooks


class FakeProvider:
    def __init__(self, intents, pages=None, fail_page=False):
        self.intents = {intent["id"]: intent for intent in intents}
        self.pages = pages if pages is not None else [intents]
        self.fail_page = fail_page
        self.fail_after_first = False
        self.starts = []
        self.retrieved = []

    def retrieve(self, intent_id):
        self.retrieved.append(intent_id)
        return self.intents[intent_id]

    def page(self, start, end, cursor):
        self.starts.append(start)
        if self.fail_page or (self.fail_after_first and cursor is not None):
            raise RuntimeError("Сбой тестового провайдера")
        index = 0 if cursor is None else next(i + 1 for i, page in enumerate(self.pages) if page[-1]["id"] == cursor)
        return {"data": self.pages[index], "has_more": index < len(self.pages) - 1}


class ReconciliationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        test_webhooks.WebhookTests.setUpClass.__func__(cls)
        cls.lock_id = int(uuid4().hex[:15], 16)
        lock_patch = patch('app.reconciliation.LOCK_ID', cls.lock_id)
        lock_patch.start()
        cls.addClassCleanup(lock_patch.stop)
        try:
            path = Path("alembic/versions/20261228_03_reconciliation_progress.py")
            spec = importlib.util.spec_from_file_location("reconciliation_migration", path)
            migration = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(migration)
            with cls.db.begin() as connection:
                with Operations.context(MigrationContext.configure(connection)):
                    migration.upgrade()
        except Exception:
            test_webhooks.WebhookTests.tearDownClass.__func__(cls)
            raise

    @classmethod
    def tearDownClass(cls):
        test_webhooks.WebhookTests.tearDownClass.__func__(cls)

    def setUp(self):
        with self.db.begin() as connection:
            connection.execute(text("UPDATE topups SET status = 'cancelled' WHERE status IN ('pending', 'processing')"))
        test_webhooks.WebhookTests.setUp(self)

    def event(self):
        return test_webhooks.WebhookTests.event(self)

    def amounts(self):
        return test_webhooks.WebhookTests.amounts(self)

    def test_missed_payment_late_webhook_and_repeat(self):
        event = self.event()
        provider = FakeProvider([event["data"]["object"]])
        run_id = run_reconciliation("manual", db=self.db, provider=provider)
        run = get_run(run_id, self.db)
        self.assertEqual(run["status"], "completed")
        self.assertEqual(run["recovered"], 1)
        self.assertEqual(self.amounts(), (1000, 1))
        self.assertEqual(process_event(event, self.db), "processed")
        run_id = run_reconciliation("manual", db=self.db, provider=provider)
        self.assertEqual(get_run(run_id, self.db)["recovered"], 0)
        self.assertEqual(self.amounts(), (1000, 1))

    def test_old_missing_id_pagination_and_restart_after_failure(self):
        event = self.event()
        intent = event["data"]["object"]
        unrelated = {"id": "pi_unrelated", "metadata": {}}
        with self.db.begin() as connection:
            connection.execute(text("""
                UPDATE topups SET stripe_payment_intent_id = NULL, created_at = '2020-01-01 UTC' WHERE id = :id
            """), {"id": self.topup_id})
        provider = FakeProvider([intent], [[unrelated], [intent]], fail_page=True)
        run_id = run_reconciliation("startup", db=self.db, provider=provider)
        self.assertEqual(get_run(run_id, self.db)["status"], "failed")
        self.assertEqual(self.amounts(), (0, 0))
        provider.fail_page = False
        run_id = run_reconciliation("startup", db=self.db, provider=provider)
        run = get_run(run_id, self.db)
        self.assertEqual((run["status"], run["recovered"]), ("completed", 1))
        self.assertEqual(provider.starts[-1].year, 2019)
        self.assertEqual(self.amounts(), (1000, 1))

    def test_same_numeric_id_from_another_database_is_not_credited(self):
        event = self.event()
        intent = event["data"]["object"]
        intent["metadata"]["topup_request_id"] = str(uuid4())
        with self.db.begin() as connection:
            connection.execute(text("UPDATE topups SET stripe_payment_intent_id = NULL WHERE id = :id"),
                               {"id": self.topup_id})
        provider = FakeProvider([intent])
        run_id = run_reconciliation("manual", db=self.db, provider=provider)
        run = get_run(run_id, self.db)
        self.assertEqual((run["status"], run["items"][0]["outcome"]), ("partial", "mismatch"))
        self.assertEqual(self.amounts(), (0, 0))
        correct = self.event()["data"]["object"]
        run_id = run_reconciliation("manual", db=self.db, provider=FakeProvider([correct]))
        self.assertEqual(get_run(run_id, self.db)["recovered"], 1)
        self.assertEqual(self.amounts(), (1000, 1))

    def test_old_known_intent_is_checked_even_outside_manual_date_range(self):
        event = self.event()
        intent = event["data"]["object"]
        with self.db.begin() as connection:
            connection.execute(text("UPDATE topups SET created_at = '2020-01-01 UTC' WHERE id = :id"),
                               {"id": self.topup_id})
        provider = FakeProvider([intent], pages=[[]])
        run_id = run_reconciliation("manual", from_date=date(2026, 1, 1), db=self.db, provider=provider)
        self.assertEqual(provider.retrieved, [self.intent_id])
        self.assertEqual(get_run(run_id, self.db)["recovered"], 1)
        self.assertEqual(self.amounts(), (1000, 1))

    def test_stripe_failure_marks_run_partial_and_next_run_recovers(self):
        event = self.event()
        intent = event["data"]["object"]
        provider = FakeProvider([intent], pages=[[]])
        with patch.object(provider, "retrieve", side_effect=stripe.APIConnectionError("Ошибка сети")):
            run_id = run_reconciliation("manual", db=self.db, provider=provider)
        failed = get_run(run_id, self.db)
        self.assertEqual(failed["status"], "partial")
        self.assertEqual(failed["items"][0]["outcome"], "error")
        self.assertEqual(self.amounts(), (0, 0))
        run_id = run_reconciliation("manual", db=self.db, provider=provider)
        self.assertEqual(get_run(run_id, self.db)["recovered"], 1)
        self.assertEqual(self.amounts(), (1000, 1))

    def test_webhook_races_reconciliation_without_double_credit(self):
        event = self.event()
        provider = FakeProvider([event["data"]["object"]])
        barrier = Barrier(2)

        def reconcile():
            barrier.wait(timeout=10)
            return run_reconciliation("manual", db=self.db, provider=provider)

        def webhook():
            barrier.wait(timeout=10)
            return process_event(event, self.db)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.submit(reconcile), pool.submit(webhook)
            run_id, event_status = first.result(), second.result()
        self.assertEqual(event_status, "processed")
        self.assertEqual(get_run(run_id, self.db)["status"], "completed")
        self.assertEqual(self.amounts(), (1000, 1))

    def test_partial_scan_can_restart_without_second_credit(self):
        event = self.event()
        intent = event["data"]["object"]
        with self.db.begin() as connection:
            connection.execute(text("UPDATE topups SET stripe_payment_intent_id = NULL WHERE id = :id"),
                               {"id": self.topup_id})
        provider = FakeProvider([intent], [[intent], [{"id": "pi_unrelated", "metadata": {}}]])
        provider.fail_after_first = True
        run_id = run_reconciliation("startup", db=self.db, provider=provider)
        self.assertEqual(get_run(run_id, self.db)["status"], "failed")
        self.assertEqual(self.amounts(), (1000, 1))
        provider.fail_after_first = False
        run_id = run_reconciliation("manual", db=self.db, provider=provider)
        self.assertEqual(get_run(run_id, self.db)["status"], "completed")
        self.assertEqual(self.amounts(), (1000, 1))

    def test_concurrent_reconciliation_is_rejected(self):
        with self.db.connect().execution_options(isolation_level="AUTOCOMMIT") as lock:
            lock.execute(text("SELECT pg_advisory_lock(:id)"), {"id": self.lock_id})
            try:
                with self.assertRaises(BusyError):
                    run_reconciliation("manual", db=self.db, provider=FakeProvider([]))
            finally:
                lock.execute(text("SELECT pg_advisory_unlock(:id)"), {"id": self.lock_id})

    def test_history_cursor_does_not_skip_records_after_new_run(self):
        with self.db.begin() as connection:
            for _ in range(8):
                connection.execute(text("INSERT INTO reconciliation_runs (trigger_type, status) VALUES ('manual', 'completed')"))
        with patch('app.reconciliation.engine', self.db), patch('app.reconciliation.get_run', side_effect=lambda run_id: {'id': run_id}):
            first = recent_runs(offset=0, limit=6, before_id=None)
            with self.db.begin() as connection:
                connection.execute(text("INSERT INTO reconciliation_runs (trigger_type, status) VALUES ('manual', 'completed')"))
            older = recent_runs(offset=0, limit=6, before_id=first[4]['id'])
        self.assertEqual(older[0]['id'], first[5]['id'])


if __name__ == "__main__":
    unittest.main()
