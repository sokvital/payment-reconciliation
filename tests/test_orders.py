"""Проверки оплаты заказов на изолированной схеме PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
import json
import socket
from threading import Barrier, Thread
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
import uvicorn

from app.orders import pay_order, router
from app.webhooks import apply_successful_topup
from tests import test_webhooks


class OrderTests(unittest.TestCase):
    def setUp(self):
        test_webhooks.WebhookTests.setUpClass.__func__(self)
        self.addCleanup(test_webhooks.WebhookTests.tearDownClass.__func__, self)
        with self.db.begin() as connection:
            user_id = connection.execute(text("""
                INSERT INTO users (email, name) VALUES ('demo@example.com', 'Покупатель') RETURNING id
            """)).scalar_one()
            self.wallet_id = connection.execute(text("""
                INSERT INTO wallets (user_id, currency) VALUES (:user, 'usd') RETURNING id
            """), {"user": user_id}).scalar_one()
            topup_request_id = uuid4()
            self.topup_id = connection.execute(text("""
                INSERT INTO topups (wallet_id, currency, amount, request_id)
                VALUES (:wallet, 'usd', 10000, :request) RETURNING id
            """), {"wallet": self.wallet_id, "request": topup_request_id}).scalar_one()
            error, credited = apply_successful_topup(connection, {
                "id": "pi_" + uuid4().hex, "object": "payment_intent", "livemode": False,
                "amount": 10000, "amount_received": 10000, "currency": "usd", "status": "succeeded",
                "metadata": {"topup_id": str(self.topup_id), "topup_request_id": str(topup_request_id)},
            })
            assert error is None and credited
            self.order_ids = [connection.execute(text("""
                INSERT INTO orders (wallet_id, currency, title, amount)
                VALUES (:wallet, 'usd', :title, 8000) RETURNING id
            """), {"wallet": self.wallet_id, "title": f"Заказ {number}"}).scalar_one() for number in (1, 2)]

    def state(self):
        with self.db.connect() as connection:
            balance = connection.execute(text("SELECT balance FROM wallets WHERE id = :id"),
                                         {"id": self.wallet_id}).scalar_one()
            orders = connection.execute(text("SELECT status FROM orders WHERE wallet_id = :id ORDER BY id"),
                                        {"id": self.wallet_id}).scalars().all()
            debits = connection.execute(text("""
                SELECT amount FROM ledger_entries WHERE wallet_id = :id AND order_id IS NOT NULL
            """), {"id": self.wallet_id}).scalars().all()
        return balance, orders, debits

    def test_two_simultaneous_http_requests_cannot_overspend(self):
        app = FastAPI()
        app.include_router(router)
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        sock.listen(32)
        port = sock.getsockname()[1]
        barrier = Barrier(2)

        def request(order_id):
            barrier.wait(timeout=10)
            req = Request(f"http://127.0.0.1:{port}/api/orders/{order_id}/pay", data=b"", method="POST")
            try:
                with urlopen(req, timeout=10) as response:
                    return response.status, json.load(response), None
            except HTTPError as error:
                return error.code, json.load(error), error.headers.get('X-Missing-Amount')

        with patch("app.orders.engine", self.db):
            thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started and thread.is_alive() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(server.started, "Сервер проверки не запустился")
                with ThreadPoolExecutor(max_workers=2) as pool:
                    results = list(pool.map(request, self.order_ids))
                self.assertEqual(sorted(code for code, _, _ in results), [200, 409])
                self.assertEqual(next(body["detail"] for code, body, _ in results if code == 409),
                                 "Недостаточно средств на балансе")
                self.assertEqual(next(missing for code, _, missing in results if code == 409), "6000")
                with urlopen(f"http://127.0.0.1:{port}/api/ledger", timeout=10) as response:
                    history = json.load(response)
                self.assertEqual(len(history["items"]), 2)
                self.assertEqual(history["items"][0]["amount"], "-8000")
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
        balance, orders, debits = self.state()
        self.assertEqual(balance, 2000)
        self.assertCountEqual(orders, ["paid", "pending"])
        self.assertEqual(debits, [-8000])
        with self.db.connect() as connection:
            total = connection.execute(text("""
                SELECT COALESCE(sum(amount), 0) FROM ledger_entries WHERE wallet_id = :id
            """), {"id": self.wallet_id}).scalar_one()
        self.assertEqual(total, balance)

    def test_concurrent_retries_of_one_order_create_one_debit(self):
        barrier = Barrier(2)

        def pay():
            barrier.wait(timeout=10)
            return pay_order(self.order_ids[0], db=self.db)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: pay(), range(2)))
        self.assertCountEqual([result["already_paid"] for result in results], [False, True])
        self.assertEqual(self.state(), (2000, ["paid", "pending"], [-8000]))

    def test_failed_debit_rolls_back_balance_and_status(self):
        with self.db.begin() as connection:
            connection.execute(text("ALTER TABLE ledger_entries ADD CONSTRAINT test_only_credit CHECK (amount > 0)"))
        with self.assertRaises(DBAPIError):
            pay_order(self.order_ids[0], db=self.db)
        self.assertEqual(self.state(), (10000, ["pending", "pending"], []))

    def test_cancelled_missing_and_other_users_order_are_rejected(self):
        with self.db.begin() as connection:
            connection.execute(text("UPDATE orders SET status = 'cancelled' WHERE id = :id"),
                               {"id": self.order_ids[0]})
        for order_id, email, code in [(self.order_ids[0], 'demo@example.com', 409),
                                      (999999, 'demo@example.com', 404),
                                      (self.order_ids[1], 'other@example.com', 404)]:
            with self.assertRaises(HTTPException) as error:
                pay_order(order_id, db=self.db, email=email)
            self.assertEqual(error.exception.status_code, code)
        self.assertEqual(self.state(), (10000, ["cancelled", "pending"], []))


if __name__ == "__main__":
    unittest.main()
