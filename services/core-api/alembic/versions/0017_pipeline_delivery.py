"""Replace dispatch history with durable consumer slots."""
from alembic import op

revision = "0017_pipeline_delivery"
down_revision = "0016_pipeline_failed_stages"
branch_labels = None
depends_on = None


def _require_drained() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM pipeline_run WHERE is_active AND status = 'RUNNING') THEN
                RAISE EXCEPTION 'Drain pipeline runs and stop workers before changing delivery protocol';
            END IF;
        END $$;
    """)


def upgrade() -> None:
    _require_drained()
    op.drop_table("pipeline_stage_schedule")
    op.execute("""
        CREATE TABLE pipeline_worker_policy (
            singleton boolean PRIMARY KEY CHECK (singleton),
            limits jsonb NOT NULL
        )
    """)
    op.execute("""
        CREATE TABLE pipeline_consumer_slot (
            queue_name text NOT NULL,
            slot integer NOT NULL,
            owner integer,
            message_id bigint,
            PRIMARY KEY (queue_name, slot),
            CHECK ((owner IS NULL) = (message_id IS NULL))
        )
    """)


def downgrade() -> None:
    _require_drained()
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM pipeline_consumer_slot WHERE owner IS NOT NULL) THEN
                RAISE EXCEPTION 'Drain consumer slots before downgrade';
            END IF;
        END $$;
    """)
    op.drop_table("pipeline_consumer_slot")
    op.drop_table("pipeline_worker_policy")
    op.execute("""
        CREATE TABLE pipeline_stage_schedule (
            pipeline_run_id uuid REFERENCES pipeline_run(id) ON DELETE CASCADE,
            stage text NOT NULL,
            last_dispatched_at timestamptz,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (pipeline_run_id, stage),
            CONSTRAINT ck_pipeline_stage_schedule_stage CHECK (
                stage IN ('NORMALIZE_VIDEO','TRANSCRIBE_PART','ASSEMBLE_CHUNKS','ENRICH_CHUNK','EMBED_BATCH')
            )
        )
    """)
