from __future__ import annotations

import asyncio
import re
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from urllib.parse import quote

import httpx

try:
    from curl_cffi import requests as curl_requests
except Exception:  # pragma: no cover - optional dependency
    curl_requests = None

from .models import CategoryInfo, ForumTopic
from .scoring import html_to_text, shorten

_TOPIC_LINK_RE = re.compile(r"/t/([^/]+)/(\d+)")
_RSS_POST_COUNT_RE = re.compile(r"(\d+)\s*(?:个)?\s*(?:帖子|posts?)", re.I)
_RSS_META_RE = re.compile(
    r"\s*\d+\s*(?:个)?\s*(?:帖子|posts?)\s*[-－—]\s*\d+\s*(?:位)?\s*(?:参与者|users?|participants?)\s*",
    re.I,
)
_RSS_READ_MORE_RE = re.compile(r"\s*(?:阅读完整话题|read full topic)\s*", re.I)


class LinuxDoClient:
    def __init__(
        self,
        *,
        base_url: str,
        timeout_seconds: int,
        user_agent: str,
        retries: int = 2,
        proxy_url: str = "",
        cookie: str = "",
        source_mode: str = "auto",
        request_backend: str = "auto",
        curl_impersonate: str = "chrome",
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._timeout_seconds = timeout_seconds
        self._retries = max(0, retries)
        self._proxy_url = proxy_url.strip()
        self._cookie = cookie.strip()
        self._source_mode = (source_mode or "auto").strip().lower()
        self._request_backend = self._normalize_request_backend(request_backend)
        self._curl_impersonate = (curl_impersonate or "chrome").strip() or "chrome"
        self.last_categories_source = "unknown"
        self.last_categories_error = ""
        self.last_latest_source = "unknown"
        self.last_latest_error = ""
        self.last_request_backend = "unknown"
        self._json_blocked_error = ""
        self._headers = {
            "User-Agent": user_agent,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
        if self._cookie:
            self._headers["Cookie"] = self._cookie
        self._curl_session = None
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=httpx.Timeout(timeout_seconds, connect=timeout_seconds),
            follow_redirects=True,
            proxy=self._proxy_url or None,
            trust_env=True,
            headers=self._headers,
        )

    async def aclose(self) -> None:
        await self._client.aclose()
        if self._curl_session is not None:
            await self._curl_session.close()
            self._curl_session = None

    async def fetch_categories(self) -> dict[int, CategoryInfo]:
        if self._source_mode == "rss_only":
            self.last_categories_source = "rss_only_skipped"
            self.last_categories_error = ""
            return {}
        try:
            payload = await self._get_json("/categories.json")
        except RuntimeError as exc:
            self.last_categories_source = "error"
            self.last_categories_error = str(exc)
            raise
        self.last_categories_source = "json"
        self.last_categories_error = ""
        categories: dict[int, CategoryInfo] = {}
        for item in payload.get("category_list", {}).get("categories", []):
            category_id = int(item.get("id"))
            categories[category_id] = CategoryInfo(
                id=category_id,
                name=str(item.get("name", "")).strip(),
                slug=str(item.get("slug", "")).strip(),
            )
        return categories

    async def fetch_latest_topics(
        self, *, pages: int, categories: dict[int, CategoryInfo]
    ) -> list[ForumTopic]:
        topics: list[ForumTopic] = []
        if self._source_mode == "rss_only":
            self.last_latest_source = "rss_only"
            self.last_latest_error = ""
            rss_text = await self._get_text("/latest.rss")
            return self._extract_topics_from_rss(rss_text)
        if self._source_mode == "auto" and self._json_blocked_error:
            self.last_latest_source = "rss_fallback"
            self.last_latest_error = (
                "JSON 接口暂不可用，跳过 latest.json 并回退 RSS。"
                f"原始错误: {self._json_blocked_error}"
            )
            rss_text = await self._get_text("/latest.rss")
            return self._extract_topics_from_rss(rss_text)
        try:
            first = await self._get_json("/latest.json")
            topics.extend(self._extract_topics(first, categories))
            for page in range(1, max(1, pages)):
                payload = await self._get_json("/latest.json", params={"page": page})
                topics.extend(self._extract_topics(payload, categories))
            self.last_latest_source = "json"
            self.last_latest_error = ""
            return self._dedupe_topics(topics)
        except RuntimeError as exc:
            if self._source_mode == "json_only":
                self.last_latest_source = "error"
                self.last_latest_error = str(exc)
                raise
            self.last_latest_source = "rss_fallback"
            self.last_latest_error = str(exc)
            self._json_blocked_error = str(exc)
            rss_text = await self._get_text("/latest.rss")
            return self._extract_topics_from_rss(rss_text)

    async def fetch_new_topics(
        self, *, pages: int, categories: dict[int, CategoryInfo]
    ) -> list[ForumTopic]:
        if self._source_mode == "rss_only":
            self.last_latest_source = "rss_only"
            self.last_latest_error = ""
            rss_text = await self._get_text("/latest.rss")
            return self._extract_topics_from_rss(rss_text)
        if self._source_mode == "auto" and self._json_blocked_error:
            self.last_latest_source = "rss_fallback"
            self.last_latest_error = (
                "JSON 接口暂不可用，跳过 new.json 并回退 RSS。"
                f"原始错误: {self._json_blocked_error}"
            )
            rss_text = await self._get_text("/latest.rss")
            return self._extract_topics_from_rss(rss_text)
        try:
            return await self._fetch_topic_list_json(
                path="/new.json",
                pages=pages,
                categories=categories,
                source="new_json",
                partial_source="new_json_partial",
            )
        except RuntimeError as new_exc:
            try:
                topics = await self._fetch_topic_list_json(
                    path="/latest.json",
                    pages=pages,
                    categories=categories,
                    source="latest_json_for_new",
                    partial_source="latest_json_for_new_partial",
                )
                if not self.last_latest_error:
                    self.last_latest_error = (
                        "new.json 不可用，已改用 latest.json 作为总览 JSON 回退。"
                        f"new.json 错误: {new_exc}"
                    )
                return topics
            except RuntimeError as latest_exc:
                fallback_error = (
                    f"new.json 失败: {new_exc}; latest.json 也失败: {latest_exc}"
                )
            if self._source_mode == "json_only":
                self.last_latest_source = "error"
                self.last_latest_error = fallback_error
                raise RuntimeError(fallback_error) from new_exc
            self.last_latest_source = "rss_fallback"
            self.last_latest_error = fallback_error
            self._json_blocked_error = fallback_error
            rss_text = await self._get_text("/latest.rss")
            return self._extract_topics_from_rss(rss_text)

    async def _fetch_topic_list_json(
        self,
        *,
        path: str,
        pages: int,
        categories: dict[int, CategoryInfo],
        source: str,
        partial_source: str,
    ) -> list[ForumTopic]:
        topics: list[ForumTopic] = []
        first = await self._get_json(path)
        topics.extend(self._extract_topics(first, categories))
        for page in range(1, max(1, pages)):
            try:
                payload = await self._get_json(path, params={"page": page})
            except RuntimeError as exc:
                self.last_latest_source = partial_source
                self.last_latest_error = str(exc)
                return self._dedupe_topics(topics)
            topics.extend(self._extract_topics(payload, categories))
        self.last_latest_source = source
        self.last_latest_error = ""
        return self._dedupe_topics(topics)

    async def _fetch_latest_topics_json(
        self, *, pages: int, categories: dict[int, CategoryInfo]
    ) -> list[ForumTopic]:
        try:
            return await self._fetch_topic_list_json(
                path="/latest.json",
                pages=pages,
                categories=categories,
                source="json",
                partial_source="json_partial",
            )
        except RuntimeError as exc:
            if self._source_mode == "json_only":
                self.last_latest_source = "error"
                self.last_latest_error = str(exc)
                raise
            self.last_latest_source = "rss_fallback"
            self.last_latest_error = str(exc)
            self._json_blocked_error = str(exc)
            rss_text = await self._get_text("/latest.rss")
            return self._extract_topics_from_rss(rss_text)

    async def fetch_daily_top(
        self, *, limit: int, categories: dict[int, CategoryInfo]
    ) -> list[ForumTopic]:
        if self._source_mode == "rss_only" or (
            self._source_mode == "auto" and self._json_blocked_error
        ):
            return []
        try:
            payload = await self._get_json("/top.json", params={"period": "daily"})
            topics = self._extract_topics(payload, categories)
            return topics[: max(0, limit)]
        except RuntimeError as exc:
            if self._source_mode == "json_only":
                raise
            return []

    async def fetch_topic_detail(self, topic: ForumTopic, *, comment_limit: int = 0) -> ForumTopic:
        if self._should_skip_json_detail(topic):
            return topic
        slug = quote(topic.slug or "topic", safe="")
        try:
            payload = await self._get_json(f"/t/{slug}/{topic.id}.json")
        except RuntimeError as exc:
            if self._source_mode != "json_only":
                self._json_blocked_error = str(exc)
                return topic
            raise
        posts = payload.get("post_stream", {}).get("posts", []) or []
        if posts:
            first_text = html_to_text(str(posts[0].get("cooked", "")))
            topic.first_post_text = first_text
            if not topic.excerpt:
                topic.excerpt = shorten(first_text, 220)
        topic.comment_texts = []
        topic.comment_read_count = 0
        if comment_limit > 0 and len(posts) > 1:
            for post in posts[1 : 1 + max(0, comment_limit)]:
                text = html_to_text(str(post.get("cooked", "")))
                if text:
                    topic.comment_texts.append(text)
            topic.comment_read_count = len(topic.comment_texts)
        if len(posts) > 1:
            latest_text = html_to_text(str(posts[-1].get("cooked", "")))
            if latest_text != topic.first_post_text:
                topic.latest_post_text = latest_text
        return topic

    async def _get_json(self, path: str, params: dict | None = None) -> dict:
        response = await self._request(path, params=params)
        return response.json()

    async def _get_text(self, path: str, params: dict | None = None) -> str:
        response = await self._request(path, params=params)
        return response.text

    async def _request(self, path: str, params: dict | None = None):
        last_exc: Exception | None = None
        for attempt in range(self._retries + 1):
            try:
                headers = self._headers_for_path(path)
                if self._should_use_curl_backend(path):
                    self.last_request_backend = "curl_cffi"
                    return await self._request_with_curl(path, params=params, headers=headers)

                self.last_request_backend = "httpx"
                response = await self._client.get(path, params=params, headers=headers)
                response.raise_for_status()
                return response
            except httpx.HTTPStatusError as exc:
                raise RuntimeError(self._format_http_status_error(exc)) from exc
            except RuntimeError:
                raise
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if attempt >= self._retries:
                    break
                await asyncio.sleep(min(2.0, 0.6 * (attempt + 1)))

        if last_exc is None:
            raise RuntimeError(f"Linux.do 请求失败: {self.base_url}{path}")
        raise RuntimeError(self._format_request_error(path, last_exc)) from last_exc

    async def _request_with_curl(
        self,
        path: str,
        *,
        params: dict | None = None,
        headers: dict[str, str] | None = None,
    ):
        if curl_requests is None:
            raise RuntimeError("curl_cffi 请求后端不可用，请先在 AstrBot 运行环境安装 curl_cffi。")
        if self._curl_session is None:
            self._curl_session = curl_requests.AsyncSession()

        target = self._absolute_url(path)
        response = await self._curl_session.get(
            target,
            params=params,
            headers=headers,
            timeout=self._timeout_seconds,
            allow_redirects=True,
            proxy=self._proxy_url or None,
            impersonate=self._curl_impersonate,
        )
        if response.status_code >= 400:
            url = str(getattr(response, "url", target) or target)
            raise RuntimeError(
                self._format_http_status(
                    status_code=response.status_code,
                    url=url,
                    backend="curl_cffi",
                )
            )
        return response

    def _headers_for_path(self, path: str) -> dict[str, str]:
        headers = dict(self._headers)
        if path.endswith(".rss"):
            headers["Accept"] = "application/rss+xml, application/xml, text/xml, */*"
        return headers

    def _should_use_curl_backend(self, path: str) -> bool:
        if self._request_backend == "curl_cffi":
            return True
        if self._request_backend == "auto":
            return curl_requests is not None and not path.endswith(".rss")
        return False

    def _absolute_url(self, path: str) -> str:
        if path.startswith(("http://", "https://")):
            return path
        return f"{self.base_url}{path}"

    def _extract_topics(
        self, payload: dict, categories: dict[int, CategoryInfo]
    ) -> list[ForumTopic]:
        topics: list[ForumTopic] = []
        for item in payload.get("topic_list", {}).get("topics", []) or []:
            category_id = item.get("category_id")
            category = categories.get(int(category_id)) if category_id is not None else None
            topic_id = int(item["id"])
            slug = str(item.get("slug") or "topic")
            topics.append(
                ForumTopic(
                    id=topic_id,
                    title=str(item.get("title", "")).strip(),
                    slug=slug,
                    url=f"{self.base_url}/t/{quote(slug, safe='')}/{topic_id}",
                    created_at=item.get("created_at"),
                    last_posted_at=item.get("last_posted_at"),
                    posts_count=int(item.get("posts_count") or 0),
                    views=int(item.get("views") or 0),
                    like_count=int(item.get("like_count") or 0),
                    tags=self._extract_tags(item.get("tags") or []),
                    category_id=int(category_id) if category_id is not None else None,
                    category_name=category.name if category else "",
                    category_slug=category.slug if category else "",
                    excerpt=shorten(str(item.get("excerpt") or ""), 220),
                )
            )
        return topics

    def _extract_topics_from_rss(self, rss_text: str) -> list[ForumTopic]:
        root = ET.fromstring(rss_text)
        channel = root.find("channel")
        if channel is None:
            return []

        topics: list[ForumTopic] = []
        for item in channel.findall("item"):
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            category_name = (item.findtext("category") or "").strip()
            description = html_to_text(item.findtext("description") or "")
            posts_count = self._extract_rss_posts_count(description)
            description = self._clean_rss_description(description)
            pub_date = self._parse_rss_pub_date(item.findtext("pubDate"))

            topic_id = 0
            slug = "topic"
            match = _TOPIC_LINK_RE.search(link)
            if match:
                slug = match.group(1) or "topic"
                topic_id = int(match.group(2))
            if topic_id <= 0:
                continue

            topics.append(
                ForumTopic(
                    id=topic_id,
                    title=title,
                    slug=slug,
                    url=link,
                    created_at=pub_date,
                    last_posted_at=pub_date,
                    posts_count=posts_count,
                    category_name=category_name,
                    category_slug=category_name.casefold(),
                    excerpt=shorten(description, 220),
                    first_post_text=description,
                )
            )
        return self._dedupe_topics(topics)

    def _should_skip_json_detail(self, topic: ForumTopic) -> bool:
        if self._source_mode == "rss_only":
            return True
        if self._source_mode == "json_only":
            return False
        if self._json_blocked_error:
            return True
        return self.last_latest_source in {"rss_only", "rss_fallback"} and bool(
            topic.first_post_text or topic.excerpt
        )

    @staticmethod
    def _extract_rss_posts_count(description: str) -> int:
        match = _RSS_POST_COUNT_RE.search(description or "")
        if not match:
            return 0
        try:
            return max(0, int(match.group(1)))
        except ValueError:
            return 0

    @staticmethod
    def _clean_rss_description(description: str) -> str:
        description = _RSS_META_RE.sub(" ", description or "")
        description = _RSS_READ_MORE_RE.sub(" ", description)
        return re.sub(r"\s+", " ", description).strip()

    @staticmethod
    def _extract_tags(raw_tags: list) -> list[str]:
        tags: list[str] = []
        for tag in raw_tags:
            if isinstance(tag, dict):
                name = str(tag.get("name") or tag.get("slug") or "").strip()
            else:
                name = str(tag).strip()
            if name:
                tags.append(name)
        return tags

    @staticmethod
    def _dedupe_topics(topics: list[ForumTopic]) -> list[ForumTopic]:
        unique: dict[int, ForumTopic] = {}
        for topic in topics:
            current = unique.get(topic.id)
            if not current or (topic.last_posted_at or "") > (current.last_posted_at or ""):
                unique[topic.id] = topic
        return list(unique.values())

    def _format_request_error(self, path: str, exc: Exception) -> str:
        target = f"{self.base_url}{path}"
        exc_name = exc.__class__.__name__
        if isinstance(exc, httpx.ConnectTimeout) or "ConnectTimeout" in exc_name:
            hint = (
                "连接 Linux.do 超时。通常是 AstrBot 所在机器无法直连该站点，"
                "或网络/代理不稳定。"
            )
        elif isinstance(exc, httpx.ReadTimeout) or "Timeout" in exc_name:
            hint = "Linux.do 响应超时，可能是链路较慢或站点暂时不稳定。"
        else:
            hint = f"访问 Linux.do 失败: {exc_name}"

        if self._proxy_url:
            proxy_hint = f"当前插件代理为 {self._proxy_url}。"
        else:
            proxy_hint = "如需代理，可在插件配置中填写 proxy_url，或设置 HTTPS_PROXY 环境变量。"

        return f"{hint} 目标地址: {target}。{proxy_hint}"

    @staticmethod
    def _format_http_status_error(exc: httpx.HTTPStatusError) -> str:
        response = exc.response
        request = exc.request
        return LinuxDoClient._format_http_status(
            status_code=response.status_code,
            url=str(request.url),
            backend="httpx",
        )

    @staticmethod
    def _format_http_status(*, status_code: int, url: str, backend: str) -> str:
        return (
            f"Linux.do 返回 HTTP {status_code}，请求地址: {url}，请求后端: {backend}。"
            "这通常表示站点暂时拒绝、Cloudflare 挑战，或接口访问受限。"
        )

    @staticmethod
    def _normalize_request_backend(value: str) -> str:
        value = (value or "auto").strip().lower()
        if value in {"curl", "curl-cffi", "curl_cffi"}:
            return "curl_cffi"
        if value not in {"auto", "httpx", "curl_cffi"}:
            return "auto"
        return value

    @staticmethod
    def _parse_rss_pub_date(value: str | None) -> str | None:
        if not value:
            return None
        try:
            return parsedate_to_datetime(value).isoformat()
        except Exception:
            return None
