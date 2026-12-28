"""Проверки создания заказа и защиты от повторной отправки."""

from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
from pathlib import Path
import socket
from threading import Barrier
from threading import Thread
import time
import unittest
from unittest.mock import patch
from urllib.request import Request, urlopen
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI, HTTPException
from pydantic import ValidationError
from sqlalchemy import text

import uvicorn

from app.orders import OrderCreate, create_order, router
from tests import test_orders


class CreateOrderTests(unittest.TestCase):
    def setUp(self):
        test_orders.OrderTests.setUp(self)
        path = Path('alembic/versions/20261228_04_order_request_id.py')
        spec = importlib.util.spec_from_file_location('order_migration', path)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        with self.db.begin() as connection:
            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()

    def tearDown(self):
        test_orders.OrderTests.tearDown(self)

    def test_concurrent_retries_create_one_order_without_changing_balance(self):
        request = OrderCreate(request_id=uuid4(), title='  Новый заказ  ', amount=1234)
        barrier = Barrier(2)

        def create():
            barrier.wait(timeout=10)
            return create_order(request, db=self.db)

        with ThreadPoolExecutor(max_workers=2) as pool:
            orders = list(pool.map(lambda _: create(), range(2)))
        self.assertEqual(orders[0]['id'], orders[1]['id'])
        self.assertEqual(orders[0]['title'], 'Новый заказ')
        with self.db.connect() as connection:
            count = connection.execute(text('SELECT count(*) FROM orders WHERE request_id = :id'),
                                       {'id': request.request_id}).scalar_one()
            balance = connection.execute(text('SELECT balance FROM wallets WHERE id = :id'),
                                         {'id': self.wallet_id}).scalar_one()
        self.assertEqual((count, balance), (1, 10000))
        with self.assertRaises(HTTPException) as error:
            create_order(OrderCreate(request_id=request.request_id, title='Другой', amount=1234), db=self.db)
        self.assertEqual(error.exception.status_code, 409)

    def test_validation_rejects_empty_title_zero_and_fractional_amounts(self):
        for title, amount in [('   ', 100), ('Заказ', 0), ('Заказ', 1.5), ('x' * 121, 100)]:
            with self.assertRaises(ValidationError):
                OrderCreate(request_id=uuid4(), title=title, amount=amount)

    def test_http_creation_and_retry_return_the_same_order(self):
        app = FastAPI()
        app.include_router(router)
        server = uvicorn.Server(uvicorn.Config(app, log_level='error'))
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(('127.0.0.1', 0))
        sock.listen(32)
        port = sock.getsockname()[1]
        data = json.dumps({'request_id': str(uuid4()), 'title': 'Тестовый заказ', 'amount': 1500}).encode()

        def send():
            req = Request(f'http://127.0.0.1:{port}/api/orders', data=data,
                          headers={'Content-Type': 'application/json'}, method='POST')
            with urlopen(req, timeout=10) as response:
                return json.load(response)

        with patch('app.orders.engine', self.db):
            thread = Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started and thread.is_alive() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(server.started, 'Сервер проверки не запустился')
                first, second = send(), send()
                self.assertEqual((first['id'], first['amount'], first['status']),
                                 (second['id'], '1500', 'pending'))
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()


if __name__ == '__main__':
    unittest.main()
