"""Создание тестового пополнения без изменения баланса."""

from datetime import datetime, timedelta, timezone
from uuid import UUID

import stripe
from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field, StrictInt
from sqlalchemy import text

from app.database import engine
from app.stripe_config import get_keys


router = APIRouter(prefix="/api", tags=["Пополнения"])


class TopupRequest(BaseModel):
    request_id: UUID
    amount: StrictInt = Field(ge=50, le=99999999)


def settings():
    try:
        return get_keys()
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from None


def retrieve_intent(intent_id, secret):
    try:
        return stripe.PaymentIntent.retrieve(intent_id, api_key=secret)
    except stripe.StripeError:
        raise HTTPException(502, "Stripe недоступен или отклонил запрос. Повторите позже.") from None


def validate_intent(intent, topup):
    if (intent.livemode or intent.amount != topup.amount or intent.currency != topup.currency
            or intent.metadata.get("topup_id") != str(topup.id)
            or (intent.metadata.get("topup_request_id") is not None
                and intent.metadata.get("topup_request_id") != str(topup.request_id))):
        raise HTTPException(409, "Данные платежа Stripe не совпадают с пополнением")


@router.get("/wallet")
def wallet():
    with engine.connect() as connection:
        row = connection.execute(text("""
            SELECT w.balance, w.currency FROM wallets w JOIN users u ON u.id = w.user_id
            WHERE u.email = 'demo@example.com' AND w.currency = 'usd'
        """)).first()
    if row is None:
        raise HTTPException(404, "Сначала создайте тестовые данные")
    return {"balance": row.balance, "balance_exact": str(row.balance), "currency": row.currency}


@router.post("/topups")
def create_topup(request: TopupRequest, response: Response):
    response.headers["Cache-Control"] = "no-store"
    secret, publishable = settings()
    with engine.begin() as connection:
        wallet_id = connection.execute(text("""
            SELECT w.id FROM wallets w JOIN users u ON u.id = w.user_id
            WHERE u.email = 'demo@example.com' AND w.currency = 'usd'
        """)).scalar_one_or_none()
        if wallet_id is None:
            raise HTTPException(404, "Сначала создайте тестовые данные")
        connection.execute(text("""
            INSERT INTO topups (wallet_id, currency, amount, request_id)
            VALUES (:wallet_id, 'usd', :amount, :request_id)
            ON CONFLICT (request_id) DO NOTHING
        """), {"wallet_id": wallet_id, "amount": request.amount, "request_id": request.request_id})
        topup = connection.execute(text("""
            SELECT id, wallet_id, amount, currency, stripe_payment_intent_id, created_at, request_id
            FROM topups WHERE request_id = :request_id
        """), {"request_id": request.request_id}).one()
        if topup.wallet_id != wallet_id or topup.amount != request.amount:
            raise HTTPException(409, "Этот запрос уже использован с другой суммой")

    if topup.stripe_payment_intent_id:
        intent = retrieve_intent(topup.stripe_payment_intent_id, secret)
    else:
        if datetime.now(timezone.utc) - topup.created_at >= timedelta(hours=23):
            raise HTTPException(409, "Истёк срок безопасного повтора; требуется сверка с Stripe")
        try:
            intent = stripe.PaymentIntent.create(
                amount=topup.amount, currency=topup.currency,
                payment_method_types=["card"],
                metadata={"topup_id": str(topup.id), "topup_request_id": str(topup.request_id)},
                api_key=secret, idempotency_key=f"topup-{request.request_id}",
            )
        except stripe.StripeError:
            raise HTTPException(502, "Не удалось создать платёж Stripe. Повторите тот же запрос.") from None
        validate_intent(intent, topup)
        with engine.begin() as connection:
            connection.execute(text("""
                UPDATE topups SET stripe_payment_intent_id = :intent, updated_at = now()
                WHERE id = :id AND stripe_payment_intent_id IS NULL
            """), {"id": topup.id, "intent": intent.id})
            saved = connection.execute(text("SELECT stripe_payment_intent_id FROM topups WHERE id = :id"),
                                       {"id": topup.id}).scalar_one()
            if saved != intent.id:
                raise HTTPException(409, "Обнаружено расхождение идентификаторов платежа")
    validate_intent(intent, topup)
    return {"id": topup.id, "client_secret": intent.client_secret,
            "publishable_key": publishable, "stripe_status": intent.status}


@router.get("/topups/{topup_id}")
def get_topup(topup_id: int, response: Response):
    response.headers["Cache-Control"] = "no-store"
    secret, _ = settings()
    with engine.connect() as connection:
        topup = connection.execute(text("""
            SELECT t.id, t.amount, t.currency, t.status, t.stripe_payment_intent_id, t.request_id
            FROM topups t JOIN wallets w ON w.id = t.wallet_id JOIN users u ON u.id = w.user_id
            WHERE t.id = :id AND u.email = 'demo@example.com'
        """), {"id": topup_id}).first()
    if topup is None:
        raise HTTPException(404, "Пополнение не найдено")
    stripe_status = None
    if topup.stripe_payment_intent_id:
        intent = retrieve_intent(topup.stripe_payment_intent_id, secret)
        validate_intent(intent, topup)
        stripe_status = intent.status
    return {"id": topup.id, "amount": topup.amount, "currency": topup.currency,
            "status": topup.status, "stripe_status": stripe_status}
