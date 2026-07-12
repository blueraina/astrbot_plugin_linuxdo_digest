from __future__ import annotations

import asyncio
import json
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from functools import partial

from astrbot.api import AstrBotConfig, logger, star
from astrbot.api.event import AstrMessageEvent, MessageChain, filter

from .linuxdo_client import LinuxDoClient
from .models import (
    DigestTopic,
    ForumTopic,
    InterestProfile,
    RoundupItem,
    parse_dt,
    parse_profiles,
    parse_target_sessions,
)
from .reddit_client import RedditClient
from .scoring import (
    apply_profile_terms,
    heat_score,
    normalize_text,
    passes_coarse_filters,
    score_topic,
    sort_topics_by_final_rank,
    topic_matches_categories,
)
from .state_store import StateStore
from .summarizer import TopicSummarizer


@star.register(
    "astrbot_plugin_linuxdo_digest",
    "OpenAI",
    "Linux.do 最新帖兴趣订阅、AI 摘要与 QQ 主动推送",
    "0.1.0",
)
class Main(star.Star):
    def __init__(self, context: star.Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context, config)
        self.config = config or AstrBotConfig()
        self.state_store = StateStore(self.name)
        self.summarizer = TopicSummarizer(self.context)
        self._sync_lock = asyncio.Lock()
        self._job_ids: dict[str, str] = {}
        self._job_reconciler_task: asyncio.Task | None = None
        self._job_signature = ""

    @filter.on_astrbot_loaded()
    async def on_astrbot_loaded(self) -> None:
        await self.sync_profile_jobs()
        if self._job_reconciler_task is None or self._job_reconciler_task.done():
            self._job_reconciler_task = asyncio.create_task(self._job_reconciler_loop())

    async def terminate(self) -> None:
        if self._job_reconciler_task is not None:
            self._job_reconciler_task.cancel()
            try:
                await self._job_reconciler_task
            except asyncio.CancelledError:
                pass
            self._job_reconciler_task = None
        await self._cleanup_plugin_jobs()

    @filter.command_group("linuxdo")
    def linuxdo(self) -> None:
        pass

    @linuxdo.command("help")
    async def linuxdo_help(self, event: AstrMessageEvent) -> None:
        yield event.plain_result(
            "\n".join(
                [
                    "Linux.do 摘要推送插件",
                    "/linuxdo list - 查看画像",
                    "/linuxdo bind <画像名> - 将当前会话追加绑定到画像",
                    "/linuxdo unbind <画像名> - 从画像推送目标中移除当前会话",
                    "/linuxdo run <画像名> - 在当前会话预览本次摘要，不记入已推送历史",
                    "/linuxdo push <画像名> - 立即向画像绑定会话推送一次，并记入历史",
                    "/linuxdo roundup [画像名] [小时数] - 在当前会话生成最近 N 小时 Linux.do 情报总览",
                    "/linuxdo roundup_push [画像名] [小时数] - 向画像绑定会话推送最近 N 小时情报总览，并记入历史",
                    "/linuxdo status <画像名> - 查看画像状态与最近运行信息",
                    "/linuxdo session - 查看当前 unified session，便于排查绑定问题",
                    "/linuxdo check - 检查 Linux.do 网络连通性",
                    "/linuxdo sync - 根据 WebUI 配置重新同步定时任务",
                ]
            )
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @linuxdo.command("list")
    async def list_profiles(self, event: AstrMessageEvent) -> None:
        profiles = self._profiles()
        if not profiles:
            yield event.plain_result("当前还没有配置任何 Linux.do 兴趣画像。")
            return
        lines = ["已配置画像:"]
        for profile in profiles:
            target_count = len(profile.target_sessions)
            lines.append(
                f"- {profile.name} | {'启用' if profile.enabled else '停用'} | "
                f"{'已绑定 ' + str(target_count) + ' 个目标' if target_count else '未绑定'} | "
                f"cron={profile.cron} | 总览={'开' if profile.bulk_enabled else '关'}"
            )
        yield event.plain_result("\n".join(lines))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @linuxdo.command("session")
    async def show_session(self, event: AstrMessageEvent) -> None:
        yield event.plain_result(
            "当前会话 session:\n"
            f"{event.unified_msg_origin}\n\n"
            "这个值通常不需要手动复制，直接用 /linuxdo bind <画像名> 即可自动写入。"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @linuxdo.command("bind")
    async def bind_profile(self, event: AstrMessageEvent, profile_name: str) -> None:
        entry = self._profile_entry(profile_name)
        if not entry:
            yield event.plain_result(f"未找到画像: {profile_name}")
            return
        sessions = self._entry_target_sessions(entry)
        already_bound = event.unified_msg_origin in sessions
        if not already_bound:
            sessions.append(event.unified_msg_origin)
        self._set_entry_target_sessions(entry, sessions)
        self.config.save_config()
        count = await self.sync_profile_jobs()
        action = "已在绑定列表中" if already_bound else "已追加绑定到画像"
        yield event.plain_result(
            f"当前会话{action}，画像 {profile_name} 当前共有 {len(sessions)} 个推送目标，"
            f"并已同步 {count} 个定时任务。"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @linuxdo.command("unbind")
    async def unbind_profile(self, event: AstrMessageEvent, profile_name: str) -> None:
        entry = self._profile_entry(profile_name)
        if not entry:
            yield event.plain_result(f"未找到画像: {profile_name}")
            return
        sessions = self._entry_target_sessions(entry)
        if event.unified_msg_origin not in sessions:
            yield event.plain_result(f"当前会话未绑定到画像 {profile_name}。")
            return
        sessions = [session for session in sessions if session != event.unified_msg_origin]
        self._set_entry_target_sessions(entry, sessions)
        self.config.save_config()
        count = await self.sync_profile_jobs()
        yield event.plain_result(
            f"当前会话已从画像 {profile_name} 的推送目标中移除，"
            f"当前剩余 {len(sessions)} 个目标，并已同步 {count} 个定时任务。"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @linuxdo.command("check")
    async def check_connectivity(self, event: AstrMessageEvent) -> None:
        client = LinuxDoClient(
            base_url=self._base_url(),
            timeout_seconds=self._timeout_seconds(),
            user_agent=self._user_agent(),
            retries=self._request_retries(),
            proxy_url=self._proxy_url(),
            cookie=self._cookie(),
            source_mode=self._content_source_mode(),
            request_backend=self._request_backend(),
        )
        try:
            categories: dict = {}
            category_error = ""
            try:
                categories = await client.fetch_categories()
            except Exception as exc:  # noqa: BLE001
                category_error = str(exc)

            latest_topics = await client.fetch_latest_topics(
                pages=1,
                categories=categories,
            )
            lines = [
                "Linux.do 连通性正常。",
                f"分类数: {len(categories)}",
                f"latest 首屏话题数: {len(latest_topics)}",
                f"base_url: {self._base_url()}",
                f"source_mode: {self._content_source_mode()}",
                f"request_backend: {self._request_backend()}",
                f"active_backend: {client.last_request_backend}",
                f"latest_source: {client.last_latest_source}",
                f"proxy_url: {self._proxy_url() or '未配置'}",
                f"cookie: {self._cookie_status()}",
            ]
            if category_error:
                lines.append(f"categories_error: {category_error}")
            if client.last_latest_error:
                lines.append(f"latest_json_error: {client.last_latest_error}")
            reddit_profiles = [
                profile
                for profile in self._profiles()
                if self._profile_uses_source(profile, "reddit") and profile.reddit_subreddits
            ]
            for profile in reddit_profiles[:3]:
                try:
                    reddit_topics = await self._fetch_reddit_topics(profile)
                    lines.append(f"reddit[{profile.name}] 首屏话题数: {len(reddit_topics)}")
                except Exception as exc:  # noqa: BLE001
                    lines.append(f"reddit[{profile.name}]_error: {exc!s}")
            if len(reddit_profiles) > 3:
                lines.append(f"reddit 检查已省略其余 {len(reddit_profiles) - 3} 个画像。")
            cookie_hint = self._cookie_diagnostic_hint(
                latest_source=client.last_latest_source,
                latest_error=client.last_latest_error,
                categories_error=category_error,
            )
            if cookie_hint:
                lines.append(f"诊断: {cookie_hint}")
            yield event.plain_result("\n".join(lines))
        except Exception as exc:  # noqa: BLE001
            yield event.plain_result(
                "Linux.do 连通性检查失败。\n"
                f"原因: {exc!s}\n"
                f"base_url: {self._base_url()}\n"
                f"source_mode: {self._content_source_mode()}\n"
                f"request_backend: {self._request_backend()}\n"
                f"active_backend: {client.last_request_backend}\n"
                f"latest_source: {client.last_latest_source}\n"
                f"proxy_url: {self._proxy_url() or '未配置'}\n"
                f"cookie: {self._cookie_status()}"
            )
        finally:
            await client.aclose()

    @filter.permission_type(filter.PermissionType.ADMIN)
    @linuxdo.command("sync")
    async def sync_command(self, event: AstrMessageEvent) -> None:
        count = await self.sync_profile_jobs()
        yield event.plain_result(f"定时任务已同步完成，当前有效画像任务数: {count}")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @linuxdo.command("run")
    async def preview_digest(
        self, event: AstrMessageEvent, profile_name: str | None = None
    ) -> None:
        profile, profile_note = self._resolve_event_profile(
            profile_name,
            event.unified_msg_origin,
            command="run",
        )
        if not profile:
            yield event.plain_result(
                profile_note or "没有找到画像。请先在 WebUI 配置画像，或显式传入画像名。"
            )
            return
        try:
            window_end = self._utc_now()
            window_start = window_end - timedelta(hours=1)
            chains, _, notes = await self._build_digest_messages(
                profile=profile,
                session_hint=event.unified_msg_origin,
                window_start=window_start,
                window_end=window_end,
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"linuxdo preview failed: {exc!s}", exc_info=True)
            yield event.plain_result(f"预览失败: {exc!s}")
            return
        if not chains:
            message = f"画像 {profile.name} 当前没有新的高兴趣内容。"
            if notes:
                message += "\n" + "\n".join(notes)
            yield event.plain_result(message)
            return
        for chain in chains:
            yield event.chain_result(chain.chain)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @linuxdo.command("push")
    async def push_now(
        self, event: AstrMessageEvent, profile_name: str | None = None
    ) -> None:
        profile, profile_note = self._resolve_event_profile(
            profile_name,
            event.unified_msg_origin,
            command="push",
        )
        if not profile:
            yield event.plain_result(
                profile_note or "没有找到画像。请先在 WebUI 配置画像，或显式传入画像名。"
            )
            return
        if not profile.target_sessions:
            yield event.plain_result(f"画像 {profile.name} 尚未绑定推送目标。")
            return
        pushed, error, note = await self._push_profile_digest(
            profile.name,
            manual_window_hours=1,
        )
        if pushed:
            message = f"画像 {profile.name} 已立即推送到 {len(profile.target_sessions)} 个目标。"
            if error:
                message += f"\n部分目标失败: {error}"
            yield event.plain_result(message)
        elif error:
            yield event.plain_result(f"画像 {profile.name} 推送失败: {error}")
        else:
            message = f"画像 {profile.name} 当前没有新的高兴趣内容。"
            if note:
                message += "\n" + note
            yield event.plain_result(message)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @linuxdo.command("roundup")
    async def roundup_now(
        self,
        event: AstrMessageEvent,
        arg1: str | None = None,
        arg2: str | None = None,
    ) -> None:
        profile, hours, profile_note = self._resolve_roundup_args(
            arg1,
            arg2,
            event.unified_msg_origin,
            command="roundup",
        )
        if not profile:
            yield event.plain_result(
                profile_note or "没有找到画像。请先在 WebUI 配置画像，或显式传入画像名。"
            )
            return
        try:
            chains, _, _, notes = await self._build_roundup_messages(
                profile=profile,
                session_hint=event.unified_msg_origin,
                window_hours=hours,
                skip_sent=False,
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"linuxdo roundup failed: {exc!s}", exc_info=True)
            yield event.plain_result(f"情报总览生成失败: {exc!s}")
            return
        if not chains:
            message = f"画像 {profile.name} 最近 {hours} 小时没有可汇总的 Linux.do 新帖。"
            if notes:
                message += "\n" + "\n".join(notes)
            yield event.plain_result(message)
            return
        for chain in chains:
            yield event.chain_result(chain.chain)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @linuxdo.command("roundup_push")
    async def roundup_push_now(
        self,
        event: AstrMessageEvent,
        arg1: str | None = None,
        arg2: str | None = None,
    ) -> None:
        profile, hours, profile_note = self._resolve_roundup_args(
            arg1,
            arg2,
            event.unified_msg_origin,
            command="roundup_push",
        )
        if not profile:
            yield event.plain_result(
                profile_note or "没有找到画像。请先在 WebUI 配置画像，或显式传入画像名。"
            )
            return
        if not profile.target_sessions:
            yield event.plain_result(f"画像 {profile.name} 尚未绑定推送目标。")
            return
        pushed, error, note = await self._push_profile_roundup(
            profile.name,
            manual_window_hours=hours,
        )
        if pushed:
            message = (
                f"画像 {profile.name} 的最近 {hours} 小时情报总览"
                f"已推送到 {len(profile.target_sessions)} 个目标。"
            )
            if error:
                message += f"\n部分目标失败: {error}"
            yield event.plain_result(message)
        elif error:
            yield event.plain_result(f"画像 {profile.name} 情报总览推送失败: {error}")
        else:
            message = f"画像 {profile.name} 最近 {hours} 小时没有可汇总的 Linux.do 新帖。"
            if note:
                message += "\n" + note
            yield event.plain_result(message)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @linuxdo.command("status")
    async def status(
        self, event: AstrMessageEvent, profile_name: str | None = None
    ) -> None:
        profile, profile_note = self._resolve_event_profile(
            profile_name,
            event.unified_msg_origin,
            command="status",
        )
        if not profile:
            yield event.plain_result(profile_note or "没有找到画像。")
            return
        snapshot = await self.state_store.get_profile_snapshot(profile.name)
        lines = [
            f"画像: {profile.name}",
            f"状态: {'启用' if profile.enabled else '停用'}",
            f"绑定目标数: {len(profile.target_sessions)}",
            f"当前窗口起点: {snapshot['window_started_at'] or '无'}",
            f"抓取模式: {self._content_source_mode()}",
            f"请求后端: {self._request_backend()}",
            f"信息源: {', '.join(profile.sources) or 'linuxdo'}",
            f"Cookie: {self._cookie_status()}",
            f"调试日志: {'开启' if self._debug_enabled() else '关闭'}",
            f"消息样式: {'Emoji' if self._message_emoji_enabled() else '纯文本'}",
            f"配置自动同步: {self._job_reconcile_seconds()} 秒",
            f"Cron: {profile.cron}",
            f"最低浏览量: {profile.min_views}",
            f"最低评论数: {profile.min_reply_count}",
            f"深度阅读评论数: {profile.comment_read_count}",
            f"单次推送条数: {profile.max_push_items}",
            f"情报总览自动推送: {'开启' if profile.bulk_enabled else '关闭'}",
            f"情报总览 Cron: {profile.bulk_cron}",
            f"情报总览窗口: {profile.bulk_window_hours} 小时",
            f"情报总览最大扫描: {profile.bulk_max_scan_topics} 条",
            f"情报总览输出条数: {profile.bulk_max_items}",
            f"情报总览评论数: {profile.bulk_comment_read_count}",
            f"关键词: {', '.join(profile.keywords) or '未配置'}",
            f"分类: {', '.join(profile.categories) or '未配置'}",
            f"最近运行: {snapshot['last_run_at'] or '无'}",
            f"最近成功: {snapshot['last_success_at'] or '无'}",
            f"最近推送条数: {snapshot['last_pushed_count']}",
            f"已记录去重数: {snapshot['sent_count']}",
        ]
        if self._profile_uses_source(profile, "reddit"):
            lines.extend(
                [
                    f"Reddit 子版块: {', '.join(profile.reddit_subreddits) or '未配置'}",
                    f"Reddit 抓取列表: {profile.reddit_listing}",
                    f"Reddit Top 时间范围: {profile.reddit_time_filter}",
                    f"Reddit 每版块抓取: {profile.reddit_limit_per_subreddit}",
                    f"Reddit 最低分数/评论: {profile.reddit_min_score}/{profile.reddit_min_comments}",
                    f"Reddit NSFW: {'包含' if profile.reddit_include_over_18 else '排除'}",
                ]
            )
        if profile.target_sessions:
            lines.append("绑定目标:")
            lines.extend(f"- {session}" for session in profile.target_sessions)
        if snapshot["last_error"]:
            lines.append(f"最近错误: {snapshot['last_error']}")
        yield event.plain_result("\n".join(lines))

    async def sync_profile_jobs(self) -> int:
        async with self._sync_lock:
            await self._cleanup_plugin_jobs()
            self._job_ids.clear()
            count = 0
            for profile in self._profiles():
                if profile.enabled and profile.target_sessions and profile.cron:
                    try:
                        handler = partial(self._push_profile_digest, profile.name)
                        job = await self.context.cron_manager.add_basic_job(
                            name=f"linuxdo-digest::{profile.name}",
                            cron_expression=profile.cron,
                            handler=handler,
                            description=f"Linux.do 摘要推送: {profile.name}",
                            timezone=self._timezone(),
                            persistent=False,
                        )
                        self._job_ids[f"digest::{profile.name}"] = job.job_id
                        await self.state_store.ensure_window_started_at(
                            profile.name,
                            self._utc_now_iso(),
                        )
                        count += 1
                    except Exception as exc:  # noqa: BLE001
                        logger.error(
                            "failed to sync linuxdo profile %s: %s",
                            profile.name,
                            exc,
                            exc_info=True,
                        )
                if (
                    profile.enabled
                    and profile.bulk_enabled
                    and profile.target_sessions
                    and profile.bulk_cron
                    and self._profile_uses_source(profile, "linuxdo")
                ):
                    try:
                        handler = partial(self._push_profile_roundup, profile.name)
                        job = await self.context.cron_manager.add_basic_job(
                            name=f"linuxdo-roundup::{profile.name}",
                            cron_expression=profile.bulk_cron,
                            handler=handler,
                            description=f"Linux.do 情报总览推送: {profile.name}",
                            timezone=self._timezone(),
                            persistent=False,
                        )
                        self._job_ids[f"roundup::{profile.name}"] = job.job_id
                        count += 1
                    except Exception as exc:  # noqa: BLE001
                        logger.error(
                            "failed to sync linuxdo roundup profile %s: %s",
                            profile.name,
                            exc,
                            exc_info=True,
                        )
            self._job_signature = self._profile_job_signature()
            self._log_debug("linuxdo profile jobs synced count=%s", count)
            return count

    async def _job_reconciler_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(self._job_reconcile_seconds())
                current = self._profile_job_signature()
                if current == self._job_signature:
                    continue
                logger.info("linuxdo detected profile config change, resyncing cron jobs")
                await self.sync_profile_jobs()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.error("linuxdo job reconciler stopped unexpectedly: %s", exc, exc_info=True)

    async def _cleanup_plugin_jobs(self) -> None:
        jobs = await self.context.cron_manager.list_jobs()
        for job in jobs:
            if job.name and str(job.name).startswith(
                ("linuxdo-digest::", "linuxdo-roundup::")
            ):
                await self.context.cron_manager.delete_job(job.job_id)

    async def _push_profile_digest(
        self,
        profile_name: str,
        *,
        manual_window_hours: int | None = None,
    ) -> tuple[bool, str, str]:
        profile = self._resolve_profile(profile_name, None)
        if not profile or not profile.target_sessions:
            return False, "画像不存在或未绑定推送目标", ""
        target_sessions = profile.target_sessions
        window_end = self._utc_now()
        if manual_window_hours is None:
            window_started_at = await self.state_store.ensure_window_started_at(
                profile.name,
                self._utc_now_iso(),
            )
            window_start = parse_dt(window_started_at) or window_end
        else:
            window_start = window_end - timedelta(hours=max(1, manual_window_hours))
        try:
            chains, digests, notes = await self._build_digest_messages(
                profile=profile,
                session_hint=target_sessions[0],
                window_start=window_start,
                window_end=window_end,
            )
            if not chains:
                await self.state_store.record_run(profile.name, pushed_count=0)
                await self.state_store.set_window_started_at(profile.name, window_end.isoformat())
                return False, "", "\n".join(notes)
            failed_targets: list[str] = []
            sent_targets = 0
            for target_session in target_sessions:
                try:
                    for chain in chains:
                        await self.context.send_message(target_session, chain)
                    sent_targets += 1
                except Exception as exc:  # noqa: BLE001
                    logger.error(
                        "linuxdo send failed profile=%s target=%s: %s",
                        profile.name,
                        target_session,
                        exc,
                        exc_info=True,
                    )
                    failed_targets.append(f"{target_session}: {exc!s}")
            if sent_targets == 0:
                raise RuntimeError("所有绑定会话发送失败: " + "；".join(failed_targets[:3]))
            await self.state_store.mark_topics_sent(
                profile.name,
                [(item.topic.id, item.topic.created_at or item.topic.last_posted_at) for item in digests],
                history_size=self._history_size(),
            )
            await self.state_store.record_run(profile.name, pushed_count=len(digests))
            await self.state_store.set_window_started_at(profile.name, window_end.isoformat())
            if failed_targets:
                return True, f"{len(failed_targets)} 个目标发送失败", ""
            return True, "", ""
        except Exception as exc:  # noqa: BLE001
            logger.error(f"linuxdo cron push failed: {exc!s}", exc_info=True)
            await self.state_store.record_run(
                profile.name,
                pushed_count=0,
                last_error=str(exc),
            )
            return False, str(exc), ""

    async def _push_profile_roundup(
        self,
        profile_name: str,
        *,
        manual_window_hours: int | None = None,
    ) -> tuple[bool, str, str]:
        profile = self._resolve_profile(profile_name, None)
        if not profile or not profile.target_sessions:
            return False, "画像不存在或未绑定推送目标", ""
        target_sessions = profile.target_sessions
        window_hours = manual_window_hours or profile.bulk_window_hours
        try:
            chains, digests, items, notes = await self._build_roundup_messages(
                profile=profile,
                session_hint=target_sessions[0],
                window_hours=window_hours,
                skip_sent=True,
            )
            if not chains:
                await self.state_store.record_run(profile.name, pushed_count=0)
                return False, "", "\n".join(notes)
            failed_targets: list[str] = []
            sent_targets = 0
            for target_session in target_sessions:
                try:
                    for chain in chains:
                        await self.context.send_message(target_session, chain)
                    sent_targets += 1
                except Exception as exc:  # noqa: BLE001
                    logger.error(
                        "linuxdo roundup send failed profile=%s target=%s: %s",
                        profile.name,
                        target_session,
                        exc,
                        exc_info=True,
                    )
                    failed_targets.append(f"{target_session}: {exc!s}")
            if sent_targets == 0:
                raise RuntimeError("所有绑定会话发送失败: " + "；".join(failed_targets[:3]))
            await self.state_store.mark_topics_sent(
                profile.name,
                [(item.topic.id, item.topic.created_at or item.topic.last_posted_at) for item in digests],
                history_size=self._history_size(),
            )
            await self.state_store.record_run(profile.name, pushed_count=len(items))
            if failed_targets:
                return True, f"{len(failed_targets)} 个目标发送失败", ""
            return True, "", ""
        except Exception as exc:  # noqa: BLE001
            logger.error(f"linuxdo roundup push failed: {exc!s}", exc_info=True)
            await self.state_store.record_run(
                profile.name,
                pushed_count=0,
                last_error=str(exc),
            )
            return False, str(exc), ""

    async def _build_digest_messages(
        self,
        *,
        profile: InterestProfile,
        session_hint: str | None,
        window_start: datetime,
        window_end: datetime,
    ) -> tuple[list[MessageChain], list[DigestTopic], list[str]]:
        client = LinuxDoClient(
            base_url=self._base_url(),
            timeout_seconds=self._timeout_seconds(),
            user_agent=self._user_agent(),
            retries=self._request_retries(),
            proxy_url=self._proxy_url(),
            cookie=self._cookie(),
            source_mode=self._content_source_mode(),
            request_backend=self._request_backend(),
        )
        try:
            self._log_debug(
                "linuxdo digest build start profile=%s sources=%s source_mode=%s",
                profile.name,
                ",".join(profile.sources),
                self._content_source_mode(),
            )
            uses_linuxdo = self._profile_uses_source(profile, "linuxdo")
            uses_reddit = self._profile_uses_source(profile, "reddit")
            category_error = ""
            categories: dict = {}
            latest_topics: list[ForumTopic] = []
            if uses_linuxdo:
                try:
                    categories = await client.fetch_categories()
                except Exception as exc:  # noqa: BLE001
                    category_error = str(exc)
                    logger.warning(
                        "linuxdo categories unavailable, continue without category mapping: %s",
                        exc,
                    )
                    categories = {}
                self._log_debug(
                    "linuxdo categories resolved profile=%s count=%s",
                    profile.name,
                    len(categories),
                )
                latest_topics = await client.fetch_new_topics(
                    pages=self._latest_pages(),
                    categories=categories,
                )
                self._log_debug(
                    "linuxdo new topics fetched profile=%s count=%s source=%s",
                    profile.name,
                    len(latest_topics),
                    client.last_latest_source,
                )
            else:
                self._log_debug(
                    "linuxdo source skipped profile=%s sources=%s",
                    profile.name,
                    ",".join(profile.sources),
                )
            reddit_topics: list[ForumTopic] = []
            reddit_error = ""
            if uses_reddit and profile.reddit_subreddits:
                try:
                    reddit_topics = await self._fetch_reddit_topics(profile)
                except Exception as exc:  # noqa: BLE001
                    reddit_error = str(exc)
                    logger.warning("reddit topics unavailable: %s", exc)
            elif uses_reddit:
                reddit_error = "画像选择了 Reddit，但没有配置 subreddit。"
            self._log_debug(
                "reddit topics fetched profile=%s count=%s enabled=%s",
                profile.name,
                len(reddit_topics),
                uses_reddit,
            )
            merged_topics = self._merge_topics(latest_topics, reddit_topics)
            merged_topics = self._filter_topics_by_created_window(
                merged_topics,
                window_start=window_start,
                window_end=window_end,
            )
            self._log_debug(
                "linuxdo topics merged profile=%s count=%s created_window_start=%s created_window_end=%s",
                profile.name,
                len(merged_topics),
                window_start.isoformat(),
                window_end.isoformat(),
            )
            if uses_linuxdo and self._content_source_mode() == "rss_only" and (
                profile.min_views > 0 or profile.min_reply_count > 0
            ):
                logger.warning(
                    "linuxdo profile %s is using rss_only with min_views/min_reply_count. "
                    "RSS usually lacks complete views/reply stats, so heat thresholds may filter out all topics.",
                    profile.name,
                )

            coarse_topics: list[ForumTopic] = []
            deduped_count = 0
            for topic in merged_topics:
                if not passes_coarse_filters(topic, profile):
                    continue
                if await self.state_store.was_topic_sent(
                    profile.name,
                    topic.id,
                    topic.created_at or topic.last_posted_at,
                ):
                    deduped_count += 1
                    continue
                coarse_topics.append(topic)
            self._log_debug(
                "linuxdo coarse topics profile=%s matched=%s",
                profile.name,
                len(coarse_topics),
            )

            if not coarse_topics:
                notes = self._build_empty_result_notes(
                    profile=profile,
                    merged_topics=merged_topics,
                    deduped_count=deduped_count,
                    latest_source=client.last_latest_source,
                    latest_error=client.last_latest_error,
                    categories_error=category_error,
                    reddit_error=reddit_error,
                )
                for note in notes:
                    logger.warning("linuxdo profile %s diagnostic: %s", profile.name, note)
                return [], [], notes

            selected_topics = sort_topics_by_final_rank(coarse_topics, profile)[
                : profile.max_push_items
            ]
            self._log_debug(
                "linuxdo topic details fetching profile=%s count=%s",
                profile.name,
                len(selected_topics),
            )
            detailed = await asyncio.gather(
                *(
                    (
                        client.fetch_topic_detail(
                            topic,
                            comment_limit=profile.comment_read_count,
                        )
                        if topic.source == "linuxdo"
                        else asyncio.sleep(0, result=topic)
                    )
                    for topic in selected_topics
                ),
                return_exceptions=True,
            )
            enriched_topics: list[ForumTopic] = []
            for topic, detail in zip(selected_topics, detailed):
                if isinstance(detail, ForumTopic):
                    enriched_topics.append(detail)
                else:
                    enriched_topics.append(topic)

            provider_ids = await self._resolve_provider_ids(
                preferred_session=session_hint,
                fallback_session=profile.target_session,
            )
            self._log_debug(
                "linuxdo summarizer resolved profile=%s provider_ids=%s",
                profile.name,
                ", ".join(provider_ids) if provider_ids else "<fallback>",
            )
            digests: list[DigestTopic] = []
            for topic in enriched_topics:
                interest = score_topic(topic, profile)
                interest_score = interest.score if interest else 60
                reasons = interest.reasons if interest else []
                summary = await self.summarizer.summarize(
                    topic=topic,
                    profile=profile,
                    provider_ids=provider_ids,
                    timeout_seconds=self._summary_timeout_seconds(),
                    debug_enabled=self._debug_enabled(),
                )
                digests.append(
                    DigestTopic(
                        topic=topic,
                        heat_score=heat_score(topic),
                        score=interest_score,
                        reasons=reasons,
                        summary=summary,
                    )
                )

            chains = self._render_digest_messages(profile, digests, len(merged_topics))
            self._log_debug(
                "linuxdo digest build done profile=%s pushed_items=%s",
                profile.name,
                len(digests),
            )
            return chains, digests, []
        finally:
            await client.aclose()

    async def _build_roundup_messages(
        self,
        *,
        profile: InterestProfile,
        session_hint: str | None,
        window_hours: int,
        skip_sent: bool,
    ) -> tuple[list[MessageChain], list[DigestTopic], list[RoundupItem], list[str]]:
        if not self._profile_uses_source(profile, "linuxdo"):
            return [], [], [], ["该画像没有选择 Linux.do，情报总览只支持 Linux.do 新帖。"]

        window_hours = max(1, min(168, int(window_hours or profile.bulk_window_hours)))
        window_end = self._utc_now()
        window_start = window_end - timedelta(hours=window_hours)
        client = LinuxDoClient(
            base_url=self._base_url(),
            timeout_seconds=self._timeout_seconds(),
            user_agent=self._user_agent(),
            retries=self._request_retries(),
            proxy_url=self._proxy_url(),
            cookie=self._cookie(),
            source_mode=self._content_source_mode(),
            request_backend=self._request_backend(),
        )
        try:
            self._log_debug(
                "linuxdo roundup build start profile=%s window_hours=%s max_scan=%s",
                profile.name,
                window_hours,
                profile.bulk_max_scan_topics,
            )
            category_error = ""
            try:
                categories = await client.fetch_categories()
            except Exception as exc:  # noqa: BLE001
                category_error = str(exc)
                logger.warning(
                    "linuxdo roundup categories unavailable, continue without category mapping: %s",
                    exc,
                )
                categories = {}
            pages = self._pages_for_scan(profile.bulk_max_scan_topics)
            topics = await client.fetch_new_topics(pages=pages, categories=categories)
            topics = self._filter_topics_by_created_window(
                topics,
                window_start=window_start,
                window_end=window_end,
            )
            topics = sorted(
                topics,
                key=lambda topic: self._topic_created_time(topic).timestamp(),
                reverse=True,
            )[: profile.bulk_max_scan_topics]
            scanned_count = len(topics)
            self._log_debug(
                "linuxdo roundup topics fetched profile=%s count=%s source=%s",
                profile.name,
                scanned_count,
                client.last_latest_source,
            )

            candidates: list[tuple[ForumTopic, int, list[str]]] = []
            deduped_count = 0
            filter_stats = {
                "non_linuxdo": 0,
                "roundup_filtered": 0,
                "deduped": 0,
                "candidates": 0,
            }
            for topic in topics:
                if topic.source != "linuxdo":
                    filter_stats["non_linuxdo"] += 1
                    continue
                if not self._passes_roundup_filters(topic, profile):
                    filter_stats["roundup_filtered"] += 1
                    continue
                if skip_sent and await self.state_store.was_topic_sent(
                    profile.name,
                    topic.id,
                    topic.created_at or topic.last_posted_at,
                ):
                    deduped_count += 1
                    filter_stats["deduped"] += 1
                    continue
                interest = score_topic(topic, profile)
                interest_score = interest.score if interest else 60
                candidates.append(
                    (
                        topic,
                        interest_score,
                        interest.reasons if interest else [],
                    )
                )
                filter_stats["candidates"] += 1
            candidates = sorted(
                candidates,
                key=lambda item: (
                    item[1],
                    heat_score(item[0]),
                    self._topic_created_time(item[0]).timestamp(),
                ),
                reverse=True,
            )[: profile.bulk_max_scan_topics]
            self._log_debug(
                "linuxdo roundup filters profile=%s scanned=%s non_linuxdo=%s filtered=%s deduped=%s candidates=%s selected=%s min_interest_score_ignored=%s",
                profile.name,
                scanned_count,
                filter_stats["non_linuxdo"],
                filter_stats["roundup_filtered"],
                filter_stats["deduped"],
                filter_stats["candidates"],
                len(candidates),
                profile.min_interest_score,
            )
            if not candidates:
                notes = self._build_roundup_empty_notes(
                    scanned_count=scanned_count,
                    deduped_count=deduped_count,
                    latest_source=client.last_latest_source,
                    latest_error=client.last_latest_error,
                    categories_error=category_error,
                )
                return [], [], [], notes

            detailed_topics = await self._fetch_roundup_details(
                client,
                [topic for topic, _, _ in candidates],
                comment_limit=profile.bulk_comment_read_count,
            )
            topic_scores = {topic.id: (score, reasons) for topic, score, reasons in candidates}
            provider_ids = await self._resolve_provider_ids(
                preferred_session=session_hint,
                fallback_session=profile.target_session,
            )
            digests = await self._summarize_roundup_topics(
                topics=detailed_topics,
                profile=profile,
                topic_scores=topic_scores,
                provider_ids=provider_ids,
            )
            if not digests:
                return [], [], [], ["候选帖子抓到了，但摘要阶段没有生成有效结果。"]

            items = await self.summarizer.merge_roundup_items(
                profile=profile,
                digests=digests,
                max_items=profile.bulk_max_items,
                provider_ids=provider_ids,
                timeout_seconds=self._summary_timeout_seconds(),
                debug_enabled=self._debug_enabled(),
            )
            if not items:
                return [], digests, [], ["候选帖子已逐条摘要，但最终合并阶段没有生成有效结果。"]

            chains = self._render_roundup_messages(
                profile=profile,
                items=items,
                window_hours=window_hours,
                scanned_count=scanned_count,
                source=client.last_latest_source,
            )
            return chains, digests, items, []
        finally:
            await client.aclose()

    async def _resolve_provider_ids(
        self,
        *,
        preferred_session: str | None,
        fallback_session: str | None,
    ) -> list[str]:
        provider_ids: list[str] = []

        configured_provider_id = str(self.config.get("summary_provider_id", "")).strip()
        fallback_provider_id = str(
            self.config.get("summary_fallback_provider_id", "")
        ).strip()
        if configured_provider_id:
            provider_ids.append(configured_provider_id)
            if fallback_provider_id:
                provider_ids.append(fallback_provider_id)
            return list(dict.fromkeys(provider_ids))

        for session in [preferred_session, fallback_session]:
            if not session:
                continue
            try:
                current_provider_id = await self.context.get_current_chat_provider_id(session)
                if current_provider_id:
                    provider_ids.append(str(current_provider_id).strip())
                    break
            except Exception:  # noqa: BLE001
                continue
        if fallback_provider_id:
            provider_ids.append(fallback_provider_id)
        return list(dict.fromkeys(provider_id for provider_id in provider_ids if provider_id))

    async def _fetch_reddit_topics(self, profile: InterestProfile) -> list[ForumTopic]:
        if not profile.reddit_subreddits:
            return []
        client = RedditClient(
            timeout_seconds=self._timeout_seconds(),
            user_agent=self._user_agent(),
            retries=self._request_retries(),
            proxy_url=self._proxy_url(),
            request_backend=self._request_backend(),
            oauth_client_id=self._reddit_oauth_client_id(),
            oauth_client_secret=self._reddit_oauth_client_secret(),
            oauth_device_id=self._reddit_oauth_device_id(),
        )
        try:
            return await client.fetch_posts(
                subreddits=profile.reddit_subreddits,
                listing=profile.reddit_listing,
                time_filter=profile.reddit_time_filter,
                limit_per_subreddit=profile.reddit_limit_per_subreddit,
                min_score=profile.reddit_min_score,
                min_comments=profile.reddit_min_comments,
                include_over_18=profile.reddit_include_over_18,
            )
        finally:
            await client.aclose()

    def _render_digest_messages(
        self,
        profile: InterestProfile,
        digests: list[DigestTopic],
        scanned_count: int,
    ) -> list[MessageChain]:
        if not digests:
            return []
        emoji_enabled = self._message_emoji_enabled()
        chains: list[MessageChain] = []
        for item in digests:
            chain = MessageChain()
            comments_title = "💬 评论补充" if emoji_enabled else "评论补充"
            if emoji_enabled:
                section = "\n".join(
                    [
                        f"📌 {item.topic.title}",
                        f"📝 现状: {item.summary.summary}",
                        f"{comments_title}: {item.summary.comments}",
                        f"链接: {item.topic.url}",
                    ]
                )
            else:
                section = "\n".join(
                    [
                        item.topic.title,
                        f"现状: {item.summary.summary}",
                        f"{comments_title}: {item.summary.comments}",
                        f"链接: {item.topic.url}",
                    ]
                )
            chain.message(section)
            chains.append(chain)
        return chains

    def _render_roundup_messages(
        self,
        *,
        profile: InterestProfile,
        items: list[RoundupItem],
        window_hours: int,
        scanned_count: int,
        source: str,
    ) -> list[MessageChain]:
        if not items:
            return []
        emoji_enabled = self._message_emoji_enabled()
        header = (
            f"🧭 最近 {window_hours} 小时 Linux.do 情报摘要"
            if emoji_enabled
            else f"最近 {window_hours} 小时 Linux.do 情报摘要"
        )
        scan_line = f"扫描新帖: {scanned_count} 条"
        if source in {"rss_only", "rss_fallback"}:
            scan_line += f"（RSS 数据源，最多约 30 条；配置上限 {profile.bulk_max_scan_topics} 条）"
        else:
            scan_line += f"（配置上限 {profile.bulk_max_scan_topics} 条）"
        lines = [header, scan_line, ""]
        for index, item in enumerate(items, start=1):
            prefix = self._interest_level_emoji(item.score) + " " if emoji_enabled else ""
            lines.extend(
                [
                    f"{index}. {prefix}{item.title}",
                    item.summary,
                    "",
                ]
            )
        chain = MessageChain()
        chain.message("\n".join(lines).rstrip())
        return [chain]

    async def _fetch_roundup_details(
        self,
        client: LinuxDoClient,
        topics: list[ForumTopic],
        *,
        comment_limit: int,
    ) -> list[ForumTopic]:
        semaphore = asyncio.Semaphore(6)

        async def fetch(topic: ForumTopic) -> ForumTopic:
            async with semaphore:
                try:
                    return await client.fetch_topic_detail(
                        topic,
                        comment_limit=comment_limit,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "linuxdo roundup topic detail unavailable topic_id=%s error=%s",
                        topic.id,
                        exc,
                    )
                    return topic

        return await asyncio.gather(*(fetch(topic) for topic in topics))

    async def _summarize_roundup_topics(
        self,
        *,
        topics: list[ForumTopic],
        profile: InterestProfile,
        topic_scores: dict[int, tuple[int, list[str]]],
        provider_ids: list[str],
    ) -> list[DigestTopic]:
        semaphore = asyncio.Semaphore(3)

        async def summarize(topic: ForumTopic) -> DigestTopic:
            async with semaphore:
                score, reasons = topic_scores.get(topic.id, (60, []))
                summary = await self.summarizer.summarize(
                    topic=topic,
                    profile=profile,
                    provider_ids=provider_ids,
                    timeout_seconds=self._summary_timeout_seconds(),
                    debug_enabled=self._debug_enabled(),
                )
                return DigestTopic(
                    topic=topic,
                    heat_score=heat_score(topic),
                    score=score,
                    reasons=reasons,
                    summary=summary,
                )

        digests = await asyncio.gather(*(summarize(topic) for topic in topics))
        return sorted(
            digests,
            key=lambda item: (
                item.score,
                item.heat_score,
                self._topic_created_time(item.topic).timestamp(),
            ),
            reverse=True,
        )

    @staticmethod
    def _pages_for_scan(max_scan_topics: int) -> int:
        return max(1, min(20, (max(1, max_scan_topics) + 29) // 30))

    @staticmethod
    def _filter_topics_by_window(
        topics: list[ForumTopic],
        *,
        window_start: datetime,
        window_end: datetime,
    ) -> list[ForumTopic]:
        filtered: list[ForumTopic] = []
        for topic in topics:
            activity = topic.activity_time
            if window_start < activity <= window_end:
                filtered.append(topic)
        return filtered

    @classmethod
    def _filter_topics_by_created_window(
        cls,
        topics: list[ForumTopic],
        *,
        window_start: datetime,
        window_end: datetime,
    ) -> list[ForumTopic]:
        filtered: list[ForumTopic] = []
        for topic in topics:
            created = cls._topic_created_time(topic)
            if window_start < created <= window_end:
                filtered.append(topic)
        return filtered

    @staticmethod
    def _topic_created_time(topic: ForumTopic) -> datetime:
        return parse_dt(topic.created_at) or topic.activity_time

    @staticmethod
    def _interest_level_label(score: int) -> str:
        if score >= 75:
            return "高"
        if score >= 55:
            return "中"
        return "低"

    @staticmethod
    def _interest_level_emoji(score: int) -> str:
        if score >= 75:
            return "🔴"
        if score >= 55:
            return "🟠"
        return "🟡"

    def _profiles(self) -> list[InterestProfile]:
        profiles = parse_profiles(self.config)
        raw_profiles = self.config.get("profiles", []) or []
        parsed: list[InterestProfile] = []
        for profile in profiles:
            raw = self._profile_entry(profile.name, raw_profiles=raw_profiles)
            if raw:
                profile = apply_profile_terms(profile, raw)
                if not profile.sources:
                    profile.sources = (
                        ["linuxdo", "reddit"]
                        if bool(self.config.get("enable_reddit", False))
                        else ["linuxdo"]
                    )
                parsed.append(profile)
        return parsed

    def _resolve_profile(
        self,
        profile_name: str | None,
        current_session: str | None,
    ) -> InterestProfile | None:
        profiles = self._profiles()
        if profile_name:
            lowered = profile_name.casefold()
            for profile in profiles:
                if profile.name.casefold() == lowered:
                    return profile
            return None
        if current_session:
            for profile in profiles:
                if current_session in profile.target_sessions:
                    return profile
        return profiles[0] if profiles else None

    def _resolve_event_profile(
        self,
        profile_name: str | None,
        current_session: str | None,
        *,
        command: str,
    ) -> tuple[InterestProfile | None, str]:
        if profile_name:
            profile = self._resolve_profile(profile_name, current_session)
            if profile:
                return profile, ""
            return None, f"未找到画像: {profile_name}"

        profiles = self._profiles()
        matches = [
            profile
            for profile in profiles
            if current_session and current_session in profile.target_sessions
        ]
        if len(matches) == 1:
            return matches[0], ""
        if len(matches) > 1:
            names = ", ".join(profile.name for profile in matches)
            return (
                None,
                f"当前会话同时绑定了多个画像: {names}。请使用 /linuxdo {command} <画像名> 明确指定。",
            )
        return profiles[0] if profiles else None, ""

    def _resolve_roundup_args(
        self,
        arg1: str | None,
        arg2: str | None,
        current_session: str | None,
        *,
        command: str,
    ) -> tuple[InterestProfile | None, int, str]:
        profile_name = ""
        hours: int | None = None
        for raw in [arg1, arg2]:
            value = str(raw or "").strip()
            if not value:
                continue
            parsed_hours = self._parse_hours_arg(value)
            if parsed_hours is not None:
                hours = parsed_hours
            elif not profile_name:
                profile_name = value
        profile, note = self._resolve_event_profile(
            profile_name or None,
            current_session,
            command=command,
        )
        if not profile:
            return None, max(1, hours or 1), note
        return profile, max(1, min(168, hours or profile.bulk_window_hours)), note

    @staticmethod
    def _parse_hours_arg(value: str) -> int | None:
        text = value.strip().lower().removesuffix("小时").removesuffix("h")
        if not text.isdigit():
            return None
        return int(text)

    def _profile_entry(
        self,
        profile_name: str,
        *,
        raw_profiles: Iterable[dict] | None = None,
    ) -> dict | None:
        raw_profiles = list(raw_profiles if raw_profiles is not None else (self.config.get("profiles", []) or []))
        lowered = profile_name.casefold()
        for item in raw_profiles:
            if str(item.get("name", "")).strip().casefold() == lowered:
                return item
        return None

    @staticmethod
    def _entry_target_sessions(entry: dict) -> list[str]:
        return parse_target_sessions(
            entry.get("target_sessions", ""),
            entry.get("target_session", ""),
        )

    @staticmethod
    def _set_entry_target_sessions(entry: dict, sessions: list[str]) -> None:
        normalized = list(dict.fromkeys(session.strip() for session in sessions if session.strip()))
        entry["target_sessions"] = "\n".join(normalized)
        entry["target_session"] = normalized[0] if normalized else ""

    @staticmethod
    def _merge_topics(*topic_groups: Iterable[ForumTopic]) -> list[ForumTopic]:
        merged: dict[int, ForumTopic] = {}
        for group in topic_groups:
            for topic in group:
                current = merged.get(topic.id)
                if not current or (topic.last_posted_at or "") > (current.last_posted_at or ""):
                    merged[topic.id] = topic
        return list(merged.values())

    @staticmethod
    def _profile_uses_source(profile: InterestProfile, source: str) -> bool:
        return source.casefold() in {item.casefold() for item in profile.sources}

    def _base_url(self) -> str:
        return str(self.config.get("base_url", "https://linux.do")).strip() or "https://linux.do"

    def _profile_job_signature(self) -> str:
        payload = {
            "profiles": self.config.get("profiles", []) or [],
            "timezone": self._timezone(),
        }
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)

    def _content_source_mode(self) -> str:
        value = str(self.config.get("content_source_mode", "auto")).strip().lower()
        if value not in {"auto", "rss_only", "json_only"}:
            return "auto"
        return value

    def _request_backend(self) -> str:
        value = str(self.config.get("request_backend", "auto")).strip().lower()
        if value in {"curl", "curl-cffi", "curl_cffi"}:
            return "curl_cffi"
        if value not in {"auto", "httpx", "curl_cffi"}:
            return "auto"
        return value

    def _user_agent(self) -> str:
        return str(
            self.config.get(
                "user_agent",
                "Mozilla/5.0 (compatible; AstrBot Linux.do Digest/0.1.0)",
            )
        ).strip()

    def _timezone(self) -> str:
        return str(self.config.get("timezone", "Asia/Shanghai")).strip() or "Asia/Shanghai"

    def _timeout_seconds(self) -> int:
        return max(5, int(self.config.get("request_timeout_seconds", 30) or 30))

    def _request_retries(self) -> int:
        return max(0, int(self.config.get("request_retries", 2) or 2))

    def _proxy_url(self) -> str:
        return str(self.config.get("proxy_url", "")).strip()

    def _cookie(self) -> str:
        return str(self.config.get("cookie", "")).strip()

    def _cookie_status(self) -> str:
        return "已配置" if self._cookie() else "未配置"

    def _cookie_diagnostic_hint(
        self,
        *,
        latest_source: str,
        latest_error: str,
        categories_error: str,
    ) -> str:
        json_403 = "HTTP 403" in latest_error or "HTTP 403" in categories_error
        if latest_source == "rss_fallback":
            if self._cookie():
                return "Linux.do JSON 接口已被 403 拒绝并回退到 RSS。当前 Cookie 可能已失效、未完整复制，或当前出口 IP 仍被 Cloudflare 拦截。"
            return "Linux.do JSON 接口已被 403 拒绝并回退到 RSS。建议先在 WebUI 填写 linux.do 浏览器 Cookie。"
        if json_403 and self._cookie():
            return "带 Cookie 访问 JSON 接口时仍出现 403。更像是 Cookie 已过期/不完整，或当前出口 IP 仍在风控里。"
        if json_403:
            return "JSON 接口已出现 403，而当前未配置 Cookie。"
        return ""

    def _build_empty_result_notes(
        self,
        *,
        profile: InterestProfile,
        merged_topics: list[ForumTopic],
        deduped_count: int,
        latest_source: str,
        latest_error: str,
        categories_error: str,
        reddit_error: str = "",
    ) -> list[str]:
        notes: list[str] = []
        cookie_hint = self._cookie_diagnostic_hint(
            latest_source=latest_source,
            latest_error=latest_error,
            categories_error=categories_error,
        )
        if cookie_hint:
            notes.append(cookie_hint)
        if reddit_error:
            notes.append(f"Reddit 抓取失败: {reddit_error}")

        if not merged_topics:
            notes.append("当前结算窗口内没有抓到落在这个时间范围的话题。")
            return list(dict.fromkeys(notes))

        category_matched = [topic for topic in merged_topics if topic_matches_categories(topic, profile)]
        if profile.categories and not category_matched:
            if categories_error and latest_source == "json":
                notes.append(
                    "你启用了分类筛选，但 categories.json 被拦截后，latest.json 里的帖子拿不到分类映射，所以分类条件当前会全部落空。"
                )
            else:
                notes.append("当前窗口里的帖子没有落在你配置的分类范围内。")

        threshold_topics = [topic for topic in category_matched if self._passes_heat_threshold(topic, profile)]
        if category_matched and not threshold_topics and (
            profile.min_views > 0 or profile.min_reply_count > 0
        ):
            if latest_source in {"rss_only", "rss_fallback"}:
                notes.append(
                    "当前实际使用的是 RSS 数据源，浏览量和评论数字段通常不完整，所以最低浏览量/最低评论数会把帖子全部过滤掉。"
                )
            else:
                notes.append("当前窗口里的帖子都没有达到你设置的最低浏览量或最低评论数门槛。")

        if deduped_count > 0 and not notes:
            notes.append("当前命中的帖子都已经推送过了。")

        if not notes:
            notes.append("这次窗口里虽然抓到了帖子，但在分类、热度门槛或去重后没有留下可推送内容。")
        return list(dict.fromkeys(notes))

    def _build_roundup_empty_notes(
        self,
        *,
        scanned_count: int,
        deduped_count: int,
        latest_source: str,
        latest_error: str,
        categories_error: str,
    ) -> list[str]:
        notes: list[str] = []
        cookie_hint = self._cookie_diagnostic_hint(
            latest_source=latest_source,
            latest_error=latest_error,
            categories_error=categories_error,
        )
        if cookie_hint:
            notes.append(cookie_hint)
        if scanned_count == 0:
            notes.append("当前时间窗口内没有抓到按发帖时间计算的新帖。")
            return notes
        if deduped_count > 0:
            notes.append(f"当前窗口里有 {deduped_count} 条新帖已经推送过。")
        notes.append("抓到了新帖，但在分类或排除词过滤后没有留下可汇总内容。")
        return list(dict.fromkeys(notes))

    @staticmethod
    def _passes_heat_threshold(topic: ForumTopic, profile: InterestProfile) -> bool:
        threshold_checks: list[bool] = []
        if profile.min_views > 0:
            threshold_checks.append(topic.views >= profile.min_views)
        if profile.min_reply_count > 0:
            threshold_checks.append(topic.reply_count >= profile.min_reply_count)
        if threshold_checks:
            return any(threshold_checks)
        return True

    @staticmethod
    def _passes_roundup_filters(topic: ForumTopic, profile: InterestProfile) -> bool:
        if profile.sources and normalize_text(topic.source) not in profile.sources:
            return False
        if not topic_matches_categories(topic, profile):
            return False
        title = normalize_text(topic.title)
        body = normalize_text(topic.searchable_text)
        return not any(
            term and (term in title or term in body)
            for term in profile.exclude_keywords
        )

    def _summary_timeout_seconds(self) -> int:
        return max(3, int(self.config.get("summary_timeout_seconds", 20) or 20))

    def _debug_enabled(self) -> bool:
        return bool(self.config.get("debug", False))

    def _message_emoji_enabled(self) -> bool:
        return bool(self.config.get("enable_message_emoji", True))

    def _latest_pages(self) -> int:
        return max(1, int(self.config.get("latest_pages", 2) or 2))

    def _reddit_oauth_client_id(self) -> str:
        return str(self.config.get("reddit_oauth_client_id", "") or "").strip()

    def _reddit_oauth_client_secret(self) -> str:
        return str(self.config.get("reddit_oauth_client_secret", "") or "").strip()

    def _reddit_oauth_device_id(self) -> str:
        return (
            str(
                self.config.get(
                    "reddit_oauth_device_id",
                    "DO_NOT_TRACK_THIS_DEVICE",
                )
                or "DO_NOT_TRACK_THIS_DEVICE"
            ).strip()
            or "DO_NOT_TRACK_THIS_DEVICE"
        )

    def _daily_top_limit(self) -> int:
        return max(1, int(self.config.get("daily_top_limit", 30) or 30))

    def _max_candidates_per_profile(self) -> int:
        return min(20, max(1, int(self.config.get("max_candidates_per_profile", 8) or 8)))

    def _history_size(self) -> int:
        return max(20, int(self.config.get("history_size", 300) or 300))

    def _job_reconcile_seconds(self) -> int:
        return max(15, int(self.config.get("job_reconcile_seconds", 60) or 60))

    @staticmethod
    def _utc_now() -> datetime:
        return datetime.now(timezone.utc)

    def _utc_now_iso(self) -> str:
        return self._utc_now().isoformat()

    def _log_debug(self, message: str, *args: object) -> None:
        if self._debug_enabled():
            logger.info(message, *args)
