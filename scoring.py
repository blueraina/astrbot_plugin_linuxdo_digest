from __future__ import annotations

import html
import math
import re
from datetime import datetime, timezone

from .models import ForumTopic, InterestProfile, ScoredTopic, parse_dt

_TERM_SPLIT_RE = re.compile(r"[\n,，;；|]+")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s+")
_CATEGORY_GROUPS = [
    ("develop", "开发调优"),
    ("domestic", "国产替代"),
    ("resource", "资源荟萃"),
    ("wiki", "文档共建"),
    ("job", "非我莫属"),
    ("reading", "读书成诗"),
    ("news", "前沿快讯"),
    ("feeds", "网络记忆"),
    ("welfare", "福利羊毛"),
    ("gossip", "搞七捻三"),
    ("square", "虫洞广场"),
    ("feedback", "运营反馈"),
]
_CATEGORY_ALIASES: dict[str, set[str]] = {}
for group in _CATEGORY_GROUPS:
    normalized_group = {value.casefold() for value in group if value}
    for value in normalized_group:
        _CATEGORY_ALIASES[value] = normalized_group


def split_terms(raw: str) -> list[str]:
    if not raw:
        return []
    values = []
    for item in _TERM_SPLIT_RE.split(raw):
        item = item.strip()
        if item:
            values.append(item.casefold())
    return list(dict.fromkeys(values))


def collect_terms(raw: object) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, list):
        values: list[str] = []
        for item in raw:
            values.extend(split_terms(str(item)))
        return list(dict.fromkeys(values))
    return split_terms(str(raw))


def merge_terms(*raw_values: object) -> list[str]:
    values: list[str] = []
    for raw in raw_values:
        values.extend(collect_terms(raw))
    return list(dict.fromkeys(values))


def html_to_text(value: str) -> str:
    if not value:
        return ""
    text = html.unescape(_HTML_TAG_RE.sub(" ", value))
    return _WHITESPACE_RE.sub(" ", text).strip()


def shorten(value: str, limit: int = 180) -> str:
    value = _WHITESPACE_RE.sub(" ", value or "").strip()
    if len(value) <= limit:
        return value
    return value[: limit - 1].rstrip() + "…"


def normalize_text(value: str) -> str:
    return _WHITESPACE_RE.sub(" ", (value or "")).strip().casefold()


def apply_profile_terms(profile: InterestProfile, raw_profile: dict) -> InterestProfile:
    profile.sources = merge_terms(
        raw_profile.get("source_presets", []),
        raw_profile.get("sources", ""),
    )
    profile.keywords = merge_terms(
        raw_profile.get("keyword_presets", []),
        raw_profile.get("keywords", ""),
    )
    profile.exclude_keywords = merge_terms(
        raw_profile.get("exclude_keyword_presets", []),
        raw_profile.get("exclude_keywords", ""),
    )
    profile.categories = merge_terms(
        raw_profile.get("category_presets", []),
        raw_profile.get("categories", ""),
    )
    profile.tags = merge_terms(
        raw_profile.get("tag_presets", []),
        raw_profile.get("tags", ""),
    )
    return profile


def _hours_since(timestamp: str | None) -> float:
    dt = parse_dt(timestamp) or datetime.now(timezone.utc)
    return max(0.0, (datetime.now(timezone.utc) - dt).total_seconds() / 3600)


def topic_matches_categories(topic: ForumTopic, profile: InterestProfile) -> bool:
    if not profile.categories:
        return True
    topic_values = {
        normalize_text(topic.category_name),
        normalize_text(topic.category_slug),
    }
    topic_values.discard("")
    for term in profile.categories:
        aliases = _CATEGORY_ALIASES.get(term, {term})
        if topic_values & aliases:
            return True
        for alias in aliases:
            if any(alias in value or value in alias for value in topic_values):
                return True
    return False


def passes_coarse_filters(topic: ForumTopic, profile: InterestProfile) -> bool:
    if profile.sources and normalize_text(topic.source) not in profile.sources:
        return False
    if not topic_matches_categories(topic, profile):
        return False
    title = normalize_text(topic.title)
    body = normalize_text(topic.searchable_text)

    threshold_checks: list[bool] = []
    if profile.min_views > 0:
        threshold_checks.append(topic.views >= profile.min_views)
    if profile.min_reply_count > 0:
        threshold_checks.append(topic.reply_count >= profile.min_reply_count)
    if threshold_checks and not any(threshold_checks):
        return False

    excluded = [
        term
        for term in profile.exclude_keywords
        if term and (term in title or term in body)
    ]
    if excluded:
        return False
    return True


def heat_score(topic: ForumTopic) -> int:
    view_score = int(math.log10(max(topic.views, 1)) * 20)
    reply_score = topic.reply_count * 12
    like_score = min(40, topic.like_count)
    return max(0, view_score + reply_score + like_score)


def final_rank_score(topic: ForumTopic, profile: InterestProfile) -> int:
    interest = score_topic(topic, profile)
    interest_score = interest.score if interest else 60
    return heat_score(topic) + interest_score * 2


def _topic_created_time(topic: ForumTopic) -> datetime:
    return parse_dt(topic.created_at) or topic.activity_time


def score_topic(
    topic: ForumTopic,
    profile: InterestProfile,
    *,
    daily_rank: int | None = None,
) -> ScoredTopic | None:
    del daily_rank
    title = normalize_text(topic.title)
    body = normalize_text(topic.searchable_text)
    title_hits = [term for term in profile.keywords if term and term in title]
    body_hits = [
        term
        for term in profile.keywords
        if term and term not in title_hits and term in body
    ]

    if not profile.keywords:
        return ScoredTopic(
            topic=topic,
            score=60,
            reasons=["未配置关键词，按热度推送"],
        )

    score = 20
    reasons: list[str] = []

    if title_hits:
        score += min(50, 25 * len(title_hits))
        reasons.append("标题命中: " + ", ".join(title_hits[:3]))
    if body_hits:
        score += min(35, 12 * len(body_hits))
        reasons.append("正文命中: " + ", ".join(body_hits[:3]))

    if not reasons:
        reasons.append("未命中关键词")

    score = max(0, min(100, score))
    return ScoredTopic(topic=topic, score=score, reasons=reasons, daily_rank=None)


def sort_scored_topics(scored_topics: list[ScoredTopic]) -> list[ScoredTopic]:
    return sorted(
        scored_topics,
        key=lambda item: (item.score, item.topic.activity_time.timestamp()),
        reverse=True,
    )


def sort_topics_by_heat(topics: list[ForumTopic]) -> list[ForumTopic]:
    return sorted(
        topics,
        key=lambda topic: (heat_score(topic), topic.activity_time.timestamp()),
        reverse=True,
    )


def sort_topics_by_final_rank(
    topics: list[ForumTopic],
    profile: InterestProfile,
) -> list[ForumTopic]:
    return sorted(
        topics,
        key=lambda topic: (
            final_rank_score(topic, profile),
            heat_score(topic),
            _topic_created_time(topic).timestamp(),
        ),
        reverse=True,
    )
