"""
임베딩 모델 설정과 계산 (로드맵 7-2~).

모델: BAAI/bge-small-en-v1.5 (384차원) - 선택 이유는 CLAUDE.md "미결 사항"의 임베딩 모델 항목.
공용 풀 초록, 7-3 전문 청크, 검색 쿼리가 전부 이 모듈을 거쳐야 같은 공간의 벡터가 된다.

최초 106만 편은 Kaggle GPU(notebooks/kaggle_embed_pool.py, sentence-transformers)로 계산했고,
이후 보강분과 쿼리는 여기서 fastembed(ONNX, CPU)로 계산한다. 두 구현 모두 CLS 풀링 + L2 정규화라
같은 벡터가 나온다 (embed_pool.py import가 적재 후 일부를 다시 계산해 일치를 확인한다).
"""

from functools import lru_cache

import numpy as np

MODEL_NAME = "BAAI/bge-small-en-v1.5"
DIM = 384
# bge 규칙: 검색 쿼리에만 붙이고, 문서(제목+초록)에는 붙이지 않는다.
QUERY_PREFIX = "Represent this sentence for searching relevant passages: "


def document_text(title: str, abstract: str) -> str:
    """
    공용 풀 논문 하나를 임베딩할 때의 입력 문자열.
    notebooks/kaggle_embed_pool.py에 같은 규칙이 복사돼 있다 - 바꾸면 양쪽을 같이 바꾸고 전체를 다시 계산해야 한다.
    """
    return f"{title}. {abstract}"


@lru_cache(maxsize=1)
def _model():
    # import가 무겁고(onnxruntime) 첫 호출 때 모델 파일(약 130MB)을 받으므로 실제로 쓸 때 로드한다.
    from fastembed import TextEmbedding
    return TextEmbedding(MODEL_NAME)


def embed_documents(texts: list[str], batch_size: int = 32) -> np.ndarray:
    """(len(texts), DIM) float32, 행마다 L2 정규화돼 있음."""
    if not texts:
        return np.zeros((0, DIM), dtype=np.float32)
    return np.asarray(list(_model().embed(texts, batch_size=batch_size)), dtype=np.float32)


def embed_query(query: str) -> np.ndarray:
    return embed_documents([QUERY_PREFIX + query])[0]
