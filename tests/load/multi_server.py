"""Тестовый сервер с выбором покупателя и локальным поставщиком для сверки."""

import threading
import time

from fastapi import HTTPException

from app.main import app
from app.orders import OrderCreate, create_order, pay_order
import app.reconciliation as reconciliation

intents = {}
entered = threading.Event()
released = threading.Event()


class LocalProvider:
    def __init__(self, _secret):
        pass

    def retrieve(self, intent_id):
        entered.set()
        if not released.wait(60):
            raise TimeoutError("Проверка сверки не была продолжена")
        time.sleep(0.1)
        return intents[intent_id]

    def page(self, start, end, cursor):
        values = list(intents.values())
        first = next((i + 1 for i, value in enumerate(values) if value["id"] == cursor), 0) if cursor else 0
        return {"data": values[first:first + 100], "has_more": first + 100 < len(values)}


reconciliation.StripeProvider = LocalProvider
reconciliation.get_keys = lambda: ("local_test_only", "local_test_only")


@app.post("/load/orders/{email}")
def load_create_order(email: str, request: OrderCreate):
    return create_order(request, email=email)


@app.post("/load/orders/{email}/{order_id}/pay")
def load_pay_order(email: str, order_id: int):
    return pay_order(order_id, email=email)


@app.post("/load/provider")
def load_provider(body: list[dict]):
    intents.clear()
    intents.update({item["id"]: item for item in body})
    entered.clear()
    released.clear()
    return {"count": len(intents)}


@app.get("/load/provider/state")
def load_provider_state():
    return {"entered": entered.is_set()}


@app.post("/load/provider/release")
def load_provider_release():
    if not entered.is_set():
        raise HTTPException(409, "Сверка ещё не запросила платёж")
    released.set()
    return {"released": True}
