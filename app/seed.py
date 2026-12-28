"""Создание демонстрационного пользователя и заказов."""

from sqlalchemy import text

from app.database import engine


def main():
    with engine.begin() as connection:
        connection.execute(text("""
            INSERT INTO users (email, name)
            VALUES ('demo@example.com', 'Тестовый покупатель')
            ON CONFLICT (email) DO NOTHING
        """))
        user_id = connection.execute(
            text("SELECT id FROM users WHERE email = 'demo@example.com'")
        ).scalar_one()
        connection.execute(text("""
            INSERT INTO wallets (user_id, currency) VALUES (:user_id, 'usd')
            ON CONFLICT (user_id, currency) DO NOTHING
        """), {"user_id": user_id})
        wallet_id = connection.execute(text("""
            SELECT id FROM wallets WHERE user_id = :user_id AND currency = 'usd'
        """), {"user_id": user_id}).scalar_one()
        orders = [
            {"code": "demo-book", "title": "Книга", "amount": 2500},
            {"code": "demo-headphones", "title": "Наушники", "amount": 8000},
            {"code": "demo-keyboard", "title": "Клавиатура", "amount": 8000},
        ]
        for order in orders:
            connection.execute(text("""
                INSERT INTO orders (wallet_id, currency, title, amount, demo_code)
                VALUES (:wallet_id, 'usd', :title, :amount, :code)
                ON CONFLICT (demo_code) DO NOTHING
            """), {**order, "wallet_id": wallet_id})
    print("Тестовый пользователь, кошелёк и заказы готовы.")


if __name__ == "__main__":
    main()
