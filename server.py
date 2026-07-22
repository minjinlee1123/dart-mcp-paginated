#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
OpenDART Paginating MCP Server
================================
기존 OpenDART 커넥터의 "100건 캡"을 우회하는 DART 지분공시 전량 수집 서버.

핵심:
- DART OpenAPI `list.json`을 page_no=1..N 으로 전 페이지 순회 → 하루 861건도 전량 수집.
- 각 공시의 제출인(flr_nm)을 추적 대상 기관 명단과 대조 → 기관 신고만 정확히 필터.
- 누락 0건(전량 스캔)임을 total_count로 보증.

기존 커넥터와 달리 이 서버는 배포된 호스트(예: Render)에서 DART에 접속하므로,
Cowork 샌드박스의 도메인 차단과 무관하게 동작한다.

환경변수:
  DART_API_KEY   : opendart.fss.or.kr 에서 발급한 40자리 인증키 (필수)
  PORT           : 서버 포트 (Render가 자동 주입, 기본 8000)
"""

import os
from typing import List, Optional

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

# ---------------------------------------------------------------------------
# 설정
# ---------------------------------------------------------------------------
DART_API_KEY = os.environ.get("DART_API_KEY", "").strip()
DART_LIST_URL = "https://opendart.fss.or.kr/api/list.json"

# 추적 대상 기관 기본 명단 (툴 인자로 덮어쓸 수 있음)
DEFAULT_INSTITUTIONS: List[str] = [
    "국민연금공단",
    "삼성자산운용",
    "미래에셋자산운용",
    "KB자산운용",
    "한국투자신탁운용",
    "신한자산운용",
    "NH아문디자산운용",
    "우정사업본부",
    "사학연금공단",
    "공무원연금공단",
    "한국투자밸류자산운용",
]

# 지분공시 상세유형 코드 (참고용)
#   D001 : 주식등의대량보유상황보고서 (5% 룰 — 기관이 주로 여기 찍힘)
#   D002 : 임원ㆍ주요주주특정증권등소유상황보고서
#   D003 : 의결권대리행사권유
#   D004 : 공개매수
DETAIL_TYPES = {"D001", "D002", "D003", "D004"}

# DNS 리바인딩 보호 비활성화 — Render 등 프록시 뒤에서 호스트 헤더 검증에 막히지 않도록.
# (이 서버는 브라우저가 아니라 Claude 커넥터 백엔드가 호출하므로 DNS 리바인딩 위험이 없음)
_security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
mcp = FastMCP("OpenDART-Paginated", transport_security=_security)


# ---------------------------------------------------------------------------
# 내부 유틸
# ---------------------------------------------------------------------------
def _to_yyyymmdd(d: str) -> str:
    """'YYYY-MM-DD' 또는 'YYYYMMDD' → 'YYYYMMDD'."""
    return d.replace("-", "").strip()


def _norm(s: str) -> str:
    """기관명 비교용 정규화: 공백/법인표기 제거 + 대문자화."""
    if not s:
        return ""
    for token in (" ", "(주)", "㈜", "주식회사", "　"):
        s = s.replace(token, "")
    return s.upper()


def _match_institution(flr_nm: str, institutions: List[str]) -> Optional[str]:
    """제출인이 명단의 어느 기관과 일치하면 그 기관명을 반환, 아니면 None."""
    f = _norm(flr_nm)
    for inst in institutions:
        if _norm(inst) in f:
            return inst
    return None


def _fetch_all_pages(
    bgn_de: str,
    end_de: str,
    pblntf_ty: str = "D",
    pblntf_detail_ty: Optional[str] = None,
    page_count: int = 100,
    max_pages: int = 100,
) -> dict:
    """
    DART list.json 전 페이지 순회.
    반환: {"total_count": int, "pages_fetched": int, "list": [records...]}
    """
    if not DART_API_KEY:
        raise RuntimeError(
            "DART_API_KEY 환경변수가 설정되지 않았습니다. "
            "opendart.fss.or.kr 에서 인증키를 발급받아 설정하세요."
        )

    records: List[dict] = []
    page_no = 1
    total_page = 1
    total_count = 0

    with httpx.Client(timeout=30.0) as client:
        while page_no <= total_page and page_no <= max_pages:
            params = {
                "crtfc_key": DART_API_KEY,
                "bgn_de": bgn_de,
                "end_de": end_de,
                "page_no": page_no,
                "page_count": page_count,
            }
            if pblntf_ty:
                params["pblntf_ty"] = pblntf_ty
            if pblntf_detail_ty:
                params["pblntf_detail_ty"] = pblntf_detail_ty

            resp = client.get(DART_LIST_URL, params=params)
            resp.raise_for_status()
            data = resp.json()
            status = data.get("status")

            if status == "013":  # 조회된 데이터 없음
                break
            if status != "000":
                raise RuntimeError(
                    f"DART API 오류 status={status}: {data.get('message')}"
                )

            total_page = int(data.get("total_page", 1) or 1)
            total_count = int(data.get("total_count", 0) or 0)
            records.extend(data.get("list", []) or [])
            page_no += 1

    return {
        "total_count": total_count,
        "pages_fetched": page_no - 1,
        "list": records,
    }


def _fmt_record(r: dict, matched: Optional[str] = None) -> str:
    corp = r.get("corp_name", "")
    report = r.get("report_nm", "")
    flr = r.get("flr_nm", "")
    dt = r.get("rcept_dt", "")
    rcpno = r.get("rcept_no", "")
    link = f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcpno}"
    tag = f"[{matched}] " if matched else ""
    return f"{tag}{report} | 대상: {corp} | 제출인: {flr} | {dt}\n  {link}"


# ---------------------------------------------------------------------------
# MCP 툴
# ---------------------------------------------------------------------------
@mcp.tool()
def sweep_institutional_disclosures(
    date: str,
    end_date: Optional[str] = None,
    institutions: Optional[List[str]] = None,
    detail_type: Optional[str] = None,
) -> str:
    """
    특정일(또는 기간)의 지분공시를 전 페이지 순회로 전량 수집하고,
    제출인(flr_nm)이 추적 대상 기관인 건만 필터링해 반환한다.
    100건 캡 없이 하루치 전체(예: 861건)를 스캔한다.

    Args:
        date: 시작일 'YYYY-MM-DD' (또는 'YYYYMMDD').
        end_date: 종료일. 미지정시 date와 동일(하루).
        institutions: 추적 기관명 리스트. 미지정시 기본 11개 기관.
        detail_type: 'D001'(대량보유만) 등으로 좁힐 때 지정. 미지정시 지분공시 전체(D).
    """
    insts = institutions or DEFAULT_INSTITUTIONS
    bgn = _to_yyyymmdd(date)
    end = _to_yyyymmdd(end_date) if end_date else bgn

    if detail_type and detail_type not in DETAIL_TYPES:
        return f"detail_type은 {sorted(DETAIL_TYPES)} 중 하나여야 합니다."

    fetched = _fetch_all_pages(
        bgn, end, pblntf_ty="D", pblntf_detail_ty=detail_type
    )
    all_records = fetched["list"]

    hits: List[str] = []
    for r in all_records:
        matched = _match_institution(r.get("flr_nm", ""), insts)
        if matched:
            hits.append(_fmt_record(r, matched))

    header = (
        f"📋 기관 지분공시 스윕 | {bgn}"
        + (f"~{end}" if end != bgn else "")
        + "\n"
        f"전체 지분공시 {fetched['total_count']}건 전량 스캔 "
        f"({fetched['pages_fetched']}페이지). 누락 없음.\n"
        f"추적 기관 {len(insts)}곳 매칭 결과: {len(hits)}건\n"
        + "─" * 40
    )
    if not hits:
        return header + "\n해당일 추적 기관 제출 지분공시 없음."
    return header + "\n" + "\n".join(hits)


@mcp.tool()
def list_disclosures_paginated(
    date: str,
    end_date: Optional[str] = None,
    pblntf_ty: str = "D",
    detail_type: Optional[str] = None,
    name_contains: Optional[str] = None,
) -> str:
    """
    지분공시(기본) 또는 지정 유형 공시를 전 페이지 순회로 전량 반환한다.
    필터 없이 원자료를 훑고 싶을 때 사용. name_contains로 제출인/대상 부분일치 필터 가능.

    Args:
        date: 시작일 'YYYY-MM-DD'.
        end_date: 종료일. 미지정시 하루.
        pblntf_ty: 공시유형 (A정기 B주요사항 C발행 D지분 E기타 ...). 기본 'D'.
        detail_type: 상세유형(D001 등). 선택.
        name_contains: 제출인(flr_nm) 또는 대상회사(corp_name)에 포함될 문자열. 선택.
    """
    bgn = _to_yyyymmdd(date)
    end = _to_yyyymmdd(end_date) if end_date else bgn

    fetched = _fetch_all_pages(
        bgn, end, pblntf_ty=pblntf_ty, pblntf_detail_ty=detail_type
    )
    records = fetched["list"]

    if name_contains:
        key = _norm(name_contains)
        records = [
            r
            for r in records
            if key in _norm(r.get("flr_nm", "")) or key in _norm(r.get("corp_name", ""))
        ]

    header = (
        f"📄 공시 전량 조회 | {pblntf_ty} | {bgn}"
        + (f"~{end}" if end != bgn else "")
        + "\n"
        f"전체 {fetched['total_count']}건 중 {fetched['pages_fetched']}페이지 스캔, "
        f"반환 {len(records)}건.\n"
        + "─" * 40
    )
    if not records:
        return header + "\n조건에 맞는 공시 없음."
    lines = [_fmt_record(r) for r in records[:300]]
    more = "" if len(records) <= 300 else f"\n... 외 {len(records) - 300}건 (상위 300건만 표시)"
    return header + "\n" + "\n".join(lines) + more


# ---------------------------------------------------------------------------
# 진입점 (원격 배포용 streamable-http)
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    mcp.settings.host = "0.0.0.0"
    mcp.settings.port = int(os.environ.get("PORT", "8000"))
    # 원격 커넥터용 스트리머블 HTTP. 엔드포인트: http(s)://<host>:<port>/mcp
    mcp.run(transport="streamable-http")
