"""Store the accepted Google STT operation before waiting for its result."""

import sqlalchemy as sa
from alembic import op

revision = "0021_stt_operation_checkpoint"
down_revision = "0020_pipeline_message_handoff"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("pipeline_audio_part", sa.Column("stt_operation_name", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("pipeline_audio_part", "stt_operation_name")
