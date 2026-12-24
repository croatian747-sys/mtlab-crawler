"""MT-LAB 홍보게시판 수집. python bulk_pato.py --dry-run 은 목록만 검사합니다."""
import argparse
import json
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit

import requests
from dotenv import load_dotenv
from lxml import html

BOARD_URL = "https://www.pato114.com/bbs/board.php?bo_table=ad"
HOSTS = {"www.patobest.com", "patobest.com", "www.pato114.com", "pato114.com"}
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0.0.0 Safari/537.36"}
STATE_FILE = Path(__file__).with_name("pato_state.json")


def ad_id(url):
    """도메인 변경과 쿼리 순서에 관계없이 홍보게시판의 글 번호만 비교합니다."""
    u = urlsplit(url)
    q = parse_qs(u.query)
    if (u.scheme not in ("http", "https") or u.hostname not in HOSTS
            or u.username is not None or u.port not in (None, 80, 443)
            or u.path != "/bbs/board.php" or q.get("bo_table") != ["ad"]):
        return 0
    values = q.get("wr_id", [])
    if len(values) != 1 or not values[0].isascii() or not values[0].isdigit():
        return 0
    return int(values[0])


def parse_listing(markup: str, base_url: str):
    if not markup.strip():
        raise ValueError("목록 응답이 비어 있습니다.")
    page = html.fromstring(markup)
    # 새 카드형 목록과 이전 표 형식을 모두 지원합니다.
    rows = page.find_class("list-item") + list(page.iter("tr"))
    posts = {}
    recognized = 0
    for row in rows:
        if "pl-ntc" in row.classes:
            continue
        if row.tag == "tr":
            subjects = row.find_class("list-subject")
            links = [a for s in subjects for a in s.iter("a")]
        else:
            subjects = row.find_class("media-heading")
            links = [a for a in row.find_class("pl-subj") if a.tag == "a"]
        if any("공지" in b.text_content() for b in row.find_class("pl-badge")):
            continue
        for link in links:
            href = link.get("href", "").strip()
            if not href or "#" in href:
                continue
            url = urljoin(base_url, href)
            pid = ad_id(url)
            if not pid or not link.text_content().strip():
                continue
            recognized += 1
            title = (subjects[0] if subjects else link).text_content()
            if any(word in title for word in ("공지", "필독", "파토")):
                break
            authors = row.find_class("member") or row.find_class("sv_member") or row.find_class("pl-who")
            author = authors[0].text_content().strip() if authors else ""
            posts[pid] = {"id": pid, "author": author or "익명", "url": url}
            break
    if recognized == 0:
        raise RuntimeError("일반 홍보글 링크 0건. 원본 목록 구조 또는 접속 상태를 확인하세요.")
    print(f"홍보글 링크 {recognized}건 / 제목 필터 및 중복 제거 후 {len(posts)}건", flush=True)
    return [posts[k] for k in sorted(posts, reverse=True)]


def read_state():
    # 이 저장소에 이미 있는 처리 기록을 잃으면 중복 발행될 수 있습니다.
    state = json.loads(STATE_FILE.read_text(encoding="utf-8-sig"))
    urls = state.get("urls") if isinstance(state, dict) else None
    if not isinstance(urls, list) or not all(isinstance(s, str) for s in urls):
        raise ValueError("pato_state.json의 urls 형식을 확인하세요.")
    return state


def remember(state, url):
    state["urls"] = (state["urls"] + [url])[-50:]
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


def crawl_once(dry_run=False):
    state = read_state()
    known = {ad_id(url) for url in state["urls"]}
    response = requests.get(BOARD_URL, headers=HEADERS, timeout=15)
    response.raise_for_status()
    final = urlsplit(response.url)
    print(f"목록 HTTP {response.status_code} / {final.hostname}", flush=True)
    if final.hostname not in HOSTS or parse_qs(final.query).get("bo_table") != ["ad"]:
        raise RuntimeError("홍보게시판이 아닌 페이지로 이동했습니다.")
    try:
        markup = response.content.decode("utf-8-sig")
    except UnicodeDecodeError:
        markup = response.content.decode(response.apparent_encoding or "cp949")
    candidates = parse_listing(markup, response.url)
    pending = [p for p in candidates if p["id"] not in known]
    print(f"이미 처리 {len(candidates)-len(pending)}건 / 미처리 {len(pending)}건", flush=True)
    if dry_run:
        print("목록 검사만 완료. 상세 조회, 이미지 업로드, DB 및 처리 기록 변경 없음.")
        return
    if not pending:
        print("새 글 없음. 목록을 정상적으로 읽었습니다.")
        return

    # 기존 상세 수집과 저장 모듈을 그대로 사용합니다.
    load_dotenv()
    from crawl_pato import crawl_post
    from crawler_supabase import insert_promo_post

    failed = 0
    for item in pending[:15]:
        pid = item["id"]
        data = crawl_post(item["url"], author_override=item["author"])
        if not data or not data.get("title") or not data.get("content_html"):
            failed += 1
            print(f"::warning::상세 글 읽기 실패 (글 번호 {pid})", flush=True)
            continue
        if "파토" in data["content_html"]:
            print(f"본문 필터 제외 (글 번호 {pid})", flush=True)
            remember(state, item["url"])
            continue
        # 실패 여부가 모호한 쓰기는 재시도하지 않고 Action을 실패 처리합니다.
        record = insert_promo_post(data["title"], data["content_html"], data["author"], data["created_at"])
        if not isinstance(record, dict) or not record.get("id") or record.get("category") != "promote":
            raise RuntimeError("DB가 홍보게시판의 저장 결과를 반환하지 않았습니다. 재실행 전 확인하세요.")
        remember(state, item["url"])
        print(f"업로드 성공 1건 / 원본 {pid} / 먹튀랩 {record['id']}", flush=True)
        return
    if failed:
        raise RuntimeError(f"업로드 0건, 상세 글 읽기 실패 {failed}건")
    print("이번 실행에서 확인한 미처리 글은 모두 본문 필터로 제외됐습니다.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="목록과 처리 이력만 비교합니다.")
    args = parser.parse_args()
    try:
        crawl_once(args.dry_run)
    except requests.HTTPError as exc:
        code = exc.response.status_code if exc.response is not None else "unknown"
        raise SystemExit(f"::error::HTTP {code} 요청 실패") from None
    except requests.RequestException as exc:
        raise SystemExit(f"::error::네트워크 오류 ({type(exc).__name__})") from None
    except (OSError, ValueError, RuntimeError) as exc:
        raise SystemExit(f"::error::{exc}") from None
