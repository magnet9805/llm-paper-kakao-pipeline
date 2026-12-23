"""
발송 논문 자료 준비 (로드맵 7-3) - 발송 결정 뒤 비동기로 돈다 (dispatch.py prepare).

논문 1편당 순서 (단계마다 DB에 남겨서 중간에 실패하면 다음 실행이 남은 단계부터 이어간다):
  1. 전문: fulltext.py로 수집·청킹 -> 청크 임베딩 -> fulltext_chunks
  2. 레퍼런스: Semantic Scholar /references -> arXiv에 있는 레퍼런스는 공용 풀에 추가(source='reference')
     -> 중요도 점수 계산 -> paper_references
  3. 중요 레퍼런스 전문: 중요도 상위 REF_FULLTEXT_TOP편(arXiv에 있는 것만)의 전문을 1과 같은 방식으로.
     전문을 못 구한 레퍼런스는 건너뛰고 다음 순위로 채운다 (최대 REF_FULLTEXT_MAX_TRIES편 시도).
  4. 브리핑: briefing.py (Gemini 1회)

같은 논문의 전문 청크가 이미 있으면 다시 수집하지 않는다 (paper_materials.fulltext_source로 판단) -
여러 발송 논문이 같은 레퍼런스를 인용하는 경우가 흔하다.

    uv run python paper_prep.py <arXiv ID> ...     특정 논문 자료 준비 (테스트용)
"""

import logging
import os
import re
import sys
import time

import httpx
import numpy as np
from dotenv import load_dotenv
from pgvector import HalfVector
from pgvector.psycopg import register_vector
from psycopg.types.json import Jsonb

import arxiv_client
import embeddings
from briefing import generate_briefing
from db import get_connection
from fulltext import fetch_fulltext
from pool_db import normalize_keyword_text
from pool_supplement import add_papers_to_pool

log = logging.getLogger(__name__)

REF_FULLTEXT_TOP = 5          # 전문을 수집할 중요 레퍼런스 수 (2026-12-18 사용자 결정)
REF_FULLTEXT_MAX_TRIES = 10   # 전문이 없는 레퍼런스를 건너뛰며 최대 몇 편까지 시도할지

S2_REFERENCES = "https://api.semanticscholar.org/graph/v1/paper/arXiv:{}/references"
S2_FIELDS = "isInfluential,contexts,intents,title,abstract,externalIds"

# 중요도 "문맥 표현" 규칙 (2026-12-18 사용자 결정: LLM 없이 규칙 기반).
# 인용 문장에 이런 표현이 있으면 "직접 기반" 20점, 아니면 Semantic Scholar intents에 methodology가 있으면 10점.
DIRECT_BASIS = re.compile(
    r"\b(build(s|ing)?\s+(up)?on|built\s+(up)?on|based\s+on|extend(s|ed|ing)?|extension\s+of|"
    r"inspired\s+by|following|we\s+follow|adapted\s+from|modif(y|ies|ied)|improve(s|d)?\s+(up)?on)\b",
    re.IGNORECASE,
)
DATASET_TITLE = re.compile(r"\b(datasets?|benchmarks?|corpus|corpora)\b", re.IGNORECASE)


# ---------------------------------------------------------------- 공용

def _upsert_material(paper_id: str, **fields) -> None:
    cols = ", ".join(fields)
    sets = ", ".join(f"{c} = EXCLUDED.{c}" for c in fields)
    with get_connection() as conn:
        conn.execute(
            f"""
            INSERT INTO paper_materials (paper_id{', ' + cols if fields else ''})
            VALUES (%s{', %s' * len(fields)})
            ON CONFLICT (paper_id) DO UPDATE SET updated_at = now(){', ' + sets if fields else ''}
            """,
            (paper_id, *fields.values()),
        )


def _material(paper_id: str) -> dict | None:
    with get_connection() as conn:
        return conn.execute("SELECT * FROM paper_materials WHERE paper_id = %s", (paper_id,)).fetchone()


def ensure_in_pool(papers: list[dict], source: str) -> set[str]:
    """
    papers: [{"paper_id", "title", "abstract"}] - arXiv에서 메타데이터를 받아 풀에 넣고, arXiv가 실패하면
    넘겨받은 제목·초록으로 넣는다. 반환: 풀에 있는 paper_id 집합.
    """
    ids = [p["paper_id"] for p in papers]
    with get_connection() as conn:
        existing = {r["paper_id"] for r in conn.execute(
            "SELECT paper_id FROM pool_papers WHERE paper_id = ANY(%s)", (ids,))}
    missing = [p for p in papers if p["paper_id"] not in existing]
    if missing:
        try:
            meta = arxiv_client.fetch_by_ids([p["paper_id"] for p in missing])
        except Exception:
            log.warning("arXiv 메타데이터 조회 실패 - 넘겨받은 제목·초록으로 넣습니다", exc_info=True)
            meta = []
        got = {m["paper_id"] for m in meta}
        meta += [
            {"paper_id": p["paper_id"], "title": p["title"], "abstract": p["abstract"],
             "categories": [], "published_date": None}
            for p in missing if p["paper_id"] not in got and p.get("title") and p.get("abstract")
        ]
        add_papers_to_pool(meta, source=source)
    with get_connection() as conn:
        return {r["paper_id"] for r in conn.execute(
            "SELECT paper_id FROM pool_papers WHERE paper_id = ANY(%s)", (ids,))}


def _document_vectors(items: dict[str, str], pool_ids: set[str]) -> dict[str, np.ndarray]:
    """
    items: {key: 임베딩할 문서 문자열}. 풀에 이미 임베딩이 있는 논문(key가 paper_id)은 그걸 쓰고,
    없으면 fastembed로 계산한다. 풀 논문의 새 임베딩은 pool_embeddings에도 넣는다 (야간 대기열에서 빠짐).
    """
    vecs: dict[str, np.ndarray] = {}
    with get_connection() as conn:
        register_vector(conn)
        for r in conn.execute(
            "SELECT paper_id, embedding FROM pool_embeddings WHERE paper_id = ANY(%s)",
            ([k for k in items if k in pool_ids],),
        ):
            vecs[r["paper_id"]] = r["embedding"].to_numpy().astype(np.float32)
    todo = [k for k in items if k not in vecs]
    if todo:
        fresh = embeddings.embed_documents([items[k] for k in todo])
        vecs.update(zip(todo, fresh))
        with get_connection() as conn:
            register_vector(conn)
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO pool_embeddings (paper_id, embedding) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                    [(k, HalfVector(v)) for k, v in zip(todo, fresh) if k in pool_ids],
                )
    return vecs


# ---------------------------------------------------------------- 1. 전문

def ensure_fulltext(paper_id: str) -> str:
    """전문 청크를 만든다 (이미 시도한 논문은 건너뜀). 반환: fulltext_source."""
    m = _material(paper_id)
    if m and m["fulltext_source"]:
        return m["fulltext_source"]

    source, chunks = fetch_fulltext(paper_id)
    vecs = embeddings.embed_documents(
        [f"{c.section}. {c.content}" if c.section else c.content for c in chunks]
    )
    with get_connection() as conn:
        register_vector(conn)
        with conn.cursor() as cur:
            cur.execute("DELETE FROM fulltext_chunks WHERE paper_id = %s", (paper_id,))
            cur.executemany(
                """
                INSERT INTO fulltext_chunks (paper_id, chunk_index, section, content, embedding)
                VALUES (%s, %s, %s, %s, %s)
                """,
                [(paper_id, i, c.section, c.content, HalfVector(v)) for i, (c, v) in enumerate(zip(chunks, vecs))],
            )
            cur.execute(
                """
                INSERT INTO paper_materials (paper_id, fulltext_source) VALUES (%s, %s)
                ON CONFLICT (paper_id) DO UPDATE SET fulltext_source = EXCLUDED.fulltext_source, updated_at = now()
                """,
                (paper_id, source),
            )
    log.info("전문 %s: %s, %d청크", paper_id, source, len(chunks))
    return source


# ---------------------------------------------------------------- 2. 레퍼런스

def fetch_s2_references(paper_id: str) -> list[dict]:
    """Semantic Scholar 레퍼런스 목록. 논문이 아직 없으면(404) 빈 리스트."""
    headers = {}
    if os.environ.get("S2_API_KEY"):  # 없으면 공용 한도(자주 429)라 재시도로 버틴다
        headers["x-api-key"] = os.environ["S2_API_KEY"]
    for attempt in range(6):
        try:
            resp = httpx.get(
                S2_REFERENCES.format(paper_id),
                params={"fields": S2_FIELDS, "limit": 1000},
                headers=headers, timeout=60,
            )
        except httpx.TransportError:
            time.sleep(2 ** attempt)
            continue
        if resp.status_code == 404:
            return []
        if resp.status_code == 429 or resp.status_code >= 500:
            time.sleep(2 ** (attempt + 1))
            continue
        resp.raise_for_status()
        return resp.json().get("data") or []
    raise RuntimeError(f"Semantic Scholar 요청 반복 실패: {paper_id}")


def context_score(contexts: list[str], intents: list[str]) -> int:
    if any(DIRECT_BASIS.search(c) for c in contexts):
        return 20
    if "methodology" in intents:
        return 10
    return 0


def importance(is_influential: bool | None, mentions: int, ctx_score: int, similarity: float | None,
               title: str) -> float:
    """
    CLAUDE.md 레퍼런스 중요도 점수표. isInfluential을 알 수 없으면(None) 나머지 만점 55점 기준으로
    95/55를 곱해 환산한다. Dataset/Benchmark/Corpus 감점은 환산 뒤에 뺀다.
    """
    rest = min(mentions, 5) * 5 + ctx_score + max(similarity or 0.0, 0.0) * 10
    score = rest * 95 / 55 if is_influential is None else (40 if is_influential else 0) + rest
    if DATASET_TITLE.search(title):
        score -= 35
    return round(score, 2)


def compute_references(paper_id: str) -> int:
    """레퍼런스 수집 + 중요도 계산 -> paper_references (이 논문의 기존 행은 교체). 반환: 레퍼런스 수."""
    raw = fetch_s2_references(paper_id)
    refs: dict[str, dict] = {}
    for x in raw:
        cited = x.get("citedPaper") or {}
        title = " ".join((cited.get("title") or "").split())
        if not title:
            continue
        key = cited.get("paperId") or "title:" + normalize_keyword_text(title)
        refs.setdefault(key, {
            "key": key,
            "title": title,
            "abstract": cited.get("abstract"),
            "arxiv_id": (cited.get("externalIds") or {}).get("ArXiv"),
            "is_influential": bool(x.get("isInfluential")),
            "contexts": [c for c in (x.get("contexts") or []) if c],
            "intents": [i for i in (x.get("intents") or []) if i],
        })
    refs_list = list(refs.values())

    # arXiv에 있는 레퍼런스는 공용 풀에 넣는다 ("레퍼런스 전체의 제목·초록, 풀에 없으면 추가").
    in_pool = ensure_in_pool(
        [{"paper_id": r["arxiv_id"], "title": r["title"], "abstract": r["abstract"]}
         for r in refs_list if r["arxiv_id"]],
        source="reference",
    ) if any(r["arxiv_id"] for r in refs_list) else set()

    # 유사도: 발송 논문과 레퍼런스의 문서 임베딩 코사인. 풀 논문은 풀의 제목·초록, 아니면 S2 제목(+초록).
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT paper_id, title, abstract FROM pool_papers WHERE paper_id = ANY(%s)",
            ([paper_id] + [r["arxiv_id"] for r in refs_list if r["arxiv_id"] in in_pool],),
        ).fetchall()
    pool_text = {r["paper_id"]: embeddings.document_text(r["title"], r["abstract"]) for r in rows}
    items = {paper_id: pool_text[paper_id]}
    for r in refs_list:
        if r["arxiv_id"] in in_pool:
            items[r["arxiv_id"]] = pool_text[r["arxiv_id"]]
        else:
            items[r["key"]] = embeddings.document_text(r["title"], r["abstract"] or "")
    vecs = _document_vectors(items, set(pool_text))
    base = vecs[paper_id]

    # Semantic Scholar가 아직 isInfluential을 계산하지 않은 논문은 전부 false로 온다 (실측: 신규 논문 8편 중 1편).
    influence_known = any(r["is_influential"] for r in refs_list)
    rows_out = []
    for r in refs_list:
        ref_pid = r["arxiv_id"] if r["arxiv_id"] in in_pool else None
        v = vecs[ref_pid or r["key"]]
        sim = float(np.dot(base, v) / (np.linalg.norm(base) * np.linalg.norm(v)))
        inf = r["is_influential"] if influence_known else None
        ctx = context_score(r["contexts"], r["intents"])
        rows_out.append((
            paper_id, r["key"], ref_pid, r["title"], r["abstract"], inf, len(r["contexts"]),
            r["contexts"], r["intents"], ctx, round(sim, 4),
            importance(inf, len(r["contexts"]), ctx, sim, r["title"]),
        ))

    with get_connection() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM paper_references WHERE paper_id = %s", (paper_id,))
        cur.executemany(
            """
            INSERT INTO paper_references (paper_id, ref_key, ref_paper_id, title, abstract, is_influential,
                mention_count, contexts, intents, context_score, similarity, importance)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            rows_out,
        )
        cur.execute(
            """
            INSERT INTO paper_materials (paper_id, refs_fetched_at) VALUES (%s, now())
            ON CONFLICT (paper_id) DO UPDATE SET refs_fetched_at = now(), updated_at = now()
            """,
            (paper_id,),
        )
    log.info("레퍼런스 %s: %d편 (풀 %d편, isInfluential %s)", paper_id, len(rows_out), len(in_pool),
             "있음" if influence_known else "미계산 -> 95/55 환산")
    return len(rows_out)


# ---------------------------------------------------------------- 3~4. 중요 레퍼런스 전문 + 브리핑

def ensure_reference_fulltexts(paper_id: str) -> list[str]:
    """중요도 상위 레퍼런스 전문을 REF_FULLTEXT_TOP편까지 확보한다. 반환: 전문이 있는 레퍼런스 ID."""
    with get_connection() as conn:
        candidates = [r["ref_paper_id"] for r in conn.execute(
            """
            SELECT ref_paper_id FROM paper_references
            WHERE paper_id = %s AND ref_paper_id IS NOT NULL
            ORDER BY importance DESC, ref_paper_id
            LIMIT %s
            """,
            (paper_id, REF_FULLTEXT_MAX_TRIES),
        )]
    got = []
    for ref in candidates:
        if len(got) >= REF_FULLTEXT_TOP:
            break
        if ensure_fulltext(ref) != "none":
            got.append(ref)
    return got


def ensure_briefing(paper_id: str) -> None:
    m = _material(paper_id)
    if m and m["briefing"]:
        return
    with get_connection() as conn:
        paper = conn.execute(
            "SELECT title, abstract FROM pool_papers WHERE paper_id = %s", (paper_id,)
        ).fetchone()
        chunks = conn.execute(
            "SELECT section, content FROM fulltext_chunks WHERE paper_id = %s ORDER BY chunk_index",
            (paper_id,),
        ).fetchall()
    brief = generate_briefing(paper["title"], paper["abstract"], [(c["section"], c["content"]) for c in chunks])
    _upsert_material(paper_id, briefing=Jsonb(brief))


def prepare_paper(paper_id: str) -> bool:
    """발송 논문 하나의 자료를 준비한다. 단계별로 저장되므로 실패해도 다음 실행이 이어서 한다."""
    _upsert_material(paper_id)
    try:
        ensure_fulltext(paper_id)
        if not (_material(paper_id) or {}).get("refs_fetched_at"):
            compute_references(paper_id)
        refs = ensure_reference_fulltexts(paper_id)
        ensure_briefing(paper_id)
    except Exception as e:
        log.exception("자료 준비 실패: %s", paper_id)
        _upsert_material(paper_id, error=f"{e.__class__.__name__}: {e}"[:500])
        return False
    with get_connection() as conn:
        conn.execute(
            "UPDATE paper_materials SET prepared_at = now(), error = NULL, updated_at = now() WHERE paper_id = %s",
            (paper_id,),
        )
    log.info("자료 준비 완료: %s (중요 레퍼런스 전문 %d편)", paper_id, len(refs))
    return True


def main() -> None:
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # OpenAlex URL의 api_key가 로그에 찍히지 않게
    logging.getLogger("google_genai").setLevel(logging.WARNING)
    from pool_db import init_pool_db
    init_pool_db()
    ids = sys.argv[1:]
    if not ids:
        sys.exit(__doc__)
    ensure_in_pool([{"paper_id": i, "title": "", "abstract": ""} for i in ids], source="arxiv_api")
    for pid in ids:
        prepare_paper(pid)


if __name__ == "__main__":
    main()
