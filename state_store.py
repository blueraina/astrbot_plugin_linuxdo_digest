from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

try:
    from astrbot.core.utils.astrbot_path import get_astrbot_data_path
except Exception:  # pragma: no cover - local tests may run without AstrBot
    def get_astrbot_data_path() -> Path:
        return Path.cwd()


class StateStore:
    def __init__(self, plugin_name: str, *, base_dir: Path | None = None) -> None:
        root = base_dir or (Path(get_astrbot_data_path()) / "plugin_data" / plugin_name)
        self._path = root / "state.json"
        self._lock = asyncio.Lock()

    async def was_topic_sent(
        self, profile_name: str, topic_id: int, last_posted_at: str | None
    ) -> bool:
        del last_posted_at
        state = await self.load()
        sent_topics = (
            state.get("profiles", {})
            .get(profile_name, {})
            .get("sent_topics", {})
        )
        return str(topic_id) in sent_topics

    async def mark_topics_sent(
        self,
        profile_name: str,
        topics: list[tuple[int, str | None]],
        *,
        history_size: int,
    ) -> None:
        async with self._lock:
            state = await self._load_unlocked()
            profile = self._ensure_profile(state, profile_name)
            sent_topics = profile.setdefault("sent_topics", {})
            for topic_id, last_posted_at in topics:
                sent_topics[str(topic_id)] = last_posted_at or ""
            if len(sent_topics) > history_size:
                trimmed = list(sent_topics.items())[-history_size:]
                profile["sent_topics"] = dict(trimmed)
            await self._save_unlocked(state)

    async def record_run(
        self,
        profile_name: str,
        *,
        pushed_count: int,
        last_error: str = "",
    ) -> None:
        async with self._lock:
            state = await self._load_unlocked()
            profile = self._ensure_profile(state, profile_name)
            profile["last_run_at"] = self._now()
            profile["last_pushed_count"] = pushed_count
            profile["last_error"] = last_error
            if not last_error:
                profile["last_success_at"] = profile["last_run_at"]
            await self._save_unlocked(state)

    async def get_window_started_at(self, profile_name: str) -> str:
        state = await self.load()
        profile = state.get("profiles", {}).get(profile_name, {})
        return str(profile.get("window_started_at", "") or "")

    async def ensure_window_started_at(self, profile_name: str, started_at: str) -> str:
        async with self._lock:
            state = await self._load_unlocked()
            profile = self._ensure_profile(state, profile_name)
            existing = str(profile.get("window_started_at", "") or "")
            if existing:
                return existing
            profile["window_started_at"] = started_at
            await self._save_unlocked(state)
            return started_at

    async def set_window_started_at(self, profile_name: str, started_at: str) -> None:
        async with self._lock:
            state = await self._load_unlocked()
            profile = self._ensure_profile(state, profile_name)
            profile["window_started_at"] = started_at
            await self._save_unlocked(state)

    async def get_profile_snapshot(self, profile_name: str) -> dict[str, Any]:
        state = await self.load()
        profile = state.get("profiles", {}).get(profile_name, {})
        return {
            "window_started_at": profile.get("window_started_at", ""),
            "last_run_at": profile.get("last_run_at", ""),
            "last_success_at": profile.get("last_success_at", ""),
            "last_pushed_count": int(profile.get("last_pushed_count", 0) or 0),
            "last_error": profile.get("last_error", ""),
            "sent_count": len(profile.get("sent_topics", {})),
        }

    async def load(self) -> dict[str, Any]:
        async with self._lock:
            return await self._load_unlocked()

    async def _load_unlocked(self) -> dict[str, Any]:
        def _read() -> dict[str, Any]:
            if not self._path.exists():
                return {"profiles": {}}
            return json.loads(self._path.read_text(encoding="utf-8"))

        return await asyncio.to_thread(_read)

    async def _save_unlocked(self, state: dict[str, Any]) -> None:
        def _write() -> None:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(
                json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True),
                encoding="utf-8",
            )

        await asyncio.to_thread(_write)

    @staticmethod
    def _ensure_profile(state: dict[str, Any], profile_name: str) -> dict[str, Any]:
        profiles = state.setdefault("profiles", {})
        profile = profiles.setdefault(profile_name, {})
        profile.setdefault("sent_topics", {})
        return profile

    @staticmethod
    def _now() -> str:
        from datetime import datetime, timezone

        return datetime.now(timezone.utc).isoformat()
