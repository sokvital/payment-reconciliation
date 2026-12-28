"""Параллельные операции по разным кошелькам во время настоящей сверки."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
import os
import time
from urllib.request import urlopen
from uuid import uuid4

from sqlalchemy import text

from app.database import engine
from tests.load.run import call, event, make_topups, percentile, samples, statuses


def wallets():
    result = []
    with engine.begin() as connection:
        if connection.execute(text("SELECT count(*) FROM users")).scalar_one():
            raise RuntimeError("Нагрузочная база должна быть пустой")
        for number in range(10):
            email = f"load{number}@example.com"
            user = connection.execute(text("INSERT INTO users (email, name) VALUES (:email, 'Покупатель') RETURNING id"),
                                      {"email": email}).scalar_one()
            wallet = connection.execute(text("INSERT INTO wallets (user_id, currency) VALUES (:user, 'usd') RETURNING id"),
                                        {"user": user}).scalar_one()
            result.append((email, wallet))
    return result


def prepare(customers, count):
    return [(email, topup) for email, wallet in customers for topup in make_topups(count, wallet)]


def transact(item):
    email, topup = item
    first = event(topup, "evt_load_" + uuid4().hex)
    assert call("webhook", "/api/webhooks/stripe", first, webhook=True)["status"] == "processed"
    assert call("webhook_duplicate", "/api/webhooks/stripe", first, webhook=True)["status"] == "duplicate"
    assert call("webhook_new_event", "/api/webhooks/stripe", event(topup, "evt_load_" + uuid4().hex),
                webhook=True)["status"] == "processed"
    order = call("create_order", f"/load/orders/{email}", {"request_id": str(uuid4()),
                                                              "title": "Нагрузочный заказ", "amount": 700})
    path = f"/load/orders/{email}/{order['id']}/pay"
    assert call("pay_order", path, {})["already_paid"] is False
    assert call("pay_duplicate", path, {})["already_paid"] is True


def phase(name, items):
    samples.clear()
    statuses.clear()
    start = time.perf_counter()
    with ThreadPoolExecutor(max_workers=50) as pool:
        list(pool.map(transact, items))
    duration = time.perf_counter() - start
    return {"phase": name, "operations": len(items), "workers": 50,
            "seconds": round(duration, 3), "http_requests": sum(statuses.values()),
            "requests_per_second": round(sum(statuses.values()) / duration, 2),
            "statuses": {f"{kind}:{code}": count for (kind, code), count in sorted(statuses.items())},
            "p95_ms": {kind: percentile(values, .95) for kind, values in sorted(samples.items())}}


def balances(expected, credits, debits):
    with engine.connect() as connection:
        rows = connection.execute(text("""
            SELECT w.id, w.balance, COALESCE(sum(l.amount), 0) AS ledger_sum,
                   count(l.id) FILTER (WHERE l.topup_id IS NOT NULL) AS credits,
                   count(l.id) FILTER (WHERE l.order_id IS NOT NULL) AS debits
            FROM wallets w LEFT JOIN ledger_entries l ON l.wallet_id = w.id
            GROUP BY w.id ORDER BY w.id
        """)).mappings().all()
        event_errors = connection.execute(text("SELECT count(*) FROM webhook_events WHERE status = 'error'")).scalar_one()
        bad_topups = connection.execute(text("""
            SELECT count(*) FROM topups t
            WHERE t.status <> 'succeeded' OR (SELECT count(*) FROM ledger_entries l WHERE l.topup_id = t.id) <> 1
        """)).scalar_one()
        bad_orders = connection.execute(text("""
            SELECT count(*) FROM orders o
            WHERE o.status <> 'paid' OR (SELECT count(*) FROM ledger_entries l WHERE l.order_id = o.id) <> 1
        """)).scalar_one()
    result = [{key: int(value) for key, value in dict(row).items()} for row in rows]
    if (len(result) != 10 or event_errors or bad_topups or bad_orders or
            any((row["balance"], row["ledger_sum"], row["credits"], row["debits"]) !=
                (expected, expected, credits, debits) for row in result)):
        raise RuntimeError(f"Нарушение баланса или статуса: {result}, события={event_errors}, "
                           f"пополнения={bad_topups}, заказы={bad_orders}")
    return {"wallets": len(result), "balance_each": expected, "ledger_sum_each": expected,
            "credits_each": credits, "debits_each": debits, "event_errors": event_errors,
            "incorrect_topups": bad_topups, "incorrect_orders": bad_orders}


def main():
    if os.getenv("POSTGRES_DB") != "payment_load_test" or os.getenv("POSTGRES_HOST") != "db":
        raise RuntimeError("Запуск разрешён только в отдельной нагрузочной базе")
    customers = wallets()
    baseline = prepare(customers, 30)
    baseline_result = phase("без сверки", baseline)
    baseline_result["database"] = balances(9000, 30, 30)
    missing = prepare(customers, 10)
    during = prepare(customers, 30)
    provider_intents = [event(topup, "evt_" + uuid4().hex)["data"]["object"] for _, topup in missing + during]
    call("configure", "/load/provider", provider_intents)
    with ThreadPoolExecutor(max_workers=1) as pool:
        start = time.perf_counter()
        future = pool.submit(call, "reconciliation", "/api/reconciliation", {})
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            with urlopen("http://app:8000/load/provider/state", timeout=5) as response:
                if json.load(response)["entered"]:
                    break
            if future.done():
                raise RuntimeError(f"Сверка завершилась до начала проверки: {future.result()}")
            time.sleep(0.05)
        else:
            raise RuntimeError("Сверка не обратилась к тестовому поставщику")
        try:
            racing_event = event(missing[0][1], "evt_load_" + uuid4().hex)
            assert call("racing_webhook", "/api/webhooks/stripe", racing_event, webhook=True)["status"] == "processed"
        finally:
            call("release", "/load/provider/release", {})
        during_result = phase("во время сверки", during)
        overlap = not future.done()
        reconciliation = future.result(timeout=120)
        reconciliation_seconds = time.perf_counter() - start
    if not overlap:
        raise RuntimeError("Сверка завершилась до конца нагрузочной серии")
    if reconciliation["status"] != "completed" or reconciliation["recovered"] != 99:
        raise RuntimeError(f"Неожиданный результат сверки: {reconciliation}")

    def delayed(item):
        result = call("late_webhook", "/api/webhooks/stripe",
                      event(item[1], "evt_late_" + uuid4().hex), webhook=True)
        return result["status"]

    with ThreadPoolExecutor(max_workers=50) as pool:
        late = Counter(pool.map(delayed, missing))
    if late != Counter({"processed": 100}):
        raise RuntimeError(f"Неожиданная обработка отложенных уведомлений: {late}")
    during_result["database"] = balances(28000, 70, 60)
    print(json.dumps({"baseline": baseline_result, "during": during_result,
                      "reconciliation": {"status": reconciliation["status"], "recovered": reconciliation["recovered"],
                                         "scanned_count": reconciliation["scanned_count"],
                                         "seconds": round(reconciliation_seconds, 3), "overlap_full_phase": overlap,
                                         "late_webhooks": dict(late)}}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
