"""Добавить защиту от повторного создания заказа."""

from alembic import op

revision = "20261228_04"
down_revision = "20261228_03"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE orders ADD COLUMN request_id UUID UNIQUE")


def downgrade():
    op.execute("ALTER TABLE orders DROP COLUMN request_id")
