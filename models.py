from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

_SESSION_SPLIT_RE = re.compile(r"[\n,，;；]+")
_REDDIT_LISTINGS = {"hot", "new", "top", "rising", "controversial"}
_REDDIT_TIME_FILTERS = {"hour", "day", "week", "month", "year", "all"}


def parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def parse_target_sessions(raw: object, legacy_raw: object = "") -> list[str]:
    values: list[str] = []

    def add(value: object) -> None:
        if value is None:
            return
        if isinstance(value, list):
            for item in value:
                add(item)
            return
        text = str(value).strip()
        if not text:
            return
        for item in _SESSION_SPLIT_RE.split(text):
            item = item.strip()
            if item:
                values.append(item)

    add(raw)
    add(legacy_raw)
    return list(dict.fromkeys(values))


def parse_reddit_subreddits(raw: object) -> list[str]:
    values: list[str] = []
    if raw is None:
        return values
    if isinstance(raw, list):
        for item in raw:
            values.extend(parse_reddit_subreddits(item))
        return list(dict.fromkeys(values))
    for item in _SESSION_SPLIT_RE.split(str(raw)):
        item = item.strip().strip("/")
        if not item:
            continue
        if "/r/" in item:
            item = item.rsplit("/r/", 1)[1].split("/", 1)[0]
        else:
            item = item.removeprefix("r/").removeprefix("/r/")
        item = item.strip().strip("/")
        if item:
            values.append(item)
    return list(dict.fromkeys(values))


def normalize_reddit_listing(raw: object) -> str:
    value = str(raw or "hot").strip().lower()
    return value if value in _REDDIT_LISTINGS else "hot"


def normalize_reddit_time_filter(raw: object) -> str:
    value = str(raw or "day").strip().lower()
    return value if value in _REDDIT_TIME_FILTERS else "day"


def clamp_int(raw: object, default: int, *, min_value: int, max_value: int | None = None) -> int:
    try:
        value = int(default if raw is None or raw == "" else raw)
    except (TypeError, ValueError):
        value = default
    value = max(min_value, value)
    if max_value is not None:
        value = min(max_value, value)
    return value


@dataclass
class CategoryInfo:
    id: int
    name: str
    slug: str


@dataclass
class ForumTopic:
    id: int
    title: str
    slug: str
    url: str
    source: str = "linuxdo"
    created_at: str | None = None
    last_posted_at: str | None = None
    posts_count: int = 0
    views: int = 0
    like_count: int = 0
    tags: list[str] = field(default_factory=list)
    category_id: int | None = None
    category_name: str = ""
    category_slug: str = ""
    excerpt: str = ""
    first_post_text: str = ""
    latest_post_text: str = ""
    comment_texts: list[str] = field(default_factory=list)
    comment_read_count: int = 0

    @property
    def reply_count(self) -> int:
        return max(0, self.posts_count - 1)

    @property
    def activity_time(self) -> datetime:
        return parse_dt(self.last_posted_at) or parse_dt(self.created_at) or datetime.now(
            timezone.utc
        )

    @property
    def searchable_text(self) -> str:
        return "\n".join(
            part
            for part in [
                self.title,
                self.excerpt,
                self.first_post_text,
                self.latest_post_text,
                "\n".join(self.comment_texts),
                " ".join(self.tags),
                self.category_name,
                self.category_slug,
            ]
            if part
        )


@dataclass
class InterestProfile:
    name: str
    enabled: bool = True
    cron: str = "0 */4 * * *"
    sources: list[str] = field(default_factory=list)
    reddit_subreddits: list[str] = field(default_factory=list)
    reddit_listing: str = "hot"
    reddit_time_filter: str = "day"
    reddit_limit_per_subreddit: int = 20
    reddit_min_score: int = 10
    reddit_min_comments: int = 3
    reddit_include_over_18: bool = False
    target_session: str = ""
    target_sessions: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    exclude_keywords: list[str] = field(default_factory=list)
    categories: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    min_interest_score: int = 45
    min_views: int = 0
    min_reply_count: int = 0
    max_push_items: int = 3
    prefer_daily_top: bool = True
    summary_style: str = "简洁"
    focus_prompt: str = ""
    comment_read_count: int = 3
    bulk_enabled: bool = False
    bulk_cron: str = "30 */6 * * *"
    bulk_window_hours: int = 6
    bulk_max_scan_topics: int = 100
    bulk_max_items: int = 10
    bulk_comment_read_count: int = 5


@dataclass
class ScoredTopic:
    topic: ForumTopic
    score: int
    reasons: list[str] = field(default_factory=list)
    daily_rank: int | None = None


@dataclass
class TopicSummary:
    summary: str
    impact: str
    comments: str
    relevance: str
    source: str = "fallback"


@dataclass
class DigestTopic:
    topic: ForumTopic
    heat_score: int
    score: int
    reasons: list[str]
    summary: TopicSummary


@dataclass
class RoundupItem:
    title: str
    summary: str
    score: int
    topic_ids: list[int] = field(default_factory=list)


def parse_profiles(config: dict[str, Any]) -> list[InterestProfile]:
    seen: set[str] = set()
    profiles: list[InterestProfile] = []
    raw_profiles = config.get("profiles", []) or []
    for raw in raw_profiles:
        name = str(raw.get("name", "")).strip()
        key = name.casefold()
        if not name or key in seen:
            continue
        seen.add(key)
        target_sessions = parse_target_sessions(
            raw.get("target_sessions", ""),
            raw.get("target_session", ""),
        )
        reddit_subreddits_raw = raw.get("reddit_subreddits", "")
        if not reddit_subreddits_raw and bool(config.get("enable_reddit", False)):
            reddit_subreddits_raw = config.get("reddit_subreddits", "")
        profiles.append(
            InterestProfile(
                name=name,
                enabled=bool(raw.get("enabled", True)),
                cron=str(raw.get("cron", "0 */4 * * *")).strip() or "0 */4 * * *",
                sources=[],
                reddit_subreddits=parse_reddit_subreddits(reddit_subreddits_raw),
                reddit_listing=normalize_reddit_listing(
                    raw.get("reddit_listing", config.get("reddit_listing", "hot"))
                ),
                reddit_time_filter=normalize_reddit_time_filter(
                    raw.get("reddit_time_filter", config.get("reddit_time_filter", "day"))
                ),
                reddit_limit_per_subreddit=clamp_int(
                    raw.get(
                        "reddit_limit_per_subreddit",
                        config.get("reddit_limit_per_subreddit", 20),
                    ),
                    20,
                    min_value=1,
                    max_value=100,
                ),
                reddit_min_score=clamp_int(
                    raw.get("reddit_min_score", config.get("reddit_min_score", 10)),
                    10,
                    min_value=0,
                ),
                reddit_min_comments=clamp_int(
                    raw.get("reddit_min_comments", config.get("reddit_min_comments", 3)),
                    3,
                    min_value=0,
                ),
                reddit_include_over_18=bool(
                    raw.get(
                        "reddit_include_over_18",
                        config.get("reddit_include_over_18", False),
                    )
                ),
                target_session=target_sessions[0] if target_sessions else "",
                target_sessions=target_sessions,
                keywords=[],
                exclude_keywords=[],
                categories=[],
                tags=[],
                min_interest_score=int(raw.get("min_interest_score", 45) or 45),
                min_views=max(0, int(raw.get("min_views", 0) or 0)),
                min_reply_count=max(0, int(raw.get("min_reply_count", 0) or 0)),
                max_push_items=max(1, int(raw.get("max_push_items", 3) or 3)),
                prefer_daily_top=bool(raw.get("prefer_daily_top", True)),
                summary_style=str(raw.get("summary_style", "简洁")).strip() or "简洁",
                focus_prompt=str(raw.get("focus_prompt", "")).strip(),
                comment_read_count=max(0, int(raw.get("comment_read_count", 3) or 0)),
                bulk_enabled=bool(raw.get("bulk_enabled", False)),
                bulk_cron=str(raw.get("bulk_cron", "30 */6 * * *")).strip()
                or "30 */6 * * *",
                bulk_window_hours=clamp_int(
                    raw.get("bulk_window_hours", 6),
                    6,
                    min_value=1,
                    max_value=168,
                ),
                bulk_max_scan_topics=clamp_int(
                    raw.get("bulk_max_scan_topics", 100),
                    100,
                    min_value=1,
                    max_value=500,
                ),
                bulk_max_items=clamp_int(
                    raw.get("bulk_max_items", 10),
                    10,
                    min_value=1,
                    max_value=30,
                ),
                bulk_comment_read_count=clamp_int(
                    raw.get("bulk_comment_read_count", 5),
                    5,
                    min_value=0,
                    max_value=30,
                ),
            )
        )
    return profiles
