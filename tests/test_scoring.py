from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from astrbot_plugin_linuxdo_digest.linuxdo_client import LinuxDoClient
from astrbot_plugin_linuxdo_digest.models import (
    DigestTopic,
    ForumTopic,
    InterestProfile,
    TopicSummary,
    parse_profiles,
)
from astrbot_plugin_linuxdo_digest.reddit_client import RedditClient
from astrbot_plugin_linuxdo_digest.scoring import (
    apply_profile_terms,
    html_to_text,
    passes_coarse_filters,
    score_topic,
    sort_scored_topics,
    sort_topics_by_final_rank,
    split_terms,
)
from astrbot_plugin_linuxdo_digest.state_store import StateStore
from astrbot_plugin_linuxdo_digest.summarizer import TopicSummarizer


class ScoringTests(unittest.TestCase):
    def test_split_terms_handles_multiple_delimiters(self) -> None:
        self.assertEqual(
            split_terms("api, 插件\nAstrBot；OneBot，API"),
            ["api", "插件", "astrbot", "onebot"],
        )

    def test_html_to_text_strips_tags(self) -> None:
        self.assertEqual(
            html_to_text("<p>Hello <strong>World</strong></p>"),
            "Hello World",
        )

    def test_score_topic_prefers_relevant_topics(self) -> None:
        profile = InterestProfile(
            name="tech",
            keywords=["api", "astrbot"],
            categories=["develop"],
            tags=["插件"],
            min_interest_score=40,
        )
        topic = ForumTopic(
            id=1,
            title="AstrBot 插件开发 API 指南",
            slug="topic",
            url="https://linux.do/t/topic/1",
            last_posted_at="2026-04-22T06:00:00+00:00",
            posts_count=18,
            views=1200,
            like_count=150,
            tags=["插件"],
            category_name="开发调优",
            category_slug="develop",
            first_post_text="这篇帖子介绍了 AstrBot 插件开发中的 API 调用方式。",
        )
        scored = score_topic(topic, profile, daily_rank=3)
        self.assertIsNotNone(scored)
        assert scored is not None
        self.assertGreaterEqual(scored.score, 70)
        self.assertTrue(any("标题命中" in reason for reason in scored.reasons))

    def test_apply_profile_terms_merges_presets_and_custom_values(self) -> None:
        profile = InterestProfile(name="ai")
        profile = apply_profile_terms(
            profile,
            {
                "keyword_presets": ["openai", "codex"],
                "keywords": "人工智能, ChatGPT",
                "source_presets": ["linuxdo"],
                "sources": "reddit",
                "exclude_keyword_presets": ["抽奖"],
                "exclude_keywords": "闲聊",
                "category_presets": ["develop", "news"],
                "categories": "开发调优",
                "tag_presets": ["OpenAI", "MCP"],
                "tags": "插件, 自动化",
            },
        )
        self.assertEqual(profile.sources, ["linuxdo", "reddit"])
        self.assertEqual(profile.keywords, ["openai", "codex", "人工智能", "chatgpt"])
        self.assertEqual(profile.exclude_keywords, ["抽奖", "闲聊"])
        self.assertEqual(profile.categories, ["develop", "news", "开发调优"])
        self.assertEqual(profile.tags, ["openai", "mcp", "插件", "自动化"])

    def test_sort_scored_topics_orders_by_score_then_time(self) -> None:
        profile = InterestProfile(name="all")
        a = score_topic(
            ForumTopic(
                id=1,
                title="a",
                slug="a",
                url="a",
                last_posted_at="2026-04-22T05:00:00+00:00",
                views=10,
            ),
            profile,
        )
        b = score_topic(
            ForumTopic(
                id=2,
                title="b",
                slug="b",
                url="b",
                last_posted_at="2026-04-22T06:00:00+00:00",
                views=1000,
                like_count=100,
            ),
            profile,
        )
        assert a is not None and b is not None
        ordered = sort_scored_topics([a, b])
        self.assertEqual([item.topic.id for item in ordered], [2, 1])

    def test_final_rank_includes_interest_score(self) -> None:
        profile = InterestProfile(name="ai", keywords=["openai", "codex"])
        relevant = ForumTopic(
            id=1,
            title="OpenAI Codex 新能力发布",
            slug="openai-codex",
            url="https://linux.do/t/openai-codex/1",
            last_posted_at="2026-05-06T05:00:00+00:00",
            views=100,
        )
        hot_but_irrelevant = ForumTopic(
            id=2,
            title="普通高楼闲聊",
            slug="chat",
            url="https://linux.do/t/chat/2",
            last_posted_at="2026-05-06T06:00:00+00:00",
            views=1000,
            posts_count=4,
        )

        ordered = sort_topics_by_final_rank([hot_but_irrelevant, relevant], profile)
        self.assertEqual([topic.id for topic in ordered], [1, 2])

    def test_final_rank_tie_breaks_by_created_time_not_reply_time(self) -> None:
        profile = InterestProfile(name="all")
        old_topic_with_new_reply = ForumTopic(
            id=1,
            title="old topic",
            slug="old-topic",
            url="https://linux.do/t/old-topic/1",
            created_at="2026-05-01T00:00:00+00:00",
            last_posted_at="2026-05-08T00:00:00+00:00",
            views=100,
        )
        new_topic_with_no_recent_reply = ForumTopic(
            id=2,
            title="new topic",
            slug="new-topic",
            url="https://linux.do/t/new-topic/2",
            created_at="2026-05-07T00:00:00+00:00",
            last_posted_at="2026-05-07T00:00:00+00:00",
            views=100,
        )

        ordered = sort_topics_by_final_rank(
            [old_topic_with_new_reply, new_topic_with_no_recent_reply],
            profile,
        )
        self.assertEqual([topic.id for topic in ordered], [2, 1])

    def test_parse_profiles_combines_legacy_and_multi_target_sessions(self) -> None:
        profiles = parse_profiles(
            {
                "profiles": [
                    {
                        "name": "tech",
                        "target_session": "aiocqhttp:GroupMessage:1001",
                        "target_sessions": "aiocqhttp:GroupMessage:1002\naiocqhttp:GroupMessage:1001",
                    }
                ]
            }
        )

        self.assertEqual(len(profiles), 1)
        self.assertEqual(
            profiles[0].target_sessions,
            ["aiocqhttp:GroupMessage:1002", "aiocqhttp:GroupMessage:1001"],
        )
        self.assertEqual(profiles[0].target_session, "aiocqhttp:GroupMessage:1002")

    def test_parse_profiles_reads_per_profile_reddit_settings(self) -> None:
        profiles = parse_profiles(
            {
                "profiles": [
                    {
                        "name": "ai_reddit",
                        "reddit_subreddits": "r/LocalLLaMA\nhttps://www.reddit.com/r/OpenAI/",
                        "reddit_listing": "new",
                        "reddit_time_filter": "week",
                        "reddit_limit_per_subreddit": 150,
                        "reddit_min_score": 20,
                        "reddit_min_comments": 5,
                        "reddit_include_over_18": True,
                    }
                ]
            }
        )

        self.assertEqual(len(profiles), 1)
        profile = profiles[0]
        self.assertEqual(profile.reddit_subreddits, ["LocalLLaMA", "OpenAI"])
        self.assertEqual(profile.reddit_listing, "new")
        self.assertEqual(profile.reddit_time_filter, "week")
        self.assertEqual(profile.reddit_limit_per_subreddit, 100)
        self.assertEqual(profile.reddit_min_score, 20)
        self.assertEqual(profile.reddit_min_comments, 5)
        self.assertTrue(profile.reddit_include_over_18)

    def test_parse_profiles_keeps_legacy_global_reddit_settings(self) -> None:
        profiles = parse_profiles(
            {
                "enable_reddit": True,
                "reddit_subreddits": "LocalLLaMA, ClaudeAI",
                "reddit_listing": "top",
                "profiles": [{"name": "legacy"}],
            }
        )

        self.assertEqual(profiles[0].reddit_subreddits, ["LocalLLaMA", "ClaudeAI"])
        self.assertEqual(profiles[0].reddit_listing, "top")

    def test_parse_profiles_reads_bulk_roundup_settings(self) -> None:
        profiles = parse_profiles(
            {
                "profiles": [
                    {
                        "name": "ai",
                        "bulk_enabled": True,
                        "bulk_cron": "15 */3 * * *",
                        "bulk_window_hours": 12,
                        "bulk_max_scan_topics": 200,
                        "bulk_max_items": 12,
                        "bulk_comment_read_count": 8,
                    }
                ]
            }
        )

        profile = profiles[0]
        self.assertTrue(profile.bulk_enabled)
        self.assertEqual(profile.bulk_cron, "15 */3 * * *")
        self.assertEqual(profile.bulk_window_hours, 12)
        self.assertEqual(profile.bulk_max_scan_topics, 200)
        self.assertEqual(profile.bulk_max_items, 12)
        self.assertEqual(profile.bulk_comment_read_count, 8)


class LinuxDoClientTests(unittest.TestCase):
    def test_rss_topics_keep_useful_metadata_without_read_more_noise(self) -> None:
        client = LinuxDoClient(
            base_url="https://linux.do",
            timeout_seconds=5,
            user_agent="test",
            source_mode="rss_only",
        )
        try:
            topics = client._extract_topics_from_rss(
                """<?xml version="1.0" encoding="UTF-8" ?>
                <rss version="2.0">
                  <channel>
                    <item>
                      <title>Agent 学习路线</title>
                      <category>读书成诗</category>
                      <description><![CDATA[
                        <p>一年后毕业，想手搓一个项目。</p>
                        <p><small>9 个帖子 - 5 位参与者</small></p>
                        <p><a href="https://linux.do/t/topic/2092568">阅读完整话题</a></p>
                      ]]></description>
                      <link>https://linux.do/t/topic/2092568</link>
                      <pubDate>Fri, 01 May 2026 05:20:40 +0000</pubDate>
                    </item>
                  </channel>
                </rss>"""
            )
        finally:
            asyncio.run(client.aclose())

        self.assertEqual(len(topics), 1)
        self.assertEqual(topics[0].id, 2092568)
        self.assertEqual(topics[0].posts_count, 9)
        self.assertEqual(topics[0].category_name, "读书成诗")
        self.assertIn("手搓一个项目", topics[0].first_post_text)
        self.assertNotIn("阅读完整话题", topics[0].first_post_text)

    def test_auto_rss_fallback_skips_topic_json_detail(self) -> None:
        client = LinuxDoClient(
            base_url="https://linux.do",
            timeout_seconds=5,
            user_agent="test",
            source_mode="auto",
        )
        try:
            topic = ForumTopic(
                id=2092568,
                title="Agent 学习路线",
                slug="topic",
                url="https://linux.do/t/topic/2092568",
                first_post_text="一年后毕业，想手搓一个项目。",
            )
            client.last_latest_source = "rss_fallback"
            self.assertTrue(client._should_skip_json_detail(topic))
        finally:
            asyncio.run(client.aclose())

    def test_categories_error_does_not_force_new_topics_to_rss(self) -> None:
        class FakeClient(LinuxDoClient):
            async def _get_json(self, path: str, params: dict | None = None) -> dict:
                del params
                if path == "/categories.json":
                    raise RuntimeError("Linux.do 返回 HTTP 403: categories")
                if path == "/new.json":
                    return {
                        "topic_list": {
                            "topics": [
                                {
                                    "id": 123,
                                    "title": "OpenAI Codex 新帖",
                                    "slug": "openai-codex",
                                    "created_at": "2026-05-06T01:00:00+00:00",
                                    "last_posted_at": "2026-05-06T01:00:00+00:00",
                                }
                            ]
                        }
                    }
                raise AssertionError(path)

            async def _get_text(self, path: str, params: dict | None = None) -> str:
                raise AssertionError(f"should not fallback to RSS: {path}")

        async def run_case():
            client = FakeClient(
                base_url="https://linux.do",
                timeout_seconds=5,
                user_agent="test",
                source_mode="auto",
            )
            try:
                with self.assertRaises(RuntimeError):
                    await client.fetch_categories()
                topics = await client.fetch_new_topics(pages=1, categories={})
                return topics, client.last_latest_source
            finally:
                await client.aclose()

        topics, source = asyncio.run(run_case())
        self.assertEqual(source, "new_json")
        self.assertEqual([topic.id for topic in topics], [123])

    def test_new_topics_keeps_first_json_page_when_later_page_fails(self) -> None:
        class FakeClient(LinuxDoClient):
            async def _get_json(self, path: str, params: dict | None = None) -> dict:
                if path == "/new.json" and not params:
                    return {
                        "topic_list": {
                            "topics": [
                                {
                                    "id": 123,
                                    "title": "OpenAI Codex 新帖",
                                    "slug": "openai-codex",
                                    "created_at": "2026-05-06T01:00:00+00:00",
                                    "last_posted_at": "2026-05-06T01:00:00+00:00",
                                }
                            ]
                        }
                    }
                if path == "/new.json" and params == {"page": 1}:
                    raise RuntimeError("Linux.do 返回 HTTP 403: page 1")
                raise AssertionError((path, params))

            async def _get_text(self, path: str, params: dict | None = None) -> str:
                raise AssertionError(f"should not fallback to RSS: {path}")

        async def run_case():
            client = FakeClient(
                base_url="https://linux.do",
                timeout_seconds=5,
                user_agent="test",
                source_mode="auto",
            )
            try:
                topics = await client.fetch_new_topics(pages=2, categories={})
                return topics, client.last_latest_source, client.last_latest_error
            finally:
                await client.aclose()

        topics, source, error = asyncio.run(run_case())
        self.assertEqual(source, "new_json_partial")
        self.assertIn("page 1", error)
        self.assertEqual([topic.id for topic in topics], [123])

    def test_new_topics_uses_latest_json_when_new_json_first_page_fails(self) -> None:
        class FakeClient(LinuxDoClient):
            async def _get_json(self, path: str, params: dict | None = None) -> dict:
                del params
                if path == "/new.json":
                    raise RuntimeError("Linux.do 返回 HTTP 403: new")
                if path == "/latest.json":
                    return {
                        "topic_list": {
                            "topics": [
                                {
                                    "id": 456,
                                    "title": "OpenAI API 新帖",
                                    "slug": "openai-api",
                                    "created_at": "2026-05-06T02:00:00+00:00",
                                    "last_posted_at": "2026-05-06T02:00:00+00:00",
                                }
                            ]
                        }
                    }
                raise AssertionError(path)

            async def _get_text(self, path: str, params: dict | None = None) -> str:
                raise AssertionError(f"should not fallback to RSS: {path}")

        async def run_case():
            client = FakeClient(
                base_url="https://linux.do",
                timeout_seconds=5,
                user_agent="test",
                source_mode="auto",
            )
            try:
                topics = await client.fetch_new_topics(pages=1, categories={})
                return topics, client.last_latest_source, client.last_latest_error
            finally:
                await client.aclose()

        topics, source, error = asyncio.run(run_case())
        self.assertEqual(source, "latest_json_for_new")
        self.assertIn("new.json 不可用", error)
        self.assertEqual([topic.id for topic in topics], [456])


class RedditClientTests(unittest.TestCase):
    def test_extract_topic_maps_reddit_post_to_forum_topic(self) -> None:
        client = RedditClient(timeout_seconds=5, user_agent="test")
        try:
            topic = client._extract_topic(
                {
                    "id": "abc123",
                    "title": "OpenAI releases a new coding model",
                    "subreddit": "LocalLLaMA",
                    "permalink": "/r/LocalLLaMA/comments/abc123/test/",
                    "selftext": "Early users are testing the API.",
                    "created_utc": 1770000000,
                    "score": 128,
                    "num_comments": 24,
                    "link_flair_text": "News",
                },
                include_over_18=False,
            )
        finally:
            asyncio.run(client.aclose())

        assert topic is not None
        self.assertEqual(topic.source, "reddit")
        self.assertEqual(topic.category_slug, "localllama")
        self.assertEqual(topic.like_count, 128)
        self.assertEqual(topic.reply_count, 24)
        self.assertIn("reddit", topic.tags)

    def test_source_filter_can_select_reddit_topics(self) -> None:
        profile = InterestProfile(name="ai", sources=["reddit"], keywords=["openai"])
        reddit_topic = ForumTopic(
            id=1,
            title="OpenAI API update",
            slug="x",
            url="https://reddit.com/r/OpenAI/comments/x",
            source="reddit",
        )
        linuxdo_topic = ForumTopic(
            id=2,
            title="OpenAI API update",
            slug="y",
            url="https://linux.do/t/topic/2",
            source="linuxdo",
        )

        self.assertTrue(passes_coarse_filters(reddit_topic, profile))
        self.assertFalse(passes_coarse_filters(linuxdo_topic, profile))

    def test_oauth_json_uses_oauth_domain_without_json_suffix(self) -> None:
        class FakeResponse:
            def json(self):
                return {"ok": True}

        class FakeRedditClient(RedditClient):
            def __init__(self) -> None:
                super().__init__(
                    timeout_seconds=5,
                    user_agent="test",
                    oauth_client_id="client",
                    oauth_client_secret="secret",
                )
                self.seen_path = ""
                self.seen_headers: dict[str, str] = {}

            async def _ensure_oauth_token(self) -> str:
                return "token"

            async def _request(self, path, params=None, headers=None):
                del params
                self.seen_path = path
                self.seen_headers = headers or {}
                return FakeResponse()

        async def run_case():
            client = FakeRedditClient()
            try:
                payload = await client._get_json("/r/OpenAI/hot.json", params={"limit": 1})
                return payload, client.seen_path, client.seen_headers
            finally:
                await client.aclose()

        payload, path, headers = asyncio.run(run_case())
        self.assertEqual(payload, {"ok": True})
        self.assertEqual(path, "https://oauth.reddit.com/r/OpenAI/hot")
        self.assertEqual(headers["Authorization"], "bearer token")


class TopicSummarizerTests(unittest.TestCase):
    def test_roundup_fallback_groups_similar_topics(self) -> None:
        topic_a = ForumTopic(
            id=1,
            title="OpenAI Codex 发布新能力",
            slug="a",
            url="https://linux.do/t/a/1",
        )
        topic_b = ForumTopic(
            id=2,
            title="Codex 新能力引发讨论",
            slug="b",
            url="https://linux.do/t/b/2",
        )
        topic_c = ForumTopic(
            id=3,
            title="服务器硬盘更换通知",
            slug="c",
            url="https://linux.do/t/c/3",
        )
        digests = [
            DigestTopic(
                topic=topic_a,
                heat_score=10,
                score=90,
                reasons=[],
                summary=TopicSummary(
                    summary="OpenAI Codex 增加新的代码代理能力",
                    impact="",
                    comments="评论区关注 API 使用体验",
                    relevance="",
                ),
            ),
            DigestTopic(
                topic=topic_b,
                heat_score=8,
                score=86,
                reasons=[],
                summary=TopicSummary(
                    summary="Codex 新能力在开发者中引发测试",
                    impact="",
                    comments="评论区继续讨论代码代理",
                    relevance="",
                ),
            ),
            DigestTopic(
                topic=topic_c,
                heat_score=6,
                score=70,
                reasons=[],
                summary=TopicSummary(
                    summary="社区服务器将进行硬盘维护",
                    impact="",
                    comments="评论区关注维护时间",
                    relevance="",
                ),
            ),
        ]

        items = TopicSummarizer._fallback_roundup_items(digests, max_items=10)

        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].topic_ids, [1, 2])

    def test_roundup_ai_merge_orders_items_by_interest_score(self) -> None:
        digests = [
            DigestTopic(
                topic=ForumTopic(id=1, title="low", slug="low", url=""),
                heat_score=1,
                score=40,
                reasons=[],
                summary=TopicSummary(summary="低相关", impact="", comments="", relevance=""),
            ),
            DigestTopic(
                topic=ForumTopic(id=2, title="high", slug="high", url=""),
                heat_score=1,
                score=85,
                reasons=[],
                summary=TopicSummary(summary="高相关", impact="", comments="", relevance=""),
            ),
        ]
        payload = {
            "items": [
                {"title": "低相关主题", "summary": "低相关总结", "topic_ids": [1]},
                {"title": "高相关主题", "summary": "高相关总结", "topic_ids": [2]},
            ]
        }

        items = TopicSummarizer._parse_roundup_payload(
            payload,
            digests=digests,
            max_items=10,
        )

        self.assertEqual([item.topic_ids for item in items], [[2], [1]])

    def test_summarize_tries_fallback_provider_after_primary_failure(self) -> None:
        class FakeContext:
            def __init__(self) -> None:
                self.calls: list[str] = []

            async def llm_generate(self, *, chat_provider_id: str, **_: object):
                self.calls.append(chat_provider_id)
                if chat_provider_id == "primary":
                    raise RuntimeError("provider unavailable")
                return SimpleNamespace(
                    completion_text=(
                        '{"summary":"备用模型总结","impact":"值得关注",'
                        '"comments":"评论补充","relevance":"相关"}'
                    )
                )

        async def run_case():
            context = FakeContext()
            summarizer = TopicSummarizer(context)
            summary = await summarizer.summarize(
                topic=ForumTopic(
                    id=1,
                    title="OpenAI 新模型讨论",
                    slug="topic",
                    url="https://linux.do/t/topic/1",
                    first_post_text="大家在讨论新模型。",
                ),
                profile=InterestProfile(name="ai"),
                provider_ids=["primary", "backup"],
                timeout_seconds=3,
            )
            return context.calls, summary

        calls, summary = asyncio.run(run_case())
        self.assertEqual(calls, ["primary", "backup"])
        self.assertEqual(summary.source, "ai")
        self.assertEqual(summary.summary, "备用模型总结")


class StateStoreTests(unittest.TestCase):
    def test_was_topic_sent_dedupes_by_topic_id_even_when_timestamp_changes(self) -> None:
        async def run_case() -> tuple[bool, bool]:
            with tempfile.TemporaryDirectory() as temp_dir:
                store = StateStore(
                    "test_plugin",
                    base_dir=Path(temp_dir),
                )
                await store.mark_topics_sent(
                    "ai",
                    [(2124416, "2026-05-08T05:00:00+00:00")],
                    history_size=100,
                )
                same_time = await store.was_topic_sent(
                    "ai",
                    2124416,
                    "2026-05-08T05:00:00+00:00",
                )
                changed_time = await store.was_topic_sent(
                    "ai",
                    2124416,
                    "2026-05-08T06:00:00+00:00",
                )
                return same_time, changed_time

        same_time, changed_time = asyncio.run(run_case())
        self.assertTrue(same_time)
        self.assertTrue(changed_time)


if __name__ == "__main__":
    unittest.main()
