"""
키워드 등록 시 공용 풀 보강 수집 (로드맵 7-2-c).

사용자가 관심 키워드를 등록하면(server.py의 그룹 생성 / 키워드 추가 API) 응답을 돌려준 뒤 백그라운드에서
request_supplement()가 돈다:

  1. 판단: 키워드마다 별칭 사전에 없거나(normalize_keywords -> []) 풀 논문이 50편 미만이면
     (count_by_keywords < POOL_MIN_PAPERS_PER_KEYWORD) 보강 대상. 최근 30일 안에 이미 보강했거나
     처리 중인 키워드는 뺀다 (pool_supplements 테이블).
  2. 수집: arXiv API에서 제목/초록에 그 표현이 들어간 논문을 관련도순 100편 가져와,
     CS/AI 카테고리이고 풀에 없는 논문만 남긴다.
  3. 키워드 연결: 새 논문을 OpenAlex에서 조회해 키워드를 붙인다 (처음 보는 키워드는 별칭 사전에도 추가).
     OpenAlex에 아직 없는 논문(최근 논문)은 키워드 없이 적재한다 - 키워드 필터로는 안 걸리지만
     벡터/BM25 검색(필터 완화 단계)으로는 찾힌다.
  4. 적재: 제목+초록 메타데이터만 pool_papers에 넣는다(source='arxiv_api'). 임베딩은 하지 않는다 -
     pool_embeddings에 행이 없으므로 그대로 임베딩 대기열이 되고, 야간에 `embed_pool.py embed-queue`가 처리한다.

    uv run python pool_supplement.py request "keyword" ...   판단 -> 대기열 -> 바로 처리
    uv run python pool_supplement.py run                     대기열(pending)만 처리
    uv run python pool_supplement.py backfill                이미 등록된 사용자 키워드 전체를 request
    uv run python pool_supplement.py status
"""

import argparse
import logging
import re
import threading
import time
import xml.etree.ElementTree as ET
from datetime import timedelta

import httpx
from dotenv import load_dotenv

from db import get_connection
from load_pool import (
    BATCH,
    HEADERS,
    _clean,
    fetch_openalex_keywords,
    fetch_openalex_works,
    is_target_category,
)
from paper_pool import count_by_keywords, normalize_keywords
from pool_db import init_pool_db, keyword_alias_rows, normalize_keyword_text

log = logging.getLogger(__name__)

POOL_MIN_PAPERS_PER_KEYWORD = 50          # 키워드 1개당 이보다 적으면 보강 (CLAUDE.md 미결 사항, 잠정)
SUPPLEMENT_MAX_RESULTS = 100              # arXiv에서 한 키워드당 가져올 논문 수 (관련도순)
RESUPPLEMENT_AFTER = timedelta(days=30)   # 보강을 마친 키워드를 다시 보강하기까지의 기간
STALE_JOB = timedelta(hours=1)            # pending/running이 이보다 오래되면 서버가 죽은 걸로 보고 다시 처리

ARXIV_API = "https://export.arxiv.org/api/query"
ARXIV_INTERVAL = 3.0                      # arXiv API 이용 규칙: 요청 사이 3초
_ATOM = "{http://www.w3.org/2005/Atom}"
_VERSION_SUFFIX = re.compile(r"v\d+$")

_run_lock = threading.Lock()              # 한 프로세스 안에서는 작업자 하나만 (arXiv 3초 규칙 지키기)
_last_arxiv_call = 0.0


# ---------------------------------------------------------------- 1. 판단 + 대기열

def keywords_needing_supplement(texts: list[str]) -> list[tuple[str, str]]:
    """보강 대상 키워드의 [(정규화 텍스트, 원문)]. 정규화 결과가 같은 표현은 하나로 합친다."""
    by_norm: dict[str, str] = {}
    for t in texts:
        norm = normalize_keyword_text(t)
        if norm:
            by_norm.setdefault(norm, t.strip())
    if not by_norm:
        return []

    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT keyword_norm FROM pool_supplements
            WHERE keyword_norm = ANY(%s) AND (
                (status = 'done' AND finished_at > now() - %s)
                OR (status IN ('pending', 'running')
                    AND coalesce(started_at, requested_at) > now() - %s)
            )
            """,
            (list(by_norm), RESUPPLEMENT_AFTER, STALE_JOB),
        ).fetchall()
    recent = {r["keyword_norm"] for r in rows}

    remaining = {n: t for n, t in by_norm.items() if n not in recent}
    ids_of = normalize_keywords(list(remaining.values()))
    result = []
    for norm, text in remaining.items():
        ids = ids_of[text]
        if ids and count_by_keywords(ids) >= POOL_MIN_PAPERS_PER_KEYWORD:
            continue
        result.append((norm, text))
    return result


def enqueue(items: list[tuple[str, str]]) -> None:
    with get_connection() as conn:
        for norm, text in items:
            conn.execute(
                """
                INSERT INTO pool_supplements (keyword_norm, keyword_text, status)
                VALUES (%s, %s, 'pending')
                ON CONFLICT (keyword_norm) DO UPDATE SET
                    status = 'pending', requested_at = now(), started_at = NULL, finished_at = NULL,
                    fetched = NULL, added = NULL, error = NULL
                """,
                (norm, text),
            )


def request_supplement(texts: list[str]) -> None:
    """
    키워드 등록 API의 백그라운드 작업 진입점. 판단 -> 대기열 -> 처리까지 한 번에 하고,
    실패해도 예외를 밖으로 내보내지 않는다 (등록 자체는 이미 끝났으므로 로그만 남긴다).
    """
    try:
        items = keywords_needing_supplement(texts)
        if not items:
            return
        enqueue(items)
        log.info("보강 수집 대기열 추가: %s", [t for _, t in items])
        run_pending()
    except Exception:
        log.exception("보강 수집 실패: %s", texts)


# ---------------------------------------------------------------- 2. 처리

def _claim_job() -> dict | None:
    """pending 하나를 running으로 바꾸고 가져온다. 서버 프로세스가 여러 개여도 같은 작업을 두 번 잡지 않는다."""
    with get_connection() as conn:
        return conn.execute(
            """
            UPDATE pool_supplements SET status = 'running', started_at = now()
            WHERE keyword_norm = (
                SELECT keyword_norm FROM pool_supplements
                WHERE status = 'pending'
                   OR (status = 'running' AND started_at < now() - %s)
                ORDER BY requested_at
                FOR UPDATE SKIP LOCKED
                LIMIT 1
            )
            RETURNING keyword_norm, keyword_text
            """,
            (STALE_JOB,),
        ).fetchone()


def _finish_job(norm: str, status: str, fetched=None, added=None, error=None) -> None:
    with get_connection() as conn:
        conn.execute(
            """
            UPDATE pool_supplements
            SET status = %s, finished_at = now(), fetched = %s, added = %s, error = %s
            WHERE keyword_norm = %s
            """,
            (status, fetched, added, error, norm),
        )


def _has_pending() -> bool:
    with get_connection() as conn:
        return conn.execute(
            "SELECT EXISTS (SELECT 1 FROM pool_supplements WHERE status = 'pending') AS x"
        ).fetchone()["x"]


def run_pending() -> int:
    """대기열이 빌 때까지 처리하고 처리한 작업 수를 돌려준다."""
    done = 0
    while True:
        # 다른 스레드가 이미 처리 중이면 그쪽이 새 pending까지 이어서 처리한다 (아래 _has_pending 재확인).
        if not _run_lock.acquire(blocking=False):
            return done
        try:
            while job := _claim_job():
                norm, text = job["keyword_norm"], job["keyword_text"]
                try:
                    fetched, added = supplement_keyword(text)
                except Exception as e:
                    log.exception("보강 수집 실패: %s", text)
                    _finish_job(norm, "failed", error=f"{e.__class__.__name__}: {e}"[:500])
                else:
                    log.info("보강 수집 완료: %s - arXiv %d편 중 %d편 추가", text, fetched, added)
                    _finish_job(norm, "done", fetched=fetched, added=added)
                done += 1
        finally:
            _run_lock.release()
        # 잠금을 놓기 직전에 들어온 요청은 잠금을 못 잡고 돌아갔을 수 있으니 한 번 더 확인한다.
        if not _has_pending():
            return done


def supplement_keyword(text: str) -> tuple[int, int]:
    """키워드 하나를 보강 수집한다. 반환: (arXiv 검색 결과 수, 풀에 새로 들어간 논문 수)."""
    entries = search_arxiv(text)
    targets = [e for e in entries if any(is_target_category(c) for c in e["categories"])]
    with get_connection() as conn:
        existing = {
            r["paper_id"] for r in conn.execute(
                "SELECT paper_id FROM pool_papers WHERE paper_id = ANY(%s)",
                ([e["paper_id"] for e in targets],),
            )
        }
    new = [e for e in targets if e["paper_id"] not in existing]
    if not new:
        return len(entries), 0

    works, keywords = _openalex_metadata([e["paper_id"] for e in new])
    added = _insert(new, works, keywords)
    return len(entries), added


def search_arxiv(text: str, max_results: int = SUPPLEMENT_MAX_RESULTS) -> list[dict]:
    """제목 또는 초록에 그 표현(구문)이 들어간 arXiv 논문, 관련도순."""
    global _last_arxiv_call
    phrase = normalize_keyword_text(text).replace('"', "")
    params = {
        "search_query": f'ti:"{phrase}" OR abs:"{phrase}"',
        "start": 0,
        "max_results": max_results,
        "sortBy": "relevance",
    }
    for attempt in range(3):
        wait = ARXIV_INTERVAL - (time.monotonic() - _last_arxiv_call)
        if wait > 0:
            time.sleep(wait)
        try:
            resp = httpx.get(ARXIV_API, params=params, headers=HEADERS, timeout=60, follow_redirects=True)
        except httpx.TransportError:
            continue
        finally:
            _last_arxiv_call = time.monotonic()
        if resp.status_code == 429 or resp.status_code >= 500:
            time.sleep(ARXIV_INTERVAL * (attempt + 1))
            continue
        resp.raise_for_status()
        return _parse_arxiv_feed(resp.text)
    raise RuntimeError(f"arXiv API 요청 반복 실패: {text}")


def _parse_arxiv_feed(xml_text: str) -> list[dict]:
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


def _openalex_metadata(paper_ids: list[str]) -> tuple[dict[str, dict], list[dict]]:
    """
    새 논문들의 OpenAlex work와, 그중 별칭 사전에 아직 없는 키워드 개체.
    OpenAlex가 실패하면(예산 소진 등) 키워드 없이 적재되도록 빈 결과를 돌려준다.
    """
    works: dict[str, dict] = {}
    keywords: list[dict] = []
    try:
        with httpx.Client(headers=HEADERS, timeout=60) as client:
            for i in range(0, len(paper_ids), BATCH):
                records, _ = fetch_openalex_works(client, paper_ids[i:i + BATCH])
                works.update((r["paper_id"], r) for r in records)

            kw_ids = sorted({k["id"] for w in works.values() for k in w["keywords"]})
            with get_connection() as conn:
                known = {
                    r["keyword_id"] for r in conn.execute(
                        "SELECT keyword_id FROM oa_keywords WHERE keyword_id = ANY(%s)", (kw_ids,)
                    )
                }
            unknown = [k for k in kw_ids if k not in known]
            for i in range(0, len(unknown), BATCH):
                records, _ = fetch_openalex_keywords(client, unknown[i:i + BATCH])
                keywords.extend(records)
    except Exception:
        log.warning("OpenAlex 조회 실패 - 키워드 없이 적재합니다", exc_info=True)
        return {}, []

    # /keywords 조회에서 빠진 키워드도 FK가 깨지지 않게 works 응답의 display_name으로 채운다.
    got = {k["keyword_id"] for k in keywords}
    for w in works.values():
        for k in w["keywords"]:
            if k["id"] not in known and k["id"] not in got:
                got.add(k["id"])
                keywords.append({"keyword_id": k["id"], "display_name": k["display_name"],
                                 "alternatives": [], "works_count": None})
    return works, keywords


def _insert(papers: list[dict], works: dict[str, dict], keywords: list[dict]) -> int:
    """한 트랜잭션으로 논문 + 새 키워드/별칭 + 논문-키워드를 넣는다. 반환: 새로 들어간 논문 수."""
    added = 0
    with get_connection() as conn, conn.cursor() as cur:
        # openalex_id UNIQUE: 다른 arXiv 논문과 같은 OpenAlex work로 합쳐진 경우(사전 적재의 1,328편과 같은
        # 경우)는 사전 적재와 달리 버리지 않고 openalex_id만 비워서 넣는다.
        taken = {
            r["openalex_id"] for r in cur.execute(
                "SELECT openalex_id FROM pool_papers WHERE openalex_id = ANY(%s)",
                ([w["openalex_id"] for w in works.values()],),
            )
        }
        inserted = []
        for p in papers:
            w = works.get(p["paper_id"])
            oa_id = w["openalex_id"] if w and w["openalex_id"] not in taken else None
            cur.execute(
                """
                INSERT INTO pool_papers (paper_id, openalex_id, title, abstract, categories, published_date, source)
                VALUES (%s, %s, %s, %s, %s, %s, 'arxiv_api')
                ON CONFLICT DO NOTHING
                """,
                (p["paper_id"], oa_id, p["title"], p["abstract"], p["categories"], p["published_date"]),
            )
            if cur.rowcount:
                added += 1
                inserted.append(p["paper_id"])
                if oa_id:
                    taken.add(oa_id)

        for k in keywords:
            cur.execute(
                """
                INSERT INTO oa_keywords (keyword_id, display_name, works_count) VALUES (%s, %s, %s)
                ON CONFLICT (keyword_id) DO NOTHING
                """,
                (k["keyword_id"], k["display_name"], k["works_count"]),
            )
            cur.executemany(
                "INSERT INTO keyword_aliases VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                list(keyword_alias_rows(k["keyword_id"], k["display_name"], k["alternatives"])),
            )
        cur.executemany(
            "INSERT INTO paper_keywords VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
            [(pid, k["id"], k["score"])
             for pid in inserted if pid in works
             for k in works[pid]["keywords"]],
        )
        if added:
            cur.execute("""
                INSERT INTO pool_meta VALUES ('updated_at', now()::text)
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
            """)
    return added


# ---------------------------------------------------------------- CLI

def cmd_status() -> None:
    with get_connection() as conn:
        counts = conn.execute(
            "SELECT status, count(*) AS n FROM pool_supplements GROUP BY status ORDER BY status"
        ).fetchall()
        recent = conn.execute(
            """
            SELECT keyword_text, status, fetched, added, finished_at, error
            FROM pool_supplements ORDER BY requested_at DESC LIMIT 10
            """
        ).fetchall()
        row = conn.execute(
            """
            SELECT count(*) FILTER (WHERE source = 'arxiv_api') AS supplemented,
                   (SELECT count(*) FROM pool_papers p WHERE NOT EXISTS
                        (SELECT 1 FROM pool_embeddings e WHERE e.paper_id = p.paper_id)) AS queue
            FROM pool_papers
            """
        ).fetchone()
    print("[보강 작업] " + (", ".join(f"{r['status']} {r['n']}" for r in counts) or "없음"))
    print(f"[풀] 보강 수집 논문 {row['supplemented']:,}편, 임베딩 대기열 {row['queue']:,}편")
    for r in recent:
        extra = f" - {r['error']}" if r["error"] else ""
        print(f"  {r['keyword_text']!r}: {r['status']} (arXiv {r['fetched']}, 추가 {r['added']}){extra}")


def main() -> None:
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    # httpx는 INFO에서 요청 URL 전체를 찍는데, OpenAlex 요청 URL에는 api_key가 들어 있다.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("request")
    p.add_argument("keywords", nargs="+")
    sub.add_parser("run")
    sub.add_parser("backfill")
    sub.add_parser("status")
    args = parser.parse_args()

    init_pool_db()
    if args.cmd == "request":
        items = keywords_needing_supplement(args.keywords)
        print(f"보강 대상: {[t for _, t in items] or '없음'}")
        enqueue(items)
        run_pending()
    elif args.cmd == "run":
        print(f"처리한 작업 {run_pending()}개")
    elif args.cmd == "backfill":
        with get_connection() as conn:
            texts = [r["keyword_text"] for r in conn.execute("SELECT DISTINCT keyword_text FROM keywords")]
        items = keywords_needing_supplement(texts)
        print(f"등록된 키워드 {len(texts)}개 중 보강 대상 {len(items)}개: {[t for _, t in items]}")
        enqueue(items)
        run_pending()
    cmd_status()


if __name__ == "__main__":
    main()
