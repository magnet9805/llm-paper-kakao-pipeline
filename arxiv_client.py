"""
arXiv 요청 공통 창구 (API 검색, HTML/PDF 전문).

arXiv 이용 규칙(요청 사이 3초)을 한 곳에서 지키려고 모든 arxiv.org 요청을 여기로 모은다.
보강 수집(pool_supplement.py), 레퍼런스 메타데이터와 전문 수집(paper_prep.py, fulltext.py)이 같이 쓴다.
"""

import re
import threading
import time
import xml.etree.ElementTree as ET

import httpx

ARXIV_API = "https://export.arxiv.org/api/query"
ARXIV_INTERVAL = 3.0
HEADERS = {"User-Agent": "paper-pool-loader"}
_ATOM = "{http://www.w3.org/2005/Atom}"
_VERSION_SUFFIX = re.compile(r"v\d+$")

_lock = threading.Lock()
_last_call = 0.0


def arxiv_get(url: str, params: dict | None = None, attempts: int = 3) -> httpx.Response | None:
    """
    요청 사이 3초를 지키며 GET. 429/5xx/연결 오류는 다시 시도하고, 그 밖의 응답(200, 404 등)은
    그대로 돌려준다. 끝까지 실패하면 None.
    """
    global _last_call
    for attempt in range(attempts):
        with _lock:
            wait = ARXIV_INTERVAL - (time.monotonic() - _last_call)
            if wait > 0:
                time.sleep(wait)
            try:
                resp = httpx.get(url, params=params, headers=HEADERS, timeout=60, follow_redirects=True)
            except httpx.TransportError:
                resp = None
            finally:
                _last_call = time.monotonic()
        if resp is not None and resp.status_code != 429 and resp.status_code < 500:
            return resp
        time.sleep(ARXIV_INTERVAL * (attempt + 1))
    return None


def _clean(text: str) -> str:
    return " ".join(text.split())


def parse_feed(xml_text: str) -> list[dict]:
    """arXiv API Atom 응답 -> [{paper_id, title, abstract, categories, published_date}]"""
    papers = []
    for entry in ET.fromstring(xml_text).findall(f"{_ATOM}entry"):
        url = entry.findtext(f"{_ATOM}id") or ""
        if "/abs/" not in url:  # 잘못된 쿼리면 오류 설명이 entry 하나로 온다
            continue
        abstract = _clean(entry.findtext(f"{_ATOM}summary") or "")
        if not abstract:
            continue
        papers.append({
            # "http://arxiv.org/abs/2402.01528v4" -> "2402.01528" (풀의 paper_id 체계: 버전 없는 ID)
            "paper_id": _VERSION_SUFFIX.sub("", url.split("/abs/", 1)[1]),
            "title": _clean(entry.findtext(f"{_ATOM}title") or ""),
            "abstract": abstract,
            "categories": [c.get("term") for c in entry.findall(f"{_ATOM}category")],
            # published = v1 제출 시각 - 사전 적재(load_pool filter)의 versions[0].created와 같은 기준
            "published_date": (entry.findtext(f"{_ATOM}published") or "")[:10] or None,
        })
    return papers


def search(query: str, max_results: int, sort_by: str = "relevance") -> list[dict]:
    resp = arxiv_get(ARXIV_API, {
        "search_query": query, "start": 0, "max_results": max_results, "sortBy": sort_by,
    })
    if resp is None:
        raise RuntimeError(f"arXiv API 요청 반복 실패: {query}")
    resp.raise_for_status()
    return parse_feed(resp.text)


def fetch_by_ids(paper_ids: list[str], batch: int = 100) -> list[dict]:
    """arXiv ID 목록 -> 메타데이터. 없는 ID는 결과에서 빠진다."""
    papers = []
    for i in range(0, len(paper_ids), batch):
        chunk = paper_ids[i:i + batch]
        resp = arxiv_get(ARXIV_API, {"id_list": ",".join(chunk), "max_results": len(chunk)})
        if resp is None:
            raise RuntimeError("arXiv API id_list 요청 반복 실패")
        resp.raise_for_status()
        papers.extend(parse_feed(resp.text))
    return papers
