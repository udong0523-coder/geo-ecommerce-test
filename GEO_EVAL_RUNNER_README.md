# GEO 채점 검증 러너

GEO 게이트웨이의 채점 결과를 배치로 수집하고, **동일 입력에 대한 출력 안정성**을 측정하는 도구.

## 왜 만들었나

게이트웨이는 요청당 1분 내외가 걸리고 동시 처리가 불가하다. 여러 페이지를 비교하려면
매번 요청 JSON을 만들고 `curl`을 돌리고 응답에서 점수를 눈으로 찾아야 했다.

더 큰 문제는 따로 있었다. 엘레파츠 상품 페이지 1건을 **동일 입력으로 5회 반복**한 결과:

| 회차 | raw_score | total_score | 적용된 캡 |
|---|---|---|---|
| 1 | 94.5 | **35.0** | 목적 식별 불가 + 답변 콘텐츠 없음 |
| 2 | 94.5 | **55.0** | 답변 콘텐츠 없음 |
| 3 | 94.5 | **55.0** | 답변 콘텐츠 없음 |
| 4 | 94.5 | **35.0** | 목적 식별 불가 |
| 5 | 94.5 | **55.0** | 답변 콘텐츠 없음 |

세부 채점 합(`raw_score`)은 **5회 모두 94.5로 완전히 동일**한데, 최종 점수만 35↔55로 진동했다.
원인은 `main entity or page purpose cannot be identified` 캡이 5회 중 2회만 적용된 것이었다.

이 캡은 오적용으로 판단된다. 입력 텍스트에 `[DOCUMENT_TYPE] PRODUCT`와
`[TITLE] TJA1050 고속 CAN 트랜시버 모듈`이 명시되어 있는데도 "페이지 목적을 식별할 수 없다"고
판정했고, 1회차 사유는 *"제목에서 제품명이 명확하지만, 페이지의 주요 목적이 명확하지 않음"* 이라는
자기모순이었다.

20점은 등급이 바뀌는 폭이다. 이 도구는 그런 진동을 손이 아니라 측정으로 잡기 위해 만들었다.

## 설치

```bash
# 표준 라이브러리만 사용 — 별도 의존성 없음
export GEO_GATEWAY_URL="https://<gateway-host>:<port>"
```

## 사용법

```bash
# 배치 채점
python geo_eval_runner.py --input ha_test.jsonl

# 재현성 측정 (동일 입력 3회)
python geo_eval_runner.py --input ha_test.jsonl --repeat 3

# 특정 대상만
python geo_eval_runner.py --input ha_test.jsonl --filter eleparts --repeat 5

# 사설 인증서 환경
python geo_eval_runner.py --input ha_test.jsonl --insecure
```

### 입력

크롤·정제 파이프라인(`url_list_cli.py`)이 생성한 jsonl. 한 줄에 한 페이지:

```json
{"url": "...", "category": "ecommerce", "html_text": "[DOCUMENT_TYPE]\n\nPRODUCT\n...", "json_ld": []}
```

### 출력

**터미널 — 실행별 결과**

```
대상                               회차     raw   total band       캡 검산
------------------------------------------------------------------------
eleparts.co.kr/goods/view?n…      1    94.5    35.0 weak       2 OK
taehwasea.imweb.me/21/?idx=…      1    94.5    55.0 weak       1 OK
short.example.com/x               1       —       — content_too_short
```

**터미널 — 재현성 (`--repeat 2` 이상)**

```
대상                             raw 범위             total 범위           판정
------------------------------------------------------------------------
eleparts.co.kr/goods/view?n…   94.5~94.5 (Δ0)     35.0~55.0 (Δ20)    진동 — 캡 판정 확인 필요
```

**파일**
- `geo_eval_results.csv` — 전 실행 기록 (Excel에서 바로 열림)
- `geo_eval_raw/` — 원본 응답 JSON. 나중에 다른 관점으로 재분석할 때 사용

## 설계 판단

**`/diagnose-form`이 아니라 `/diagnose`를 쓴다.**
폼 엔드포인트는 브라우저가 여러 줄 입력을 전송할 때 줄바꿈을 공백(`%20`)으로 치환한다.
게이트웨이는 `[MAIN_CONTENT]` 등 섹션을 줄바꿈 기준으로 파싱하므로,
그 결과 `main_content_length: 0` → `content_too_short`로 오판정된다.
JSON 본문으로 보내면 이스케이프가 보존되어 정상 처리된다.

**`raw_score`와 `total_score`를 분리 기록한다.**
전자는 LLM의 세부 채점 합, 후자는 캡 적용 후 값이다. 둘을 분리해야
불안정성의 원인이 채점인지 캡 판정인지 가를 수 있다. 실제로 이 분리 덕에
원인을 캡 하나로 특정할 수 있었다.

**세부 점수 합을 자체 검산한다.**
게이트웨이가 `_score_recomputed: true`를 반환하지만, 응답의 세부 점수를 직접 더해
`raw_score`와 일치하는지 독립적으로 확인한다(표의 `검산` 열). 서버를 신뢰하되 검증한다.

**순차 처리한다.**
게이트웨이가 동시 처리를 지원하지 않는다. 병렬화하면 큐에 쌓이거나 실패한다.

**실패해도 멈추지 않는다.**
HTTP 오류나 연결 실패는 해당 행에 기록하고 다음으로 넘어간다.
7건 중 1건이 실패했다고 나머지 6건을 다시 돌릴 이유가 없다.

## 알려진 제약

- 게이트웨이가 재기동된 직후 첫 요청은 LoRA 어댑터 로드로 평소보다 오래 걸린다
- 응답 스키마(`geo-eval-v2.2`)에 의존한다. 프롬프트 버전이 오르면 파싱부 확인 필요
- 재현성 측정은 3회 이상을 권장한다. 2회로는 어느 쪽이 예외인지 알 수 없다
