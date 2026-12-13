# 파이프라인 경합·재시도·복구 실험

완료 조건 7개를 모두 충족했다. 워커를 강제 종료한 10회 모두 재시작 후 26편이 전부 READY가 됐다. 저장한 STT와 가짜 응답을 사용한 정상 처리량 중앙값은 분당 15.416편에서 18.687편으로 **21.22% 증가**했다. 워커 수와 단계별 동시 처리 수는 유지했다. [작업의 출발점과 수정 전 문제 요약](starting-point.md)

| 검증 항목 | 최종 결과 |
|---|---|
| 데드락 | 수정 전에 실패한 STT 완료와 임베딩 재배정 테스트가 각각 100회 연속 통과했다. 정상 5회의 교착은 22건에서 0건으로 줄었다. |
| 재시도 | 일시적 오류는 1초, 2초 후 같은 메시지로 재시도한다. 첫 시도를 포함해 기본 3회가 상한이다. 잘못된 STT 응답은 한 번에 종료했다. |
| 강제 종료 | 마지막 STT 저장 직후 1회와 임의 시점 9회에서 매회 26편 모두 READY가 됐다. 별도 영구 실패 실험에서는 오류를 넣은 한 편만 실패했다. |
| 중복 | 저장 중복은 0건이었다. 강제 종료 실험의 가짜 AI 중복 호출은 STT 78회, Vision 10회, 임베딩 0회였다. |
| 상태와 큐 발행 | 실제 PGMQ 발행 직후 오류를 냈을 때 완료 상태와 다음 작업 배정이 취소됐고 큐에 남은 메시지는 0건이었다. |
| 정상 처리량 | 전후 5회씩 같은 조건으로 측정했다. 허용 하한은 수정 전 중앙값의 95%인 분당 14.645편이다. |
| 전체 테스트 | 기존 323개에서 수정 후 341개, 실제 호출 제한 테스트 추가 후 344개가 통과했다. 건너뛴 테스트는 0개다. `live-tests.log`에 최종 결과가 있다. |

## 정상 처리량

각 회차에 영상 26편이 모두 READY가 됐다. 시간은 초, 처리량은 분당 영상 수다. 전후 측정 원본은 `artifacts/load-tests/2026-12-pipeline-contention/` 아래 `runs/before-normal/`, `runs/verified-normal/`에 있다.

| 회차 | 수정 전 시간 | 수정 후 시간 | 수정 전 처리량 | 수정 후 처리량 | 수정 전 교착 | 수정 후 교착 |
|---:|---:|---:|---:|---:|---:|---:|
| 1 | 101.993 | 83.482 | 15.29510 | 18.68672 | 3 | 0 |
| 2 | 100.812 | 83.749 | 15.47439 | 18.62702 | 1 | 0 |
| 3 | 101.194 | 83.183 | 15.41600 | 18.75381 | 7 | 0 |
| 4 | 99.955 | 84.199 | 15.60707 | 18.52743 | 7 | 0 |
| 5 | 115.225 | 82.891 | 13.53868 | 18.81996 | 4 | 0 |
| **중앙값** | **101.194** | **83.482** | **15.41600** | **18.68672** | **4** | **0** |

중간 측정인 `after-normal`에서는 교착이 사라졌지만 처리량 중앙값은 분당 15.133편으로 기준보다 1.83% 낮았다. 정규화가 끝나고 다음 작업을 배정하기까지 정기 스캔을 기다리는 구간이 있었다. 영상별 마지막 프레임 업로드 시작부터 다음 영상의 길이 확인 시작까지 25개 간격의 합계는 회차별로 18.42, 16.31, 14.36, 13.08, 11.89초였다.

완료 트랜잭션에서 바로 다음 영상을 배정하자 같은 간격의 합계가 1.53, 1.37, 1.10, 1.37, 1.22초로 줄었다. 이 구간에는 DB 저장과 큐 조회 시간도 포함된다. 중간 측정 이후 임베딩 잠금과 오디오 없는 입력 처리도 바뀌었으므로 처리량 변화 전체를 한 가지 수정의 효과로 해석할 수는 없다.

## 한 편으로 재현한 장애와 수정 결과

| 조건 | 수정 전 | 수정 후 | 원자료 |
|---|---|---|---|
| STT 완료와 배정이 같은 영상을 처리 | PostgreSQL 교착으로 실패 | 같은 테스트 100회 연속 통과 | `before-postgres.log`, `verified-100.log` |
| 기존 임베딩 배치를 다시 배정할 때 같은 영상과 실행 행을 잠금 | PostgreSQL 교착으로 실패 | 같은 테스트 100회 연속 통과 | `before-recovered-batch.log`, `verified-batch-100.log` |
| 정규화 시간 초과 2회 | 11.947초, 11.932초 간격. 34.376초에 READY | 1.095초, 2.101초 간격. 13.129초에 READY | `before-retry.log`, `after-retry.log` |
| 정규화 시간 초과 지속 | 배달 제한이 없었음 | 3회 호출 후 FAILED. 실행 중인 작업 0건 | `after-exhaust.log` |
| STT 응답에 시작보다 이른 종료 시각 주입 | 해당 조각 3회 호출 후 ValueError | 1회 호출 후 INVALID_TRANSCRIPTION_TIMESTAMP | `before-invalid.log`, `after-invalid.log` |
| 마지막 STT 커밋 직후 SIGKILL | 재시작 20초 뒤에도 조립 1/2, PROCESSING | 조립 2/2, 첫 시작부터 10.303초에 READY | `runs/before-last/01/`, `runs/after-last-single/01/` |

STT 교착 회귀 테스트는 영상 한 편에서 첫 조각을 RUNNING, 두 번째를 READY로 만들고 배정 트랜잭션이 단계 잠금을 먼저 잡게 한다. 별도 연결에서 첫 조각을 완료하는 동안 `pg_locks`와 `pg_blocking_pids`로 실제 대기를 확인한 뒤 두 번째 조각을 배정한다. 100회 모두 첫 조각의 저장 경로와 두 번째 조각의 메시지 ID, 발행 횟수 1회까지 검증했다. 기존 임베딩 배치의 경우 한 연결에서 영상 행을 먼저 잠그고 다른 연결이 배정을 위해 그 행을 기다리면 첫 연결이 실행 행도 잠그게 했다. 수정 전에는 두 번째 연결이 이미 실행 행을 잠가 교착이 발생했다.

재시도 간격은 정규화 단계에서 영상 길이 확인을 시작한 시각끼리 비교했다. 7,200초 설정도 별도의 실제 PGMQ 테스트에서 실패 직후 남은 시간과 동일 ID의 재배달을 검증했다.

오디오 트랙이 없는 0.2초짜리 입력도 실제 FFmpeg로 확인했다. 기존에는 `RuntimeError`로 재시도 대상이었다. 수정 후에는 `MISSING_AUDIO_STREAM`으로 바로 종료한다. 근거는 `before-no-audio.log`, `after-no-audio.log`에 있다.

## 강제 종료와 재시작

전용 프로세스에서 워커를 실행했다. 첫 회에는 첫 영상의 마지막 STT 저장 트랜잭션이 커밋되고 조립이 시작되기 직전에 SIGKILL을 보냈다. 나머지 9회는 난수 시드 `20261213`으로 워커 실행 후 6~69초 구간에서 시점을 뽑았다. 각 회차마다 종료 코드가 `-9`이고 처리 중인 영상이 있는지 확인한 뒤 새 워커를 띄웠다.

| 원자료 | 종료 시점 | 전체 시간(초) | READY | STT 중복 | Vision 중복 | 임베딩 중복 | 저장 중복 |
|---|---|---:|---:|---:|---:|---:|---:|
| `after-last/01` | 마지막 STT 저장 직후 | 95.879 | 26 | 6 | 0 | 0 | 0 |
| `after-random/01` | 23.875초 | 95.121 | 26 | 8 | 0 | 0 | 0 |
| `after-random/02` | 24.020초 | 94.919 | 26 | 8 | 0 | 0 | 0 |
| `after-random/03` | 39.069초 | 96.041 | 26 | 8 | 0 | 0 | 0 |
| `after-random/04` | 35.608초 | 95.688 | 26 | 8 | 3 | 0 | 0 |
| `after-random/05` | 55.190초 | 95.815 | 26 | 8 | 3 | 0 | 0 |
| `after-random/06` | 60.953초 | 95.906 | 26 | 8 | 0 | 0 | 0 |
| `after-random/07` | 43.387초 | 95.288 | 26 | 8 | 4 | 0 | 0 |
| `after-random/08` | 13.540초 | 95.564 | 26 | 8 | 0 | 0 | 0 |
| `after-random/09` | 27.688초 | 95.868 | 26 | 8 | 0 | 0 | 0 |

전체 시간에는 종료 전 실행과 재시작 시간이 모두 들어간다. 첫 회의 `killed.json`을 보면 첫 영상은 두 조각이 모두 저장됐고 조립은 1개만 끝난 상태였다. 재시작 후 저장된 두 조각을 다시 전사하지 않고 조립을 마쳤다. 이 회차에 중복된 STT 6회는 다른 영상의 조각에서 발생했다.

정상 전후 10회와 강제 종료 10회의 결과는 회차마다 오디오 128조각, 후보 프레임 572개, 자막 구간 6,301개, 청크·자산·벡터 각각 264개였다. 종료 시 실행 중이거나 배정만 된 작업은 0건이었다.

영구 실패는 `after-permanent/01`에서 별도로 확인했다. 첫 영상의 0번 조각에 끝 시각이 시작 시각보다 이른 응답을 넣었다. 86.141초 뒤 25편이 READY였고, 해당 영상 한 편만 `TRANSCRIBE_PART` 단계에서 `INVALID_TRANSCRIPTION_TIMESTAMP`로 실패했다. 문제 조각 호출은 한 번이었다.

## 실제 Gemini·GCS·임베딩 연동

정상 처리와 워커 강제 종료 후 재시작을 각각 한 번 실행했다. 두 번 모두 영상 2편이 READY가 됐다. 실행마다 청크 19개 전부에 설명, OCR, 태그와 1,024차원 벡터가 저장됐다. 교착, 저장 중복, 같은 실행 안에서의 Gemini·임베딩 중복 호출은 각각 0건이었다.

| 조건 | 시간 | READY | Gemini | BGE-M3 | 저장한 벡터 |
|---|---:|---:|---:|---:|---:|
| 정상 처리 | 27.059초 | 2/2 | 19회 | 19회 | 19개 |
| 마지막 STT 저장 직후 SIGKILL 및 재시작 | 33.468초 | 2/2 | 19회 | 19회 | 19개 |

재시작 실험에서 첫 영상은 두 조각이 모두 저장됐고 한 조각만 조립된 시점에 종료됐다. 새 프로세스가 저장된 결과를 사용해 조립을 마쳤다. 다른 영상에서 처리 중이던 6개 조각은 저장한 STT 응답을 다시 재생했다.

### 실제 호출과 예상 비용

- Gemini는 `global`의 `gemini-3.5-flash-lite`에 **42/50회** 전송했고 모두 HTTP 200을 받았다. 두 실험 외에 임베딩 모델명 검증 오류로 중단된 첫 실행의 4회도 포함한다. 초기 실행에서는 빈 모델명이 임베딩 배치에 전달돼 두 영상이 실패했다. 이후 도구에서 시작 전에 모델명을 검사하고 서버의 `bge-m3`를 사용했다.
- 응답에 기록된 입력 49,812토큰과 나머지 6,099토큰에 [평가셋 문서](../2026-12-local-rebuild/2026-12-09-검색-테스트-데이터-재구축-계획.md)의 100만 토큰당 $0.30과 $2.50을 각각 적용하면 Gemini 비용은 **약 $0.0302**다. GCS 요청·데이터 전송료는 별도이며 실제 청구액은 확인하지 않았다.
- GCS에서 확인한 HTTP 응답은 총 265건이다. 조회 성공 94건, 아직 없는 결과 조회 30건, 생성 성공 69건, 중복 생성 차단 3건, 삭제 성공 69건이다. 세 실행마다 같은 이름으로 다른 내용을 쓰면 HTTP 412가 반환되고 첫 내용이 유지됐다. 실행별 임시 경로의 객체 69개는 세대 번호를 확인해 모두 삭제했다. 평가셋 원본은 읽기만 했다.
- 로컬 BGE-M3의 `/embed`는 사전 확인 1건을 포함해 39건 모두 성공했다. 실제 STT와 Claude 호출은 각각 0회다. 임베딩 컨테이너는 정지 상태로 복구했다.

### 범위와 근거

입력은 재생 목록의 첫 두 영상이다. 영상 길이와 미디어 추출 단계는 기존 재생 도구를 사용했다. STT 결과는 원본 영상 ID와 조각 번호로 연결했다. 보강 단계에서 원본 실행에 저장된 GCS JPEG를 직접 내려받아 Gemini에 보냈다. 원본 동영상 다운로드, 서명 URL, 실제 FFmpeg 추출 및 실제 STT는 이 실험에서 검증하지 않았다. 재시작 시점은 STT 저장 직후 한 곳이므로 Gemini 전송 도중 종료할 때도 중복 호출이 없다고 볼 수는 없다.

- 원자료는 `artifacts/load-tests/2026-12-pipeline-contention/`의 `live-verified.json`, `live-preflight.jsonl`, `live/<실험 UUID>/`에 있다. `live-verified.json`의 `normal`은 초기 설정 오류, `normal-bge`와 `last-bge`는 실제 서버를 연결한 두 실행이다.
- `tools/contention/limited_vision.py`는 전송 직전에 `gemini-attempts.log`를 잠가 일련번호를 기록하고 디스크에 반영한 뒤 요청을 보낸다. 프로세스가 재시작돼도 누적값을 사용한다. 50회에 도달하거나 기록이 손상되면 추가 전송을 차단한다. 동시 요청과 시간 초과를 포함한 상한 테스트 3개와 전체 테스트 344개가 통과했다. 건너뛴 테스트는 0개다.
- `services/pipeline-worker`에서 `GCP_PROJECT_ID`, `GCS_VIDEO_BUCKET_NAME`, `LIVE_EMBEDDING_MODEL=bge-m3`와 기존 Google 인증, 로컬 8081번 임베딩 서버를 사용했다. 오디오 설정은 300초와 5초다. 실행 명령은 `timeout -k 25 500 .venv/bin/python -m tools.contention.live normal`과 마지막 인자를 `last`로 바꾼 명령이다. 현재 남은 8회로는 19개 청크를 전부 다시 처리할 수 없다.

## 가짜 응답을 사용한 부하 실험의 호출 수와 비용

무인 부하 실험 35회 동안 Google 인증을 차단했다. 이 실험의 실제 외부 API 호출은 0회였고 예상 비용은 **$0**이다. 위 실제 연동 실험은 별도로 집계했다.

아래 수치는 재생 도구가 기록한 호출 횟수다. 괄호 속 중복은 전체 횟수에 포함된다. 저장소 조회에는 다운로드와 존재 여부 확인이, 쓰기에는 업로드와 조건부 생성이 들어간다.

| 실험 | STT | Vision | 임베딩 | 저장소 조회 | 저장소 쓰기 | 삭제 |
|---|---:|---:|---:|---:|---:|---:|
| 수정 전 정상 5회 | 640 (0) | 1,332 (12) | 611 (4) | 2,653 (58) | 5,473 (13) | 0 (0) |
| 수정 후 정상 5회 | 640 (0) | 1,320 (0) | 699 (0) | 2,622 (27) | 5,460 (0) | 0 (0) |
| 강제 종료 10회 | 1,358 (78) | 2,650 (10) | 1,401 (0) | 5,330 (140) | 10,930 (10) | 0 (0) |
| 영구 실패 1회 | 128 (0) | 257 (0) | 121 (0) | 515 (5) | 1,084 (0) | 1 (0) |
| 준비·중간 점검을 포함한 전체 35회 | 3,550 (80) | 7,171 (22) | 3,521 (4) | 14,346 (291) | 29,623 (23) | 2 (0) |

재시작 시 응답을 저장하기 전에 중단된 요청은 다시 호출될 수 있다. 강제 종료 10회에서 저장소의 중복은 다운로드 62회, 존재 확인 78회, 조건부 생성 10회였다. 조건부 생성은 같은 경로에 파일을 두 개 만들지 않는다. 임베딩은 여러 청크를 한 배치에 묶기 때문에 처리한 청크 수가 같아도 배치 호출 수가 달라진다.

## 원인과 변경

### 1. 행과 단계 잠금을 잡는 순서가 달랐다

기존 배정기는 단계별 PostgreSQL advisory lock을 잡은 뒤 `video` 행을 잠갔다. 반대로 STT 완료 처리는 영상과 실행, 조각 행을 잠근 뒤 다음 작업을 배정하며 단계 잠금을 요청했다. 둘이 동시에 실행되면 서로가 잠금을 풀어 주기를 기다렸다. `before-postgres.log`에서 한 연결은 TRANSCRIBE_PART 잠금을, 다른 연결은 그 연결이 쥔 행을 기다렸다.

| 처리 경로 | 행을 읽거나 변경하기 전에 확보하는 단계 잠금 |
|---|---|
| 정규화 완료 | NORMALIZE_VIDEO |
| 정규화 중 조각 저장, STT 완료 | TRANSCRIBE_PART |
| 정규화·STT 실패 | NORMALIZE_VIDEO, TRANSCRIBE_PART |
| 보강 완료·실패, 임베딩 실패 | EMBED_BATCH, ENRICH_CHUNK |
| 임베딩 시작·입력 조회·완료·기한 만료 복구 | EMBED_BATCH |

여러 단계를 함께 처리하면 단계 이름순으로 잠근다. 서로 다른 단계가 여러 영상을 반대 순서로 처리할 때는 `FOR UPDATE SKIP LOCKED`로 잠긴 영상을 건너뛴다. 건너뛴 작업은 READY 상태를 유지하므로 이후 배정이나 정기 복구가 다시 선택할 수 있다. 기존 임베딩 배치도 영상 행을 먼저 잠근 뒤 실행과 작업 행을 잠근다. 정규화가 끝나면 다음 정규화 요청도 같은 트랜잭션에서 배정한다.

상태를 저장한 뒤 별도 트랜잭션에서 발행하면 두 작업 사이에 워커가 종료될 수 있다. 기존 `SqlAlchemyPipelineDispatchUnitOfWork`에서 잠금을 먼저 확보하고, 같은 세션으로 상태 변경과 `pgmq.send`를 실행한다. 실제 큐에 발행한 직후 예외를 던진 테스트에서 첫 조각은 RUNNING, 다음 조각은 READY로 돌아갔고 큐 길이는 0이었다. 정규화 완료 시 발행이 실패한 경우에도 현재 영상은 RUNNING, 다음 영상은 READY 상태였다.

### 2. 실패한 메시지가 정상 작업과 같은 시간 동안 숨겨졌다

소비자가 예외를 받으면 메시지를 그대로 뒀다. 정규화 기본값은 7,200초, STT 4,200초, 보강 120초, 임베딩 300초다. 새 메시지를 발행하면 식별자와 읽은 횟수가 바뀐다. 기존 메시지의 `pgmq.set_vt`만 조정해 작업과 메시지의 연결을 유지한다.

- 일시적인 실패는 첫 시도 포함 기본 3회까지 처리한다. `read_ct`에 따라 1초, 2초 뒤에 다시 보인다. `STAGE_MAX_DELIVERY_ATTEMPTS`를 늘리면 간격은 두 배씩 늘어나 최대 32초다. 이 상한은 메시지 배달 기준이다. 외부 어댑터 내부 재시도는 별도다.
- 잘못된 입력·타임스탬프, 재시도 불가 응답과 대부분의 HTTP 4xx 오류는 즉시 종료한다. HTTP 408, 425, 429와 5xx는 재시도 대상이다. Gemini는 한 요청으로 세 필드를 받으므로 첫 요청이 실패하면 나머지 필드를 구하려고 같은 요청을 반복하지 않는다.
- 최종 실패는 영상과 실행에 기록하고, 같은 실행에서 남은 작업은 취소한다. 진행 중인 외부 요청 자체를 회수할 수는 없다. 이미 완료된 결과는 유지한다. 이전에 실패한 실행에서 남은 RUNNING 행은 새 정규화 배정과 영상 삭제를 막지 않는다.
- 워커가 오류를 처리하기 전에 종료되면 이미 읽은 메시지는 원래 재노출 기한까지 기다릴 수 있다. 정상 작업의 기한을 일괄 단축하면 처리가 진행 중인 작업도 중복 실행될 수 있어 기본값은 유지했다.

### 3. 마지막 조각 커밋과 조립 호출 사이에 복구 경로가 없었다

마지막 조각을 DB에 반영하면 그 조각은 COMPLETED다. 재배달된 메시지는 이미 끝난 조각이라 건너뛰며, 기존 복구 스캔도 조립을 호출하지 않았다. 이제 정기 복구 시 정규화가 끝났고 다음 조립 순번의 결과가 저장된 활성 실행을 찾는다. 삭제 중이거나 조립이 끝난 영상은 제외한다.

기존 `TranscriptAssemblyCoordinator.advance`가 저장된 결과를 읽고 이어서 조립한다. 저장 직전에 영상과 실행을 다시 잠그고 조각·청크 순번과 결과 식별자를 대조한다. 그사이 다른 작업이 진행됐으면 최신 상태를 읽는다. 조립에 실패할 때도 순번이 바뀌지 않은 경우에만 실패를 기록한다. 별도 큐나 DB 마이그레이션은 필요하지 않았다.

## 측정 범위

기준 코드는 `39857a3`이다. 별도 프로세스에서 실제 `create_production_bootstrap`을 실행했다. PostgreSQL과 PGMQ는 `biblio-pipe-db`의 마이그레이션 0016이 적용된 `app`을 사용했다. 새 영상 26편의 전처리 요청을 한꺼번에 발행했다. 워커 프로세스를 띄우기 직전부터 모든 영상이 최종 상태가 될 때까지 0.05초 간격으로 관찰했다. 정상 처리량은 READY 영상 수를 경과 시간(분)으로 나눈 값이다. 표는 실행기가 기록한 처리량을 썼고, 검증기는 소수점 셋째 자리까지 저장한 초 단위 시간으로 다시 계산했다. 두 값 모두 소수점 셋째 자리에서 같은 중앙값을 보였다.

| 항목 | 전후 공통 조건 |
|---|---|
| 입력 | 575.887분, 원본 ID와 조각 번호로 연결한 chirp_3 결과 128개. 조각 300초, 겹침 5초 |
| 동시 처리 | 정규화 1, STT 8, 보강 4, 임베딩 1 |
| 지연 | 정규화 2.55초, STT 4.6초, Vision 0.18초, 임베딩 0.03초 |
| 메시지가 다시 보이기까지의 시간 | 정규화와 STT 12초씩, 보강과 임베딩 5초씩 |
| 조회 주기 | 큐 0.1초, 복구 1초 |

지연은 [평가셋 처리 시간 분석](../2026-12-local-rebuild/2026-12-11-평가셋-처리-중-발견한-파이프라인-문제.md#처리-시간-분석)의 단계별 중앙값을 10분의 1로 줄였다. 정규화는 화면 추출에 0.96초를 배분하고 남은 시간을 오디오 조각에 나눴다. 실제 DB와 로컬 파일 처리 시간은 추가된다. 가짜 영상·저장소·Vision·임베딩과 기존 STT 결과를 사용하므로 외부 서비스의 지연 분포나 실제 운영 처리량은 이 수치로 추정할 수 없다.

강제 종료 실험의 복구 시간에는 단축한 메시지 재노출 시간과 스캔 주기가 반영된다. 운영 설정에서의 복구 소요 시간은 별도로 측정해야 한다.

### 저장 결과와 호출을 세는 방법

- DB는 영상별 실행, 실행별 오디오·프레임·청크 번호, 영상별 자막·청크 번호와 자산 경로, 인덱스별 청크 ID를 기준으로 전체 행 수에서 서로 다른 키 수를 뺀다. 각 READY 영상의 조립 완료 여부와 조각 수, 청크·벡터 수, 저장된 STT 파일의 실행 ID와 조각 번호도 대조한다.
- STT는 원본 ID와 조각 번호, Vision은 청크 작업 ID, 임베딩은 배치 ID로 묶어 첫 호출을 제외한 횟수를 센다. 호출을 시작한 뒤 응답을 받기 전에 프로세스가 종료된 경우도 포함한다. 저장소의 읽기와 쓰기는 연산과 경로를 기준으로 따로 집계한다. 같은 파일을 여러 번 읽을 수 있으므로 반복 읽기 수는 중복 저장 건수와 구분한다.
- 원자료 기준 경로는 `artifacts/load-tests/2026-12-pipeline-contention/`이다. `runs/<실험명>/<회차>/`의 `videos.json`은 새 영상과 원본의 대응표이고, `events.jsonl`은 호출 기록이다. `killed.json`과 `final.json`은 종료 직후와 관찰 종료 시점의 DB 상태다. `summary.json`은 실행별 집계다. 수정 전 정상 측정의 `deadlocks`에는 예외 체인에서 같은 문구가 여러 번 포함됐다. 데드락 횟수는 `worker.log`에서 `asyncpg.exceptions.DeadlockDetectedError:`로 시작하는 줄을 한 번씩 센다.
- `verified.json`에는 최종 검증 결과가, `verified-runs.csv`에는 준비·중간 점검을 포함한 회차별 호출 수와 중복 횟수가 있다. 준비 실험 `smoke`, `lock-normal`과 정규화 완료 시 바로 배정하기 전의 `after-normal`은 최종 처리량 비교에서 제외했다.

## 재현 방법

`/home/artyom9/project/Biblio-pipeline`에서 시작한다. 실험은 기존 영상·배치·대기 메시지가 없는 전용 `app` DB와 이 작업의 `stt-replay-index.json`, `stt-replay/`가 필요하다. 테스트는 테이블을 지우므로 별도의 `biblio_pipeline_test`만 사용한다. 실험 도구는 기존 결과 이름을 덮어쓰지 않는다. 이미 같은 이름이 있으면 새 이름을 정하고, 집계 스크립트에도 해당 이름을 사용한다.

```bash
cd /home/artyom9/project/Biblio-pipeline
export ART="$PWD/artifacts/load-tests/2026-12-pipeline-contention"
export TMPDIR="$ART/tmp" PYTHONDONTWRITEBYTECODE=1
export GOOGLE_APPLICATION_CREDENTIALS=/nonexistent CLOUDSDK_CONFIG=/nonexistent
test "$(realpath -m "$TMPDIR")" = "$TMPDIR" || exit 1
mkdir -p "$TMPDIR"
cd services/pipeline-worker
export PIPELINE_TEST_POSTGRES_URL=postgresql+asyncpg://postgres:bench@localhost:55800/biblio_pipeline_test
unset AUDIO_PART_DURATION_SEC AUDIO_PART_OVERLAP_SEC
timeout -k 15 150 .venv/bin/python -m pytest -q
timeout -k 10 480 .venv/bin/python - <<'PY'
import asyncio
import runpy
from loguru import logger
logger.remove()
suite = runpy.run_path("tests/integration/test_pipeline_dispatch_postgres.py")
for name in (
    "test_transcription_completion_and_dispatch_do_not_deadlock",
    "test_recovered_embedding_batch_locks_video_before_run",
):
    for i in range(1, 101):
        asyncio.run(suite[name]())
        print(name, i, "PASS", flush=True)
PY
```

테스트에서 기본값을 검증할 수 있도록 오디오 환경변수는 재생 실험부터 지정한다. 수정 전 측정에는 `39857a3` 제품 코드와 이 실험 도구가 필요하다. 기존 배치 재배정은 잠금 수정 도중 별도로 재현했다. 수정 전 교착을 확인할 때는 위 회귀 테스트를 각각 한 번씩 실행한다. 아래 명령은 제품 코드 버전에 맞는 묶음만 순서대로 실행한다.

```bash
export AUDIO_PART_DURATION_SEC=300 AUDIO_PART_OVERLAP_SEC=5
# 수정 전
timeout -k 30 100 .venv/bin/python -m tools.contention.run before-retry retry --videos 1 --limit 60
timeout -k 30 80 .venv/bin/python -m tools.contention.run before-last last --videos 1 --limit 20
timeout -k 30 95 .venv/bin/python -m tools.contention.run before-invalid permanent --videos 1 --limit 50
timeout -k 30 1190 .venv/bin/python -m tools.contention.run before-normal normal --repeat 5

# 수정 후
timeout -k 30 100 .venv/bin/python -m tools.contention.run after-retry retry --videos 1 --limit 60
timeout -k 30 90 .venv/bin/python -m tools.contention.run after-exhaust exhaust --videos 1 --limit 50
timeout -k 30 90 .venv/bin/python -m tools.contention.run after-invalid permanent --videos 1 --limit 50
timeout -k 30 80 .venv/bin/python -m tools.contention.run after-last-single last --videos 1 --limit 20
timeout -k 30 1190 .venv/bin/python -m tools.contention.run verified-normal normal --repeat 5
timeout -k 30 260 .venv/bin/python -m tools.contention.run after-last last
timeout -k 30 2150 .venv/bin/python -m tools.contention.run after-random random --repeat 9
timeout -k 30 260 .venv/bin/python -m tools.contention.run after-permanent permanent
timeout -k 10 120 .venv/bin/python -m tools.contention.verify
```
