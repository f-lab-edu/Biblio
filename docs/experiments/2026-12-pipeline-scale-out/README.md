# 영상 파이프라인 분산 처리와 장애 복구

| 목표 | 전 · `dda96d8` | 후 · `ed54a5c` | 조건 동일 여부 |
|---|---:|---:|---|
| 발행 실패 8건 중 메시지가 없는 영상 | 8건 | 0건 | 동일, DB에서 발행 거부 |
| STT 작업 중 SIGKILL 뒤 인계 중앙값 | 11.95초 | 79ms | 동일, 모의 24편 |
| Vision 중 SIGTERM 뒤 처리 | 원래 워커가 완료 | 36ms 후 인계 | 신호와 시점 동일, 종료 방식 다름 |
| 실제 4편의 완료율 중앙값 | 0.141편/초 | 0.126편/초 | 동일, 차이를 확인할 수 없음 |
| 실제 4편에서 최대 DB 연결 중앙값 | 62개 | 14개 | 동일, 관측 연결 포함 |
| 256편 접수 속도 중앙값 | 25.8건/초 | 82.3건/초 | 동일, 소켓 6개로 단건 요청 |
| 256편 영상 완료율 중앙값 | 0.2361편/초 | 0.2365편/초 | 동일, 차이를 확인할 수 없음 |
| 256편에서 대기 작업과 빈자리가 겹친 비율 | 9.4% | 3.0% | 같은 판정식, 대기·점유 측정 대상은 다름 |
| 256편의 최대 DB 연결 수 중앙값 | 71개 | 19개 | 동일, 연결 한도 100개 |
| 실제 STT·Vision·임베딩 동시 최대 | 4 / 2 / 1 | 4 / 2 / 1 | 동일, 설정 상한 이내 |
| 안정 기준을 충족한 최고 유입 속도 | 분당 14편 | 분당 14편 | 동일, 분당 15편에서 대기 증가 |
| 분당 24편 유입 중 정상 완료 | 0.240편/초 | 0.240편/초 | 동일, 180초 중 첫 30초 제외 |
| 분당 24편 유입 중단 후 회복 | 135.54초 | 135.48초 | 동일, 차이를 확인할 수 없음 |
| 분당 14편을 20분 유지한 완료 지연 p95 | 33.32초 | 32.48초 | 동일한 280편, 전 첫 회의 자동 정리 상세 로그는 약 3분 뒤 시작 |
| 유지 시험에서 보관함 증가량 | 1,688KiB | 1,048KiB | 동일, 첫 30초 제외 |

[전후 비교의 방법과 결과](#전후-비교)에서 같은 부하를 번갈아 세 번씩 실행한 수치를 확인할 수 있다.

## 앞선 구조 변경 실험

2026-12-14 · `refactor/pipeline-scale-out` · 변경 전 `dda96d8`

| 최종 검증 | 접수 | 전체 완료 |
|---|---|---|
| 단건 HTTP 64,000개 | 25.22초, 초당 2,537개 | 접수만 측정 |
| 일괄 HTTP 4,096개, 영상 1,048,576건 | 25.09초, 초당 41,789건 | 접수만 측정 |
| 단건 HTTP 2,048개, 워커 6→8개와 4회 교체 | 4.73초 | 90.18초, 초당 22.71건 |
| 한국어 합성 영상 1건, 실제 STT·Gemini·BGE-M3 | 업로드 완료 응답까지 1.21초 | READY까지 18.45초, 비용 약 20원으로 추정 |

**두 접수 시험에서 성공 응답과 DB 영상, 전처리 메시지가 모두 일치했다.** 워커를 멈추고 영상과 메시지 커밋 후 성공 응답을 받기까지 측정했다. 이전 같은 규모의 단건 시험은 초당 7,536~10,027개였다. 일괄 512,000건에서는 초당 50,955건을 접수했다.

**워커 교체 중 중단 작업 인계는 117.76~194.59ms 걸렸다.** 별도 단건 32,768개 시험 두 번에서도 워커 8개 중 4개를 종료했고 전부 완료했다. 모의 영상 기준 초당 완료량은 각각 33.01건과 16.72건이었다. 접수율이 완료율보다 오래 높게 유지되면 큐와 보관함의 디스크 사용량이 계속 늘어난다. 실제 클라우드의 지속 처리량은 별도 측정이 필요하다.

## 어디에서 막혔고 무엇을 바꿨나

| 경로 | 관측한 문제 | 변경 후 |
|---|---|---|
| 서비스 직접 호출, 프로세스 1개 | 영상마다 새 연결을 열었다. 1,000건 중 6건, 3,000건 중 1,953건이 풀 대기 30초를 넘겼다. | 3,000건을 0.41초에, 30,000건을 3.91초에 모두 받았다. 50,000건에서는 16,208건을 거절했다. |
| 영상 저장과 발행 | 저장 후 발행에 실패하면 메시지가 없는 영상이 남을 수 있었다. | `unnest` 일괄 INSERT와 `pgmq.send_batch`를 한 트랜잭션에서 실행한다. 로컬 업로드 완료·실패 재시도·영상 및 프로젝트 삭제도 각각 상태 변경과 발행을 묶었다. |
| 작업 배정 | 전역 잠금 아래 대기 테이블을 검색하고 빈자리만큼만 발행했다. | 결과를 저장할 때 다음 작업을 모두 큐에 넣고 소비자가 전역 슬롯을 얻은 뒤 처리한다. |
| 워커 종료 | 가시성 제한을 12초로 줄여도 인계에 12,065.87ms가 걸렸다. | 같은 규모의 60건 실험에서 다른 워커가 119.00ms 만에 이어받았다. |
| DB 접속 폭주 | 워커 64개가 동시에 접속하자 8개만 승인해도 연결은 64개까지 늘었다. | 일반 로그인 계정의 접속 제한과 앱의 예약 한도를 함께 썼다. 동시 접속 64회 중 8개 승인, 소유권 연결 최대 8개였다. |
| 대량 삭제 | 20,000건 완료 후 청크 삭제가 60초를 넘겨 정리 트랜잭션이 롤백됐다. | `0019`로 외래 키를 참조하는 열 5개에 인덱스를 만들었다. 같은 데이터의 정리가 3.395초에 끝났다. |

### 접수와 과부하 제어

`POST /api/v1/videos`와 프로젝트별 단건 경로를 유지했다. `POST /api/v1/videos/batch`는 한 사용자와 프로젝트의 외부 URL 영상 최대 256건을 `videos` 배열로 받는다. 202 응답에는 입력 순서대로 영상별 `video_id`와 `trace_id`가 있다. 각 영상의 메시지는 독립적이다.

프로세스당 최대 32,768건을 대기시키고 최대 10ms 동안 512건까지 모은다. 요청 하나를 여러 트랜잭션으로 나누지 않는다. 대기열 진입이 200ms를 넘으면 503을 반환한다. 200ms는 전체 응답 제한과 별개다. 같은 묶음에서 DB 오류가 나면 묶음 전체를 롤백할 수 있다. 진입 기한을 20ms로 줄이고 저장을 멈춘 시험에서 다음 요청을 20.22ms에 거절했지만 먼저 받은 두 요청과 서버 종료는 1초 뒤에도 대기 중이었다. 지금은 `EXTERNAL_INGEST_TIMEOUT_SEC`로 대기열 진입부터 저장까지의 기한을 정한다. 기본 60초이며 묶음 중 첫 요청의 기한을 적용한다. 저장 전 만료는 503, 저장 도중 시간 초과로 커밋 여부를 모르면 500이다.

| 로컬 TCP, API 수 × 소켓 상한 | 제출 요청 | 접수한 영상 | 503으로 거절한 영상 | 경과 시간 | API DB 연결 최대 |
|---|---:|---:|---:|---:|---:|
| 단건 16 × 32 | 64,000 | 64,000 | 0 | 10.64초 | 32 |
| 단건 16 × 256 | 64,000 | 64,000 | 0 | 6.50초 | 27 |
| 단건 16 × 256, 최종 확인 | 64,000 | 64,000 | 0 | 25.22초 | 16 |
| 단건 16 × 768 | 64,000 | 64,000 | 0 | 7.24초 | 32 |
| 단건 16 × 1,024 | 64,000 | 64,000 | 0 | 8.02초 | 32 |
| 일괄 8 × 160, 한 번에 제출 | 1,256 | 277,632 | 42,368 | 6.03초 | 16 |
| 일괄 8 × 160, 두 차례로 분할 | 1,256 | 320,000 | 0 | 6.75초 | 16 |
| 일괄 8 × 32, 요청당 256건 | 2,000 | 512,000 | 0 | 10.05초 | 16 |
| 일괄 8 × 32, 최종 확인 | 4,096 | 1,048,576 | 0 | 25.09초 | 16 |

- 프로세스마다 같은 이벤트 루프에서 Uvicorn과 클라이언트를 실행했다. JWT와 실제 PostgreSQL을 사용했고 TLS와 프록시는 제외했다. 512,000건은 httpx, 나머지는 두 등록 경로의 HTTP/1.1 연결을 재사용하는 클라이언트다. 성공 응답과 영상·추적 ID, 메시지를 대조했다. 누락·고아 행·중복 발행은 각각 0건이었다.
- `final-single-64000.log`에서 동시 요청은 최대 4,096개, 접수 시간은 25.22초였다. 저장 기한과 검증기를 변경한 뒤 얻은 값이다. 검증기는 접수 시간 집계 이후 실행된다. 이전 6.50초와의 차이는 원인을 확정하지 못했다.
- `million-stream.log`에서는 256건씩 최대 256개 요청이 겹쳤다. 초당 HTTP 요청은 163.24개, 영상은 41,789건이었다. API 연결은 최대 16개였다. 정리에 59.90초가 걸렸다. 검증 시 최소 여유 메모리는 4,226MiB였고 영상과 전처리 큐의 크기는 인덱스 포함 약 389MiB와 403MiB였다.
- 앞선 시험에서 소켓 상한 256 / 768 / 1,024개에서 요청 처리 시간이 겹친 최대 건수는 3,923 / 12,288 / 16,348개였다. 초당 접수량은 9,853 / 8,836 / 7,985개였다. 128,000개 추가 시험은 uvloop 13.54초, asyncio 12.83초로 둘 다 전부 접수했다.
- ASGI에서 프로세스 12개가 영상 98,304건을 제출했다. 프로세스당 동시 저장 4개에서는 연결 32개를 모두 쓰고 54,784건이 503을 받았다. 2개로 줄이자 연결 24개로 전부 접수했다. 프로세스 8개, 256,000건에서 초당 접수량이 23,342 → 21,109건으로 낮아지는 비용을 감수하고 기본값을 **2개**로 정했다. 이 설정도 ASGI로 한꺼번에 320,000건을 보내면 48,320~49,664건을 거절했다.
- 단건 64,000개를 모두 접수·대조한 뒤 실험 데이터 삭제가 한 번 60초를 넘겼다. 같은 지연이 재현되지 않아 원인은 미확정이다. 통계 갱신 후 같은 데이터를 3.55초 만에 삭제했다.

### 거절된 요청만 재전송

부하 도구는 `INGEST_RETRY_WIDTH=2`이면 API 프로세스별로 동시에 2개까지 재전송한다. 503, `SERVICE_UNAVAILABLE`, 같은 요청 추적 ID를 모두 확인한 경우만 해당한다. 타임아웃이나 500은 커밋 여부를 모르므로 재전송하지 않았다. 추적 ID에는 중복 방지 기능이 없다.

| 실험 | 최초 503 요청 | 전체 HTTP 시도 | 최종 접수한 영상 | 경과 시간 |
|---|---:|---:|---:|---:|
| 8,192건, 재전송 없음 | 438 / 512 | 512 | 1,184 | 0.39초 |
| 8,192건, 재전송 사용 | 434 / 512 | 946 | 8,192 | 4.12초 |
| 320,000건, 재전송 사용 | 200 / 1,256 | 1,462 | 320,000 | 13.55초 |

8,192건 시험은 4개 프로세스 각각 대기 256건, 동시 저장 2개, 진입 기한 2ms로 제한하고 한 요청에 16건을 넣었다. 기본 용량의 320,000건 시험은 8개 프로세스에서 최초 거절된 49,664건을 다시 보내 모두 접수했다. 두 시험 모두 고아 영상·누락·중복 발행은 0건이었다. 320,000건을 처음부터 둘로 나눈 실험은 6.75초에 끝났다.

### 큐와 실행 순서

`PREPROCESS_REQUEST → NORMALIZE_VIDEO → TRANSCRIBE_PART → ASSEMBLE_CHUNKS → ENRICH_CHUNK → EMBED_BATCH`

오디오 조각이 만들어질 때마다 전사를 발행한다. 정규화와 모든 전사가 끝나면 조립을 발행한다. 완성한 청크마다 Vision 작업을 발행하고, 같은 실행·모델·인덱스의 임베딩은 기본 16건씩 묶는다. 남은 청크도 처리하고 각 청크에 대응하는 벡터까지 있어야 완료한다.

소비자는 `pipeline_consumer_slot` 행과 메시지를 `FOR UPDATE SKIP LOCKED`로 확보한다. 소유권 세션이 끊기면 다른 소비자가 기존 메시지를 우선 인계받는다. 일반 메시지는 실행 가능한 시각(`vt`) 순으로 찾는다. 큐마다 직전 시각부터 읽고 후보가 없으면 같은 SQL에서 앞부분을 다시 확인한다. 늦은 커밋이나 잠금 해제로 나타나는 오래된 메시지는 최대 16건 인출 또는 250ms 경과 후 첫 조회부터 다시 우선한다. 동일 시각에 들어온 메시지의 순서는 보장하지 않는다. 결과 커밋 후 중단된 작업은 재전달 시 완료 상태를 확인해 건너뛴다. ACK는 보관과 슬롯 반환을 함께 처리한다.

| 정규화 대기량 | 기존 배정 중앙값 | 하한 적용 후 인출 중앙값 | 포화 시 1,000회 경합, 전 → 후 |
|---:|---:|---:|---:|
| 100 | 24.62ms | 3.32ms | 4.731 → 0.071초 |
| 1,000 | 54.36ms | 3.13ms | 5.919 → 0.065초 |
| 10,000 | 239.56ms | 3.10ms | 8.905 → 0.084초 |
| 30,000 | 709.67ms | 3.27ms | 13.484 → 0.112초 |
| 100,000 | 미측정 | 3.41ms | 변경 후 0.065초 |

각 12회, 전역 상한 1에서 측정했다. 하한 도입 전 100,000건에서는 2.31ms였다. 시점 영향을 줄이기 위해 10만 건을 한 번 넣고 같은 연결에서 두 버전을 번갈아 실행했다. 각 2,048회 중앙값은 3.03 → 3.05ms, p95는 3.71 → 3.78ms였다. 상한이 찼을 때 추가 배정은 0건이었다. 30,000건을 넣고 11건을 ACK한 시점에 기존 큐는 1건, 새 큐는 29,989건을 담고 있었다.

- 200건씩 ORM으로 저장할 때는 10,000건 중 5,400건만 받았다. 배열 INSERT와 대기열을 적용하고 단건 ASGI의 불필요한 스레드 전환을 줄였다. 추적 미들웨어도 ASGI로 바꿨다. 프로세스 4개, 10,000건에서 초당 604 → 846 → 1,845건으로 늘었다.
- 빈 큐에서 만든 계획으로 100,000건을 읽고 정렬해 인출에 60.42ms가 걸렸다. 실행마다 계획을 만들면 4.96ms였고 전용 큐 세션에서 인덱스를 우선해도 간혹 45.84ms가 걸렸다. 같은 시각의 후보 100,000건 중 한 건을 찾는 SQL만 분리해 비교했다. `ORDER BY msg_id` 51.30ms, `ORDER BY vt, msg_id` 43.37ms, `ORDER BY vt` 0.023ms였다. 마지막 방식으로 기존 가시성 인덱스를 사용했다.
- 중단된 워커의 메시지 행이 잠겨 있으면 여유 슬롯이 있어도 인계가 3초 넘게 멈췄다. 인계 대상에도 `SKIP LOCKED`를 적용했다. 별도 세션이 큐 행 하나를 잠근 채로 4,096건을 처리한 경우, 슬롯의 메시지 번호 인덱스를 제외해 다음 한 건 인출의 공유 버퍼 접근이 8,568~8,660회에서 341회로 줄었다. 중복 점유는 큐 행 잠금과 소유권 검사로 방지한다. 슬롯 테이블에 직접 쓰면 이 검사를 우회하게 된다.
- 가시성 시각을 1μs씩 다르게 둔 4,096건을 순차 인출하고 ACK했다. 다른 세션이 마지막 행을 계속 잠근 동안 정규화 큐 힙 버퍼 적중은 500,402~501,066 → 98,436~98,442회, 마지막 1,024건의 왕복 중앙값은 7.19~8.25 → 6.60~6.81ms였다. 한 번에 들어온 메시지의 시각이 모두 같으면 하한을 이동해도 건너뛸 범위가 없다.

빈 큐 또는 예약 메시지만 있는 큐에서는 슬롯을 잠그지 않도록 바꿨다. 워커 8개가 빈 큐를 3,840회 확인할 때 DB 전체 WAL 위치 증분은 177,528~180,304 → 0~56바이트, p95는 7.85~8.00 → 3.25~3.58ms였다. 단일 SQL의 WAL 기록은 변경 전후 모두 0개로 집계됐다.

## 장애 주입과 전체 완료

다른 PID가 같은 큐와 메시지 번호를 다시 실행하거나 완료 상태를 확인하기까지의 시간을 신호 전송 시점부터 쟀다. 강제 종료는 SIGKILL, 종료 요청은 SIGTERM을 사용했다.

| 접수 방식 | 영상 수 | 접수 시간 | 워커 기동부터 마지막 ACK 확인까지 | 초당 완료 |
|---|---:|---:|---:|---:|
| 단건 ASGI, API 4개 | 20,000 | 28.81초 | 1,550.24초 | 12.90 |
| 단건 TCP, API 4개 | 10,000 | 45.22초 | 505.90초 | 19.77 |
| 8건씩 TCP, API 4개 | 16,384 | 4.38초 | 404.63초 | 40.49 |
| 단건 TCP, API 16개, 행 잠금 추가 | 32,768 | 6.85초 | 992.55초 | 33.01 |
| 같은 부하, 슬롯 인덱스 변경 후 | 32,768 | 25.03초 | 1,959.24초 | 16.72 |
| 16건씩 TCP, API 4개, 503 재전송 | 8,192 | 4.13초 | 353.80초 | 23.15 |
| 단건 TCP, API 2개, 워커 증설·교체 | 2,048 | 4.73초 | 90.18초 | 22.71 |

마지막 행은 워커를 6개에서 8개로 늘리면서 4회 종료·교체했다. 나머지 실험은 8개 중 4개를 종료했다. **모두 `READY`에 도달했고 영상별 누락·중복 반영·미완료·데드락·활성 큐 잔량은 0건이었다.** 부하 단위와 워커 역할, 단계 상한이 달라 위 표로 처리 방식의 우열을 비교할 수 없다. 20,000건 시험의 일부 구간은 별도 테스트 DB의 회귀 테스트와 겹쳤다.

32,768건 시험은 전처리·정규화 3개, 전사·조립 3개, Vision·임베딩 2개로 워커를 나눴다. 첫 시험에서 실제 동시 HTTP 요청은 최대 12,288개였다. 접수 시작 4.32초 뒤 첫 워커를 종료했다.

| 종료한 단계 | 신호 | 첫 시험 | 재시험 | 결과 |
|---|---|---:|---:|---|
| STT 호출 중 | SIGKILL | 399.32ms | 826.20ms | 중단한 호출 재실행 |
| Vision 호출 중 | SIGTERM | 143.83ms | 324.33ms | 중단한 호출 재실행 |
| 정규화 커밋 후 ACK 전 | SIGKILL | 88.02ms | 96.72ms | 완료 판정 후 생략 |
| 조립 커밋 후 ACK 전 | SIGTERM | 45.19ms | 96.81ms | 완료 판정 후 생략 |

- 후반 두 장애를 주입할 때 작업이 남아 있도록 첫 시험에서 정규화 메시지 16개씩을 각각 131.12초와 297.39초 동안 잠갔다. 잠금 중 다른 32,736건이 정규화를 끝냈고 해제 후 32건 모두 원래 ID로 보관됐다. 인계 시간은 잠금을 풀고 워커를 종료한 시점부터 측정했다.
- 첫 시험에서 STT·Vision·임베딩의 최대 동시 호출은 8 / 8 / 6개로 전역 상한 12 / 8 / 6개 이내였다. 모의 호출은 각각 1 / 1 / 2회 반복됐다. 워커 DB 연결은 최대 28개, API 최대 32개, 관측용을 포함한 합계 최대 62개였다. 최소 여유 메모리는 3,214MiB였다. 6단계 보관 메시지 196,608개를 대조했다.
- 16,384건 시험에서는 정규화·전사·조립·Vision 커밋 직후 종료한 네 메시지를 275.33 / 63.97 / 33.66 / 174.73ms 뒤에 모두 건너뛰었다. 다른 모의 Vision 호출은 1회 반복됐다. 10,000건과 20,000건에서는 임베딩 커밋 후 중단된 작업도 각각 51.76ms와 35.34ms 만에 완료 상태를 확인했다.
- 재시험에서는 최대 10,709개 HTTP 요청이 겹쳤다. 접수 중 13.39초에 처음 워커를 종료했고 정규화 행 두 그룹은 445.02초, 751.17초 동안 잠갔다. 잠근 32건도 해제 후 원래 ID로 각각 한 번 보관됐다. 6단계 보관 메시지 196,608개가 다시 일치했다. 모의 호출은 각각 1회씩 반복됐고 동시 호출·DB 연결 최댓값은 같았다. 최소 여유 메모리는 2,544MiB였다.
- 두 번째 시험의 전체 소요 시간은 1.97배였다. 장기 잠금 중 정규화 큐의 첫 후보를 찾을 때 버퍼 접근 10,990회를 관찰했다. 잠금 해제 전후 약 25초씩을 비교하면 정규화 힙 접근이 6,578,631회에서 3,243회로 줄었다. 두 구간의 큐 상태와 워커 수도 달랐다. 접수 시간 차이도 특정 변경의 영향으로 단정하기 어렵다.

8,192건 시험에서는 최초 503 응답 435개에 포함된 영상 6,960건을 다시 보냈다. 947회 HTTP 호출 중 첫 워커를 접수 시작 0.67초 뒤 종료했다. STT·Vision 호출 중 인계는 86.11 / 121.60ms, Vision·임베딩 커밋 후 인계는 107.82 / 98.52ms였다. 모의 STT와 Vision은 각 1회 다시 호출됐다. 결과 중복은 없었고 보관 메시지 49,152개가 일치했다.

### 증설 도중 워커가 종료되면

2,048건 시험에서 692건 완료 후 워커를 6개에서 8개로 늘렸다. 실험 도구가 종료된 워커와 같은 역할의 새 프로세스를 시작했다. 신호 전송부터 **기존 워커가 해당 메시지를 이어받기까지 117.76~194.59ms**, 새 프로세스가 첫 작업을 맡기까지 1.45~3.27초였다. 중단 작업은 대체 프로세스의 기동을 기다리지 않았다.

| 장애 지점 | 신호 | 중단 메시지 인계 | 대체 워커의 첫 작업 |
|---|---|---:|---:|
| STT 호출 중 | SIGKILL | 117.76ms | 1.45초 |
| Vision 호출 중 | SIGTERM | 119.92ms | 3.27초 |
| Vision 커밋 후 | SIGKILL | 123.67ms | 2.41초 |
| 임베딩 커밋 후 | SIGTERM | 194.59ms | 3.25초 |

보관 메시지 12,288개가 일치했다. STT·Vision·임베딩의 최대 동시 호출은 9 / 8 / 6개로 설정한 12 / 8 / 6개 이내였다. 모의 호출은 2 / 6 / 1회 반복됐다. API와 워커 DB 연결은 최대 4개·32개였다. `replace-final-2048.log`에서 각 시각과 PID를 확인할 수 있다.

## 워커 수와 실제 CPU 사용량

짧은 모의 영상 240건을 먼저 넣고 워커당 큐별 동시 실행 1개로 고정했다. 워커 기동부터 마지막 ACK까지 초당 완료 건수다. 매회 240건이 모두 완료됐다.

| 워커 수 | 워커 DB 연결 최대 | 첫 측정 | 역순 측정 | 가시성 순서 적용 후 |
|---:|---:|---:|---:|---:|
| 1 | 4 | 5.12 | 5.56 | 11.13 |
| 2 | 8 | 14.29 | 9.21 | 16.18 |
| 4 | 16 | 33.35 | 10.68 | 31.93 |
| 8 | 32 | 38.07 | 12.60 | 38.04 |

가시성 순서 적용 후 8개 워커가 1개보다 3.42배 빨랐다. 반복 편차가 컸다. 작은 부하에서는 성능이 떨어지기도 했다. 워커 3개와 기본 상한으로 100건을 처리하니 13.72 → 15.17초로 늘었다. 영상별 묶음으로 분리하면서 임베딩 호출이 34 → 100회로 늘고 조립 큐가 생겼다. 관측용을 포함한 DB 연결은 최대 67 → 14개로 줄었다.

- 전사 26편을 두 번씩 복제하고 새 ID 52개로 재생했다. 워커 8개 중 2개를 종료하자 STT와 Vision을 90.04ms와 70.01ms 뒤에 이어받았다. 104.70초에 52건을 완료했다. 오디오 256조각, 전사 구간 12,602개, 청크·에셋·벡터 각 528개였다. 같은 원본의 두 영상이 26쌍 모두 일치했고 보관 메시지 998건을 검증했다.
- 1초짜리 720p 합성 영상 24건, 정규화 상한 3개에서 실제 FFmpeg로 길이 확인·오디오 분리·프레임 추출을 수행했다. 모의 처리 대비 경과 시간이 5.74 → 9.05초, 자식 프로세스 누적 CPU 시간이 14.41 → 36.49초로 늘었다.
- 모의 3,072건 중 1,026건이 완료됐을 때 Vision·임베딩 워커를 1개에서 3개로 늘렸다. 전체 워커 6개 고정 시 109.47초였던 완료 시간이 77.11초로 줄었다. 증설 후 다음 1,027건을 완료하는 동안 Vision 큐는 1,378 → 494건, 임베딩 큐는 42 → 525건으로 변했다.
- 실제 FFmpeg로 1초짜리 720p 영상 72건을 처리했다. 나머지 4개 워커를 고정하고 정규화 전용 워커만 1 → 2 → 4개로 늘리자 21.22 → 12.31 → 8.15초가 걸렸다. 역순 측정도 8.36 → 12.48 → 21.48초였다. 정규화 커밋 직후 SIGKILL, 전사 중 SIGTERM을 보낸 시험도 각각 33.81ms, 38.16ms에 인계해 9.18초에 모두 완료했다.

`report-audit.log`에서 접수 결과 20개와 전체 처리 결과 21개를 재검증했다. 접수는 성공 영상과 DB·큐 수, 명시적 거절을 확인했다. 전체 처리는 완료·누락·중복·데드락·큐 잔량을 확인했다.

마지막 코드 변경 후 **API 232건과 워커 359건, 전체 591건이 통과했다.** `core-final-suite.log`와 `worker-final-suite.log`에서 확인할 수 있다. 변경된 Python 파일 92개 컴파일과 재현 명령의 Bash 문법 검사도 통과했다.

검증 후 `app`의 영상·처리 결과·활성 큐·보관함·슬롯을 비웠다. 스키마 버전과 8개 큐의 정의는 남겼다. 테스트 DB에는 데이터가 없었다. `release-db-check.log`, `final-nonempty-relations.log`, `final-cleanup.log`에서 확인할 수 있다. 실험용 미디어와 임시 파일을 삭제하고 `biblio-pipe-db`를 중지했다.

## 실제 유료 API와 임베딩 서버 검증

**15.45초짜리 한국어 합성 영상 1건이 등록 요청부터 18.4516초 만에 READY가 됐다.** 워커가 Google STT, Gemini와 로컬 BGE-M3 서버를 각각 한 번 호출했다. 여섯 단계의 보관 메시지와 영상·실행·작업 ID가 모두 일치했다. 누락, 중복 반영, 활성 큐 잔량은 0건이었다.

| 검증 지점 | 관측 결과 |
|---|---|
| core-api → GCS → PGMQ | 등록 201, 업로드 후 완료 202까지 1.2127초. FFmpeg로 모노 오디오 1개와 화면 1장을 추출했다. |
| Google STT V2 `chirp_3` | 12.212초, 과금 대상 16초, 단어 18개와 전사 구간 4개. 합성 원문의 ‘검색 기능’을 ‘음성 기능’으로 인식했다. |
| Gemini 3.5 Flash-Lite | HTTP 200, 입력 1,186토큰, 출력 69토큰. 화면 설명과 태그를 생성했고 OCR은 원문 `BIBLIO 42`와 일치했다. |
| BGE-M3 → pgvector | 영상 처리용 `/embed` 요청이 793.02ms 만에 HTTP 200으로 끝났다. 서버 입력은 DB의 결합 텍스트와 일치했다. 서버가 반환한 1,024차원 벡터와 DB 벡터의 SHA-256도 일치했다. |

core-api는 ASGI로 호출했다. 사용자 계정의 Google 기본 인증(ADC)에는 서명 키가 없어 서명 URL 대신 로컬 중계를 사용했다. 중계는 ADC로 실제 GCS 객체를 업로드하고 워커가 요청한 버전의 원본을 읽었다. 운영 환경의 URL 서명 권한과 클라우드의 지속 처리량은 검증하지 않았다.

임베딩 서버를 사전 확인하기 위해 저장소의 `managed-embedding-endpoint`를 CPU로 실행했다. `/health`에서 `bge-m3`가 준비됐고, 서로 다른 한국어 문장 두 개를 보낸 `/embed`는 HTTP 200을 반환했다. 각 벡터는 1,024차원이고 두 벡터의 코사인 유사도는 0.47748이었다. 영상 처리 요청과 분리해서 확인한 값이다.

해당 경로는 `POST /api/v1/videos`로 `LOCAL_FILE`을 등록하고 업로드한 뒤 `POST /api/v1/videos/{video_id}/complete`로 처리 요청을 발행한다. 워커 1개, 각 단계 동시 실행 1개, `MAX_RETRIES=0`, `STAGE_MAX_DELIVERY_ATTEMPTS=1`로 실행했다. STT는 `us`, Gemini는 `global`, BGE-M3는 CPU 스레드 두 개를 사용했다. 등록 요청 시점부터 DB에서 READY를 처음 확인할 때까지 측정했다. 업로드 완료 후 조회 간격은 0.1초였다. 모델 기동 시간은 제외했다.

### 사전 예산과 사용량

공식 단가를 확인한 뒤 2026-12-14 23:14 KST에 예산을 기록했다. 기존 부하 시험의 외부 API 비용은 0원이었다. 재시도나 실패도 포함하도록 각 요청을 보내기 전에 횟수를 기록했다.

| 항목 | 공식 단가와 최대 수량 | 예산에 잡은 금액 |
|---|---|---|
| [Speech-to-Text V2](https://cloud.google.com/speech-to-text/pricing) | 표준 분당 $0.016 × 모노 1분 이하 × 최대 3회 | $0.048 |
| [Vertex AI Gemini 3.5 Flash-Lite](https://cloud.google.com/model-garden/pricing) | global 표준 100만 토큰당 입력 $0.30, 추론 포함 출력 $2.50. 이미지 1장과 텍스트 입력 32,768토큰, 출력 2,048토큰씩 4회면 $0.0598016 | 입력과 출력 단가를 각각 $1, $5로 높여 $0.172032 |
| [Cloud Storage](https://cloud.google.com/storage/pricing) | 지역 Standard 1,000건당 A $0.005, B $0.0004, 한국 전송 GiB당 $0.12. 작업 300건, 전송·저장 각각 0.6GiB 이내 | 1,000건당 $0.10, GiB당 전송에 $0.50, 한 달 보관에 $0.10을 적용해 $0.39 |
| 로컬 임베딩 | CPU에서 BGE-M3 실행 | 외부 API 요금 $0 |

합계 $0.610032에 예산용 환율 1달러당 2,000원과 세금 여유분 10%를 적용하고 원 단위로 올려 **1,343원**을 잡았다. 실제 유료 호출은 새로 합성한 영상 한 건으로 제한했다.

**GCS 비용까지 여유 있게 잡은 추정액은 약 20원이다.** STT는 16초에 $0.0042667, Gemini는 입력 1,186토큰과 출력 69토큰에 $0.0005283이다. 둘을 합쳐 예산 환율과 세금 여유분을 적용하면 10.55원이다. GCS는 클라이언트 요청 24회와 응답 본문 549,889바이트를 확인했다. 서비스 내부 읽기와 삭제 후 보관에 여유를 두고 30회, 전송과 한 달 보관 각각 2MiB를 사전 예산 단가로 계산했다. 실제 청구액은 환율·할인·세금 등에 따라 달라질 수 있다.

### 정리와 결과 대조

GCS 객체 5개(412,706바이트)를 삭제하고 해당 경로에 남은 활성 객체와 이전 버전이 0개임을 확인했다. 버킷의 7일 복구 보관 설정은 유지된다. 로컬 증거가 있는 환경에서 다음 명령으로 요청 수, 전사·OCR, 벡터 해시, 보관 메시지, 정리 결과와 비용을 다시 확인할 수 있다. 추가 외부 호출은 없다.

```bash
python3 artifacts/load-tests/2026-12-pipeline-scale-out/billable-e2e/verify.py
```

유료 검증 직후 인증을 차단하고 API 232건과 워커 359건을 다시 실행해 591건 모두 통과했다. 전용 DB에서 실험 데이터가 사라진 것을 확인하고 컨테이너와 임베딩 서버를 중지했다. 모델·합성 미디어·임시 환경도 정리했다. `billable-e2e/`의 `api-suite.log`, `worker-suite.log`, `db-final.log`, `cleanup.log`에 결과가 있다.

## 운영 전제

- 워커의 `WORKER_OWNER_DATABASE_URL`은 소유권 확인용, 워커의 `DATABASE_URL`은 데이터 처리용, API의 `DATABASE_URL`은 등록용이다. 같은 PostgreSQL DB를 가리키는 전용 일반 계정에 각각 `CONNECTION LIMIT 8`, `24`, `32`를 지정해야 접속 단계부터 위 상한을 적용할 수 있다. 이 예시는 `max_connections=100`, 워커당 ORM 풀 3개, 워커 8개 기준이다. 세션 잠금을 유지해야 하므로 트랜잭션별로 서버 연결이 바뀌는 풀은 사용할 수 없다.
- Compose에서 `CORE_API_DATABASE_URL`과 `PIPELINE_DATABASE_URL`로 서비스별 접속 주소를 지정하고 워커에 `WORKER_OWNER_DATABASE_URL`을 전달한다. `WORKER_QUEUES='["TRANSCRIBE_PART","ASSEMBLE_CHUNKS"]'`처럼 역할을 나누면 삭제 큐 `DELETE_REQUEST`와 `PROJECT_DELETE_REQUEST`도 담당 워커를 지정해야 한다. 기본 설정은 같은 로그인 계정을 공유한다. 이때 앱의 승인 상한은 적용되지만 로그인 단계의 분리 효과는 없다.
- 이관 계정으로 먼저 PGMQ 큐를 만들고 일반 계정에 역할별 테이블·시퀀스·함수 권한을 부여한다. `tools/scale_out/safety.py`의 부하용 계정은 실험에 쓰인 경로만 허용한다. 운영 시 프로젝트·삭제 등 다른 기능에 필요한 권한을 추가해야 한다.

## 재현 조건

PostgreSQL 16.15, pgvector 0.8.6, PGMQ가 설치된 전용 `biblio-pipe-db`를 사용했다. `app` DB에 기존 영상과 처리 중인 작업이 없어야 한다. `0017` 적용 전에 기존 워커가 모든 작업을 끝내도록 하고 정지한다. `0019`까지 적용하며 인덱스를 만드는 동안 쓰기가 대기할 수 있다. 새 방식과 옛 방식을 동시 실행하지 않는다. 이전에 메시지를 잃은 `UPLOADED`와 `DELETING` 행은 전환 전에 따로 확인한다. 큐 테이블에 `last_read_at`이 있고 `pgmq.send_batch`를 지원해야 한다.

시험 도구는 `app`과 해당 실험 폴더만 사용한다. 단독 접수 검증에서는 중복된 응답 ID와 추적 ID를 먼저 거르고, 같은 DB 스냅샷을 4,096행씩 읽어 영상·메시지·응답을 대조한다. 재생하려면 기존 `stt-replay-index.json`과 128개 전사 자료가 필요하다. `SCALE_ROLE_LIMITS=1`은 이 전용 DB에서 실험마다 임시 계정을 만들고 종료 시 삭제한다. 테스트는 내용을 초기화해도 되는 별도 `biblio_pipeline_test`에서 두 서비스를 순차 실행한다.

<details>
<summary>실험과 회귀 테스트 재현 명령</summary>

```bash
# 저장소 루트에서 시작한다. 실험마다 새 이름을 사용한다.
set -eu
timeout 30 docker start biblio-pipe-db
export OUT="$PWD/artifacts/load-tests/2026-12-pipeline-scale-out"
mkdir -p "$OUT"
export TMPDIR="$OUT" PYTHONDONTWRITEBYTECODE=1 OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
export GOOGLE_APPLICATION_CREDENTIALS=/nonexistent CLOUDSDK_CONFIG=/nonexistent
export DATABASE_URL=postgresql+asyncpg://postgres:bench@127.0.0.1:55800/app
export TEST_DATABASE_URL=postgresql+asyncpg://postgres:bench@127.0.0.1:55800/biblio_pipeline_test
timeout 30 bash -c 'until pg_isready -h 127.0.0.1 -p 55800 -U postgres -d app; do sleep 1; done'
stamp=$(date -u +%Y%m%d%H%M%S)
cd services/core-api
timeout 90 .venv/bin/alembic upgrade head
(
  unset DATABASE_URL AUDIO_PART_DURATION_SEC AUDIO_PART_OVERLAP_SEC
  export CORE_TEST_POSTGRES_URL="$TEST_DATABASE_URL" PGMQ_TEST_DATABASE_URL="$TEST_DATABASE_URL"
  export DOCKER_HOST=unix:///nonexistent
  timeout -k 8 660 .venv/bin/python -m pytest -p no:cacheprovider -q
  cd ../pipeline-worker
  PIPELINE_TEST_POSTGRES_URL="$TEST_DATABASE_URL" timeout -k 7 600 .venv/bin/python -m pytest -p no:cacheprovider -q
)

export AUDIO_PART_DURATION_SEC=300 AUDIO_PART_OVERLAP_SEC=5 SCALE_ROLE_LIMITS=1
measure_ingress() {
  PYTHONPATH=. timeout -k 15 900 .venv/bin/python -u ../pipeline-worker/tools/scale_out/ingress.py "$@"
}
INGEST_MODE=batch INGEST_CLIENTS=1 measure_ingress 100 1000 3000 10000 30000 50000
INGEST_MODE=http INGEST_HTTP_CLIENT=stream INGEST_SOCKETS=32 INGEST_CLIENTS=16 measure_ingress 64000
INGEST_MODE=http-batch INGEST_SOCKETS=32 INGEST_CLIENTS=8 measure_ingress 256000 512000
INGEST_MODE=http-batch INGEST_HTTP_CLIENT=stream INGEST_TRACK_ACTIVE=1 INGEST_GROUP_SIZE=256 \
  INGEST_SOCKETS=32 INGEST_CLIENTS=8 measure_ingress 1048576 > "$OUT/million-$stamp.log" 2>&1
for waves in 1 2; do
  INGEST_MODE=http-batch INGEST_HTTP_CLIENT=stream INGEST_SOCKETS=160 INGEST_CLIENTS=8 INGEST_WAVES=$waves measure_ingress 320000
done
INGEST_MODE=http-batch INGEST_TRACK_ACTIVE=1 INGEST_HTTP_CLIENT=stream INGEST_SOCKETS=160 INGEST_CLIENTS=8 \
  INGEST_RETRY_WIDTH=2 measure_ingress 320000
limited_batch() {
  EXTERNAL_INGEST_QUEUE_CAPACITY=256 EXTERNAL_INGEST_BATCH_MAX_SIZE=128 EXTERNAL_INGEST_ENQUEUE_TIMEOUT_MS=2 \
    INGEST_MODE=http-batch INGEST_TRACK_ACTIVE=1 INGEST_HTTP_CLIENT=stream INGEST_SOCKETS=128 \
    INGEST_CLIENTS=4 INGEST_GROUP_SIZE=16 "$@"
}
for width in 0 2; do
  INGEST_RETRY_WIDTH=$width limited_batch measure_ingress 8192
done
for loop in uvloop asyncio; do
  INGEST_MODE=http INGEST_HTTP_CLIENT=stream INGEST_SOCKETS=256 INGEST_CLIENTS=16 INGEST_LOOP=$loop measure_ingress 64000 128000
done
for sockets in 256 768 1024; do
  INGEST_TRACK_ACTIVE=1 INGEST_MODE=http INGEST_HTTP_CLIENT=stream INGEST_SOCKETS=$sockets INGEST_CLIENTS=16 measure_ingress 64000
done
for flushes in 4 2; do
  EXTERNAL_INGEST_MAX_CONCURRENT_FLUSHES=$flushes INGEST_MODE=asgi-batch INGEST_CLIENTS=12 measure_ingress 98304
  EXTERNAL_INGEST_MAX_CONCURRENT_FLUSHES=$flushes INGEST_MODE=asgi-batch INGEST_CLIENTS=8 measure_ingress 256000 320000
done

cd ../pipeline-worker
SLOTS_PLAN="r$stamp" SLOTS_PARALLEL=64 timeout -k 15 180 .venv/bin/python -m tools.scale_out.slots
timeout -k 8 150 .venv/bin/python -m tools.scale_out.planner
timeout -k 8 120 .venv/bin/python -u -m tools.scale_out.polling
timeout -k 10 570 .venv/bin/python -u -m tools.scale_out.churn
timeout -k 10 570 .venv/bin/python -u -m tools.scale_out.churn --distinct
measure_burst() {
  timeout -k 15 4890 .venv/bin/python -u -m tools.scale_out.burst "$@" --timeout 4800
}
scaling='{"preprocess_concurrency":12,"normalization_concurrency":12,"stt_part_concurrency":12,"assembly_concurrency":8,"enrichment_concurrency":8,"embedding_concurrency":6,"worker_local_concurrency":1}'
for workers in 8 4 2 1; do
  measure_burst "scale-$stamp-$workers" 240 "$workers" --config "$scaling"
done
role_cfg='{"preprocess_concurrency":12,"normalization_concurrency":12,"stt_part_concurrency":12,"assembly_concurrency":8,"enrichment_concurrency":8,"embedding_concurrency":6,"worker_local_concurrency":4}'
INGEST_TRACK_ACTIVE=1 INGEST_MODE=http INGEST_HTTP_CLIENT=stream INGEST_SOCKETS=16 \
  measure_burst "replace-$stamp" 2048 8 --start-workers 6 --live --api 2 --require-live-kill \
  --kills 4 --replace-killed --targets stt vision after-ENRICH_CHUNK after-EMBED_BATCH \
  --roles PREPROCESS_REQUEST+NORMALIZE_VIDEO TRANSCRIBE_PART+ASSEMBLE_CHUNKS ENRICH_CHUNK+EMBED_BATCH \
  --config "$role_cfg" > "$OUT/replace-$stamp.log" 2>&1
measure_burst "roles-$stamp" 180 8 --kills 2 --targets stt vision \
  --roles PREPROCESS_REQUEST+NORMALIZE_VIDEO TRANSCRIBE_PART+ASSEMBLE_CHUNKS ENRICH_CHUNK+EMBED_BATCH \
  --config "$role_cfg"
INGEST_MODE=http-batch INGEST_HTTP_CLIENT=stream INGEST_SOCKETS=16 INGEST_WAVES=8 INGEST_GROUP_SIZE=8 \
  measure_burst "bulk-$stamp" 16384 8 --live --api 4 --require-live-kill --kills 4 \
  --targets after-NORMALIZE_VIDEO after-TRANSCRIBE_PART after-ASSEMBLE_CHUNKS after-ENRICH_CHUNK \
  --roles PREPROCESS_REQUEST+NORMALIZE_VIDEO TRANSCRIBE_PART+ASSEMBLE_CHUNKS ENRICH_CHUNK+EMBED_BATCH \
  --config "$role_cfg"
timeout -k 12 4860 .venv/bin/python -u -m tools.scale_out.lock_probe "wide-$stamp" > "$OUT/lock-$stamp.log" 2>&1 &
probe=$!
INGEST_TRACK_ACTIVE=1 INGEST_MODE=http INGEST_HTTP_CLIENT=stream INGEST_SOCKETS=768 \
  measure_burst "wide-$stamp" 32768 8 --live --api 16 --require-live-kill --kills 4 \
  --targets stt vision after-NORMALIZE_VIDEO after-ASSEMBLE_CHUNKS \
  --roles PREPROCESS_REQUEST+NORMALIZE_VIDEO TRANSCRIBE_PART+ASSEMBLE_CHUNKS ENRICH_CHUNK+EMBED_BATCH \
  --config "$role_cfg" > "$OUT/wide-$stamp.log" 2>&1 || {
    kill "$probe" 2>/dev/null || true
    wait "$probe" || true
    exit 1
  }
wait "$probe"
timeout -k 6 120 .venv/bin/python -m tools.scale_out.timing "wide-$stamp"
measure_burst "replay-$stamp" 26 4 --scenario replay --kills 2 --targets stt vision
measure_burst "double-replay-$stamp" 52 8 --scenario replay --kills 2 --targets stt vision \
  --config '{"normalization_concurrency":3,"stt_part_concurrency":12,"assembly_concurrency":6,"enrichment_concurrency":8,"embedding_concurrency":4,"worker_local_concurrency":3}'
for mode in short ffmpeg; do
  measure_burst "$mode-$stamp" 24 3 --scenario "$mode" --config '{"normalization_concurrency":3}'
done
front=PREPROCESS_REQUEST+TRANSCRIBE_PART+ASSEMBLE_CHUNKS
back=ENRICH_CHUNK+EMBED_BATCH
cpu_roles=("$front" "$front" "$back" "$back" NORMALIZE_VIDEO NORMALIZE_VIDEO NORMALIZE_VIDEO NORMALIZE_VIDEO)
cpu_cfg='{"normalization_concurrency":4,"worker_local_concurrency":1}'
for trial in first-1 first-2 first-4 repeat-4 repeat-2 repeat-1; do
  total=$((4 + ${trial##*-}))
  measure_burst "cpu-$stamp-$trial" 72 "$total" --scenario ffmpeg --roles "${cpu_roles[@]:0:$total}" --config "$cpu_cfg"
done
measure_burst "cpu-kill-$stamp" 72 8 --scenario ffmpeg --roles "${cpu_roles[@]}" --config "$cpu_cfg" \
  --kills 2 --targets after-NORMALIZE_VIDEO stt
source_role=PREPROCESS_REQUEST+NORMALIZE_VIDEO
speech=TRANSCRIBE_PART+ASSEMBLE_CHUNKS
grow_roles=("$source_role" "$source_role" "$source_role" "$speech" "$speech" "$back" "$back" "$back")
growth_cfg='{"preprocess_concurrency":12,"normalization_concurrency":12,"stt_part_concurrency":12,"assembly_concurrency":8,"enrichment_concurrency":8,"embedding_concurrency":6,"worker_local_concurrency":3}'
for target in 8 6; do
  measure_burst "grow-$stamp-$target" 3072 "$target" --start-workers 6 \
    --roles "${grow_roles[@]:0:$target}" --config "$growth_cfg"
done
cfg='{"preprocess_concurrency":8,"normalization_concurrency":6,"stt_part_concurrency":8,"assembly_concurrency":6,"enrichment_concurrency":8,"embedding_concurrency":8,"worker_local_concurrency":4,"poll_interval_sec":0.1}'
INGEST_RETRY_WIDTH=2 limited_batch measure_burst "retry-$stamp" 8192 8 --live --api 4 \
  --require-live-kill --kills 4 --targets stt vision after-ENRICH_CHUNK after-EMBED_BATCH --config "$cfg"
INGEST_MODE=http INGEST_SOCKETS=16 measure_burst "tcp-$stamp" 10000 8 --live --api 4 \
  --require-live-kill --kills 4 --targets stt vision after-EMBED_BATCH embed --config "$cfg"
SCALE_ROLE_LIMITS=0 EXTERNAL_INGEST_MAX_CONCURRENT_FLUSHES=4 INGEST_WAVES=2 INGEST_MODE=asgi \
  measure_burst "asgi-$stamp" 20000 8 --live --api 4 --require-live-kill --kills 4 \
  --targets stt vision after-EMBED_BATCH embed --config "$cfg"
timeout 35 docker stop biblio-pipe-db
```

</details>

가시성 하한과 포화 실험은 `seek-{before,after}.log`, `polling-{before,after}.log`, `claim-compare.log`와 `slots-seek.log`를 참조한다. 재전송은 `limited-503-*.log`, `retry-320000.log`, `retry-live-8192.log`에 있다. 장애와 증설은 `live-tcp-32768.log`, `lock-probe-32768.log`, `hot-tcp-32768.log`, `lock-probe-hot.log`, `grow-6-*.log`, `cpu-role-*.log`, `cpu-kill.log`를 참조한다.

원본 로그는 `artifacts/load-tests/2026-12-pipeline-scale-out/`에 있다. 변경 전은 `ingress-before.log`, `scheduler-before.log`, `before-kill.log`를 참조한다. 과거 측정용 `baseline.py`와 `INGEST_MODE=legacy`는 기존 코드와 스키마에서만 실행한다. 변경 후는 `release-*.log`, `live-bulk-16384.log`, `visibility-plans.log`, `verified-*.log`, `replay-verified.log`, `stream-*.log`, `httpx-*.log`, `role-*.log`, `live-tcp-10000.log`, `asgi-*.log`, `slots-*.log`, `slots-*.plan`, `end-10000.log`, `live-commit.log`와 각 실험의 `events.jsonl`을 참조한다.

인메모리 브로커에는 DB와의 원자적 발행 보장이 없다. 부하·장애 실험에 한해 외부 유료 API 호출은 0회, 비용은 0원이다. 자격증명을 차단하고 재생 자료와 모의 어댑터를 사용했다. DB 세션이 살아 있는 채로 프로세스가 멈추면 별도 감시가 필요하다. 외부 사업자가 이미 접수한 호출은 장애 시 다시 제출될 수 있다. 저장 결과의 중복 검증 범위는 새 영상 ID별 DB 반영까지다.

## 전후 비교

비교 대상은 `dda96d8`과 `ed54a5c`다. 한 호스트에서 전→후 순서를 세 번 반복했다. 표는 실행별 값의 중앙값 [최소~최대]이다. 범위가 겹치거나 같은 코드 두 번의 변동보다 작은 차이는 **차이를 확인할 수 없음**으로 판단했다. 요청 단위는 양측 Mann-Whitney U 검정과 중앙값 비율(후/전)을 함께 계산했다. 한 실행 안에서 대기열을 공유한 요청들은 서로 영향을 준다. p값은 참고용이며 실행 단위의 차이를 판정하는 근거는 반복 범위다.

| 조건 | 변경 전 | 변경 후 |
|---|---|---|
| 코드와 DB | `git archive dda96d8`, app_before 0016 | ed54a5c와 같은 서비스 코드, app 0019 |
| 접수 | 단건 `POST /api/v1/videos`, API 1개 | 동일 |
| 워커 | 4개, 폴링 간격 설정 100ms | 동일 |
| 전처리 / 정규화 / STT / Vision / 임베딩 | 4개(프로세스당 1) / 2 / 4 / 2 / 1 | 4 / 2 / 4 / 2 / 1 |
| 조립 | 별도 큐 없음, STT 경로에서 실행 | 전용 슬롯 4개 |
| 사용 중인 수 / 상한 | 실행 중인 행 수, 전처리는 읽은 메시지 수 | 소유자가 있는 슬롯 수 |
| 대기 | READY·DISPATCHED 행, 전처리는 가시 상태인 메시지 | 큐의 메시지 수에서 점유 슬롯 수를 뺀 값 |
| 복구 검사 | 옛 재생 설정 1초 간격, 장애 시험 STT 가시성 제한 12초 | 주기적 배정 없음, 소유 세션 확인 |
| 실제 호출과 지연 재생 | 워밍업 1편 제외, 임베딩 묶음 1, 단계 전달 1회 | 동일 |
| DB | 전용 PostgreSQL의 연결 한도 100개, 관측 연결 포함 | 동일 |

영상 완료 시각은 DB에서 `READY`를 처음 확인한 시각이다. 약 50ms 간격으로 조회하므로 이보다 짧은 차이는 해석에 주의해야 한다. 각 단계 시간은 처리 시작부터 끝까지이며 대기 시간은 영상 전체 지연에 포함된다. 비효율 구간은 단계 대기가 양수이고 같은 단계의 점유 수가 상한보다 작은 1초 표본을 센다. 외부 호출은 응답 대기 중 CPU가 낮을 수 있다. 이 시험에서 정규화는 공통 모의 입력을 사용해 실제 FFmpeg의 CPU 효율은 평가 대상에서 제외했다. 아래의 `comparison/`은 `artifacts/load-tests/2026-12-pipeline-scale-out/comparison/`이다.

동일 코드 A/A에서 변경 후 버전으로 24편씩 두 번 처리했다. STT·Vision·임베딩을 각각 250ms로 고정했다. 워밍업 1편(1.87초와 2.47초)을 제외했다. 완료율은 2.079와 2.154편/초, 완료 지연 p50은 7.653초와 5.822초, p95는 11.190초와 10.194초, p99는 11.469초와 10.971초였다. 큰 값을 작은 값으로 나눈 배율은 각각 1.036, 1.314, 1.098, 1.045다. 두 실행 모두 24편을 완료했고 결과 누락과 데드락은 없었다. 같은 호스트에서 CUDA 의존성과 모델을 내려받던 시점이 일부 겹쳤다. 실제 지연 재생에는 별도로 A/A를 반복한다. 원본은 `comparison/aa-after-{1,2}/`에 있다.

### 무결성

발행 실패는 두 DB의 `pgmq.q_preprocess_request`에 같은 `BEFORE INSERT` 예외를 걸어 재현했다. 각 8건씩 3회, 양쪽 모두 24건이 HTTP 500이었다. 메시지 없이 남은 영상은 변경 전 8 [8~8]건, 변경 후 0 [0~0]건이었다. 옛 `VideoService.create_video`는 `session.commit()` 뒤에 `_publish_message`를 호출한다. 변경 후에는 `ExternalVideoIngestWriter`가 같은 트랜잭션에서 두 작업을 수행한다. 발행 장애 때 남은 행은 성공 응답 뒤의 유실과 구분했다. 원본은 `comparison/publish-{before,after}-{1,2,3}/`의 `http.jsonl`, `result.json`, `api.log`다.

워커 4개 중 1개에 신호를 보냈다. 각 조건에서 24편씩 3회, 각 버전에서 두 종류의 장애를 합쳐 144/144편이 완료됐다. 유실·중복 반영·정체·데드락은 모두 0건이었다.

| 관측값(중앙값 [최소~최대]) | 전 | 후 |
|---|---:|---:|
| STT 중 SIGKILL 뒤 동일 메시지 인계(ms) | 11,951.66 [11,919.01~12,023.06] | 79.20 [72.09~116.29] |
| Vision 중 SIGTERM 뒤 인계(ms) | 해당 없음, 원래 워커가 완료 | 36.06 [26.07~100.27] |
| SIGTERM 뒤 프로세스 종료(ms) | 3,483.42 [3,461.29~3,530.76] | 205.69 [191.83~213.24] |
| SIGTERM 때 모의 Vision 재호출(총 3회 시험) | 0 | 4 |

옛 워커는 SIGKILL 때 가시성 제한 12초가 지나야 다른 소비자가 같은 메시지를 읽었다. SIGTERM 때는 원래 프로세스가 실행 중이던 작업을 마쳤다. 장애 지점을 고정하려고 모의 호출에 넣은 3초 대기도 이 종료 시간에 들어간다. 변경 후에는 진행 중인 작업이 취소되고 다른 워커가 슬롯을 인계했다. SIGTERM 3회 동안 다른 STT 요청도 1회 반복됐다. 외부 요청 반복과 DB 결과 중복을 구분했다. 근거는 `comparison/{kill,term}-{before,after}-{1,2,3}/`의 `events.jsonl`, `result.json`, `exit.json`이다.

SIGKILL 3회 동안 양쪽에서 각각 STT 모의 호출 3건과 전처리 작업 1건을 다시 시작했다. SIGTERM 때는 변경 후에만 Vision 4건·STT 1건과 조립 1건을 다시 시작했다. 이 값은 같은 작업 키의 시작 기록을 센 결과다. DB의 시도 횟수만 봐서는 종료에 따른 재호출이 드러나지 않았다.

#### 실패한 요청과 중단된 단계

| 3회 중앙값 [최소~최대] | 전 | 후 |
|---|---:|---:|
| 발행 장애 워밍업(초) | 0.10 [0.09~0.12] | 0.07 [0.07~0.16] |
| HTTP 500 응답 p50(ms) | 420.55 [408.69~479.70] | 27.11 [23.54~34.27] |
| HTTP 500 응답 p95(ms) | 594.14 [575.03~671.05] | 87.82 [84.58~117.97] |
| HTTP 500 응답 p99(ms) | 596.34 [575.07~671.12] | 87.87 [84.63~118.06] |
| SIGKILL 워밍업(초) | 2.44 [2.10~2.80] | 1.71 [1.46~2.03] |
| SIGTERM 워밍업(초) | 2.04 [2.00~2.05] | 1.55 [1.40~1.55] |

발행을 거부한 HTTP 500 응답은 각 24건으로 U=576, p<0.001, 중앙값 비율 0.073이었다. 이 지연은 오류 처리와 응답에 걸린 시간이다. SIGTERM 때 변경 후 단계 종료 기록에서 예외가 난 작업은 Vision 4건, STT 1건, 조립 1건이었다. 모두 인계 후 완료됐다. SIGKILL로 중단된 작업은 종료 이벤트가 없으므로 해당 시도의 처리 시간 분포에는 넣지 않았다. 근거는 `comparison/publish-*/failure.json`, `{kill,term}-*/durations.csv`, `{publish,kill,term}-tests.json`이다.

### 실제 호출 4편씩 세 쌍

**처리 속도는 차이를 확인할 수 없었다.** 실행별 최대 DB 연결 수는 62개에서 14개로 줄었다. 13.78초짜리 한국어 모노 음성과 화면 1장을 고정했다. 실제 STT V2 `chirp_3`(us), Gemini 3.5 Flash-Lite(global), RTX 3050 Laptop의 BGE-M3를 호출했다. URL 다운로드, 원본 저장소, FFmpeg는 공통 모의 어댑터로 대체했다.

| 3회 중앙값 [최소~최대] | 전 | 후 |
|---|---:|---:|
| 워밍업 1편, 집계에서 제외(초) | 16.47 [13.38~25.84] | 14.58 [13.54~14.82] |
| 완료율(편/초) | 0.141 [0.137~0.150] | 0.126 [0.124~0.183] |
| 영상 완료 p50(초) | 21.23 [21.18~23.01] | 20.57 [19.91~21.30] |
| p95(초) | 27.56 [26.16~28.03] | 30.23 [21.62~30.67] |
| p99(초) | 28.17 [26.63~28.89] | 31.45 [21.85~31.86] |
| DB 연결 최대(100개 중) | 62 [62~64] | 14 [14~15] |
| DB CPU 중앙값(한 코어 100%) | 45.0% [44.2~47.8] | 11.1% [10.0~13.8] |
| STT / Vision / 임베딩 동시 최대 | 4 / 2 / 1 | 4 / 2 / 1 |

버전당 12편을 합친 지연은 양측 Mann-Whitney U=87, p=0.403, 중앙값 비율(후/전) 0.904였다. 4편짜리 실행의 p99는 최댓값에 가까우며 일반적인 꼬리 지연을 추정하기 어렵다. 전후 모두 처리 실패, 429, 재시도, DB 결과 누락·중복은 0건이었다. 429를 받았을 때의 동작은 검증하지 못했다.

워밍업을 뺀 24개 표본의 p50 / p95 / p99는 STT 16.431 / 19.952 / 24.051초, Vision 2.111 / 12.172 / 14.915초, 임베딩 0.225 / 0.334 / 0.388초였다. GPU 서버의 요청 대기는 최대 0.0ms였다. 모델의 CUDA 파라미터와 1,024차원 응답을 확인했다. 실험용 GCS 객체 7개를 각각 삭제하고 활성 객체와 이전 버전이 남지 않았음을 확인했다.

비용은 별도 사전 배정 9,981원 중 3,966.10원을 전송 전에 예약했다. 워밍업 포함 STT 30회 420초와 Gemini 30회 입력 35,580·출력 2,172토큰에 사전 단가를 적용하면 281.83원이다. GCS 22회와 내부 읽기·저장·전송 여유분까지 약 353.40원이다. 확정 청구액은 환율·세금에 따라 달라질 수 있다. 직전 실험 비용은 제외했다. 근거는 `comparison/real-{before,after}-{1,2,3}/`, `real-tests.json`, `gpu-inference.jsonl`, `gpu-server*.log`, `budget.jsonl`, `calibration.log`와 `gcs.log`다.

비용은 [Speech-to-Text V2](https://cloud.google.com/speech-to-text/pricing) 분당 $0.016, [Gemini 3.5 Flash-Lite](https://cloud.google.com/model-garden/pricing) 100만 토큰 기준 입력 $0.30·출력 $2.50, [Cloud Storage](https://cloud.google.com/storage/pricing)의 연산·전송·저장 여유분에 달러당 2,200원(세금 여유 포함)을 적용했다. 호출 82건을 전송 전 원장과 응답별 사용량으로 대조한 표는 `comparison/charges.csv`에 있다. 1초 간격으로 기록한 GPU 사용률의 실행별 최댓값은 전 50 [47~92]%, 후 15 [0~49]%, 메모리 최대는 양쪽 1,210 [1,210~1,210]MiB였다. 짧은 추론이 표본 사이에 끝날 수 있어 GPU 사용률 차이는 확인할 수 없다.

![실제 호출의 첫 전후 비교](images/paired-real.png)

원본은 `artifacts/load-tests/2026-12-pipeline-scale-out/comparison/real-{before,after}-1/`의 `samples.jsonl`, `docker.jsonl`, `gpu.jsonl`, `timeline.csv`다. 대기는 각 단계에서 기다리는 작업의 합이다. 점유율은 변경 전 실행 중인 작업 수, 변경 후 사용 중인 슬롯 수를 상한으로 나눴다.

<!-- paired-rows -->
### 측정 결과 누계

각 행에 완료한 수와 시도한 수를 먼저 적었다. 전후 각 3회가 끝난 지표는 중앙값 [최소~최대]다. 원본 경로는 `comparison/행이름-{before,after}-{1,2,3}/`이다.

| 조건 | 전·후 실행 수 | 전, 완료(편/초), p50·p95·p99(초) | 후, 완료(편/초), p50·p95·p99(초) | 유실 / 중복 / 데드락 / 관측 종료 시 미완료 |
|---|---:|---|---|---|
| real | 3 / 3 | 12/12편, 0.141 [0.137~0.150] / 21.23 [21.18~23.01] / 27.56 [26.16~28.03] / 28.17 [26.63~28.89] | 12/12편, 0.126 [0.124~0.183] / 20.57 [19.91~21.30] / 30.23 [21.62~30.67] / 31.45 [21.85~31.86] | 0 / 0 / 0 / 0 |
| mock4 | 3 / 3 | 12/12편, 0.132 [0.128~0.147] / 20.55 [20.48~21.80] / 29.13 [26.68~29.81] / 30.14 [27.15~30.94] | 12/12편, 0.134 [0.129~0.148] / 20.39 [19.59~21.33] / 28.55 [26.36~29.52] / 29.57 [26.87~30.63] | 0 / 0 / 0 / 0 |
| burst16 | 3 / 3 | 48/48편, 0.196 [0.194~0.204] / 46.46 [45.25~47.81] / 75.09 [71.80~76.36] / 80.47 [77.20~81.26] | 48/48편, 0.197 [0.196~0.206] / 45.88 [44.42~47.23] / 74.28 [71.41~75.57] / 79.82 [76.50~80.33] | 0 / 0 / 0 / 0 |
| burst64 | 3 / 3 | 192/192편, 0.229 [0.224~0.229] / 146.60 [145.71~147.82] / 266.33 [264.88~266.88] / 277.96 [274.00~279.41] | 192/192편, 0.228 [0.226~0.229] / 146.27 [145.54~146.29] / 265.92 [263.27~266.19] / 276.63 [273.46~279.01] | 0 / 0 / 0 / 0 |
| burst256 | 3 / 3 | 768/768편, 0.236 [0.235~0.236] / 549.37 [548.14~550.92] / 1027.66 [1026.09~1035.91] / 1073.28 [1070.40~1073.94] | 768/768편, 0.237 [0.235~0.237] / 548.40 [547.27~549.07] / 1027.19 [1024.33~1033.46] / 1071.01 [1069.54~1071.60] | 0 / 0 / 0 / 0 |
| profile | 3 / 3 | 48/48편, 0.195 [0.194~0.204] / 46.38 [44.97~48.12] / 75.59 [71.77~76.40] / 80.95 [77.12~81.03] | 48/48편, 0.197 [0.196~0.205] / 45.98 [44.42~47.56] / 74.27 [71.36~75.75] / 79.77 [76.80~80.54] | 0 / 0 / 0 / 0 |

| 조건 | 전·후 실행 수 | 전, 정상 완료(편/초), 큐 증가(건/분), 회복(초) | 후, 정상 완료(편/초), 큐 증가(건/분), 회복(초) | 유실 / 중복 / 데드락 / 관측 종료 시 미완료 |
|---|---:|---|---|---|
| rate6 | 3 / 3 | 54/54편, 0.100 [0.093~0.100] / 0.02 [-0.04~0.02] / 7.86 [7.64~21.32] | 54/54편, 0.100 [0.093~0.100] / 0.01 [-0.03~0.01] / 7.15 [7.07~21.43] | 0 / 0 / 0 / 0 |
| rate12 | 3 / 3 | 108/108편, 0.193 [0.193~0.207] / -0.02 [-0.03~0.05] / 21.10 [16.62~27.51] | 108/108편, 0.193 [0.193~0.207] / 0.03 [0.01~0.04] / 20.39 [16.54~27.16] | 0 / 0 / 0 / 0 |
| rate13 | 3 / 3 | 234/234편, 0.215 [0.215~0.218] / 0.01 [0.00~0.01] / 16.47 [15.80~25.32] | 234/234편, 0.215 [0.215~0.218] / -0.00 [-0.01~0.02] / 16.14 [15.60~24.78] | 0 / 0 / 0 / 0 |
| rate14 | 3 / 3 | 252/252편, 0.233 [0.230~0.233] / 0.03 [0.01~0.04] / 22.31 [19.88~30.61] | 252/252편, 0.233 [0.230~0.233] / 0.02 [-0.00~0.04] / 21.95 [19.63~30.01] | 0 / 0 / 0 / 0 |
| rate15 | 3 / 3 | 270/270편, 0.239 [0.239~0.245] / 0.63 [0.60~0.65] / 30.19 [29.71~42.77] | 270/270편, 0.239 [0.239~0.245] / 0.60 [0.58~0.60] / 29.06 [28.91~41.35] | 0 / 0 / 0 / 0 |
| rate18 | 3 / 3 | 162/162편, 0.240 [0.233~0.240] / 3.59 [3.54~3.66] / 60.86 [60.58~71.30] | 162/162편, 0.240 [0.233~0.240] / 3.56 [3.52~3.63] / 60.32 [60.24~71.37] | 0 / 0 / 0 / 0 |
| rate24 | 3 / 3 | 216/216편, 0.240 [0.240~0.240] / 9.59 [9.53~9.65] / 135.54 [135.17~138.68] | 216/216편, 0.240 [0.240~0.247] / 9.58 [9.51~9.61] / 135.48 [134.73~138.29] | 0 / 0 / 0 / 0 |
| hold14 | 3 / 3 | 840/840편, 0.232 [0.232~0.233] / 0.00 [0.00~0.01] / 19.98 [19.71~23.01] | 840/840편, 0.232 [0.232~0.233] / 0.00 [0.00~0.00] / 19.28 [18.76~22.78] | 0 / 0 / 0 / 0 |
<!-- /paired-rows -->

### 실측 지연 재생

실제 지연을 재생한 변경 후 코드 A/A는 16편씩 두 번 모두 완료했다. 워밍업은 20.05초, 19.60초였다. 완료율은 0.2036 / 0.2049편/초, 완료 지연 p50은 46.26 / 45.77초, p95는 71.94 / 71.17초, p99는 77.25 / 76.71초였다. 큰 값과 작은 값의 차이를 작은 값으로 나눈 비율은 각각 0.61%, 1.07%, 1.08%, 0.70%다. 실측 분포를 재생한 비교에는 이 값을 적용했다. 원본은 `comparison/calibration-after-{1,2}/`에 있다.

#### 실제 호출과 같은 4편으로 재생한 결과

| 지표 | 전 · 모의 3회 | 후 · 모의 3회 | 실제 대비 차이(전 / 후) |
|---|---:|---:|---:|
| 동시 제출 후 완료율(편/초) | 0.132 [0.128~0.147] | 0.134 [0.129~0.148] | −6.8% / +6.5% |
| 완료 p50(초) | 20.55 [20.48~21.80] | 20.39 [19.59~21.33] | −3.2% / −0.9% |
| p95(초) | 29.13 [26.68~29.81] | 28.55 [26.36~29.52] | +5.7% / −5.6% |
| p99(초) | 30.14 [27.15~30.94] | 29.57 [26.87~30.63] | +7.0% / −6.0% |
| 워밍업 1편(초) | 20.43 [20.08~20.88] | 19.67 [19.51~20.03] | 집계 제외 |
| DB 연결 최대(개) | 63 [63~63] | 14 [13~14] | +1개 / 0개 |

양쪽 모두 12/12편이 완료됐다. 모의 전후 지연은 U=82, p=0.583, 중앙값 비율 0.979다. **전후 처리 속도는 차이를 확인할 수 없음**으로 판정했다. 실제 대비 차이는 같은 버전의 실행 중앙값으로 계산했다. 실제 지연 표본은 각 단계별로 24개씩이며 쌍 순서에 따라 0·8·16번째에서 시작해 순환했다. 외부 서비스의 시간대별 장애나 단계 간 지연 상관관계는 재현하지 않는다. 원본은 `comparison/delays.json`, `mock4-{before,after}-{1,2,3}/`, `mock4-{1,2,3}.png`, `mock4-tests.json`이다.

<!-- paired-burst -->
### 16·64·256편 동시 제출

**단건 등록은 빨라졌다. 영상 완료 속도는 차이를 확인할 수 없음으로 판정했다.** 256편에서 접수 속도는 3.19배가 됐지만 양쪽 모두 18분가량 걸렸다. STT가 동시 4개를 사용한 구간이 전체의 97%를 넘었다. 실제 표본의 STT 평균 16.622초로 계산하면, 대기 없이 계속 4개씩 처리해도 분당 약 14.44편이다. 이 값은 이번 입력과 상한에 한정한 계산값이다.

전후 각각 1,008편(16·64·256편씩 3회)을 접수하고 완료했다. HTTP 503, 실패, 유실, 중복 반영, 정체, 데드락은 모두 0건이다. 완료율은 첫 단건 요청부터 마지막 READY 관측까지의 영상 수를 초로 나눈 값이다.

| 부하 | 버전 | 완료(편/초) | p50(초) | p95(초) | p99(초) |
| --- | ---: | ---: | ---: | ---: | ---: |
| 16편 | 전 | 0.1956 [0.1940~0.2037] | 46.46 [45.25~47.81] | 75.09 [71.80~76.36] | 80.47 [77.20~81.26] |
| 16편 | 후 | 0.1970 [0.1963~0.2057] | 45.88 [44.42~47.23] | 74.28 [71.41~75.57] | 79.82 [76.50~80.33] |
| 64편 | 전 | 0.2285 [0.2238~0.2289] | 146.60 [145.71~147.82] | 266.33 [264.88~266.88] | 277.96 [274.00~279.41] |
| 64편 | 후 | 0.2278 [0.2258~0.2292] | 146.27 [145.54~146.29] | 265.92 [263.27~266.19] | 276.63 [273.46~279.01] |
| 256편 | 전 | 0.2361 [0.2350~0.2364] | 549.37 [548.14~550.92] | 1,027.66 [1,026.09~1,035.91] | 1,073.28 [1,070.40~1,073.94] |
| 256편 | 후 | 0.2365 [0.2355~0.2366] | 548.40 [547.27~549.07] | 1,027.19 [1,024.33~1,033.46] | 1,071.01 [1,069.54~1,071.60] |

접수 속도는 첫 단건 요청부터 마지막 HTTP 응답까지의 건수로 계산했다. 응답 지연에는 클라이언트가 소켓 6개를 기다린 시간도 들어간다. 같은 버전의 16편 재생 A/A에서 접수 속도는 84.5와 98.9건/초로 17.0% 차이가 났다. 3개 규모의 전후 접수 속도 차이는 각각 이 변동 폭을 넘었다.

| 부하 | 버전 | 워밍업(초) | 접수(건/초) | p50(ms) | p95(ms) | p99(ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 16편 | 전 | 20.50 [20.41~21.05] | 22.7 [21.5~28.0] | 540.6 [415.3~578.3] | 701.6 [547.4~739.5] | 704.1 [566.4~741.6] |
| 16편 | 후 | 19.87 [19.47~19.98] | 106.6 [91.5~106.9] | 84.9 [81.4~106.4] | 149.2 [149.1~174.3] | 149.3 [149.1~174.3] |
| 64편 | 전 | 20.57 [19.80~20.98] | 28.6 [25.3~34.4] | 1,266.0 [1,077.1~1,487.8] | 2,170.4 [1,790.2~2,428.4] | 2,238.4 [1,858.4~2,521.5] |
| 64편 | 후 | 19.49 [19.47~20.04] | 96.3 [51.1~100.2] | 335.4 [330.3~639.1] | 654.2 [630.1~1,238.7] | 663.4 [638.1~1,250.9] |
| 256편 | 전 | 20.81 [20.39~21.20] | 25.8 [23.2~27.2] | 5,702.0 [5,118.2~5,815.4] | 9,519.1 [9,051.3~10,464.6] | 9,846.7 [9,343.5~10,973.7] |
| 256편 | 후 | 19.94 [19.77~20.10] | 82.3 [80.6~82.3] | 1,578.8 [1,577.4~1,643.8] | 2,976.6 [2,964.5~3,011.6] | 3,104.4 [3,073.4~3,174.2] |

<details>
<summary>요청별 분포와 실행 중 자원 사용량</summary>

| 부하 | 단계 | 표본 전 / 후 | U | p | 중앙값 후/전 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 16편 | 전체 | 48 / 48 | 1,190.0 | 0.783 | 0.988 |
| 16편 | HTTP | 48 / 48 | 2,304.0 | <0.001 | 0.171 |
| 64편 | 전체 | 192 / 192 | 18,574.0 | 0.896 | 0.993 |
| 64편 | HTTP | 192 / 192 | 32,501.0 | <0.001 | 0.288 |
| 256편 | 전체 | 768 / 768 | 295,928.0 | 0.907 | 0.998 |
| 256편 | HTTP | 768 / 768 | 523,120.0 | <0.001 | 0.286 |

| 부하 | 버전 | 워커 CPU 합계 p50(%) | 워커 RSS 합계 최대(MiB) | 최대 DB 연결 | DB CPU p50(%) | DB 메모리 최대(MiB) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 16편 | 전 | 31.8 [19.0~33.7] | 448 [448~450] | 67 [67~68] | 39.4 [23.7~43.4] | 283 [282~287] |
| 16편 | 후 | 14.0 [8.0~16.0] | 439 [439~439] | 18 [18~19] | 10.0 [6.4~11.5] | 165 [160~175] |
| 64편 | 전 | 21.0 [19.0~34.7] | 462 [462~462] | 69 [67~72] | 24.7 [24.5~42.0] | 308 [303~324] |
| 64편 | 후 | 15.0 [9.0~17.0] | 447 [447~448] | 18 [18~19] | 10.5 [6.5~11.5] | 185 [183~190] |
| 256편 | 전 | 35.1 [30.0~40.6] | 474 [472~477] | 71 [71~72] | 43.9 [40.0~46.1] | 343 [338~354] |
| 256편 | 후 | 16.3 [15.7~18.6] | 457 [456~457] | 19 [19~21] | 11.6 [11.0~13.1] | 208 [208~213] |

| 부하 | 버전 | STT 상한 도달(%) | 최대 대기(건) | 대기 중 여유(초) | 비율(%) |
| --- | ---: | ---: | ---: | ---: | ---: |
| 16편 | 전 | 75.9 [67.1~79.5] | 12 [12~14] | 6 [5~11] | 7.6 [6.0~13.4] |
| 16편 | 후 | 78.0 [69.5~78.2] | 12 [12~12] | 2 [1~4] | 2.6 [1.2~4.9] |
| 64편 | 전 | 91.1 [88.9~92.9] | 60 [60~60] | 32 [26~33] | 11.1 [9.3~11.8] |
| 64편 | 후 | 91.8 [90.1~93.6] | 60 [60~60] | 7 [7~9] | 2.5 [2.5~3.2] |
| 256편 | 전 | 97.2 [96.9~97.2] | 252 [251~252] | 102 [97~109] | 9.4 [9.0~10.0] |
| 256편 | 후 | 97.6 [97.3~97.8] | 252 [252~252] | 32 [32~34] | 3.0 [2.9~3.1] |

</details>

#### 대기 작업이 있는데 자리가 비었던 구간

256편에서 같은 단계에 남은 일과 빈자리가 동시에 있었던 1초 표본은 전체의 9.4%에서 3.0%로 줄었다. 여러 단계가 동시에 해당하면 한 번만 셌다. Vision에서 차이가 가장 컸다. 해당 단계의 여유 시간은 74 [68~87]초에서 8 [7~11]초로 줄었다.

- 변경 전 3회 합계 229초 중 208초에는 Vision의 큐 메시지 수가 실행 중인 수 이하였다. 그중 87초에는 큐 자체가 비어 있었다. 조립은 작업을 READY로 저장하고, 기존 작업이 끝나거나 주기적인 복구 검사가 실행될 때 스케줄러가 메시지를 배정한다. 이 실험의 이전 버전 복구 검사 간격은 1초다.
- 변경 후에는 조립 시점에 `StagePublisher.enrich`가 같은 트랜잭션에서 메시지를 발행한다. Vision 대기와 여유가 겹친 26초에는 모두 실행 중인 수보다 큐 메시지가 많았다. STT 대기가 계속돼 이 변화가 전체 처리량 증가로 이어지지는 않았다.

근거는 `comparison/burst256-{before,after}-{1,2,3}/timeline.csv`의 `vision_waiting`, `vision_busy`, `vision_messages`와 워커의 `src/infra/db/transcript_assembly.py`, 변경 전 `src/services/pipeline_recovery.py`, `src/infra/db/enrichment_repository.py`, 변경 후 `src/infra/db/stage_publisher.py`다. 시간 분해능이 1초이므로 각 요청의 정확한 배정 대기 시간은 알 수 없다.

![동시 제출 256편의 시간대별 처리와 자원 사용량](images/paired-burst256.png)

원본은 `artifacts/load-tests/2026-12-pipeline-scale-out/comparison/burst256-{before,after}-1/`의 `samples.jsonl`, `docker.jsonl`, `timeline.csv`다. 비교별 나머지 그래프는 같은 상위 폴더의 `burst{16,64,256}-{1,2,3}.png`다.

#### 1,024편은 호스트 메모리 보호로 중단

변경 전 첫 실행에서 별도 워밍업 20.96초 뒤 1,024편 전부가 42.98초 이내에 HTTP 202를 받았다. 1,085.37초까지 남은 기록에는 255편이 READY였다. **미완료 769편**에는 단계별 대기 763건과 처리 중 6건이 포함된다. 관측한 범위에서 실패와 데드락은 0건이다. 최종 결과 행과 보관함 대조 전에 중단돼 전체 영상의 무결성·백분위·처리량은 판정에서 제외했다.

여유 메모리는 마지막 1초 표본에 1,483MiB였다. 그 뒤 더 자주 검사하는 `check_memory()`에서 1,200MiB 이하일 때 발생하는 `MemoryError: Host memory guard`가 기록됐다. 1GB 미만 도달 여부와 급감 원인은 확인되지 않았다. 호스트 보호 기준에 따라 워커와 API를 중지하고 데이터를 정리했다. 30분 제한이나 서비스 자체의 처리 한계로 해석할 수 없어 이 단계에서 증량과 후속 회차를 중단했다. 원본은 `comparison/burst1024-before-1.log`, `burst1024-before-1/{partial.json,samples.jsonl,exit.json,timeline.csv}`, `burst1024-1.png`다.
<!-- /paired-burst -->

<!-- paired-limits -->
### 외부 API 동시 실행 상한

호출 시작과 반환을 작업 키·PID별로 대조해 같은 시각에 실행된 최대 수를 계산했다. 단계의 점유율과 짧은 호출의 실제 동시 수를 구분했다. 워밍업은 제외했다.

| 조건 | 전 STT / Vision / 임베딩 | 후 STT / Vision / 임베딩 | 상한 초과 | 외부 호출 반복 |
|---|---:|---:|---:|---:|
| 실제 4편, 각 3회 | 4 / 2 / 1 | 4 / 2 / 1 | 0 | 0 |
| 모의 4·16·64·256편, 규모별 각 3회 | 4 / 2 / 1 | 4 / 2 / 1 | 0 | 0 |

모든 실행의 최대 수가 같아 최소와 최대도 표의 값과 같다. 실제 429는 0건이었다. 대량 재생으로는 제공자의 실제 할당량이나 429 이후 동작을 검증할 수 없다. 근거는 각 실행의 `events.jsonl`, `result.json`에서 `calls`, `peaks`, `repeated`, `attempts`이며 실제 응답과 과금은 `provider.jsonl`에 있다.

1,024편 중단 전에도 외부 호출의 최대 동시 수는 4 / 2 / 1이었다. 256편에서 변경 전 정규화·전사 핸들러가 동시에 열려 있던 최댓값은 매번 3개·5개였고, 변경 후에는 2개·4개였다. 이전 전사 핸들러는 STT 결과를 저장하고 다음 전사를 배정한 뒤 조립까지 수행한다. 따라서 이전 핸들러가 끝나기 전에 다음 작업이 시작될 수 있다. 외부 STT 호출 자체는 최대 4개였다. 근거는 변경 전 `src/infra/db/transcription_repository.py`와 `events.jsonl`의 단계 시작·종료 및 호출·반환 시각이다.
<!-- /paired-limits -->

<!-- reproduce -->
### 전후 비교 재현

<details>
<summary>격리된 DB 준비와 지연 재생 명령</summary>

전용 호스트에서만 사용한다. `services/core-api/.venv`와 `services/pipeline-worker/.venv`가 필요하다. 워커의 Poetry `bench` 그룹에 psutil 7.2.2, SciPy 1.16.3, matplotlib 3.10.9, hdrhistogram 0.10.8을 넣었다. 백분위는 NumPy 2.4.4로 계산했다. k6 2.4.0과 py-spy 0.4.4는 CLI로 설치했다. 그래프의 한글은 Noto Sans CJK 글꼴을 사용했다.

1. `biblio-pipe-db`에서만 각 DB의 사용자 데이터와 큐·보관함이 비었는지 확인한다. `app`에는 0019를 적용한다. 과거 소스는 빈 `$OUT/baseline-src`에 `git archive dda96d8 | tar -x -C "$OUT/baseline-src"`로 푼다. 기존 폴더에 덮어쓰지 않는다.
2. 별도 `app_before`를 만들고 컨테이너의 `/docker-entrypoint-initdb.d/{000-vector,001-pgmq}.sql`을 이 DB에 적용한다. 옛 `services/core-api`에서 `DATABASE_URL=postgresql+asyncpg://postgres:bench@127.0.0.1:55800/app_before`와 현재 core-api의 Alembic 실행 파일로 `upgrade 0016_pipeline_failed_stages`까지만 실행한다.
3. 전용 인스턴스의 `shared_preload_libraries`에 `pg_stat_statements`를 넣어 재시작한 뒤 두 DB에 같은 이름의 확장을 만든다. 이 실험은 양쪽의 빈 테이블을 `VACUUM FULL ANALYZE`로 정리한 뒤 시작했다. 각 회차는 워밍업 뒤 해당 DB의 쿼리 통계만 초기화한다. 종료 시 임시 설정은 원래대로 복원한다.
4. `comparison/delays.json`은 실제 호출 6회의 `events.jsonl`, `provider.jsonl` 등에서 `python -m tools.scale_out.calibrate`로 만든 로컬 자료다. 원본과 그래프의 전체 묶음은 Git에 포함하지 않았다. 아래 명령은 이 파일을 이용해 외부 요청 없이 동작한다. 같은 시나리오를 번갈아 실행하며 실행 이름은 매번 새로 정한다.

```bash
set -eu
export OUT="$PWD/artifacts/load-tests/2026-12-pipeline-scale-out"
export TMPDIR="$OUT" MPLCONFIGDIR="$OUT/comparison/mpl" PYTHONDONTWRITEBYTECODE=1
export GOOGLE_APPLICATION_CREDENTIALS=/nonexistent CLOUDSDK_CONFIG=/nonexistent
export AUDIO_PART_DURATION_SEC=300 AUDIO_PART_OVERLAP_SEC=5
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
cd services/pipeline-worker
label="repeat$(date -u +%Y%m%d%H%M%S)"
for n in 1 2 3; do
  for side in before after; do
    timeout -k 30 2200 .venv/bin/python -m tools.scale_out.compare \
      "$label-$side-$n" "$side" 16 --mode replay --offset "$(((n-1)*8))" --timeout 1800
  done
done
timeout 180 .venv/bin/python -m tools.scale_out.compare_plot "$label" "동시 제출 16편"
timeout 180 .venv/bin/python -m tools.scale_out.compare_report "$label"
```

동시 제출에는 기존 `ingress.py`의 `http_sender`와 `timed_burst`를 썼다. 이전 DB 주소와 요청별 관측 함수를 받을 수 있게 했고, 옛 버전에 없는 일괄 등록 설정은 읽지 않는다. 같은 API에 6개 소켓으로 단건 요청을 보낸다. 속도 시험에는 앞의 호출 인수를 예컨대 `"$label-$side-$n" "$side" 84 --mode replay --offset "$(((n-1)*8))" --rate 14 --duration 360 --timeout 2160`으로 바꾼다. `timeout`의 바깥 제한도 워밍업과 정리 시간을 포함하도록 늘린다. `load-tests/k6/scenarios/pipeline-video.js`가 예정 시각을 기록한다. 장애는 모의 지연 0.25초에서 `24 --fault kill`, `24 --fault term`, 소비를 멈춘 상태에서 `8 --fault publish`로 재현한다. 발행 실패는 `result.json`과 `http.jsonl`에서 별도로 집계한다.

실행별 `warm.json`은 제외한 워밍업, `videos.csv`는 예정·전송·응답과 완료 지연, `durations.csv`는 단계별 소요 시간, `timeline.csv`는 1초 자원·큐·처리량이다. `summary.json`에는 p50·p95·p99, 단계별 시작·성공·실패율, HTTP 상태와 자원 수치가 있다. 실제 저장 결과와 메시지 대조는 `result.json`에 있다. `compare_report`에 원하는 실험 이름을 함께 넘기면 `ranges.csv`(실행별 값·중앙값·범위)와 `minutes.csv`(유입 중 1분 단위 변화)를 다시 만든다. 시간 제한에 걸린 표본은 `_partial`로 분리한다.

</details>
<!-- /reproduce -->

### 지속 유입의 시간 기준

k6의 `constant-arrival-rate`가 앞선 응답과 관계없이 단건 등록을 시작한다. 영상 지연은 시나리오 시작 시각에 순번별 간격을 더한 **예정 시각**부터 READY 관측까지다. 발송과 응답이 밀린 시간도 들어간다. 워밍업 1편을 별도로 처리하고, 지속 유입의 첫 30초는 처리량과 대기 추세에서 뺐다. 영상 지연은 모든 예정 요청을 추적해 유입 종료 뒤 완료한 영상까지 포함한다.

이 호스트에서 시스템 시각과 단조 시계의 간격이 바뀌었다. 분당 6편 예비 실행에서 그 차이는 180초 동안 450ms 늘었다. 같은 시각대의 전송 시작 지연 p99는 벽시계 기준 450ms, 단조 시계 기준 약 4ms였다. k6의 최초 예정 시각과 요청 간격은 그대로 두고, 1초마다 함께 기록한 두 시계의 차이를 NumPy로 선형 보간해 발송·응답·READY·큐 배출을 같은 경과 시간으로 표시했다. 관측 시각의 보간에는 표본 간격과 DB 조회 시간에 따른 오차가 있다. 짧은 차이를 해석할 때는 이 점을 고려해야 한다.

원본은 `k6-requests.log`, `terminal.jsonl`, `samples.jsonl`이고, `videos.csv`의 `wall_start`, `wall_end`, `wall_seconds`와 `summary.json`의 `wall_launch_ms`, `wall_latency`, `wall_drift_ms`로 벽시계 기준의 결과도 확인할 수 있다.

유입 창은 시작을 포함하고 종료 시각을 제외한다. 분당 6편 예비 한 쌍은 180초에 해당하는 순번까지 실행돼 18건과 19건이 전송됐다. k6의 `submitted` 임계값이 이를 감지했다. 두 실행을 모두 제외하고, 이후에는 창 밖 순번을 HTTP 요청 전에 `outside_input_window`로만 센다. 계획한 순번 전체, 전송 수, 실제 HTTP 수, `dropped_iterations`를 따로 대조했다. 제외한 기록은 `comparison/boundary-extra/`에 있다.

<!-- input-rates -->
### 지속 가능한 처리량과 과부하에서의 회복

**양쪽 모두 분당 14편까지 안정 기준을 충족했고, 15편부터 대기가 늘었다.** 초당 정상 완료 수는 분당 15·18·24편에서 약 0.24편을 유지했다. 분당 24편을 보내면 약 14.4편이 완료되고 나머지 약 9.6편이 매분 대기열에 쌓였다. 이 범위에서 처리량 하락은 확인되지 않았다. 요청 거절이 없어 초과분은 대기 시간에 반영됐다.

- 분당 6·12·18·24편은 180초, 경계인 13·14·15편은 360초 동안 보냈다. 속도마다 전후 세 쌍, 총 42회에서 2,592편을 모두 완료했다. 양쪽 모두 HTTP 503 거절률 0%, 처리 실패·재시도·유실·중복 반영·정체·데드락은 0건이었다.
- 초당 정상 완료 수는 유입 시작 30초 후부터 종료 직전까지 READY로 바뀐 수를 그 구간의 초 수로 나눴다. 짧은 구간에서는 완료 시각이 경계를 넘나들어 실제 유입률과 차이가 난다. 각 요청의 영상 지연은 예정 시각부터 잰다.
- 같은 구간에서 초당 대기량과 미완료 영상 수를 각각 시간에 대해 선형회귀했다. 첫 30초와 끝 30초의 평균 대기도 비교했다. 세 번 모두 두 기울기가 분당 +0.5 이내이고 평균 대기 증가가 2건 이내일 때 안정 후보로 정했다. +0.5는 경계를 분당 1편 단위로 좁히기 위해 둔 허용폭이다. 미완료 수는 등록 후 READY나 실패에 아직 도달하지 않은 영상 수다.

| 유입 | 완료(편/초) 전 | 완료(편/초) 후 | 대기 증가(건/분) 전 | 대기 증가(건/분) 후 |
| --- | ---: | ---: | ---: | ---: |
| 6편/분 | 0.100 [0.093~0.100] | 0.100 [0.093~0.100] | 0.02 [-0.04~0.02] | 0.01 [-0.03~0.01] |
| 12편/분 | 0.193 [0.193~0.207] | 0.193 [0.193~0.207] | -0.02 [-0.03~0.05] | 0.03 [0.01~0.04] |
| 13편/분 | 0.215 [0.215~0.218] | 0.215 [0.215~0.218] | 0.01 [0.00~0.01] | 0.00 [-0.01~0.02] |
| 14편/분 | 0.233 [0.230~0.233] | 0.233 [0.230~0.233] | 0.03 [0.01~0.04] | 0.02 [0.00~0.04] |
| 15편/분 | 0.239 [0.239~0.245] | 0.239 [0.239~0.245] | 0.63 [0.60~0.65] | 0.60 [0.58~0.60] |
| 18편/분 | 0.240 [0.233~0.240] | 0.240 [0.233~0.240] | 3.59 [3.54~3.66] | 3.56 [3.52~3.63] |
| 24편/분 | 0.240 [0.240~0.240] | 0.240 [0.240~0.247] | 9.59 [9.53~9.65] | 9.58 [9.51~9.61] |

분당 14편에서 두 버전의 p50은 22.13초와 21.53초였다. 변경 후 약 0.6초 짧고 실행별 범위는 겹치지 않았지만, 요청을 합친 검정은 p=0.080이었다. 분당 24편에서는 p95가 각각 131.68초와 131.50초로 늘었다. 이 부하에서 두 버전의 지연과 회복 속도는 차이를 확인할 수 없었다.

#### 유입 중단 후 회복

예정된 유입 종료부터 영상이 모두 완료되고 남은 큐와 진행 중인 작업이 없어질 때까지 쟀다. 배출 속도는 이 구간에 완료된 영상 수를 회복 시간으로 나눈 값이다. 분당 24편에서 3분간 유입을 받은 뒤 양쪽 모두 중앙값 33편이 남았고 약 2분 15초가 더 걸렸다.

| 부하 | 버전 | 중단 후 완료(편) | 회복(초) | 배출(편/초) |
| --- | ---: | ---: | ---: | ---: |
| 6편/분 | 전 | 2 [1~2] | 7.86 [7.64~21.32] | 0.254 [0.047~0.262] |
| 6편/분 | 후 | 2 [1~2] | 7.15 [7.07~21.43] | 0.280 [0.047~0.283] |
| 12편/분 | 전 | 4 [3~5] | 21.10 [16.62~27.51] | 0.182 [0.181~0.190] |
| 12편/분 | 후 | 4 [3~5] | 20.39 [16.54~27.16] | 0.184 [0.181~0.196] |
| 13편/분 | 전 | 4 [4~5] | 16.47 [15.80~25.32] | 0.243 [0.158~0.317] |
| 13편/분 | 후 | 4 [4~5] | 16.14 [15.60~24.78] | 0.248 [0.161~0.320] |
| 14편/분 | 전 | 5 [5~5] | 22.31 [19.88~30.61] | 0.224 [0.163~0.252] |
| 14편/분 | 후 | 5 [5~5] | 21.95 [19.63~30.01] | 0.228 [0.167~0.255] |
| 15편/분 | 전 | 8 [7~9] | 30.19 [29.71~42.77] | 0.232 [0.187~0.303] |
| 15편/분 | 후 | 8 [7~9] | 29.06 [28.91~41.35] | 0.242 [0.193~0.310] |
| 18편/분 | 전 | 15 [15~16] | 60.86 [60.58~71.30] | 0.248 [0.210~0.263] |
| 18편/분 | 후 | 15 [15~16] | 60.32 [60.24~71.37] | 0.249 [0.210~0.266] |
| 24편/분 | 전 | 33 [33~33] | 135.54 [135.17~138.68] | 0.243 [0.238~0.244] |
| 24편/분 | 후 | 33 [32~33] | 135.48 [134.73~138.29] | 0.239 [0.236~0.245] |

![분당 24편 유입을 180초에 멈춘 뒤 대기를 모두 처리하는 과정](images/paired-rate24.png)

원본은 `artifacts/load-tests/2026-12-pipeline-scale-out/comparison/rate24-{before,after}-1/`의 `timeline.csv`, `samples.jsonl`, `docker.jsonl`, `k6-requests.log`다. 전체 속도별 그래프는 같은 상위 폴더의 `rate{6,12,13,14,15,18,24}-{1,2,3}.png`다.

#### 부하 발생기와 자원 사용

모든 실행에서 k6 제출 수와 실제 HTTP 요청 수가 계획과 일치했고 `dropped_iterations`는 0이었다. k6의 1초 CPU 최대는 3.0%, RSS 최대는 48.0MiB였다. 가장 큰 실행별 전송 지연 p99는 143ms로, 가장 짧은 요청 간격 2.5초 이내였다. 이 수치는 두 시계의 보간 오차를 포함한다.

분당 14편의 DB 연결 최대는 62 [62~62]개에서 15 [15~15]개로, DB CPU p50은 37.7 [37.3~38.4]%에서 9.9 [9.6~10.0]%로 줄었다. 워커 4개의 CPU 합계 p50도 36.9 [36.0~37.0]%와 14.0 [14.0~14.0]%였다. CPU는 한 코어가 100%다. 같은 속도에서 STT는 실행 시간의 약 87% 동안 상한에 도달했고, 분당 15편으로 높이면 양쪽 모두 약 99%가 됐다.

DB 메모리는 `docker stats`가 보고한 컨테이너 전체, DB 크기는 각 DB에서 최초 30초를 뺀 유입 구간의 시작·끝 차이다. 데이터 정리 후 재사용하는 페이지가 있어 같은 수의 영상도 물리 크기가 다를 수 있다. 42회 동안 워커 스왑은 0, 호스트 I/O 대기는 최대 1.9%였다. 공간 부족과 비정상 종료는 없었다.

<details>
<summary>예정 시각부터의 영상 지연과 분포 검정</summary>

| 부하 | 버전 | p50(초) | p95(초) | p99(초) |
| --- | ---: | ---: | ---: | ---: |
| 6편/분 | 전 | 19.94 [19.76~20.45] | 31.68 [29.24~32.60] | 33.30 [31.38~34.07] |
| 6편/분 | 후 | 19.58 [19.20~19.62] | 31.68 [28.37~31.74] | 33.07 [30.69~33.15] |
| 12편/분 | 전 | 20.09 [19.97~20.35] | 32.11 [31.21~32.84] | 33.34 [32.97~34.22] |
| 12편/분 | 후 | 19.64 [19.56~19.80] | 31.66 [30.71~32.05] | 33.03 [32.97~33.71] |
| 13편/분 | 전 | 20.58 [20.51~20.85] | 32.02 [31.88~32.36] | 34.58 [34.53~35.09] |
| 13편/분 | 후 | 20.14 [20.08~20.26] | 31.48 [31.48~31.94] | 34.59 [34.32~34.73] |
| 14편/분 | 전 | 22.13 [22.13~22.41] | 33.08 [33.06~33.36] | 36.40 [36.40~36.77] |
| 14편/분 | 후 | 21.53 [21.41~22.09] | 32.47 [32.25~32.55] | 35.86 [35.86~35.92] |
| 15편/분 | 전 | 29.26 [29.17~29.73] | 42.19 [41.64~42.73] | 46.05 [45.23~47.13] |
| 15편/분 | 후 | 28.76 [28.40~28.80] | 41.32 [40.99~41.35] | 45.76 [45.37~46.18] |
| 18편/분 | 전 | 42.08 [41.11~42.48] | 63.09 [61.24~64.14] | 69.90 [67.81~73.17] |
| 18편/분 | 후 | 42.00 [40.58~42.03] | 62.98 [61.09~63.48] | 70.08 [66.98~73.00] |
| 24편/분 | 전 | 78.18 [76.43~79.93] | 131.68 [130.59~133.18] | 138.33 [137.85~139.02] |
| 24편/분 | 후 | 77.90 [76.01~79.47] | 131.50 [130.41~132.58] | 138.28 [137.46~138.32] |

| 부하 | 단계 | 표본 전 / 후 | U | p | 중앙값 후/전 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 6편/분 | 전체 | 54 / 54 | 1,633.0 | 0.284 | 0.973 |
| 12편/분 | 전체 | 108 / 108 | 6,368.0 | 0.244 | 0.980 |
| 13편/분 | 전체 | 234 / 234 | 29,965.0 | 0.077 | 0.980 |
| 14편/분 | 전체 | 252 / 252 | 34,618.0 | 0.080 | 0.971 |
| 15편/분 | 전체 | 270 / 270 | 38,867.0 | 0.183 | 0.974 |
| 18편/분 | 전체 | 162 / 162 | 13,298.0 | 0.835 | 0.999 |
| 24편/분 | 전체 | 216 / 216 | 23,542.0 | 0.869 | 0.999 |

</details>

<details>
<summary>미완료 기울기와 마지막 30초의 평균 대기 변화</summary>

| 부하 | 버전 | 미완료 증가(편/분) | 대기 차이(건) |
| --- | ---: | ---: | ---: |
| 6편/분 | 전 | -0.13 [-0.13~0.05] | 0.03 [-0.10~0.07] |
| 6편/분 | 후 | -0.11 [-0.15~0.03] | 0.03 [-0.03~0.03] |
| 12편/분 | 전 | -0.02 [-0.09~0.03] | 0.00 [-0.10~0.03] |
| 12편/분 | 후 | -0.03 [-0.11~0.06] | 0.00 [-0.03~0.10] |
| 13편/분 | 전 | 0.00 [-0.05~0.04] | 0.07 [-0.03~0.20] |
| 13편/분 | 후 | 0.01 [-0.07~0.04] | -0.07 [-0.13~0.13] |
| 14편/분 | 전 | 0.03 [0.01~0.07] | 0.23 [0.03~0.27] |
| 14편/분 | 후 | 0.03 [0.00~0.04] | 0.27 [-0.07~0.33] |
| 15편/분 | 전 | 0.61 [0.58~0.68] | 3.27 [3.10~3.33] |
| 15편/분 | 후 | 0.57 [0.56~0.63] | 3.13 [3.03~3.13] |
| 18편/분 | 전 | 3.55 [3.51~3.63] | 7.20 [7.00~7.40] |
| 18편/분 | 후 | 3.57 [3.55~3.64] | 7.13 [6.97~7.33] |
| 24편/분 | 전 | 9.65 [9.50~9.68] | 19.13 [18.97~19.37] |
| 24편/분 | 후 | 9.61 [9.46~9.66] | 19.10 [19.03~19.30] |

</details>

<details>
<summary>k6 전송과 별도 워밍업</summary>

| 부하 | 버전 | 시작 지연 p99(ms) | k6 CPU 최대(%) | k6 최대 RSS(MiB) | 초당 전송 | 워밍업(초) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 6편/분 | 전 | 3.18 [2.59~3.98] | 2.1 [2.0~3.0] | 45.8 [45.7~46.6] | 0.100 [0.100~0.100] | 20.24 [20.19~20.61] |
| 6편/분 | 후 | 2.25 [0.81~5.34] | 2.1 [2.0~2.1] | 45.7 [45.6~46.8] | 0.100 [0.100~0.100] | 19.68 [19.64~20.03] |
| 12편/분 | 전 | 5.69 [0.66~7.83] | 3.0 [2.1~3.0] | 46.6 [46.5~46.9] | 0.200 [0.200~0.200] | 20.36 [20.12~20.41] |
| 12편/분 | 후 | 4.38 [2.13~24.05] | 3.0 [2.0~3.0] | 46.0 [45.8~47.1] | 0.200 [0.200~0.200] | 19.90 [19.80~19.96] |
| 13편/분 | 전 | 9.90 [2.88~50.28] | 3.0 [2.1~3.0] | 46.7 [46.6~47.1] | 0.217 [0.217~0.217] | 20.41 [20.24~20.44] |
| 13편/분 | 후 | 4.20 [3.96~5.51] | 3.0 [2.0~3.0] | 47.2 [46.9~47.4] | 0.217 [0.217~0.217] | 19.70 [19.70~19.73] |
| 14편/분 | 전 | 10.90 [8.36~15.86] | 3.0 [2.1~3.0] | 47.8 [46.9~48.0] | 0.233 [0.233~0.233] | 20.27 [20.12~20.34] |
| 14편/분 | 후 | 4.54 [2.27~8.62] | 3.0 [3.0~3.0] | 46.5 [46.4~46.5] | 0.233 [0.233~0.233] | 19.76 [19.71~19.76] |
| 15편/분 | 전 | 6.84 [4.19~95.72] | 3.0 [2.0~3.0] | 46.7 [46.4~47.2] | 0.250 [0.250~0.250] | 20.18 [20.16~20.58] |
| 15편/분 | 후 | 30.10 [1.73~31.58] | 2.0 [2.0~2.0] | 47.6 [47.3~47.7] | 0.250 [0.250~0.250] | 19.73 [19.58~19.87] |
| 18편/분 | 전 | 4.65 [1.30~5.69] | 2.0 [2.0~3.0] | 46.9 [46.0~47.2] | 0.300 [0.300~0.300] | 20.56 [20.53~21.00] |
| 18편/분 | 후 | 1.69 [1.02~5.01] | 2.0 [2.0~2.0] | 46.2 [46.1~47.2] | 0.300 [0.300~0.300] | 19.72 [19.66~20.03] |
| 24편/분 | 전 | 3.56 [2.24~5.05] | 2.0 [2.0~2.0] | 47.0 [46.7~47.3] | 0.400 [0.400~0.400] | 20.94 [20.38~20.95] |
| 24편/분 | 후 | 55.36 [2.90~142.70] | 2.0 [2.0~2.0] | 47.1 [46.2~47.2] | 0.400 [0.400~0.400] | 19.81 [19.56~20.15] |

</details>

<details>
<summary>단계에 대기가 있는데 자리가 빈 구간</summary>

| 부하 | 버전 | STT 상한 도달(%) | 최대 대기(건) | 대기 중 여유(초) | 비율(%) |
| --- | ---: | ---: | ---: | ---: | ---: |
| 6편/분 | 전 | 0.0 [0.0~0.0] | 1 [1~1] | 9 [9~11] | 6.0 [6.0~7.3] |
| 6편/분 | 후 | 0.0 [0.0~0.0] | 1 [1~1] | 3 [3~11] | 2.0 [2.0~7.3] |
| 12편/분 | 전 | 36.0 [35.3~38.0] | 1 [1~2] | 12 [8~13] | 8.0 [5.3~8.7] |
| 12편/분 | 후 | 36.0 [32.7~42.7] | 1 [1~2] | 15 [4~15] | 10.0 [2.7~10.0] |
| 13편/분 | 전 | 62.4 [60.6~63.3] | 2 [2~2] | 33 [32~34] | 10.0 [9.7~10.3] |
| 13편/분 | 후 | 62.1 [60.9~62.4] | 2 [2~2] | 10 [9~12] | 3.0 [2.7~3.6] |
| 14편/분 | 전 | 87.3 [87.0~87.9] | 2 [2~2] | 25 [25~39] | 7.6 [7.6~11.8] |
| 14편/분 | 후 | 87.6 [86.1~87.6] | 2 [2~2] | 11 [7~17] | 3.3 [2.1~5.2] |
| 15편/분 | 전 | 98.5 [97.9~98.5] | 5 [5~5] | 28 [20~32] | 8.5 [6.1~9.7] |
| 15편/분 | 후 | 99.4 [98.5~99.7] | 5 [5~5] | 7 [3~7] | 2.1 [0.9~2.1] |
| 18편/분 | 전 | 99.3 [99.3~100.0] | 11 [11~11] | 13 [12~19] | 8.7 [8.0~12.7] |
| 18편/분 | 후 | 98.7 [98.7~99.3] | 11 [11~11] | 9 [8~9] | 6.0 [5.3~6.0] |
| 24편/분 | 전 | 100.0 [99.3~100.0] | 29 [28~29] | 15 [15~16] | 10.0 [10.0~10.7] |
| 24편/분 | 후 | 100.0 [100.0~100.0] | 28 [28~29] | 4 [3~5] | 2.7 [2.0~3.3] |

</details>

<details>
<summary>워커 자원과 DB 사용량</summary>

| 부하 | 버전 | 워커 CPU 합계 p50(%) | 워커 RSS 합계 최대(MiB) | 최대 DB 연결 | DB CPU p50(%) | DB 메모리 최대(MiB) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 6편/분 | 전 | 29.8 [18.0~30.0] | 454 [453~455] | 59 [59~60] | 37.6 [23.6~37.9] | 271 [266~273] |
| 6편/분 | 후 | 11.0 [7.0~12.0] | 440 [438~440] | 11 [11~12] | 8.8 [5.8~9.2] | 139 [139~145] |
| 12편/분 | 전 | 34.0 [33.7~35.0] | 457 [455~458] | 61 [60~61] | 37.8 [37.8~38.6] | 284 [279~286] |
| 12편/분 | 후 | 13.0 [12.2~14.0] | 442 [441~442] | 13 [13~13] | 9.4 [9.2~10.0] | 155 [155~158] |
| 13편/분 | 전 | 35.0 [35.0~36.2] | 465 [465~466] | 62 [60~63] | 38.7 [37.1~38.7] | 302 [290~304] |
| 13편/분 | 후 | 14.0 [14.0~14.0] | 448 [447~449] | 15 [14~16] | 10.0 [9.9~10.1] | 174 [166~182] |
| 14편/분 | 전 | 36.9 [36.0~37.0] | 467 [465~468] | 62 [62~62] | 37.7 [37.3~38.4] | 303 [300~305] |
| 14편/분 | 후 | 14.0 [14.0~14.0] | 448 [448~448] | 15 [15~15] | 9.9 [9.6~10.0] | 175 [174~176] |
| 15편/분 | 전 | 36.8 [20.0~39.0] | 467 [463~468] | 62 [60~64] | 37.1 [20.2~37.6] | 303 [289~309] |
| 15편/분 | 후 | 8.0 [8.0~15.0] | 447 [447~449] | 15 [15~17] | 6.0 [5.7~10.0] | 177 [177~189] |
| 18편/분 | 전 | 20.0 [20.0~21.0] | 458 [457~459] | 60 [60~61] | 20.7 [20.4~21.0] | 286 [285~291] |
| 18편/분 | 후 | 8.0 [8.0~8.0] | 444 [443~445] | 15 [15~17] | 5.9 [5.8~6.0] | 173 [171~184] |
| 24편/분 | 전 | 21.0 [21.0~21.0] | 458 [457~458] | 60 [59~61] | 20.4 [20.4~20.6] | 289 [281~291] |
| 24편/분 | 후 | 8.0 [8.0~8.0] | 443 [443~444] | 15 [13~15] | 5.9 [5.9~5.9] | 173 [158~173] |

| 부하 | 버전 | DB 크기 변화(MiB) | 큐 크기 변화(KiB) | 보관함 크기 변화(KiB) |
| --- | ---: | ---: | ---: | ---: |
| 6편/분 | 전 | 0.20 [0.18~0.22] | 8 [-24~16] | 24 [16~32] |
| 6편/분 | 후 | 0.17 [0.05~0.20] | -8 [-24~0] | 32 [32~32] |
| 12편/분 | 전 | 0.61 [0.48~0.71] | 0 [0~8] | 232 [96~232] |
| 12편/분 | 후 | 0.56 [0.50~0.59] | 16 [8~16] | 160 [136~240] |
| 13편/분 | 전 | 1.48 [1.41~1.70] | -8 [-16~-8] | 456 [408~568] |
| 13편/분 | 후 | 1.29 [1.25~1.32] | 0 [0~32] | 360 [352~376] |
| 14편/분 | 전 | 1.80 [1.59~1.81] | 0 [-16~0] | 480 [432~528] |
| 14편/분 | 후 | 1.39 [1.30~1.46] | 0 [0~16] | 384 [360~416] |
| 15편/분 | 전 | 1.80 [1.77~1.96] | 16 [-24~16] | 528 [528~592] |
| 15편/분 | 후 | 1.49 [1.40~1.57] | 0 [-16~0] | 416 [408~424] |
| 18편/분 | 전 | 0.95 [0.70~0.98] | 0 [0~0] | 344 [144~352] |
| 18편/분 | 후 | 0.72 [0.70~0.83] | 16 [16~32] | 232 [184~248] |
| 24편/분 | 전 | 0.95 [0.84~1.04] | 16 [16~16] | 272 [200~368] |
| 24편/분 | 후 | 0.76 [0.75~0.79] | 0 [-16~24] | 240 [184~256] |

</details>

원본 폴더의 `rate숫자-{before,after}-{1,2,3}/`에서 `summary.json`은 단계별 시간과 오류, `timeline.csv`는 워커별 CPU·RSS·스왑·실행 대기와 단계별 점유·대기·완료, `k6.json`은 발생기 검증 결과다. `rate숫자-tests.json`은 단계별 분포 검정, `ranges.csv`는 각 실행의 요약값과 범위다. 각 지표의 단계별 분모는 해당 구간의 초 수다.
<!-- /input-rates -->

<!-- paired-hold -->
### 분당 14편으로 20분간 유지한 결과

전후 각각 3회, 매회 280편씩 **1,680편 모두 완료**했다. 대기 작업은 많아야 3건이었다. 6회를 1분씩 나눈 120개 구간 모두 대기가 0인 초가 있었다. 미완료 수와 대기 수의 기울기는 작게 양수였지만 첫 5분 이후 대기가 계속 늘지는 않았다. 분당 14편이 이번 조건에서 확인한 최고 지속 유입 속도다. 분당 14~15편 사이의 정확한 경계와 수일간의 동작은 확인하지 않았다.

6분 시험보다 긴 구간에서 보관함 크기와 자동 정리 비용을 비교하려고 5분씩 네 구간을 관찰했다. 한 구간에 70편을 전송한다. 전후의 유입, 지연 표본, 워커와 동시 실행 상한은 동일했다. 변경 전 1회차에서 시작 약 3분 후부터 자동 정리 로그를 상세히 기록했다. 다른 5회에서는 처음부터 기록했다. 자동 정리 로그 비교에서는 모두 첫 5분을 제외했다. 정리 정책은 바꾸지 않았다.

| 3회 중앙값 [최소~최대] | 전 | 후 |
| --- | ---: | ---: |
| 정상 완료(편/초) | 0.23248 [0.23162~0.23333] | 0.23248 [0.23162~0.23333] |
| 대기 증가(건/분) | 0.0027 [0.0017~0.0056] | 0.0027 [0.0007~0.0040] |
| 미완료 증가(편/분) | 0.0032 [0.0028~0.0046] | 0.0039 [0.0014~0.0043] |
| 처음과 끝의 대기 차이(건) | 0.23 [-0.03~0.27] | 0.17 [0.10~0.30] |
| p50(초) | 22.63 [22.55~22.75] | 22.25 [22.10~22.29] |
| p95(초) | 33.32 [33.17~33.37] | 32.48 [32.48~32.55] |
| p99(초) | 36.60 [36.57~37.03] | 35.93 [35.88~36.04] |
| STT 상한 도달(%) | 88.5 [87.7~88.7] | 88.0 [87.9~88.7] |
| 최대 대기(건) | 2 [2~3] | 2 [2~3] |
| 대기 중 여유(초) | 136 [131~140] | 45 [41~60] |
| 비율(%) | 11.6 [11.2~12.0] | 3.8 [3.5~5.1] |
| 중단 후 완료(편) | 6 [5~6] | 6 [5~6] |
| 회복(초) | 19.98 [19.71~23.01] | 19.28 [18.76~22.78] |
| 배출(편/초) | 0.261 [0.250~0.304] | 0.263 [0.259~0.320] |
| DB 크기 변화(MiB) | 5.85 [5.72~5.87] | 4.45 [4.30~4.47] |
| 큐 크기 변화(KiB) | -16 [-16~32] | 0 [-24~32] |
| 보관함 크기 변화(KiB) | 1,688 [1,656~1,696] | 1,048 [1,008~1,056] |
| 시험 종료 후 정리(초) | 0.1225 [0.1021~0.1711] | 0.0967 [0.0838~0.1053] |

유입 중 정상 완료 수와 회복 시간은 **차이를 확인할 수 없음**으로 판정했다. 20분 시험의 완료 지연은 p50이 0.38초, p95가 0.84초, p99가 0.67초 짧았다. 세 지표는 실행별 범위가 겹치지 않았고 실측 지연 재생 A/A의 변동보다 차이가 컸다. 840편씩의 지연 검정은 U=385,180, p=0.00113, 중앙값 비율 0.981이었다. 짧은 부하나 실제 API 결과에 이 비율을 적용할 수는 없다.

Vision 작업이 남았는데 자리가 빈 시간은 83 [79~94]초에서 9 [6~17]초로 줄었다. STT 모의 응답 예정 시각부터 Vision 호출 시작까지의 평균 간격은 실행별로 806 [772~806]ms와 457 [453~475]ms였다. Vision에서 임베딩까지도 119 [116~141]ms와 85 [75~91]ms였다. 각 단계에서 280편이 한 번씩 호출됐고, 전후 지연 표본이 쌍별로 일치했다. 이 때문에 앞 단계의 호출 시각과 설정한 지연을 더한 값의 평균을 다음 호출 시각의 평균에서 빼면 영상당 평균 간격을 구할 수 있다. 이 시간에는 조립·저장·다음 단계 대기가 모두 들어간다. 변경 전 조립 후 재배정까지 기다리는 구간이 있었던 256편 시험과도 일치한다.

#### 저장 공간과 DB 정리 비용

처리 중인 큐 크기는 두 버전 모두 처음과 끝의 차이가 32KiB 이내였다. 반면 보관함과 DB의 크기는 처리한 영상 수에 따라 커졌다. DB 증가량에는 보관함이 포함된다. 위 표의 자원 변화는 첫 30초를 뺀 1,170초, 아래 그래프와 5분별 표는 초기 변화까지 포함한 1,200초를 기준으로 삼았다.

![분당 14편 유입 시 대기 작업과 데이터베이스 및 보관함 크기 변화](images/paired-hold14.png)

원본은 `artifacts/load-tests/2026-12-pipeline-scale-out/comparison/hold14-{before,after}-{1,2,3}/timeline.csv`다. 같은 상위 폴더의 `hold14-{1,2,3}.png`에서 워커별 자원과 단계별 점유까지 초 단위로 비교할 수 있다.

자동 정리가 5분간 검사한 페이지 수는 전 112→145→154, 후 107→116→150으로 늘었다. 실행 횟수는 양쪽 모두 줄었다. 구간별 소요 시간 합은 0.00~0.50초였고 증가 추세는 확인되지 않았다. PostgreSQL이 개별 작업 시간을 0.01초 단위로 기록하므로 0.00초인 항목에도 실제 작업이 포함된다. 검사한 페이지가 모두 디스크에서 읽힌 것은 아니다.

| 분 | 버전 | 평균 대기(건) | DB 변화(MiB) | 보관함 변화(KiB) | 자동 정리(회) | 읽은 페이지 | 소요 시간 합(초) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 0~5 | 전 | 0.51 [0.48~0.54] | 1.42 [1.40~1.47] | 408 [408~456] | 해당 없음 | 해당 없음 | 해당 없음 |
| 0~5 | 후 | 0.43 [0.39~0.45] | 1.16 [1.11~1.19] | 272 [272~320] | 해당 없음 | 해당 없음 | 해당 없음 |
| 5~10 | 전 | 0.61 [0.58~0.61] | 1.54 [1.34~1.57] | 472 [416~504] | 26 [25~26] | 112 [107~119] | 0.00 [0.00~0.00] |
| 5~10 | 후 | 0.51 [0.49~0.54] | 0.99 [0.96~1.08] | 264 [216~296] | 30 [30~31] | 107 [101~108] | 0.00 [0.00~0.50] |
| 10~15 | 전 | 0.64 [0.62~0.65] | 1.41 [1.35~1.48] | 384 [360~432] | 24 [24~25] | 145 [131~158] | 0.00 [0.00~0.05] |
| 10~15 | 후 | 0.50 [0.50~0.52] | 1.13 [1.12~1.20] | 232 [224~280] | 28 [25~29] | 116 [100~120] | 0.00 [0.00~0.09] |
| 15~20 | 전 | 0.61 [0.55~0.61] | 1.55 [1.42~1.62] | 440 [352~440] | 22 [21~22] | 154 [150~160] | 0.00 [0.00~0.00] |
| 15~20 | 후 | 0.50 [0.50~0.52] | 1.12 [1.05~1.16] | 248 [240~256] | 27 [26~27] | 150 [138~162] | 0.01 [0.00~0.05] |

별도로, 시험 종료 후 실험 데이터와 메시지를 지우고 대조하는 시간도 쟀다. 같은 분당 14편에서 6분(84편)과 20분(280편)을 비교하면 변경 전 0.0569 [0.0546~0.0651]초에서 0.1225 [0.1021~0.1711]초, 변경 후 0.0571 [0.0541~0.0754]초에서 0.0967 [0.0838~0.1053]초로 늘었다. 처리량이 많아진 두 시험 간 차이로, 운영 중 자동 정리 시간과 구분한다. 20분 시험의 전후 정리 시간 범위는 겹쳐 **차이를 확인할 수 없음**으로 판단했다.

<details>
<summary>장시간 시험의 단계별 처리, 자원과 지연 검정</summary>

모든 실행에서 503과 부하 발생기 누락, 처리 실패·재시도·유실·중복 반영·정체·데드락은 0건이었다. STT는 전체 자리의 약 97%를 사용했다. 최초 1편의 워밍업과 유입 시작 30초를 구분했다.

| 3회 중앙값 [최소~최대] | 전 | 후 |
| --- | ---: | ---: |
| 시작 지연 p99(ms) | 8.45 [7.54~9.01] | 5.73 [4.79~6.21] |
| k6 CPU 최대(%) | 3.0 [3.0~4.0] | 3.0 [3.0~3.0] |
| k6 최대 RSS(MiB) | 47.6 [47.3~49.0] | 47.5 [47.4~48.2] |
| 초당 전송 | 0.233 [0.233~0.233] | 0.233 [0.233~0.233] |
| 워밍업(초) | 20.22 [20.14~20.23] | 19.83 [19.66~19.85] |
| 워커 CPU 합계 p50(%) | 33.0 [33.0~36.0] | 14.0 [13.0~16.0] |
| 워커 RSS 합계 최대(MiB) | 479 [477~479] | 455 [453~457] |
| 최대 DB 연결 | 64 [63~65] | 16 [15~17] |
| DB CPU p50(%) | 38.6 [37.1~40.8] | 9.8 [9.3~10.8] |
| DB 메모리 최대(MiB) | 324 [324~331] | 182 [182~196] |
| 호스트 I/O 대기 p95(%) | 0.10 [0.10~0.40] | 0.10 [0.10~0.30] |
| 잠금 대기 관측(초) | 10 [5~17] | 1 [0~1] |

| 단계 | 버전 | 시작/초 | 성공/초 | p50(초) | p95(초) | p99(초) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 전처리 | 전 | 0.233 [0.233~0.233] | 0.233 [0.233~0.233] | 0.035 [0.034~0.041] | 0.063 [0.055~0.081] | 0.088 [0.080~0.104] |
| 전처리 | 후 | 0.233 [0.233~0.233] | 0.233 [0.233~0.233] | 0.017 [0.016~0.018] | 0.030 [0.028~0.030] | 0.038 [0.036~0.039] |
| 정규화 | 전 | 0.233 [0.233~0.233] | 0.233 [0.233~0.233] | 0.082 [0.082~0.107] | 0.132 [0.127~0.188] | 0.184 [0.174~0.281] |
| 정규화 | 후 | 0.233 [0.233~0.233] | 0.233 [0.233~0.233] | 0.046 [0.042~0.047] | 0.074 [0.062~0.078] | 0.096 [0.073~0.123] |
| STT | 전 | 0.233 [0.232~0.233] | 0.233 [0.232~0.233] | 16.569 [16.449~16.572] | 20.162 [20.144~20.175] | 25.316 [25.308~25.323] |
| STT | 후 | 0.233 [0.232~0.233] | 0.233 [0.232~0.233] | 16.531 [16.374~16.532] | 20.094 [20.093~20.097] | 25.261 [25.260~25.263] |
| 조립 | 후 | 0.233 [0.232~0.233] | 0.233 [0.232~0.233] | 0.030 [0.029~0.035] | 0.054 [0.053~0.065] | 0.077 [0.075~0.108] |
| Vision | 전 | 0.232 [0.232~0.233] | 0.232 [0.232~0.233] | 2.104 [2.096~2.256] | 12.370 [12.364~12.377] | 15.754 [15.752~15.761] |
| Vision | 후 | 0.233 [0.232~0.233] | 0.233 [0.232~0.233] | 2.058 [2.052~2.234] | 12.341 [12.336~12.343] | 15.725 [15.723~15.726] |
| 임베딩 | 전 | 0.232 [0.232~0.233] | 0.232 [0.232~0.233] | 0.273 [0.273~0.284] | 0.395 [0.391~0.398] | 0.463 [0.463~0.482] |
| 임베딩 | 후 | 0.233 [0.232~0.233] | 0.232 [0.232~0.233] | 0.260 [0.256~0.261] | 0.376 [0.374~0.382] | 0.437 [0.432~0.440] |

| 단계 | 버전 | 평균 점유율(%) | 상한 도달(%) | 최대 대기(건) | 대기 중 여유(초) | 비율(%) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 전처리 | 전 | 0.4 [0.1~0.6] | 0.0 [0.0~0.0] | 1 [1~1] | 20 [7~31] | 1.71 [0.60~2.65] |
| 전처리 | 후 | 0.0 [0.0~0.1] | 0.0 [0.0~0.0] | 0 [0~1] | 0 [0~34] | 0.00 [0.00~2.91] |
| 정규화 | 전 | 1.1 [0.9~1.5] | 0.0 [0.0~0.0] | 1 [1~1] | 15 [6~17] | 1.28 [0.51~1.45] |
| 정규화 | 후 | 0.8 [0.5~0.9] | 0.0 [0.0~0.0] | 1 [0~1] | 12 [0~13] | 1.03 [0.00~1.11] |
| STT | 전 | 97.1 [96.9~97.2] | 88.5 [87.7~88.7] | 2 [2~2] | 9 [7~16] | 0.77 [0.60~1.37] |
| STT | 후 | 97.0 [97.0~97.2] | 88.0 [87.9~88.7] | 2 [2~2] | 9 [6~10] | 0.77 [0.51~0.85] |
| 조립 | 후 | 0.3 [0.2~0.3] | 0.0 [0.0~0.0] | 1 [1~1] | 8 [6~12] | 0.68 [0.51~1.03] |
| Vision | 전 | 44.4 [44.2~45.3] | 24.6 [23.6~25.3] | 2 [2~2] | 83 [79~94] | 7.09 [6.75~8.03] |
| Vision | 후 | 43.9 [43.7~45.1] | 24.4 [23.7~25.0] | 2 [2~2] | 9 [6~17] | 0.77 [0.51~1.45] |
| 임베딩 | 전 | 6.6 [5.1~6.6] | 6.6 [5.1~6.6] | 1 [1~1] | 12 [9~13] | 1.03 [0.77~1.11] |
| 임베딩 | 후 | 6.3 [6.2~6.5] | 6.3 [6.2~6.5] | 1 [1~2] | 5 [4~8] | 0.43 [0.34~0.68] |

| 워커 | 버전 | CPU p50(%) | CPU p95(%) | 최대 RSS(MiB) | 최대 메모리(%) | 실행 대기(ms) | 최대 스왑(MiB) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 전 | 8.0 [7.9~8.9] | 15.0 [14.3~17.0] | 120.0 [119.5~120.7] | 1.54 [1.53~1.55] | 737.4 [518.7~771.5] | 0.0 [0.0~0.0] |
| 2 | 전 | 7.9 [7.9~8.0] | 15.0 [14.0~15.9] | 118.6 [117.9~118.7] | 1.52 [1.51~1.52] | 726.9 [503.9~794.1] | 0.0 [0.0~0.0] |
| 3 | 전 | 7.8 [7.8~8.0] | 14.9 [14.6~16.2] | 118.9 [118.4~119.5] | 1.52 [1.52~1.53] | 750.7 [473.8~779.1] | 0.0 [0.0~0.0] |
| 4 | 전 | 8.0 [8.0~8.0] | 16.0 [15.4~16.4] | 120.9 [120.3~121.1] | 1.55 [1.54~1.55] | 742.4 [521.0~788.0] | 0.0 [0.0~0.0] |
| 1 | 후 | 3.0 [3.0~3.9] | 7.1 [7.0~8.0] | 114.3 [113.9~115.1] | 1.46 [1.46~1.47] | 43.2 [36.3~44.2] | 0.0 [0.0~0.0] |
| 2 | 후 | 3.0 [3.0~4.0] | 8.0 [7.0~9.0] | 113.7 [113.7~114.2] | 1.46 [1.46~1.46] | 40.2 [36.7~53.1] | 0.0 [0.0~0.0] |
| 3 | 후 | 3.0 [3.0~4.0] | 7.1 [6.0~9.0] | 114.0 [112.3~114.2] | 1.46 [1.44~1.46] | 34.9 [33.0~44.7] | 0.0 [0.0~0.0] |
| 4 | 후 | 3.0 [3.0~4.0] | 8.0 [7.1~8.0] | 113.0 [112.8~113.3] | 1.45 [1.45~1.45] | 42.1 [41.5~48.8] | 0.0 [0.0~0.0] |

| 부하 | 단계 | 표본 전 / 후 | U | p | 중앙값 후/전 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 14편/분 · 유지 | 전체 | 840 / 840 | 385,180.0 | 0.001 | 0.981 |
| 14편/분 · 유지 | HTTP | 840 / 840 | 701,175.0 | <0.001 | 0.462 |
| 14편/분 · 유지 | 전처리 | 840 / 840 | 685,648.0 | <0.001 | 0.467 |
| 14편/분 · 유지 | 정규화 | 840 / 840 | 674,531.0 | <0.001 | 0.500 |
| 14편/분 · 유지 | STT | 840 / 840 | 371,199.0 | 0.064 | 0.996 |
| 14편/분 · 유지 | Vision | 840 / 840 | 371,563.0 | 0.059 | 0.991 |
| 14편/분 · 유지 | 임베딩 | 840 / 840 | 425,532.0 | <0.001 | 0.932 |

</details>

상세 자료는 `comparison/hold14-{before,after}-{1,2,3}/`의 `events.jsonl`, `summary.json`, `timeline.csv` 및 `comparison/`의 `hold14-checked.csv`, `hold14-clock.log`, `hold14-tests.json`, `intervals.csv`, `hold-windows.csv`, `autovacuum.log`, `vacuum-records.csv`, `hold-autovacuum.log`에 있다.
<!-- /paired-hold -->

<!-- cpu-profile -->
### 워커와 DB의 부담이 줄어든 이유

256편을 처리할 때 **DB 연결 최대는 71개에서 19개로, 워커 4개의 CPU 합계 p50은 35.1%에서 16.3%로 줄었다**. 두 버전 모두 STT 호출 4개가 대부분의 시간 동안 진행 중이었다. 실측 지연 24개의 평균 16.622초로 계산한 STT 처리량은 공백 없이 호출해도 분당 약 14.44편이다. 실제 과부하 구간의 분당 약 14.4편과 가깝다. DB와 워커의 자원 여유가 늘어도 이 조건에서 영상 완료 처리량이 높아지기는 어렵다.

- 변경 전에는 워커마다 7개 큐에 대해 동시 처리 수만큼 총 12개의 소비 루프를 실행했다. PGMQ 풀은 워커당 최대 14개 연결을 허용했다. 각 루프가 읽을 때마다 연결을 빌렸다가 반환했다. DB 행을 조회하고 메시지를 배정하는 주기적 복구 검사도 있었다.
- 변경 후에는 조립을 포함한 8개 큐마다 하나의 루프가 메시지를 읽고, 동시 처리는 세마포어로 제한한다. 워커마다 PGMQ용 `WorkerSession` 한 개를 유지한다. 네 워커가 전용 연결 네 개를 썼고 ORM과 API, 관측용 연결은 별도다. 메시지와 슬롯을 가져올 때는 `FOR UPDATE SKIP LOCKED`를 사용한다.

근거 코드는 두 버전의 워커 `src/bootstrap.py`, `src/infra/queue/pgmq_client.py`, 변경 전 `src/services/pipeline_recovery.py`, 변경 후 `src/infra/queue/consumer.py`와 `src/infra/queue/worker_session.py`다.

#### 256편을 처리하는 동안의 DB 쿼리

| 3회 중앙값 [최소~최대] | 전 | 후 |
| --- | ---: | ---: |
| 큐 읽기 횟수/초 | 413.3 [412.0~414.8] | 308.2 [306.9~309.2] |
| 큐 읽기 누적 시간(ms/초) | 214.40 [197.93~221.06] | 8.15 [7.72~9.17] |
| 큐 읽기 한 번당 시간(ms) | 0.519 [0.477~0.537] | 0.026 [0.025~0.030] |
| 큐 읽기 누적 실행 시간(초) | 232.49 [214.34~240.82] | 8.82 [8.35~9.97] |
| 배정용 advisory lock 호출 수 | 22,429 [22,264~22,699] | 0 [0~0] |
| 배정 잠금 쿼리 누적 시간(초) | 24.01 [12.19~25.08] | 0.00 [0.00~0.00] |
| 배정 잠금 대기 포함 시간(ms/초) | 22.14 [11.26~23.02] | 0.00 [0.00~0.00] |
| 한 번이라도 잠금 대기한 표본(초) | 14 [12~26] | 0 [0~0] |
| DB 연결 최대 | 71 [71~72] | 19 [19~21] |
| 워커 CPU 합계 p50(%) | 35.1 [30.0~40.6] | 16.3 [15.7~18.6] |
| DB CPU p50(%) | 43.9 [40.0~46.1] | 11.6 [11.0~13.1] |

`pg_stat_statements`에서 변경 전의 `pgmq.read`와 변경 후의 큐별 `WITH following AS MATERIALIZED` 문장을 각각 합쳤다. 변경 후의 읽기에는 슬롯 예약도 들어간다. 초당 누적 시간은 쿼리 실행 시간을 모두 더해 실험 경과 시간으로 나눈 값이다. 동시 실행과 대기를 포함하므로 CPU 사용 시간이나 영상당 지연으로 환산할 수 없다. 배정 잠금은 `pipeline_dispatch` 키를 쓰는 쿼리만 센다. 변경 후에도 워커 초기화와 소유권 확인에는 별도의 잠금이 쓰인다.

변경 전 `pg_stat_activity`에서 1초마다 관찰한 `Lock:advisory` 대기 세션 수를 더하면 실행별 19·17·33건이었다. 변경 후에는 세 번 모두 0건이었다. 한 시점에 여러 세션이 대기할 수 있어 표의 대기 시간과 다르다. 이 간격보다 짧은 대기는 누락될 수 있다. `IO:WALSync`는 전 16 [15~25]건, 후 15 [13~23]건으로 차이를 확인할 수 없었다. 원본은 `comparison/burst256-{before,after}-{1,2,3}/`의 `work.json`, `samples.jsonl`, `timeline.csv`, `summary.json`이다.

#### 워커의 Python 호출 경로

처리량을 집계한 실험과 분리해 모의 16편씩 전후 3회, 총 96편을 완료했다. `py-spy record --subprocesses --rate 30 --format raw`로 부모와 자식 프로세스를 관찰했다. 표에는 워커 4개만 포함했다. 모듈 로딩과 프레임이 없는 표본을 제외한 뒤 같은 호출 스택에 해당 경로가 한 번이라도 있으면 표본 1개로 셌다. 한 표본에 여러 경로가 들어가므로 행을 더할 수 없다.

| 3회 중앙값 [최소~최대] | 전 | 후 |
| --- | ---: | ---: |
| 워커 표본 수 | 1194 [1165~1251] | 706 [682~820] |
| 모듈 로딩과 프레임 없는 표본 제외 | 902 [896~1032] | 458 [447~578] |
| SQLAlchemy | 354 [349~418] | 78 [75~82] |
| 주기적 복구 검사 | 158 [141~168] | 0 [0~0] |
| 배정 트랜잭션 | 77 [73~94] | 0 [0~0] |
| asyncpg 연결 풀 | 116 [113~121] | 0 [0~0] |
| 소켓 송수신 등 selector_events | 184 [169~194] | 75 [65~97] |
| 메시지 읽기 consume | 120 [113~130] | 144 [107~190] |
| 워커 전용 연결 획득 | 0 [0~0] | 16 [11~18] |

변경 전의 복구 검사와 연결 풀 처리 경로가 변경 후에는 관측되지 않았다. 반면 메시지 읽기 함수가 포함된 표본 수 자체는 범위가 겹쳐 차이를 확인할 수 없었다. 전체 표본은 프로세스 시작과 워밍업을 포함하므로 경로를 확인할 때만 사용했다. 정상 처리 중 CPU 수치는 별도 본 시험의 1초 단위 `psutil` 기록이다.

전체 프로세스에서 성공한 표본은 7,313개였다. 변경 전 3회차에 표본 수집 오류가 1건 있었고 원인은 로그에서 확인할 수 없었다. 성공한 1,480개는 해당 회차의 원본 스택 합계와 일치했다. 원본은 `comparison/profile-{before,after}-{1,2,3}.raw`, 같은 이름의 `.log`와 디렉터리 내 `busy/observed.json`이다. `profile-results.csv`에는 6회 전체의 경로별 표본 수가 있다.

<details>
<summary>낮은 CPU 사용률과 DB 대기가 겹친 시간</summary>

#### CPU가 낮을 때의 DB 잠금 대기

DB에서 작업이 밀렸다는 직접적인 신호로 잠금 대기 세션이 하나 이상 있었던 초를 셌다. 이 중 DB CPU가 한 코어의 절반 미만인 초와 전체 관측 시간에서 차지한 비율을 계산하고, 기준을 25%와 10%로 바꿔 보았다. 영상 큐에 STT 대기가 남은 시간을 DB 작업 대기로 간주하면 외부 응답을 기다린 시간까지 섞인다. 아래 결과는 기준에 민감하므로 DB가 과소 사용됐다고 단정할 수 없다. 정규화에 실제 FFmpeg를 사용하지 않아 그 단계의 CPU 비효율은 판정할 수 없다.

| 부하 | 버전 | 잠금 대기 관측(초) | CPU 50% 미만(초) | 비율(%) | 25% 미만(초) | 10% 미만(초) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 256편 | 전 | 14 [12~26] | 9 [7~17] | 0.83 [0.65~1.56] | 0 [0~0] | 0 [0~0] |
| 256편 | 후 | 0 [0~0] | 0 [0~0] | 0.00 [0.00~0.00] | 0 [0~0] | 0 [0~0] |
| 14편/분 | 전 | 5 [3~5] | 5 [3~5] | 1.52 [0.91~1.52] | 0 [0~0] | 0 [0~0] |
| 14편/분 | 후 | 0 [0~0] | 0 [0~0] | 0.00 [0.00~0.00] | 0 [0~0] | 0 [0~0] |
| 24편/분 | 전 | 0 [0~1] | 0 [0~1] | 0.00 [0.00~0.67] | 0 [0~1] | 0 [0~0] |
| 24편/분 | 후 | 0 [0~0] | 0 [0~0] | 0.00 [0.00~0.00] | 0 [0~0] | 0 [0~0] |
| 14편/분 · 유지 | 전 | 10 [5~17] | 10 [5~13] | 0.85 [0.43~1.11] | 0 [0~0] | 0 [0~0] |
| 14편/분 · 유지 | 후 | 1 [0~1] | 1 [0~1] | 0.09 [0.00~0.09] | 1 [0~1] | 0 [0~0] |

각 회차의 길이와 기준별 초 수·비율은 `comparison/db-wait.csv`에 있다.

</details>
<!-- /cpu-profile -->
