"""Index incoming references checked when a video and its artifacts are removed."""
from alembic import op

revision = "0019_pipeline_references"
down_revision = "0018_pipeline_io"
branch_labels = None
depends_on = None

INDEXES = (
    ("idx_pipeline_chunk_work_chunk", "pipeline_chunk_work", "chunk_id"),
    ("idx_vector_index_entry_chunk", "vector_index_entry", "chunk_id"),
    ("idx_chunk_keyframe_asset", "chunk", "keyframe_asset_id"),
    ("idx_chunk_video", "chunk", "video_id"),
    ("idx_asset_video", "asset", "video_id"),
)


def upgrade() -> None:
    for name, table, column in INDEXES:
        op.create_index(name, table, [column])


def downgrade() -> None:
    for name, table, _ in reversed(INDEXES):
        op.drop_index(name, table_name=table)
