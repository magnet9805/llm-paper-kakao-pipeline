"""
발송 파이프라인 (로드맵 7-3): 발송 결정(새벽) -> 자료 준비(비동기) -> 발송(아침).

예전 POST /api/send-now는 "결정"과 "발송"을 한 번에 했다. 7번 "AI와 함께 읽기"는 발송 논문의
전문·레퍼런스·브리핑이 필요하고 이걸 만드는 데 논문당 수 분이 걸리므로, 새벽에 보낼 논문을 정하고
(decide) 그 자료를 미리 만들어 두었다가(prepare) 아침에 보낸다(deliver).

    uv run python dispatch.py decide  [--date YYYY-MM-DD] [--hf-date YYYY-MM-DD]
        사용자별로 HF Daily Papers에서 보낼 논문을 정해 send_plans(planned)에 넣고 150자 요약을 만든다.
        --hf-date를 안 주면 collector 규칙대로 어제(비어 있으면 그 전날) 논문을 본다.
    uv run python dispatch.py prepare [--date ...]
        그날 결정된 논문들의 전문·레퍼런스·중요 레퍼런스 전문·브리핑을 만든다 (paper_prep.py).
    uv run python dispatch.py deliver [--date ...]
        planned 논문을 카카오톡으로 보내고 sent로 바꾼다. 자료 준비가 덜 끝났어도 보낸다 -
        메시지에 필요한 건 요약뿐이고, 자료는 "AI와 함께 읽기"를 열 때 필요하다.
    uv run python dispatch.py status  [--date ...]

--date(결정한 날 = 보낼 날)의 기본값은 오늘. 매일 자동 실행(새벽 decide+prepare, 아침 deliver)은
로드맵 8번(EventBridge)에서 붙이고, 그 전까지는 이 CLI나 마이페이지의 "지금 받아보기"(send-now)로 돌린다.
"""

import argparse
import logging
from datetime import date

from dotenv import load_dotenv

from collector import fetch_top_daily_papers, filter_by_keywords
from db import (
    add_send_plans,
    get_connection,
    get_planned_paper_ids,
    get_sent_paper_ids,
    get_user,
    init_db,
    list_keyword_groups,
    list_send_plans,
    list_user_ids,
    mark_papers_sent,
    set_send_plan_status,
)
from kakao_sender import refresh_user_access_token, send_papers
from paper_prep import ensure_in_pool, prepare_paper
from pool_db import init_pool_db
from summarizer import SummaryQuotaExceededError, summarize_papers

log = logging.getLogger(__name__)

TOP_N_CANDIDATES = 30  # HF Daily Papers에서 볼 상위 후보 개수 (main.py와 동일한 값)
PAPERS_PER_SEND = 3    # 사용자 1명에게 한 번에 보낼 논문 개수


def clusters_from_keyword_groups(groups: list[dict]) -> dict[str, list[str]]:
    """
    DB의 키워드 그룹들을 collector.filter_by_keywords()가 이해하는 "클러스터" 형태로 바꾼다.
    그룹 하나 = 클러스터 하나(그룹 제목이 클러스터 이름), 그룹 내 키워드는 OR 매칭.
    is_active=False로 꺼둔 그룹은 제외한다 (2-5 그룹별 발송 on/off).
    """
    return {
        g["title"]: [kw["text"].lower() for kw in g["keywords"]]
        for g in groups
        if g["keywords"] and g.get("is_active", True)
    }


# ---------------------------------------------------------------- 요약 (논문 단위)

def _summaries(paper_ids: list[str]) -> dict[str, str]:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT paper_id, summary FROM paper_materials WHERE paper_id = ANY(%s) AND summary IS NOT NULL",
            (paper_ids,),
        ).fetchall()
    return {r["paper_id"]: r["summary"] for r in rows}


def summarize_missing(papers: list[dict]) -> bool:
    """
    papers: [{hf_id, title, abstract}]. 150자 요약이 없는 논문만 요약해서 paper_materials에 저장한다
    (같은 논문을 여러 사용자가 받아도 Gemini 호출은 1번). 반환: 무료 한도 초과로 멈췄으면 False.
    """
    done = _summaries([p["hf_id"] for p in papers])
    todo = [p for p in papers if p["hf_id"] not in done]
    if not todo:
        return True
    ensure_in_pool([{"paper_id": p["hf_id"], "title": p["title"], "abstract": p["abstract"]} for p in todo],
                   source="arxiv_api")
    for p in todo:
        try:
            summary = summarize_papers([p])[0]["summary"]
        except SummaryQuotaExceededError:
            log.warning("요약 무료 한도 초과 - 남은 %d편은 다음 실행에서 요약합니다", len(todo))
            return False
        with get_connection() as conn:
            conn.execute(
                """
                INSERT INTO paper_materials (paper_id, summary) VALUES (%s, %s)
                ON CONFLICT (paper_id) DO UPDATE SET summary = EXCLUDED.summary, updated_at = now()
                """,
                (p["hf_id"], summary),
            )
    return True


# ---------------------------------------------------------------- 1. 발송 결정 (새벽)

def decide(plan_date: date | None = None, hf_date: str | None = None,
           user_ids: list[int] | None = None) -> dict:
    """
    반환: {"plans": {user_id: [hf_id, ...]}, "no_groups": [user_id], "summaries_ok": bool}
    이미 sent_papers에 있거나 아직 보내지 않은(planned) 논문은 다시 고르지 않는다.
    """
    plan_date = plan_date or date.today()
    raw = fetch_top_daily_papers(target_date=hf_date, top_n=TOP_N_CANDIDATES)
    by_id = {p["hf_id"]: p for p in raw}
    plans: dict[int, list[str]] = {}
    no_groups: list[int] = []
    for uid in (list_user_ids() if user_ids is None else user_ids):
        clusters = clusters_from_keyword_groups(list_keyword_groups(uid))
        if not clusters:
            no_groups.append(uid)
            continue
        seen = get_sent_paper_ids(uid) | get_planned_paper_ids(uid)
        picked = filter_by_keywords(raw, clusters=clusters, seen_ids=seen)[:PAPERS_PER_SEND]
        add_send_plans(uid, plan_date, picked)
        plans[uid] = [p["hf_id"] for p in picked]

    picked_ids = sorted({pid for ids in plans.values() for pid in ids})
    ok = summarize_missing([by_id[pid] for pid in picked_ids])
    log.info("decide %s: 사용자 %d명, 논문 %d편 결정 (그룹 없음 %d명)", plan_date, len(plans),
             len(picked_ids), len(no_groups))
    return {"plans": plans, "no_groups": no_groups, "summaries_ok": ok}


# ---------------------------------------------------------------- 2. 자료 준비 (비동기)

def prepare(plan_date: date | None = None, paper_ids: list[str] | None = None) -> dict:
    """그날 결정된 논문 중 자료 준비가 안 끝난 논문을 준비한다. 반환: {"ok": [...], "failed": [...]}"""
    plan_date = plan_date or date.today()
    if paper_ids is None:
        paper_ids = sorted({p["hf_id"] for p in list_send_plans(plan_date)})
    with get_connection() as conn:
        done = {r["paper_id"] for r in conn.execute(
            "SELECT paper_id FROM paper_materials WHERE paper_id = ANY(%s) AND prepared_at IS NOT NULL",
            (paper_ids,),
        )}
    result = {"ok": [], "failed": []}
    for pid in paper_ids:
        if pid in done:
            continue
        result["ok" if prepare_paper(pid) else "failed"].append(pid)
    return result


# ---------------------------------------------------------------- 3. 발송 (아침)

def deliver(plan_date: date | None = None, user_ids: list[int] | None = None) -> dict:
    """
    planned 논문을 사용자별로 카카오톡 발송. 요약이 아직 없으면(결정 때 무료 한도 초과) 먼저 요약을 시도하고,
    그래도 없는 논문은 planned로 남겨 다음 deliver에서 보낸다.
    반환: {"sent": {user_id: [title, ...]}, "failed": {user_id: error}, "waiting_summary": int}
    """
    plan_date = plan_date or date.today()
    plans = list_send_plans(plan_date, status="planned", user_ids=user_ids)
    if not plans:
        return {"sent": {}, "failed": {}, "waiting_summary": 0}

    with get_connection() as conn:
        abstracts = {r["paper_id"]: r["abstract"] for r in conn.execute(
            "SELECT paper_id, abstract FROM pool_papers WHERE paper_id = ANY(%s)",
            (list({p["hf_id"] for p in plans}),),
        )}
    summarize_missing([
        {"hf_id": p["hf_id"], "title": p["title"], "abstract": abstracts.get(p["hf_id"], "")}
        for p in {p["hf_id"]: p for p in plans}.values() if p["hf_id"] in abstracts
    ])
    summaries = _summaries(list({p["hf_id"] for p in plans}))

    result = {"sent": {}, "failed": {}, "waiting_summary": 0}
    by_user: dict[int, list[dict]] = {}
    for p in plans:
        if p["hf_id"] in summaries:
            by_user.setdefault(p["user_id"], []).append(p)
        else:
            result["waiting_summary"] += 1

    for uid, rows in by_user.items():
        try:
            token = refresh_user_access_token(get_user(uid))
            send_papers(
                [{"title": r["title"], "url": r["url"], "summary": summaries[r["hf_id"]],
                  "matched_clusters": r["matched_clusters"]} for r in rows],
                token,
            )
        except Exception as e:
            log.exception("발송 실패: user %s", uid)
            set_send_plan_status([r["id"] for r in rows], "failed", f"{e.__class__.__name__}: {e}"[:500])
            result["failed"][uid] = str(e)
            continue
        mark_papers_sent(uid, [r["hf_id"] for r in rows])
        set_send_plan_status([r["id"] for r in rows], "sent")
        result["sent"][uid] = [r["title"] for r in rows]
    return result


# ---------------------------------------------------------------- CLI

def cmd_status(plan_date: date) -> None:
    plans = list_send_plans(plan_date)
    ids = sorted({p["hf_id"] for p in plans})
    with get_connection() as conn:
        mats = {r["paper_id"]: r for r in conn.execute(
            """
            SELECT m.paper_id, m.summary IS NOT NULL AS has_summary, m.briefing IS NOT NULL AS has_briefing,
                   m.fulltext_source, m.prepared_at, m.error,
                   (SELECT count(*) FROM fulltext_chunks c WHERE c.paper_id = m.paper_id) AS chunks,
                   (SELECT count(*) FROM paper_references r WHERE r.paper_id = m.paper_id) AS refs
            FROM paper_materials m WHERE m.paper_id = ANY(%s)
            """,
            (ids,),
        )}
    by_status: dict[str, int] = {}
    for p in plans:
        by_status[p["status"]] = by_status.get(p["status"], 0) + 1
    print(f"[{plan_date}] 발송 계획 {len(plans)}건 {by_status}, 논문 {len(ids)}편")
    for pid in ids:
        m = mats.get(pid)
        if not m:
            print(f"  {pid}: 자료 없음")
            continue
        state = "준비 완료" if m["prepared_at"] else ("실패: " + m["error"] if m["error"] else "준비 전")
        print(f"  {pid}: 요약 {'O' if m['has_summary'] else 'X'}, 전문 {m['fulltext_source']}({m['chunks']}청크), "
              f"레퍼런스 {m['refs']}, 브리핑 {'O' if m['has_briefing'] else 'X'} - {state}")


def main() -> None:
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # OpenAlex URL의 api_key가 로그에 찍히지 않게
    logging.getLogger("google_genai").setLevel(logging.WARNING)  # 호출마다 찍히는 "AFC is enabled ..." 숨김
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("decide", "prepare", "deliver", "status"):
        p = sub.add_parser(name)
        p.add_argument("--date", type=date.fromisoformat, default=date.today(), help="결정/발송 날짜 (기본: 오늘)")
        if name == "decide":
            p.add_argument("--hf-date", default=None, help="HF Daily Papers 날짜 (기본: 어제부터 거슬러 올라감)")
    args = parser.parse_args()

    init_db()
    init_pool_db()
    if args.cmd == "decide":
        r = decide(args.date, args.hf_date)
        print(f"결정: {r['plans']}, 키워드 그룹 없음: {r['no_groups']}, 요약 {'완료' if r['summaries_ok'] else '한도 초과로 일부 남음'}")
    elif args.cmd == "prepare":
        print(prepare(args.date))
    elif args.cmd == "deliver":
        print(deliver(args.date))
    cmd_status(args.date)


if __name__ == "__main__":
    main()
