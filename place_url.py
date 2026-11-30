"""카카오맵·네이버 지도 매장 URL에서 플랫폼과 매장 ID를 꺼낸다."""
import re
from urllib.parse import urlsplit, parse_qs, urljoin

import requests

KAKAO_PLACE_HOSTS = {"place.map.kakao.com", "m.place.map.kakao.com"}
KAKAO_MAP_HOSTS = {"map.kakao.com", "m.map.kakao.com"}
NAVER_MAP_HOSTS = {"map.naver.com", "m.map.naver.com"}
NAVER_PLACE_HOSTS = {"pcmap.place.naver.com", "m.place.naver.com", "place.naver.com"}
# 공유 버튼이 만드는 짧은 링크. 이 호스트만 요청을 보내 원래 주소를 확인한다.
SHORT_HOSTS = {"kko.to", "naver.me"}


class PlaceUrlError(Exception):
    pass


def looks_like_url(text):
    text = text.strip().lower()
    return text.startswith(("http://", "https://")) or text.split("/")[0] in (
        SHORT_HOSTS | KAKAO_PLACE_HOSTS | KAKAO_MAP_HOSTS | NAVER_MAP_HOSTS | NAVER_PLACE_HOSTS)


def _split(url):
    if not url.lower().startswith(("http://", "https://")):
        url = "https://" + url
    parts = urlsplit(url)
    return parts, (parts.hostname or "").lower()


def _resolve_short(url):
    for _ in range(5):
        parts, host = _split(url)
        if host not in SHORT_HOSTS:
            return url
        try:
            res = requests.get(parts.geturl(), allow_redirects=False, timeout=6,
                               headers={"User-Agent": "Mozilla/5.0"})
        except requests.RequestException as exc:
            raise PlaceUrlError("공유 링크를 열지 못했습니다. 지도 앱에서 매장 주소를 복사해 다시 입력해 주세요.") from exc
        location = res.headers.get("Location")
        if not res.is_redirect or not location:
            raise PlaceUrlError("공유 링크에서 매장 주소를 찾지 못했습니다.")
        url = urljoin(parts.geturl(), location)
    raise PlaceUrlError("공유 링크의 이동 단계가 너무 많습니다.")


def parse_place_url(text):
    """반환: ("kakao" | "naver", 매장 ID 문자열)"""
    url = _resolve_short(text.strip())
    parts, host = _split(url)
    path, query = parts.path, parse_qs(parts.query)

    if host in KAKAO_PLACE_HOSTS:
        m = re.match(r"/(\d+)", path)
        if m:
            return "kakao", m.group(1)
    elif host in KAKAO_MAP_HOSTS:
        item = query.get("itemId", [""])[0]
        if item.isdigit():
            return "kakao", item
        m = re.match(r"/link/map/(\d+)", path)
        if m:
            return "kakao", m.group(1)
    elif host in NAVER_MAP_HOSTS:
        m = re.search(r"/place/(\d+)", path)
        if m:
            return "naver", m.group(1)
    elif host in NAVER_PLACE_HOSTS:
        m = re.match(r"/[a-z]+/(\d+)", path)
        if m:
            return "naver", m.group(1)
    else:
        raise PlaceUrlError("카카오맵 또는 네이버 지도의 매장 URL만 분석할 수 있습니다.")
    raise PlaceUrlError("URL에서 매장 번호를 찾지 못했습니다. 지도에서 매장 상세 화면을 연 뒤 그 주소를 복사해 주세요.")
