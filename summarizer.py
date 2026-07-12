from __future__ import annotations

import asyncio
import json
import logging
import re

try:
    from astrbot.api import logger
except Exception:  # pragma: no cover - local tests may run without AstrBot
    logger = logging.getLogger(__name__)

from .models import DigestTopic, ForumTopic, InterestProfile, RoundupItem, TopicSummary
from .scoring import shorten

_JSON_BLOCK_RE = re.compile(r"\{.*\}", re.S)

_SYSTEM_PROMPT = (
    "你是一个信息筛选助手，负责把论坛帖子总结成可转发的结构化情报。"
    "输出必须是 JSON 对象，不要输出 Markdown 代码块，不要输出额外解释。"
)


class TopicSummarizer:
    def __init__(self, context) -> None:
        self.context = context

    async def summarize(
        self,
        *,
        topic: ForumTopic,
        profile: InterestProfile,
        provider_id: str | None = None,
        provider_ids: list[str] | None = None,
        timeout_seconds: int = 20,
        debug_enabled: bool = False,
    ) -> TopicSummary:
        providers = self._normalize_provider_ids(provider_ids, provider_id)
        if not providers:
            return self._fallback(topic)

        prompt = self._build_prompt(topic=topic, profile=profile)
        for index, current_provider_id in enumerate(providers, start=1):
            summary = await self._summarize_with_provider(
                topic=topic,
                prompt=prompt,
                provider_id=current_provider_id,
                timeout_seconds=timeout_seconds,
                debug_enabled=debug_enabled,
                attempt_index=index,
                attempt_count=len(providers),
            )
            if summary is not None:
                return summary
        return self._fallback(topic)

    async def merge_roundup_items(
        self,
        *,
        profile: InterestProfile,
        digests: list[DigestTopic],
        max_items: int,
        provider_ids: list[str] | None = None,
        timeout_seconds: int = 20,
        debug_enabled: bool = False,
    ) -> list[RoundupItem]:
        if not digests:
            return []
        providers = self._normalize_provider_ids(provider_ids, None)
        if not providers:
            return self._fallback_roundup_items(digests, max_items=max_items)

        prompt = self._build_roundup_prompt(
            profile=profile,
            digests=digests,
            max_items=max_items,
        )
        for index, current_provider_id in enumerate(providers, start=1):
            items = await self._merge_roundup_with_provider(
                prompt=prompt,
                digests=digests,
                provider_id=current_provider_id,
                timeout_seconds=timeout_seconds,
                debug_enabled=debug_enabled,
                attempt_index=index,
                attempt_count=len(providers),
                max_items=max_items,
            )
            if items:
                return items
        return self._fallback_roundup_items(digests, max_items=max_items)

    async def _summarize_with_provider(
        self,
        *,
        topic: ForumTopic,
        prompt: str,
        provider_id: str,
        timeout_seconds: int,
        debug_enabled: bool,
        attempt_index: int,
        attempt_count: int,
    ) -> TopicSummary | None:
        try:
            if debug_enabled:
                logger.info(
                    "linuxdo summarize start topic_id=%s provider_id=%s attempt=%s/%s timeout=%ss",
                    topic.id,
                    provider_id,
                    attempt_index,
                    attempt_count,
                    timeout_seconds,
                )
            llm_resp = await asyncio.wait_for(
                self.context.llm_generate(
                    chat_provider_id=provider_id,
                    prompt=prompt,
                    system_prompt=_SYSTEM_PROMPT,
                    temperature=0.2,
                ),
                timeout=max(3, timeout_seconds),
            )
            payload = self._parse_json_payload(llm_resp.completion_text)
            summary = shorten(
                str(payload.get("summary") or payload.get("situation") or "").strip(),
                180,
            )
            impact = shorten(str(payload.get("impact", "")).strip(), 160)
            comments = shorten(
                str(payload.get("comments") or payload.get("commentary") or "").strip(),
                180,
            )
            relevance = shorten(str(payload.get("relevance", "")).strip(), 90)
            if summary and impact and comments:
                if debug_enabled:
                    logger.info(
                        "linuxdo summarize done topic_id=%s provider_id=%s source=ai",
                        topic.id,
                        provider_id,
                    )
                return TopicSummary(
                    summary=summary,
                    impact=impact,
                    comments=comments,
                    relevance=relevance,
                    source="ai",
                )
            logger.warning(
                "linuxdo digest summarize invalid payload: topic_id=%s provider_id=%s",
                topic.id,
                provider_id,
            )
        except asyncio.TimeoutError:
            logger.warning(
                "linuxdo digest summarize timeout: topic_id=%s provider_id=%s timeout=%ss",
                topic.id,
                provider_id,
                timeout_seconds,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "linuxdo digest summarize failed: topic_id=%s provider_id=%s error=%s",
                topic.id,
                provider_id,
                exc,
            )
        return None

    async def _merge_roundup_with_provider(
        self,
        *,
        prompt: str,
        digests: list[DigestTopic],
        provider_id: str,
        timeout_seconds: int,
        debug_enabled: bool,
        attempt_index: int,
        attempt_count: int,
        max_items: int,
    ) -> list[RoundupItem]:
        try:
            if debug_enabled:
                logger.info(
                    "linuxdo roundup merge start provider_id=%s attempt=%s/%s timeout=%ss topics=%s",
                    provider_id,
                    attempt_index,
                    attempt_count,
                    timeout_seconds,
                    len(digests),
                )
            llm_resp = await asyncio.wait_for(
                self.context.llm_generate(
                    chat_provider_id=provider_id,
                    prompt=prompt,
                    system_prompt=_SYSTEM_PROMPT,
                    temperature=0.2,
                ),
                timeout=max(3, timeout_seconds),
            )
            payload = self._parse_json_payload(llm_resp.completion_text)
            items = self._parse_roundup_payload(
                payload,
                digests=digests,
                max_items=max_items,
            )
            if items:
                return items
            logger.warning(
                "linuxdo roundup merge invalid payload: provider_id=%s",
                provider_id,
            )
        except asyncio.TimeoutError:
            logger.warning(
                "linuxdo roundup merge timeout: provider_id=%s timeout=%ss",
                provider_id,
                timeout_seconds,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "linuxdo roundup merge failed: provider_id=%s error=%s",
                provider_id,
                exc,
            )
        return []

    @staticmethod
    def _normalize_provider_ids(
        provider_ids: list[str] | None,
        provider_id: str | None,
    ) -> list[str]:
        values: list[str] = []
        for value in provider_ids or []:
            value = str(value).strip()
            if value:
                values.append(value)
        if provider_id:
            values.append(str(provider_id).strip())
        return list(dict.fromkeys(value for value in values if value))

    @staticmethod
    def _build_prompt(*, topic: ForumTopic, profile: InterestProfile) -> str:
        comment_block = TopicSummarizer._build_comment_block(topic)
        return (
            f"兴趣画像: {profile.name}\n"
            f"标题: {topic.title}\n"
            f"分类: {topic.category_name or topic.category_slug or '未知'}\n"
            f"热度: likes={topic.like_count}, replies={topic.posts_count}, views={topic.views}\n"
            f"首帖正文: {topic.first_post_text or topic.excerpt or '无'}\n"
            f"{comment_block}\n\n"
            "请返回 JSON，格式如下："
            '{"summary":"现状总结","impact":"这事对关注者的影响或为什么值得关注","comments":"评论区前几条的补充观点或分歧","relevance":"一句话兴趣判断，可简短"}'
        )

    @staticmethod
    def _build_roundup_prompt(
        *,
        profile: InterestProfile,
        digests: list[DigestTopic],
        max_items: int,
    ) -> str:
        lines = [
            f"兴趣画像: {profile.name}",
            f"关键词: {', '.join(profile.keywords) or '未配置'}",
            f"最多输出 {max_items} 条。",
            "下面是按发帖时间窗口抓到并逐帖总结后的候选信息。请合并主题高度相似或实质重复的帖子，按兴趣程度从高到低输出简短中文情报列表。",
            "不要输出链接；不要保留“现状/评论补充”等小标题；每条 summary 用一句短话概括事实、变化和评论区有效补充。",
            '只返回 JSON 对象，格式为 {"items":[{"title":"主题名","summary":"一句简短概况","topic_ids":[123,456]}]}。',
            "",
        ]
        for item in digests:
            lines.extend(
                [
                    f"ID: {item.topic.id}",
                    f"兴趣分: {item.score}",
                    f"标题: {item.topic.title}",
                    f"分类: {item.topic.category_name or item.topic.category_slug or '未知'}",
                    f"摘要: {item.summary.summary}",
                    f"评论补充: {item.summary.comments}",
                    "",
                ]
            )
        return "\n".join(lines)

    @staticmethod
    def _build_comment_block(topic: ForumTopic) -> str:
        if topic.comment_texts:
            lines = [f"已阅读前 {topic.comment_read_count} 条评论:"]
            for index, text in enumerate(topic.comment_texts, start=1):
                lines.append(f"{index}. {shorten(text, 160)}")
            return "\n".join(lines)
        if topic.latest_post_text:
            return f"评论补充: {shorten(topic.latest_post_text, 160)}"
        return "评论补充: 无"

    @staticmethod
    def _parse_json_payload(text: str) -> dict:
        text = (text or "").strip()
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            match = _JSON_BLOCK_RE.search(text)
            if not match:
                raise
            return json.loads(match.group(0))

    @classmethod
    def _parse_roundup_payload(
        cls,
        payload: dict,
        *,
        digests: list[DigestTopic],
        max_items: int,
    ) -> list[RoundupItem]:
        raw_items = payload.get("items", [])
        if not isinstance(raw_items, list):
            return []
        score_by_id = {item.topic.id: item.score for item in digests}
        parsed: list[RoundupItem] = []
        for raw in raw_items:
            if not isinstance(raw, dict):
                continue
            title = shorten(str(raw.get("title", "")).strip(), 64)
            summary = shorten(str(raw.get("summary", "")).strip(), 180)
            if not title or not summary:
                continue
            topic_ids: list[int] = []
            for value in raw.get("topic_ids", []) or []:
                try:
                    topic_id = int(value)
                except (TypeError, ValueError):
                    continue
                if topic_id in score_by_id:
                    topic_ids.append(topic_id)
            scores = [score_by_id[topic_id] for topic_id in topic_ids]
            score = max(scores) if scores else cls._score_from_level(raw.get("level"))
            parsed.append(
                RoundupItem(
                    title=title,
                    summary=summary,
                    score=score,
                    topic_ids=list(dict.fromkeys(topic_ids)),
                )
            )
        return sorted(parsed, key=lambda item: item.score, reverse=True)[:max_items]

    @staticmethod
    def _fallback(topic: ForumTopic) -> TopicSummary:
        body = topic.first_post_text or topic.excerpt or topic.latest_post_text or topic.title
        summary = shorten(body, 180)
        if topic.comment_texts:
            comments = shorten("；".join(topic.comment_texts[:3]), 180)
        elif topic.latest_post_text:
            comments = shorten(topic.latest_post_text, 180)
        else:
            comments = "评论区暂未提供更多有效补充。"
        impact = "该帖在当前结算窗口内热度较高，值得继续关注后续变化。"
        relevance = "当前窗口热度较高。"
        return TopicSummary(
            summary=summary,
            impact=impact,
            comments=comments,
            relevance=relevance,
            source="fallback",
        )

    @classmethod
    def _fallback_roundup_items(
        cls,
        digests: list[DigestTopic],
        *,
        max_items: int,
    ) -> list[RoundupItem]:
        groups: list[list[DigestTopic]] = []
        group_tokens: list[set[str]] = []
        for item in sorted(digests, key=lambda value: value.score, reverse=True):
            tokens = cls._roundup_tokens(item)
            merged = False
            for index, existing_tokens in enumerate(group_tokens):
                if cls._token_similarity(tokens, existing_tokens) >= 0.16:
                    groups[index].append(item)
                    group_tokens[index] = existing_tokens | tokens
                    merged = True
                    break
            if not merged:
                groups.append([item])
                group_tokens.append(tokens)

        output: list[RoundupItem] = []
        for group in groups[:max_items]:
            group = sorted(group, key=lambda value: value.score, reverse=True)
            top = group[0]
            summary = top.summary.summary
            if top.summary.comments and "暂未提供" not in top.summary.comments:
                summary = f"{summary}；评论区补充：{top.summary.comments}"
            if len(group) > 1:
                summary = f"{summary}（合并 {len(group)} 个相近讨论）"
            output.append(
                RoundupItem(
                    title=shorten(top.topic.title, 64),
                    summary=shorten(summary, 180),
                    score=max(item.score for item in group),
                    topic_ids=[item.topic.id for item in group],
                )
            )
        return output

    @staticmethod
    def _score_from_level(raw: object) -> int:
        value = str(raw or "").strip()
        if "高" in value:
            return 80
        if "中" in value:
            return 65
        if "低" in value:
            return 45
        return 60

    @staticmethod
    def _roundup_tokens(item: DigestTopic) -> set[str]:
        text = (
            f"{item.topic.title} {item.summary.summary} "
            f"{item.topic.category_name} {' '.join(item.topic.tags)}"
        ).casefold()
        words = set(re.findall(r"[a-z0-9][a-z0-9.+_-]{1,}|[\u4e00-\u9fff]{2,}", text))
        compact = re.sub(r"\s+", "", text)
        chars = [char for char in compact if "\u4e00" <= char <= "\u9fff"]
        if len(chars) >= 2:
            words.update("".join(chars[index : index + 2]) for index in range(len(chars) - 1))
        return words

    @staticmethod
    def _token_similarity(left: set[str], right: set[str]) -> float:
        if not left or not right:
            return 0.0
        return len(left & right) / min(len(left), len(right))
