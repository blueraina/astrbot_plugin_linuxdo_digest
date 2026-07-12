from __future__ import annotations

import asyncio
import re
import time
from datetime import datetime, timezone
from urllib.parse import quote

import httpx

try:
    from curl_cffi import requests as curl_requests
except Exception:  # pragma: no cover - optional dependency
    curl_requests = None

from .models import ForumTopic
from .scoring import shorten

_REDDIT_ID_OFFSET = 10_000_000_000_000
_SUBREDDIT_RE = re.compile(r"[^A-Za-z0-9_]")
_BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


class RedditClient:
    def __init__(
        self,
        *,
        timeout_seconds: int,
        user_agent: str,
        retries: int = 2,
        proxy_url: str = "",
        base_url: str = "https://www.reddit.com",
        request_backend: str = "auto",
        curl_impersonate: str = "chrome",
        oauth_client_id: str = "",
        oauth_client_secret: str = "",
        oauth_device_id: str = "DO_NOT_TRACK_THIS_DEVICE",
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._timeout_seconds = timeout_seconds
        self._retries = max(0, retries)
        self._proxy_url = proxy_url.strip()
        self._request_backend = self._normalize_request_backend(request_backend)
        self._curl_impersonate = (curl_impersonate or "chrome").strip() or "chrome"
        self._oauth_client_id = oauth_client_id.strip()
        self._oauth_client_secret = oauth_client_secret.strip()
        self._oauth_device_id = (
            oauth_device_id.strip() or "DO_NOT_TRACK_THIS_DEVICE"
        )
        self._oauth_token = ""
        self._oauth_token_expires_at = 0.0
        self._oauth_token_lock: asyncio.Lock | None = None
        self.last_request_backend = "unknown"
        self._headers = {
            "User-Agent": self._reddit_user_agent(user_agent),
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8",
            "Referer": f"{self.base_url}/",
        }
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

    async def fetch_posts(
        self,
        *,
        subreddits: list[str],
        listing: str,
        time_filter: str,
        limit_per_subreddit: int,
        min_score: int,
        min_comments: int,
        include_over_18: bool,
    ) -> list[ForumTopic]:
        tasks = [
            self.fetch_subreddit_posts(
                subreddit=subreddit,
                listing=listing,
                time_filter=time_filter,
                limit=limit_per_subreddit,
                min_score=min_score,
                min_comments=min_comments,
                include_over_18=include_over_18,
            )
            for subreddit in subreddits
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        posts: list[ForumTopic] = []
        errors: list[str] = []
        for subreddit, result in zip(subreddits, results):
            if isinstance(result, Exception):
                errors.append(f"r/{subreddit}: {result!s}")
            else:
                posts.extend(result)
        if errors and not posts:
            raise RuntimeError("Reddit 抓取失败: " + "；".join(errors[:3]))
        return self._dedupe_posts(posts)

    async def fetch_subreddit_posts(
        self,
        *,
        subreddit: str,
        listing: str,
        time_filter: str,
        limit: int,
        min_score: int,
        min_comments: int,
        include_over_18: bool,
    ) -> list[ForumTopic]:
        subreddit = self._normalize_subreddit(subreddit)
        if not subreddit:
            return []
        listing = self._normalize_listing(listing)
        params: dict[str, object] = {
            "limit": max(1, min(100, limit)),
            "raw_json": 1,
        }
        if listing in {"top", "controversial"}:
            params["t"] = self._normalize_time_filter(time_filter)
        payload = await self._get_json(f"/r/{quote(subreddit)}/{listing}", params=params)
        children = payload.get("data", {}).get("children", []) or []
        topics: list[ForumTopic] = []
        for child in children:
            data = child.get("data", {}) if isinstance(child, dict) else {}
            topic = self._extract_topic(data, include_over_18=include_over_18)
            if not topic:
                continue
            if topic.like_count < min_score:
                continue
            if topic.reply_count < min_comments:
                continue
            topics.append(topic)
        return topics

    async def _get_json(self, path: str, params: dict[str, object] | None = None) -> dict:
        if self._oauth_client_id:
            response = await self._get_oauth_json(path, params=params)
            return response.json()

        json_path = path if path.endswith(".json") else f"{path}.json"
        try:
            response = await self._request(json_path, params=params)
        except RuntimeError as exc:
            if "HTTP 403" not in str(exc) or self.base_url != "https://www.reddit.com":
                raise
            response = await self._request(
                f"https://old.reddit.com{json_path}",
                params=params,
            )
        return response.json()

    async def _get_oauth_json(
        self,
        path: str,
        *,
        params: dict[str, object] | None = None,
    ):
        token = await self._ensure_oauth_token()
        oauth_path = path.removesuffix(".json")
        target = f"https://oauth.reddit.com{oauth_path}"
        headers = dict(self._headers)
        headers["Authorization"] = f"bearer {token}"
        try:
            return await self._request(target, params=params, headers=headers)
        except RuntimeError as exc:
            if "HTTP 401" not in str(exc):
                raise
            self._oauth_token = ""
            headers["Authorization"] = f"bearer {await self._ensure_oauth_token()}"
            return await self._request(target, params=params, headers=headers)

    async def _ensure_oauth_token(self) -> str:
        if self._oauth_token and time.monotonic() < self._oauth_token_expires_at:
            return self._oauth_token
        if self._oauth_token_lock is None:
            self._oauth_token_lock = asyncio.Lock()
        async with self._oauth_token_lock:
            if self._oauth_token and time.monotonic() < self._oauth_token_expires_at:
                return self._oauth_token
            data: dict[str, str] = {"grant_type": "client_credentials"}
            if not self._oauth_client_secret:
                data = {
                    "grant_type": "https://oauth.reddit.com/grants/installed_client",
                    "device_id": self._oauth_device_id,
                }
            try:
                response = await self._client.post(
                    "https://www.reddit.com/api/v1/access_token",
                    data=data,
                    auth=(self._oauth_client_id, self._oauth_client_secret),
                    headers={
                        "User-Agent": self._headers["User-Agent"],
                        "Accept": "application/json",
                    },
                )
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                status_code = exc.response.status_code
                body = exc.response.text[:200].replace("\n", " ")
                raise RuntimeError(
                    f"Reddit OAuth 获取 token 失败 HTTP {status_code}: {body}"
                ) from exc
            except httpx.RequestError as exc:
                raise RuntimeError(
                    f"Reddit OAuth 获取 token 失败: {exc.__class__.__name__}"
                ) from exc
            payload = response.json()
            token = str(payload.get("access_token") or "").strip()
            if not token:
                raise RuntimeError("Reddit OAuth 获取 token 失败: 响应缺少 access_token。")
            expires_in = max(60, int(payload.get("expires_in") or 3600))
            self._oauth_token = token
            self._oauth_token_expires_at = time.monotonic() + expires_in - 60
            return self._oauth_token

    async def _request(
        self,
        path: str,
        params: dict[str, object] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        last_exc: Exception | None = None
        for attempt in range(self._retries + 1):
            try:
                if self._should_use_curl_backend():
                    self.last_request_backend = "curl_cffi"
                    return await self._request_with_curl(
                        path,
                        params=params,
                        headers=headers,
                    )

                self.last_request_backend = "httpx"
                response = await self._client.get(
                    path,
                    params=params,
                    headers=headers or self._headers,
                )
                response.raise_for_status()
                return response
            except httpx.HTTPStatusError as exc:
                request_url = str(exc.request.url)
                status_code = exc.response.status_code
                raise RuntimeError(
                    f"Reddit 返回 HTTP {status_code}: {request_url} backend=httpx"
                ) from exc
            except RuntimeError:
                raise
            except httpx.RequestError as exc:
                last_exc = exc
                if attempt >= self._retries:
                    break
                await asyncio.sleep(min(2.0, 0.6 * (attempt + 1)))
        if last_exc is None:
            raise RuntimeError(f"Reddit 请求失败: {self.base_url}{path}")
        raise RuntimeError(f"Reddit 请求失败: {last_exc.__class__.__name__}") from last_exc

    async def _request_with_curl(
        self,
        path: str,
        *,
        params: dict[str, object] | None = None,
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
            headers=headers or self._headers,
            timeout=self._timeout_seconds,
            allow_redirects=True,
            proxy=self._proxy_url or None,
            impersonate=self._curl_impersonate,
        )
        if response.status_code >= 400:
            url = str(getattr(response, "url", target) or target)
            raise RuntimeError(
                f"Reddit 返回 HTTP {response.status_code}: {url} backend=curl_cffi"
            )
        return response

    def _extract_topic(self, data: dict, *, include_over_18: bool) -> ForumTopic | None:
        if not data:
            return None
        if data.get("stickied") or data.get("is_meta"):
            return None
        if data.get("over_18") and not include_over_18:
            return None

        raw_id = str(data.get("id") or "").strip()
        title = str(data.get("title") or "").strip()
        subreddit = str(data.get("subreddit") or "").strip()
        if not raw_id or not title or not subreddit:
            return None

        permalink = str(data.get("permalink") or "").strip()
        url = f"{self.base_url}{permalink}" if permalink.startswith("/") else permalink
        if not url:
            url = f"{self.base_url}/r/{quote(subreddit)}/comments/{quote(raw_id)}"

        selftext = str(data.get("selftext") or "").strip()
        created_at = self._parse_created_utc(data.get("created_utc"))
        score = max(0, int(data.get("score") or 0))
        comments = max(0, int(data.get("num_comments") or 0))
        link_flair = str(data.get("link_flair_text") or "").strip()

        return ForumTopic(
            id=self._topic_id(raw_id),
            title=title,
            slug=raw_id,
            url=url,
            source="reddit",
            created_at=created_at,
            last_posted_at=created_at,
            posts_count=comments + 1,
            views=0,
            like_count=score,
            tags=[tag for tag in ["reddit", f"r/{subreddit}", link_flair] if tag],
            category_name=f"r/{subreddit}",
            category_slug=subreddit.casefold(),
            excerpt=shorten(selftext, 220),
            first_post_text=selftext,
        )

    @staticmethod
    def _normalize_subreddit(value: str) -> str:
        value = str(value or "").strip()
        value = value.removeprefix("r/").removeprefix("/r/")
        return _SUBREDDIT_RE.sub("", value)

    @staticmethod
    def _normalize_listing(value: str) -> str:
        value = str(value or "hot").strip().lower()
        if value not in {"hot", "new", "top", "rising", "controversial"}:
            return "hot"
        return value

    @staticmethod
    def _normalize_time_filter(value: str) -> str:
        value = str(value or "day").strip().lower()
        if value not in {"hour", "day", "week", "month", "year", "all"}:
            return "day"
        return value

    @staticmethod
    def _parse_created_utc(value: object) -> str | None:
        try:
            return datetime.fromtimestamp(float(value), timezone.utc).isoformat()
        except Exception:
            return None

    @staticmethod
    def _topic_id(raw_id: str) -> int:
        try:
            return _REDDIT_ID_OFFSET + int(raw_id, 36)
        except ValueError:
            return _REDDIT_ID_OFFSET + abs(hash(raw_id))

    @staticmethod
    def _dedupe_posts(posts: list[ForumTopic]) -> list[ForumTopic]:
        unique: dict[int, ForumTopic] = {}
        for post in posts:
            current = unique.get(post.id)
            if not current or (post.last_posted_at or "") > (current.last_posted_at or ""):
                unique[post.id] = post
        return list(unique.values())

    def _should_use_curl_backend(self) -> bool:
        if self._request_backend == "curl_cffi":
            return True
        if self._request_backend == "auto":
            return curl_requests is not None
        return False

    def _absolute_url(self, path: str) -> str:
        if path.startswith(("http://", "https://")):
            return path
        return f"{self.base_url}{path}"

    @staticmethod
    def _normalize_request_backend(value: str) -> str:
        value = (value or "auto").strip().lower()
        if value in {"curl", "curl-cffi", "curl_cffi"}:
            return "curl_cffi"
        if value not in {"auto", "httpx", "curl_cffi"}:
            return "auto"
        return value

    @staticmethod
    def _reddit_user_agent(value: str) -> str:
        value = str(value or "").strip()
        if not value or "astrbot" in value.casefold() or "compatible;" in value.casefold():
            return _BROWSER_USER_AGENT
        return value
