"""
공용 논문 풀 접근 함수 (로드맵 7-1-e).

에이전트 코드(7-4 RAG 에이전트, 7-5 라우터/통합 에이전트)는 SQL을 직접 쓰지 않고 이 모듈의
함수만 호출한다. 시그니처는 docs/paper_pool_interface.md에서 합의한 것 그대로이며, 테이블 구조
(pool_db.py)가 바뀌어도 이 함수들의 인자·반환 형태는 유지한다.

7-2/7-4에서 추가될 search_text / search_vector는 아직 없다 (임베딩 모델·BM25 방식 미결).
"""

from dataclasses import dataclass, field
from datetime import date, datetime

from db import get_connection
from pool_db import normalize_keyword_text


@dataclass
class PoolKeyword:
    keyword_id: str        # "attention-mechanism"
    display_name: str      # "attention mechanism"
    score: float           # 0~1, OpenAlex가 이 논문-키워드 연결에 매긴 점수


@dataclass
class PoolPaper:
    paper_id: str
    title: str
    abstract: str
    categories: list[str]
    published_date: date | None
    openalex_id: str | None
    keywords: list[PoolKeyword] = field(default_factory=list)  # score 내림차순


def get_paper(paper_id: str) -> PoolPaper | None:
    papers = get_papers([paper_id])
    return papers[0] if papers else None


def get_papers(paper_ids: list[str]) -> list[PoolPaper]:
    """입력 순서를 유지하고, 풀에 없는 id는 건너뛴다. 중복 id는 한 번만 돌려준다."""
    ids = list(dict.fromkeys(paper_ids))
    if not ids:
        return []
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT paper_id, title, abstract, categories, published_date, openalex_id
            FROM pool_papers WHERE paper_id = ANY(%s)
            """,
            (ids,),
        ).fetchall()
        kw_rows = conn.execute(
            """
            SELECT pk.paper_id, pk.keyword_id, k.display_name, pk.score
            FROM paper_keywords pk JOIN oa_keywords k USING (keyword_id)
            WHERE pk.paper_id = ANY(%s)
            ORDER BY pk.paper_id, pk.score DESC, pk.keyword_id
            """,
            (ids,),
        ).fetchall()

    keywords: dict[str, list[PoolKeyword]] = {}
    for r in kw_rows:
        keywords.setdefault(r["paper_id"], []).append(
            PoolKeyword(r["keyword_id"], r["display_name"], r["score"])
        )
    by_id = {
        r["paper_id"]: PoolPaper(
            paper_id=r["paper_id"],
            title=r["title"],
            abstract=r["abstract"],
            categories=list(r["categories"]),
            published_date=r["published_date"],
            openalex_id=r["openalex_id"],
            keywords=keywords.get(r["paper_id"], []),
        )
        for r in rows
    }
    return [by_id[i] for i in ids if i in by_id]


def normalize_keywords(texts: list[str]) -> dict[str, list[str]]:
    """
    사용자/라우터 키워드 -> keyword_id 목록 (별칭 사전 정확 일치).
    결과 dict의 키는 입력 원문 그대로다. 한 표현이 여러 keyword_id에 걸릴 수 있고
    (예: "rag" -> retrieval-augmented-generation, region-adjacency-graph, ...), 사전에 없으면
    빈 리스트다. 목록은 display_name 자체가 일치한 것(is_primary) 먼저, 그다음 논문 수
    (works_count) 많은 순 - 모호한 별칭에서 흔한 뜻이 앞에 오게.
    """
    norm_of = {t: normalize_keyword_text(t) for t in texts}
    norms = sorted({n for n in norm_of.values() if n})
    found: dict[str, list[str]] = {}
    if norms:
        with get_connection() as conn:
            rows = conn.execute(
                """
                SELECT a.alias_norm, a.keyword_id
                FROM keyword_aliases a JOIN oa_keywords k USING (keyword_id)
                WHERE a.alias_norm = ANY(%s)
                ORDER BY a.alias_norm, a.is_primary DESC,
                         k.works_count DESC NULLS LAST, a.keyword_id
                """,
                (norms,),
            ).fetchall()
        for r in rows:
            found.setdefault(r["alias_norm"], []).append(r["keyword_id"])
    return {t: list(found.get(n, [])) for t, n in norm_of.items()}


def find_candidates(keyword_ids: list[str], limit: int = 2000) -> list[str]:
    """
    키워드 중 하나라도 달린 논문의 paper_id 목록 (메타데이터 필터링 1단계).
    겹치는 키워드 수 많은 순 -> 키워드 점수 합 높은 순 (동점은 paper_id 순으로 고정).
    """
    ids = list(dict.fromkeys(keyword_ids))
    if not ids or limit <= 0:
        return []
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT paper_id FROM paper_keywords
            WHERE keyword_id = ANY(%s)
            GROUP BY paper_id
            ORDER BY count(*) DESC, sum(score) DESC, paper_id
            LIMIT %s
            """,
            (ids, limit),
        ).fetchall()
    return [r["paper_id"] for r in rows]


def count_by_keywords(keyword_ids: list[str]) -> int:
    """find_candidates의 (limit 없는) 총 개수 - 7-2 보강 수집 임계값 판단용."""
    ids = list(dict.fromkeys(keyword_ids))
    if not ids:
        return 0
    with get_connection() as conn:
        row = conn.execute(
            "SELECT count(DISTINCT paper_id) AS n FROM paper_keywords WHERE keyword_id = ANY(%s)",
            (ids,),
        ).fetchone()
    return row["n"]


def pool_coverage() -> dict:
    """
    {"paper_count": int, "min_date": date|None, "max_date": date|None, "updated_at": datetime|None}
    통합 에이전트의 "검색 범위 명시" 답변용.
    """
    with get_connection() as conn:
        row = conn.execute(
            """
            SELECT count(*) AS paper_count,
                   min(published_date) AS min_date,
                   max(published_date) AS max_date,
                   (SELECT value FROM pool_meta WHERE key = 'updated_at') AS updated_at
            FROM pool_papers
            """
        ).fetchone()
    updated = row["updated_at"]
    return {
        "paper_count": row["paper_count"],
        "min_date": row["min_date"],
        "max_date": row["max_date"],
        "updated_at": datetime.fromisoformat(updated) if updated else None,
    }
