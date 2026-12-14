"""
공용 풀 초록 임베딩 적재 (로드맵 7-2).

    uv run python embed_pool.py import [--ids PATH] [--vectors PATH]
        Kaggle 노트북(notebooks/kaggle_embed_pool.py) 결과를 pool_embeddings에 적재한다.
        풀에 있는 paper_id만 넣고, 이미 임베딩이 있는 논문은 덮어쓴다. 끝나면 HNSW 인덱스를 다시 만들고,
        일부 논문을 로컬 fastembed로 다시 계산해 Kaggle 결과와 같은 벡터인지 확인한다.

    uv run python embed_pool.py embed-queue [--limit N]
        임베딩 대기열(pool_papers에는 있고 pool_embeddings에는 없는 논문 - 주로 7-2-c 보강 수집분)을
        로컬 fastembed로 계산해 넣는다. 야간 일괄 처리용 (매일 자동 실행은 로드맵 8번에서 스케줄링).
        HNSW 인덱스는 그대로 두고 행 단위로 추가한다 - 하루 수백 편 규모라 지우고 다시 만들 필요 없음.

    uv run python embed_pool.py status
        임베딩이 있는 논문 수 / 없는(대기열) 논문 수.
"""

import argparse
import sys
import time
from pathlib import Path

import numpy as np
from dotenv import load_dotenv
from pgvector import HalfVector
from pgvector.psycopg import register_vector

import embeddings
from db import get_connection
from pool_db import init_pool_db

BUILD_DIR = Path("data/pool_build")
DEFAULT_IDS = BUILD_DIR / "pool_embedding_ids.txt"
DEFAULT_VECTORS = BUILD_DIR / "pool_embeddings.npy"
VERIFY_SAMPLE = 20
VERIFY_MIN_COSINE = 0.99  # torch fp16(Kaggle)과 onnx(fastembed)의 수치 차이는 이보다 훨씬 작다


def cmd_import(ids_path: Path, vectors_path: Path) -> None:
    ids = ids_path.read_text(encoding="utf-8").split()
    vecs = np.load(vectors_path, mmap_mode="r")  # 0.8GB를 한 번에 메모리에 올리지 않음
    if vecs.shape != (len(ids), embeddings.DIM):
        sys.exit(f"모양이 맞지 않음: ids {len(ids):,}개, vectors {vecs.shape} (기대: ({len(ids)}, {embeddings.DIM}))")
    print(f"import: 파일 {len(ids):,}편")

    init_pool_db()
    with get_connection() as conn:
        register_vector(conn)  # 커서를 만들기 전에 등록해야 커서가 halfvec 타입을 안다
        cur = conn.cursor()
        in_pool = {r["paper_id"] for r in cur.execute("SELECT paper_id FROM pool_papers")}
        rows = [i for i, pid in enumerate(ids) if pid in in_pool]
        print(f"import: 그중 풀에 있는 논문 {len(rows):,}편 (풀 전체 {len(in_pool):,}편)")

        # HNSW에 한 행씩 넣으면 매우 느려서, 인덱스를 지우고 COPY한 뒤 한 번에 다시 만든다.
        cur.execute("DROP INDEX IF EXISTS pool_embeddings_hnsw_idx")
        cur.execute("CREATE TEMP TABLE tmp_emb (paper_id TEXT, embedding halfvec(384)) ON COMMIT DROP")
        start = time.time()
        with cur.copy("COPY tmp_emb (paper_id, embedding) FROM STDIN WITH (FORMAT BINARY)") as copy:
            copy.set_types(["text", "halfvec"])
            for n, i in enumerate(rows, 1):
                copy.write_row([ids[i], HalfVector(vecs[i])])
                if n % 200_000 == 0:
                    print(f"import: {n:,}/{len(rows):,} COPY")
        cur.execute("""
            INSERT INTO pool_embeddings (paper_id, embedding)
                SELECT DISTINCT ON (paper_id) paper_id, embedding FROM tmp_emb
            ON CONFLICT (paper_id) DO UPDATE SET embedding = EXCLUDED.embedding
        """)
        print(f"import: {cur.rowcount:,}행 적재 ({time.time() - start:.0f}초), HNSW 인덱스 생성 중...")

        start = time.time()
        # 106만 편 그래프(약 1.5GB)가 메모리에 다 들어가야 빠르다 (넘치면 디스크 기반으로 느려짐).
        # 병렬 빌드는 이만큼을 /dev/shm에 잡으므로 docker-compose의 shm_size가 이보다 커야 한다.
        cur.execute("SET LOCAL maintenance_work_mem = '2GB'")
        cur.execute("""
            CREATE INDEX pool_embeddings_hnsw_idx
                ON pool_embeddings USING hnsw (embedding halfvec_cosine_ops)
        """)
        print(f"import: HNSW 인덱스 완료 ({time.time() - start:.0f}초)")
    with get_connection() as conn:
        conn.execute("ANALYZE pool_embeddings")

    ok = verify()
    cmd_status()
    if not ok:
        sys.exit("verify 실패: 절반 넘게 다시 계산한 벡터와 다르다. 노트북의 모델/입력 규칙(document_text)이 "
                 "embeddings.py와 같은지 확인할 것. 적재된 벡터는 검색 품질을 망치므로 쓰지 말 것.")


def verify() -> bool:
    """적재된 벡터 일부를 fastembed로 다시 계산해서 같은 모델·같은 입력 규칙으로 만들어졌는지 확인한다."""
    with get_connection() as conn:
        register_vector(conn)
        rows = conn.execute(
            """
            SELECT p.paper_id, p.title, p.abstract, e.embedding
            FROM pool_embeddings e JOIN pool_papers p USING (paper_id)
            ORDER BY random() LIMIT %s
            """,
            (VERIFY_SAMPLE,),
        ).fetchall()
    if not rows:
        print("verify: 적재된 임베딩이 없음")
        return False
    stored = np.array([r["embedding"].to_numpy() for r in rows], dtype=np.float32)
    fresh = embeddings.embed_documents([embeddings.document_text(r["title"], r["abstract"]) for r in rows])
    cos = (stored * fresh).sum(axis=1) / np.linalg.norm(stored, axis=1)
    low = [(r["paper_id"], round(float(c), 4)) for r, c in zip(rows, cos) if c < VERIFY_MIN_COSINE]
    print(f"verify: {len(rows)}편 다시 계산 - 코사인 최소 {cos.min():.4f}, 평균 {cos.mean():.4f}")
    if low:
        # 몇 편은 Kaggle 데이터셋 쪽 초록이 수정본이라 다를 수 있다. 대부분이 낮으면 모델/입력 규칙 불일치.
        print(f"verify: 기준({VERIFY_MIN_COSINE}) 미만 {len(low)}편: {low}")
    return len(low) <= len(rows) // 2


QUEUE_BATCH = 256  # 한 번에 꺼내 계산하고 커밋하는 논문 수 - 중간에 끊겨도 앞 배치는 남는다


def cmd_embed_queue(limit: int | None) -> None:
    init_pool_db()
    total = 0
    start = time.time()
    while limit is None or total < limit:
        size = QUEUE_BATCH if limit is None else min(QUEUE_BATCH, limit - total)
        with get_connection() as conn:
            register_vector(conn)
            rows = conn.execute(
                """
                SELECT p.paper_id, p.title, p.abstract FROM pool_papers p
                WHERE NOT EXISTS (SELECT 1 FROM pool_embeddings e WHERE e.paper_id = p.paper_id)
                ORDER BY p.created_at, p.paper_id
                LIMIT %s
                """,
                (size,),
            ).fetchall()
            if not rows:
                break
            vecs = embeddings.embed_documents(
                [embeddings.document_text(r["title"], r["abstract"]) for r in rows]
            )
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO pool_embeddings (paper_id, embedding) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                    [(r["paper_id"], HalfVector(v)) for r, v in zip(rows, vecs)],
                )
        total += len(rows)
        print(f"embed-queue: {total:,}편 ({time.time() - start:.0f}초)")
    print(f"embed-queue: 이번 실행 {total:,}편 임베딩")
    cmd_status()


def cmd_status() -> None:
    with get_connection() as conn:
        row = conn.execute("""
            SELECT (SELECT count(*) FROM pool_papers) AS papers,
                   (SELECT count(*) FROM pool_embeddings) AS embedded
        """).fetchone()
    print(f"[임베딩] {row['embedded']:,} / {row['papers']:,}편 (대기열 {row['papers'] - row['embedded']:,}편)")


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("import")
    p.add_argument("--ids", type=Path, default=DEFAULT_IDS)
    p.add_argument("--vectors", type=Path, default=DEFAULT_VECTORS)
    p = sub.add_parser("embed-queue")
    p.add_argument("--limit", type=int, default=None, help="이번 실행에서 임베딩할 최대 논문 수")
    sub.add_parser("status")
    args = parser.parse_args()
    if args.cmd == "import":
        cmd_import(args.ids, args.vectors)
    elif args.cmd == "embed-queue":
        cmd_embed_queue(args.limit)
    else:
        cmd_status()


if __name__ == "__main__":
    main()
