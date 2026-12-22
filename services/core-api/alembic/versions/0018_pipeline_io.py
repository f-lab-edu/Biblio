"""Index per-video assembly and the batch membership joins."""
from alembic import op

revision = "0018_pipeline_io"
down_revision = "0017_pipeline_delivery"
branch_labels = None
depends_on = None

INDEXES = (
    ("idx_pipeline_chunk_work_batch", "pipeline_chunk_work", "embedding_batch_id"),
    ("idx_transcript_segment_video", "transcript_segment", "video_id"),
    ("idx_vector_index_entry_video", "vector_index_entry", "video_id"),
)


def upgrade() -> None:
    for name, table, column in INDEXES:
        op.create_index(name, table, [column])


def downgrade() -> None:
    for name, table, _ in INDEXES:
        op.drop_index(name, table_name=table)
