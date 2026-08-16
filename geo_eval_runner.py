"""GEO 게이트웨이 채점 배치 러너 / 재현성 측정 도구.

크롤·정제 결과(jsonl)를 게이트웨이에 순차 전송하고, 응답에서 점수·캡·진단을
추출해 CSV와 비교표로 정리한다.

배경
----
게이트웨이는 요청당 1분 내외가 걸리고 동시 처리가 불가하므로 순차 전송한다.
또한 세부 채점은 LLM이, 총점 재계산·캡 적용은 코드가 담당하는 구조라
`raw_score`(세부 합)와 `total_score`(캡 적용 후)를 분리해 기록한다.
실측 결과 raw_score는 완전히 재현되지만 total_score는 캡 판정 흔들림으로
진동하는 경우가 있어, --repeat 옵션으로 동일 입력 반복 측정을 지원한다.

사용 예
-------
    export GEO_GATEWAY_URL="https://<host>:<port>"

    # 배치 채점
    python geo_eval_runner.py --input ha_test.jsonl

    # 재현성 측정 (동일 입력 3회 반복)
    python geo_eval_runner.py --input ha_test.jsonl --repeat 3

    # 특정 URL만
    python geo_eval_runner.py --input ha_test.jsonl --filter eleparts
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

DEFAULT_TIMEOUT = 180  # 요청당 1분 내외 + 여유
VALID_DOMAINS = ("news", "education", "ecommerce", "tech_blog")


# --------------------------------------------------------------------------
# 입출력
# --------------------------------------------------------------------------

def read_jsonl(path: Path) -> Iterator[dict[str, Any]]:
    """정제 결과 jsonl을 한 줄씩 읽는다. 깨진 줄은 건너뛰고 경고만 남긴다."""
    with path.open("r", encoding="utf-8-sig") as handle:
        for line_number, raw in enumerate(handle, start=1):
            line = raw.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError as exc:
                print(f"[warn] {path}:{line_number} JSON 파싱 실패, 건너뜀 ({exc})",
                      flush=True)


def short_label(url: str, width: int = 28) -> str:
    """표에 쓸 짧은 라벨. 호스트명 위주로 자른다."""
    label = url.replace("https://", "").replace("http://", "")
    return label if len(label) <= width else label[: width - 1] + "…"


# --------------------------------------------------------------------------
# 게이트웨이 호출
# --------------------------------------------------------------------------

def post_diagnose(base_url: str, payload: dict[str, Any], *,
                  timeout: int = DEFAULT_TIMEOUT,
                  insecure: bool = False) -> dict[str, Any]:
    """`/diagnose`에 JSON으로 전송한다.

    폼 엔드포인트(`/diagnose-form`)는 브라우저가 줄바꿈을 공백으로 치환해
    `[MAIN_CONTENT]` 섹션 파싱이 깨지므로 사용하지 않는다.
    """
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        f"{base_url.rstrip('/')}/diagnose",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    context = ssl._create_unverified_context() if insecure else None
    with urllib.request.urlopen(request, timeout=timeout, context=context) as response:
        return json.loads(response.read().decode("utf-8"))


# --------------------------------------------------------------------------
# 응답 파싱
# --------------------------------------------------------------------------

def extract_row(url: str, attempt: int, response: dict[str, Any]) -> dict[str, Any]:
    """응답에서 비교에 필요한 필드만 평평하게 뽑는다."""
    status = response.get("status", "")

    # 본문 부족 등으로 채점 자체가 이뤄지지 않은 경우
    if status != "success":
        return {
            "url": url,
            "attempt": attempt,
            "status": status,
            "reason": response.get("reason", ""),
            "main_content_length": response.get("main_content_length", ""),
            "raw_score": "",
            "total_score": "",
            "score_band": "",
            "readiness": "",
            "caps": "",
            "cap_count": "",
            "score_recomputed": "",
            "sum_matches_raw": "",
            "jsonld_valid": "",
            "placeholder_count": "",
            "top_failures": "",
        }

    analysis = response.get("analysis", {})
    caps = analysis.get("global_caps_applied", []) or []
    cap_names = [c.get("cap", "") for c in caps]

    # 세부 점수 합이 raw_score와 일치하는지 자체 검산
    common = analysis.get("common_evaluation", {}) or {}
    detail_sum = sum(
        item.get("score", 0)
        for item in common.values()
        if isinstance(item, dict)
    )
    detail_sum += (analysis.get("domain_specific_completeness", {}) or {}).get("score", 0)
    raw_score = analysis.get("raw_score", 0)
    sum_matches = abs(detail_sum - raw_score) < 0.01

    jsonld = response.get("jsonld", {}) or {}

    return {
        "url": url,
        "attempt": attempt,
        "status": status,
        "reason": "",
        "main_content_length": "",
        "raw_score": raw_score,
        "total_score": analysis.get("total_score", ""),
        "score_band": analysis.get("score_band", ""),
        "readiness": analysis.get("on_page_geo_readiness", ""),
        "caps": " | ".join(cap_names),
        "cap_count": len(cap_names),
        "score_recomputed": analysis.get("_score_recomputed", ""),
        "sum_matches_raw": sum_matches,
        "jsonld_valid": jsonld.get("valid", ""),
        "placeholder_count": len(jsonld.get("placeholders", []) or []),
        "top_failures": " | ".join(analysis.get("top_3_failure_reasons", []) or []),
    }


# --------------------------------------------------------------------------
# 출력
# --------------------------------------------------------------------------

def print_results_table(rows: list[dict[str, Any]]) -> None:
    """실행별 결과를 한 줄씩."""
    print()
    print("=" * 96)
    print(f"{'대상':<30} {'회차':>4} {'raw':>7} {'total':>7} {'band':<8} {'캡':>3} {'검산':<5}")
    print("-" * 96)
    for row in rows:
        if row["status"] != "success":
            note = row["reason"] or row["status"]
            print(f"{short_label(row['url']):<30} {row['attempt']:>4} "
                  f"{'—':>7} {'—':>7} {note:<8}")
            continue
        check = "OK" if row["sum_matches_raw"] else "불일치"
        print(f"{short_label(row['url']):<30} {row['attempt']:>4} "
              f"{row['raw_score']:>7} {row['total_score']:>7} "
              f"{row['score_band']:<8} {row['cap_count']:>3} {check:<5}")
    print("=" * 96)


def print_stability_table(rows: list[dict[str, Any]]) -> None:
    """동일 대상 반복 실행 시 점수 진동 폭. --repeat 2 이상에서만 의미가 있다."""
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        if row["status"] == "success":
            grouped[row["url"]].append(row)

    repeated = {url: items for url, items in grouped.items() if len(items) > 1}
    if not repeated:
        return

    print()
    print("재현성 (동일 입력 반복)")
    print("-" * 96)
    print(f"{'대상':<30} {'raw 범위':<18} {'total 범위':<18} {'판정'}")
    print("-" * 96)
    for url, items in repeated.items():
        raws = [i["raw_score"] for i in items]
        totals = [i["total_score"] for i in items]
        raw_span = max(raws) - min(raws)
        total_span = max(totals) - min(totals)

        raw_text = f"{min(raws)}~{max(raws)} (Δ{raw_span:g})"
        total_text = f"{min(totals)}~{max(totals)} (Δ{total_span:g})"

        if total_span == 0:
            verdict = "안정"
        elif total_span <= 5:
            verdict = "경미"
        else:
            verdict = f"진동 — 캡 판정 확인 필요"

        print(f"{short_label(url):<30} {raw_text:<18} {total_text:<18} {verdict}")
    print("-" * 96)
    print("raw_score는 세부 채점 합, total_score는 캡 적용 후 값이다.")
    print("raw가 일정한데 total만 흔들리면 원인은 세부 채점이 아니라 캡 판정이다.")


def write_csv(rows: list[dict[str, Any]], path: Path) -> None:
    if not rows:
        return
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


# --------------------------------------------------------------------------
# 실행
# --------------------------------------------------------------------------

def run(args: argparse.Namespace) -> int:
    base_url = args.gateway or os.environ.get("GEO_GATEWAY_URL", "")
    if not base_url:
        print("[error] 게이트웨이 주소가 없습니다. "
              "환경변수 GEO_GATEWAY_URL을 설정하거나 --gateway로 전달하세요.",
              file=sys.stderr)
        return 2

    records = list(read_jsonl(args.input))
    if args.filter:
        records = [r for r in records if args.filter in r.get("url", "")]
    if not records:
        print("[error] 처리할 레코드가 없습니다.", file=sys.stderr)
        return 2

    args.raw_dir.mkdir(parents=True, exist_ok=True)

    total_calls = len(records) * args.repeat
    print(f"대상 {len(records)}건 × {args.repeat}회 = 총 {total_calls}회 호출")
    print(f"요청당 1분 내외이므로 약 {total_calls}~{total_calls * 2}분 예상\n")

    rows: list[dict[str, Any]] = []
    started = time.time()
    call_index = 0

    for attempt in range(1, args.repeat + 1):
        for record in records:
            url = record.get("url", "")
            # 크롤 단계 출력은 category, 게이트웨이 입력은 domain 키를 쓴다.
            domain = record.get("domain") or record.get("category") or args.domain
            payload = {
                "url": url,
                "domain": domain,
                "html_text": record.get("html_text", ""),
                "json_ld": record.get("json_ld", []),
            }

            call_index += 1
            elapsed = time.time() - started
            print(f"[{call_index}/{total_calls}] {short_label(url)} "
                  f"(회차 {attempt}) · 경과 {elapsed / 60:.1f}분", flush=True)

            try:
                response = post_diagnose(
                    base_url, payload,
                    timeout=args.timeout,
                    insecure=args.insecure,
                )
            except urllib.error.HTTPError as exc:
                print(f"  └ HTTP {exc.code} — 건너뜀", flush=True)
                rows.append(extract_row(url, attempt,
                                        {"status": "http_error",
                                         "reason": f"HTTP {exc.code}"}))
                continue
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                print(f"  └ 연결 실패: {exc} — 건너뜀", flush=True)
                rows.append(extract_row(url, attempt,
                                        {"status": "connection_error",
                                         "reason": str(exc)[:80]}))
                continue

            # 원본 응답은 재분석용으로 남긴다.
            stem = short_label(url, 40).replace("/", "_").replace("?", "_")
            raw_path = args.raw_dir / f"{stem}__try{attempt}.json"
            raw_path.write_text(
                json.dumps(response, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

            row = extract_row(url, attempt, response)
            rows.append(row)

            if row["status"] == "success":
                print(f"  └ raw {row['raw_score']} → total {row['total_score']} "
                      f"({row['score_band']}, 캡 {row['cap_count']}개)", flush=True)
            else:
                print(f"  └ {row['status']}: {row['reason']}", flush=True)

    write_csv(rows, args.output)
    print_results_table(rows)
    print_stability_table(rows)

    print(f"\nCSV: {args.output}")
    print(f"원본 응답: {args.raw_dir}/")
    print(f"총 소요: {(time.time() - started) / 60:.1f}분")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(
        description="GEO 게이트웨이 채점 배치 실행 및 재현성 측정",
    )
    parser.add_argument("--input", type=Path, required=True,
                        help="정제 결과 jsonl (url, category/domain, html_text, json_ld)")
    parser.add_argument("--gateway", default="",
                        help="게이트웨이 주소. 없으면 환경변수 GEO_GATEWAY_URL 사용")
    parser.add_argument("--repeat", type=int, default=1,
                        help="동일 입력 반복 횟수. 2 이상이면 재현성 표를 함께 출력")
    parser.add_argument("--domain", default="ecommerce", choices=VALID_DOMAINS,
                        help="레코드에 domain/category가 없을 때 쓸 기본값")
    parser.add_argument("--filter", default="",
                        help="url에 이 문자열이 포함된 레코드만 처리")
    parser.add_argument("--output", type=Path, default=Path("geo_eval_results.csv"))
    parser.add_argument("--raw-dir", type=Path, default=Path("geo_eval_raw"),
                        help="원본 응답 JSON 저장 폴더")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    parser.add_argument("--insecure", action="store_true",
                        help="TLS 인증서 검증을 건너뛴다(사설 인증서 환경용)")
    args = parser.parse_args()

    if args.repeat < 1:
        parser.error("--repeat은 1 이상이어야 합니다")

    sys.exit(run(args))


if __name__ == "__main__":
    main()
