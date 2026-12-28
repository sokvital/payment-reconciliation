"""Проверка HTTP-вебхука, подписи и повторной доставки на PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import hmac
import json
import socket
from threading import Barrier, Thread
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from fastapi import FastAPI
from sqlalchemy import text
import uvicorn

from app.webhooks import process_event, router
from tests import test_webhooks


class WebhookHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        test_webhooks.WebhookTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        test_webhooks.WebhookTests.tearDownClass.__func__(cls)

    def setUp(self):
        test_webhooks.WebhookTests.setUp(self)

    def event(self):
        return test_webhooks.WebhookTests.event(self)

    def amounts(self):
        return test_webhooks.WebhookTests.amounts(self)

    @contextmanager
    def server(self):
        app = FastAPI()
        app.include_router(router)
        server = uvicorn.Server(uvicorn.Config(app, log_level="critical", access_log=False))
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        sock.listen(32)
        port = sock.getsockname()[1]
        secret = "whsec_только_для_теста"

        def send(event, valid=True):
            payload = json.dumps(event, ensure_ascii=False).encode("utf-8")
            timestamp = int(time.time())
            digest = hmac.new(secret.encode(), str(timestamp).encode() + b"." + payload,
                              hashlib.sha256).hexdigest()
            signature = f"t={timestamp},v1={digest if valid else '0' * 64}"
            req = Request(f"http://127.0.0.1:{port}/api/webhooks/stripe", data=payload, method="POST",
                          headers={"Content-Type": "application/json", "Stripe-Signature": signature})
            try:
                with urlopen(req, timeout=10) as response:
                    return response.status, json.load(response)
            except HTTPError as error:
                return error.code, None

        with patch.dict("os.environ", {"STRIPE_WEBHOOK_SECRET": secret}), \
                patch("app.webhooks.process_event", side_effect=lambda event: process_event(event, db_engine=self.db)):
            thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started and thread.is_alive() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(server.started, "Сервер проверки не запустился")
                yield send
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()

    def test_signed_webhook_credits_once_and_rejects_bad_signature(self):
        event = self.event()
        other = self.event()
        with self.server() as send:
            self.assertEqual(send(event, valid=False)[0], 400)
            self.assertEqual(self.amounts(), (0, 0))
            barrier = Barrier(4)

            def deliver(item):
                barrier.wait(timeout=10)
                return send(item)

            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(deliver, [event, event, other, other]))
        self.assertEqual([status for status, _ in results], [200] * 4)
        self.assertCountEqual([body["status"] for _, body in results],
                              ["processed", "processed", "duplicate", "duplicate"])
        self.assertEqual(self.amounts(), (1000, 1))
        with self.db.connect() as connection:
            row = connection.execute(text("""
                SELECT w.balance, COALESCE(sum(l.amount), 0) AS total, t.status
                FROM wallets w JOIN topups t ON t.wallet_id = w.id
                LEFT JOIN ledger_entries l ON l.wallet_id = w.id
                WHERE t.id = :id GROUP BY w.balance, t.status
            """), {"id": self.topup_id}).one()
        self.assertEqual((row.balance, row.total, row.status), (1000, 1000, "succeeded"))

    def test_database_failure_returns_500_and_same_event_can_be_retried(self):
        event = self.event()
        with self.db.begin() as connection:
            connection.execute(text("UPDATE wallets SET balance = 9223372036854775807 WHERE id = :id"),
                               {"id": self.wallet_id})
        with self.server() as send:
            self.assertEqual(send(event)[0], 500)
            with self.db.begin() as connection:
                saved = connection.execute(text("SELECT count(*) FROM webhook_events WHERE stripe_event_id = :id"),
                                           {"id": event["id"]}).scalar_one()
                entries = connection.execute(text("SELECT count(*) FROM ledger_entries WHERE topup_id = :id"),
                                             {"id": self.topup_id}).scalar_one()
                self.assertEqual((saved, entries), (0, 0))
                connection.execute(text("UPDATE wallets SET balance = 0 WHERE id = :id"), {"id": self.wallet_id})
            self.assertEqual(send(event), (200, {"status": "processed"}))
        self.assertEqual(self.amounts(), (1000, 1))

    def test_signed_mismatched_payments_are_recorded_but_not_credited(self):
        with self.server() as send:
            for field, value in [("amount", 999), ("amount_received", 999), ("currency", "eur")]:
                event = self.event()
                event["data"]["object"][field] = value
                self.assertEqual(send(event), (200, {"status": "error"}))
                with self.db.connect() as connection:
                    status = connection.execute(text("""
                        SELECT status FROM webhook_events WHERE stripe_event_id = :id
                    """), {"id": event["id"]}).scalar_one()
                self.assertEqual(status, "error")
        self.assertEqual(self.amounts(), (0, 0))


if __name__ == "__main__":
    unittest.main()
