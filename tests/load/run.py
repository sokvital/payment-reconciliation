"""Изолированная нагрузка: локальные уведомления, один кошелёк, реальные HTTP и PostgreSQL."""

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
import statistics
import sys
import threading
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

from sqlalchemy import text
from app.database import engine

BASE = "http://app:8000"
SECRET = b"whsec_local_load_test_only"
samples = defaultdict(list)
statuses = Counter()
errors = []
guard = threading.Lock()


def call(kind, path, body, expected=200, webhook=False):
    payload = json.dumps(body, separators=(",", ":")).encode()
    headers = {"Content-Type": "application/json"}
    if webhook:
        timestamp = str(int(time.time()))
        signature = hmac.new(SECRET, timestamp.encode() + b"." + payload, hashlib.sha256).hexdigest()
        headers["Stripe-Signature"] = f"t={timestamp},v1={signature}"
    start = time.perf_counter()
    code = 0
    try:
        try:
            with urlopen(Request(BASE + path, data=payload, headers=headers), timeout=60) as response:
                code, result = response.status, json.load(response)
        except HTTPError as exc:
            code, result = exc.code, json.loads(exc.read())
        if code not in (expected if isinstance(expected, tuple) else (expected,)):
            raise RuntimeError(f"{kind}: HTTP {code}, ожидался {expected}")
        return result
    finally:
        elapsed = (time.perf_counter() - start) * 1000
        with guard:
            samples[kind].append(elapsed)
            statuses[(kind, code)] += 1


def event(topup, event_id):
    topup_id, intent_id, request_id = topup
    return {"id": event_id, "type": "payment_intent.succeeded", "livemode": False,
            "data": {"object": {"id": intent_id, "object": "payment_intent", "livemode": False,
                    "status": "succeeded", "amount": 1000, "amount_received": 1000,
                    "currency": "usd", "metadata": {"topup_id": str(topup_id),
                                                        "topup_request_id": str(request_id)}}}}


def make_topups(count, wallet_id):
    result = []
    with engine.begin() as connection:
        for _ in range(count):
            intent_id, request_id = "pi_load_" + uuid4().hex, uuid4()
            topup_id = connection.execute(text("""
                INSERT INTO topups (wallet_id, currency, amount, stripe_payment_intent_id, request_id)
                VALUES (:wallet, 'usd', 1000, :intent, :request) RETURNING id
            """), {"wallet": wallet_id, "intent": intent_id, "request": request_id}).scalar_one()
            result.append((topup_id, intent_id, request_id))
    return result


def operation(topup):
    first = event(topup, "evt_load_" + uuid4().hex)
    if call("webhook", "/api/webhooks/stripe", first, webhook=True)["status"] != "processed":
        raise RuntimeError("Первое событие не обработано")
    if call("webhook_duplicate", "/api/webhooks/stripe", first, webhook=True)["status"] != "duplicate":
        raise RuntimeError("Повтор события не распознан")
    if call("webhook_new_event", "/api/webhooks/stripe", event(topup, "evt_load_" + uuid4().hex),
            webhook=True)["status"] != "processed":
        raise RuntimeError("Повтор платежа с новым событием не обработан")
    order = call("create_order", "/api/orders", {"request_id": str(uuid4()),
                                                   "title": "Нагрузочный заказ", "amount": 700})
    path = f"/api/orders/{order['id']}/pay"
    if call("pay_order", path, {})["already_paid"]:
        raise RuntimeError("Новый заказ уже оплачен")
    if not call("pay_duplicate", path, {})["already_paid"]:
        raise RuntimeError("Повтор оплаты не распознан")


def percentile(values, fraction):
    values = sorted(values)
    return round(values[min(len(values) - 1, int((len(values) - 1) * fraction))], 2)


def snapshot(expected_count):
    with engine.connect() as connection:
        row = connection.execute(text("""
            SELECT (SELECT balance FROM wallets) AS balance,
                   (SELECT COALESCE(sum(amount), 0) FROM ledger_entries) AS ledger_sum,
                   (SELECT count(*) FROM ledger_entries WHERE topup_id IS NOT NULL) AS credits,
                   (SELECT count(*) FROM ledger_entries WHERE order_id IS NOT NULL) AS debits,
                   (SELECT count(*) FROM topups WHERE status = 'succeeded') AS succeeded,
                   (SELECT count(*) FROM orders WHERE status = 'paid') AS paid,
                   (SELECT count(*) FROM webhook_events WHERE status = 'error') AS event_errors
        """)).mappings().one()
    result = dict(row)
    result = {key: int(value) for key, value in result.items()}
    expected = {"balance": 300 * expected_count, "ledger_sum": 300 * expected_count,
                "credits": expected_count, "debits": expected_count, "succeeded": expected_count,
                "paid": expected_count, "event_errors": 0}
    if result != expected:
        errors.append(f"Нарушение инвариантов: {result}, ожидалось {expected}")
    return result


def phase(name, count, workers, wallet_id, total):
    samples.clear()
    statuses.clear()
    topups = make_topups(count, wallet_id)
    start = time.perf_counter()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(operation, topup) for topup in topups]
        for future in futures:
            try:
                future.result()
            except Exception as exc:
                errors.append(f"{type(exc).__name__}: {exc}")
    duration = time.perf_counter() - start
    metrics = {key: {"count": len(values), "mean_ms": round(statistics.mean(values), 2),
                     "p50_ms": percentile(values, .5), "p95_ms": percentile(values, .95),
                     "p99_ms": percentile(values, .99), "max_ms": round(max(values), 2)}
               for key, values in sorted(samples.items())}
    return {"phase": name, "operations": count, "workers": workers, "seconds": round(duration, 3),
            "http_requests": sum(statuses.values()), "http_requests_per_second": round(sum(statuses.values()) / duration, 2),
            "statuses": {f"{kind}:{code}": count for (kind, code), count in sorted(statuses.items())},
            "latency": metrics, "database": snapshot(total)}


def contention():
    """Проверить одновременные повторы события и нехватку средств для заказов."""
    with engine.connect() as connection:
        wallet = connection.execute(text("SELECT id FROM wallets")).scalar_one()
    topup = make_topups(1, wallet)[0]
    same_event = event(topup, "evt_load_" + uuid4().hex)

    def deliver(item):
        data = same_event if item < 50 else event(topup, "evt_load_" + uuid4().hex)
        return call("concurrent_webhook", "/api/webhooks/stripe", data, webhook=True)["status"]

    start = time.perf_counter()
    with ThreadPoolExecutor(max_workers=50) as pool:
        webhook_results = Counter(pool.map(deliver, range(100)))
    with engine.begin() as connection:
        balance = connection.execute(text("SELECT balance FROM wallets WHERE id = :id"), {"id": wallet}).scalar_one()
        orders = [connection.execute(text("""
            INSERT INTO orders (wallet_id, currency, title, amount, request_id)
            VALUES (:wallet, 'usd', 'Конкурирующий заказ', :amount, :request) RETURNING id
        """), {"wallet": wallet, "amount": balance, "request": uuid4()}).scalar_one() for _ in range(50)]

    def pay(order_id):
        result = call("concurrent_payment", f"/api/orders/{order_id}/pay", {}, expected=(200, 409))
        if result.get("detail") == "Недостаточно средств на балансе":
            return "insufficient_funds"
        if result.get("status") == "paid" and result.get("already_paid") is False:
            return "paid"
        raise RuntimeError(f"Неожиданный результат оплаты: {result}")

    with ThreadPoolExecutor(max_workers=50) as pool:
        pay_results = Counter(pool.map(pay, orders))
    with engine.connect() as connection:
        row = connection.execute(text("""
            SELECT (SELECT balance FROM wallets) AS balance,
                   (SELECT COALESCE(sum(amount), 0) FROM ledger_entries) AS ledger_sum,
                   (SELECT count(*) FROM ledger_entries WHERE topup_id = :topup) AS credits,
                   (SELECT count(*) FROM orders WHERE id = ANY(:ids) AND status = 'paid') AS paid,
                   (SELECT count(*) FROM ledger_entries WHERE order_id = ANY(:ids)) AS debits
        """), {"topup": topup[0], "ids": orders}).mappings().one()
    database = {key: int(value) for key, value in row.items()}
    expected = {"balance": 0, "ledger_sum": 0, "credits": 1, "paid": 1, "debits": 1}
    if webhook_results != Counter({"processed": 51, "duplicate": 49}):
        errors.append(f"Неожиданные результаты уведомлений: {dict(webhook_results)}")
    if pay_results != Counter({"paid": 1, "insufficient_funds": 49}):
        errors.append(f"Неожиданные результаты оплаты: {dict(pay_results)}")
    if database != expected:
        errors.append(f"Нарушение инвариантов: {database}, ожидалось {expected}")
    print(json.dumps({"scenario": "одновременные повторы и конкуренция за баланс",
                      "seconds": round(time.perf_counter() - start, 3),
                      "webhook_results": webhook_results, "payment_results": pay_results,
                      "statuses": {f"{kind}:{code}": count for (kind, code), count in sorted(statuses.items())},
                      "database": database, "errors": errors}, ensure_ascii=False, indent=2))
    if errors:
        raise SystemExit(1)


def main():
    if os.getenv("POSTGRES_DB") != "payment_load_test" or os.getenv("POSTGRES_HOST") != "db":
        raise RuntimeError("Запуск разрешён только в отдельной нагрузочной базе")
    if sys.argv[1:] == ["--contention"]:
        contention()
        return
    with engine.begin() as connection:
        if connection.execute(text("SELECT count(*) FROM users")).scalar_one():
            raise RuntimeError("Нагрузочная база уже содержит данные; создайте новую базу")
        user = connection.execute(text("INSERT INTO users (email, name) VALUES ('demo@example.com', 'Тест') RETURNING id")).scalar_one()
        wallet = connection.execute(text("INSERT INTO wallets (user_id, currency) VALUES (:user, 'usd') RETURNING id"),
                                    {"user": user}).scalar_one()
    report = {"started_utc": datetime.now(timezone.utc).isoformat(),
              "description": "Синтетические подписанные вебхуки; Stripe API не вызывается; один кошелёк.", "phases": []}
    report["phases"].append(phase("небольшая нагрузка", 50, 2, wallet, 50))
    report["phases"].append(phase("резкий всплеск", 300, 50, wallet, 350))
    report["errors"] = errors
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if errors:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
