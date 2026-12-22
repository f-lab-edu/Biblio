# #125 기준 답안 확대 실행

기존 시범 25문항과 no_answer 12문항을 제외한 166문항을 처리한다. 질문 다섯 개에 정답 영상이 두 편씩 있어 검증 단위는 171쌍이다. 기존 시범 폴더는 원본 해시와 모델 실행 인수를 확인하는 데 사용한다. 워커에게는 이번 실행에 배정된 자료만 제공한다.

## 준비와 자동 생성

[시범 실행 환경](README.md)에서 Python과 PYTHONPATH를 설정한다. 기존 구독 인증과 추가 과금 차단 여부를 확인한다. 새 실행에서는 X를 사용하지 않은 경로로 지정한다.

```bash
P=docs/experiments/2026-12-local-rebuild/reference-pilot
R=artifacts/eval-candidates/2026-12/reference-pilot/20261221-125
X=$R-expand
"$PY" "$P/expand.py" "$R" "$X"
for phase in create opus gemini labels; do
  "$PY" "$P/expand_generate.py" "$R" "$X" "$phase" || break
done
```

create, opus, gemini는 독립적으로 병렬 실행할 수 있다. 중단 시 해당 단계만 같은 경로에서 재개한다. labels는 앞선 세 단계가 모두 성공한 뒤 실행한다. 공식 Nuggetizer 프롬프트와 묶음 응답 처리는 [결합 실험](combined.md)을 따른다. GPT-6.2 Astra medium으로 추출하고 중요도와 포함 여부를 각각 최대 5쌍씩 판정한다.

문항 수가 많은 영상부터 정렬해 두 생성 모델에 13편씩 나눴다. Claude Opus 5.5 medium이 87쌍, Gemini Neon medium이 84쌍을 담당한다. 배정 영상이 달라 모델별 수정률 차이만으로 품질 우열을 판단할 수 없다. Opus는 평가 대상 Haiku와 공급사가 같고 Gemini는 검증 B와 같은 모델이다.

## 독립 검증

Orca에서 worker-a의 spec-1.txt와 spec-2.txt는 각각 GPT-6.3 Astra medium으로, worker-b의 두 파일은 각각 Gemini Neon high로 실행한다. 각 검증 모델이 88쌍과 83쌍을 별도 세션에서 검토한다. 1차 결과 네 파일이 모두 도착한 뒤 아래 첫 명령으로 검증하고 해시를 저장한다.

```bash
"$PY" "$P/expand_review.py" "$X" seal
"$PY" "$P/expand_review.py" "$X" release
"$PY" "$P/expand_review.py" "$X" check
```

release는 labels 완료 후 실행한다. 해당 번호의 second 파일만 각 워커에 전달한다. check는 2차 결과 네 파일이 모두 도착한 뒤 실행한다. 구조 검사를 통과한 후보도 최종 확정 전에 원문과 대조한다.
