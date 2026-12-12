"""Add schedule trigger support, synchronous webhook responses, and Celery task tracking."""

from alembic import op

revision = "0003_phase_a_triggers_and_cancel"
down_revision = "0002_execution_created_at"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE executions DROP CONSTRAINT IF EXISTS executions_trigger_type_check")
    op.execute(
        "ALTER TABLE executions ADD CONSTRAINT executions_trigger_type_check "
        "CHECK (trigger_type IN ('manual', 'webhook', 'schedule'))"
    )
    op.execute("ALTER TABLE executions ADD COLUMN IF NOT EXISTS celery_task_id text")
    op.execute("ALTER TABLE executions ADD COLUMN IF NOT EXISTS webhook_response jsonb")
    op.execute("ALTER TABLE workflows ADD COLUMN IF NOT EXISTS last_scheduled_at timestamptz")
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_workflows_active_schedule "
        "ON workflows (is_active) WHERE is_active = true"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_workflows_active_schedule")
    op.execute("ALTER TABLE workflows DROP COLUMN IF EXISTS last_scheduled_at")
    op.execute("ALTER TABLE executions DROP COLUMN IF EXISTS webhook_response")
    op.execute("ALTER TABLE executions DROP COLUMN IF EXISTS celery_task_id")
    op.execute("ALTER TABLE executions DROP CONSTRAINT IF EXISTS executions_trigger_type_check")
    op.execute(
        "ALTER TABLE executions ADD CONSTRAINT executions_trigger_type_check "
        "CHECK (trigger_type IN ('manual', 'webhook'))"
    )
