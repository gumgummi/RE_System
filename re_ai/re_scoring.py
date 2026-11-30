"""RE 업장 평가 로직 (v0.1 초안).

정답이 없는 영역이므로 '공개된 기준을 일관되게 적용'하는 것을 원칙으로 한다.
모든 수치는 리뷰 근거와 함께 보여준다. 기준값은 검증 전 초안이며 docs/EVALUATION_REPORT.md에 기록한다.
"""
import re, math, collections

ASPECTS = ['맛', '양', '가격', '서비스', '분위기', '위생', '대기', '메뉴', '접근성', '총평']
# RE 점수 가중치 (초안). 언급이 있는 항목끼리만 가중치를 다시 나눠 합산한다.
WEIGHTS = {'맛': 0.35, '서비스': 0.15, '가격': 0.12, '분위기': 0.10, '위생': 0.10,
           '양': 0.06, '대기': 0.04, '메뉴': 0.04, '접근성': 0.02, '총평': 0.02}
SHRINK = 3          # 언급 수가 적은 항목을 중립(50점) 쪽으로 당기는 강도
MIN_REVIEWS = 10    # 이보다 적으면 등급 보류

# 광고·이벤트성 표현 (규칙 기반 1차 탐지)
EVENT_PATTERNS = [
    (r'리뷰\s*이벤트|리뷰이벤트|리뷰\s*(쓰|작성|남기)\S*\s*(하면|시)', '리뷰 이벤트'),
    (r'이벤트', '이벤트 언급'),
    (r'협찬|체험단|제공\s*받|광고\s*아님|내돈내산', '협찬·체험단 표현'),
    (r'서비스로\s*(받|주)|무료로\s*(받|제공)|쿠폰', '무료 제공·쿠폰'),
    (r'(#\S+.*){3,}', '해시태그 3개 이상'),
]
SIM_THRESHOLD = 0.6  # 같은 업장 리뷰끼리 글자 3-gram 코사인 유사도


def _grams(t):
    t = re.sub(r'\s+', '', t)
    return collections.Counter(t[i:i + 3] for i in range(max(0, len(t) - 2)))


def _cos(a, b):
    if not a or not b: return 0.0
    dot = sum(v * b.get(k, 0) for k, v in a.items())
    return dot / (math.sqrt(sum(v * v for v in a.values())) * math.sqrt(sum(v * v for v in b.values())))


def review_sentiment(a):
    """리뷰 본문 감성: 근거 구절 감성 수 → 없으면 토큰 확률 합."""
    p = sum(s['polarity'] == 'positive' for s in a['spans']); n = sum(s['polarity'] == 'negative' for s in a['spans'])
    if p or n:
        return 'positive' if p > n else 'negative' if n > p else 'mixed'
    return 'positive' if a['pos'] > a['neg'] else 'negative' if a['neg'] > a['pos'] else 'none'


def grade_of(score, n, hygiene_score):
    if n < MIN_REVIEWS: return '데이터 부족'
    if score >= 80 and hygiene_score >= 50: return 'RE ★★★'
    if score >= 72: return 'RE ★★'
    if score >= 64: return 'RE ★'
    return '추천 보류'


def store_report(meta, reviews, analyses):
    """meta: {store, category, area}, reviews: [{id, rating, date, text}], analyses: REModel.analyze 결과"""
    n = len(reviews)
    asp = {a: collections.Counter() for a in ASPECTS}
    evidence = {a: [] for a in ASPECTS}
    mentioned = collections.Counter()
    star_vs_ai = {str(s): collections.Counter() for s in range(1, 6)}
    mismatches, events, rows = [], [], []
    for r, a in zip(reviews, analyses):
        seen = set()
        for s in a['spans']:
            asp[s['aspect']][s['polarity']] += 1
            seen.add(s['aspect'])
            evidence[s['aspect']].append({'review_id': r['id'], 'text': s['text'], 'polarity': s['polarity']})
        for x in seen: mentioned[x] += 1
        sent = review_sentiment(a)
        star = int(round(r['rating'])) if r.get('rating') is not None else None
        if star: star_vs_ai[str(star)][sent] += 1
        # 별점-본문 불일치: 별점 4~5인데 본문이 부정, 또는 별점 1~2인데 본문이 긍정이고 부정 근거가 없음
        neg_spans = sum(s['polarity'] == 'negative' for s in a['spans'])
        if star and ((star >= 4 and sent == 'negative') or (star <= 2 and sent == 'positive' and neg_spans == 0)):
            mismatches.append({'review_id': r['id'], 'rating': star, 'ai_sentiment': sent, 'text': r['text'][:200]})
        tags = [label for pat, label in EVENT_PATTERNS if re.search(pat, r['text'])]
        if tags: events.append({'review_id': r['id'], 'types': tags, 'text': r['text'][:200]})
        rows.append({'id': r['id'], 'rating': r.get('rating'), 'date': r.get('date'), 'text': r['text'],
                     'ai_sentiment': sent, 'spans': a['spans']})
    # 유사(반복) 리뷰
    grams = [_grams(r['text']) for r in reviews]
    similar = []
    for i in range(n):
        for j in range(i + 1, n):
            if len(reviews[i]['text']) >= 15 and len(reviews[j]['text']) >= 15:
                c = _cos(grams[i], grams[j])
                if c >= SIM_THRESHOLD:
                    similar.append({'a': reviews[i]['id'], 'b': reviews[j]['id'], 'similarity': round(c, 3)})
    # 항목 점수 (0~100, 50=중립)
    scores = {}
    for x in ASPECTS:
        c = asp[x]; tot = c['positive'] + c['negative'] + c['neutral']
        scores[x] = {'score': round(50 + 50 * (c['positive'] - c['negative']) / (tot + SHRINK), 1), 'mentions': tot,
                     'review_rate': round(mentioned[x] / n, 3) if n else 0,
                     'positive': c['positive'], 'neutral': c['neutral'], 'negative': c['negative']}
    present = [x for x in ASPECTS if scores[x]['mentions'] > 0]
    wsum = sum(WEIGHTS[x] for x in present) or 1
    re_score = sum(WEIGHTS[x] * scores[x]['score'] for x in present) / wsum if present else 50.0
    penalties = []
    if n and len(events) / n > 0.2: re_score -= 3; penalties.append('광고·이벤트성 리뷰 비율 20% 초과 (-3)')
    if n and len(mismatches) / n > 0.15: re_score -= 2; penalties.append('별점-본문 불일치 비율 15% 초과 (-2)')
    if n and len(similar) / n > 0.1: re_score -= 2; penalties.append('유사 리뷰 쌍 비율 10% 초과 (-2)')
    re_score = round(max(0, min(100, re_score)), 1)
    stars = [r['rating'] for r in reviews if r.get('rating') is not None]
    return {
        **meta, 'n_reviews': n, 'avg_star': round(sum(stars) / len(stars), 2) if stars else None,
        're_score': re_score, 'grade': grade_of(re_score, n, scores['위생']['score']),
        'reliability': round(min(1.0, n / 30), 2), 'penalties': penalties,
        'aspects': scores, 'star_vs_ai': {k: dict(v) for k, v in star_vs_ai.items()},
        'mismatches': mismatches, 'events': events, 'similar_pairs': similar,
        'evidence': {x: evidence[x][:30] for x in ASPECTS}, 'reviews': rows,
    }
