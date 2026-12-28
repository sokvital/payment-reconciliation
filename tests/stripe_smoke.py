"""Проверить тестовый Stripe через API приложения; создаёт тестовый платёж."""

import json
from urllib.request import Request, urlopen
from uuid import uuid4

import stripe
from sqlalchemy import text

from app.database import engine
from app.stripe_config import get_keys


def main():
    request_id = str(uuid4())
    data = json.dumps({"request_id": request_id, "amount": 1000}).encode()

    def create():
        request = Request("http://127.0.0.1:8000/api/topups", data=data,
                          headers={"Content-Type": "application/json"}, method="POST")
        with urlopen(request, timeout=30) as response:
            return json.load(response)

    first = create()
    second = create()
    assert first["id"] == second["id"]
    with engine.connect() as connection:
        row = connection.execute(text("""
            SELECT t.stripe_payment_intent_id, w.balance
            FROM topups t JOIN wallets w ON w.id = t.wallet_id WHERE t.id = :id
        """), {"id": first["id"]}).one()
    secret, _ = get_keys()
    intent = stripe.PaymentIntent.confirm(row.stripe_payment_intent_id,
                                          payment_method="pm_card_visa", api_key=secret)
    assert not intent.livemode and intent.status == "succeeded"
    with urlopen(f"http://127.0.0.1:8000/api/topups/{first['id']}", timeout=30) as response:
        status = json.load(response)
    assert status["stripe_status"] == "succeeded" and status["status"] == "pending"
    with engine.connect() as connection:
        balance = connection.execute(text("""
            SELECT w.balance FROM wallets w JOIN topups t ON t.wallet_id = w.id WHERE t.id = :id
        """), {"id": first["id"]}).scalar_one()
    assert balance == row.balance
    print("Тестовый платёж подтверждён Stripe; повтор не создал новое пополнение; баланс не изменился.")


if __name__ == "__main__":
    main()
