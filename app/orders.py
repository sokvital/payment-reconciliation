"""Оплата заказов и просмотр истории демонстрационного покупателя."""

from uuid import UUID

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field, StrictInt, field_validator
from sqlalchemy import text

from app.database import engine

router = APIRouter(prefix="/api", tags=["Заказы и история"])
DEMO_EMAIL = "demo@example.com"


class OrderCreate(BaseModel):
    request_id: UUID
    title: str = Field(min_length=1, max_length=120)
    amount: StrictInt = Field(ge=1, le=99999999)

    @field_validator("title", mode="before")
    @classmethod
    def normalize_title(cls, value):
        return value.strip() if isinstance(value, str) else value


def create_order(request, db=engine, email=DEMO_EMAIL):
    with db.begin() as connection:
        wallet_id = connection.execute(text("""
            SELECT w.id FROM wallets w JOIN users u ON u.id = w.user_id
            WHERE u.email = :email AND w.currency = 'usd'
        """), {"email": email}).scalar_one_or_none()
        if wallet_id is None:
            raise HTTPException(404, "Кошелёк покупателя не найден")
        connection.execute(text("""
            INSERT INTO orders (wallet_id, currency, title, amount, request_id)
            VALUES (:wallet, 'usd', :title, :amount, :request_id)
            ON CONFLICT (request_id) DO NOTHING
        """), {"wallet": wallet_id, "title": request.title, "amount": request.amount,
                "request_id": request.request_id})
        order = connection.execute(text("""
            SELECT id, wallet_id, title, amount, currency, status, created_at
            FROM orders WHERE request_id = :request_id
        """), {"request_id": request.request_id}).one()
        if order.wallet_id != wallet_id or order.title != request.title or order.amount != request.amount:
            raise HTTPException(409, "Этот запрос уже использован для другого заказа")
    return {"id": order.id, "title": order.title, "amount": str(order.amount),
            "currency": order.currency, "status": order.status, "created_at": order.created_at}


@router.post("/orders")
def create(request: OrderCreate):
    return create_order(request, db=engine)


def pay_order(order_id, db=engine, email=DEMO_EMAIL):
    with db.begin() as connection:
        order = connection.execute(text("""
            SELECT o.id, o.wallet_id, o.amount, o.currency, o.status
            FROM orders o JOIN wallets w ON w.id = o.wallet_id JOIN users u ON u.id = w.user_id
            WHERE o.id = :id AND u.email = :email AND w.currency = 'usd' FOR UPDATE OF o
        """), {"id": order_id, "email": email}).first()
        if order is None:
            raise HTTPException(404, "Заказ не найден")
        if order.status == "paid":
            return {"status": "paid", "already_paid": True}
        if order.status != "pending":
            raise HTTPException(409, "Заказ недоступен для оплаты")
        balance = connection.execute(text("""
            UPDATE wallets SET balance = balance - :amount
            WHERE id = :wallet AND currency = :currency AND balance >= :amount RETURNING balance
        """), {"wallet": order.wallet_id, "currency": order.currency, "amount": order.amount}).scalar_one_or_none()
        if balance is None:
            available = connection.execute(text("""
                SELECT balance FROM wallets WHERE id = :wallet AND currency = :currency FOR UPDATE
            """), {"wallet": order.wallet_id, "currency": order.currency}).scalar_one_or_none()
            if available is not None and available < order.amount:
                raise HTTPException(409, "Недостаточно средств на балансе", headers={
                    "X-Missing-Amount": str(order.amount - available),
                    "X-Missing-Currency": order.currency,
                })
            raise HTTPException(409, "Баланс изменился. Повторите оплату")
        connection.execute(text("""
            INSERT INTO ledger_entries (wallet_id, order_id, amount)
            VALUES (:wallet, :order, :amount)
        """), {"wallet": order.wallet_id, "order": order.id, "amount": -order.amount})
        connection.execute(text("UPDATE orders SET status = 'paid' WHERE id = :id"), {"id": order.id})
    return {"status": "paid", "already_paid": False}


@router.post("/orders/{order_id}/pay")
def pay(order_id: int):
    return pay_order(order_id, db=engine)


def page(query, before_id, limit):
    with engine.connect() as connection:
        rows = connection.execute(text(query), {"email": DEMO_EMAIL, "before": before_id,
                                                "limit": limit + 1}).mappings().all()
    items = [dict(row) for row in rows[:limit]]
    for item in items:
        item["amount"] = str(item["amount"])
    return {"items": items, "next_before": items[-1]["id"] if len(rows) > limit else None}


@router.get("/orders")
def orders(before_id: int | None = Query(default=None, ge=1), limit: int = Query(default=25, ge=1, le=100)):
    return page("""
        SELECT o.id, o.title, o.amount, o.currency, o.status, o.created_at
        FROM orders o JOIN wallets w ON w.id = o.wallet_id JOIN users u ON u.id = w.user_id
        WHERE u.email = :email AND w.currency = 'usd' AND (CAST(:before AS BIGINT) IS NULL OR o.id < :before)
        ORDER BY o.id DESC LIMIT :limit
    """, before_id, limit)


@router.get("/topups")
def topups(before_id: int | None = Query(default=None, ge=1), limit: int = Query(default=25, ge=1, le=100)):
    return page("""
        SELECT t.id, t.amount, t.currency, t.status, t.created_at,
               EXISTS (SELECT 1 FROM reconciliation_items i WHERE i.topup_id = t.id AND i.outcome = 'recovered') AS recovered
        FROM topups t JOIN wallets w ON w.id = t.wallet_id JOIN users u ON u.id = w.user_id
        WHERE u.email = :email AND w.currency = 'usd' AND (CAST(:before AS BIGINT) IS NULL OR t.id < :before)
        ORDER BY t.id DESC LIMIT :limit
    """, before_id, limit)


@router.get("/ledger")
def ledger(before_id: int | None = Query(default=None, ge=1), limit: int = Query(default=25, ge=1, le=100)):
    return page("""
        SELECT l.id, l.amount, w.currency, l.created_at, l.topup_id, l.order_id, o.title AS order_title,
               EXISTS (SELECT 1 FROM reconciliation_items i WHERE i.topup_id = l.topup_id AND i.outcome = 'recovered') AS recovered
        FROM ledger_entries l JOIN wallets w ON w.id = l.wallet_id JOIN users u ON u.id = w.user_id
        LEFT JOIN orders o ON o.id = l.order_id
        WHERE u.email = :email AND w.currency = 'usd' AND (CAST(:before AS BIGINT) IS NULL OR l.id < :before)
        ORDER BY l.id DESC LIMIT :limit
    """, before_id, limit)
