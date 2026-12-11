"""OpenDART로 공모주 데이터 보강 (GitHub Actions에서 실행).

무엇을 하나
- 최근 증권신고서(지분증권) 목록에서 종목별 최신 접수번호(dart_rcp)를 찾고
- 증권신고서 주요정보(estkRs)로 청약기일·납입기일(=환불일)·확정 공모가를 확인하고
- 증권신고서 원문(document.xml)에서 상장예정주식수, 기관 청약수수료, 수요예측 기간을 읽어
- data/ipo.json의 빈칸을 채우고, DART와 다른 청약·환불 일정은 DART 기준으로 고칩니다.

환경변수
- DART_API_KEY (필수): OpenDART 인증키. GitHub 저장소 Secret으로 넣습니다.
- DRY_RUN=true 이면 파일을 쓰지 않고 바뀔 내용만 출력합니다.
"""
from __future__ import annotations

import datetime as dt
import io
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data" / "ipo.json"
META = ROOT / "data" / "meta.json"
ALIASES = ROOT / "data" / "dart_aliases.json"  # {"우리 이름": "DART 회사명"} 수동 보정용(선택)
API = "https://opendart.fss.or.kr/api/"
KEY = os.environ.get("DART_API_KEY", "").strip()
DRY = os.environ.get("DRY_RUN", "").lower() in ("1", "true", "yes")
KST = dt.timezone(dt.timedelta(hours=9))
ORDER = ["name", "market", "type", "demand_start", "demand_end", "sub_start", "sub_end", "refund", "listing",
         "band_low", "band_high", "price_final", "underwriter", "inst_fee", "dart_rcp", "listed_shares", "offer_shares", "note", "doc_checked", "listing_docs", "withdrawn", "listing_src", "corp_code", "listing_probe", "offer_rcp"]
log_lines: list[str] = []
SKIP = ""
AUDIT = ROOT / "data" / "dart_audit.json"


def log(s: str) -> None:
    print(s)
    log_lines.append(s)


def call(path: str, **params) -> bytes:
    params["crtfc_key"] = KEY
    url = API + path + "?" + urllib.parse.urlencode(params)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=30) as r:
                body = r.read()
            time.sleep(0.3)  # 천천히
            return body
        except Exception as e:  # noqa: BLE001
            log(f"  ! {path} 재시도 {attempt + 1}: {e}")
            time.sleep(2 + attempt * 2)
    raise RuntimeError(f"OpenDART 호출 실패: {path}")


def call_json(path: str, **params) -> dict:
    d = json.loads(call(path, **params).decode("utf-8"))
    st = d.get("status")
    if st not in ("000", "013"):  # 013 = 데이터 없음
        raise RuntimeError(f"OpenDART {path} 오류 {st}: {d.get('message')}")
    return d


# ---------- 이름 맞추기 ----------
def norm(s: str) -> str:
    s = re.sub(r"\(주\)|㈜|주식회사|\s|·", "", s or "")
    s = s.replace("기업인수목적", "스팩")
    for a, b in (("에스케이", "SK"), ("엔에이치", "NH"), ("케이비", "KB"), ("아이비케이", "IBK"), ("비엔케이", "BNK")):
        s = s.replace(a, b)
    s = re.sub(r"제(\d+)호", r"\1호", s)
    s = s.replace("증권", "").replace("투자증권", "투자").upper()
    if "스팩" in s:  # 스팩은 '스폰서+스팩+N호' 형태로 통일
        m = re.search(r"(\d+)호", s)
        if m:
            sponsor = s.replace("스팩", "").replace(m.group(0), "")
            s = f"{sponsor}스팩{m.group(1)}호"
    return s


# ---------- 날짜/숫자 파싱 ----------
DATE_RE = re.compile(r"(\d{4})\s*[년.\-/]\s*(\d{1,2})\s*[월.\-/]\s*(\d{1,2})")


def dates_in(s: str) -> list[str]:
    out = []
    for y, m, d in DATE_RE.findall(s or ""):
        try:
            out.append(dt.date(int(y), int(m), int(d)).isoformat())
        except ValueError:
            pass
    return out


def to_int(s) -> int | None:
    if s is None:
        return None
    t = re.sub(r"[^\d]", "", str(s))
    return int(t) if t else None


# ---------- 원문 ----------
def document_text(rcept_no: str) -> str:
    raw = call("document.xml", rcept_no=rcept_no)
    try:
        z = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile:
        log(f"  ! 원문 zip 아님 ({rcept_no}): {raw[:120]!r}")
        return ""
    names = sorted(z.namelist(), key=lambda n: (not n.startswith(rcept_no), -z.getinfo(n).file_size))
    texts = []
    for n in names[:3]:
        b = z.read(n)
        for enc in ("utf-8", "cp949", "euc-kr"):
            try:
                t = b.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        else:
            t = b.decode("utf-8", "ignore")
        t = re.sub(r"<[^>]+>", " ", t)
        t = t.replace("&nbsp;", " ").replace("&amp;", "&")
        texts.append(re.sub(r"\s+", " ", t))
    return " ".join(texts)


def parse_doc(t: str) -> dict:
    out = {}
    m = re.search(r"상장\s*예정\s*주식\s*수[^0-9]{0,40}([\d,]{6,})\s*주", t)
    if m:
        out["listed_shares"] = int(m.group(1).replace(",", ""))
    if re.search(r"기관투자자[^.]{0,30}(대상으로 한|에 대한)?\s*청약\s*수수료[는은]?\s*(없|부과하지)", t):
        out["inst_fee"] = "없음"
    else:
        for m2 in re.finditer(r"청약\s*수수료", t):
            ctx = t[max(0, m2.start() - 120): m2.end() + 20]
            if "기관" in ctx and re.search(r"배정\s*된?\s*금액의\s*[\d.]+\s*%", ctx):
                out["inst_fee"] = "있음"
                break
    m = re.search(r"(?:매매\s*개시|신규\s*상장|상장)\s*(?:예정)?\s*일[^0-9]{0,20}(\d{4}\s*년\s*\d{1,2}\s*월\s*\d{1,2}\s*일|\d{4}\.\s*\d{1,2}\.\s*\d{1,2})", t)
    if m and dates_in(m.group(1).replace(".", "-")):
        out["listing"] = dates_in(m.group(1).replace(".", "-"))[0]
    # 정정신고서 표: '수요예측일 (정정 전) A ~ B (정정 후) C ~ D' → 정정 후 날짜 사용
    D_ = r"(\d{4}\s*년\s*\d{1,2}\s*월\s*\d{1,2}\s*일)(?:\s*\([^)]{1,3}\))?"
    pair = re.compile(r"수요\s*예측\s*(?:일|기간|일정)\s*" + D_ + r"\s*~\s*" + D_ + r"(?:\s*" + D_ + r"\s*~\s*" + D_ + r")?")
    # '수요예측 예정일은 2026년 11월 27일(금) ~ 12월 03일(목)입니다' 형태 (끝 날짜에 연도 없을 수 있음)
    m2 = re.search(r"수요\s*예측\s*(?:예정)?\s*(?:일|기간|일정)\s*(?:은|는)?\s*" + D_ + r"\s*~\s*((?:\d{4}\s*년\s*)?\d{1,2}\s*월\s*\d{1,2}\s*일)", t)
    if m2:
        da = dates_in(m2.group(1))
        e_txt = m2.group(2) if re.match(r"\d{4}", m2.group(2)) else f"{da[0][:4] if da else ''}년 {m2.group(2)}"
        db = dates_in(e_txt)
        if da and db and da[0] <= db[0]:
            out["demand_start"], out["demand_end"] = da[0], db[0]
    m = pair.search(t)
    if m:
        g = m.groups()
        a1, b1 = (g[2], g[3]) if g[2] else (g[0], g[1])
        da, db = dates_in(a1), dates_in(b1)
        if da and db and da[0] <= db[0]:
            out["demand_start"], out["demand_end"] = da[0], db[0]
            m = None
    if "demand_start" in out:
        pass
    else:
        m = re.search(r"수요예측[^.]{0,300}?접수\s*기간[^0-9]{0,15}(\d{4}\s*년\s*\d{1,2}\s*월\s*\d{1,2}\s*일)[^~]{0,30}~\s*((?:\d{4}\s*년\s*)?\d{1,2}\s*월\s*\d{1,2}\s*일)", t)
    if m:
        a = dates_in(m.group(1))
        y = a[0][:4] if a else None
        b_txt = m.group(2) if re.match(r"\d{4}", m.group(2)) else f"{y}년 {m.group(2)}"
        b = dates_in(b_txt)
        if a and b and a[0] <= b[0]:
            out["demand_start"], out["demand_end"] = a[0], b[0]
    return out


def listing_ok(listing: str | None, sub_end: str | None) -> bool:
    """원문에서 읽은 상장일은 청약 마감 뒤 1~30일 사이일 때만 믿음 (다른 회사·과거 상장일 방지)."""
    if not listing or not sub_end:
        return False
    d = (dt.date.fromisoformat(listing) - dt.date.fromisoformat(sub_end)).days
    return 1 <= d <= 30


def find_listing(t: str, sub_end: str | None, refund: str | None = None) -> str | None:
    """'상장(예정)일'/'매매개시(예정)일' 바로 뒤 40자 안의 날짜만. 평일이고, 환불일 다음 날 이후, 청약 마감 30일 안."""
    if not sub_end:
        return None
    year = sub_end[:4]
    for m in re.finditer(r"(?:상장|매매\s*개시)\s*(?:예정)?\s*일(?!정)", t):
        w = t[m.end(): m.end() + 40]
        cands = dates_in(w)
        for mo, dd in re.findall(r"(?<!\d)(\d{1,2})\s*월\s*(\d{1,2})\s*일", w):
            try:
                cands.append(dt.date(int(year), int(mo), int(dd)).isoformat())
            except ValueError:
                pass
        for c in cands[:1]:  # 키워드 바로 뒤 첫 날짜만 인정
            d = dt.date.fromisoformat(c)
            if listing_ok(c, sub_end) and d.weekday() < 5 and (not refund or c > refund):
                return c
    return None


def display_name(corp_name: str) -> str:
    n = re.sub(r"\(주\)|㈜|주식회사", "", corp_name).strip()
    m = re.search(r"제?(\d+)호\s*기업인수목적", n)
    if m:
        sponsor = n[: m.start()].replace("에스케이", "SK").replace("엔에이치", "NH").replace("케이비", "KB").replace("아이비케이", "IBK")
        sponsor = re.sub(r"(증권|투자증권)$", "", sponsor)
        return f"{sponsor}스팩{m.group(1)}호"
    return n


def build_new(latest: dict, fs: list[dict], bgn: str, end: str, today: dt.date) -> dict | None:
    e = call_json("estkRs.json", corp_code=latest["corp_code"], bgn_de=bgn, end_de=end)
    groups = {g.get("title", ""): g.get("list") or [] for g in (e.get("group") or [])}
    gen = sorted(groups.get("일반사항", []), key=lambda x: x.get("rcept_no", ""), reverse=True)
    global SKIP
    if not gen:
        SKIP = "청약 일정 정보 없음(estkRs)"
        return None
    sbd = dates_in(gen[0].get("sbd", ""))
    pym = dates_in(gen[0].get("pymd", ""))
    if len(sbd) < 1 or sbd[-1] < (today - dt.timedelta(days=21)).isoformat():
        SKIP = f"청약 종료 3주 경과({sbd[-1] if sbd else '일정 없음'})"
        return None  # 일정 없음 또는 이미 지난 공모
    kinds = sorted(groups.get("증권의종류", []), key=lambda x: x.get("rcept_no", ""), reverse=True)
    k0 = kinds[0] if kinds else {}
    uw = []
    for u in sorted(groups.get("인수인정보", []), key=lambda x: x.get("rcept_no", ""), reverse=True):
        if u.get("rcept_no") != (gen[0].get("rcept_no")):
            continue
        nm = (u.get("actnmn") or "").strip().strip("-").strip()
        if nm and nm not in uw and ("대표" in (u.get("actsen") or "") or not uw):
            uw.append(nm)
    cands = [f for f in fs if "지분증권" in f.get("report_nm", "") and not any(x in f.get("report_nm", "") for x in ("발행조건확정", "첨부정정", "철회"))]
    body = cands[0] if cands else latest
    txt = document_text(body["rcept_no"])
    if "상장" not in txt:
        SKIP = "상장 목적 공모 아님(원문에 상장 언급 없음)"
        return None  # 상장 목적 공모가 아님
    info = parse_doc(txt)
    spac = "기업인수목적" in latest["corp_name"]
    band_low = band_high = None
    m = re.search(r"희망\s*공모\s*가(?:액|격)?[^0-9]{0,40}([\d,]{3,})\s*원?\s*[~∼\-]\s*([\d,]{3,})\s*원", txt)
    if m:
        band_low, band_high = to_int(m.group(1)), to_int(m.group(2))
    price = to_int(k0.get("slprc"))
    if spac:
        band_low = band_high = price or 2000
    final = price if ("발행조건확정" in latest.get("report_nm", "") or spac) else None
    kosdaq, kospi = txt.count("코스닥시장"), txt.count("유가증권시장")
    return {
        "name": display_name(latest["corp_name"]), "market": "코스피" if kospi > kosdaq else "코스닥",
        "type": "스팩" if spac else "일반",
        "demand_start": info.get("demand_start"), "demand_end": info.get("demand_end"),
        "sub_start": sbd[0], "sub_end": sbd[-1], "refund": pym[0] if pym else None, "listing": info.get("listing") if listing_ok(info.get("listing"), sbd[-1]) else None,
        "band_low": band_low, "band_high": band_high, "price_final": final,
        "underwriter": ", ".join(uw[:3]) or None, "inst_fee": info.get("inst_fee"),
        "dart_rcp": latest["rcept_no"], "listed_shares": info.get("listed_shares"),
        "offer_shares": to_int(k0.get("stkcnt")), "note": "DART 자동 추가",
    }


def main() -> int:
    if not KEY:
        log("DART_API_KEY 가 없습니다. 저장소 Settings → Secrets 에 등록하세요.")
        return 1
    rows = json.loads(DATA.read_text(encoding="utf-8"))
    aliases = json.loads(ALIASES.read_text(encoding="utf-8")) if ALIASES.exists() else {}
    today = dt.datetime.now(KST).date()
    bgn = (today - dt.timedelta(days=89)).strftime("%Y%m%d")
    end = today.strftime("%Y%m%d")

    # 1) 증권신고서(지분증권) 목록 — OpenDART는 한 번에 3개월까지라 최근 6개월을 두 번에 나눠 조회
    bgn_old = (today - dt.timedelta(days=179)).strftime("%Y%m%d")
    end_old = (today - dt.timedelta(days=90)).strftime("%Y%m%d")
    filings: dict[str, list[dict]] = {}
    for wb, we in ((bgn, end), (bgn_old, end_old)):
        for page in range(1, 200):  # 끝 페이지까지 전부 (예전엔 19쪽에서 끊겨 일부 종목이 빠졌음)
            d = call_json("list.json", bgn_de=wb, end_de=we, pblntf_ty="C", pblntf_detail_ty="C001", page_no=page, page_count=100)
            for it in d.get("list") or []:
                filings.setdefault(norm(it["corp_name"]), []).append(it)
            if page >= int(d.get("total_page") or 1):
                break
        log(f"  조회 {wb}~{we}: {page}쪽")
    log(f"증권신고서(지분증권) {sum(map(len, filings.values()))}건, 회사 {len(filings)}곳")

    changes: list[str] = []
    for r in rows:  # 말이 안 되는 상장일(청약 전이거나 30일 넘게 뒤) 정리
        if r.get("listing") and r.get("sub_end") and (not listing_ok(r["listing"], r.get("sub_end"))
                                 or dt.date.fromisoformat(r["listing"]).weekday() >= 5
                                 or (r.get("refund") and r["listing"] <= r["refund"])):
            changes.append(f"- {r['name']}: 잘못된 상장일 {r['listing']} 삭제")
            log(changes[-1])
            r["listing"] = None
    for r in rows:
        name = r["name"]
        key = norm(aliases.get(name, name))
        fs = sorted(filings.get(key, []), key=lambda x: x["rcept_no"], reverse=True)
        if not fs:
            # 회사명이 바뀌었거나 표기가 다를 때: 회사코드 → 예전 접수번호 순으로 찾기
            for k2, f2 in filings.items():
                if (r.get("corp_code") and any(f["corp_code"] == r["corp_code"] for f in f2)) or \
                   (r.get("dart_rcp") and any(f["rcept_no"] == r["dart_rcp"] for f in f2)):
                    fs = sorted(f2, key=lambda x: x["rcept_no"], reverse=True)
                    log(f"  {name}: DART 회사명 '{fs[0]['corp_name']}'로 찾음")
                    break
        if fs and r.get("corp_code") != fs[0]["corp_code"]:
            r["corp_code"] = fs[0]["corp_code"]
        if not fs:
            sim = [k for k in filings if name[:2] in k or key[:2] in k][:5]
            log(f"- {name}: DART 목록에서 못 찾음 (norm={key}, 비슷한 이름: {sim})")
            continue
        latest = fs[0]
        corp = latest["corp_code"]
        upd: dict = {}
        if False and "철회" in latest.get("report_nm", ""):  # 아래 '공모 철회' 확인으로 대체
            upd["note"] = ((r.get("note") or "") + "; " if r.get("note") else "") + "공모 철회(DART)"
        if r.get("dart_rcp") != latest["rcept_no"]:
            upd["dart_rcp"] = latest["rcept_no"]

        # 2) 증권신고서 주요정보: 청약기일, 납입기일, 모집가액
        try:
            e = call_json("estkRs.json", corp_code=corp, bgn_de=bgn, end_de=end)
            if not any(g.get("title") == "일반사항" and g.get("list") for g in (e.get("group") or [])):
                e2 = call_json("estkRs.json", corp_code=corp, bgn_de=bgn_old, end_de=end_old)
                if e2.get("group"):
                    e = {"group": (e.get("group") or []) + e2["group"]}
        except Exception as ex:  # noqa: BLE001
            log(f"- {name}: estkRs 실패 {ex}")
            e = {}
        groups = {g.get("title", ""): g.get("list") or [] for g in (e.get("group") or [])}
        gen = sorted(groups.get("일반사항", []), key=lambda x: x.get("rcept_no", ""), reverse=True)
        if gen:
            g0 = gen[0]
            sbd = dates_in(g0.get("sbd", ""))
            pym = dates_in(g0.get("pymd", ""))
            if len(sbd) >= 2 and (sbd[0], sbd[-1]) != (r.get("sub_start"), r.get("sub_end")):
                upd["sub_start"], upd["sub_end"] = sbd[0], sbd[-1]
                upd["note"] = ((upd.get("note") or r.get("note") or "") + "; " if (upd.get("note") or r.get("note")) else "") + \
                    f"일정 정정({r.get('sub_start')}~{r.get('sub_end')}→{sbd[0]}~{sbd[-1]}, DART)"
            if pym and pym[0] != r.get("refund"):
                upd["refund"] = pym[0]
        kinds_all = sorted(groups.get("증권의종류", []), key=lambda x: x.get("rcept_no", ""), reverse=True)
        if kinds_all:
            oc = to_int(kinds_all[0].get("stkcnt"))
            krcp = kinds_all[0].get("rcept_no") or ""
            # 더 최신 신고서 기준으로 이미 고친 값(offer_rcp)이 있으면 옛 신고서 값으로 되돌리지 않음
            if oc and oc != r.get("offer_shares") and krcp > (r.get("offer_rcp") or ""):
                upd["offer_shares"] = oc
                upd["offer_rcp"] = krcp
        conf = next((f for f in fs if "발행조건확정" in f.get("report_nm", "")), None)
        if conf and r.get("price_final") is None:
            k = next((x for x in groups.get("증권의종류", []) if x.get("rcept_no") == conf["rcept_no"]), None)
            p = to_int(k.get("slprc")) if k else None
            if p and (r.get("band_low") is None or 0.5 * r["band_low"] <= p <= 1.5 * (r.get("band_high") or p)):
                upd["price_final"] = p
            elif not p:
                # API에 아직 안 잡히면 발행조건확정 원문에서 직접 읽음
                t = document_text(conf["rcept_no"])
                m = re.search(r"(?:확정\s*공모\s*가(?:액|격)?|1\s*주당\s*(?:모집|공모)\s*가(?:액|격)?)[^0-9]{0,40}([\d,]{4,})\s*원", t)
                p = to_int(m.group(1)) if m else None
                if p and (r.get("band_low") is None or 0.5 * r["band_low"] <= p <= 1.5 * (r.get("band_high") or p)):
                    upd["price_final"] = p
                else:
                    log(f"  ! {name}: 발행조건확정({conf['rcept_no']}) 있는데 확정가를 못 읽음 (원문 후보 {p})")

        # 3) 원문: 상장예정주식수, 기관 청약수수료, 수요예측 기간 (발행조건확정 제외한 최신 신고서)
        body0 = next((f for f in fs if not any(x in f.get("report_nm", "") for x in ("발행조건확정", "실적보고서", "철회"))), latest)
        upcoming = bool(r.get("sub_start")) and (upd.get("sub_start") or r["sub_start"]) >= today.isoformat()
        need_doc = upcoming or r.get("listed_shares") is None or r.get("inst_fee") is None or r.get("demand_start") is None
        if r.get("doc_checked") == body0["rcept_no"]:
            need_doc = False  # 같은 원문은 이미 읽었음 (새 정정신고서가 올라오면 다시 읽음)
        if need_doc:
            upd["doc_checked"] = body0["rcept_no"]
            _txt = document_text(body0["rcept_no"])
            _txt = document_text(body0["rcept_no"])
            info = parse_doc(_txt)
            for k in ("listed_shares", "inst_fee"):
                if r.get(k) is None and info.get(k) is not None:
                    upd[k] = info[k]
            # 수요예측 일정: 비어 있거나, 청약 전인데 정정신고서에서 날짜가 바뀌었으면 교체
            ds, de = info.get("demand_start"), info.get("demand_end")
            new_sub = upd.get("sub_start") or r.get("sub_start")
            if ds and de and (not new_sub or de < new_sub):  # 스팩도 수요예측 함
                if r.get("demand_start") is None or (upcoming and (ds, de) != (r.get("demand_start"), r.get("demand_end"))):
                    if r.get("demand_start"):
                        log(f"  {name}: 수요예측 {r.get('demand_start')}~{r.get('demand_end')} → {ds}~{de} (DART {body0['rcept_no']})")
                    upd["demand_start"], upd["demand_end"] = ds, de

        # 공모 철회: 청약 전·중인 종목은 회사 공시 목록에서 '철회' 신고서 확인
        if not r.get("withdrawn") and r.get("sub_end") and r["sub_end"] >= today.isoformat():
            try:
                allc = call_json("list.json", corp_code=corp, bgn_de=bgn, end_de=end, pblntf_ty="C", page_count=100).get("list") or []
            except Exception:  # noqa: BLE001
                allc = []
            wd = next((f for f in allc if "철회" in f.get("report_nm", "")), None)
            if wd:
                upd["withdrawn"] = True
                upd["note"] = ((r.get("note") or "") + "; " if r.get("note") else "") + f"공모 철회({wd['rcept_dt'][4:6]}/{wd['rcept_dt'][6:]}, DART)"
                upd["dart_rcp"] = wd["rcept_no"]
                log(f"  {name}: 공모 철회 확인 ({wd['report_nm']} {wd['rcept_no']})")
        # 기사로 넣은 상장일이 DART 원문 어디에 어떻게 적혀 있는지 기록 (읽기 규칙 보완용)
        if r.get("listing_src") == "news" and r.get("listing") and not r.get("listing_probe"):
            y, mo, dd = r["listing"].split("-")
            pat = re.compile(rf"{int(mo)}\s*월\s*0?{int(dd)}\s*일|{y}\.\s*{mo}\.\s*{dd}|{y}-{mo}-{dd}")
            for f in fs[:2]:
                t_ = document_text(f["rcept_no"])
                hits = [t_[max(0, m_.start() - 90): m_.end() + 20] for m_ in pat.finditer(t_)][:4]
                for h in hits:
                    log(f"  [상장일 문구 {name} {f['rcept_no']}] …{h}…")
            upd["listing_probe"] = True
        # 상장일: 비어 있으면 최근 신고서(발행조건확정·투자설명서 포함)를 새로 올라온 것만 읽어 찾음
        if (r.get("listing") is None or r.get("listing_src") in ("news", "user")) and r.get("sub_end") and r["sub_end"] >= (today - dt.timedelta(days=30)).isoformat():
            seen = list(r.get("listing_docs") or [])
            # 상장일은 납입 뒤 올라오는 '증권발행실적보고서'에 '상장일(매매개시일)'로 확정 기재됨 → 회사 전체 공시에서 찾아 먼저 읽음
            cand = list(fs[:3])
            if r.get("refund") and r["refund"] <= today.isoformat():
                try:
                    allc = call_json("list.json", corp_code=corp, bgn_de=bgn, end_de=end, pblntf_ty="C", page_count=100).get("list") or []
                    cand = [f for f in allc if "실적보고서" in f.get("report_nm", "")][:2] + cand
                except Exception:  # noqa: BLE001
                    pass
            for f in cand:
                if f["rcept_no"] in seen:
                    continue
                seen.append(f["rcept_no"])
                L = find_listing(document_text(f["rcept_no"]), r["sub_end"], r.get("refund"))
                if L:
                    if r.get("listing_src") in ("news", "user") and L != r.get("listing"):
                        log(f"  {name}: 기사 상장일 {r.get('listing')} → DART {L}로 교체")
                    upd["listing"] = L
                    upd["listing_src"] = "dart"
                    log(f"  {name}: 상장일 {L} ({f['report_nm']} {f['rcept_no']})")
                    break
            if seen != (r.get("listing_docs") or []):
                upd["listing_docs"] = seen[-6:]
        if upd:
            r.update(upd)
            changes.append(f"- {name}: " + ", ".join(f"{k}={v}" for k, v in upd.items()))
            log(changes[-1])
        else:
            log(f"- {name}: 변경 없음")

    # 4) 새 공모주 추가 + 대조표: 기간 안의 지분증권 신고서 전부를 캘린더와 맞춰 봄
    global SKIP
    known = {norm(aliases.get(r["name"], r["name"])): r["name"] for r in rows}
    audit: list[dict] = []
    nonequity = 0
    for key, fs in sorted(filings.items(), key=lambda kv: max(f["rcept_no"] for f in kv[1]), reverse=True):
        fs = sorted(fs, key=lambda x: x["rcept_no"], reverse=True)
        eq = [f for f in fs if "지분증권" in f.get("report_nm", "")]
        if not eq:
            nonequity += 1  # 은행·카드·캐피탈 등 채권/파생결합증권 신고서
            continue
        latest = fs[0]
        item = {"corp": latest["corp_name"], "cls": latest.get("corp_cls"), "rcp": eq[0]["rcept_no"],
                "report": eq[0]["report_nm"], "filings": len(eq)}
        if key in known:
            item.update(status="있음", detail=known[key])
        elif latest.get("corp_cls") in ("Y", "K", "N"):
            item.update(status="제외", detail="이미 상장된 회사의 유상증자 등")
        elif any("철회" in f.get("report_nm", "") for f in fs[:1]):
            item.update(status="제외", detail="공모 철회")
        else:
            SKIP = ""
            try:
                new = build_new(latest, fs, bgn, end, today)
            except Exception as ex:  # noqa: BLE001
                new, SKIP = None, f"확인 실패: {ex}"
            if new and new["band_low"] is None and not new["underwriter"]:
                new, SKIP = None, "공모가·주관사 없음(국내 공모주 아님)"
            if new:
                rows.append(new)
                known[key] = new["name"]
                changes.append(f"+ 새 종목 {new['name']}: 청약 {new['sub_start']}~{new['sub_end']}, 밴드 {new['band_low']}~{new['band_high']}, 주관 {new['underwriter']}")
                log(changes[-1])
                item.update(status="추가", detail=new["name"])
            else:
                item.update(status="제외", detail=SKIP or "알 수 없음")
        audit.append(item)
    cnt = {k: sum(1 for x in audit if x["status"] == k) for k in ("있음", "추가", "제외")}
    log(f"\n대조: 지분증권 신고서 {len(audit)}곳 = 캘린더에 있음 {cnt['있음']} + 새로 추가 {cnt['추가']} + 제외 {cnt['제외']} (채권·파생 신고서 {nonequity}곳 별도)")
    for x in audit:
        if x["status"] == "제외":
            log(f"  제외 {x['corp']} ({x['report']} {x['rcp']}): {x['detail']}")
    # 5) 빈칸 점검: 있어야 할 시점인데 비어 있는 값
    warns: list[dict] = []
    T = today.isoformat()
    def bdays_after(d: str, n: int) -> str:
        x = dt.date.fromisoformat(d)
        while n:
            x += dt.timedelta(days=1)
            if x.weekday() < 5:
                n -= 1
        return x.isoformat()
    for r in rows:
        nm = r["name"]
        if (r.get("listing") and r["listing"] < T) or r.get("withdrawn"):
            continue  # 이미 상장한 종목(확약 해제용)은 빈칸 점검 제외
        if r.get("type") != "스팩" and r.get("demand_end") and r.get("price_final") is None and T > bdays_after(r["demand_end"], 1):
            warns.append({"name": nm, "what": "확정 공모가", "why": f"수요예측 {r['demand_end']} 종료 후 1영업일 지남"})
        if r.get("sub_start") and r.get("listing") is None and T >= r["sub_start"]:
            warns.append({"name": nm, "what": "상장일", "why": f"청약 {r['sub_start']} 시작했는데 상장일 비어 있음"})
        for k, label in (("listed_shares", "상장주식수"), ("offer_shares", "공모주식수"), ("inst_fee", "기관 청약수수료"), ("underwriter", "주관사")):
            if not r.get(k):
                warns.append({"name": nm, "what": label, "why": "비어 있음"})
        if not r.get("demand_start") and r.get("sub_start") and r["sub_start"] > T:
            warns.append({"name": nm, "what": "수요예측 일정", "why": "비어 있음"})
    for w in warns:
        log(f"  확인 필요: {w['name']} {w['what']} ({w['why']})")
    on_cal = {norm(aliases.get(r["name"], r["name"])) for r in rows}
    not_on_dart = [r["name"] for r in rows if norm(aliases.get(r["name"], r["name"])) not in filings]
    if not_on_dart:
        log(f"  참고: 조회기간({bgn}~{end}) 밖이라 DART 목록에 안 보이는 캘린더 종목: {', '.join(not_on_dart)}")

    log(f"\n변경 {len(changes)}종목")
    if not DRY:
        now = dt.datetime.now(KST).replace(microsecond=0).isoformat()
        meta = json.loads(META.read_text(encoding="utf-8")) if META.exists() else {}
        meta["checked_at"] = now
        if changes:
            rows = [{k: r.get(k) for k in ORDER} | {k: v for k, v in r.items() if k not in ORDER} for r in rows]
            rows.sort(key=lambda x: x.get("sub_start") or "")
            DATA.write_text("[\n" + ",\n".join(json.dumps(x, ensure_ascii=False) for x in rows) + "\n]\n", encoding="utf-8")
            meta["updated_at"] = now
            log("data/ipo.json 저장함")
        META.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        (ROOT / "data" / "sync_log.txt").write_text("\n".join(log_lines) + "\n", encoding="utf-8")
        AUDIT.write_text(json.dumps({"checked_at": now, "from": bgn, "to": end, "nonequity": nonequity,
                                     "counts": cnt, "not_on_dart": not_on_dart, "warnings": warns, "items": audit},
                                    ensure_ascii=False, indent=0), encoding="utf-8")
    elif DRY:
        log("미리보기 모드라 파일은 바꾸지 않았습니다.")

    summ = os.environ.get("GITHUB_STEP_SUMMARY")
    if summ:
        with open(summ, "a", encoding="utf-8") as f:
            f.write("## DART 동기화" + (" (미리보기)" if DRY else "") + "\n\n```\n" + "\n".join(log_lines) + "\n```\n")
    return 0


def annotate(level: str) -> None:
    """Actions 주석으로 로그를 남김 (로그인 없이 공개 API로 읽을 수 있게)."""
    if os.environ.get("GITHUB_ACTIONS"):
        body = "\n".join(log_lines)[-60000:]
        body = body.replace("%", "%25").replace("\r", "").replace("\n", "%0A")
        print(f"::{level} title=DART 동기화 결과::{body}")


if __name__ == "__main__":
    try:
        code = main()
    except Exception as e:  # noqa: BLE001
        log(f"오류: {type(e).__name__}: {e}")
        # DART 서버 일시 장애·네트워크 문제는 다음 실행에서 자동 복구되므로 실패로 처리하지 않음 (실패 알림 메일 방지)
        code = 0 if "호출 실패" in str(e) or isinstance(e, (TimeoutError, ConnectionError, OSError)) else 1
        if code == 0:
            log("일시적인 DART 접속 문제라 이번 실행은 건너뜀 (다음 실행에서 다시 시도)")
    annotate("error" if code else ("warning" if any(l.startswith("오류") for l in log_lines) else "notice"))
    sys.exit(code)
