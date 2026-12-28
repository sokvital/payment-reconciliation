"""Добавить границы и прогресс сверки Stripe."""

from alembic import op

revision = "20261228_03"
down_revision = "20261228_02"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE reconciliation_runs ADD COLUMN scan_from TIMESTAMPTZ")
    op.execute("ALTER TABLE reconciliation_runs ADD COLUMN scan_until TIMESTAMPTZ")
    op.execute("ALTER TABLE reconciliation_runs ADD COLUMN page_cursor TEXT")
    op.execute("ALTER TABLE reconciliation_runs ADD COLUMN scanned_count BIGINT NOT NULL DEFAULT 0")


def downgrade():
    op.execute("ALTER TABLE reconciliation_runs DROP COLUMN scanned_count")
    op.execute("ALTER TABLE reconciliation_runs DROP COLUMN page_cursor")
    op.execute("ALTER TABLE reconciliation_runs DROP COLUMN scan_until")
    op.execute("ALTER TABLE reconciliation_runs DROP COLUMN scan_from")
