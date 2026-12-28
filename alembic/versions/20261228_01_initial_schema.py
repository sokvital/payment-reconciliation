"""Создать таблицы кошельков, заказов и сверки.

Идентификатор: 20261228_01
"""

from alembic import op


revision = "20261228_01"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE users (
            id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            email TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
    op.execute("""
        CREATE TABLE wallets (
            id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(id),
            currency VARCHAR(3) NOT NULL CHECK (currency ~ '^[a-z]{3}$'),
            balance BIGINT NOT NULL DEFAULT 0 CHECK (balance >= 0),
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            UNIQUE (user_id, currency),
            UNIQUE (id, currency)
        )
    """)
    op.execute("""
        CREATE TABLE orders (
            id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            wallet_id BIGINT NOT NULL,
            currency VARCHAR(3) NOT NULL,
            title TEXT NOT NULL,
            amount BIGINT NOT NULL CHECK (amount > 0),
            status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'paid', 'cancelled')),
            demo_code TEXT UNIQUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            FOREIGN KEY (wallet_id, currency) REFERENCES wallets(id, currency),
            UNIQUE (id, wallet_id)
        )
    """)
    op.execute("""
        CREATE TABLE topups (
            id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            wallet_id BIGINT NOT NULL,
            currency VARCHAR(3) NOT NULL,
            amount BIGINT NOT NULL CHECK (amount > 0),
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'processing', 'succeeded', 'cancelled')),
            stripe_payment_intent_id TEXT UNIQUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            FOREIGN KEY (wallet_id, currency) REFERENCES wallets(id, currency),
            UNIQUE (id, wallet_id)
        )
    """)
    op.execute("""
        CREATE TABLE ledger_entries (
            id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            wallet_id BIGINT NOT NULL REFERENCES wallets(id),
            topup_id BIGINT UNIQUE,
            order_id BIGINT UNIQUE,
            amount BIGINT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            FOREIGN KEY (topup_id, wallet_id) REFERENCES topups(id, wallet_id),
            FOREIGN KEY (order_id, wallet_id) REFERENCES orders(id, wallet_id),
            CHECK ((topup_id IS NOT NULL AND order_id IS NULL AND amount > 0)
                OR (topup_id IS NULL AND order_id IS NOT NULL AND amount < 0))
        )
    """)
    op.execute("""
        CREATE FUNCTION reject_ledger_changes() RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'Записи журнала операций нельзя изменять или удалять';
        END;
        $$ LANGUAGE plpgsql
    """)
    op.execute("""
        CREATE TRIGGER ledger_entries_immutable
        BEFORE UPDATE OR DELETE ON ledger_entries
        FOR EACH ROW EXECUTE FUNCTION reject_ledger_changes()
    """)
    op.execute("""
        CREATE TABLE webhook_events (
            id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            stripe_event_id TEXT NOT NULL UNIQUE,
            event_type TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'received'
                CHECK (status IN ('received', 'processed', 'ignored', 'error')),
            payload JSONB NOT NULL,
            error TEXT,
            received_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            processed_at TIMESTAMPTZ
        )
    """)
    op.execute("""
        CREATE TABLE reconciliation_runs (
            id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            trigger_type TEXT NOT NULL CHECK (trigger_type IN ('manual', 'scheduled', 'startup')),
            status TEXT NOT NULL DEFAULT 'running'
                CHECK (status IN ('running', 'completed', 'partial', 'failed')),
            started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            finished_at TIMESTAMPTZ,
            error TEXT
        )
    """)
    op.execute("""
        CREATE TABLE reconciliation_items (
            id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            run_id BIGINT NOT NULL REFERENCES reconciliation_runs(id),
            topup_id BIGINT REFERENCES topups(id),
            stripe_payment_intent_id TEXT NOT NULL,
            outcome TEXT NOT NULL CHECK (outcome IN ('recovered', 'already_applied', 'pending', 'mismatch', 'error')),
            details TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            UNIQUE (run_id, stripe_payment_intent_id)
        )
    """)
    op.execute("CREATE INDEX ix_orders_wallet_id ON orders (wallet_id)")
    op.execute("CREATE INDEX ix_topups_pending ON topups (created_at) WHERE status IN ('pending', 'processing')")
    op.execute("CREATE INDEX ix_ledger_wallet_created ON ledger_entries (wallet_id, created_at, id)")
    op.execute("CREATE INDEX ix_reconciliation_items_topup_id ON reconciliation_items (topup_id)")


def downgrade():
    op.execute("DROP TABLE reconciliation_items")
    op.execute("DROP TABLE reconciliation_runs")
    op.execute("DROP TABLE webhook_events")
    op.execute("DROP TABLE ledger_entries")
    op.execute("DROP FUNCTION reject_ledger_changes()")
    op.execute("DROP TABLE topups")
    op.execute("DROP TABLE orders")
    op.execute("DROP TABLE wallets")
    op.execute("DROP TABLE users")
