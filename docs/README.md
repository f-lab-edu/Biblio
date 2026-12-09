# docs 안내

필요한 문서를 찾는 순서는 "무엇을 알고 싶은가"를 아래 표에서 고른 다음, 그 폴더의 README나 목록을 여는 것이다.
이 문서는 폴더 단위로만 안내한다. 개별 파일은 각 폴더에서 찾는다.

## 무엇을 알고 싶은가

| 알고 싶은 것 | 여기를 본다 |
| --- | --- |
| 무엇을 만드는 서비스인가, 요구사항 | `PRD.md` |
| 전체 구조와 컴포넌트 관계 (최우선 기준 문서) | `system-design.md` |
| 서비스별 상세 사양과 구현 계획 | `Tech_Spec/` |
| 왜 그렇게 결정했나 | `ADR/` (번호순. 새 결정은 `ADR/template.md`로 작성) |
| 구조도, 시퀀스, 배포도 | `Diagram/` |
| 성능·부하 측정의 계획과 결과 | `experiments/` → [`experiments/README.md`](experiments/README.md) |
| 기능 리팩토링 설계와 구현 절차 | `design/` |
| 성능 테스트 환경 배포·중지·삭제 절차 | `runbooks/` |
| 저장소 폴더 구조 | `folder_structure.md` |
| 브랜치·커밋·PR 이름 규칙 | `git-naming-convention.md` |
| 에이전트에게 주는 작업 프롬프트와 코드 규칙 | `prompts/` |

- 기준 문서 우선순위: `system-design.md` → `PRD.md` → `Tech_Spec/`. 서로 다르면 앞 문서를 따른다.
- `reviews/`는 리뷰 도구가 로컬에 남기는 기록이며 git에 올라가지 않는다.

## 문서를 새로 둘 때

| 문서 종류 | 위치 |
| --- | --- |
| 측정 계획, 측정 결과, 결과 분석 | `experiments/<YYYY-MM>-<측정 묶음 이름>/` |
| 구현 전 설계, 구현 절차 | `design/<주제>/` |
| 되돌리기 어려운 결정 | `ADR/` |
| 운영 절차 | `runbooks/` |

- 파일 이름 앞에 작성일(`YYYY-MM-DD-`)을 붙인다.
- 측정 원본 산출물은 `artifacts/load-tests/`(git 제외)에 둔다. 보고서의 근거가 되는 집계 값은 보고서 옆에 함께 둔다.
- 이력서·취업 문서와 작업 로그는 이 저장소에 두지 않는다.

## 옮겨진 경로 (2026-12-09, #115)

다른 저장소나 작업 로그에 옛 경로가 남아 있을 수 있다.

| 옛 경로 | 새 경로 |
| --- | --- |
| `docs/계획 파일들/` (측정 계획) | `docs/experiments/2026-07-search-embedding-load/`, `docs/experiments/2026-08-video-pipeline/` |
| `docs/계획 파일들/` (리팩토링 설계·절차) | `docs/design/video-pipeline-refactor/` |
| `docs/테스트결과 분석/` | `docs/experiments/2026-08-video-pipeline/` |
| `docs/테스트결과 분석/요약 정리.md` | `docs/experiments/2026-08-video-pipeline/2026-08-27-리팩토링-전후-테스트-요약.md` |
| `docs/Bottleneck_Analysis_Current.md` | `docs/experiments/2026-07-search-embedding-load/2026-08-03-배포환경-병목-분석.md` |
| `docs/test plan/` | `docs/experiments/2026-12-local-rebuild/` |
| `artifacts/load-tests/scale-*` | `artifacts/load-tests/2026-12-local-rebuild/`, 스크립트는 `scripts/load-test/scale_bench/` |

삭제한 문서: `이력서-포트폴리오-4주-실행계획.md`, `Biblio-백엔드-주니어-역량-적용계획.md`
