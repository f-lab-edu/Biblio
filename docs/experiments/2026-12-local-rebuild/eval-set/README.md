# 검색 평가셋 eval-v1

- 대상: eval-v1 프로젝트의 READY 영상 26편 (`2026-12-09-검색-테스트-데이터-재구축-계획.md` 13장)
- 질문: 203개. content 94, proper 37, paraphrase 32, confusable 16, cross_lang 12, no_answer 12
- 검수: 에이전트 작성 → agy 교차 검수 → 지적 항목 재검토 → 특이사항 사용자 결정

## questions.json 형식

| 필드 | 뜻 |
|---|---|
| `qid` | 질문 번호. 검수에서 뺀 q188은 비어 있고, q204는 새로 추가한 no_answer 질문이다 |
| `type` | 질문 유형 |
| `query` | 검색어 |
| `answers` | 정답 구간 목록. `v`(YouTube ID), `video_id`(DB UUID), `start_ms`, `end_ms`. no_answer는 빈 목록 |
| `query_before` | 검수에서 다시 쓴 질문의 원래 문장 |
| `stt_error` | 정답 구간 STT에 핵심 용어 오인식이 있는 질문 |
| `evidence` | 질문을 만들 때 근거로 삼은 STT 문장 |

- 정답이 여러 영상에 있는 질문(7개)은 `answers`에 구간이 여러 개 있다. 그중 하나만 찾아도 정답이다.
- paraphrase 질문은 정답 구간 STT와 겹치는 단어 비율이 40% 이하가 되도록 다시 썼다. 남은 겹침은 주제를 가리키는 단어다.

## 답변 평가에 사용할 때

`answers`는 정답 영상과 시간 구간을 가리킨다. `evidence`는 출제 근거로 보존한다. 최종 답변의 정답 일치는 원본 자막에서 독립적으로 작성하고 검수한 기준 답안으로 평가한다. 표본 ID와 검수 절차는 [답변 품질 채점 기준](../2026-12-11-답변-품질-채점-기준.md#기준-답안-구축-시범안)을 따른다.

[기준 답안 시범 검증](../reference-pilot/report.md)은 답이 있는 25문항에 한정한다. 나머지 표본 5문항은 거절 평가 전용이다. [reference_answers.json](reference_answers.json)은 확정한 24개만 담은 배열이다. qid를 분리하면 user_input, reference, reference_contexts가 남는다. [reference_review.json](reference_review.json)의 items에는 30개 전체를 기록했다. keep은 초안 유지, revise는 수정 확정, hold는 사람 검토 대기(q111), refusal_only는 거절 전용이다. variants는 영상별 대안이며 q022는 하나만 충족해도 된다. facts의 required가 false이면 선택 설명이다. evidence의 index와 밀리초는 영상 기준이며 outside는 기존 정답 구간 밖에 있는 발언을 표시한다. 생성 중간 결과는 채점에 사용하지 않는다.

## 검색 실행

- `run_search_eval.py`: search-service 컨테이너 안에서 질문 전체를 검색해 순위 결과 JSONL을 만든다. `--with-answer`를 주면 LLM 답변까지 만들어 저장한다(필드는 `../2026-12-11-답변-품질-채점-기준.md`). 사용법은 파일 머리 주석에 있다.
- 측정 전에 임베딩 서버가 서로 다른 문장에 다른 벡터를 돌려주는지 확인하고, 아니면 중단한다.

## 채점

```bash
python3 docs/experiments/2026-12-local-rebuild/eval-set/score_search.py <검색 결과 JSONL> [--k 5]
```

- 검색 결과 한 줄 형식: `{"qid": "q001", "results": [{"video_id": "...", "start_ms": 0, "end_ms": 1000}, ...]}` (순위 순서)
- 맞힘 판정: 결과 구간이 정답 구간과 같은 영상이고 시간이 겹치면 맞힌 것으로 본다.
- `--start-tolerance-sec N`: 결과 시작 시각이 정답 시작 N초 전부터 정답 끝 사이일 때만 맞힌 것으로 본다(정답 시각으로 바로 데려다주는지 보는 엄격한 기준).
- 출력: 전체·유형별 Recall@k와 MRR, 못 맞힌 질문 목록, 결과가 없는 질문 목록
- no_answer 질문은 Recall·MRR에서 빼고 개수만 센다. no_answer를 어떻게 판정할지는 검색 경로를 정한 뒤 정한다.

## 전체 기준 답안 검수 결과

[통합 기준 답안](reference_answers_full.json)은 확정된 191문항을 담는다. qid를 분리하면 user_input, reference, reference_contexts가 남는다. [통합 검토 내역](reference_review_full.json)은 203문항 전체를 담는다. 보류 문항은 없으며 거절 전용 12문항은 기준 답안 배열에서 제외했다. 복수 정답은 질문 파일 순서상 첫 번째 영상을 대표로 내보냈다. 평가 시 variants 중 하나를 충족하면 되므로 대표 답안만으로 다른 유효 답안을 오답 처리하지 않는다. 확대분의 intent_clear와 draft_complete는 GPT, Gemini 순이다. [검토 근거와 최종 결정](../reference-pilot/expand-report.md)을 참고한다.
