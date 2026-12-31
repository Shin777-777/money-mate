#!/usr/bin/env python3
"""Fetch bank, savings-bank and cooperative-finance rates and write deals.json.

Sectors: 은행/저축은행 (FinLife API), 신협, NH 농·축협, 새마을금고 (public pages).
Each sector is collected independently. If one fails, its rows from the previous
deals.json are kept (for up to STALE_DAYS) and the other sectors still update.
Standard library only.

Drop-in replacement for scripts/fetch_deals.py in Shin777-777/money-mate.
Preserves reliability fixes (browser headers, Connection: close, timeout=20,
3 retries with exponential backoff) and extracts rich product metadata
already included in FinLife baseList/optionList with zero extra API quota.
"""

from __future__ import annotations

import datetime as dt
import http.client
import http.cookiejar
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
BANK_SECTORS = (("은행", "020000"), ("저축은행", "030300"))
KST = dt.timezone(dt.timedelta(hours=9))
STALE_DAYS = 7  # 수집 실패 시 이전 데이터를 유지하는 최대 일수
TAX_NORMAL = 0.154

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
        except (OSError, http.client.HTTPException, json.JSONDecodeError) as exc:
            last_err = exc
            if attempt < retries:
                sleep_s = 2 ** attempt
                print(f"[warn] Attempt {attempt}/{retries} failed ({exc}); retrying in {sleep_s}s...", file=sys.stderr)
                time.sleep(sleep_s)
    safe_url = re.sub(r"auth=[^&]*", "auth=***", url)
    raise RuntimeError(f"Failed to fetch {safe_url} after {retries} retries: {last_err}")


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


def parse_pct(val: Any) -> float | None:
    """'4.00%' 또는 4.0 -> 4.0"""
    return parse_float(str(val).replace("%", "").strip()) if val is not None else None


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
            raise RuntimeError(f"FinLife err_cd={err_cd} ({err_msg}), page {page}")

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


# ---------------------------------------------------------------------------
# 상호금융 (coop_deals_lab 수집기 이식). 로그인·키 없이 공개 페이지의 조회 주소만 사용.
# 값이 없거나 구분되지 않으면 None으로 두고 추측으로 채우지 않는다.
# ---------------------------------------------------------------------------
URL_NH = "https://mmall.nonghyup.com/servlet/SFDPM0130R.view?Type=D"
URL_NH_API = "https://mmall.nonghyup.com/servlet/SFDPM0132R.cmd"
CU_BASE = "https://www.cu.co.kr/cu/ad/inrstCmpr/"
URL_MG_DEP = "https://mgija.com/rates/time-deposit"
URL_MG_INST = "https://mgija.com/rates/installment"
CU_PAGES = 2
CU_PAGE_SIZE = 50
MG_TERM = 12
MG_KEEP = 30  # 상품별 금리 상위 N곳


def http_text(url: str, *, form: dict | None = None, json_body: dict | None = None,
              referer: str | None = None, opener: Any = None) -> str:
    headers = {"User-Agent": HEADERS["User-Agent"], "Accept-Language": "en-US,en;q=0.9"}
    body = None
    if referer:
        headers["Referer"] = referer
        headers["X-Requested-With"] = "XMLHttpRequest"
    if json_body is not None:
        body = json.dumps(json_body).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    elif form is not None:
        body = urllib.parse.urlencode(form).encode("utf-8")
    open_fn = opener.open if opener else urllib.request.urlopen
    for attempt in (1, 2):
        try:
            with open_fn(urllib.request.Request(url, data=body, headers=headers), timeout=25) as resp:
                return resp.read().decode(resp.headers.get_content_charset() or "utf-8", errors="replace")
        except (OSError, http.client.HTTPException) as exc:
            code = getattr(exc, "code", None)
            if attempt == 2 or (code is not None and code < 500):
                raise
            time.sleep(2)
    raise AssertionError("unreachable")


def coop_row(sector: str, *, institution: str, product_name: str, product_type: str,
             term_months: int, base_rate: float | None, max_rate: float,
             join_way: str, channel_note: str, join_member: str, spcl_cnd: str = "",
             etc_note: str = "", max_limit: int | None = None, restricted: bool = False,
             source_url: str = "") -> dict[str, Any]:
    """기존 deals.json 스키마 + sector/product_type/join_way/source_url."""
    channel = " · ".join(x for x in (join_way or "채널 미확인", channel_note) if x)
    return {
        "institution": institution,
        "product_name": product_name,
        "term_months": term_months,
        "base_rate": base_rate,
        "max_rate": max_rate,
        "rate": base_rate,
        "pref_rate": max_rate,
        "tax_type": "0.154",  # 세금우대 자격은 가입자별 확인 필요 -> 일반과세로 계산
        "channel": channel,
        "join_way": join_way,
        "join_member": join_member,
        "spcl_cnd": spcl_cnd,
        "etc_note": etc_note,
        "max_limit": max_limit,
        "join_deny": "3" if restricted else "1",
        "rsrv_type_nm": "거치식 예금" if product_type == "예금" else "적금",
        "restricted": restricted,
        "verified_note": "",
        "sector": sector,
        "product_type": product_type,
        "source_url": source_url,
    }


def fetch_nh() -> list[dict[str, Any]]:
    """NH 농·축협 특판 기획전 (비대면 채널). 기본금리는 공시되지 않아 None."""
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    if "SFDPM0132R" not in http_text(URL_NH, opener=opener):
        raise RuntimeError("NH 기획전 페이지 구조 변경")
    today = dt.datetime.now(KST).strftime("%Y%m%d")
    out: list[dict[str, Any]] = []
    for op, ptype, keywords in (("0A", "예금", ("예탁금", "예금")), ("0B", "적금", ("적금",))):
        for page in range(1, 6):
            time.sleep(1)
            data = json.loads(http_text(URL_NH_API, referer=URL_NH, opener=opener, json_body={
                "io_tr_ds": op, "io_now_page_no": str(page), "channelType": "2", "MOtbrc": ""}))
            if data.get("result") != "00000":
                raise RuntimeError(f"NH {ptype} result={data.get('result')}")
            rows = data.get("resultList") or data.get("sub01") or []
            if not rows:
                break
            for r in rows:
                kind = r.get("wrs_hgnm") or ""
                rate = parse_pct(r.get("spsl_ls_apl_itr"))
                term = parse_int_limit(r.get("min_ctprd"))
                end = str(r.get("spsl_ed_dtm") or "")[:8]
                if (not any(k in kind for k in keywords) or r.get("sel_yn") != "1" or not r.get("brnm")
                        or not rate or term is None or term != parse_int_limit(r.get("max_ctprd"))
                        or (end.isdigit() and end < today)):
                    continue  # 판매 종료·금리 없음·기간이 범위인 상품은 제외
                name = f"{r.get('wrs_spsl_nm') or kind} ({kind})"
                monthly = parse_int_limit(r.get("ac_per_pym_psb_max_am"))
                per_account = parse_int_limit(r.get("ac_per_ent_max_am"))
                deadline = f"{end[:4]}-{end[4:6]}-{end[6:]}" if len(end) == 8 else "미확인"
                out.append(coop_row(
                    "NH농축협", institution=clean_text(r["brnm"]), product_name=name,
                    product_type=ptype, term_months=term, base_rate=None, max_rate=rate,
                    join_way="비대면" if r.get("spsl_sel_chan") == "2" else "",
                    channel_note="조합별 가입자격 확인",
                    join_member="해당 농·축협의 가입 대상·지역 조건 확인 필요",
                    spcl_cnd="기본금리 미공시 · 표시금리는 최고금리(우대조건 충족 시)",
                    etc_note=f"NH 농·축협 특판 · 마감 {deadline}",
                    max_limit=monthly if ptype == "적금" else per_account,
                    restricted=bool(RESTRICTED_PATTERN.search(name)), source_url=URL_NH))
    return out  # 특판은 0건일 수 있음


def fetch_cu() -> list[dict[str, Any]]:
    """신협 금리비교 공시 (12개월, 최고금리 상위). 영업점 전용은 제외."""
    out: list[dict[str, Any]] = []
    for ptype, no, menu, extra in (("예금", "15", "201001", {}),
                                   ("적금", "17", "201002", {"payPaymMeth": "AA"})):
        page_url = f"{CU_BASE}findInrst{no}CmprList.do?mi={menu}"
        api_url = f"{CU_BASE}findInrst{no}CmprListResult.do"
        if f"findInrst{no}CmprListResult.do" not in http_text(page_url):
            raise RuntimeError(f"신협 {ptype} 페이지 구조 변경")
        rows: list[dict[str, Any]] = []
        for page in range(1, CU_PAGES + 1):
            time.sleep(1)
            data = json.loads(http_text(api_url, referer=page_url, form={
                "currPage": page, "listMaxCnt": CU_PAGE_SIZE, "highLimtAmt": "10000000",
                "monTy": "12", "sido": "AA", "subSido": "AA", "tretChlTy": "A",
                "sortColumn": "HIGH_RATE", "sortAsc": "D", "searchTxt": "", **extra}))
            if not isinstance(data, list):
                raise RuntimeError(f"신협 {ptype} 응답 형식 변경")
            rows.extend(data)
            if len(data) < CU_PAGE_SIZE:
                break
        if not rows:
            raise RuntimeError(f"신협 {ptype} 조회 결과 0건")
        for r in rows:
            name, bank = clean_text(r.get("stockNm")), clean_text(r.get("cuNm"))
            base, high = parse_pct(r.get("baseRate")), parse_pct(r.get("highRate"))
            term = parse_int_limit(r.get("monTy"))
            way = clean_text(r.get("tretYn"))
            if not name or not bank or term is None or (base is None and high is None):
                continue
            if way == "영업점" or (not way and "(대면)" in name):
                continue  # 방문 가입 전용 = 사실상 지역 제한
            limit_code = clean_text(r.get("joinLimtCode"))
            limited = bool(limit_code) and limit_code != "제한없음"
            subject = clean_text(r.get("joinSubjMemo"))
            monthly = re.search(r"납입한도\s*:?\s*월\s*([0-9,]+)\s*만원", r.get("etcAtntMatt") or "")
            out.append(coop_row(
                "신협", institution=f"{bank}신용협동조합", product_name=name,
                product_type=ptype, term_months=term, base_rate=base,
                max_rate=high if high is not None else base,
                join_way=way or ("비대면" if "(비대면)" in name else ""),
                channel_note="가입대상 제한" if limited else "조합별 가입자격 확인",
                join_member=(f"가입제한: {limit_code} / {subject}" if limited
                             else "공시상 제한 없음 · 조합원 자격·지역 조건은 해당 신협 확인"),
                spcl_cnd=clean_text(r.get("prefCondMemo")),
                etc_note=clean_text(r.get("etcAtntMatt")),
                max_limit=int(monthly.group(1).replace(",", "")) * 10000 if monthly else None,
                restricted=limited or bool(RESTRICTED_PATTERN.search(name)),
                source_url=r.get("stockUrl") or page_url))
    if not out:
        raise RuntimeError("신협 응답을 해석하지 못함 (0건)")
    return out


def _mg_embedded(page: str) -> list[dict[str, Any]]:
    """Next.js HTML에 내장된 금고별 금리 JSON 추출."""
    chunks = re.findall(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)</script>', page, re.S)
    text = "".join(json.loads('"' + c + '"') for c in chunks)
    decoder, found = json.JSONDecoder(), {}
    for m in re.finditer(r'\{"gmgoCd":', text):
        try:
            obj, _ = decoder.raw_decode(text, m.start())
        except ValueError:
            continue
        if isinstance(obj.get("products"), dict):
            found.setdefault(obj.get("gmgoCd"), obj)
    return list(found.values())


def fetch_mg() -> list[dict[str, Any]]:
    """새마을금고 (엠지이자 집계). 지역 금고 상품이고 채널·우대 구분이 없어 '제한'으로 표시."""
    out: list[dict[str, Any]] = []
    for url in (URL_MG_DEP, URL_MG_INST):
        banks = _mg_embedded(http_text(url))
        per_product: dict[tuple[str, str], list] = {}
        for g in banks:
            for pname, terms in g["products"].items():
                if "적금" in pname:
                    ptype = "적금"
                elif "예금" in pname and "입출금" not in pname:
                    ptype = "예금"
                else:
                    continue
                t = terms.get(str(MG_TERM)) if isinstance(terms, dict) else None
                rate = t.get("r") if isinstance(t, dict) else None
                if isinstance(rate, (int, float)) and rate > 0:
                    per_product.setdefault((pname, ptype), []).append((float(rate), g))
        if not per_product:
            raise RuntimeError(f"새마을금고 금리 데이터를 찾지 못함: {url}")
        for (pname, ptype), lst in per_product.items():
            lst.sort(key=lambda x: -x[0])
            for rate, g in lst[:MG_KEEP]:
                bank = clean_text(g.get("name"))
                if not bank.endswith("새마을금고"):
                    bank += "새마을금고"
                region = f"{g.get('province', '')} {g.get('district', '')}".strip()
                out.append(coop_row(
                    "새마을금고", institution=bank, product_name=pname, product_type=ptype,
                    term_months=MG_TERM, base_rate=None, max_rate=rate, join_way="",
                    channel_note=f"지역 금고({region}) · 기본/우대 구분 없음",
                    join_member=f"{region} 소재 금고 · 지역·회원 가입 조건 확인 필요",
                    spcl_cnd="표시금리의 기본/우대 구분 미공시",
                    etc_note="출처: 엠지이자(mgija.com) 비공식 집계 · 금고에 직접 확인",
                    restricted=True, source_url=url))
    return out


def load_previous(path: Path) -> tuple[list[dict[str, Any]], str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        rows = [d for d in data["deals"] if isinstance(d, dict)]
        return rows, str(data.get("updated_at", ""))
    except (OSError, ValueError, KeyError, TypeError):
        return [], ""


def carry_over(sector: str, rows: list[dict[str, Any]], updated_at: str,
               today: dt.date) -> list[dict[str, Any]]:
    """수집에 실패한 업권의 이전 행을 '이전 수집' 표시와 함께 반환."""
    kept = []
    for row in rows:
        # sector 필드가 없는 기존 데이터는 은행/저축은행뿐이다.
        row_sector = row.get("sector") or ("저축은행" if "저축은행" in row.get("institution", "") else "은행")
        if row_sector != sector:
            continue
        collected = row.get("collected_at") or updated_at
        try:
            if (today - dt.date.fromisoformat(collected)).days > STALE_DAYS:
                continue
        except ValueError:
            continue
        channel = re.sub(r" · 이전 수집 [0-9-]+$", "", row.get("channel", ""))
        kept.append({**row, "sector": sector, "collected_at": collected,
                     "channel": f"{channel} · 이전 수집 {collected}"})
    return kept


def rank_key(d: dict[str, Any]) -> tuple:
    """index.html과 같은 기준: 기본금리 미공시는 뒤. 그 안에서 제한 상품은 뒤, 세후 금리 내림차순."""
    rate = d["base_rate"] if d["base_rate"] is not None else d["max_rate"]
    return (d["base_rate"] is not None, not d["restricted"], rate * (1 - TAX_NORMAL), d["max_rate"], d["term_months"])


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    api_key = os.environ.get("FINLIFE_API_KEY", "").strip()

    out_env = os.environ.get("DEALS_OUT_PATH", "").strip()
    out_path = Path(out_env) if out_env else Path(__file__).resolve().parent.parent / "deals.json"

    def bank(code: str) -> list[dict[str, Any]]:
        if not api_key:
            raise RuntimeError("FINLIFE_API_KEY environment variable is not set")
        rows = fetch_sector_deals(api_key, code)
        if not rows:
            raise RuntimeError("조회 결과 0건")
        return rows

    collectors = [(name, lambda code=code: bank(code)) for name, code in BANK_SECTORS]
    collectors += [("신협", fetch_cu), ("NH농축협", fetch_nh), ("새마을금고", fetch_mg)]

    previous, previous_date = load_previous(out_path)
    today = dt.datetime.now(KST).date()
    all_deals: list[dict[str, Any]] = []
    status: dict[str, dict[str, Any]] = {}

    for name, collect in collectors:
        try:
            rows = collect()
            for row in rows:
                row["sector"] = name
                row["collected_at"] = today.isoformat()
                row.setdefault("product_type", "적금")
            status[name] = {"ok": True, "count": len(rows)}
            print(f"[info] {name}: {len(rows)}건 수집")
        except Exception as exc:  # 업권 하나의 실패가 전체를 멈추지 않게 한다
            rows = carry_over(name, previous, previous_date, today)
            status[name] = {"ok": False, "count": len(rows)}
            print(f"[error] {name} 실패: {type(exc).__name__}: {exc} (이전 데이터 {len(rows)}건 유지)", file=sys.stderr)
            if os.environ.get("GITHUB_ACTIONS"):
                print(f"::warning::{name} 수집 실패 - 이전 데이터 {len(rows)}건 유지")
        all_deals.extend(rows)

    if not any(s["ok"] for s in status.values()):
        print("[error] 모든 업권 수집 실패 - deals.json을 변경하지 않습니다.", file=sys.stderr)
        return 1

    all_deals.sort(key=rank_key, reverse=True)

    payload = {
        "updated_at": today.isoformat(),
        "sectors": status,
        "deals": all_deals,
    }

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(out_path)
    print(f"[done] Wrote {len(all_deals)} deals to {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
