-- 0016 -> 0017 전환 전 읽기 전용 점검.
-- 구버전은 상태를 커밋한 뒤 큐에 발행했기 때문에 그 사이에 멈추면 UPLOADED, DELETING 영상이나
-- DELETING 프로젝트에 대응하는 메시지가 없는 행이 남는다. 신버전은 이런 행을 재요청으로 복구하지 않는다.
-- 이 파일은 SELECT만 실행한다. PGOPTIONS='-c default_transaction_read_only=on'로 실행하거나
-- scripts/preflight_0017_delivery.py check로 실행한다.
--
-- finding 값:
--   ORPHAN_UPLOADED          UPLOADED 영상인데 PREPROCESS_REQUEST 큐에 이 영상의 메시지가 없다.
--   ORPHAN_DELETING_VIDEO    DELETING 영상인데 DELETE_REQUEST 큐에 메시지가 없고,
--                            소속 프로젝트가 삭제 중이 아니라 프로젝트 메시지로도 덮이지 않는다.
--   ORPHAN_DELETING_PROJECT  DELETING 프로젝트인데 PROJECT_DELETE_REQUEST 큐에 메시지가 없다.
--   WAITING_*                큐에 메시지가 있어 정상 대기 중인 행의 개수(target_id 없음).
--                            삭제 중 프로젝트에 속한 DELETING 영상은 프로젝트 행의 점검 결과를 따른다.
--   INVISIBLE_MESSAGES       숨김 시간이 지나지 않은 메시지 수와 가장 늦은 재노출 시각(retry_after).
--   INVALID_MESSAGE          운영자 확인 대상이다. state는 큐 이름, target_id는 PGMQ 메시지 번호다.
-- archived_copies는 같은 대상이 보관 큐에 남아 있는 횟수다. 0보다 크면 발행 누락이 아니라
-- 처리 도중 중단이었을 수 있으니 운영자가 영상 상태와 산출물을 함께 확인한다.
WITH deliveries AS (
    SELECT 'PREPROCESS_REQUEST' AS queue_name, msg_id, vt, message FROM pgmq.q_preprocess_request
    UNION ALL SELECT 'DELETE_REQUEST', msg_id, vt, message FROM pgmq.q_delete_request
    UNION ALL SELECT 'PROJECT_DELETE_REQUEST', msg_id, vt, message FROM pgmq.q_project_delete_request
),
contract AS (
    SELECT '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$' AS uuid_pattern,
           ('^[0-9]{4}-[0-9]{2}-[0-9]{2}T([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]'
            || '([.][0-9]{1,6})?(Z|[+-]([01][0-9]|2[0-3]):[0-5][0-9])$') AS timestamp_pattern
),
validated AS (
    -- 기존 발행기가 쓰는 형식만 자동 승인한다. 그 밖의 형식은 운영자가 확인한다.
    SELECT d.*, (
        jsonb_typeof(message) = 'object'
        AND (message ->> 'message_type') = queue_name
        AND (message ->> 'payload_version') ~ '^v[0-9]+$'
        AND jsonb_typeof(message -> 'attempt') = 'number'
        AND (message ->> 'attempt') ~ '^[1-9][0-9]*$'
        AND (message ->> 'trace_id') ~* uuid_pattern
        AND (message ->> 'issued_at') ~ timestamp_pattern
        AND pg_input_is_valid(message ->> 'issued_at', 'timestamp with time zone')
        AND CASE WHEN queue_name = 'PROJECT_DELETE_REQUEST' THEN
            (message ->> 'project_id') ~* uuid_pattern
            AND (message -> 'video_ids' IS NULL OR message -> 'video_ids' = 'null'::jsonb)
        ELSE
            message ->> 'project_id' IS NULL
            AND CASE WHEN jsonb_typeof(message -> 'video_ids') = 'array' THEN
                jsonb_array_length(message -> 'video_ids') > 0
                AND NOT EXISTS (
                    SELECT FROM jsonb_array_elements_text(message -> 'video_ids') AS target(video_id)
                    WHERE (target.video_id ~* uuid_pattern) IS NOT TRUE
                )
            ELSE false END
        END
        AND CASE WHEN jsonb_typeof(message) = 'object' THEN
            NOT EXISTS (
                SELECT FROM jsonb_object_keys(message) AS field(name)
                WHERE field.name NOT IN (
                    'message_type', 'payload_version', 'attempt', 'trace_id', 'issued_at', 'project_id', 'video_ids'
                )
            )
        ELSE false END
    ) IS TRUE AS valid
    FROM deliveries AS d CROSS JOIN contract
),
waiting_video AS (
    SELECT q.queue_name, lower(target.video_id) AS video_id
    FROM validated AS q
    CROSS JOIN LATERAL jsonb_array_elements_text(
        CASE WHEN q.valid AND q.queue_name <> 'PROJECT_DELETE_REQUEST'
             THEN q.message -> 'video_ids' ELSE '[]'::jsonb END
    ) AS target(video_id)
),
uploaded AS (
    SELECT v.id, v.project_id, v.updated_at, w.message_count
    FROM video AS v
    LEFT JOIN (
        SELECT video_id, count(*) AS message_count FROM waiting_video
        WHERE queue_name = 'PREPROCESS_REQUEST' GROUP BY video_id
    ) AS w ON w.video_id = v.id::text
    WHERE v.status = 'UPLOADED'
),
deleting_video AS (
    SELECT v.id, v.project_id, v.updated_at, w.message_count,
           (p.id IS NOT NULL) AS in_deleting_project
    FROM video AS v
    LEFT JOIN project AS p ON p.id = v.project_id AND p.lifecycle_state = 'DELETING'
    LEFT JOIN (
        SELECT video_id, count(*) AS message_count FROM waiting_video
        WHERE queue_name = 'DELETE_REQUEST' GROUP BY video_id
    ) AS w ON w.video_id = v.id::text
    WHERE v.status = 'DELETING'
),
deleting_project AS (
    SELECT p.id, p.updated_at, w.message_count
    FROM project AS p
    LEFT JOIN (
        SELECT lower(message ->> 'project_id') AS project_id, count(*) AS message_count
        FROM validated WHERE valid AND queue_name = 'PROJECT_DELETE_REQUEST' GROUP BY 1
    ) AS w ON w.project_id = p.id::text
    WHERE p.lifecycle_state = 'DELETING'
),
findings AS (
    SELECT 'ORPHAN_UPLOADED' AS finding, u.id::text AS target_id, u.project_id::text AS project_id,
           'UPLOADED' AS state, u.updated_at AS updated_at, 1::bigint AS item_count,
           NULL::timestamptz AS retry_after,
           (SELECT count(*) FROM pgmq.a_preprocess_request AS a
            WHERE (a.message -> 'video_ids') @> jsonb_build_array(u.id::text)) AS archived_copies
    FROM uploaded AS u WHERE u.message_count IS NULL
    UNION ALL
    SELECT 'ORPHAN_DELETING_VIDEO', d.id::text, d.project_id::text, 'DELETING', d.updated_at, 1,
           NULL::timestamptz,
           (SELECT count(*) FROM pgmq.a_delete_request AS a
            WHERE (a.message -> 'video_ids') @> jsonb_build_array(d.id::text))
    FROM deleting_video AS d WHERE d.message_count IS NULL AND NOT d.in_deleting_project
    UNION ALL
    SELECT 'ORPHAN_DELETING_PROJECT', p.id::text, NULL, 'DELETING', p.updated_at, 1,
           NULL::timestamptz,
           (SELECT count(*) FROM pgmq.a_project_delete_request AS a
            WHERE a.message ->> 'project_id' = p.id::text)
    FROM deleting_project AS p WHERE p.message_count IS NULL
    UNION ALL
    SELECT 'WAITING_UPLOADED', NULL, NULL, 'UPLOADED', NULL::timestamptz, count(*),
           NULL::timestamptz, NULL::bigint
    FROM uploaded WHERE message_count IS NOT NULL
    UNION ALL
    SELECT 'WAITING_DELETING_VIDEO', NULL, NULL, 'DELETING', NULL::timestamptz, count(*),
           NULL::timestamptz, NULL::bigint
    FROM deleting_video WHERE message_count IS NOT NULL OR in_deleting_project
    UNION ALL
    SELECT 'WAITING_DELETING_PROJECT', NULL, NULL, 'DELETING', NULL::timestamptz, count(*),
           NULL::timestamptz, NULL::bigint
    FROM deleting_project WHERE message_count IS NOT NULL
    UNION ALL
    SELECT 'INVALID_MESSAGE', msg_id::text, NULL, queue_name, NULL::timestamptz, 1, vt, NULL::bigint
    FROM validated WHERE NOT valid
    UNION ALL
    SELECT 'INVISIBLE_MESSAGES', NULL, NULL, m.queue_name, NULL::timestamptz, count(*),
           max(m.vt), NULL::bigint
    FROM deliveries AS m
    WHERE m.vt > now()
    GROUP BY m.queue_name
)
SELECT finding, target_id, project_id, state, updated_at, item_count, retry_after, archived_copies
FROM findings
ORDER BY finding, updated_at NULLS LAST, target_id;
