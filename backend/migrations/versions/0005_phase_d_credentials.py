"""Add postgres and llm credential types for Phase D nodes."""

from alembic import op

revision = "0005_phase_d_credentials"
down_revision = "0004_phase_b_http_credentials"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE credentials DROP CONSTRAINT IF EXISTS credentials_type_check")
    op.execute(
        "ALTER TABLE credentials ADD CONSTRAINT credentials_type_check "
        "CHECK (type IN ('smtp', 'http_header', 'http_bearer', 'http_api_key', 'http_basic', 'mcp_auth', 'postgres', 'llm', 'generic'))"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE credentials DROP CONSTRAINT IF EXISTS credentials_type_check")
    op.execute(
        "ALTER TABLE credentials ADD CONSTRAINT credentials_type_check "
        "CHECK (type IN ('smtp', 'http_header', 'http_bearer', 'http_api_key', 'http_basic', 'mcp_auth', 'generic'))"
    )
