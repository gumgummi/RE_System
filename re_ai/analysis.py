"""RE ABSA 모델 연동: 리뷰별 분석 결과를 DB에 캐시하고 매장 단위 리포트를 만든다.

모델 파일(model/re_absa_v21_restaurant.pt 등)이나 torch/transformers가 없으면
available()이 False가 되고, app.py는 기존 별점 집계만으로 동작한다.
"""
import json
import logging
import os
import threading

from . import re_scoring

log = logging.getLogger(__name__)

MODEL_DIR = os.environ.get("RE_MODEL_DIR", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "model"))
WEIGHTS_FILE = "re_absa_v21_restaurant.pt"
MODEL_NAME = "RE ABSA v2.2"

_model = None
_load_error = None
_load_lock = threading.Lock()
_infer_lock = threading.Lock()


def _load():
    global _model, _load_error
    with _load_lock:
        if _model is not None or _load_error is not None:
            return _model
        if not os.path.exists(os.path.join(MODEL_DIR, WEIGHTS_FILE)):
            _load_error = f"모델 파일이 없습니다 ({os.path.join(MODEL_DIR, WEIGHTS_FILE)})"
        else:
            try:
                from .re_model import REModel
                _model = REModel(MODEL_DIR)
                log.info("%s 로드 완료: %s", MODEL_NAME, MODEL_DIR)
            except ImportError as exc:
                _load_error = f"torch/transformers가 설치되지 않았습니다 ({exc})"
            except Exception as exc:
                _load_error = f"모델 로드 실패: {exc}"
        if _load_error:
            log.warning("AI 분석 비활성: %s", _load_error)
        return _model


def available():
    return _load() is not None


def load_error():
    _load()
    return _load_error


def _parse_rating(val):
    try:
        if val is None or str(val).strip() == "":
            return None
        return float(str(val).strip())
    except ValueError:
        return None


def _analyze_missing(cur, table, rows):
    """ai_json이 비어 있는 리뷰만 모델에 넣고 결과를 저장한다."""
    todo = [r for r in rows if r["ai_json"] is None]
    if not todo:
        return
    with _infer_lock:
        results = _model.analyze([r["text"] for r in todo])
    for r, a in zip(todo, results):
        cur.execute(f"UPDATE {table} SET ai_json = ? WHERE id = ?", (json.dumps(a, ensure_ascii=False), r["id"]))
        r["ai_json"] = a


def build_report(cur, place_id, store_name):
    """매장의 크롤링·직접 리뷰 전체로 RE 리포트를 만든다. 모델이 없으면 None."""
    if not available():
        return None
    crawled = [dict(id=r["id"], text=str(r["review"] or "").strip(), rating=_parse_rating(r["rating"]),
                    date=r["review_date"], ai_json=None if r["ai_json"] is None else json.loads(r["ai_json"]))
               for r in cur.execute("SELECT id, review, rating, review_date, ai_json FROM crawled_reviews WHERE place_id = ?",
                                    (place_id,)).fetchall()]
    users = [dict(id=r["id"], text=str(r["content"] or "").strip(), rating=_parse_rating(r["rating"]),
                  date=r["created_at"], ai_json=None if r["ai_json"] is None else json.loads(r["ai_json"]))
             for r in cur.execute("SELECT id, content, rating, created_at, ai_json FROM user_reviews WHERE place_id = ?",
                                  (place_id,)).fetchall()]
    crawled = [r for r in crawled if r["text"]]
    users = [r for r in users if r["text"]]
    _analyze_missing(cur, "crawled_reviews", crawled)
    _analyze_missing(cur, "user_reviews", users)

    reviews, analyses = [], []
    for prefix, rows in (("c", crawled), ("u", users)):
        for r in rows:
            reviews.append({"id": f"{prefix}{r['id']}", "rating": r["rating"], "date": r["date"], "text": r["text"]})
            analyses.append(r["ai_json"])
    report = re_scoring.store_report({"store": store_name}, reviews, analyses)
    report["model"] = MODEL_NAME
    # 화면에 필요 없는 리뷰 원문 목록은 저장하지 않고, 리뷰별 감성만 남긴다.
    report["review_sentiments"] = {r["id"]: r["ai_sentiment"] for r in report.pop("reviews")}
    return report


def summary_text(report):
    n = report["n_reviews"]
    mentioned = [(a, s) for a, s in report["aspects"].items() if s["mentions"] > 0 and a != "총평"]
    good = sorted((x for x in mentioned if x[1]["score"] > 55), key=lambda x: -x[1]["mentions"])[:3]
    bad = sorted((x for x in mentioned if x[1]["score"] < 45), key=lambda x: -x[1]["mentions"])[:3]
    parts = [f"리뷰 {n}건을 {report['model']}로 분석한 RE 점수는 {report['re_score']}점({report['grade']})입니다."]
    if good:
        parts.append("좋은 평가: " + ", ".join(f"{a}({s['score']:.0f}점·{s['mentions']}회)" for a, s in good) + ".")
    if bad:
        parts.append("아쉬운 평가: " + ", ".join(f"{a}({s['score']:.0f}점·{s['mentions']}회)" for a, s in bad) + ".")
    checks = []
    if report["mismatches"]:
        checks.append(f"별점-본문 불일치 {len(report['mismatches'])}건")
    if report["events"]:
        checks.append(f"광고·이벤트성 리뷰 {len(report['events'])}건")
    if report["similar_pairs"]:
        checks.append(f"유사 리뷰 {len(report['similar_pairs'])}쌍")
    if checks:
        parts.append("점검 필요: " + ", ".join(checks) + ".")
    return " ".join(parts)
