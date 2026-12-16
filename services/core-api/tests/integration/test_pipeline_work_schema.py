import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from tests.support import SessionFactory


@pytest.mark.asyncio
async def test_pipeline_work_tables_and_active_run_index_exist(
    session_factory: SessionFactory,
) -> None:
    async with session_factory() as session:
        table_rows = await session.execute(
            text(
                """
                SELECT table_name
                FROM information_schema.tables
                WHERE table_schema = 'public'
                  AND table_name LIKE 'pipeline_%'
                """
            )
        )
        index_rows = await session.execute(
            text(
                """
                SELECT indexname, indexdef
                FROM pg_indexes
                WHERE schemaname = 'public'
                  AND tablename IN ('pipeline_run', 'pipeline_chunk_work', 'vector_index_entry',
                                    'transcript_segment', 'chunk', 'asset')
                """
            )
        )

    names = {row.table_name for row in table_rows}
    assert "pipeline_stage_schedule" not in names
    assert names >= {
        "pipeline_run",
        "pipeline_audio_part",
        "pipeline_chunk_work",
        "pipeline_embedding_batch",
        "pipeline_consumer_slot",
        "pipeline_message_handoff",
        "pipeline_worker_policy",
    }
    indexes = {row.indexname: row.indexdef for row in index_rows}
    assert "uq_pipeline_run_active_video" in indexes
    assert "idx_pipeline_chunk_work_batch" in indexes
    assert "idx_vector_index_entry_video" in indexes
    assert "idx_transcript_segment_video" in indexes
    assert {"idx_pipeline_chunk_work_chunk", "idx_vector_index_entry_chunk", "idx_chunk_keyframe_asset",
            "idx_chunk_video", "idx_asset_video"} <= indexes.keys()
    assert "WHERE is_active" in indexes["uq_pipeline_run_active_video"]


@pytest.mark.asyncio
async def test_pipeline_run_accepts_cancelled_state(
    session_factory: SessionFactory,
) -> None:
    async with session_factory() as session:
        video_id = await session.scalar(
            text(
                """
                INSERT INTO video (user_id, title, category, input_type, status)
                VALUES (gen_random_uuid(), 'cancelled run test', 'GENERAL', 'LOCAL_FILE', 'DELETING')
                RETURNING id
                """
            )
        )
        run_id = await session.scalar(
            text(
                """
                INSERT INTO pipeline_run (video_id, pipeline_version)
                VALUES (:video_id, 'v1')
                RETURNING id
                """
            ),
            {"video_id": video_id},
        )
        await session.execute(
            text(
                """
                UPDATE pipeline_run
                SET status = 'CANCELLED',
                    is_active = false,
                    normalization_status = 'CANCELLED',
                    normalization_cancelled_at = NOW()
                WHERE id = :run_id
                """
            ),
            {"run_id": run_id},
        )
        await session.commit()


@pytest.mark.asyncio
async def test_video_accepts_work_unit_failed_stage(
    session_factory: SessionFactory,
) -> None:
    async with session_factory() as session:
        await session.execute(
            text(
                """
                INSERT INTO video (
                    user_id, title, category, input_type, status, failed_stage
                )
                VALUES (
                    gen_random_uuid(),
                    'transcription failure test',
                    'GENERAL',
                    'LOCAL_FILE',
                    'FAILED',
                    'TRANSCRIBE_PART'
                )
                """
            )
        )
        await session.commit()


@pytest.mark.asyncio
async def test_pipeline_work_schema_rejects_duplicate_active_runs(
    session_factory: SessionFactory,
) -> None:
    async with session_factory() as session:
        video_id = await session.scalar(
            text(
                """
                INSERT INTO video (user_id, title, category, input_type, status)
                VALUES (gen_random_uuid(), 'pipeline schema test', 'GENERAL', 'LOCAL_FILE', 'PENDING')
                RETURNING id
                """
            )
        )
        await session.execute(
            text(
                """
                INSERT INTO pipeline_run (video_id, pipeline_version)
                VALUES (:video_id, 'v1')
                """
            ),
            {"video_id": video_id},
        )
        await session.commit()

        with pytest.raises(IntegrityError):
            await session.execute(
                text(
                    """
                    INSERT INTO pipeline_run (video_id, pipeline_version)
                    VALUES (:video_id, 'v2')
                    """
                ),
                {"video_id": video_id},
            )
        await session.rollback()


@pytest.mark.asyncio
@pytest.mark.parametrize(("slot", "owner", "message_id"), [(2, None, 22), (2, 3, None), (1, 2, 22)])
async def test_slots_require_unique_position_and_paired_ownership(session_factory, slot, owner, message_id):
    insert = text("""
        INSERT INTO pipeline_consumer_slot(queue_name, slot, owner, message_id)
        VALUES ('NORMALIZE_VIDEO', :slot, :owner, :message)
    """)
    async with session_factory() as session:
        await session.execute(insert, {"slot": 1, "owner": 1, "message": 21})
        with pytest.raises(IntegrityError):
            await session.execute(insert, {"slot": slot, "owner": owner, "message": message_id})
        await session.rollback()


@pytest.mark.asyncio
async def test_pipeline_message_handoff_enforces_positive_count_and_unique_receipt(
    session_factory: SessionFactory,
) -> None:
    insert = text("""
        INSERT INTO pipeline_message_handoff(queue_name, message_id, handoff_count)
        VALUES (:queue, :message_id, :count)
    """)
    async with session_factory() as session:
        with pytest.raises(IntegrityError):
            await session.execute(insert, {"queue": "NORMALIZE_VIDEO", "message_id": 10, "count": 0})
        await session.rollback()

        await session.execute(insert, {"queue": "NORMALIZE_VIDEO", "message_id": 10, "count": 1})
        with pytest.raises(IntegrityError):
            await session.execute(insert, {"queue": "NORMALIZE_VIDEO", "message_id": 10, "count": 2})
        await session.rollback()
