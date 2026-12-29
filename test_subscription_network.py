"""Offline network tests for private queue retries and Naver News search."""
import io
import json
import os
import unittest
import urllib.error
import urllib.parse
from unittest.mock import patch
import subscription_bridge as bridge


class Network(unittest.TestCase):
    def setUp(self):
        with patch.dict(os.environ, {'INSIGHT_QUEUE_TOKEN':'offline'}):
            self.queue=bridge.Queue({'queue_repository':'jinhoo-choi/insight-bot-data',
                'queue_branch':'main','queue_prefix':'subscription/insight'})
    def error(self, code):
        return urllib.error.HTTPError('https://example.invalid',code,'offline',{},None)
    def test_get_recovers_after_500_and_503(self):
        with patch.object(bridge.urllib.request,'urlopen',side_effect=[self.error(500),
                self.error(503),io.BytesIO(json.dumps({'private':True}).encode())]) as request, \
             patch.object(bridge.time,'sleep') as sleep:
            self.assertEqual(self.queue.request(''),{'private':True})
            self.assertEqual(request.call_count,3)
            self.assertEqual([x.args[0] for x in sleep.call_args_list],[1,2])
    def test_get_network_failure_is_bounded(self):
        with patch.object(bridge.urllib.request,'urlopen',side_effect=urllib.error.URLError('offline')) as request, \
             patch.object(bridge.time,'sleep'):
            with self.assertRaisesRegex(RuntimeError,'GET 네트워크 실패'):
                self.queue.request('')
            self.assertEqual(request.call_count,3)
    def test_mutation_failure_is_never_retried(self):
        for method in ['PUT','POST']:
            with self.subTest(method=method), patch.object(bridge.urllib.request,'urlopen',
                    side_effect=self.error(500)) as request, patch.object(bridge.time,'sleep') as sleep:
                with self.assertRaisesRegex(RuntimeError,method+' 실패 HTTP 500'):
                    self.queue.request('',method,{})
                self.assertEqual(request.call_count,1); sleep.assert_not_called()
    def test_missing_file_and_auth_failure_fail_without_other_identity(self):
        with patch.object(bridge.urllib.request,'urlopen',side_effect=self.error(404)) as request:
            self.assertIsNone(self.queue.request('')); self.assertEqual(request.call_count,1)
        with patch.object(bridge.urllib.request,'urlopen',side_effect=self.error(403)) as request:
            with self.assertRaisesRegex(RuntimeError,'HTTP 403'):self.queue.request('')
            self.assertEqual(request.call_count,1)


class NaverNews(unittest.TestCase):
    def setUp(self):
        with patch.dict(os.environ, {
            "NAVER_CLIENT_ID": "offline", "NAVER_CLIENT_SECRET": "offline",
            "GMAIL_USER": "offline@example.invalid", "GMAIL_APP_PASSWORD": "offline",
            "INSIGHT_ENGINE": "subscription",
        }):
            import monitor_v2 as bot
        self.bot = bot
        self.request = self.enterContext(patch.object(bot.urllib.request, "urlopen"))
        self.sleep = self.enterContext(patch.object(bot.time, "sleep"))

    @staticmethod
    def response(items, total=200):
        return io.BytesIO(json.dumps({"items": items, "total": total}).encode())

    def params(self):
        return [urllib.parse.parse_qs(urllib.parse.urlsplit(call.args[0].full_url).query)
                for call in self.request.call_args_list]

    def test_regular_queries_obey_page_and_daily_limits(self):
        # Simulate full pages for every configured keyword, without live requests.
        from collections import defaultdict
        self.request.side_effect = lambda *a, **kw: self.response([{}] * 20)
        with patch.object(self.bot, "_is_within_cutoff", return_value=False):
            self.bot.collect_articles({})
        starts = defaultdict(list)
        for params in self.params():
            self.assertEqual(set(params), {"query", "display", "start"})
            self.assertEqual(params["display"], ["20"])
            starts[params["query"][0]].append(int(params["start"][0]))
        keywords = set(self.bot.BROAD_KEYWORDS)
        for group in self.bot.COMPETITORS.values():
            keywords.update(group)
        self.assertEqual(set(starts), keywords)
        pages = min(10, max(1, self.bot.NAVER_NEWS_PAGES))
        for values in starts.values():
            self.assertEqual(values, list(range(1, 20 * pages, 20)))
        self.assertLessEqual(2 * self.request.call_count, 5000)
        self.assertEqual(self.sleep.call_count, self.request.call_count)
        self.assertTrue(all(call.args[0] >= 0.25 for call in self.sleep.call_args_list))

    def test_page_limit_never_requests_start_beyond_181(self):
        self.request.side_effect = lambda *a, **kw: self.response([{}] * 20, total=999)
        with patch.object(self.bot, "NAVER_NEWS_PAGES", 99):
            self.assertEqual(len(self.bot.fetch_naver_news("증권사 제휴")), 200)
        self.assertEqual([int(p["start"][0]) for p in self.params()], list(range(1, 182, 20)))

    def test_similar_news_uses_one_page_even_when_full(self):
        self.request.side_effect = lambda *a, **kw: self.response([{}] * 3)
        self.bot.fetch_naver_news("증권 & 제휴", display=3)
        self.assertEqual(self.params(), [{"query": ["증권 & 제휴"], "display": ["3"], "start": ["1"]}])

    def test_final_page_and_later_failure_preserve_previous_results(self):
        self.enterContext(patch.object(self.bot, "NAVER_NEWS_PAGES", 4))
        for last, count in [(self.response([], 40), 20), (self.response([{}] * 20, 40), 40),
                            (urllib.error.URLError("offline"), 20)]:
            with self.subTest(count=count, last=last):
                self.request.reset_mock()
                self.request.side_effect = [self.response([{}] * 20), last]
                self.assertEqual(len(self.bot.fetch_naver_news("키움증권")), count)
                self.assertEqual(self.request.call_count, 2)

    def test_unsorted_dates_and_duplicates_across_pages(self):
        from datetime import datetime, timedelta
        from email.utils import format_datetime
        self.enterContext(patch.object(self.bot, "NAVER_NEWS_PAGES", 4))
        now = datetime.now(self.bot.KST)

        def article(key, hours, title):
            return {"link": "https://example.invalid/" + key, "title": title,
                    "pubDate": format_datetime(now - timedelta(hours=hours))}

        old = article("a", 25, "증권사 서비스 출시")
        recent = article("a", 23, "증권사 서비스 출시")
        newest = article("b", 1, "증권사 해외주식 자동투자 서비스 신규 출시")
        self.request.side_effect = [
            self.response([old] * 20),
            self.response([recent] + [old] * 19),
            self.response([article("a?utm_source=news", 2, "증권사 제휴"), old, newest,
                           article("c", 1, newest["title"])]),
        ]
        stats = {}
        with patch.object(self.bot, "COMPETITORS", {}), \
             patch.object(self.bot, "BROAD_KEYWORDS", ["증권사 협업"]):
            articles = self.bot.collect_articles({}, stats=stats)
        self.assertEqual([a["link"] for a in articles], [recent["link"], newest["link"]])
        self.assertEqual(articles[0]["pubDate"], recent["pubDate"])
        self.assertEqual(stats["upstream_count"], 44)
        self.assertEqual(self.request.call_count, 3)


if __name__=='__main__':unittest.main()
