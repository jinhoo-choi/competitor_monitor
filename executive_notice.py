"""전체 보고용 1회 공지. 본문과 발송 이력에는 상태를 저장하지 않는다."""
import base64
import hashlib
import html
import json
import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile

NOTICE = Path("executive_update_notice.json")
HEADER = "<!-- ═══ 헤더 ═══ -->"
FIELDS = {"enabled", "date", "category", "summary", "consumed"}
CATEGORIES = {"탐지 범위", "탐지 정확도", "알림 체계", "운영 안정성", "수집 채널"}
BLOCKED_WORDS = (
    "크롤링 정규식 파싱 배포 머지 브랜치 커밋 워크플로 스크립트 로그 디버깅 예외 쿠키 세션 "
    "캐시 인덱스 서버 클라우드 파이프라인 엔드포인트 응답코드 타임아웃 리팩터링 테스트 유닛 "
    "헤더 프리플라이트 재로그인 코드 버그 패치 수정사항 오류코드 상태코드 쿼리 토큰 스토리지 백엔드 프론트"
).split()
ERROR_CODE = re.compile(r"(?<![0-9])(?:401|403|404|429|500|502|503)(?![0-9])")


def _unique_fields(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("공지 필드 중복")
    return data


def render(data):
    if not isinstance(data, dict) or data.keys() != FIELDS:
        return ""
    if data["enabled"] is not True or data["consumed"] is not False:
        return ""
    if not all(isinstance(data[key], str) for key in ("category", "date", "summary")):
        return ""
    date = data["date"]
    if data["category"] not in CATEGORIES or not re.fullmatch(r"[0-9]{2}/[0-9]{2}", date):
        return ""
    # 허용된 일반 공백만 제거한다. 양 끝의 탭과 개행도 거부한다.
    summary = data["summary"].strip(" ")
    if not re.fullmatch(r"[가-힣0-9 ·,.()→/]{1,45}", summary):
        return ""
    if ERROR_CODE.search(summary) or any(word in summary for word in BLOCKED_WORDS):
        return ""
    return (
        '<div style="background:#F3F6FB;border-left:4px solid #2563EB;border-radius:6px;'
        'padding:11px 14px;margin-bottom:16px;color:#1E293B;font:14px/1.5 Arial,sans-serif;">'
        '<strong style="color:#1D4ED8;">시스템 업데이트</strong> '
        f'{html.escape(summary)} <span style="color:#64748B;">({html.escape(date)})</span></div>'
    )


def prepare(body):
    """Capture exactly the version inserted above the report header."""
    if HEADER not in body or not NOTICE.is_file() or NOTICE.is_symlink():
        return body, None
    # Bound malformed input before decoding it or writing step outputs.
    with NOTICE.open("rb") as stream:
        raw = stream.read(8193)
    if len(raw) > 8192:
        return body, None
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields)
    banner = render(data)
    if not banner:
        return body, None
    return body.replace(HEADER, banner + HEADER, 1), raw


def consume(raw):
    """Only after full acceptance. A replacement notice must remain pending."""
    if NOTICE.is_symlink() or NOTICE.stat().st_size != len(raw) or NOTICE.read_bytes() != raw:
        return
    data = json.loads(raw.decode("utf-8"))
    data["consumed"] = True
    updated = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode()
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        # Leave the checkout clean for the independent seen push/rebase and ACK.
        # The Contents API rejects a stale blob SHA, including a mid-send edit.
        sha = hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()
        content = base64.b64encode(updated).decode("ascii")
        with open(output, "a", encoding="utf-8") as stream:
            stream.write(f"notice_content={content}\nnotice_sha={sha}\n")
        return
    with NamedTemporaryFile(dir=NOTICE.parent, delete=False) as temp:
        path = Path(temp.name)
        try:
            temp.write(updated)
            temp.close()
            path.replace(NOTICE)
        finally:
            path.unlink(missing_ok=True)
