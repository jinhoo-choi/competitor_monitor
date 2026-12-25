"""메일·LLM을 mock으로 대체한 발송/상태 저장 회귀. 실발송·유료 호출 없음."""
import copy
import importlib
import os
import smtplib
import unittest
from contextlib import ExitStack, redirect_stdout
from io import StringIO
from unittest.mock import patch

with patch.dict(os.environ, {
    "NAVER_CLIENT_ID": "offline", "NAVER_CLIENT_SECRET": "offline",
    "ANTHROPIC_API_KEY": "offline", "GMAIL_USER": "owner@example.invalid",
    "GMAIL_APP_PASSWORD": "offline", "TEST_MODE": "0", "DRY_RUN": "0",
}):
    bot = importlib.import_module("monitor_v2")


class DeliveryRegression(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(redirect_stdout(StringIO()))
        for name, value in {
            "GMAIL_USER": "owner@example.invalid",
            "NO_RESULT_RECEIVER": "admin@example.invalid",
            "TEST_MODE": False, "DRY_RUN": False,
        }.items():
            self.stack.enter_context(patch.object(bot, name, value))

    def sender(self, refused=None, error=None):
        def send(subject, html, addr, **headers):
            if error:
                raise error
            return {addr: (550, "rejected")} if addr in (refused or set()) else {}
        return self.stack.enter_context(patch.object(bot, "_send_one", side_effect=send))

    def test_report_headers_and_envelopes_keep_roles_without_extra_delivery(self):
        from email import message_from_string
        from email.utils import getaddresses
        with patch.object(bot.smtplib, 'SMTP_SSL') as smtp:
            bot.send_email('html', [], 0)
            calls = smtp.return_value.__enter__.return_value.sendmail.call_args_list
            self.assertEqual([c.args[1] for c in calls],
                             [['kwakjin@koreainvestment.com'], ['risk_aigent@googlegroups.com']])
            for call in calls:
                mail = message_from_string(call.args[2])
                self.assertEqual([a for _, a in getaddresses(mail.get_all('To'))], bot.RECIPIENTS_ALL)
                self.assertEqual(mail['Cc'], 'risk_aigent@googlegroups.com')
                self.assertIsNone(mail['Bcc'])
            smtp.reset_mock()
            with patch.object(bot, 'TEST_MODE', True):
                bot.send_email('html', [], 0)
            call = smtp.return_value.__enter__.return_value.sendmail.call_args
            self.assertEqual(call.args[1], [bot.GMAIL_USER])
            mail = message_from_string(call.args[2])
            self.assertIsNone(mail['Cc'])
            self.assertNotIn('kwakjin', mail['To'])

    def main_fixture(self, kind="low"):
        article = {
            "title": "키움증권 신규 주문 화면 개편", "_company": "키움증권",
            "link": "https://example.invalid/article", "description": "화면 개편",
            "analysis": {"company_name": "키움증권", "impact_level": "하",
                         "impact_score": 3, "impact_domain": "MTS",
                         "event_key": "키움증권::offline-fixture"},
        }
        fixtures = {
            "preflight": True, "load_seen": {},
            "collect_articles": [] if kind == "empty" else [article],
            "hard_filter": ([article], []),
            "filter_relevant_articles": [] if kind == "irrelevant" else [article],
            "fetch_article_body": "실제 본문 대신 오프라인 fixture",
            "analyze_article": copy.deepcopy(article),
            "build_empty_html": "empty", "build_email_html": "result",
            "save_filter_log": None, "save_seen": None,
            "_usage_summary": {"total_cost_usd": 0, "calls": 0, "by_route": {}},
        }
        mocks = {name: self.stack.enter_context(patch.object(bot, name, return_value=value))
                 for name, value in fixtures.items()}
        return mocks

    def test_all_admin_routes_do_not_save_after_rejection(self):
        for kind in ("empty", "irrelevant", "low"):
            with self.subTest(kind=kind):
                mocks = self.main_fixture(kind)
                self.sender({"admin@example.invalid", "owner@example.invalid"})
                with self.assertRaisesRegex(RuntimeError, "SMTP 전원"):
                    bot.main()
                mocks["save_seen"].assert_not_called()

    def test_owner_copy_does_not_mask_admin_rejection(self):
        mocks = self.main_fixture()
        self.sender({"admin@example.invalid"})
        with self.assertRaisesRegex(RuntimeError, "담당자 메일"):
            bot.main()
        mocks["save_seen"].assert_not_called()

    def test_authentication_failure_propagates_before_state_save(self):
        mocks = self.main_fixture()
        self.sender(error=smtplib.SMTPAuthenticationError(535, b"offline"))
        with self.assertRaises(smtplib.SMTPAuthenticationError):
            bot.main()
        mocks["save_seen"].assert_not_called()

    def test_successful_low_delivery_saves_seen_once(self):
        mocks = self.main_fixture()
        send = self.sender()
        bot.main()
        mocks["save_seen"].assert_called_once()
        self.assertEqual(mocks["save_seen"].call_args.kwargs["sent_urls"],
                         {"https://example.invalid/article"})
        self.assertEqual({call.args[2] for call in send.call_args_list},
                         {"admin@example.invalid", "owner@example.invalid"})

    def test_successful_admin_is_not_retried_for_owner_copy_failure(self):
        mocks = self.main_fixture()
        self.sender({"owner@example.invalid"})
        bot.main()
        mocks["save_seen"].assert_called_once()

    def test_default_admin_owner_rejection_does_not_save(self):
        self.stack.enter_context(patch.object(bot, "NO_RESULT_RECEIVER", ""))
        mocks = self.main_fixture()
        self.sender({"owner@example.invalid"})
        with self.assertRaises(RuntimeError):
            bot.main()
        mocks["save_seen"].assert_not_called()

    def test_withheld_analysis_not_marked_as_sent(self):
        mocks = self.main_fixture()
        mocks["analyze_article"].return_value["_body_failed"] = True
        send = self.sender()
        bot.main()
        mocks["save_seen"].assert_not_called()
        self.assertEqual(len(send.call_args_list), 1)
        subject, html, target = send.call_args.args
        self.assertEqual(target, bot.OPERATIONAL_OWNER)
        self.assertIn("[인사이트]", subject)
        self.assertIn("검토 보류 1건 (본문 확인 1건)", html)
        self.assertNotIn("런타임 오류", html)
        self.assertEqual(mocks["save_filter_log"].call_args.args[4],
                         {mocks["analyze_article"].return_value["title"]: "원문 확인 미완료"})

    def test_mixed_run_sends_valid_findings_and_owner_footer(self):
        mocks = self.main_fixture()
        valid = copy.deepcopy(mocks["analyze_article"].return_value)
        valid["analysis"].update(impact_level="중", impact_score=6)
        withheld = copy.deepcopy(valid)
        withheld.update(title="다른 기사", link="https://example.invalid/withheld", _body_failed=True)
        mocks["collect_articles"].return_value = [valid, withheld]
        mocks["hard_filter"].return_value = ([valid, withheld], [])
        mocks["filter_relevant_articles"].return_value = [valid, withheld]
        mocks["analyze_article"].side_effect = copy.deepcopy([valid, withheld])
        send = self.sender()
        bot.main()
        mocks["save_seen"].assert_called_once()
        self.assertEqual(mocks["save_seen"].call_args.kwargs["sent_urls"], {valid["link"]})
        self.assertEqual([a["link"] for a in mocks["build_email_html"].call_args.args[0]], [valid["link"]])
        self.assertTrue(all("[인사이트]" in c.args[0] for c in send.call_args_list))
        copies = [c for c in send.call_args_list if "검토 보류" in c.args[1]]
        self.assertEqual([c.args[2] for c in copies], [bot.OPERATIONAL_OWNER])
        self.assertIn("본문 확인 1건", copies[0].args[1])
        self.assertEqual(mocks["save_filter_log"].call_args.args[4], {"다른 기사": "원문 확인 미완료"})

    def test_group_delivery_retains_partial_failure_behavior(self):
        self.sender({"group@example.invalid"})
        refused = bot._smtp_send("subject", "html", ["group@example.invalid"])
        self.assertIn("group@example.invalid", refused)

    def provider_notice(self, titles, *, valid_first=False):
        from types import SimpleNamespace
        mocks = self.main_fixture()
        valid = copy.deepcopy(mocks["analyze_article"].return_value)
        valid.update(article_id="valid", title="직전 정상 기사 제목")
        holds = [dict(copy.deepcopy(valid), article_id=f"held-{i}", title=title,
                      link=f"https://example.invalid/held-{i}")
                 for i, title in enumerate(titles)]
        articles = ([valid] if valid_first else []) + holds
        reasons = {a["article_id"]: "같은 보류 사유" for a in holds}
        mocks["hard_filter"].return_value = (articles, [])
        provider = SimpleNamespace(
            collect=lambda seen: copy.deepcopy(articles),
            relevant=lambda rows: rows,
            analysis_for=lambda article: (None if article["article_id"] in reasons
                                         else copy.deepcopy(article["analysis"])),
            withheld=reasons,
        )
        send = self.sender()
        with patch.object(bot, "send_email_error") as notice:
            bot.main(provider)
        notice.assert_not_called()
        self.assertEqual(mocks["save_filter_log"].call_args.args[4], reasons)
        [body] = [c.args[1] for c in send.call_args_list if c.args[2] == bot.OPERATIONAL_OWNER]
        self.assertIn(f"검토 보류 {len(holds)}건 (기타 검증 {len(holds)}건)", body)
        for article in holds:
            self.assertNotIn(article["title"], body)
            self.assertNotIn(article["article_id"], body)
        return mocks

    def test_provider_first_article_withheld_keeps_owner_summary_and_no_report(self):
        mocks = self.provider_notice(["처음부터 보류된 기사"])
        mocks["analyze_article"].assert_not_called()
        mocks["save_seen"].assert_not_called()
        mocks["build_email_html"].assert_not_called()

    def test_provider_consecutive_holds_keep_only_valid_seen(self):
        mocks = self.provider_notice(["한미약품·삼성증권 바이오 행사", "롯데 주주우대 연계"], valid_first=True)
        mocks["save_seen"].assert_called_once()
        self.assertEqual(mocks["save_seen"].call_args.kwargs["sent_urls"],
                         {"https://example.invalid/article"})

    def test_provider_same_title_and_reason_holds_count_distinct_article_ids(self):
        self.provider_notice(["같은 제목", "같은 제목"], valid_first=True)

    def test_footer_uses_only_fixed_labels_and_never_raw_reason(self):
        footer = bot._hold_footer({"a": "회사 귀속 불일치", "b": "본문 절단 <img>",
                                   "c": "본문 미수집", "d": "비공개 <script>"})
        self.assertIn("검토 보류 4건 (귀속 확인 1건 · 본문 확인 2건 · 기타 검증 1건)", footer)
        self.assertNotIn("비공개", footer)
        self.assertNotIn("<img", footer)
        self.assertNotIn("<script", footer)
        self.assertNotIn("\n", footer)
        self.assertEqual(bot._hold_footer({}), "")
        for flag in ("TEST_MODE", "DRY_RUN"):
            with patch.object(bot, flag, True), patch.object(bot, "_send_one") as send:
                self.assertEqual(bot._hold_footer({"a": "본문 절단"}), "")
                bot._send_owner_copy("subject", "html", footer)
                send.assert_not_called()

    def test_admin_and_sender_copies_cannot_see_owner_footer(self):
        send = self.sender()
        with patch.object(bot, "OPERATIONAL_OWNER", bot.NO_RESULT_RECEIVER):
            self.assertIsNone(bot.send_email_no_result("subject", "html", "private"))
        self.assertEqual([(c.args[2], c.args[1]) for c in send.call_args_list],
                         [(bot.NO_RESULT_RECEIVER, "htmlprivate"), (bot.GMAIL_USER, "html")])

    def test_test_mode_still_sends_only_owner(self):
        self.stack.enter_context(patch.object(bot, "TEST_MODE", True))
        send = self.sender()
        bot.send_email_no_result("subject", "html")
        self.assertEqual([call.args[2] for call in send.call_args_list],
                         ["owner@example.invalid"])




class OwnerAlertRegression(unittest.TestCase):
    def article(self):
        return {"title": "키움증권 서비스 오류 개선", "_company": "키움증권",
                "analysis": {"impact_level": "중", "impact_score": 6.0,
                             "summary": "서비스 장애 대응 기능 개선", "action_point": "투자 위험 유의사항 확인"}}

    def test_verified_findings_and_business_cautions_remain(self):
        article = self.article()
        with patch.object(bot, "INSIGHT_ENGINE", "subscription"):
            html = bot.build_email_html([article], 1, 1)
        self.assertIn("서비스 장애 대응 기능 개선", html)
        self.assertIn("투자 위험 유의사항 확인", html)

    def test_incomplete_cards_withheld_without_mutation(self):
        for change in ({"_body_failed": True}, {"_body_from_similar": True}, {"analysis": None}):
            article = self.article(); article.update(change)
            before = copy.deepcopy(article)
            with patch.object(bot, "INSIGHT_ENGINE", "subscription"):
                html = bot.build_email_html([article], 1, 1)
            self.assertNotIn(article["title"], html)
            self.assertEqual(article, before)
            self.assertEqual(bot._card(article), "")
            self.assertEqual(bot._card_low(article), "")
        article = self.article()
        article["analysis"]["summary"] += " [본문 미수집]"
        self.assertEqual(bot._executive_articles([article]), [])

    def test_error_only_owner_and_guard_restored(self):
        guard = object()
        with patch.object(bot, "GMAIL_USER", "owner@example.invalid"), \
             patch.object(bot, "NO_RESULT_RECEIVER", "executives@example.invalid"), \
             patch.object(bot, "DELIVERY_GUARD", guard), \
             patch.object(bot, "_send_one") as send:
            def check(*args):
                self.assertIsNone(bot.DELIVERY_GUARD)
                self.assertEqual(args[2], "myboy3743@gmail.com")
                return {}
            send.side_effect = check
            self.assertTrue(bot.send_email_error("failure", "details"))
            self.assertIs(bot.DELIVERY_GUARD, guard)

    def test_invalid_owner_fails_closed(self):
        for owner in ("", "a@example.invalid,b@example.invalid", "bad\nheader@example.invalid"):
            with patch.object(bot, "OPERATIONAL_OWNER", owner), patch.object(bot, "_send_one") as send:
                self.assertFalse(bot.send_email_error("failure", "details"))
                send.assert_not_called()

    def test_notice_and_error_labels_keep_owner_and_receipts_isolated(self):
        guard = object()
        for operational in (False, True):
            with self.subTest(operational=operational), patch.object(bot, "DELIVERY_GUARD", guard), \
                 patch.object(bot, "TEST_PREFIX", "[TEST] "), patch.object(bot, "_send_one", return_value={}) as send:
                self.assertTrue(bot.send_email_error("검증 <항목>", "본문 & 확인", operational=operational))
                subject, html, receiver = send.call_args.args
                self.assertEqual(receiver, bot.OPERATIONAL_OWNER)
                self.assertTrue(subject.startswith("[TEST] "))
                self.assertIn("검토 필요" if operational else "오류", subject)
                self.assertIn("확인 항목" if operational else "스택 트레이스", html)
                self.assertEqual("런타임 오류" in html, not operational)
                self.assertIn("검증 &lt;항목&gt;", html)
                self.assertIs(bot.DELIVERY_GUARD, guard)

    def test_private_log_distinguishes_withheld_from_duplicate(self):
        valid = {"title": "정상 기사", "analysis": {"impact_level": "중"}}
        withheld = {"title": "보류 기사"}
        duplicate = {"title": "중복 기사"}
        from unittest.mock import MagicMock
        guard = MagicMock()
        with patch.object(bot, "DELIVERY_GUARD", guard):
            bot.save_filter_log([valid, withheld, duplicate], [], [valid, withheld, duplicate],
                                [valid], {"보류 기사": "원문 확인 미완료"})
        entries = {e["title"]: e for e in guard.save_log.call_args.args[0]["entries"]}
        self.assertEqual(entries["정상 기사"]["decision"], "SENT")
        self.assertEqual(entries["보류 기사"]["decision"], "WITHHELD")
        self.assertEqual(entries["보류 기사"]["reason"], "원문 확인 미완료")
        self.assertEqual(entries["중복 기사"]["decision"], "DEDUP_EXCLUDED")

    def test_same_title_distinct_ids_do_not_share_recovery_decision(self):
        valid = {'title': 'Same synthetic title', 'article_id': 'sent-id',
                 'analysis': {'impact_level': '중'}}
        withheld = {'title': valid['title'], 'article_id': 'withheld-id'}
        limited = {'title': valid['title'], 'article_id': 'limited-id'}
        excluded = {'title': valid['title'], 'article_id': 'excluded-id'}
        from unittest.mock import MagicMock
        guard = MagicMock()
        with patch.object(bot, 'DELIVERY_GUARD', guard):
            bot.save_filter_log([valid, withheld, limited, excluded], [],
                [valid, withheld], [valid], {'withheld-id': 'Synthetic incomplete body'},
                analysis_limited=[limited])
        entries = {e['article_id']: e['decision'] for e in guard.save_log.call_args.args[0]['entries']}
        self.assertEqual(entries, {'sent-id': 'SENT', 'withheld-id': 'WITHHELD',
                                  'limited-id': 'ANALYSIS_LIMIT_EXCLUDED', 'excluded-id': 'AI_EXCLUDED'})

    def test_attribution_exclusion_is_not_a_runtime_failure(self):
        with patch.object(bot, "_ai_create", side_effect=AssertionError("API forbidden")), \
             patch.object(bot, "_OPERATIONAL_NOTES", []):
            article = bot.analyze_article(self.article(), external_analysis={"company_name":"한국투자증권"})
            self.assertIsNone(article["analysis"])
            self.assertIn("귀속", bot._withhold_reason(article))
            self.assertFalse(bot._OPERATIONAL_NOTES)

    def test_analysis_circuit_breaker_reports_one_operational_incident(self):
        with patch.object(bot, "_ai_create", side_effect=RuntimeError("offline")), \
             patch.object(bot, "_ai_fail_count", 0), patch.object(bot, "_OPERATIONAL_NOTES", []), \
             patch.object(bot, "send_email_error", return_value=True) as alert, \
             patch.object(bot, "DRY_RUN", False), patch.object(bot, "_run_main") as run:
            run.side_effect = lambda provider: [bot.analyze_article(self.article())
                                                for _ in range(bot.MAX_AI_FAILS + 1)]
            bot.main()
            alert.assert_called_once()
            self.assertIn("연속 실패", alert.call_args.args[1])

    def test_run_alerts_are_separate_and_dry_run_silent(self):
        def run(provider): bot._OPERATIONAL_NOTES.append("일부 수신자 SMTP 접수 실패")
        with patch.object(bot, "_run_main", side_effect=run), \
             patch.object(bot, "send_email_error", return_value=True) as alert, \
             patch.object(bot, "DRY_RUN", False):
            bot.main()
            alert.assert_called_once()
            self.assertEqual(alert.call_args.kwargs, {"operational": True})
            with patch.object(bot, "DRY_RUN", True): bot.main()
            alert.assert_called_once()


class OwnCompanyExclusionRegression(unittest.TestCase):
    """자사 별칭 경계 회귀. 네트워크·메일·유료 API·운영 이력 변경 없음."""

    def test_independent_aliases_remain_excluded(self):
        for text in (
            '한국투자증권', '한국투자증권은 신규 서비스를 출시했다',
            '한투', '[한투] 이벤트', '한투, 연금 상담 개시', '한투증권',
            '한투는', '한투가', '한투의', '한투를', '한투와', '한투도',
            '한투에서 신규 서비스를 출시했다', '한투에는', '한투로 이동',
            '한투증권은', '한투증권이', '한투증권과', '한투에서도',
            '한투만의', '한투보다', '한투와의', '한투부터', '한투까지는',
            '신한투자증권과 한투의 경쟁', '뱅키스', 'eFriend Plus',
        ):
            with self.subTest(text=text):
                self.assertIsNotNone(bot.KIS_EXCLUDE_RE.search(text))

    def test_competitor_names_and_other_words_are_not_own_aliases(self):
        for text in (
            '신한투자증권', '신한투자', '신한투자증권은 Npay 챌린지 진행',
            '신한투자증권의 서비스', '신한금융투자', '신한證', '신한投',
            '대한투자증권', '한투자', '무한투자', '키움증권', '삼성증권',
        ):
            with self.subTest(text=text):
                self.assertIsNone(bot.KIS_EXCLUDE_RE.search(text))

    def test_collection_keeps_shinhan_and_excludes_actual_own_mentions(self):
        cases = [
            ('신한투자증권, Npay 챌린지 진행', '신한투자증권 신규 서비스', True),
            ('신<b>한투</b>자증권, Npay 챌린지 진행', '신한투자 서비스', True),
            ('한국<b>투자</b>증권 신규 서비스', '', False),
            ('한<b>투</b>, 증권 서비스 출시', '', False),
            ('증권 서비스 개편', '한투는 신규 서비스를 출시했다', False),
            ('증권 서비스 개편', '한투', False),
            ('증권 서비스 개편 한투', '신규 서비스 출시', False),
            ('신한투자증권 신규 서비스', '한투와 경쟁', False),
            ('키움증권 신규 서비스', '뱅키스 이벤트', False),
            ('삼성증권 신규 서비스', 'eFriend 이벤트', False),
        ]
        for title, description, keep in cases:
            article = {'title': title, 'description': description,
                       'link': 'https://example.invalid/kis-regression'}
            with self.subTest(title=title, description=description), \
                 patch.object(bot, 'COMPETITORS', {'신한투자증권': ['fixture']}), \
                 patch.object(bot, 'BROAD_KEYWORDS', {}), \
                 patch.object(bot, '_crawl_keyword', return_value=('targeted', '신한투자증권', [article])), \
                 patch.object(bot, '_is_within_cutoff', return_value=True), \
                 patch.object(bot, 'is_duplicate', return_value=False), \
                 patch.object(bot, 'get_press_tier', return_value=('fixture', 1)), \
                 redirect_stdout(StringIO()):
                result = bot.collect_articles({})
                self.assertEqual(len(result), int(keep))

    def test_analyzed_company_keeps_shinhan_but_drops_own_company(self):
        for company, keep in (
            ('신한투자증권', True), ('신한투자', True), ('신한금융투자', True),
            ('키움증권', True), ('한국투자증권', False), ('한투', False),
            ('한투증권', False), ('뱅키스', False), ('eFriend', False),
        ):
            article = {'title': company + ', Npay 챌린지 진행',
                       '_body': bot.canonicalize_company(company) + '은 신규 디지털 서비스를 출시했다.',
                       '_company': '미확인'}
            analysis = {'company_name': company, 'impact_score': 4.2,
                        'impact_level': '하', 'impact_domain': 'MTS플랫폼',
                        'threat_type': '기능강화', 'event_key': company + '_서비스_202610'}
            with self.subTest(company=company), \
                 patch.object(bot, '_ai_create', side_effect=AssertionError('paid API forbidden')), \
                 redirect_stdout(StringIO()):
                result = bot.analyze_article(article, analysis)
                self.assertEqual(result['analysis'] is not None, keep)
                if keep:
                    self.assertEqual(result['analysis']['impact_score'], 4.2)
                    self.assertEqual(result['analysis']['impact_level'], '하')
                    self.assertEqual(result['_company'], company)

if __name__ == "__main__":
    unittest.main()

