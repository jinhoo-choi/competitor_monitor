"""Offline report delivery with a temporary notice and no external SMTP or GitHub."""
import base64
import html
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

import yaml

import executive_notice as notice
from test_delivery_regress import bot

SEED = {"enabled": True, "date": "12/28", "category": "운영 안정성",
        "summary": "금액·사건 병합 정확도 개선 및 알림 체계 정리", "consumed": False}
LABEL = "시스템 업데이트"


class NoticeValidation(unittest.TestCase):
    def test_format_and_escaping(self):
        with patch.object(html, "escape", wraps=html.escape) as escape:
            banner = notice.render(SEED)
        self.assertEqual([c.args[0] for c in escape.call_args_list], [SEED["summary"], "12/28"])
        self.assertEqual(banner,
            '<div style="background:#F3F6FB;border-left:4px solid #2563EB;border-radius:6px;'
            'padding:11px 14px;margin-bottom:16px;color:#1E293B;font:14px/1.5 Arial,sans-serif;">'
            '<strong style="color:#1D4ED8;">시스템 업데이트</strong> '
            '금액·사건 병합 정확도 개선 및 알림 체계 정리 <span style="color:#64748B;">(12/28)</span></div>')

    def test_whitelist(self):
        for category in ("탐지 범위", "탐지 정확도", "알림 체계", "운영 안정성", "수집 채널"):
            with self.subTest(category=category):
                line = "수집 채널 6곳 → 18곳 (12곳 확대), 탐지/알림 개선."
                banner = notice.render(dict(SEED, category=category, summary="  " + line + "  "))
                self.assertIn(" " + line + " <span", banner)
        self.assertTrue(notice.render(dict(SEED, summary="가"*45)))

    def test_exact_schema_and_types(self):
        for field in SEED:
            data = SEED.copy()
            del data[field]
            self.assertFalse(notice.render(data))
        for change in (dict(enabled=False), dict(consumed=True), dict(enabled=1), dict(consumed=0),
                       dict(style="색"), dict(category="기타"), dict(category=[]), dict(date=1228),
                       dict(date="1/28"), dict(date="12/28\n"), dict(date="１２/２８"), dict(summary=None)):
            with self.subTest(change=change):
                self.assertFalse(notice.render(dict(SEED, **change)))
        for other in (None, [], "문구"):
            self.assertFalse(notice.render(other))

    def test_blocked_words_codes_and_characters(self):
        words = ("크롤링 정규식 파싱 배포 머지 브랜치 커밋 워크플로 스크립트 로그 디버깅 예외 쿠키 세션 캐시 "
                 "인덱스 서버 클라우드 파이프라인 엔드포인트 응답코드 타임아웃 리팩터링 테스트 유닛 헤더 프리플라이트 "
                 "재로그인 코드 버그 패치 수정사항 오류코드 상태코드 쿼리 토큰 스토리지 백엔드 프론트 "
                 "401 403 404 429 500 502 503 PR API CI HTTP CORS SMTP JSON GitHub Codex gw/v4 likeusstock "
                 "# _ ` {} <태그> :// 🚀").split()
        invalid = ["탐지 " + word + " 개선" for word in words]
        invalid += ["", "   ", "가"*46, "\n탐지", "정확도\r", "탐지\t", "가\n나", "가\u2028나"]
        for line in invalid:
            with self.subTest(line=line):
                self.assertEqual(notice.render(dict(SEED, summary=line)), "")


class NoticeDelivery(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.path = self.root / "executive_update_notice.json"
        stack.enter_context(patch.object(notice, "NOTICE", self.path))
        stack.enter_context(patch.dict(os.environ, GITHUB_OUTPUT=""))
        stack.enter_context(patch.multiple(bot, TEST_MODE=False, DRY_RUN=False, DELIVERY_GUARD=None,
                                          INSIGHT_ENGINE="subscription", _OPERATIONAL_NOTES=[],
                                          RECIPIENTS_ALL=["to@example.invalid"], RECIPIENTS_CC=["cc@example.invalid"],
                                          GMAIL_USER="owner@example.invalid", NO_RESULT_RECEIVER="owner@example.invalid"))
        self.send = stack.enter_context(patch.object(bot, "_send_one", return_value={}))
        self.articles = [{"title": "주문 화면 개편", "_company": "키움증권",
                          "analysis": {"impact_level": "중", "impact_score": 6.0,
                                       "summary": "주문 화면 개편", "action_point": "주문 절차 비교"}}]
        self.body = bot.build_email_html(self.articles, 1, 1)
        self.write(SEED)

    def write(self, data):
        self.path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def report(self):
        bot.send_email(self.body, self.articles, 1)

    def test_full_report_only_once_after_last_acceptance(self):
        def accept(*args, **kwargs):
            self.assertEqual(json.loads(self.path.read_text()), SEED)
            return {}
        self.send.side_effect = accept
        self.report()
        self.assertEqual(self.send.call_count, 2)
        for call in self.send.call_args_list:
            body = call.args[1]
            self.assertEqual(body.count(LABEL), 1)
            self.assertLess(body.index(LABEL), body.index("인사이트봇", body.index("<body")))
            self.assertEqual(body.replace(notice.render(SEED), ""), self.body)
            self.assertIn("최진후 차장", body)
        self.assertEqual(json.loads(self.path.read_text()), dict(SEED, consumed=True))
        self.send.reset_mock(side_effect=True)
        self.report()
        self.assertEqual([c.args[1] for c in self.send.call_args_list], [self.body]*2)

    def test_bad_data_does_not_interrupt_report(self):
        for value in (None, "{", '{"enabled":true,' + json.dumps(SEED)[1:],
                      json.dumps(dict(SEED, summary="403")), json.dumps(dict(SEED, html="<b>"))):
            with self.subTest(value=value):
                if value is None:
                    self.path.unlink()
                else:
                    self.path.write_text(value)
                self.send.reset_mock()
                self.report()
                self.assertEqual([c.args[1] for c in self.send.call_args_list], [self.body]*2)
                self.assertEqual(self.path.read_text() if self.path.exists() else None, value)

    def test_admin_review_and_test_do_not_consume(self):
        bot.send_email_no_result("하", self.body)
        bot.send_email_no_result("0건", self.body)
        bot._send_owner_copy("보류", self.body, "담당자 전용")
        for flag in ("TEST_MODE", "DRY_RUN"):
            with patch.object(bot, flag, True):
                self.report()
        self.assertTrue(self.send.called)
        self.assertTrue(all(LABEL not in c.args[1] for c in self.send.call_args_list))
        self.assertEqual(json.loads(self.path.read_text()), SEED)

    def test_partial_rejection_uncertain_and_missing_receipt(self):
        self.send.side_effect = [{}, {"cc@example.invalid": (550, "refused")}]
        self.report()
        self.assertEqual(json.loads(self.path.read_text()), SEED)
        self.send.side_effect = [{}, TimeoutError()]
        with self.assertRaises(TimeoutError):
            self.report()
        self.send.reset_mock(side_effect=True)
        guard = Mock()
        guard.require_complete.side_effect = RuntimeError("uncertain")
        with patch.object(bot, "DELIVERY_GUARD", guard):
            self.report()
        guard.require_complete.assert_called_once()
        self.assertEqual(json.loads(self.path.read_text()), SEED)

    def test_render_and_write_errors_are_nonfatal(self):
        with patch.object(notice, "render", side_effect=ValueError):
            self.report()
        self.assertEqual([c.args[1] for c in self.send.call_args_list], [self.body]*2)
        with patch.object(notice, "consume", side_effect=OSError):
            self.report()
        self.assertEqual(self.send.call_count, 4)
        self.assertEqual(json.loads(self.path.read_text()), SEED)

    def test_changed_notice_is_not_consumed(self):
        replacement = dict(SEED, date="12/29")
        self.send.side_effect = lambda *a, **kw: self.write(replacement) or {}
        self.report()
        self.assertEqual(json.loads(self.path.read_text()), replacement)

    def test_actions_persist_only_the_shown_version_separately(self):
        output = self.root / "outputs"
        with patch.dict(os.environ, GITHUB_OUTPUT=str(output)):
            self.report()
        values = dict(row.split("=", 1) for row in output.read_text().splitlines())
        sha = subprocess.check_output(["git", "hash-object", self.path], text=True).strip()
        self.assertEqual(values["notice_sha"], sha)
        self.assertEqual(json.loads(base64.b64decode(values["notice_content"])), dict(SEED, consumed=True))
        for name, job in [("subscription_consume", "consume"), ("run_monitor", "run")]:
            workflow = yaml.safe_load(Path(f".github/workflows/{name}.yml").read_text())
            steps = workflow["jobs"][job]["steps"]
            step = steps[-1]
            self.assertTrue(step["continue-on-error"])
            self.assertIn("refs/heads/main", step["if"])
            self.assertIn("outputs.notice_sha != ''", step["if"])
            self.assertIn('sha="$SHA"', step["run"])
            self.assertIn("contents/executive_update_notice.json", step["run"])
