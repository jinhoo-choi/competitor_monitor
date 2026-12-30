"""GitHub 대기 자료와 구독 분석 결과 연결. 모델 API 호출 없이 기존 판정·메일 재사용."""
import argparse
import base64
import copy
from contextlib import redirect_stdout
import hashlib
from io import StringIO
import json
import math
import os
import re
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from event_dedup import validate_event

UTC = timezone.utc
SCHEMA = 1
POLICY_VERSION = "insight-subscription-v1"
CONFIG = Path("subscription_config.json")
MAIN_REPO = "/repos/jinhoo-choi/competitor_monitor"
JOB_ID = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
THREATS = {"신규진출", "기능강화", "수수료경쟁", "제휴·지분", "플랫폼확장"}


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                      separators=(",", ":")).encode()).hexdigest()


def policy_hash():
    return digest(json.loads(Path('subscription_policy.json').read_text(encoding='utf-8')))


def require_live_policy(queue, expected):
    if expected != policy_hash() or expected != queue.policy_hash():
        raise RuntimeError('분석 정책 원문 변경 — 재분석 전 발송 보류')


def seen_hash():
    p = Path("seen_articles.json")
    if not p.exists():
        raise RuntimeError("기존 처리 이력 없음 — 빈 이력으로 실행하지 않음")
    json.loads(p.read_text(encoding="utf-8"))
    return hashlib.sha256(p.read_bytes()).hexdigest()


def article_id(article):
    return digest([article.get("link"), article.get("title"), article.get("pubDate")])[:24]


def now():
    return datetime.now(UTC)


class Queue:
    def __init__(self, config):
        self.repo, self.branch, self.prefix = (config["queue_repository"],
                                              config["queue_branch"], config["queue_prefix"])
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", self.repo):
            raise RuntimeError("대기 저장소 미설정")
        self.token = os.environ.get("INSIGHT_QUEUE_TOKEN", "")
        if not self.token:
            raise RuntimeError("INSIGHT_QUEUE_TOKEN 미등록 — 비공개 저장소 연결 불가")

    def request(self, suffix, method="GET", payload=None):
        return self.api_request("/repos/" + self.repo + suffix, method, payload)

    def api_request(self, path, method="GET", payload=None):
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request("https://api.github.com" + path,
                                     data=data, method=method, headers={
                                         "Authorization": "Bearer " + self.token,
                                         "Accept": "application/vnd.github+json",
                                         "X-GitHub-Api-Version": "2022-11-28",
                                         "Content-Type": "application/json"})
        # Retry only reads. A lost PUT/POST response may already have committed.
        attempts = 3 if method == "GET" else 1
        for attempt in range(attempts):
            try:
                with urllib.request.urlopen(req, timeout=30) as response:
                    return json.load(response)
            except urllib.error.HTTPError as e:
                if e.code == 404 and method == "GET":
                    return None
                if e.code in {429, 500, 502, 503, 504} and attempt + 1 < attempts:
                    time.sleep(attempt + 1)
                    continue
                raise RuntimeError(f"비공개 대기 저장소 {method} 실패 HTTP {e.code}") from None
            except (urllib.error.URLError, TimeoutError):
                if attempt + 1 < attempts:
                    time.sleep(attempt + 1)
                    continue
                raise RuntimeError(f"비공개 대기 저장소 {method} 네트워크 실패") from None

    def initialize(self):
        """소유자가 요청한 새 비공개 큐를 등록된 PAT로 초기화한다."""
        owner, name = self.repo.split("/")
        user = self.api_request("/user")
        if not user or user.get("login") != owner:
            raise RuntimeError("큐 초기화 키의 소유자 불일치")
        meta = self.request("")
        if meta is None:
            meta = self.api_request("/user/repos", "POST", {
                "name": name, "private": True, "auto_init": True,
                "description": "Private insight subscription input, analysis and delivery ledger"})
        if not meta or not meta.get("private"):
            raise RuntimeError("기존 공개 저장소를 큐로 사용하지 않음")
        if not self.request("/git/ref/heads/" + urllib.parse.quote(self.branch, safe="")):
            ref = self.request("/git/ref/heads/" + urllib.parse.quote(meta["default_branch"], safe=""))
            if not ref:
                raise RuntimeError("큐 초기 커밋 없음")
            self.request("/git/refs", "POST", {"ref": "refs/heads/" + self.branch,
                                              "sha": ref["object"]["sha"]})
        print("비공개 인사이트 대기 저장소 초기화 확인; API0/SMTP0")

    def preflight(self):
        meta = self.request("")
        if not meta or not meta.get("private"):
            raise RuntimeError("대기 저장소 접근 실패 또는 비공개가 아님")
        ref = self.request("/git/ref/heads/" + urllib.parse.quote(self.branch, safe=""))
        if not ref:
            raise RuntimeError("전용 대기 브랜치 없음")
        return True

    def _contents_bytes(self, obj, *, root=None):
        """Read the exact file identified by Contents, even if main moves."""
        sha = obj.get("sha")
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise RuntimeError("GitHub 파일 blob SHA 누락 또는 형식 오류")

        # Contents omits inline data above 1 MiB. Never re-resolve a mutable ref.
        if obj.get("encoding") == "none" or not obj.get("content"):
            suffix = "/git/blobs/" + sha
            blob = self.request(suffix) if root is None else self.api_request(root + suffix)
            if not isinstance(blob, dict) or blob.get("encoding") != "base64":
                raise RuntimeError("GitHub 원본 blob 누락 또는 인코딩 오류")
            if blob.get("sha", sha) != sha:
                raise RuntimeError("GitHub 원본 blob SHA 불일치")
            obj = blob

        content = obj.get("content")
        if not isinstance(content, str) or not content:
            raise RuntimeError("GitHub 원본 blob 내용 누락")
        try:
            raw = base64.b64decode(content.replace("\n", "").replace("\r", ""), validate=True)
        except ValueError:
            raise RuntimeError("GitHub 원본 blob base64 오류") from None
        digest = hashlib.sha1(b"blob %d\0" % len(raw))
        digest.update(raw)
        if digest.hexdigest() != sha:
            raise RuntimeError("GitHub 원본 blob 해시 불일치")
        return raw

    def get(self, path):
        suffix = "/contents/" + self.prefix + "/" + path
        obj = self.request(suffix + "?ref=" + urllib.parse.quote(self.branch, safe=""))
        if obj is None:
            return None, None
        if obj.get("type") != "file":
            raise RuntimeError("대기 자료 형식 오류")
        return json.loads(self._contents_bytes(obj)), obj["sha"]

    def policy_hash(self):
        obj = self.api_request(MAIN_REPO + '/contents/subscription_policy.json?ref=main')
        if not obj or obj.get('type') != 'file':
            raise RuntimeError('현재 분석 정책 읽기 실패')
        return digest(json.loads(self._contents_bytes(obj, root=MAIN_REPO)))

    def history_source(self):
        ref=self.api_request(MAIN_REPO+'/git/ref/heads/main')
        commit=(ref or {}).get('object',{}).get('sha','')
        if not re.fullmatch(r'[0-9a-f]{40}',commit):
            raise RuntimeError('main 이력 커밋 확인 실패')
        obj=self.api_request(MAIN_REPO+'/contents/seen_articles.json?ref='+commit)
        if not obj or obj.get('type')!='file':
            raise RuntimeError('main 처리 이력 읽기 실패')
        raw = self._contents_bytes(obj, root=MAIN_REPO)
        return raw, obj["sha"], commit

    def put(self, path, value, sha=None):
        payload = {"branch": self.branch,
                   "message": "chore: insight subscription state [skip ci]",
                   "content": base64.b64encode(json.dumps(value, ensure_ascii=False,
                                                          indent=2).encode()).decode()}
        if sha:
            payload["sha"] = sha
        return self.request("/contents/" + self.prefix + "/" + path, "PUT", payload)


    def snapshot_jobs(self):
        """Read every retained job at one commit, independent of the rolling index."""
        ref = self.request('/git/ref/heads/' + urllib.parse.quote(self.branch, safe=''))
        head = (ref or {}).get('object', {}).get('sha')
        if not isinstance(head, str) or not re.fullmatch(r'[0-9a-f]{40}', head):
            raise RuntimeError('복구 큐 HEAD 확인 실패')
        commit = self.request('/git/commits/' + head)
        tree_sha = (commit or {}).get('tree', {}).get('sha')
        tree = self.request('/git/trees/' + str(tree_sha) + '?recursive=1')
        if not tree or tree.get('truncated') is not False:
            raise RuntimeError('복구 큐 전체 목록 확인 실패 — 잘린 목록 사용 금지')
        jobs, index = {}, {'jobs': []}
        for entry in tree['tree']:
            path = entry['path']
            if not (path == self.prefix + '/index.json' or path.startswith(self.prefix + '/jobs/')):
                continue
            if entry['type'] == 'tree':
                continue
            relative = path[len(self.prefix) + 1:]
            if relative != 'index.json' and not re.fullmatch(r'jobs/[A-Za-z0-9_-]{1,80}\.json', relative):
                raise RuntimeError('복구 큐 회차 경로 오류')
            blob = self.request('/git/blobs/' + entry['sha'])
            if not blob or blob.get('encoding') != 'base64':
                raise RuntimeError('복구 큐 원본 blob 누락')
            raw = base64.b64decode(blob['content'])
            actual = hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest()
            if actual != entry['sha']:
                raise RuntimeError('복구 큐 원본 blob 해시 불일치')
            value = json.loads(raw)
            if relative == 'index.json':
                index = value
            else:
                jobs[relative[5:-5]] = value
        if (not isinstance(index, dict) or not isinstance(index.get('jobs'), list)
                or any(jid not in jobs for jid in index['jobs'])):
            raise RuntimeError('복구 큐 색인 원본 누락')
        return {'head': head, 'tree': tree_sha, 'jobs': jobs, 'index': index}

    def publish_collection(self, snapshot, values):
        """One non-force ref update: expiry, new input and index commit together.

        A concurrent writer creates a sibling commit, so fast-forward fails.
        Never retry a write with a lost response; the next full snapshot reconciles.
        """
        ref_path = '/git/refs/heads/' + urllib.parse.quote(self.branch, safe='')
        ref = self.request('/git/ref/heads/' + urllib.parse.quote(self.branch, safe=''))
        if (ref or {}).get('object', {}).get('sha') != snapshot['head']:
            raise RuntimeError('복구 큐 CAS 충돌 — 재수집 필요')
        entries = []
        for path, value in values.items():
            entries.append({'path': self.prefix + '/' + path, 'mode': '100644',
                            'type': 'blob', 'content': json.dumps(value, ensure_ascii=False, indent=2)})
        tree = self.request('/git/trees', 'POST', {'base_tree': snapshot['tree'], 'tree': entries})
        if not tree or not tree.get('sha'):
            raise RuntimeError('복구 큐 tree 쓰기 미확인')
        commit = self.request('/git/commits', 'POST', {
            'message': 'chore: atomic insight collection and carryover [skip ci]',
            'tree': tree['sha'], 'parents': [snapshot['head']]})
        if not commit or not commit.get('sha'):
            raise RuntimeError('복구 큐 commit 쓰기 미확인')
        updated = self.request(ref_path, 'PATCH', {'sha': commit['sha'], 'force': False})
        if (updated or {}).get('object', {}).get('sha') != commit['sha']:
            raise RuntimeError('복구 큐 발행 결과 미확인 — 자동 재시도 금지')


def recovery_input(job, jid):
    """Validate immutable source identity and body before considering any reuse."""
    data = job.get('input')
    if (job.get('schema_version') != SCHEMA or job.get('job_id') != jid
            or not JOB_ID.fullmatch(jid) or not isinstance(data, dict)
            or job.get('input_hash') != digest(data)
            or data.get('policy_version') != POLICY_VERSION
            or not re.fullmatch(r'[0-9a-f]{64}', str(data.get('policy_hash', '')))):
        raise RuntimeError('복구 원본 회차·입력 해시 오류')
    raw, items = data.get('raw_articles'), data.get('items')
    if not isinstance(raw, list) or not isinstance(items, list):
        raise RuntimeError('복구 원본 기사 목록 오류')
    by_id = {}
    for article in raw:
        if not isinstance(article, dict) or article.get('article_id') != article_id(article):
            raise RuntimeError('복구 원본 기사 ID 오류')
        aid = article['article_id']
        if aid in by_id:
            raise RuntimeError('복구 원본 기사 ID 중복')
        by_id[aid] = article
    ids = []
    for article in items:
        if (not isinstance(article, dict) or by_id.get(article.get('article_id')) != article
                or not isinstance(article.get('_body'), str)
                or type(article.get('_body_failed')) is not bool):
            raise RuntimeError('복구 원본 본문·선별 자료 불일치')
        ids.append(article['article_id'])
    if len(ids) != len(set(ids)):
        raise RuntimeError('복구 선별 기사 ID 중복')
    return items


def unattempted(job):
    # Preserve main's conservative lock: a reservation alone is not safe to replay.
    return (job.get('receipts') == {} and not any(job.get(k) for k in
            ('sending_at', 'delivered_at', 'seen_after_hash', 'attempted_count',
             'delivery_evidence', 'history_write_complete'))
            and not any(k in job for k in ('expected_receipts', 'planned_seen_hash', 'planned_seen_snapshot')))


def prepare_carryover(snapshot, mode, source_job_ids=None):
    values, sources, candidates, resolved = {}, [], {}, set()
    jobs = snapshot['jobs']
    if source_job_ids is not None:
        if (not isinstance(source_job_ids, list) or not 1 <= len(source_job_ids) <= 20
                or len(source_job_ids) != len(set(source_job_ids))
                or any(not isinstance(jid, str) or not JOB_ID.fullmatch(jid)
                       or jid not in jobs or jobs[jid].get('status') != 'expired'
                       or jobs[jid].get('mode') != 'production' for jid in source_job_ids)):
            raise ValueError('복구 원본 회차 선택 오류')
    for jid, job in jobs.items():
        if job.get('status') == 'completed' and job.get('recovery_decisions'):
            recovery_input(job, jid)
            if (not job.get('history_saved') or not job.get('history_commit_sha')
                    or not job.get('history_blob_sha') or job.get('mode') != 'production'):
                raise RuntimeError('복구 종결 ACK 증거 누락')
            receipts = job.get('receipts', {})
            if (not receipts and not job.get('no_delivery_required')) or any(v != 'accepted' for v in receipts.values()):
                raise RuntimeError('복구 종결 접수 증거 누락')
            if ('expected_receipts' in job and set(receipts) != set(job['expected_receipts'])):
                raise RuntimeError('복구 종결 수신자 접수 불일치')
            if job.get('recovery_decisions_hash') != digest(job['recovery_decisions']):
                raise RuntimeError('복구 종결 처리 결정 해시 불일치')
            item_ids = {a['article_id'] for a in job['input']['raw_articles']}
            for aid, decision in job['recovery_decisions'].items():
                if aid not in item_ids:
                    raise RuntimeError('복구 종결 기사 ID 오류')
                if decision in {'SENT', 'AI_EXCLUDED', 'HARD_EXCLUDED'}:
                    resolved.add(aid)
    for jid, job in sorted(jobs.items()):
        status = job.get('status')
        if status not in {'pending', 'expired', 'completed', 'verified', 'cancelled'}:
            raise RuntimeError('미종결 구독 회차 존재 — 신규 회차·롤백 중복 방지')
        if status not in {'pending', 'expired'}:
            continue
        if source_job_ids is not None:
            if status == 'pending':
                raise RuntimeError('미종결 구독 회차 존재 — 복구 원본 선택으로 우회 금지')
            if jid not in source_job_ids:
                continue  # Archived source remains untouched and is reviewed as history.
        safe = unattempted(job)
        if not safe or datetime.fromisoformat(job['expires_at']) > now():
            raise RuntimeError('미종결 구독 회차 존재 — 신규 회차·롤백 중복 방지')
        items = recovery_input(job, jid)
        if status == 'pending':
            expired = copy.deepcopy(job)
            expired.update(status='expired', expired_at=now().isoformat())
            values['jobs/' + jid + '.json'] = expired
        if mode != 'production' or job.get('mode') != 'production':
            continue
        unresolved = [a for a in items if a['article_id'] not in resolved]
        if unresolved:
            sources.append({'job_id': jid, 'input_hash': job['input_hash'],
                            'article_ids': [a['article_id'] for a in unresolved]})
            for article in unresolved:
                candidates.setdefault(article['article_id'], copy.deepcopy(article))
    return values, sources, list(candidates.values())


def validate_recovery_sources(queue, job, result):
    snapshot = queue.snapshot_jobs()
    refs = job['input']['recovery_sources']
    if not isinstance(refs, list) or not refs:
        raise RuntimeError('복구 원본 참조 누락')
    if result.get('recovery_history_reviewed') != digest(job['input'].get('recovery_history')):
        raise RuntimeError('복구 과거 완료회차 대조 증거 없음 — 재분석 필요')
    source_scope = job['input'].get('recovery_source_job_ids')
    if source_scope is not None and (not isinstance(source_scope, list)
            or not 1 <= len(source_scope) <= 20 or len(set(source_scope)) != len(source_scope)
            or {ref.get('job_id') for ref in refs} != set(source_scope)):
        raise RuntimeError('복구 원본 회차 범위 불일치')
    for ref in job['input'].get('recovery_history', []):
        historic = snapshot['jobs'].get(ref.get('job_id'))
        if (not historic or historic.get('input_hash') != ref.get('input_hash')
                or historic.get('status') != ref.get('status', 'completed')):
            raise RuntimeError('복구 과거회차 근거 변경 — 재검토 필요')
    original = {}
    for ref in refs:
        jid = ref.get('job_id', '')
        source = snapshot['jobs'].get(jid)
        if not source or source.get('input_hash') != ref.get('input_hash'):
            raise RuntimeError('복구 원본 참조 해시 불일치')
        if source.get('status') != 'expired' or not unattempted(source):
            raise RuntimeError('복구 원본 전송 상태 변경 — 발송 보류')
        items = {a['article_id']: a for a in recovery_input(source, jid)}
        ids = ref.get('article_ids')
        if not isinstance(ids, list) or len(ids) != len(set(ids)) or not set(ids) <= set(items):
            raise RuntimeError('복구 원본 참조 기사 ID 불일치')
        for aid in ids:
            original.setdefault(aid, items[aid])
    included = {a['article_id'] for a in job['input']['raw_articles']}
    omissions = job['input'].get('recovery_omissions')
    if not isinstance(omissions, dict) or set(omissions) != set(original) - included:
        raise RuntimeError('복구 원본 기사 누락 — 중복 제외 증거 불일치')
    selection = job['input'].get('recovery_selection')
    if selection is not None and (not isinstance(selection, list) or not 1 <= len(selection) <= 15
            or len(selection) != len(set(selection)) or not set(selection) <= set(original)):
        raise RuntimeError('복구 배치 선택 계약 오류')
    if selection is not None and not included <= set(selection):
        raise RuntimeError('복구 선택 이외 기사 포함')
    bot = import_bot()
    dedup_seen = copy.deepcopy(bot.load_seen())
    for aid, article in original.items():
        if selection is not None and aid not in selection:
            if omissions.get(aid) != 'deferred_operator_selection':
                raise RuntimeError('복구 선택 밖 미해결 기사 보존 증거 누락')
            continue
        duplicate = bot.is_duplicate(copy.deepcopy(article), dedup_seen)
        if aid in omissions and (omissions[aid] != 'current_seen_or_batch_duplicate' or not duplicate):
            raise RuntimeError('복구 기사 중복 제외 재검증 실패')
    for article in job['input']['raw_articles']:
        aid = article.get('article_id')
        if aid in original and article != original[aid]:
            raise RuntimeError('복구 원본 본문·동일성 변경')
    for jid, other in snapshot['jobs'].items():
        if jid != job['job_id'] and other.get('status') in {'pending', 'sending', 'uncertain', 'delivery_complete'}:
            raise RuntimeError('미종결 다른 구독 회차 존재 — 복구 발송 보류')


def validate(job, result, current_seen_hash, at=None, *, withheld_reasons=None):
    at = at or now()
    if job.get("schema_version") != SCHEMA or result.get("schema_version") != SCHEMA:
        raise ValueError("스키마 버전 불일치")
    if result.get("job_id") != job.get("job_id") or result.get("input_hash") != digest(job["input"]):
        raise ValueError("다른 회차·변경된 입력의 결과")
    if job.get("input_hash") != digest(job["input"]) or job["input"].get("policy_version") != POLICY_VERSION:
        raise ValueError("입력 해시·분석 정책 버전 오류")
    if datetime.fromisoformat(job["expires_at"]) < at:
        raise ValueError("분석 결과 만료 — 자동 발송 보류")
    if job["input"]["seen_hash"] != current_seen_hash:
        raise ValueError("처리 이력 변경 — 중복 가능성으로 보류")
    if result.get("analysis_engine") != "chatgpt_subscription":
        raise ValueError("구독 분석 엔진 증거 없음")
    if job['input'].get('policy_hash') != policy_hash() or result.get('policy_hash') != job['input']['policy_hash']:
        raise ValueError('분석 정책 원문 해시 불일치')
    event_contract = job['input'].get('event_contract_version')
    if 'event_contract_version' in job['input']:
        if type(event_contract) is not int or event_contract != 1:
            raise ValueError('사건 계약 버전 오류')
        recent_events = job['input'].get('recent_events')
        if not isinstance(recent_events, list):
            raise ValueError('최근 발송 사건 목록 오류')
        if result.get('recent_events_reviewed') != digest(recent_events):
            raise ValueError('최근 발송 사건 대조 미완료')
    items = job["input"]["items"]
    by_id = {a["article_id"]: a for a in items}
    if len(by_id) != len(items):
        raise ValueError("입력 자체에 중복 ID")
    raw_by_id = {a["article_id"]: a for a in job["input"]["raw_articles"]}
    if len(raw_by_id) != len(job["input"]["raw_articles"]) or any(raw_by_id.get(k) != v for k, v in by_id.items()):
        raise ValueError("수집 자료·선별 자료 불일치")
    rows = result.get("classifications")
    if not isinstance(rows, list) or len(rows) != len(by_id):
        raise ValueError("입력 처리 건수 누락")
    ids = [r.get("article_id") for r in rows if isinstance(r, dict)]
    if len(ids) != len(set(ids)) or set(ids) != set(by_id):
        raise ValueError("입력 ID 누락·중복·추가")
    for row in rows:
        if type(row.get("relevant")) is not bool or not isinstance(row.get("reason"), str) or not row["reason"].strip():
            raise ValueError("판정 또는 근거 미완성")
    wanted = {r["article_id"] for r in rows if r["relevant"]}
    selected = [a for a in items if a["article_id"] in wanted]
    selected.sort(key=lambda a: (a.get("_tier", "") != "1군", a.get("_source_type", "") != "targeted"))
    selected = selected[:15]
    analyses = result.get("analyses")
    explicit_holds = result.get("withheld", {})
    if (not isinstance(analyses, dict) or not isinstance(explicit_holds, dict)
            or set(analyses) & set(explicit_holds)
            or set(analyses) | set(explicit_holds) != {a["article_id"] for a in selected}):
        raise ValueError("심층 분석 상한·선정 ID 불일치")
    if any(not isinstance(reason, str) or not reason.strip() or len(reason) > 120
           for reason in explicit_holds.values()):
        raise ValueError("기사별 보류 사유 형식 오류")

    holds = dict(explicit_holds)
    validated = {}
    for article in selected:
        aid = article["article_id"]
        if aid in holds:
            continue
        try:
            validated[aid] = validate_article(
                article, analyses[aid], recent_events if event_contract == 1 else None)
        except ValueError as error:
            # Older result producers retain their original validation contract.
            if "withheld" not in result:
                raise
            holds[aid] = str(error)
    if withheld_reasons is not None:
        withheld_reasons.update(holds)
    return {r["article_id"]: r for r in rows}, validated


def validate_article(article, a, recent_events):
    if not isinstance(a, dict):
        raise ValueError("심층 분석 미완성")
    if recent_events is not None:
        a['event'] = validate_event(article, a, recent_events)
    score, level = a.get("impact_score"), a.get("impact_level")
    if type(score) not in {int, float} or not math.isfinite(score) or not 1 <= score <= 10:
        raise ValueError("영향도 점수 범위 오류")
    if level != ("상" if score >= 7 else "중" if score >= 5 else "하"):
        raise ValueError("등급·점수 불일치")
    for field, bound in {"company_name": 40, "event_key": 40, "impact_domain": 20,
                         "summary": 90, "action_point": 80}.items():
        if not isinstance(a.get(field), str) or not a[field].strip() or len(a[field]) > bound:
            raise ValueError("분석 필수 필드·길이 오류: " + field)
    threat = a.get("threat_type")
    if not isinstance(threat, str) or threat not in THREATS or not isinstance(a.get("impact_tags"), dict):
        raise ValueError("위협 유형·태그 오류")
    for key, bound in {"위협유형": 6, "고객영향": 8}.items():
        tag = a["impact_tags"].get(key)
        if not isinstance(tag, str) or not tag.strip() or len(tag) > bound:
            raise ValueError("영향 태그 미완성")
    if article.get("_body_failed"):
        if score > 4.9 or level != "하" or "[본문 미수집]" not in a["summary"]:
            raise ValueError("본문 미수집 점수·등급·표시 오류")
        # 실패한 페이지에 남은 메뉴·스크립트나 유사 기사 본문은 근거로 쓰지 않는다.
        source = article.get("description", "") or ""
    else:
        source = " ".join([article.get("title", ""), article.get("description", ""), article.get("_body", "")])
    quote = a.get("evidence_quote", "")
    if not isinstance(quote, str) or len(quote) < 8 or quote not in source:
        raise ValueError("원문 근거 인용 없음")
    if score >= 5 and a.get("reviewed") is not True:
        raise ValueError("중·상 등급 근거 재검토 미완료")
    source_numbers = set(re.findall(r"\d+(?:\.\d+)?", source.replace(",", "")))
    summary_numbers = set(re.findall(r"\d+(?:\.\d+)?", a["summary"].replace(",", "")))
    if not summary_numbers <= source_numbers:
        raise ValueError("요약에 원문 미확인 수치")
    return a


class Provider:
    def __init__(self, job, result, bot, current_seen_hash, at=None):
        self.withheld = {}
        self.rows, self.analyses = validate(
            job, result, current_seen_hash, at, withheld_reasons=self.withheld)
        self.job, self.bot = job, bot

    def collect(self, seen):
        return [copy.deepcopy(a) for a in self.job["input"]["raw_articles"]
                if not self.bot.is_duplicate(a, seen)]

    def relevant(self, articles):
        return [a for a in articles if self.rows[a["article_id"]]["relevant"]]

    def analysis_for(self, article):
        aid = article["article_id"]
        if aid in self.withheld:
            return None
        return copy.deepcopy(self.analyses[aid])


class DeliveryGuard:
    def __init__(self, queue, job_id, current=None):
        self.queue, self.path = queue, "jobs/" + job_id + ".json"
        self.job_id = job_id
        self.current=current
        self.history_plan=None
        self.diagnostics=[]

    def note(self, stage, error):
        self.diagnostics.append({'stage':stage,'error_type':type(error).__name__})

    def save_log(self, value):
        if self.current and self.current[0]['input'].get('recovery_sources'):
            allowed = {a['article_id'] for a in self.current[0]['input']['raw_articles']}
            decisions = {}
            for entry in value.get('entries', []):
                aid = entry.get('article_id')
                if aid not in allowed or aid in decisions:
                    raise RuntimeError('복구 처리 결정 기사 ID 누락·중복')
                decisions[aid] = entry['decision']
            self.change(lambda job: job.update(recovery_decisions=decisions,
                                               recovery_decisions_hash=digest(decisions)))
        try:
            self.queue.put("filter-logs/" + self.job_id + ".json", value)
        except Exception as error:
            self.note('filter_log',error)
            print('비공개 필터 로그 저장 보류; 접수·이력 고정본 보존')

    def change(self, fn):
        job, sha = self.current if self.current is not None else self.queue.get(self.path)
        if not job or not sha:
            raise RuntimeError("발송 선기록 읽기 실패")
        job=copy.deepcopy(job)
        fn(job)
        response=self.queue.put(self.path, job, sha)
        written=(response or {}).get('content',{}).get('sha')
        if not isinstance(written,str) or not written:
            raise RuntimeError('발송 상태 쓰기 확인 SHA 누락 — SMTP 재시도 금지')
        self.current=job,written
        return job

    def prepare(self, targets, snapshot):
        json.loads(snapshot)
        keys=[hashlib.sha256(a.encode()).hexdigest() for a in targets]
        if not keys or len(keys)!=len(set(keys)):
            raise RuntimeError('수신자 고정본 중복·누락')
        expected=hashlib.sha256(snapshot.encode()).hexdigest()
        def planned(job):
            if 'expected_receipts' in job:
                if job['expected_receipts']!=keys or job.get('planned_seen_hash')!=expected:
                    raise RuntimeError('발송 도중 수신자·이력 계획 변경 금지')
                return
            if job.get('receipts') or seen_hash()!=job['input']['seen_hash']:
                raise RuntimeError('발송 계획 전 접수·이력 변경')
            job.update(expected_receipts=keys,planned_seen_snapshot=snapshot,planned_seen_hash=expected)
        self.change(planned)
        self.history_plan=snapshot

    def mark_review_only(self):
        # A native all-withheld run has no report recipients and must not mark
        # its articles seen. Never use this path to clear an SMTP reservation.
        def reviewed(job):
            if (job.get('receipts') != {} or 'expected_receipts' in job
                    or 'planned_seen_hash' in job or 'planned_seen_snapshot' in job
                    or self.history_plan is not None
                    or seen_hash() != job['input']['seen_hash']):
                raise RuntimeError('검토 전용 종결 전 발송·이력 흔적 존재 — 보류')
            job.update(no_delivery_required=True, review_required=True,
                       delivery_skipped_reason='all_reportable_articles_withheld')
        self.change(reviewed)

    def reserve_owner_copy(self, address):
        """보고 영수증은 그대로 두고, 보조 사본의 중복 제출만 차단한다."""
        self.require_complete()
        key = hashlib.sha256(address.encode()).hexdigest()

        def reserve(job):
            if (job.get("status") != "sending" or job.get("owner_copy_attempted_at")
                    or key in job.get("receipts", {}) or job.get("mode") != "production"):
                raise RuntimeError("담당자 사본 중복·상태 오류")
            require_live_policy(self.queue, job["input"]["policy_hash"])
            at = now()
            if datetime.fromisoformat(job["expires_at"]) <= at:
                raise RuntimeError("회차 만료 — 담당자 사본 제출 금지")
            job["owner_copy_attempted_at"] = at.isoformat()
        self.change(reserve)

    def before(self, address):
        key = hashlib.sha256(address.encode()).hexdigest()
        skip = False
        def reserve(job):
            nonlocal skip
            require_live_policy(self.queue, job["input"].get("policy_hash"))
            if 'expected_receipts' in job and key not in job['expected_receipts']:
                raise RuntimeError('고정 수신자 이외 발송 금지')
            old = job.setdefault("receipts", {}).get(key)
            if old == "accepted":
                skip = True
                return
            if datetime.fromisoformat(job['expires_at'])<=now():
                raise RuntimeError('회차 만료 — 새로운 SMTP 제출 금지')
            if old in {"sending", "uncertain"}:
                raise RuntimeError("이전 전송 상태 미확인 — 재전송 금지")
            if old == 'rejected':
                raise RuntimeError('SMTP 거부 기록 존재 — 자동 재전송 금지')
            job["receipts"][key] = "sending"
        self.change(reserve)
        return not skip

    def after(self, address, status, message_id=None):
        key = hashlib.sha256(address.encode()).hexdigest()
        def observed(job):
            if job.get('receipts',{}).get(key)=='accepted' and status!='accepted':
                raise RuntimeError('확인된 접수 기록 변경 금지')
            job.setdefault('receipts',{})[key]=status
            job.setdefault('delivery_evidence',{})[key]={'status':status,'message_id':message_id,
                                                       'observed_at':now().isoformat()}
        self.change(observed)

    def require_complete(self):
        job, _ = self.current if self.current is not None else self.queue.get(self.path)
        if job and 'expected_receipts' in job and set(job.get('receipts',{}))!=set(job['expected_receipts']):
            raise RuntimeError('고정 수신자 접수 누락·추가')
        if not job or (not job.get("receipts") and not job.get("no_delivery_required")) or any(s != "accepted" for s in job.get("receipts", {}).values()):
            raise RuntimeError("미접수·미확인 수신자 존재 — 처리 이력 저장 보류")


def import_bot():
    os.environ["INSIGHT_ENGINE"] = "subscription"
    import monitor_v2
    monitor_v2.INSIGHT_ENGINE = "subscription"
    monitor_v2.client = None
    return monitor_v2


def notify_error(error, context="", *, operational=False):
    """기존 담당자 경로에 알림을 시도한다. 운영 영수증과 공개 로그는 격리한다."""
    label = "검토 필요" if operational else "오류"
    if not os.environ.get("GMAIL_USER") or not os.environ.get("GMAIL_APP_PASSWORD"):
        print(f"담당자 {label} 알림 생략 — SMTP 설정 없음; Actions·비공개 회차 상태 확인")
        return
    try:
        bot = import_bot()
        details = context or traceback.format_exc()
        run_id = os.environ.get("GITHUB_RUN_ID", "")
        if run_id.isdigit():
            details += "\nActions: https://github.com/jinhoo-choi/competitor_monitor/actions/runs/" + run_id
        guard = bot.DELIVERY_GUARD
        try:
            bot.DELIVERY_GUARD = None
            # 기존 오류 메일 함수의 주소·SMTP 오류 출력도 공개 로그에 남기지 않는다.
            with redirect_stdout(StringIO()):
                kwargs = {"operational": True} if operational else {}
                accepted = bot.send_email_error("인사이트 구독 경로 보류: " + str(error), details, **kwargs)
        finally:
            bot.DELIVERY_GUARD = guard
        print(f"담당자 {label} 알림 SMTP 접수; 운영 영수증 변경0/API0" if accepted
              else f"담당자 {label} 알림 접수 미확인; Actions·비공개 회차 상태 확인")
    except Exception as notification_error:
        print(f"담당자 {label} 알림 실패:", type(notification_error).__name__)


def collect(config, queue, mode="production", recovery_only=False, selected_ids=None, source_job_ids=None):
    bot = import_bot()
    state_hash = seen_hash()
    rules_hash = policy_hash()
    queue.preflight()
    require_live_policy(queue, rules_hash)
    job_id = str(os.environ.get("GITHUB_RUN_ID") or now().strftime("%Y%m%dT%H%M%S"))
    if not JOB_ID.fullmatch(job_id):
        raise ValueError("회차 ID 오류")
    snapshot = queue.snapshot_jobs()
    if source_job_ids is not None and not recovery_only:
        raise ValueError('복구 외 원본 회차 선택 금지')
    if recovery_only:
        values, sources, carried = prepare_carryover(snapshot, mode, source_job_ids)
    else:
        # Keep scheduled collection independent of archived expired inputs, as on main.
        active_snapshot = dict(snapshot, jobs={jid: old for jid, old in snapshot['jobs'].items()
                                             if old.get('status') != 'expired'})
        values, sources, carried = prepare_carryover(active_snapshot, 'verification')
    deferred = {}
    if selected_ids is not None:
        if (not recovery_only or mode != 'production' or not isinstance(selected_ids, list)
                or not 1 <= len(selected_ids) <= 15 or len(selected_ids) != len(set(selected_ids))
                or any(not isinstance(aid, str) or not re.fullmatch(r'[0-9a-f]{24}', aid) for aid in selected_ids)
                or not set(selected_ids) <= {a['article_id'] for a in carried}):
            raise ValueError('복구 선택 ID 중복·미존재·상한 오류')
        deferred = {a['article_id']: 'deferred_operator_selection' for a in carried
                    if a['article_id'] not in selected_ids}
        carried = [a for a in carried if a['article_id'] in selected_ids]
    if job_id in snapshot['jobs']:
        raise RuntimeError("동일 회차 재수집 금지")
    current_seen = bot.load_seen()
    recent_events = copy.deepcopy(current_seen.get('event_records', []))
    if not isinstance(recent_events, list):
        raise ValueError('최근 발송 사건 목록 오류')
    stats = {}
    fresh = [] if recovery_only else bot.collect_articles(copy.deepcopy(current_seen), stats=stats)
    raw, merged_seen, omissions = [], copy.deepcopy(current_seen), deferred
    carried_ids = {a['article_id'] for a in carried}
    for article in carried + fresh:
        if not bot.is_duplicate(article, merged_seen):
            raw.append(copy.deepcopy(article))
        elif article.get('article_id') in carried_ids:
            omissions[article['article_id']] = 'current_seen_or_batch_duplicate'
    # A duplicate fresh copy does not omit the preserved carried original.
    for article in raw:
        omissions.pop(article.get('article_id'), None)
    passed, _ = bot.hard_filter(copy.deepcopy(raw))
    carried_ids = {a['article_id'] for a in carried}
    def body(article):
        article["article_id"] = article_id(article)
        if article["article_id"] in carried_ids:
            return article
        url = article.get("originallink") or article.get("link")
        text = bot.fetch_article_body(url) if url else ""
        article["_body"] = (text or article.get("description", ""))[:800]
        article["_body_failed"] = not bool(text)
        return article
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(body, passed))
    enriched = {a['article_id']: a for a in passed}
    for article in raw:
        article['article_id'] = article_id(article)
        if article['article_id'] in enriched:
            article.update(enriched[article['article_id']])
    require_live_policy(queue, rules_hash)
    created = now()
    job = {"schema_version": SCHEMA, "job_id": job_id, "status": "pending", "mode": mode,
           "created_at": created.isoformat(),
           "expires_at": (created + timedelta(minutes=config["job_ttl_minutes"])).isoformat(),
           "input": {"policy_version": POLICY_VERSION, "policy_hash": rules_hash, "seen_hash": state_hash,
                     "raw_articles": raw, "items": passed,
                     "event_contract_version": 1, "recent_events": recent_events}, "receipts": {}}
    if sources:
        job['input']['recovery_sources'] = sources
        if source_job_ids is not None:
            job['input']['recovery_source_job_ids'] = source_job_ids
        job['input']['recovery_omissions'] = omissions
        if selected_ids is not None:
            job['input']['recovery_selection'] = selected_ids
        # These references survive rolling seen retention. Analysts must compare
        # historical completed reports before judging an old event to be unsent.
        job['input']['recovery_history'] = [
            {'job_id': jid, 'input_hash': old.get('input_hash'), 'status': old.get('status')}
            for jid, old in sorted(snapshot['jobs'].items())
            if old.get('mode') == 'production' and (old.get('status') == 'completed'
                or (source_job_ids is not None and old.get('status') == 'expired'
                    and jid not in source_job_ids))]
    job["input_hash"] = digest(job["input"])
    if state_hash != seen_hash():
        raise RuntimeError('수집 중 처리 이력 변경 — 복구 회차 발행 보류')
    index = copy.deepcopy(snapshot['index'])
    index['jobs'] = (index['jobs'] + [job_id])[-60:]
    values.update({'jobs/' + job_id + '.json': job, 'index.json': index})
    # Preserve PR #23 diagnostics in the same atomic publication as expiry.
    for path, old in list(values.items()):
        if not path.startswith('jobs/') or old.get('status') != 'expired':
            continue
        old_id = old['job_id']
        evidence_path = 'audit/' + old_id + '/unstarted-timeout.json'
        if queue.get(evidence_path)[0] is not None:
            continue
        attempt, _ = queue.get('analysis-attempts/' + old_id + '.json')
        result, _ = queue.get('results/' + old_id + '.json')
        state = (attempt or {}).get('state')
        code = ('delivery_not_started' if result is not None else
                'analysis_evidence_missing' if attempt is None else
                'analysis_' + state if state in {'blocked', 'failed'} else 'analysis_incomplete')
        values[evidence_path] = {
            'schema_version': 1, 'job_id': old_id, 'observed_at': now().isoformat(),
            'code': code, 'cause_confirmed': False,
            'last_stage': (attempt or {}).get('stage', 'unknown'),
            'last_updated_at': (attempt or {}).get('updated_at'),
            'processed_count': (attempt or {}).get('processed_count'),
            'input_count': len(old['input']['items']),
            'result_present': result is not None, 'receipts_count': 0,
            'input_hash': old['input_hash'],
            'attempt_path': 'analysis-attempts/' + old_id + '.json'}
    queue.publish_collection(snapshot, values)
    # Notify only after confirmed atomic publication. Notification failures
    # neither undo preservation nor retry the batch or an executive delivery.
    if mode == "production" and not recovery_only and stats.get("upstream_count") == 0:
        notify_error(RuntimeError("전체 검색 응답에서 수집 0건"),
                     "시간·중복·자사 필터 적용 전부터 기사가 없습니다. 검색 API와 인증 상태를 확인하세요.",
                     operational=True)
    for path, value in values.items():
        if path.startswith('jobs/') and value.get('status') == 'expired':
            try:
                notify_error(RuntimeError('미발송 구독 회차 만료: ' + value['job_id']),
                    '원본 입력·결과·처리 이력을 보존하고 새 검토 회차를 생성했습니다. '
                    '미선택·보류 기사는 미해결로 남습니다. 새 분석·SMTP 접수·원격 이력 ACK 전까지 '
                    '발송 복구 완료가 아닙니다.', operational=True)
            except Exception:
                print('만료 검토 알림 실패 — 원본 보존·새 회차 상태 유지')
    print(json.dumps({"job_id": job_id, "status": "pending", "candidates": len(passed),
                      "paid_ai_calls": 0}))


def render_event_preview(bot, normalized, job):
    """Use the production selectors without exposing article details in logs."""
    from event_dedup import select_event_cards
    with redirect_stdout(StringIO()):
        history = bot.load_seen()
        cards = select_event_cards(
            [a for a in normalized if a.get("analysis") and not bot._withhold_reason(a)],
            history.get("event_records", []), history.get("events", set()), now())
        cards = bot.finalize_event_cards(cards, preserve_grades=True)
        return bot.build_email_html(cards, len(job["input"]["raw_articles"]), len(normalized))


def consume(config, queue, job_id, dry_run=False, self_test=False):
    if not JOB_ID.fullmatch(job_id):
        raise ValueError("회차 ID 오류")
    if dry_run and self_test:
        raise ValueError("렌더링 검수·본인 발송 중 하나만 선택")
    if not dry_run and not self_test and config["engine"] != "subscription":
        raise RuntimeError("운영 전환 미완료 — 구독 결과 실발송 금지")
    bot = import_bot()
    if self_test:
        if not bot.TEST_MODE or bot.RECIPIENTS_ALL or bot.RECIPIENTS_CC or bot.NO_RESULT_RECEIVER != bot.GMAIL_USER:
            raise RuntimeError("본인 발송 검수 격리 설정 실패")
    elif not dry_run and (bot.TEST_MODE or bot.DRY_RUN):
        raise RuntimeError("운영 회차에 검수 환경 설정 금지")
    queue.preflight()
    path = "jobs/" + job_id + ".json"
    job, sha = queue.get(path)
    result, _ = queue.get("results/" + job_id + ".json")
    if not job or result is None:
        raise RuntimeError("대기 자료·분석 결과 미확인")
    if job["status"] in {"completed", "verified"}:
        print("이미 종결된 회차 — 재발송 0")
        return
    if job["status"] != "pending":
        raise RuntimeError("미종결 전송 상태 존재 — 재발송·롤백 보류")
    if (dry_run or self_test) and job.get("mode") != "verification":
        raise RuntimeError("운영 회차를 검수로 종결할 수 없음")
    if job.get('input', {}).get('recovery_sources'):
        validate_recovery_sources(queue, job, result)
    provider = Provider(job, result, bot, seen_hash())
    require_live_policy(queue, job["input"]["policy_hash"])
    # 규칙 정규화도 메일 직전에 몰아서 하지 않고 전부 먼저 확인한다.
    normalized = []
    with redirect_stdout(StringIO()):
        for article in job["input"]["items"]:
            if article["article_id"] in provider.analyses:
                normalized.append(bot.analyze_article(copy.deepcopy(article), provider.analysis_for(article)))
    if dry_run:
        html = render_event_preview(bot, normalized, job)
        queue.put("previews/" + job_id + ".json", {"html": html, "paid_ai_calls": 0})
        job.update(status="verified", verified_at=now().isoformat(), paid_ai_calls=0)
        queue.put(path, job, sha)
        print("구독 연결·형식·규칙·메일 렌더링 검수 완료; 발송0/API0")
        return
    if not self_test and job.get("mode") != "production":
        raise RuntimeError("검수 자료는 운영 발송에 사용할 수 없음")
    # A failed review-only completion may return to pending. The validated
    # result can change before retry; only this attempt may declare no delivery.
    for key in ("no_delivery_required", "review_required", "delivery_skipped_reason"):
        job.pop(key, None)
    job.pop("validation_withheld", None)
    if provider.withheld:
        job["validation_withheld"] = provider.withheld
    job.update(status="sending", sending_at=now().isoformat())
    reserved=queue.put(path, job, sha)
    reserved_sha=(reserved or {}).get('content',{}).get('sha')
    if not isinstance(reserved_sha,str) or not reserved_sha:
        raise RuntimeError('발송 시작 쓰기 확인 SHA 누락 — SMTP 금지')
    bot.DELIVERY_GUARD = DeliveryGuard(queue, job_id, current=(job,reserved_sha))
    guard=bot.DELIVERY_GUARD
    try:
        # 주소·기사별 판정은 비공개 자료로 보관하고 공개 Actions 로그에는 남기지 않는다.
        output = StringIO()
        with redirect_stdout(output):
            bot.main(provider)
        try:
            queue.put("logs/" + job_id + ".json", {"log": output.getvalue(), "paid_ai_calls": 0})
        except Exception as error:
            guard.note('runtime_log',error)
        bot.DELIVERY_GUARD.require_complete()
        if self_test and seen_hash() != job["input"]["seen_hash"]:
            raise RuntimeError("검수 중 처리 이력 변경")
        snapshot=guard.history_plan or Path('seen_articles.json').read_text(encoding='utf-8')
        if guard.history_plan is not None and hashlib.sha256(snapshot.encode()).hexdigest()!=seen_hash():
            raise RuntimeError('고정 이력과 로컬 저장 불일치 — 재발송 금지')
        bot.DELIVERY_GUARD.change(lambda j: j.update(status="verified" if self_test else "delivery_complete",
                                                    paid_ai_calls=0, delivered_at=None if j.get('review_required') else now().isoformat(),
                                                    self_test=self_test, seen_after_hash=seen_hash(),
                                                    seen_after_snapshot=snapshot,history_write_complete=True,
                                                    diagnostic_errors=guard.diagnostics))
        if guard.current[0].get('review_required'):
            print('검토 전용 처리 완료; 운영발송0/처리 이력 변경0/ACK 대기')
        else:
            print("본인 발송 검수 완료; API0/처리 이력 변경0" if self_test else "구독 결과 발송 접수 완료; API0/처리 이력 커밋 대기")
    except Exception:
        accepted_plan=False
        try:
            guard.require_complete()
            accepted_plan=guard.history_plan is not None and not self_test
        except RuntimeError:
            pass
        if accepted_plan:
            # Exact pre-DATA plan + complete receipts permit history-only recovery.
            guard.change(lambda j:j.update(status='delivery_complete',paid_ai_calls=0,
                self_test=False,seen_after_snapshot=guard.history_plan,
                seen_after_hash=hashlib.sha256(guard.history_plan.encode()).hexdigest(),
                history_write_complete=False,diagnostic_errors=guard.diagnostics))
            raise
        # 영수증 선기록 전 실패는 재검수 가능하다. 한 건이라도 예약되면 계속 보호한다.
        bot.DELIVERY_GUARD.change(lambda j: j.update(
            status="pending" if j.get("receipts") == {} and not j.get("delivered_at")
            and not j.get("seen_after_hash") else "uncertain"))
        raise
    finally:
        bot.DELIVERY_GUARD = None


def acknowledge(queue, job_id):
    if not JOB_ID.fullmatch(job_id):
        raise ValueError("회차 ID 오류")
    path = "jobs/" + job_id + ".json"
    job, sha = queue.get(path)
    if not job or job.get("status") != "delivery_complete":
        raise RuntimeError("전송 확인·처리 이력 커밋 전 종결 금지")
    if job.get("seen_after_hash") != seen_hash():
        raise RuntimeError("전송 후 처리 이력 불일치 — 종결 금지")
    raw,blob,commit=queue.history_source()
    if hashlib.sha256(raw).hexdigest()!=job.get('seen_after_hash'):
        raise RuntimeError('원격 main 처리 이력 불일치 — 종결 금지')
    receipts=job.get('receipts',{})
    if (not receipts and not job.get('no_delivery_required')) or any(v!='accepted' for v in receipts.values()):
        raise RuntimeError('접수 미확정 — ACK 금지')
    if 'expected_receipts' in job and set(receipts)!=set(job['expected_receipts']):
        raise RuntimeError('고정 수신자 접수 불일치 — ACK 금지')
    job.update(status="completed", completed_at=now().isoformat(),history_saved=True,
               history_blob_sha=blob,history_commit_sha=commit,history_write_complete=True)
    queue.put(path, job, sha)


def rollback_check(queue):
    index, _ = queue.get("index.json")
    for job_id in (index or {}).get("jobs", []):
        job, _ = queue.get("jobs/" + job_id + ".json")
        if job and job.get("status") in {"pending", "sending", "uncertain", "delivery_complete"}:
            raise RuntimeError("발송·처리 이력 미확정 회차 존재 — API 롤백 금지")
    print("미확정 전송 없음. 예약 정지→pending 회차 종결→기존 처리 이력 보존→명시적 API 복귀 순서")


def cancel(config, queue, job_id):
    if config["engine"] != "paused" or not JOB_ID.fullmatch(job_id):
        raise RuntimeError("일시중지 상태에서만 미발송 회차 취소 가능")
    path = "jobs/" + job_id + ".json"
    job, sha = queue.get(path)
    if not job or job.get("status") != "pending" or job.get("receipts"):
        raise RuntimeError("발송 시작·미확인 회차는 자동 취소 금지")
    job.update(status="cancelled", cancelled_at=now().isoformat())
    queue.put(path, job, sha)


def recover_state(config, queue, job_id):
    """SMTP 재발송 없이 접수 후 커밋에 실패한 이력만 복구한다."""
    if config["engine"] != "paused" or not JOB_ID.fullmatch(job_id):
        raise RuntimeError("일시중지 상태에서만 접수 후 이력 복구 가능")
    job, _ = queue.get("jobs/" + job_id + ".json")
    if not job or job.get("status") != "delivery_complete":
        raise RuntimeError("접수 완료 회차만 이력 복구 가능")
    current = seen_hash()
    if current == job.get("seen_after_hash"):
        return
    if current != job["input"]["seen_hash"]:
        raise RuntimeError("다른 처리 이력 존재 — 덮어쓰기 금지")
    snapshot = job.get("seen_after_snapshot", "")
    json.loads(snapshot)
    if hashlib.sha256(snapshot.encode()).hexdigest() != job.get("seen_after_hash"):
        raise RuntimeError("접수 후 이력 백업 불일치")
    temp = Path("seen_articles.json.subscription-tmp")
    temp.write_text(snapshot, encoding="utf-8")
    temp.replace("seen_articles.json")
    print("접수 후 처리 이력 복구; SMTP0/API0 — 커밋·ack 필요")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=["scheduled", "collect-test", "consume", "ack", "connection", "initialize", "rollback-check", "cancel", "recover-state", "recover-inputs"])
    parser.add_argument("--job-id")
    parser.add_argument("--article-id", action="append", dest="article_ids")
    parser.add_argument("--source-job-id", action="append", dest="source_job_ids")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if (args.article_ids is not None or args.source_job_ids is not None) and args.operation != 'recover-inputs':
        raise ValueError('복구 회차 생성 외 기사 선택 금지')
    config = json.loads(CONFIG.read_text())
    if config["engine"] not in {"api", "subscription", "paused"}:
        raise RuntimeError("알 수 없는 운영 모드")
    if args.operation == "scheduled" and config["engine"] == "api":
        import monitor_v2
        monitor_v2.main()
        return
    if args.operation == "scheduled" and config["engine"] == "paused":
        print("운영 일시중지 — API/수집/발송0")
        return
    queue = Queue(config)
    if args.operation == "initialize":
        queue.initialize()
    queue.preflight()
    if args.operation in {"connection", "initialize"}:
        queue.preflight()
        path = "checks/" + str(os.environ.get("GITHUB_RUN_ID") or now().strftime("%Y%m%dT%H%M%S")) + ".json"
        probe = {"checked_at": now().isoformat(), "read_write": True, "paid_ai_calls": 0}
        queue.put(path, probe)
        if queue.get(path)[0] != probe:
            raise RuntimeError("비공개 저장소 쓰기 후 읽기 검증 실패")
        print("비공개 저장소 읽기·쓰기 검수 완료; API0/발송0")
    elif args.operation in {"scheduled", "collect-test"}:
        collect(config, queue, "verification" if args.operation == "collect-test" else "production")
    elif args.operation == "recover-inputs":
        if config['engine'] != 'subscription':
            raise RuntimeError('구독 운영 모드에서만 새 복구 검토 회차 생성 가능')
        collect(config, queue, recovery_only=True, selected_ids=args.article_ids, source_job_ids=args.source_job_ids)
    elif args.operation == "consume":
        consume(config, queue, args.job_id or "", args.dry_run, args.self_test)
    elif args.operation == "ack":
        acknowledge(queue, args.job_id or "")
    elif args.operation == "cancel":
        cancel(config, queue, args.job_id or "")
    elif args.operation == "recover-state":
        recover_state(config, queue, args.job_id or "")
    else:
        queue.preflight()
        rollback_check(queue)


def cli():
    try:
        main()
    except Exception as error:
        detail = str(error)
        public_messages = {
            "INSIGHT_QUEUE_TOKEN 미등록 — 비공개 저장소 연결 불가",
            "대기 저장소 접근 실패 또는 비공개가 아님",
            "전용 대기 브랜치 없음",
            "비공개 저장소 쓰기 후 읽기 검증 실패",
        }
        # 큐 API의 HTTP 상태와 고정된 연결 오류만 공개한다. SMTP/기사 세부는 알림에만 전달.
        if detail not in public_messages and not re.fullmatch(
                r"비공개 대기 저장소 (?:GET|PUT|POST) 실패 HTTP [0-9]{3}", detail):
            detail = "상세 오류는 담당자 알림과 비공개 회차를 확인하세요."
        print("인사이트 구독 경로 보류:", type(error).__name__, detail)
        notify_error(error)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(cli())

