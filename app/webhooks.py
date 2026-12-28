"""Приём событий Stripe и однократное зачисление пополнений."""

import json
import logging
import os
from pathlib import Path

import stripe
from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import text
from starlette.concurrency import run_in_threadpool

from app.database import engine

router = APIRouter(prefix="/api", tags=["Вебхуки"])
logger = logging.getLogger(__name__)


def signing_secret():
    secret = os.getenv("STRIPE_WEBHOOK_SECRET", "").strip()
    path = os.getenv("STRIPE_WEBHOOK_SECRET_FILE")
    if not secret and path:
        try:
            secret = Path(path).read_text(encoding="utf-8").strip()
        except OSError:
            pass
    if not secret.startswith("whsec_"):
        raise HTTPException(503, "Секрет подписи вебхука не настроен")
    return secret


def verify_event(payload, signature, secret):
    try:
        return stripe.Webhook.construct_event(payload, signature, secret)
    except (ValueError, stripe.SignatureVerificationError):
        raise HTTPException(400, "Некорректное событие или подпись вебхука") from None


def sanitized(value):
    if isinstance(value, dict):
        return {key: ("[скрыто]" if key == "client_secret" else sanitized(item))
                for key, item in value.items()}
    if isinstance(value, list):
        return [sanitized(item) for item in value]
    return value


def apply_successful_topup(connection, intent):
    """Зачислить платёж внутри транзакции вызывающего кода."""
    metadata = intent.get("metadata") or {}
    topup_id = metadata.get("topup_id") if isinstance(metadata, dict) else None
    intent_id = intent.get("id")
    if not isinstance(topup_id, str) or not topup_id.isascii() or not topup_id.isdigit() or len(topup_id) > 18:
        return "Не указан корректный идентификатор пополнения", False
    if not isinstance(intent_id, str) or not intent_id.startswith("pi_"):
        return "Некорректный идентификатор PaymentIntent", False
    topup = connection.execute(text("""
        SELECT id, wallet_id, amount, currency, stripe_payment_intent_id, request_id
        FROM topups WHERE id = :id FOR UPDATE
    """), {"id": int(topup_id)}).first()
    if topup is None:
        return "Пополнение не найдено", False
    if (intent.get("object") != "payment_intent" or intent.get("livemode") is not False
            or intent.get("status") != "succeeded" or intent.get("amount") != topup.amount
            or intent.get("amount_received") != topup.amount or intent.get("currency") != topup.currency):
        return "Статус, сумма, валюта или режим платежа не совпадают", False
    if topup.stripe_payment_intent_id not in (None, intent_id):
        return "PaymentIntent не соответствует пополнению", False
    request_reference = metadata.get("topup_request_id")
    if (request_reference is not None and request_reference != str(topup.request_id)):
        return "Идентификатор запроса не соответствует пополнению", False
    if topup.stripe_payment_intent_id is None and (topup.request_id is None or request_reference != str(topup.request_id)):
        return "Нельзя надёжно связать PaymentIntent с пополнением", False
    other = connection.execute(text("""
        SELECT id FROM topups WHERE stripe_payment_intent_id = :intent AND id <> :id
    """), {"intent": intent_id, "id": topup.id}).first()
    if other:
        return "PaymentIntent уже связан с другим пополнением", False
    if topup.stripe_payment_intent_id is None:
        connection.execute(text("""
            UPDATE topups SET stripe_payment_intent_id = :intent WHERE id = :id
        """), {"intent": intent_id, "id": topup.id})
    entry = connection.execute(text("""
        INSERT INTO ledger_entries (wallet_id, topup_id, amount)
        VALUES (:wallet, :topup, :amount)
        ON CONFLICT (topup_id) DO NOTHING RETURNING id
    """), {"wallet": topup.wallet_id, "topup": topup.id, "amount": topup.amount}).first()
    if entry:
        connection.execute(text("UPDATE wallets SET balance = balance + :amount WHERE id = :id"),
                           {"amount": topup.amount, "id": topup.wallet_id})
    connection.execute(text("UPDATE topups SET status = 'succeeded', updated_at = now() WHERE id = :id"),
                       {"id": topup.id})
    return None, entry is not None


def process_event(event, db_engine=engine):
    event_id, event_type = event.get("id"), event.get("type")
    if not isinstance(event_id, str) or not event_id.startswith("evt_") or not isinstance(event_type, str):
        raise ValueError("Некорректный идентификатор или тип события")
    with db_engine.begin() as connection:
        inserted = connection.execute(text("""
            INSERT INTO webhook_events (stripe_event_id, event_type, payload)
            VALUES (:id, :type, CAST(:payload AS JSONB))
            ON CONFLICT (stripe_event_id) DO NOTHING RETURNING id
        """), {"id": event_id, "type": event_type,
                "payload": json.dumps(sanitized(event), ensure_ascii=False)}).first()
        if not inserted:
            return "duplicate"
        error = None
        status = "ignored"
        if event.get("livemode") is not False:
            status, error = "error", "Событие не относится к тестовому режиму"
        elif event_type == "payment_intent.succeeded":
            data = event.get("data")
            intent = data.get("object") if isinstance(data, dict) else None
            if not isinstance(intent, dict):
                error = "Событие не содержит PaymentIntent"
            else:
                error, _ = apply_successful_topup(connection, intent)
            status = "error" if error else "processed"
        connection.execute(text("""
            UPDATE webhook_events SET status = :status, error = :error, processed_at = now()
            WHERE id = :id
        """), {"status": status, "error": error, "id": inserted.id})
    if error:
        logger.warning("Событие Stripe отклонено: %s; причина: %s", event_id, error)
    return status


@router.post("/webhooks/stripe")
async def stripe_webhook(request: Request):
    payload = await request.body()
    event = verify_event(payload, request.headers.get("Stripe-Signature", ""), signing_secret())
    try:
        result = await run_in_threadpool(process_event, dict(event))
    except ValueError:
        raise HTTPException(400, "Некорректное событие Stripe") from None
    return {"status": result}
