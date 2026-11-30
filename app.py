import os
import sys
import json
import glob
import time
import hmac
import sqlite3
from datetime import datetime
from contextlib import closing
import pandas as pd
from flask import Flask, Response, render_template, request, redirect, url_for, flash, abort, session, jsonify
from markupsafe import Markup, escape
from dotenv import load_dotenv

load_dotenv()  # .env의 KAKAO_REST_API_KEY, RE_MODEL_DIR 등을 환경변수로 읽는다.
from concurrent.futures import ThreadPoolExecutor

from place_search import find_candidates, PlaceSearchError
from place_url import looks_like_url, parse_place_url, PlaceUrlError
from crawling import NaverMapCrawler, KakaoMapCrawler
from re_ai import analysis as ai
from jobs import JobRunner, JobError

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "dev-secret-key-change-in-prod")
DB_PATH = "reviews.db"
jobs = JobRunner(max_parallel=int(os.environ.get("RE_MAX_JOBS", "2")))

# 팀원에게 공개할 때 쓰는 접속 비밀번호 (브라우저 기본 로그인 창). 비워 두면 비밀번호 없이 열린다.
ACCESS_USER = os.environ.get("RE_USER", "re")
ACCESS_PASSWORD = os.environ.get("RE_PASSWORD", "")


@app.before_request
def require_password():
    if not ACCESS_PASSWORD:
        return None
    auth = request.authorization
    # 한글 비밀번호도 비교할 수 있게 bytes로 비교한다.
    if (auth and hmac.compare_digest((auth.username or "").encode(), ACCESS_USER.encode())
            and hmac.compare_digest((auth.password or "").encode(), ACCESS_PASSWORD.encode())):
        return None
    return Response("접속 비밀번호가 필요합니다.", 401, {"WWW-Authenticate": 'Basic realm="RE review", charset="UTF-8"'})
jobs.on_error = lambda exc: app.logger.exception("백그라운드 분석 실패", exc_info=exc)
CSV_PATH = "all_stores_reviews.csv"


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def dummy_ai_analysis(reviews):
    """CSV 초기 적재용 별점 집계. AI 분석은 매장 화면을 처음 열 때 recalculate_place_stats에서 한다."""
    if not reviews:
        return {
            "summary": "분석할 리뷰 데이터가 아직 없습니다.",
            "total_count": 0,
            "avg_rating": "-",
        }

    ratings = []
    for r in reviews:
        val = r["Rating"] if isinstance(r, dict) else r["rating"]
        try:
            if val is not None and str(val).strip() != "":
                ratings.append(float(val))
        except ValueError:
            pass

    avg_rating = f"{sum(ratings) / len(ratings):.2f}" if ratings else "-"
    summary = (
        f"총 {len(reviews)}개의 리뷰가 수집되었습니다 (평균 평점: {avg_rating}). "
        "AI 분석은 매장 화면을 열 때 실행됩니다."
    )
    return {
        "summary": summary,
        "total_count": len(reviews),
        "avg_rating": avg_rating,
    }


def save_place_and_reviews(store_name, review_rows):
    """매장 및 크롤링 리뷰를 DB에 저장하고 AI 종합 분석 결과 생성"""
    conn = get_db()
    cur = conn.cursor()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    analysis = dummy_ai_analysis(review_rows)

    cur.execute(
        """
        INSERT INTO places (store_name, summary, avg_rating, review_count, updated_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(store_name) DO UPDATE SET
            summary = excluded.summary,
            avg_rating = excluded.avg_rating,
            review_count = excluded.review_count,
            updated_at = excluded.updated_at
        """,
        (
            store_name,
            analysis["summary"],
            analysis["avg_rating"],
            analysis["total_count"],
            now,
        ),
    )

    cur.execute("SELECT id FROM places WHERE store_name = ?", (store_name,))
    place_id = cur.fetchone()["id"]

    # 기존 크롤링 리뷰 중복 방지를 위해 삭제 후 재삽입 (갱신 시 깔끔함)
    cur.execute("DELETE FROM crawled_reviews WHERE place_id = ?", (place_id,))

    for row in review_rows:
        rating_raw = row.get("Rating", "")
        rating_str = "" if pd.isna(rating_raw) else str(rating_raw).strip()
        cur.execute(
            """
            INSERT INTO crawled_reviews (place_id, platform, review, rating, review_date)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                place_id,
                str(row.get("Platform", "")).strip(),
                str(row.get("Review", "")).strip(),
                rating_str,
                str(row.get("Date", "")).strip(),
            ),
        )

    conn.commit()
    conn.close()


def seed_from_csv_if_empty():
  """DB가 비어 있을 때 review_data/all_stores_reviews_*.csv 파일들을 모두 적재"""
  conn = get_db()
  cur = conn.cursor()
  cur.execute("SELECT COUNT(*) AS cnt FROM places")
  count = cur.fetchone()["cnt"]
  conn.close()

  if count > 0:
    return

  csv_files = sorted(glob.glob(os.path.join("review_data", "all_stores_reviews*.csv")))
  if not csv_files:
    return

  for csv_path in csv_files:
    df = pd.read_csv(csv_path)
    if df.empty or "Store" not in df.columns:
      continue
    print(f"[INIT] '{csv_path}' 적재 중 ({len(df)}행)...")
    for store_name, group in df.groupby("Store"):
      records = group.to_dict(orient="records")
      save_place_and_reviews(str(store_name).strip(), records)

  print("[INIT] 전체 CSV DB 적재 완료.")


def init_db():
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS places (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            store_name TEXT UNIQUE NOT NULL,
            summary TEXT,
            avg_rating TEXT,
            review_count INTEGER DEFAULT 0,
            updated_at TEXT
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS crawled_reviews (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            place_id INTEGER NOT NULL,
            platform TEXT,
            review TEXT,
            rating TEXT,
            review_date TEXT,
            FOREIGN KEY (place_id) REFERENCES places (id)
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS user_reviews (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            place_id INTEGER NOT NULL,
            nickname TEXT NOT NULL,
            rating REAL NOT NULL,
            content TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY (place_id) REFERENCES places (id)
        )
        """
    )
    cur.execute("""
        CREATE TABLE IF NOT EXISTS map_places (
            kakao_id TEXT PRIMARY KEY,
            place_id INTEGER NOT NULL UNIQUE REFERENCES places(id),
            name TEXT NOT NULL, address TEXT NOT NULL, lot TEXT NOT NULL
        )
    """)
    # 네이버 매장 번호 ↔ 매장. 카카오·네이버 어느 URL로 들어와도 같은 매장 기록을 연다.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS naver_places (
            naver_id TEXT PRIMARY KEY,
            place_id INTEGER NOT NULL UNIQUE REFERENCES places(id),
            name TEXT NOT NULL
        )
    """)
    # 기존 reviews.db에도 AI 분석 캐시 컬럼을 추가한다.
    for table, column in (("crawled_reviews", "ai_json"), ("user_reviews", "ai_json"), ("places", "analysis")):
        columns = {r["name"] for r in cur.execute(f"PRAGMA table_info({table})")}
        if column not in columns:
            cur.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
    conn.commit()
    conn.close()
    seed_from_csv_if_empty()
    if not ai.available():
        print(f"[AI] 모델 없이 실행합니다 (별점 집계만 표시): {ai.load_error()}")


def _with_crawler(crawler_type, target_count, work, default):
    crawler = None
    try:
        crawler = crawler_type(headless=True, target_count=target_count)
        return work(crawler)
    except Exception as exc:
        app.logger.warning("%s 수집 실패: %s", crawler_type.__name__, exc)
        return default
    finally:
        if crawler:
            crawler.close()


def _naver_task(kakao_info, naver_id, target_count):
    """반환: (네이버 매장 정보 {naver_id, name, address} 또는 None, 리뷰 목록)"""
    if naver_id:
        return _with_crawler(NaverMapCrawler, target_count, lambda c: c.crawl_place_id(naver_id), (None, []))

    def by_name(c):
        reviews = c.crawl(kakao_info["name"], addresses=(kakao_info["address"], kakao_info["lot"]))
        info = {"naver_id": c.last_place_id, "name": kakao_info["name"], "address": kakao_info["address"]}
        return (info if c.last_place_id else None), reviews
    return _with_crawler(NaverMapCrawler, target_count, by_name, (None, []))


def _kakao_task(kakao_id, kakao_info, naver_info, target_count):
    """반환: (카카오 매장 정보 {id, name, address, lot} 또는 None, 리뷰 목록)"""
    def work(c):
        if kakao_id and kakao_info:
            return kakao_info, c.crawl(kakao_info["name"], kakao_id=kakao_id)
        if kakao_id:
            return c.crawl_place_id(kakao_id)
        found = c.find_place_id(naver_info["name"], naver_info["address"])
        return c.crawl_place_id(found) if found else (None, [])
    return _with_crawler(KakaoMapCrawler, target_count, work, (None, []))


def collect_reviews(kakao_id=None, kakao_info=None, naver_id=None, target_count=50, progress=lambda stage: None):
    """카카오·네이버에서 같은 매장의 리뷰를 모은다. 반환: (kakao_info, naver_info, 리뷰 목록)

    - 카카오 정보(이름·주소)를 이미 알면 두 플랫폼을 동시에 수집
    - 카카오 URL만 있으면 카카오 페이지에서 이름·주소를 읽은 뒤 네이버에서 같은 매장을 찾음
    - 네이버 URL만 있으면 네이버 페이지에서 이름·주소를 읽은 뒤 카카오에서 같은 매장을 찾음
    """
    if kakao_info or (kakao_id and naver_id):
        progress("카카오맵·네이버 지도 리뷰 수집 중")
        with ThreadPoolExecutor(max_workers=2) as executor:
            kakao = executor.submit(_kakao_task, kakao_id, kakao_info, None, target_count)
            naver = executor.submit(_naver_task, kakao_info, naver_id, target_count)
            (kakao_info, kakao_reviews), (naver_info, naver_reviews) = kakao.result(), naver.result()
    elif kakao_id:
        progress("카카오맵에서 매장 정보·리뷰 수집 중")
        kakao_info, kakao_reviews = _kakao_task(kakao_id, None, None, target_count)
        if not kakao_info:
            raise JobError("카카오맵에서 매장 정보를 읽지 못했습니다. URL을 확인해 주세요.")
        progress("네이버 지도에서 같은 매장 리뷰 수집 중")
        naver_info, naver_reviews = _naver_task(kakao_info, None, target_count)
    elif naver_id:
        progress("네이버 지도에서 매장 정보·리뷰 수집 중")
        naver_info, naver_reviews = _naver_task(None, naver_id, target_count)
        if not naver_info:
            raise JobError("네이버 지도에서 매장 정보를 읽지 못했습니다. URL을 확인해 주세요.")
        progress("카카오맵에서 같은 매장 리뷰 수집 중")
        kakao_info, kakao_reviews = _kakao_task(None, None, naver_info, target_count)
    else:
        raise ValueError("kakao_id, kakao_info, naver_id 중 하나는 있어야 합니다.")
    return kakao_info, naver_info, kakao_reviews + naver_reviews


def find_place_id(conn, kakao_id=None, naver_id=None):
    if kakao_id:
        row = conn.execute("SELECT place_id FROM map_places WHERE kakao_id = ?", (kakao_id,)).fetchone()
        if row:
            return row["place_id"]
    if naver_id:
        row = conn.execute("SELECT place_id FROM naver_places WHERE naver_id = ?", (naver_id,)).fetchone()
        if row:
            return row["place_id"]
    return None


def save_store(kakao_info, naver_info, reviews):
    """수집 결과를 저장하고 AI 판독까지 마친 뒤 (place_id, 새로 추가된 리뷰 수)를 반환"""
    kakao_id = kakao_info["id"] if kakao_info else None
    naver_id = naver_info["naver_id"] if naver_info else None
    name = (kakao_info or naver_info)["name"]
    with closing(get_db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        place_id = find_place_id(conn, kakao_id, naver_id)
        if place_id is None:
            # places.store_name은 기존 스키마의 UNIQUE 키다. 표시 이름은 map_places / naver_places에 보관한다.
            key = f"kakao:{kakao_id}" if kakao_id else f"naver:{naver_id}"
            place_id = conn.execute("INSERT INTO places (store_name) VALUES (? || ':' || hex(randomblob(16)))",
                                    (key,)).lastrowid
        # 이미 다른 매장에 연결된 ID는 그대로 둔다 (OR IGNORE).
        if kakao_id:
            conn.execute("""INSERT OR IGNORE INTO map_places (kakao_id, place_id, name, address, lot)
                            VALUES (?, ?, ?, ?, ?)""",
                         (kakao_id, place_id, kakao_info["name"], kakao_info["address"], kakao_info["lot"]))
        if naver_id:
            conn.execute("INSERT OR IGNORE INTO naver_places (naver_id, place_id, name) VALUES (?, ?, ?)",
                         (naver_id, place_id, naver_info["name"]))
        added = append_new_crawled_reviews(conn.cursor(), place_id, reviews)
        recalculate_place_stats(conn.cursor(), place_id, name)
    return place_id, added


def run_collect_job(progress, q=None, target_count=50, refresh=False, **identity):
    kakao_info, naver_info, reviews = collect_reviews(target_count=target_count, progress=progress, **identity)
    if not kakao_info and not naver_info:
        raise JobError("매장 정보를 읽지 못했습니다. 잠시 후 다시 시도해 주세요.")
    progress(f"리뷰 {len(reviews)}건 AI 판독 중")
    place_id, added = save_store(kakao_info, naver_info, reviews)
    platforms = [p for p, info in (("카카오맵", kakao_info), ("네이버 지도", naver_info)) if info]
    if refresh:
        message, category = ((f"새 리뷰 {added}건을 추가하고 최신 상태로 갱신했습니다.", "success") if added else
                             ("새로 추가된 리뷰가 없습니다. 기존 리뷰와 업데이트 시각을 최신화했습니다.", "info"))
    elif reviews:
        message, category = f"{' · '.join(platforms)}에서 리뷰 {len(reviews)}건을 모아 판독했습니다.", "success"
    else:
        message, category = "매장 리뷰를 가져오지 못했습니다. 최신 리뷰 확인으로 다시 시도해 주세요.", "warning"
    return {"place_id": place_id, "message": message, "category": category, "q": q}


def start_collect(key, title, **kwargs):
    job_id = jobs.start(key, title, lambda progress: run_collect_job(progress, **kwargs))
    return redirect(url_for("job_page", job_id=job_id), code=303)


def analyze_place_url(url):
    """매장 URL → 리뷰 수집 → AI 판독 → 결과 화면. 이미 분석한 매장이면 저장된 결과를 연다."""
    def fail(message, status):
        return render_template("choose.html", query=url, candidates=[], error=message), status

    if len(url) > 2000:
        return fail("URL이 너무 깁니다.", 400)
    try:
        platform, pid = parse_place_url(url)
    except PlaceUrlError as exc:
        return fail(str(exc), 400)

    identity = {"kakao_id": pid} if platform == "kakao" else {"naver_id": pid}
    with closing(get_db()) as conn:
        place_id = find_place_id(conn, **identity)
    if place_id:
        return redirect(url_for("result", place_id=place_id))
    label = "카카오맵" if platform == "kakao" else "네이버 지도"
    return start_collect(("url", platform, pid), f"{label} 매장 {pid}", **identity)


def append_new_crawled_reviews(cur, place_id, review_rows):
    """기존 리뷰와 중복되지 않는 새 크롤링 리뷰만 추가하고 추가된 건수를 반환"""
    cur.execute(
        "SELECT platform, review, review_date FROM crawled_reviews WHERE place_id = ?",
        (place_id,),
    )
    existing_keys = {
        (
            str(r["platform"] or "").strip(),
            str(r["review"] or "").strip(),
            str(r["review_date"] or "").strip(),
        )
        for r in cur.fetchall()
    }

    added_count = 0
    for row in review_rows:
        platform = str(row.get("Platform", "")).strip()
        review_text = str(row.get("Review", "")).strip()
        review_date = str(row.get("Date", "")).strip()
        rating_raw = row.get("Rating", "")
        rating_str = "" if pd.isna(rating_raw) else str(rating_raw).strip()

        if not review_text:
            continue

        key = (platform, review_text, review_date)
        if key in existing_keys:
            continue

        cur.execute(
            """
            INSERT INTO crawled_reviews (place_id, platform, review, rating, review_date)
            VALUES (?, ?, ?, ?, ?)
            """,
            (place_id, platform, review_text, rating_str, review_date),
        )
        existing_keys.add(key)
        added_count += 1

    return added_count

def recalculate_place_stats(cur, place_id, store_name):
    """crawled_reviews + user_reviews 기준으로 review_count, avg_rating, summary 갱신"""
    cur.execute(
        "SELECT platform, review, rating, review_date FROM crawled_reviews WHERE place_id = ?",
        (place_id,),
    )
    crawled_rows = cur.fetchall()

    cur.execute(
        "SELECT rating FROM user_reviews WHERE place_id = ?",
        (place_id,),
    )
    user_rows = cur.fetchall()

    ratings = []
    for r in crawled_rows:
        val = r["rating"]
        try:
            if val is not None and str(val).strip() != "":
                ratings.append(float(str(val).strip()))
        except ValueError:
            pass

    for r in user_rows:
        val = r["rating"]
        try:
            if val is not None:
                ratings.append(float(val))
        except (ValueError, TypeError):
            pass

    total_crawled = len(crawled_rows)
    avg_rating_str = f"{sum(ratings) / len(ratings):.2f}" if ratings else "-"
    report = ai.build_report(cur, place_id, store_name)
    if report:
        summary_text = ai.summary_text(report)
    else:
        summary_text = (
            f"총 {total_crawled}개의 크롤링 리뷰와 {len(user_rows)}개의 직접 리뷰가 반영되었습니다 "
            f"(평균 평점: {avg_rating_str}). "
            "AI 분석 모델이 설치되지 않아 별점 집계만 표시합니다."
        )
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    cur.execute(
        """
        UPDATE places
        SET review_count = ?, avg_rating = ?, summary = ?, analysis = ?, updated_at = ?
        WHERE id = ?
        """,
        (total_crawled, avg_rating_str, summary_text,
         json.dumps(report, ensure_ascii=False) if report else None, now, place_id),
    )


def analysis_is_stale(cur, place_id, analysis_json):
    """모델이 있는데 매장 분석이 없거나 아직 분석하지 않은 리뷰가 있으면 True"""
    if not ai.available():
        return False
    if analysis_json is None:
        return True
    for table in ("crawled_reviews", "user_reviews"):
        if cur.execute(f"SELECT 1 FROM {table} WHERE place_id = ? AND ai_json IS NULL LIMIT 1",
                       (place_id,)).fetchone():
            return True
    return False

@app.route("/")
def index():
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        """
        SELECT p.id, COALESCE(m.name, n.name, p.store_name) AS store_name, p.avg_rating,
               p.review_count, p.updated_at
        FROM places p LEFT JOIN map_places m ON m.place_id = p.id
                      LEFT JOIN naver_places n ON n.place_id = p.id
        ORDER BY p.updated_at DESC, p.id DESC
        LIMIT 15
        """
    )
    recent_places = cur.fetchall()
    conn.close()
    return render_template("index.html", recent_places=recent_places)


@app.route("/search")
def search():
    query = request.args.get("q", "").strip()
    if not query:
        return redirect(url_for("index"))

    if looks_like_url(query):
        return analyze_place_url(query)

    if len(query) > 200:
        return render_template("choose.html", query=query, candidates=[], error="검색어는 200자 이내로 입력해 주세요."), 400
    saved = session.get("chosen_places", {}).get(query)
    if saved and not request.args.get("choose"):
        with closing(get_db()) as conn:
            row = conn.execute("SELECT place_id FROM map_places WHERE kakao_id = ?", (saved,)).fetchone()
        if row:
            return redirect(url_for("result", place_id=row["place_id"], q=query))
    try:
        candidates = find_candidates(query)
    except PlaceSearchError as exc:
        return render_template("choose.html", query=query, candidates=[], error=str(exc)), 503
    return render_template("choose.html", query=query, candidates=candidates)


@app.post("/select-place")
def select_place():
    query = request.form.get("q", "").strip()
    kid = request.form.get("kakao_id", "")
    if not query or len(query) > 200 or not kid.isascii() or not kid.isdigit():
        abort(400)
    # 제출한 이름·주소를 신뢰하지 않고 지도 검색 결과에서 선택 ID를 다시 찾는다.
    try:
        candidates = find_candidates(query)
    except PlaceSearchError as exc:
        return render_template("choose.html", query=query, candidates=[], error=str(exc)), 503
    candidate = next((c for c in candidates if c["id"] == kid), None)
    if candidate is None:
        return render_template("choose.html", query=query, candidates=candidates,
                               error="검색 결과가 바뀌었습니다. 지점을 다시 선택해 주세요."), 409

    choices = dict(session.get("chosen_places", {}))
    choices[query] = kid
    session["chosen_places"] = dict(list(choices.items())[-5:])

    with closing(get_db()) as conn:
        place_id = find_place_id(conn, kakao_id=kid)
    if place_id:
        return redirect(url_for("result", place_id=place_id, q=query), code=303)
    return start_collect(("url", "kakao", kid), candidate["name"], kakao_id=kid, kakao_info=candidate, q=query)


PLACE_DETAIL_SQL = """
    SELECT p.*, COALESCE(m.name, n.name, p.store_name) AS display_name, m.address, m.kakao_id, n.naver_id
    FROM places p LEFT JOIN map_places m ON m.place_id = p.id
                  LEFT JOIN naver_places n ON n.place_id = p.id WHERE p.id = ?
"""


@app.get("/places/<int:place_id>")
def result(place_id):
    conn = get_db()
    cur = conn.cursor()
    place = cur.execute(PLACE_DETAIL_SQL, (place_id,)).fetchone()
    if not place:
        conn.close()
        abort(404)
    if analysis_is_stale(cur, place_id, place["analysis"]):
        # CSV로 적재된 매장이나 모델 설치 전 기록은 처음 열 때 분석한다.
        cur.execute("BEGIN IMMEDIATE")
        recalculate_place_stats(cur, place_id, place["display_name"])
        conn.commit()
        place = cur.execute(PLACE_DETAIL_SQL, (place_id,)).fetchone()
    analysis = json.loads(place["analysis"]) if place["analysis"] else None
    query = request.args.get("q") or place["display_name"]
    source_mode = "DB 캐시 조회" if place["kakao_id"] or place["naver_id"] else "지점 확인 전 기록"
    cur.execute(
        "SELECT * FROM crawled_reviews WHERE place_id = ? ORDER BY id ASC",
        (place["id"],),
    )
    crawled_reviews = cur.fetchall()

    cur.execute(
        "SELECT * FROM user_reviews WHERE place_id = ? ORDER BY id DESC",
        (place["id"],),
    )
    user_reviews = cur.fetchall()
    conn.close()

    return render_template(
        "result.html",
        query=query,
        place=place,
        source_mode=source_mode,
        crawled_reviews=crawled_reviews,
        user_reviews=user_reviews,
        analysis=analysis,
        aspect_order=[a for a in ai.re_scoring.ASPECTS if a != "총평"],
        review_texts={**{f"c{r['id']}": r["review"] for r in crawled_reviews},
                      **{f"u{r['id']}": r["content"] for r in user_reviews}},
    )


@app.route("/review/<int:place_id>", methods=["POST"])
def add_review(place_id):
    nickname = request.form.get("nickname", "").strip() or "익명"
    rating_raw = request.form.get("rating", "5").strip()
    content = request.form.get("content", "").strip()

    try:
        rating = float(rating_raw)
    except ValueError:
        rating = 5.0

    conn = get_db()
    cur = conn.cursor()
    cur.execute("""SELECT COALESCE(m.name, n.name, p.store_name) AS store_name
                   FROM places p LEFT JOIN map_places m ON m.place_id = p.id
                                 LEFT JOIN naver_places n ON n.place_id = p.id WHERE p.id = ?""", (place_id,))
    place = cur.fetchone()

    if place and content:
        now = datetime.now().strftime("%Y-%m-%d %H:%M")
        cur.execute(
            """
            INSERT INTO user_reviews (place_id, nickname, rating, content, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (place_id, nickname, rating, content, now),
        )
        recalculate_place_stats(cur, place_id, place["store_name"])
        conn.commit()
        conn.close()
        return redirect(url_for("result", place_id=place_id))

    conn.close()
    return redirect(url_for("index"))

@app.route("/refresh/<int:place_id>", methods=["POST"])
def refresh_reviews(place_id):
    with closing(get_db()) as conn:
        place = conn.execute("""
            SELECT p.store_name, m.kakao_id, m.name, m.address, m.lot, n.naver_id, n.name AS naver_name
            FROM places p LEFT JOIN map_places m ON m.place_id = p.id
                          LEFT JOIN naver_places n ON n.place_id = p.id WHERE p.id = ?""", (place_id,)).fetchone()

    if not place:
        flash("해당 매장을 찾을 수 없습니다.", "warning")
        return redirect(url_for("index"))
    if not place["kakao_id"] and not place["naver_id"]:
        # CSV로만 적재된 매장은 실제 지점을 먼저 확인한다.
        return redirect(url_for("search", q=place["store_name"], choose=1))

    kakao_info = ({"id": place["kakao_id"], "name": place["name"], "address": place["address"], "lot": place["lot"]}
                  if place["kakao_id"] else None)
    return start_collect(("refresh", place_id), f"{place['name'] or place['naver_name']} 최신 리뷰 확인",
                         kakao_id=place["kakao_id"], kakao_info=kakao_info, naver_id=place["naver_id"],
                         target_count=10, refresh=True)


@app.get("/jobs/<job_id>")
def job_page(job_id):
    job = jobs.get(job_id)
    if not job:
        flash("분석 작업을 찾을 수 없습니다. 서버가 다시 시작되었을 수 있습니다.", "warning")
        return redirect(url_for("index"))
    if job["state"] == "done":
        return redirect(url_for("job_open", job_id=job_id))
    return render_template("job.html", job=job, elapsed=int(time.time() - job["created"]))


@app.get("/jobs/<job_id>/status")
def job_status(job_id):
    job = jobs.get(job_id)
    if not job:
        return jsonify(state="missing"), 404
    return jsonify(state=job["state"], stage=job["stage"], error=job["error"],
                   elapsed=int(time.time() - job["created"]),
                   next=url_for("job_open", job_id=job_id) if job["state"] == "done" else None)


@app.get("/jobs/<job_id>/open")
def job_open(job_id):
    job = jobs.get(job_id)
    if not job or job["state"] != "done":
        return redirect(url_for("job_page", job_id=job_id))
    res = job["result"]
    flash(res["message"], res["category"])
    return redirect(url_for("result", place_id=res["place_id"], q=res.get("q")))


@app.template_filter("highlight")
def highlight_evidence(text, ai_json):
    """모델이 찾은 근거 구절을 <mark>로 감싼다. 원문은 모두 escape한다."""
    text = text or ""
    try:
        spans = json.loads(ai_json)["spans"] if ai_json else []
    except (ValueError, KeyError, TypeError):
        spans = []
    labels = {"positive": "긍정", "negative": "부정", "neutral": "중립"}
    out, pos = [], 0
    for span in sorted(spans, key=lambda x: x["start"]):
        start, end = span["start"], span["end"]
        if start < pos or end > len(text):
            continue
        out.append(escape(text[pos:start]))
        out.append(Markup('<mark class="ev ev-{0}" title="{1} · {2}">{3}</mark>').format(
            span["polarity"], span["aspect"], labels.get(span["polarity"], span["polarity"]), text[start:end]))
        pos = end
    out.append(escape(text[pos:]))
    return Markup("").join(out)


if __name__ == "__main__":
    # 로그를 파일로 남길 때도 크롤러 진행 메시지가 바로 보이게 한다.
    sys.stdout.reconfigure(line_buffering=True)
    host = os.environ.get("RE_HOST", "127.0.0.1")
    if host not in ("127.0.0.1", "localhost") and not ACCESS_PASSWORD:
        sys.exit("[보안] 외부에 공개하려면(RE_HOST=0.0.0.0 등) .env에 RE_PASSWORD를 지정하세요.")
    init_db()
    # 기본은 기존과 같은 개발 모드. 시연 서버에서는 RE_DEBUG=0으로 끈다.
    app.run(host=host, port=int(os.environ.get("RE_PORT", "5000")),
            debug=os.environ.get("RE_DEBUG", "1") == "1", threaded=True)