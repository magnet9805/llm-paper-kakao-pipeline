# DB 가이드 (팀원용)

에이전트·UI 작업을 실제 데이터로 하기 위해 알아야 할 DB 이야기를 정리한 문서다.
"DB를 어떻게 만들었나 -> 내 PC에 어떻게 받나 -> 쓸 때 주의할 점" 순서로 읽으면 된다.

---

## 1. 큰 그림

- **PostgreSQL 하나**에 사용자 데이터(`users`, `keyword_groups` 등)와 공용 논문 풀(논문·키워드·임베딩·전문 청크)이
  같이 들어 있다. 벡터 검색은 PostgreSQL 확장인 **pgvector**로 한다 (별도 벡터 DB 없음).
- DB는 `docker compose`의 `db` 서비스(PostgreSQL 17 + pgvector)로 띄운다.
- **개발하는 동안은 각자 자기 PC의 Docker DB를 쓴다.** DB 담당이 만든 데이터를 덤프 파일(약 2.7GB)로 받아
  자기 DB에 복원하면 같은 데이터로 작업할 수 있다 (3장).
- 클라우드에는 아직 아무것도 없다. 배포(로드맵 8번) 때 웹 서버와 DB를 같이 올린다 (5장).

```
[내 PC]   uvicorn / pytest / reading.demo  ──>  내 Docker DB (덤프에서 복원)
[팀원 PC] uvicorn / pytest / reading.demo  ──>  팀원 Docker DB (같은 덤프에서 복원)
```

코드에서 DB 연결은 전부 `db.get_connection()` 하나를 거치고, 이 함수는 **`DATABASE_URL` 환경변수**를 읽는다.
값이 없으면 기본값 `postgresql://paper:paper@localhost:5432/paper`(= 내 Docker DB)를 쓴다.

---

## 2. 데이터를 만든 순서

| 순서 | 무엇을 | 결과 테이블 (행 수) | 관련 코드 |
|---|---|---|---|
| 1 | Kaggle arXiv dump(약 325만 편)에서 CS·AI 카테고리(cs.*, eess.*, stat.ML)만 골라냄 | - | `load_pool.py filter` |
| 2 | 그중 OpenAlex에 있는 논문만 남기고 OpenAlex 키워드를 붙임 | `pool_papers` (약 106만), `paper_keywords` (약 700만) | `load_pool.py openalex` |
| 3 | 키워드의 동의어(`display_name_alternatives`)로 별칭 사전을 만듦 | `oa_keywords` (약 39만), `keyword_aliases` (약 153만) | `load_pool.py keywords` |
| 4 | 제목+초록을 임베딩 (`BAAI/bge-small-en-v1.5`, 384차원, Kaggle GPU로 일괄 계산) | `pool_embeddings` (약 106만) | `notebooks/kaggle_embed_pool.py`, `embed_pool.py import` |
| 5 | 사용자가 키워드를 등록할 때 풀에 50편 미만이면 arXiv에서 보강 수집 | `pool_supplements`, `pool_papers`(source='arxiv_api') | `pool_supplement.py` |
| 6 | 발송 결정 시 발송 논문의 전문·레퍼런스·브리핑 준비 | `fulltext_chunks`, `paper_references`, `paper_materials` | `dispatch.py prepare`, `paper_prep.py` |

- 논문 ID(`paper_id`)는 **버전 접미사 없는 arXiv ID**(예: `2402.01528`)이고, `sent_papers.hf_id`와 같은 체계다.
- 공용 풀은 **제목+초록만** 있다. 전문은 발송 논문과 그 중요 레퍼런스(상위 5편)만 `fulltext_chunks`에 있다.
- 지금 전문·브리핑이 준비된 논문은 테스트로 돌린 `2402.01528`("Decoding Speculative Decoding") 1편과
  그 레퍼런스 5편뿐이다 (전문 청크 362개, 레퍼런스 54개). `ReadingStore` 계약 테스트의 `SAMPLE_PAPER_ID`는
  이 논문으로 하면 된다. 다른 논문으로 테스트하고 싶으면 `uv run python dispatch.py prepare`로 자료를 만들 수 있다
  (논문 1편에 로컬 CPU로 약 7분, 대부분 임베딩 시간).

### 2-1. `ReadingStore` 메서드 ↔ 테이블

| `ReadingStore` 메서드 | 읽는 곳 | 메모 |
|---|---|---|
| `get_papers` | `pool_papers` (+ `fulltext_chunks` 존재 여부 -> `has_fulltext`) | `paper_pool.get_papers()` 재사용 가능 (dataclass라 `.title`처럼 속성 접근) |
| `get_briefing` | `paper_materials.briefing` (JSON) | |
| `get_references` | `paper_references` (`ref_paper_id`, 중요도 점수) | |
| `normalize_keywords` | `keyword_aliases` | `paper_pool.normalize_keywords()` |
| `filter_pool_by_keywords` | `paper_keywords` | `paper_pool.find_candidates()` |
| `pool_coverage` | `pool_papers.published_date`, `pool_meta` | `paper_pool.pool_coverage()` |
| `vector_search_abstracts` | `pool_embeddings.embedding` | 쿼리는 `embeddings.embed_query()`로 임베딩 |
| `bm25_search_abstracts` | `pool_papers.search_tsv` (GIN 인덱스) | BM25 방식은 아직 미결 (아래 참고) |
| `vector_search_chunks` | `fulltext_chunks.embedding` | |
| `bm25_search_chunks` | `fulltext_chunks.search_tsv` (GIN 인덱스) | |

### 2-2. 계약(`reading/schemas.py`)과 DB가 다른 점 - 구현할 때 맞춰야 함

- **브리핑 필드 이름**: DB(`briefing.py`)는 `limitations`, 계약은 `limitation`.
- **`chunk_id`**: `fulltext_chunks`의 키는 `(paper_id, chunk_index)`라 별도 id가 없다 -> `"{paper_id}:{chunk_index}"`로 만들면 된다.
- **`section`이 비는 청크**: HTML이 없어 PDF 텍스트로 뽑은 논문은 `section`이 NULL이다. 계약 테스트가 `section`이
  비어 있지 않길 요구하므로 `"본문"` 같은 기본값을 넣어야 한다.
- **`section_type`은 저장돼 있지 않다** -> 지금은 에이전트 쪽 섹션 제목 추정에 맡기거나, 필요하면 DB 쪽에 컬럼을 추가하자고 얘기해 줘.
- **`normalize_keywords` 결과**: `paper_pool.normalize_keywords()`는 `{입력: [keyword_id, ...]}`를 돌려준다.
  별칭 하나가 여러 키워드에 걸릴 수 있어서다(예: "rag"). 계약 형식에 맞게 펼쳐야 하고, 계약 테스트의
  "동의어 2개 -> id 정확히 1개" 같은 조건은 실제 데이터에서 안 맞을 수 있다.
- **`ref_paper_id`가 NULL인 레퍼런스**: arXiv에 없는 레퍼런스(학술지 논문 등)는 풀에 못 넣어서 NULL이다 -> 제외.
- **BM25**: `search_tsv`에 GIN 인덱스가 있어 일단 PostgreSQL 기본 `ts_rank_cd`로 쓸 수 있다.
  엄밀한 BM25(확장 사용 등)로 갈지는 아직 결정 안 됨 - 배포할 곳(RDS 등)에서 그 확장을 쓸 수 있는지도 같이 봐야 한다.

---

## 3. 내 PC에 DB 받기

### 준비물
- Docker Desktop (실행 중), 디스크 여유 약 15GB (덤프 2.7GB + 복원된 DB 약 8GB)
- Docker Desktop이 쓸 수 있는 메모리 4GB 이상 (인덱스 생성에 2GB를 쓴다)
- **덤프 폴더 `pool_dump`** - DB 담당에게 따로 받는다 (구글 드라이브 등). 저장소의 `data/pool_dump/`에 둔다.
  (`data/`는 `.gitignore`에 있어서 git에 올라가지 않는다. 덤프를 git에 올리지 말 것.)
  - 덤프에는 **사용자 데이터가 없다** (`users`, `keyword_groups`, `keywords`, `sent_papers`, `send_plans`는 빈 테이블).
    `users`에 카카오 토큰이 들어 있어서 일부러 뺐다.

### 복원 (PowerShell, 저장소 루트에서)
```powershell
git pull
docker compose up -d db
docker compose cp data/pool_dump db:/tmp/pooldump
docker compose exec -e PGOPTIONS="-c maintenance_work_mem=2GB" db pg_restore -U paper -d paper -j 4 --no-owner --no-privileges --clean --if-exists /tmp/pooldump
docker compose exec db rm -rf /tmp/pooldump
```
- Git Bash에서 할 때는 `docker compose cp`, `exec` 줄 앞에 `MSYS_NO_PATHCONV=1 `을 붙인다
  (안 붙이면 Git Bash가 `/tmp/...`를 Windows 경로로 바꿔버린다).
- 걸리는 시간: DB 담당 PC(Ryzen 5 1600)에서 약 11분. 대부분 마지막의 벡터 인덱스(HNSW) 생성이다. 출력이 한동안 없어도 기다리면 된다.
- `PGOPTIONS="-c maintenance_work_mem=2GB"`를 빼면 인덱스를 기본 메모리(64MB)로 만들다가 몇 시간~하루가 걸린다. 꼭 넣을 것.
- `--clean --if-exists`는 기존 테이블을 지우고 다시 만든다. 내 로컬 DB에 있던 카카오 로그인·키워드 그룹도 지워지니,
  필요한 게 있으면 미리 적어둘 것.

### 확인
```powershell
uv run python -c "import db; c = db.get_connection(); print(c.execute('select count(*) as n from pool_papers').fetchone())"
```
`{'n': 1058876}`이 나오면 성공. 그다음:
- `.env`에 `DATABASE_URL` 줄이 있으면 지운다 (없으면 로컬 실행은 `localhost`, `docker compose up web`은 `db` 서비스로 알아서 붙는다).
- 웹에서 **카카오 로그인을 한 번 다시** 한다 (`users`가 비어 있음).
- 서버를 띄우면(`uv run uvicorn server:app --reload`) `CREATE TABLE IF NOT EXISTS`가 돌지만, 이미 있는 테이블은 건드리지 않는다.

### 데이터가 갱신되면
DB 담당이 데이터를 크게 바꾸면(예: 다른 논문들의 전문·브리핑 준비) 새 덤프를 받아 위 복원을 다시 하면 된다.

---

## 4. 주의할 점

- **`POST /api/send-now`("지금 논문 받아보기")를 누르면 실제 카카오톡이 간다.** 테스트로 보낸 기록은
  `sent_papers`, `send_plans`에 남는다.
- **대량 적재·인덱스 재생성 스크립트는 돌리지 않아도 된다**: `load_pool.py load`, `embed_pool.py import`.
  덤프에 이미 결과가 다 들어 있다. 원본 데이터 파일도 없어서 돌려도 실패한다.
- 스키마(테이블·컬럼)를 바꿔야 하면 먼저 얘기한다. 각자 DB가 따로라서, 한쪽만 바꾸면 서로 코드가 안 맞게 된다.
  새 컬럼은 `pool_db.py`/`db.py`의 SCHEMA에 `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`로 넣으면
  상대방도 서버를 띄울 때 자동으로 생긴다.

---

## 5. 배포 때는 (로드맵 8번, 참고용)

- 배포하면 새벽 발송 결정, 아침 발송, "AI와 함께 읽기" 질문이 24시간 돌아야 해서, DB는 항상 켜져 있는 서버에 있어야 한다.
  그때 같은 덤프로 클라우드 DB에 복원한다.
- 2026-12에 AWS RDS(db.t4g.micro, 메모리 1GB)에 미리 올려봤다가 지웠다. 그때 알게 된 것:
  - 이 AWS 계정은 프리 티어(12개월 무료)가 끝나서 RDS가 유료다 (micro도 한 달 약 15~25달러 예상). 그래서 개발 중에는 로컬로 돌아왔다.
  - micro에서는 106만 개 HNSW 인덱스를 만들 수 없다 (메모리 부족으로 하루 넘게 걸리는 속도). IVFFlat(묶음 1000개)은 약 9시간 걸려 만들어졌다.
  - IVFFlat 실측 (서울 RDS, 네트워크 왕복 포함): 풀 전체 top-10 검색 `ivfflat.probes = 10`에서 평균 46ms, recall@10 0.96
    (probes 5: 28ms/0.92, 20: 97ms/0.98). 단순 조회(`get_paper`, `find_candidates` 등)는 80~180ms.
  - 후보 목록으로 거른 벡터 검색(`WHERE paper_id = ANY(후보) ORDER BY embedding <=> ...`)은 인덱스를 안 쓰고
    정확히 계산해서 7~18ms였다.
- 배포 서버를 고를 때 메모리가 2GB 이상이면 로컬과 같은 HNSW를 쓸 수 있다.

---

## 6. 로컬 성능 참고 (DB 담당 PC, HNSW)

| 작업 | 시간 |
|---|---|
| `paper_pool` 조회 함수 (`get_paper`, `normalize_keywords`, `find_candidates` 등) | 호출당 약 20~300ms |
| 풀 전체(106만 편) 벡터 검색 | 쿼리당 약 15~22ms |
| `embed_query` | 첫 호출은 모델(약 130MB) 다운로드·로드로 약 9초, 이후 약 10ms |
