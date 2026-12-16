"""SQL for finding and requeueing quarantined delete requests.

A quarantined delivery is archived in PGMQ and keeps its pipeline_message_handoff row.
Requeueing removes that row and sends the archived payload again in one statement, so a
repeated or concurrent run cannot publish a second copy.
"""

from src.schemas.messages import MessageType

QUARANTINABLE_QUEUES = (MessageType.DELETE_REQUEST, MessageType.PROJECT_DELETE_REQUEST)


def _archive_table(queue: MessageType) -> str:
    if queue not in QUARANTINABLE_QUEUES:
        raise ValueError("Only delete queues keep quarantined receipts")
    return f"pgmq.a_{queue.value.lower()}"


def list_quarantined_sql(queue: MessageType) -> str:
    """Statement with $1 = queue name returning the quarantined receipts."""
    return f"""
        SELECT h.message_id, h.handoff_count, a.enqueued_at, a.archived_at, a.message
        FROM pipeline_message_handoff h
        JOIN {_archive_table(queue)} a ON a.msg_id = h.message_id
        WHERE h.queue_name = $1
        ORDER BY h.message_id
    """


def requeue_quarantined_sql(queue: MessageType) -> str:
    """Statement with $1 = queue name, $2 = message_id returning the new message id."""
    return f"""
        WITH claimed AS (
            DELETE FROM pipeline_message_handoff h
            USING {_archive_table(queue)} a
            WHERE h.queue_name = $1 AND h.message_id = $2 AND a.msg_id = h.message_id
            RETURNING a.message
        )
        SELECT pgmq.send($1, message) AS new_message_id FROM claimed
    """
