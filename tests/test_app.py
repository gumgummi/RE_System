"""실행: 프로젝트 폴더에서 `python -m pytest tests`
크롤러와 AI 모델은 가짜로 바꿔서, 인터넷·크롬·모델 파일 없이 동작을 확인한다."""
import os
import re
import sqlite3
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as A  # noqa: E402
from place_url import parse_place_url, PlaceUrlError  # noqa: E402
from re_ai import analysis as ai  # noqa: E402

KAKAO = {"id": "625517208", "name": "오쭈꾸미 홍대본점", "address": "서울 마포구 어울마당로 136-16",
         "lot": "서울 마포구 어울마당로 136-16"}
NAVER = {"naver_id": "2069011005", "name": "오쭈꾸미 홍대본점", "address": "서울 마포구 어울마당로 136-16"}


def review(platform, text, rating):
    return {"Store": KAKAO["name"], "Platform": platform, "Review": text, "Rating": rating, "Date": "2026.11.29."}


class FakeModel:
    """'맛있'은 맛·긍정, '불친절'은 서비스·부정 구절로 판독한다."""
    def analyze(self, texts):
        out = []
        for t in texts:
            spans = []
            for word, aspect, pol in (("맛있", "맛", "positive"), ("불친절", "서비스", "negative")):
                i = t.find(word)
                if i >= 0:
                    spans.append({"start": i, "end": i + len(word), "text": word, "aspect": aspect,
                                  "polarity": pol, "confidence": 0.9})
            out.append({"spans": spans, "pos": 1.0 if "맛있" in t else 0.0, "neg": 1.0 if "불친절" in t else 0.0})
        return out


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(A, "DB_PATH", str(tmp_path / "reviews.db"))
    monkeypatch.setattr(ai, "_model", FakeModel())
    monkeypatch.setattr(ai, "_load_error", None)
    A.init_db()
    A.app.config["TESTING"] = True
    return A.app.test_client()


@pytest.fixture
def fake_crawlers(monkeypatch):
    calls = []

    def kakao_task(kakao_id, kakao_info, naver_info, target_count):
        calls.append(("kakao", kakao_id, bool(naver_info)))
        if kakao_id in (None, KAKAO["id"]) and (kakao_id or naver_info):
            return KAKAO, [review("Kakao", "음식이 맛있어요", "5"), review("Kakao", "직원이 불친절해요 <script>x</script>", "5")]
        return None, []

    def naver_task(kakao_info, naver_id, target_count):
        calls.append(("naver", naver_id, bool(kakao_info)))
        if naver_id in (None, NAVER["naver_id"]):
            return NAVER, [review("Naver", "정말 맛있고 또 올게요", "5")]
        return None, []

    monkeypatch.setattr(A, "_kakao_task", kakao_task)
    monkeypatch.setattr(A, "_naver_task", naver_task)
    return calls


def finish_job(client, response):
    """작업 화면으로 이동한 응답을 받아, 작업이 끝나면 결과 화면 HTML을 반환"""
    assert response.status_code == 303 and "/jobs/" in response.headers["Location"]
    job_url = response.headers["Location"]
    for _ in range(100):
        status = client.get(job_url + "/status").get_json()
        if status["state"] in ("done", "error"):
            break
        time.sleep(0.05)
    if status["state"] == "error":
        return status
    page = client.get(status["next"], follow_redirects=True)
    assert page.status_code == 200
    return page.get_data(as_text=True)


@pytest.mark.parametrize("url, expected", [
    ("https://place.map.kakao.com/625517208", ("kakao", "625517208")),
    ("place.map.kakao.com/625517208#review", ("kakao", "625517208")),
    ("https://map.kakao.com/?itemId=625517208", ("kakao", "625517208")),
    ("https://map.naver.com/p/entry/place/2069011005?c=15.00,0,0,0,dh", ("naver", "2069011005")),
    ("https://m.place.naver.com/restaurant/2069011005/review/visitor", ("naver", "2069011005")),
])
def test_parse_place_url(url, expected):
    assert parse_place_url(url) == expected


@pytest.mark.parametrize("url", ["https://www.google.com/maps/place/x", "http://127.0.0.1:5000/admin",
                                 "https://map.naver.com/p/search/오쭈꾸미"])
def test_parse_place_url_rejects(url):
    with pytest.raises(PlaceUrlError):
        parse_place_url(url)


def test_kakao_url_collects_both_platforms_and_links_naver(client, fake_crawlers):
    html = finish_job(client, client.get("/search", query_string={"q": "https://place.map.kakao.com/625517208"}))
    assert "오쭈꾸미 홍대본점" in html
    assert "카카오맵 · 네이버 지도에서 리뷰 3건을 모아 판독했습니다." in html
    assert re.search(r"RE [\d.]+점", html)
    # 근거 구절 표시, 리뷰 원문 escape
    assert '<mark class="ev ev-positive" title="맛 · 긍정">맛있</mark>' in html
    assert "&lt;script&gt;x&lt;/script&gt;" in html and "<script>x</script>" not in html
    # 별점 5인데 본문이 부정 → 불일치로 잡힘
    assert "직원이 불친절해요" in html.split("리뷰 신뢰도 점검")[1].split("광고·이벤트성")[0]

    # 같은 매장의 네이버 URL은 새로 수집하지 않고 같은 기록을 연다.
    calls = len(fake_crawlers)
    again = client.get("/search", query_string={"q": "https://map.naver.com/p/entry/place/2069011005"})
    assert again.status_code == 302 and "/places/" in again.headers["Location"]
    assert len(fake_crawlers) == calls


def test_naver_url_finds_kakao_store(client, fake_crawlers):
    html = finish_job(client, client.get("/search", query_string={"q": "https://m.place.naver.com/restaurant/2069011005/home"}))
    assert ("kakao", None, True) in fake_crawlers  # 네이버에서 읽은 이름·주소로 카카오 매장을 찾음
    assert "리뷰 3건" in html
    with sqlite3.connect(A.DB_PATH) as conn:
        assert conn.execute("SELECT COUNT(*) FROM map_places").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM naver_places").fetchone()[0] == 1


def test_refresh_adds_only_new_reviews(client, fake_crawlers):
    finish_job(client, client.get("/search", query_string={"q": "https://place.map.kakao.com/625517208"}))
    with sqlite3.connect(A.DB_PATH) as conn:
        place_id = conn.execute("SELECT place_id FROM map_places").fetchone()[0]
    html = finish_job(client, client.post(f"/refresh/{place_id}"))
    assert "새로 추가된 리뷰가 없습니다" in html


def test_unknown_store_shows_error(client, fake_crawlers):
    status = finish_job(client, client.get("/search", query_string={"q": "https://place.map.kakao.com/111"}))
    assert status["state"] == "error" and "카카오맵에서 매장 정보를 읽지 못했습니다" in status["error"]


def test_non_map_url_is_rejected(client):
    res = client.get("/search", query_string={"q": "https://www.google.com/maps/place/x"})
    assert res.status_code == 400
    assert "카카오맵 또는 네이버 지도의 매장 URL만" in res.get_data(as_text=True)


def test_runs_without_model(client, fake_crawlers, monkeypatch):
    monkeypatch.setattr(ai, "_model", None)
    monkeypatch.setattr(ai, "_load_error", "모델 파일이 없습니다")
    html = finish_job(client, client.get("/search", query_string={"q": "https://place.map.kakao.com/625517208"}))
    assert "모델 미설치" in html and "별점 집계만 표시합니다" in html


def test_upgrades_old_database(tmp_path, monkeypatch):
    """main(2) 원본이 만든 reviews.db에 새 컬럼·테이블이 추가되는지"""
    db = tmp_path / "reviews.db"
    with sqlite3.connect(db) as conn:
        conn.executescript("""
            CREATE TABLE places (id INTEGER PRIMARY KEY AUTOINCREMENT, store_name TEXT UNIQUE NOT NULL, summary TEXT,
                                 avg_rating TEXT, review_count INTEGER DEFAULT 0, updated_at TEXT);
            CREATE TABLE crawled_reviews (id INTEGER PRIMARY KEY AUTOINCREMENT, place_id INTEGER NOT NULL, platform TEXT,
                                          review TEXT, rating TEXT, review_date TEXT);
            CREATE TABLE user_reviews (id INTEGER PRIMARY KEY AUTOINCREMENT, place_id INTEGER NOT NULL, nickname TEXT NOT NULL,
                                       rating REAL NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL);
            INSERT INTO places (store_name) VALUES ('옛 매장');
            INSERT INTO crawled_reviews (place_id, platform, review, rating) VALUES (1, 'Naver', '맛있어요', '5');
        """)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(A, "DB_PATH", str(db))
    monkeypatch.setattr(ai, "_model", FakeModel())
    monkeypatch.setattr(ai, "_load_error", None)
    A.init_db()
    html = A.app.test_client().get("/places/1").get_data(as_text=True)
    assert "RE " in html and '<mark class="ev ev-positive"' in html


def test_password_required_when_set(client, monkeypatch):
    monkeypatch.setattr(A, "ACCESS_PASSWORD", "비밀1234")
    assert client.get("/").status_code == 401
    assert client.get("/", auth=("re", "틀림")).status_code == 401
    assert client.get("/", auth=("re", "비밀1234")).status_code == 200
