# 공용 논문 풀 최초 일괄 임베딩 - Kaggle 노트북용 (로드맵 7-2).
#
# 로컬 CPU로는 106만 편에 수십 시간이 걸려서, 원본 arXiv 데이터셋이 이미 올라가 있는 Kaggle에서
# 무료 GPU로 한 번만 계산한다. 이후 보강분은 서버가 embeddings.py(fastembed)로 계산한다.
#
# 사용법:
#   1. kaggle.com -> Create -> New Notebook
#   2. 우측 패널 Input -> "+ Add Input" -> "Cornell-University/arxiv" 데이터셋 추가
#   3. Settings -> Accelerator: GPU T4 x2 (또는 P100), Internet: On (모델 다운로드용, 전화번호 인증 필요)
#   4. 이 파일 전체를 셀 하나에 붙여넣고 실행 (약 20~40분 예상)
#   5. 끝나면 우측 Output(/kaggle/working)에서 두 파일을 내려받아 프로젝트의 data/pool_build/에 넣는다
#        pool_embeddings.npy     (N x 384 float16, 약 0.8GB)
#        pool_embedding_ids.txt  (N줄, 위 배열과 같은 순서의 paper_id)
#   6. 로컬에서: uv run python embed_pool.py import
#
# 대상 논문과 입력 문자열 규칙은 load_pool.py(filter)와 embeddings.py(document_text)를 그대로 복사한 것이다.
# 바꾸려면 세 곳을 같이 바꿔야 한다. Kaggle 데이터셋이 로컬 dump보다 최신이면 풀에 없는 논문도
# 조금 섞이는데, import 단계에서 풀에 있는 paper_id만 적재하므로 문제없다.

import json
import os
import time

import numpy as np
import torch
from sentence_transformers import SentenceTransformer

MODEL_NAME = "BAAI/bge-small-en-v1.5"  # embeddings.MODEL_NAME과 같아야 함


def is_target_category(cat):  # load_pool.is_target_category
    return cat.startswith("cs.") or cat.startswith("eess.") or cat == "stat.ML"


def clean(text):  # load_pool._clean
    return " ".join(text.split())


def document_text(title, abstract):  # embeddings.document_text
    return f"{title}. {abstract}"


def find_dump(root="/kaggle/input"):
    # Kaggle은 데이터셋을 /kaggle/input/<slug>/ 또는 /kaggle/input/datasets/<owner>/<slug>/ 등에 붙이고,
    # 하위 폴더가 심볼릭 링크일 수 있어서 glob 대신 링크를 따라가는 os.walk로 찾는다.
    found = []
    for dirpath, _, files in os.walk(root, followlinks=True):
        for name in files:
            if name.startswith("arxiv-metadata") and name.endswith(".json"):
                found.append(os.path.join(dirpath, name))
    if found:
        return sorted(found, key=os.path.getsize)[-1]  # 여러 개면 가장 큰 파일 (전체 snapshot)
    print(f"{root} 안에서 arxiv-metadata*.json을 찾지 못했습니다. 현재 붙어 있는 입력:")
    for dirpath, dirs, files in os.walk(root, followlinks=True):
        depth = dirpath[len(root):].count(os.sep)
        if depth <= 3:
            print("  " * depth + (os.path.basename(dirpath) or root) + "/", files[:5])
    raise FileNotFoundError(
        "오른쪽 패널 Input -> '+ Add Input'에서 'Cornell-University/arxiv' 데이터셋을 추가한 뒤 다시 실행하세요."
    )


dump = find_dump()
ids, texts = [], []
with open(dump, encoding="utf-8") as f:
    for line in f:
        r = json.loads(line)
        abstract = clean(r.get("abstract") or "")
        if not abstract or not any(is_target_category(c) for c in r["categories"].split()):
            continue
        ids.append(r["id"])
        texts.append(document_text(clean(r["title"]), abstract))
print(f"대상 {len(ids):,}편 ({dump})")

model = SentenceTransformer(MODEL_NAME, device="cuda")
model.half()  # T4에서 fp16이 훨씬 빠르고, 저장도 float16(halfvec)이라 손해 없음
model.max_seq_length = 512
print("GPU:", torch.cuda.get_device_name(0))

start = time.time()
emb = model.encode(
    texts,
    batch_size=256,
    normalize_embeddings=True,  # bge는 CLS 풀링 + L2 정규화 (fastembed와 동일)
    convert_to_numpy=True,
    show_progress_bar=True,
)
print(f"임베딩 {emb.shape} - {(time.time() - start) / 60:.1f}분")

np.save("/kaggle/working/pool_embeddings.npy", emb.astype(np.float16))
with open("/kaggle/working/pool_embedding_ids.txt", "w", encoding="utf-8") as f:
    f.write("\n".join(ids) + "\n")
print("저장 완료: /kaggle/working/pool_embeddings.npy, pool_embedding_ids.txt")
