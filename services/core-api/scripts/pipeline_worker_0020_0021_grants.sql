-- Alembic 0021 적용 후, 신규 워커를 시작하기 전에 기존 권한에 아래 권한을 추가한다.
-- 테이블 소유자 또는 GRANT 권한으로 접속한다.
-- psql -v ON_ERROR_STOP=1 -v worker_owner_role=OWNER_LOGIN -v worker_orm_role=ORM_LOGIN \
--   -f scripts/pipeline_worker_0020_0021_grants.sql
-- 두 변수에는 WORKER_OWNER_DATABASE_URL과 워커 DATABASE_URL의 실제 로그인 역할을 지정한다.
-- 기존 큐·슬롯·업무 테이블 권한은 이 스크립트에 포함하지 않는다.
BEGIN;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.pipeline_message_handoff TO :"worker_owner_role";
-- pipeline_audio_part에 테이블 단위 권한을 이미 받은 ORM 역할에는 이 열 권한도 적용된다.
-- 열별로 제한한 ORM 역할은 조회, 조각 초기화 및 원격 작업 번호 저장에 세 권한이 필요하다.
GRANT SELECT (stt_operation_name), INSERT (stt_operation_name), UPDATE (stt_operation_name)
ON TABLE public.pipeline_audio_part TO :"worker_orm_role";
COMMIT;
