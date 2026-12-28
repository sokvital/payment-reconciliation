"""Ручная и периодическая сверка пополнений с тестовым Stripe."""

import asyncio
from datetime import date, datetime, time, timedelta, timezone
import logging
import os
import time as clock

import stripe
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import text

from app.database import engine
from app.stripe_config import get_keys
from app.webhooks import apply_successful_topup

router = APIRouter(prefix="/api/reconciliation", tags=["Сверка"])
logger = logging.getLogger(__name__)
LOCK_ID = 73012541003


class ReconciliationRequest(BaseModel):
    from_date: date | None = None


class BusyError(Exception):
    pass


class StripeProvider:
    def __init__(self, secret):
        self.secret = secret

    def retrieve(self, intent_id):
        clock.sleep(0.1)
        return stripe.PaymentIntent.retrieve(intent_id, api_key=self.secret)

    def page(self, start, end, cursor):
        clock.sleep(0.1)
        params = {"limit": 100, "created": {"gte": int(start.timestamp()), "lte": int(end.timestamp())},
                  "api_key": self.secret}
        if cursor:
            params["starting_after"] = cursor
        return stripe.PaymentIntent.list(**params)


def record_intent(db, run_id, intent, expected_id=None):
    """Записать результат и, если необходимо, зачислить в одной транзакции."""
    intent_id = intent.get("id")
    if not isinstance(intent_id, str) or not intent_id.startswith("pi_"):
        raise ValueError("Некорректный ответ Stripe")
    metadata = intent.get("metadata") or {}
    reference = metadata.get("topup_id") if isinstance(metadata, dict) else None
    if expected_id is None and reference is None:
        return
    with db.begin() as connection:
        if connection.execute(text("""
            SELECT 1 FROM reconciliation_items WHERE run_id = :run AND stripe_payment_intent_id = :intent
        """), {"run": run_id, "intent": intent_id}).first():
            return
        topup_id = expected_id
        if topup_id is None and isinstance(reference, str) and reference.isascii() and reference.isdigit() and len(reference) <= 18:
            topup_id = int(reference)
        exists = None
        if topup_id is not None:
            exists = connection.execute(text("SELECT id FROM topups WHERE id = :id"), {"id": topup_id}).first()
        if not exists:
            outcome, detail = "mismatch", "Локальное пополнение не найдено"
            topup_id = None
        elif reference != str(topup_id):
            outcome, detail = "mismatch", "Идентификатор пополнения в Stripe не совпадает"
        elif intent.get("status") != "succeeded":
            outcome, detail = "pending", "Платёж ещё не подтверждён Stripe"
        else:
            error, credited = apply_successful_topup(connection, intent)
            outcome = "mismatch" if error else ("recovered" if credited else "already_applied")
            detail = error
        connection.execute(text("""
            INSERT INTO reconciliation_items (run_id, topup_id, stripe_payment_intent_id, outcome, details)
            VALUES (:run, :topup, :intent, :outcome, :details)
        """), {"run": run_id, "topup": topup_id, "intent": intent_id, "outcome": outcome, "details": detail})
        connection.execute(text("""
            UPDATE reconciliation_runs SET scanned_count = scanned_count + 1 WHERE id = :id
        """), {"id": run_id})


def run_reconciliation(trigger_type, from_date=None, db=engine, provider=None):
    """Выполнить один запуск; повторный проход безопасен после любого сбоя."""
    with db.connect().execution_options(isolation_level="AUTOCOMMIT") as lock:
        if not lock.execute(text("SELECT pg_try_advisory_lock(:id)"), {"id": LOCK_ID}).scalar_one():
            raise BusyError()
        run_id = None
        try:
            with db.begin() as connection:
                connection.execute(text("""
                    UPDATE reconciliation_runs SET status = 'failed', finished_at = now(),
                        error = 'Предыдущий запуск был прерван'
                    WHERE status = 'running'
                """))
                run_id = connection.execute(text("""
                    INSERT INTO reconciliation_runs (trigger_type, scan_until)
                    VALUES (:trigger, now()) RETURNING id
                """), {"trigger": trigger_type}).scalar_one()
            if provider is None:
                provider = StripeProvider(get_keys()[0])
            had_errors = False
            last_id = 0
            while True:
                with db.connect() as connection:
                    rows = connection.execute(text("""
                        SELECT id, stripe_payment_intent_id FROM topups
                        WHERE id > :last_id AND status IN ('pending', 'processing')
                          AND stripe_payment_intent_id IS NOT NULL ORDER BY id LIMIT 100
                    """), {"last_id": last_id}).all()
                if not rows:
                    break
                for row in rows:
                    last_id = row.id
                    try:
                        intent = provider.retrieve(row.stripe_payment_intent_id)
                        record_intent(db, run_id, intent, expected_id=row.id)
                    except stripe.StripeError:
                        had_errors = True
                        with db.begin() as connection:
                            connection.execute(text("""
                                INSERT INTO reconciliation_items
                                    (run_id, topup_id, stripe_payment_intent_id, outcome, details)
                                VALUES (:run, :topup, :intent, 'error', 'Ошибка запроса к Stripe')
                                ON CONFLICT (run_id, stripe_payment_intent_id) DO NOTHING
                            """), {"run": run_id, "topup": row.id, "intent": row.stripe_payment_intent_id})
            with db.connect() as connection:
                oldest = connection.execute(text("""
                    SELECT min(created_at) FROM topups
                    WHERE status IN ('pending', 'processing') AND stripe_payment_intent_id IS NULL
                """)).scalar_one()
                end = connection.execute(text("SELECT scan_until FROM reconciliation_runs WHERE id = :id"),
                                         {"id": run_id}).scalar_one()
            start = (datetime.combine(from_date, time.min, tzinfo=timezone.utc) if from_date
                     else datetime(1970, 1, 1, tzinfo=timezone.utc) if trigger_type == "manual"
                     else oldest - timedelta(minutes=10) if oldest else None)
            if start is not None:
                with db.begin() as connection:
                    connection.execute(text("UPDATE reconciliation_runs SET scan_from = :start WHERE id = :id"),
                                       {"start": start, "id": run_id})
                cursor = None
                while True:
                    page = provider.page(start, end, cursor)
                    entries = page.get("data", [])
                    for intent in entries:
                        record_intent(db, run_id, intent)
                    if not page.get("has_more"):
                        break
                    if not entries or not entries[-1].get("id") or entries[-1]["id"] == cursor:
                        raise ValueError("Некорректная пагинация Stripe")
                    cursor = entries[-1]["id"]
                    with db.begin() as connection:
                        connection.execute(text("UPDATE reconciliation_runs SET page_cursor = :cursor WHERE id = :id"),
                                           {"cursor": cursor, "id": run_id})
            with db.begin() as connection:
                mismatches = connection.execute(text("""
                    SELECT count(*) FROM reconciliation_items WHERE run_id = :id AND outcome IN ('mismatch', 'error')
                """), {"id": run_id}).scalar_one()
                status = "partial" if had_errors or mismatches else "completed"
                connection.execute(text("""
                    UPDATE reconciliation_runs SET status = :status, finished_at = now() WHERE id = :id
                """), {"status": status, "id": run_id})
        except Exception:
            logger.error("Не удалось завершить сверку; проверьте соединение с базой и Stripe")
            if run_id is None:
                raise
            if run_id is not None:
                with db.begin() as connection:
                    connection.execute(text("""
                        UPDATE reconciliation_runs SET status = 'failed', finished_at = now(),
                            error = 'Ошибка сверки; повторите запуск и проверьте журнал приложения'
                        WHERE id = :id
                    """), {"id": run_id})
        finally:
            lock.execute(text("SELECT pg_advisory_unlock(:id)"), {"id": LOCK_ID})
    return run_id


def get_run(run_id, db=engine):
    with db.connect() as connection:
        run = connection.execute(text("""
            SELECT id, trigger_type, status, started_at, finished_at, error, scan_from, scan_until,
                   scanned_count FROM reconciliation_runs WHERE id = :id
        """), {"id": run_id}).mappings().first()
        if not run:
            return None
        items = connection.execute(text("""
            SELECT i.topup_id, i.stripe_payment_intent_id, i.outcome, i.details, t.amount, t.currency
            FROM reconciliation_items i LEFT JOIN topups t ON t.id = i.topup_id
            WHERE i.run_id = :id ORDER BY (i.outcome = 'recovered') DESC, i.id LIMIT 100
        """), {"id": run_id}).mappings().all()
        counts = connection.execute(text("""
            SELECT count(*) AS total, count(*) FILTER (WHERE outcome = 'recovered') AS recovered
            FROM reconciliation_items WHERE run_id = :id
        """), {"id": run_id}).mappings().one()
    return {**dict(run), **dict(counts), "items": [dict(item) for item in items]}


@router.post("")
def manual_reconciliation(request: ReconciliationRequest):
    if request.from_date and request.from_date > datetime.now(timezone.utc).date():
        raise HTTPException(400, "Начальная дата не может быть в будущем")
    try:
        run_id = run_reconciliation("manual", request.from_date)
    except BusyError:
        raise HTTPException(409, "Сверка уже выполняется") from None
    return get_run(run_id)


@router.get("")
def recent_runs(offset: int = Query(default=0, ge=0), limit: int = Query(default=10, ge=1, le=100),
                before_id: int | None = Query(default=None, ge=1)):
    with engine.connect() as connection:
        ids = connection.execute(text("""
            SELECT id FROM reconciliation_runs WHERE CAST(:before AS BIGINT) IS NULL OR id < :before
            ORDER BY id DESC LIMIT :limit OFFSET :offset
        """), {"offset": offset, "limit": limit, "before": before_id}).scalars().all()
    return [get_run(run_id) for run_id in ids]


@router.get("/{run_id}/items")
def list_run_items(run_id: int, offset: int = Query(default=0, ge=0),
                   limit: int = Query(default=100, ge=1, le=100)):
    with engine.connect() as connection:
        if not connection.execute(text("SELECT 1 FROM reconciliation_runs WHERE id = :id"), {"id": run_id}).first():
            raise HTTPException(404, "Сверка не найдена")
        rows = connection.execute(text("""
            SELECT i.topup_id, i.stripe_payment_intent_id, i.outcome, i.details, t.amount, t.currency
            FROM reconciliation_items i LEFT JOIN topups t ON t.id = i.topup_id
            WHERE i.run_id = :id ORDER BY (i.outcome = 'recovered') DESC, i.id
            LIMIT :limit OFFSET :offset
        """), {"id": run_id, "offset": offset, "limit": limit}).mappings().all()
    return [dict(row) for row in rows]


async def reconciliation_loop():
    interval = max(30, int(os.getenv("RECONCILIATION_INTERVAL_SECONDS", "300")))
    trigger = "startup"
    while True:
        try:
            await asyncio.to_thread(run_reconciliation, trigger)
        except BusyError:
            logger.info("Сверка уже выполняется")
        except Exception:
            logger.error("Ошибка запуска фоновой сверки")
        trigger = "scheduled"
        await asyncio.sleep(interval)
