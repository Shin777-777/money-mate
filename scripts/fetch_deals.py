#!/usr/bin/env python3
"""Fetch daily installment savings products from FinLife and write deals.json.

Drop-in replacement for scripts/fetch_deals.py in Shin777-777/money-mate.
Preserves reliability fixes (browser headers, Connection: close, timeout=20,
3 retries with exponential backoff) and extracts rich product metadata
already included in FinLife baseList/optionList with zero extra API quota.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

API_BASE = "https://finlife.fss.or.kr/finlifeapi/savingProductsSearch.json"
DEFAULT_SECTORS = ("020000", "030300")  # 은행, 저축은행

RESTRICTED_PATTERN = re.compile(
    r"아이|키즈|어린이|아기|청년|군인|장병|국군|임산부|다자녀|신혼|출산|"
    r"시니어|기초생활|장애인|한부모|외국인|유학생|우대대상|행복|희망|내일채움|도약"
)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
    "Referer": "https://finlife.fss.or.kr/",
    "Connection": "close",
}


def fetch_json(url: str, retries: int = 3, timeout: int = 20) -> dict[str, Any]:
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(url, headers=HEADERS, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw)
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError) as exc:
            last_err = exc
            if attempt < retries:
                sleep_s = 2 ** attempt
                print(f"[warn] Attempt {attempt}/{retries} failed ({exc}); retrying in {sleep_s}s...", file=sys.stderr)
                time.sleep(sleep_s)
    raise RuntimeError(f"Failed to fetch {url} after {retries} retries: {last_err}")


def clean_text(val: Any) -> str:
    if val is None:
        return ""
    s = str(val).replace("\r\n", "\n").replace("\r", "\n").strip()
    return re.sub(r"[ \t]+", " ", s)


def parse_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def parse_int_limit(val: Any) -> int | None:
    if val is None or val == "":
        return None
    digits = re.sub(r"[^0-9]", "", str(val))
    if not digits:
        return None
    try:
        num = int(digits)
        return num if num > 0 else None
    except ValueError:
        return None


def is_restricted(join_deny: str, product_name: str, join_member: str) -> bool:
    if join_deny in ("2", "3"):
        return True
    combined = f"{product_name} {join_member}"
    return bool(RESTRICTED_PATTERN.search(combined))


def fetch_sector_deals(api_key: str, top_fin_grp_no: str) -> list[dict[str, Any]]:
    page = 1
    results: list[dict[str, Any]] = []

    while True:
        params = urllib.parse.urlencode({
            "auth": api_key,
            "topFinGrpNo": top_fin_grp_no,
            "pageNo": page,
        })
        payload = fetch_json(f"{API_BASE}?{params}")
        body = payload.get("result") or {}
        err_cd = str(body.get("err_cd", ""))
        if err_cd and err_cd != "000":
            err_msg = body.get("err_msg", "unknown error")
            print(f"[warn] Sector {top_fin_grp_no} page {page}: err_cd={err_cd} ({err_msg})", file=sys.stderr)
            break

        base_list = body.get("baseList") or []
        opt_list = body.get("optionList") or []
        if not base_list:
            break

        base_map: dict[tuple[str, str], dict[str, Any]] = {}
        for b in base_list:
            key = (str(b.get("fin_co_no", "")), str(b.get("fin_prdt_cd", "")))
            base_map[key] = b

        # Group best option per (company, product, term_months)
        best_opts: dict[tuple[str, str, int], dict[str, Any]] = {}
        for o in opt_list:
            key_base = (str(o.get("fin_co_no", "")), str(o.get("fin_prdt_cd", "")))
            b = base_map.get(key_base)
            if not b:
                continue

            term_raw = parse_int_limit(o.get("save_trm"))
            if term_raw is None:
                continue

            base_rate = parse_float(o.get("intr_rate"))
            max_rate = parse_float(o.get("intr_rate2"))
            if base_rate is None and max_rate is None:
                continue
            base_val = round(base_rate if base_rate is not None else (max_rate or 0.0), 2)
            max_val = round(max_rate if max_rate is not None else base_val, 2)

            dedup_key = (key_base[0], key_base[1], term_raw)
            prev = best_opts.get(dedup_key)
            if prev is not None and (prev["base_rate"], prev["max_rate"]) >= (base_val, max_val):
                continue

            institution = clean_text(b.get("kor_co_nm"))
            product_name = clean_text(b.get("fin_prdt_nm"))
            join_member = clean_text(b.get("join_member"))
            spcl_cnd = clean_text(b.get("spcl_cnd"))
            etc_note = clean_text(b.get("etc_note"))
            join_way = clean_text(b.get("join_way"))
            join_deny = str(b.get("join_deny") or "1").strip()
            max_limit = parse_int_limit(b.get("max_limit"))
            rsrv_type_nm = clean_text(o.get("rsrv_type_nm"))

            best_opts[dedup_key] = {
                "institution": institution,
                "product_name": product_name,
                "term_months": term_raw,
                "base_rate": base_val,
                "max_rate": max_val,
                # Backwards-compatible aliases
                "rate": base_val,
                "pref_rate": max_val,
                "tax_type": "0.154",
                "channel": join_way,
                "join_member": join_member,
                "spcl_cnd": spcl_cnd,
                "etc_note": etc_note,
                "max_limit": max_limit,
                "join_deny": join_deny,
                "rsrv_type_nm": rsrv_type_nm,
                "restricted": is_restricted(join_deny, product_name, join_member),
                "verified_note": "",
            }

        results.extend(best_opts.values())

        max_page = int(body.get("max_page_no") or 1)
        if page >= max_page:
            break
        page += 1

    return results


def main() -> int:
    api_key = os.environ.get("FINLIFE_API_KEY", "").strip()
    if not api_key:
        print("Error: FINLIFE_API_KEY environment variable is not set.", file=sys.stderr)
        return 1

    out_env = os.environ.get("DEALS_OUT_PATH", "").strip()
    out_path = Path(out_env) if out_env else Path(__file__).resolve().parent.parent / "deals.json"

    all_deals: list[dict[str, Any]] = []
    for sector in DEFAULT_SECTORS:
        try:
            sector_deals = fetch_sector_deals(api_key, sector)
            print(f"[info] Sector {sector}: collected {len(sector_deals)} option rows")
            all_deals.extend(sector_deals)
        except Exception as exc:
            print(f"[error] Sector {sector} failed: {exc}", file=sys.stderr)

    # Sort primarily by base_rate desc, then max_rate desc, then term_months desc
    all_deals.sort(key=lambda d: (not d["restricted"], d["base_rate"], d["max_rate"], d["term_months"]), reverse=True)

    payload = {
        "updated_at": dt.date.today().isoformat(),
        "deals": all_deals,
    }

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[done] Wrote {len(all_deals)} deals to {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
