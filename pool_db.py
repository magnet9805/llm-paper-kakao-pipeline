"""
공용 논문 풀(로드맵 7번) 스키마.

사용자 테이블(db.py)과 같은 PostgreSQL을 쓰므로 연결은 db.get_connection()을 그대로 쓴다.

에이전트 코드는 이 모듈을 직접 쓰지 않고 paper_pool.py의 접근 함수만 호출한다
(docs/paper_pool_interface.md 참고) - 이 파일은 DB 담당 쪽 내부 구현이다.
"""

import re

from db import get_connection

# 테이블 이름에 oa_ 접두사를 붙인 이유: 사용자 키워드 테이블(db.py) 이름이 이미 keywords라
# 같은 DB 안에서 이름이 충돌한다.
SCHEMA = """
CREATE EXTENSION IF NOT EXISTS vector;

-- 공용 풀: 제목+초록만 (전문은 7-3에서 논문별 청크로 따로 저장).
-- paper_id는 버전 접미사 없는 arXiv ID ("2005.11401", "cs/9901001") - HF hf_id와 같은 체계.
CREATE TABLE IF NOT EXISTS pool_papers (
    paper_id       TEXT PRIMARY KEY,
    openalex_id    TEXT UNIQUE,
    title          TEXT NOT NULL,
    abstract       TEXT NOT NULL,
    categories     TEXT[] NOT NULL,
    published_date DATE,
    source         TEXT NOT NULL DEFAULT 'kaggle'
                   CHECK (source IN ('kaggle', 'arxiv_api', 'semantic_scholar', 'reference')),
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- 키워드 검색(search_text)용. 제목에 가중치 A, 초록에 B.
    -- 엄밀한 BM25는 아님 - BM25 확장 사용 여부는 7-4에서 결정 (CLAUDE.md 미결 사항).
    search_tsv     tsvector GENERATED ALWAYS AS (
                       setweight(to_tsvector('english', title), 'A') ||
                       setweight(to_tsvector('english', abstract), 'B')
                   ) STORED
);
CREATE INDEX IF NOT EXISTS pool_papers_search_tsv_idx ON pool_papers USING GIN (search_tsv);
CREATE INDEX IF NOT EXISTS pool_papers_published_date_idx ON pool_papers (published_date);

-- OpenAlex 키워드 개체 (풀에 한 번이라도 등장한 것만).
CREATE TABLE IF NOT EXISTS oa_keywords (
    keyword_id   TEXT PRIMARY KEY,          -- slug, 예: "retrieval-augmented-generation"
    display_name TEXT NOT NULL,
    works_count  INTEGER
);

-- 별칭 사전: 정규화된 표현 -> keyword_id. OpenAlex 별칭은 모호할 수 있어서
-- (예: transformer의 별칭에 "electrical transformer models") 한 표현이 여러 keyword_id에
-- 걸릴 수 있게 (alias_norm, keyword_id)를 복합 키로 둔다.
CREATE TABLE IF NOT EXISTS keyword_aliases (
    alias_norm TEXT NOT NULL,
    keyword_id TEXT NOT NULL REFERENCES oa_keywords(keyword_id) ON DELETE CASCADE,
    is_primary BOOLEAN NOT NULL,            -- display_name 자체면 true, 별칭이면 false
    PRIMARY KEY (alias_norm, keyword_id)
);

-- 논문-키워드 연결 (OpenAlex가 매긴 score 포함). find_candidates()가 keyword_id로 조회한다.
CREATE TABLE IF NOT EXISTS paper_keywords (
    paper_id   TEXT NOT NULL REFERENCES pool_papers(paper_id) ON DELETE CASCADE,
    keyword_id TEXT NOT NULL REFERENCES oa_keywords(keyword_id) ON DELETE CASCADE,
    score      REAL NOT NULL,
    PRIMARY KEY (paper_id, keyword_id)
);
-- find_candidates()용 커버링 인덱스: 행이 논문 순서로 적재돼 있어 keyword_id 인덱스만 두면
-- 같은 키워드의 행을 테이블 곳곳에서 읽느라 캐시가 빈 첫 조회가 수 초 걸렸다. score까지 인덱스에
-- 넣어 테이블을 읽지 않는 index-only scan으로 처리한다 (옛 keyword_id 단독 인덱스는 대체).
DROP INDEX IF EXISTS paper_keywords_keyword_id_idx;
CREATE INDEX IF NOT EXISTS paper_keywords_keyword_cover_idx
    ON paper_keywords (keyword_id) INCLUDE (paper_id, score);

-- 초록 임베딩 (embeddings.py의 bge-small-en-v1.5, 384차원). pool_papers에 컬럼으로 넣지 않고 따로 둔
-- 이유: (1) 106만 행 UPDATE로 넓은 pool_papers 행(초록, tsvector)을 전부 다시 쓰지 않아도 되고,
-- (2) "아직 임베딩이 없는 논문" = pool_papers에는 있고 여기엔 없는 행이라 그대로 임베딩 대기열이 된다.
-- float16(halfvec)으로 저장 - 106만 편 약 0.8GB.
CREATE TABLE IF NOT EXISTS pool_embeddings (
    paper_id  TEXT PRIMARY KEY REFERENCES pool_papers(paper_id) ON DELETE CASCADE,
    embedding halfvec(384) NOT NULL
);
-- 풀 전체 유사도 검색용 근사 인덱스. 대량 적재(embed_pool.py import)는 이 인덱스를 지우고 넣은 뒤 다시 만든다.
CREATE INDEX IF NOT EXISTS pool_embeddings_hnsw_idx
    ON pool_embeddings USING hnsw (embedding halfvec_cosine_ops);

-- 키워드 등록 시 보강 수집 기록 (7-2-c, pool_supplement.py). 보강한 논문은 OpenAlex 키워드가 없을 수
-- 있어 count_by_keywords()로는 "이미 보강했는지"를 알 수 없으므로 여기에 남긴다. 키는 정규화한 텍스트라
-- 표기만 다른 같은 키워드("RAG"/"rag")는 한 번만 수집된다. done이 30일 넘으면 다시 수집 대상이 된다.
CREATE TABLE IF NOT EXISTS pool_supplements (
    keyword_norm TEXT PRIMARY KEY,
    keyword_text TEXT NOT NULL,               -- 처음 요청된 원문 (로그용)
    status       TEXT NOT NULL CHECK (status IN ('pending', 'running', 'done', 'failed')),
    requested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at   TIMESTAMPTZ,
    finished_at  TIMESTAMPTZ,
    fetched      INTEGER,                     -- arXiv 검색 결과 수
    added        INTEGER,                     -- 그중 풀에 새로 들어간 논문 수
    error        TEXT
);

-- ---------------------------------------------------------------- 7-3: 발송 논문 자료 (paper_prep.py)
-- 사용자와 무관한 논문 단위 자료라 같은 논문을 여러 사용자가 받아도 한 번만 만든다.
-- 사용자와 논문의 연결은 send_plans / sent_papers(db.py)가 맡는다.

-- 논문별 준비 상태 + 150자 요약(카카오 메시지용) + 브리핑("AI와 함께 읽기" 답변 자료용).
-- 발송 논문뿐 아니라 전문을 수집한 중요 레퍼런스도 행을 가진다(fulltext_source만 채워짐) -
-- "이미 같은 논문의 전문 청크가 있으면 다시 수집하지 않는다"를 fulltext_source로 판단한다.
CREATE TABLE IF NOT EXISTS paper_materials (
    paper_id        TEXT PRIMARY KEY REFERENCES pool_papers(paper_id) ON DELETE CASCADE,
    summary         TEXT,                     -- summarizer.py 150자 요약 (발송 논문만)
    briefing        JSONB,                    -- {"problem","method","contribution","limitations"} (발송 논문만)
    fulltext_source TEXT CHECK (fulltext_source IN ('arxiv_html', 'ar5iv', 'pdf', 'none')),  -- NULL = 아직 시도 안 함
    refs_fetched_at TIMESTAMPTZ,              -- 레퍼런스 수집·중요도 계산을 마친 시각 (발송 논문만)
    prepared_at     TIMESTAMPTZ,              -- 발송 논문 자료 준비(전문+레퍼런스+브리핑)를 마친 시각
    error           TEXT,                     -- 마지막 준비 실패 사유
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 전문 청크 (발송 논문 + 중요 레퍼런스 상위 5편). 공용 풀(초록)과 섞지 않고 논문별로 따로 둔다 -
-- 섞으면 청크가 많은 논문이 검색 상위를 독식한다 (CLAUDE.md "공용 풀 검색은 2단계로").
-- 섹션 경계에서 나누고 표·수식은 주변 문단과 같은 청크에 둔다 (fulltext.py).
CREATE TABLE IF NOT EXISTS fulltext_chunks (
    paper_id    TEXT NOT NULL REFERENCES pool_papers(paper_id) ON DELETE CASCADE,
    chunk_index INTEGER NOT NULL,
    section     TEXT,                         -- 최상위 섹션 제목 ("3 Method"). PDF에서 뽑은 청크는 NULL
    content     TEXT NOT NULL,
    embedding   halfvec(384) NOT NULL,        -- embeddings.document_text(section, content)
    search_tsv  tsvector GENERATED ALWAYS AS (
                    to_tsvector('english', coalesce(section, '') || ' ' || content)
                ) STORED,
    PRIMARY KEY (paper_id, chunk_index)
);
CREATE INDEX IF NOT EXISTS fulltext_chunks_search_tsv_idx ON fulltext_chunks USING GIN (search_tsv);
-- 벡터 검색은 항상 paper_id로 범위를 좁혀서(논문 하나 안에서 수십~수백 행) 하므로 HNSW 없이 PK로 충분하다.

-- 발송 논문 -> 레퍼런스 관계 + 중요도 (Semantic Scholar /references, 점수표는 CLAUDE.md).
-- arXiv에 없는 레퍼런스(학술지 논문 등)도 남긴다 - 풀에는 못 넣지만(paper_id가 arXiv ID 체계) 제목·초록·
-- 인용 문맥은 답변 자료로 쓸 수 있다. 그런 행은 ref_paper_id가 NULL이다.
CREATE TABLE IF NOT EXISTS paper_references (
    paper_id       TEXT NOT NULL REFERENCES pool_papers(paper_id) ON DELETE CASCADE,  -- 발송 논문
    ref_key        TEXT NOT NULL,             -- Semantic Scholar paperId (없으면 "title:" + 정규화 제목)
    ref_paper_id   TEXT REFERENCES pool_papers(paper_id) ON DELETE SET NULL,          -- 풀에 있으면 arXiv ID
    title          TEXT NOT NULL,
    abstract       TEXT,                      -- Semantic Scholar 초록 (라이선스상 비어 있는 경우 많음)
    is_influential BOOLEAN,                   -- NULL = 이 논문에 대해 아직 계산 안 된 것으로 판단 (95/55 환산)
    mention_count  INTEGER NOT NULL,          -- 인용 문맥 수
    contexts       TEXT[] NOT NULL,           -- 본문에서 이 레퍼런스를 인용한 문장들
    intents        TEXT[] NOT NULL,           -- Semantic Scholar 인용 의도 (background/methodology/result)
    context_score  INTEGER NOT NULL,          -- 20 직접 기반 / 10 방법론 사용 / 0 비교·배경
    similarity     REAL,                      -- 발송 논문과의 코사인 유사도 (초록 임베딩)
    importance     REAL NOT NULL,
    PRIMARY KEY (paper_id, ref_key)
);
CREATE INDEX IF NOT EXISTS paper_references_importance_idx
    ON paper_references (paper_id, importance DESC);

-- 풀 갱신 시각 등 단일 값 메타데이터 (pool_coverage()의 updated_at).
CREATE TABLE IF NOT EXISTS pool_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def init_pool_db() -> None:
    with get_connection() as conn:
        conn.execute(SCHEMA)


_SEPARATORS = re.compile(r"[\s\-_]+")


def normalize_keyword_text(text: str) -> str:
    """
    별칭 사전의 비교 키. 적재(alias_norm 생성)와 조회(normalize_keywords) 양쪽이 반드시
    이 함수 하나를 써야 같은 표현이 같은 키로 맞는다.
    소문자 + 하이픈/언더스코어/연속 공백 -> 공백 1개 + 앞뒤 공백 제거.
    예: "Retrieval-Augmented  Generation" -> "retrieval augmented generation"
    """
    return _SEPARATORS.sub(" ", text.lower()).strip()


def keyword_alias_rows(keyword_id: str, display_name: str, alternatives: list[str]):
    """
    OpenAlex 키워드 개체 하나의 별칭 사전 행 (alias_norm, keyword_id, is_primary).
    사전 적재(load_pool.py)와 보강 수집(pool_supplement.py)이 같은 규칙을 쓰도록 여기 둔다.
    slug도 별칭에 넣는다 - display_name이 "transformer models"라 slug "transformer"로만
    들어오는 사용자 입력이 안 걸리는 경우가 있다.
    """
    seen = set()
    candidates = [(display_name, True), (keyword_id, False)] + [(a, False) for a in alternatives]
    for text, primary in candidates:
        norm = normalize_keyword_text(text)
        if norm and norm not in seen:
            seen.add(norm)
            yield (norm, keyword_id, primary)
