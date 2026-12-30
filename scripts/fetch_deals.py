#!/usr/bin/env python3
"""Fetch public Korean deposit & saving products from FSS FinLife Open API
and write deals.json matching 재테크 메이트 index.html schema.

Requires environment variable:
    FINLIFE_API_KEY

Zero external dependencies (Python standard library only).
Never writes personal data or fabricated rates; exits non-zero if all fetches fail.
"""

from __future__ import annotations

import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE_URL = "https://finlife.fss.or.kr/finlifeapi"
TIMEOUT_SECONDS = 20
MAX_RETRIES = 3
RETRY_BACKOFF_SECONDS = (2, 4)
OUTPUT_PATH = Path("deals.json")
MAX_DEALS = 24
PREFERRED_TERMS = {6, 12, 24, 36}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "ko-KR,ko;q=0.9",
    "Referer": "https://finlife.fss.or.kr/",
    "Connection": "close",
}

ENDPOINTS = [
    ("depositProductsSearch.json", "정기예금"),
    ("savingProductsSearch.json", "적금"),
]

# 020000: 은행, 030300: 저축은행
FIN_GROUPS = [
    ("020000", "은행"),
    ("030300", "저축은행"),
]


def fetch_json(endpoint: str, api_key: str, top_fin_grp_no: str, page_no: int = 1) -> dict:
    params = urllib.parse.urlencode(
        {
            "auth": api_key,
            "topFinGrpNo": top_fin_grp_no,
            "pageNo": page_no,
        }
    )
    url = f"{BASE_URL}/{endpoint}?{params}"

    last_exc: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
                raw = resp.read().decode("utf-8")
            return json.loads(raw)
        except (
            http.client.RemoteDisconnected,
            http.client.HTTPException,
            urllib.error.HTTPError,
            urllib.error.URLError,
            TimeoutError,
            OSError,
            json.JSONDecodeError,
        ) as exc:
            last_exc = exc
            if attempt < MAX_RETRIES:
                wait = RETRY_BACKOFF_SECONDS[min(attempt - 1, len(RETRY_BACKOFF_SECONDS) - 1)]
                print(
                    f"[RETRY {attempt}/{MAX_RETRIES}] {endpoint} ({top_fin_grp_no}): {exc} -> {wait}s 대기",
                    file=sys.stderr,
                )
                time.sleep(wait)

    raise RuntimeError(f"Failed after {MAX_RETRIES} attempts: {last_exc}")


def parse_products(payload: dict, kind_label: str, group_label: str) -> list[dict]:
    result = payload.get("result") or {}
    err_cd = str(result.get("err_cd", ""))
    if err_cd and err_cd != "000":
        msg = result.get("err_msg", "unknown error")
        print(f"[WARN] FinLife API error ({kind_label}/{group_label}): {err_cd} {msg}", file=sys.stderr)
        return []

    base_list = result.get("baseList") or []
    opt_list = result.get("optionList") or []

    opts_by_key: dict[tuple[str, str], list[dict]] = {}
    for opt in opt_list:
        key = (str(opt.get("fin_co_no", "")), str(opt.get("fin_prdt_cd", "")))
        opts_by_key.setdefault(key, []).append(opt)

    items: list[dict] = []
    for base in base_list:
        key = (str(base.get("fin_co_no", "")), str(base.get("fin_prdt_cd", "")))
        options = opts_by_key.get(key, [])
        if not options:
            continue

        def opt_term(o: dict) -> int:
            try:
                return int(str(o.get("save_trm", "")).strip())
            except ValueError:
                return 0

        def opt_rate2(o: dict) -> float:
            try:
                return float(o.get("intr_rate2") or o.get("intr_rate") or 0.0)
            except (TypeError, ValueError):
                return 0.0

        pref_opts = [o for o in options if opt_term(o) in PREFERRED_TERMS]
        candidates = pref_opts if pref_opts else [o for o in options if 1 <= opt_term(o) <= 60]
        if not candidates:
            continue

        best = max(candidates, key=opt_rate2)
        term = opt_term(best)
        try:
            base_rate = float(best.get("intr_rate") or 0.0)
        except (TypeError, ValueError):
            base_rate = 0.0
        try:
            max_rate = float(best.get("intr_rate2") or base_rate)
        except (TypeError, ValueError):
            max_rate = base_rate

        if max_rate <= 0 or term <= 0:
            continue

        pref_rate = round(max(0.0, max_rate - base_rate), 2)
        base_rate = round(base_rate, 2)

        institution = str(base.get("kor_co_nm") or "").strip()
        product_name = str(base.get("fin_prdt_nm") or "").strip()
        channel = str(base.get("join_way") or "앱/영업점").strip()
        if not institution or not product_name:
            continue

        items.append(
            {
                "institution": institution,
                "product_name": product_name,
                "term_months": term,
                "base_rate": base_rate,
                "pref_rate": pref_rate,
                "tax_type": "0.154",
                "channel": channel,
                "source_url": "https://finlife.fss.or.kr",
                "verified_note": f"{kind_label} · {group_label} · 금감원 공시",
            }
        )
    return items


def dedupe_and_rank(items: list[dict], limit: int = MAX_DEALS) -> list[dict]:
    best_by_product: dict[tuple[str, str], dict] = {}
    for item in items:
        key = (item["institution"], item["product_name"])
        total = item["base_rate"] + item["pref_rate"]
        prev = best_by_product.get(key)
        if prev is None or total > (prev["base_rate"] + prev["pref_rate"]):
            best_by_product[key] = item

    ranked = sorted(
        best_by_product.values(),
        key=lambda d: (-(d["base_rate"] + d["pref_rate"]), -d["base_rate"], d["term_months"]),
    )
    return ranked[:limit]


def main() -> int:
    api_key = os.environ.get("FINLIFE_API_KEY", "").strip()
    if not api_key:
        print("[ERROR] FINLIFE_API_KEY environment variable is not set.", file=sys.stderr)
        return 1

    all_items: list[dict] = []
    success_calls = 0

    for endpoint, kind_label in ENDPOINTS:
        for grp_code, grp_label in FIN_GROUPS:
            try:
                payload = fetch_json(endpoint, api_key, grp_code, page_no=1)
                parsed = parse_products(payload, kind_label, grp_label)
                all_items.extend(parsed)
                success_calls += 1
                print(f"[OK] {kind_label}/{grp_label}: {len(parsed)} products parsed")
            except Exception as exc:
                print(f"[WARN] Skipped {endpoint} ({grp_code}): {exc}", file=sys.stderr)

    if success_calls == 0 or not all_items:
        print(
            "[ERROR] 모든 요청이 실패해 기존 deals.json을 유지합니다. "
            "finlife.fss.or.kr이 해외 GitHub Actions IP를 차단(geo-block)했을 수 있습니다.",
            file=sys.stderr,
        )
        return 1

    top_deals = dedupe_and_rank(all_items, limit=MAX_DEALS)
    kst = timezone(timedelta(hours=9))
    output = {
        "updated_at": datetime.now(kst).isoformat(timespec="seconds"),
        "deals": top_deals,
    }

    OUTPUT_PATH.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[DONE] Wrote {len(top_deals)} deals to {OUTPUT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
