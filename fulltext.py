"""
논문 전문 수집 + 청킹 (로드맵 7-3).

소스 순서: arXiv HTML(arxiv.org/html) -> ar5iv(옛 논문) -> PDF 텍스트(pypdf).
앞의 둘은 LaTeX을 LaTeXML로 변환한 HTML이라 섹션·표·수식 구조가 살아 있다. HTML 변환이 실패한 논문
(실측 최신 논문 8편 중 1편)은 PDF에서 글자만 뽑는다 - 섹션 구조는 없지만 본문 검색은 된다
(GROBID 대신 이 방식으로 결정, 2026-12-18 사용자 결정. 품질이 문제되면 GROBID로 교체).

청킹 규칙 (CLAUDE.md "논문 분석 에이전트"):
- 최상위 섹션 경계에서 나눈다. 하위 섹션 제목이 나오면 새 청크를 시작한다.
- 표·수식은 바로 앞 문단과 같은 청크에 둔다 (수식은 LaTeX 원문 alttext로, 표는 캡션 + 행을 " | "로).
- 청크는 약 CHUNK_CHARS자 - bge-small 입력 한도(512토큰 ≈ 2000자)보다 작게 잡았다.
- 참고문헌(bibliography)은 넣지 않는다 - 레퍼런스는 paper_references가 따로 맡는다.
"""

import io
import re
from dataclasses import dataclass

from bs4 import BeautifulSoup
from pypdf import PdfReader

from arxiv_client import arxiv_get

CHUNK_CHARS = 1500        # 청크 목표 크기. 문단 하나가 이보다 길면 문장 단위로 자른다
TABLE_MAX_CHARS = 2000    # 큰 표는 잘라 넣는다 (행이 수백 개인 부록 표 등)
MIN_CHUNKS = 3            # HTML을 받았는데 청크가 이보다 적으면 변환 실패 페이지로 보고 다음 소스로


@dataclass
class Chunk:
    section: str | None
    content: str


def fetch_fulltext(paper_id: str) -> tuple[str, list[Chunk]]:
    """반환: (source, chunks). source는 'arxiv_html' | 'ar5iv' | 'pdf' | 'none'."""
    for source, url in (
        ("arxiv_html", f"https://arxiv.org/html/{paper_id}"),
        ("ar5iv", f"https://ar5iv.labs.arxiv.org/html/{paper_id}"),
    ):
        resp = arxiv_get(url)
        if resp is not None and resp.status_code == 200 and "ltx_document" in resp.text:
            chunks = chunk_latexml(resp.text)
            if len(chunks) >= MIN_CHUNKS:
                return source, chunks

    resp = arxiv_get(f"https://arxiv.org/pdf/{paper_id}")
    if resp is not None and resp.status_code == 200 and resp.content[:4] == b"%PDF":
        chunks = chunk_pdf(resp.content)
        if chunks:
            return "pdf", chunks
    return "none", []


# ---------------------------------------------------------------- LaTeXML HTML

_WS = re.compile(r"\s+")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


def _text(el) -> str:
    return _WS.sub(" ", el.get_text(" ", strip=True)).strip()


def _table_text(fig) -> str:
    caption = fig.find(class_="ltx_caption")
    rows = []
    for tr in fig.find_all("tr"):
        cells = [_text(td) for td in tr.find_all(["td", "th"])]
        if any(cells):
            rows.append(" | ".join(cells))
    text = (_text(caption) + "\n" if caption else "") + "\n".join(rows)
    if len(text) > TABLE_MAX_CHARS:
        text = text[:TABLE_MAX_CHARS].rstrip() + " …"
    return text


def chunk_latexml(html: str) -> list[Chunk]:
    soup = BeautifulSoup(html, "lxml")
    # 수식은 MathML 대신 LaTeX 원문(alttext)으로 바꿔야 글자로 읽힌다 ("x_{i}^{2}" 등).
    for m in soup.find_all("math"):
        m.replace_with(f" {m.get('alttext', '')} ")
    for junk in soup.select(".ltx_bibliography, .ltx_page_footer, .ltx_authors, nav, header, footer"):
        junk.decompose()

    chunks: list[Chunk] = []
    abstract = soup.select_one(".ltx_abstract")
    if abstract:
        title = abstract.find(class_="ltx_title")
        if title:
            title.decompose()
        _pack("Abstract", [("para", _text(abstract))], chunks)

    for sec in soup.select("section.ltx_section, section.ltx_appendix"):
        heading = sec.find(class_="ltx_title", recursive=True)
        section_title = _text(heading) if heading else None
        blocks = []
        for el in sec.select("h3.ltx_title, h4.ltx_title, div.ltx_para, figure.ltx_table, figure.ltx_figure"):
            # 이미 고른 블록 안에 들어 있는 요소(문단 안의 표 등)는 바깥 블록 글자에 포함되므로 건너뛴다.
            if el.find_parent(["div", "figure"], class_=["ltx_para", "ltx_table", "ltx_figure"]):
                continue
            if el.name in ("h3", "h4"):
                blocks.append(("heading", _text(el)))
            elif "ltx_table" in el.get("class", []):
                blocks.append(("attach", _table_text(el)))
            elif "ltx_figure" in el.get("class", []):
                caption = el.find(class_="ltx_caption")
                if caption:
                    blocks.append(("attach", _text(caption)))
            else:
                blocks.append(("para", _text(el)))
        _pack(section_title, blocks, chunks)
    return chunks


def _pack(section: str | None, blocks: list[tuple[str, str]], out: list[Chunk]) -> None:
    """한 섹션의 블록들을 청크로 묶는다. heading은 새 청크를 시작하고, attach(표·그림)는 앞 청크에 붙인다."""
    current: list[str] = []
    size = 0

    def flush():
        nonlocal current, size
        if current:
            out.append(Chunk(section, "\n".join(current)))
        current, size = [], 0

    for kind, text in blocks:
        if not text:
            continue
        if kind == "heading":
            flush()
        elif kind == "para" and size + len(text) > CHUNK_CHARS:
            flush()
        if kind == "para" and len(text) > CHUNK_CHARS:
            for piece in _split_long(text):
                if size + len(piece) > CHUNK_CHARS:
                    flush()
                current.append(piece)
                size += len(piece)
            continue
        current.append(text)
        size += len(text)
    flush()


def _split_long(text: str) -> list[str]:
    pieces, buf = [], ""
    for sentence in _SENTENCE_END.split(text):
        if buf and len(buf) + len(sentence) > CHUNK_CHARS:
            pieces.append(buf)
            buf = ""
        buf = f"{buf} {sentence}".strip()
        while len(buf) > CHUNK_CHARS:  # 마침표 없는 아주 긴 덩어리
            pieces.append(buf[:CHUNK_CHARS])
            buf = buf[CHUNK_CHARS:]
    if buf:
        pieces.append(buf)
    return pieces


# ---------------------------------------------------------------- PDF (HTML이 없을 때)

_REFERENCES_HEADING = re.compile(r"\n\s*(References|REFERENCES|Bibliography)\s*\n")


def chunk_pdf(pdf_bytes: bytes) -> list[Chunk]:
    reader = PdfReader(io.BytesIO(pdf_bytes))
    text = "\n".join((page.extract_text() or "") for page in reader.pages)
    # 마지막 "References" 제목 뒤(참고문헌)는 버린다. 부록이 그 뒤에 오면 같이 빠지는 건 감수한다.
    matches = list(_REFERENCES_HEADING.finditer(text))
    if matches:
        text = text[: matches[-1].start()]
    paragraphs = [_WS.sub(" ", p).strip() for p in re.split(r"\n\s*\n", text)]
    if len(paragraphs) <= 1:  # 빈 줄로 문단이 안 나뉘는 PDF가 많다 - 그때는 줄 단위로 이어 붙여 길이로 자른다
        paragraphs = [_WS.sub(" ", text).strip()]
    chunks: list[Chunk] = []
    _pack(None, [("para", p) for p in paragraphs if p], chunks)
    return chunks
