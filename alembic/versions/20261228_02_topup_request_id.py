"""Добавить идентификатор запроса на пополнение."""

from alembic import op

revision = "20261228_02"
down_revision = "20261228_01"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE topups ADD COLUMN request_id UUID UNIQUE")


def downgrade():
    op.execute("ALTER TABLE topups DROP COLUMN request_id")
