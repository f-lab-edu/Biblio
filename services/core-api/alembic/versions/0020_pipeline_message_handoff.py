"""Track per-message abnormal worker handoffs separately from business retries."""
from alembic import op

revision = "0020_pipeline_message_handoff"
down_revision = "0019_pipeline_references"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE pipeline_message_handoff (
            queue_name text NOT NULL,
            message_id bigint NOT NULL,
            handoff_count integer NOT NULL,
            PRIMARY KEY (queue_name, message_id),
            CONSTRAINT ck_pipeline_message_handoff_count CHECK (handoff_count > 0)
        )
    """)


def downgrade() -> None:
    op.drop_table("pipeline_message_handoff")
