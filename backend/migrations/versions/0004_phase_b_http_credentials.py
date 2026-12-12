"""Expand credential types for reusable HTTP authentication."""

from alembic import op

revision = "0004_phase_b_http_credentials"
down_revision = "0003_phase_a_triggers_and_cancel"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE credentials DROP CONSTRAINT IF EXISTS credentials_type_check")
    op.execute(
        "ALTER TABLE credentials ADD CONSTRAINT credentials_type_check "
        "CHECK (type IN ('smtp', 'http_header', 'http_bearer', 'http_api_key', 'http_basic', 'mcp_auth', 'generic'))"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE credentials DROP CONSTRAINT IF EXISTS credentials_type_check")
    op.execute(
        "ALTER TABLE credentials ADD CONSTRAINT credentials_type_check "
        "CHECK (type IN ('smtp', 'http_header', 'mcp_auth', 'generic'))"
    )
