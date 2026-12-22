# #125 기준 답안 시범 실행

남은 문항의 확대 조건과 향후 패키지 구조는 [RAG 응답 평가 도구 분리 설계](../../../design/rag-eval/2026-12-21-rag-evaluation-tool.md)에 정리했다.

시범 요청을 설정별로 재실행한 [CLI 입력 토큰 비교 결과와 재현 방법](cli-input.md)을 별도로 기록했다.

[묶음 처리와 자막 범위 비교](independent.md)에서는 CLI 기본 설정을 유지하고 각 방법을 따로 시험했다.
[25문항 결합 실험](combined.md)에서는 영상별 생성과 최대 5쌍씩의 중요도·포함 판정을 함께 적용했다.

저장소 루트에서 실행한다. Python 3.12와 pg_restore, 기존 search-service 가상환경이 필요하다. 원본 덤프를 DB에 복원하지 않는다. 새 실행 ID를 쓰고 이전 폴더를 덮어쓰지 않는다.

```bash
P=docs/experiments/2026-12-local-rebuild/reference-pilot
ID=$(date +%Y%m%d-%H%M%S)
R=artifacts/eval-candidates/2026-12/reference-pilot/$ID
T=$(mktemp -d)
git clone https://github.com/castorini/nuggetizer "$T/nug"
git -C "$T/nug" archive d00dc3eb791f4f8f49547ce3ca4f60a63b08cfd7 | tar -x -C "$T"
uv venv "$T/env" --python 3.12
PY="$T/env/bin/python"
uv pip install --python "$PY" "$T" tiktoken==0.14.0
export PYTHONPATH="$T/src:services/search-service:services/search-service/.venv/lib/python3.12/site-packages"
python3 "$P/prepare.py" "$ID"
python3 "$P/review.py" "$R" blind
codex login status
codex debug models | python3 -c 'import json,sys;print([x["slug"] for x in json.load(sys.stdin)["models"] if "astra" in x["slug"]])'
agy models
agy usage
agy --print=/credits
```

Codex의 /status 또는 app-server의 account/rateLimits/read로 한도와 잔액을 확인한다. 구독 인증과 모델·effort를 확인하고 추가 결제나 대체 모델이 필요하면 중단한다. 아래 generate.py만 실제 모델을 호출한다. 시험 결과와 한도를 확인한 뒤 다음 묶음을 실행한다.

```bash
"$PY" "$P/generate.py" "$R" smoke
"$PY" "$P/generate.py" "$R" q004 q157 q022
"$PY" "$P/generate.py" "$R" q014 q024 q031 q044 q048 q053
"$PY" "$P/generate.py" "$R" q055 q060 q061 q073 q088 q090 q103 q110 q111 q119 q121 q135 q153 q163 q175 q186
"$PY" "$P/audit.py" "$R"
```

- 설치한 0.0.6 휠에서 prompts 모듈을 찾지 못해 같은 커밋의 src를 먼저 읽는다. 공식 create와 assign을 동기 호출한다. 영상 한 편이 Document 하나다. 복수 영상에서는 공동 추출 목록을 각 답안과 따로 비교한다. 다른 영상에만 있는 설명이 빠졌다고 감점하지 않는다.
- 공식 템플릿의 system 문장은 Codex developer_instructions에 도구 금지 문장과 함께 넣는다. user 본문은 표준 입력으로 보낸다. CLI 기본 지침도 적용되며 temperature는 전달하지 못한다. Gemini는 Biblio build_user_prompt와 전용 지침을 받는다. 생성기마다 임시 작업 디렉터리를 새로 만든다.
- 기본 창은 각 10개, 추출 상한은 30개다. 공식 구현은 파싱을 최대 500회 시도하고 기존 목록, okay 또는 실패 레이블로 대체할 수 있다. 어댑터는 오류 후 후속 호출을 차단하고 단계당 최대 세 번의 실제 호출만 허용한다. 원시 목록과 최종 목록을 대조한다. 타임아웃은 240초다. 일부 실패 시 이미 제출한 다른 문항은 계속 실행될 수 있다. 중단된 문항은 같은 ID와 qid로 다시 실행한다. 기존 명령·입력이 일치할 때만 성공 출력을 재사용한다. 실패한 호출 기록은 문항별 failed/로 이동한다. 완료한 문항은 재실행하지 않는다. 별도 실험은 새 ID로 시작한다.
- 6만 토큰은 로컬 입력 검사 기준이다. 모델 한도가 아니다. 자막 본문 전체가 양쪽 프롬프트에 있는지 검사한다. CLI 내부 절단, 자동 압축과 모델 종료 사유는 성공 상태만으로 판별할 수 없다. 의미상 누락은 원문 검수에서 확인한다.

## 독립 검토

Orca orchestration의 parallel-start 절차로 각 worker 폴더의 spec.txt를 전달한다. current 워크트리에서 codex gpt-6.3-astra medium과 antigravity gemini-4-neon high를 각각 새로 시작한다. 최초 결과 27쌍씩을 저장하고 모두 완료된 뒤 아래 첫 명령으로 검증하고 공개한다. 두 Dispatch에 각각 second.txt를 send로 보낸다. 두 작업이 끝나면 두 번째 명령으로 최초 해시와 2차 결과를 검사한다.

```bash
python3 "$P/review.py" "$R" release
python3 "$P/review.py" "$R" check
```

검수자는 영상별 원문에서 필수 사실과 답안의 주장을 양방향으로 확인한 뒤 채택 여부를 기록한다. 생성 결과를 평가셋으로 자동 복사하지 않는다.

## 검수본 재현

이번 실행의 판단은 decisions.psv에 저장했다. 행 순서는 원래 질문과 answers 순서다. claims에서 §는 사실 구분자, 앞의 숫자들은 자막 번호, ?는 선택 사실을 뜻한다. issues의 분류는 [보고서](report.md)를 따른다. 새 실행에는 해당 실행의 초안과 워커 결과를 다시 검수해 별도 판단 파일을 작성한다. 이번 파일을 다른 실행에 그대로 적용하지 않는다.

2차 공개 직후 sha256sum "$R/inputs/automatic.json" > "$R/automatic.sha256"으로 공개 자료의 해시를 남긴다. check까지 마쳤다면 저장된 결과로 다음을 실행한다. 새 출력 경로를 사용한다.

```bash
R=artifacts/eval-candidates/2026-12/reference-pilot/20261221-125
OUT=$(mktemp -d)
python3 "$P/publish.py" "$R" "$OUT" "$P/decisions.psv"
cmp "$OUT/reference_answers.json" "$P/../eval-set/reference_answers.json"
cmp "$OUT/reference_review.json" "$P/../eval-set/reference_review.json"
```

keep은 최초 초안 문구를 유지한다. revise는 검수한 사실을 연결한다. hold의 후보는 검토 파일에만 저장한다. 같은 뜻의 영상별 대안은 첫 번째 영상의 문장을 대표로 내보내고 나머지도 검토 파일에 남긴다. 자동 채점 시 선택 사실이나 다른 영상의 표현을 강제하지 않도록 주의한다.

[166문항 확대 실행](expand.md)과 [코디네이터 최종 대조 결과](expand-report.md)에 통합 답안과 재현 방법을 정리했다.
