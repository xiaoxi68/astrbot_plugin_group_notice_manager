from __future__ import annotations

from asyncio import Lock
from dataclasses import dataclass, field
from typing import Dict, Iterable, Optional, Set

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register


@dataclass
class PluginSettings:
    """轻量配置容器，集中管理插件行为开关。"""

    reply_text: str = "td"
    enable_owner_at_all: bool = True
    enable_group_notice: bool = True
    allow_admin_as_owner: bool = True
    group_whitelist: Set[str] = field(default_factory=set)

    @classmethod
    def from_config(cls, config: Optional[AstrBotConfig]) -> "PluginSettings":
        raw = dict(config or {})
        whitelist = raw.get("group_whitelist") or []
        text_value = (raw.get("reply_text") or "td").strip()
        reply_text = text_value if text_value else "td"
        return cls(
            reply_text=reply_text,
            enable_owner_at_all=bool(raw.get("enable_owner_at_all", True)),
            enable_group_notice=bool(raw.get("enable_group_notice", True)),
            allow_admin_as_owner=bool(raw.get("allow_admin_as_owner", True)),
            group_whitelist={str(item).strip() for item in whitelist if str(item).strip()},
        )

    def is_group_allowed(self, group_id: Optional[str]) -> bool:
        if not self.group_whitelist:
            return True
        if group_id is None:
            return False
        return str(group_id) in self.group_whitelist


@register(
    "group_notice_manager",
    "Codex Assistant",
    "群主@全体或发布群公告时自动回复预设文案",
    "0.2.0",
    "https://github.com/example/group_notice_manager",
)
class GroupNoticeManager(Star):
    """自动响应群广播行为（@全体、群公告）的 AstrBot 插件。"""

    def __init__(self, context: Context, config: Optional[AstrBotConfig] = None):
        super().__init__(context)
        self._config = config or AstrBotConfig({})
        self.settings = PluginSettings.from_config(self._config)
        self._latest_notice_by_group: Dict[str, str] = {}
        self._group_locks: Dict[str, Lock] = {}

    async def initialize(self) -> None:
        logger.info(
            "[group_notice_manager] initialized with settings: %s",
            self.settings,
        )

    # ------------------------------------------------------------------
    # 公共判定逻辑
    # ------------------------------------------------------------------
    def _is_authorized_sender(self, event: AstrMessageEvent) -> bool:
        role = (getattr(event, "role", "") or "").lower()
        if role in {"owner", "group_owner"}:
            return True
        if role == "admin" and self.settings.allow_admin_as_owner:
            return True
        if hasattr(event, "is_admin") and callable(event.is_admin):
            try:
                if event.is_admin() and self.settings.allow_admin_as_owner:
                    return True
            except (AttributeError, TypeError) as err:
                logger.debug("[group_notice_manager] event.is_admin() 调用失败", exc_info=True)
        if self._is_group_owner(event):
            return True
        return False


    def _is_group_owner(self, event: AstrMessageEvent) -> bool:
        group = self._fetch_group(event)
        if group is None:
            return False
        owner_id = self._extract_group_owner_id(group)
        if owner_id is None:
            return False
        return str(owner_id) == str(event.get_sender_id())

    def _fetch_group(self, event: AstrMessageEvent):
        try:
            return event.get_group()
        except TypeError:
            group_id = event.get_group_id()
            if not group_id:
                return None
            try:
                return event.get_group(group_id)
            except (TypeError, AttributeError) as err:
                logger.debug("[group_notice_manager] get_group with id failed", exc_info=True)
                return None
        except AttributeError as err:
            logger.debug("[group_notice_manager] get_group 获取群信息失败", exc_info=True)
            return None

    def _extract_group_owner_id(self, group) -> Optional[str]:
        owner_id = (
            getattr(group, "owner_id", None)
            or getattr(group, "owner", None)
            or getattr(group, "admin", None)
        )
        if isinstance(owner_id, dict):
            owner_id = owner_id.get("user_id") or owner_id.get("uin")
        if owner_id is None and hasattr(group, "get_owner"):
            try:
                owner = group.get_owner()
            except AttributeError as err:
                logger.debug("[group_notice_manager] group.get_owner() 失败", exc_info=True)
                owner = None
            if owner:
                owner_id = getattr(owner, "user_id", None)
        return owner_id

    def _contains_global_mention(
        self, message_chain: Iterable[object], fallback_text: str
    ) -> bool:
        for segment in message_chain:
            if isinstance(segment, Comp.At):
                qq_value = str(getattr(segment, "qq", "")).lower()
                if qq_value in {"all", "0"}:
                    return True
                flag = str(getattr(segment, "flag", "")).lower()
                if flag == "all":
                    return True
            segment_type = segment.__class__.__name__.lower()
            if segment_type in {"atall", "allat"}:
                return True
            target = str(getattr(segment, "target", "")).lower()
            if target == "all":
                return True
        text = fallback_text or ""
        if "@全体" in text or "@全体成员" in text:
            return True
        return False

    def _should_respond(self, event: AstrMessageEvent) -> bool:
        if not self.settings.reply_text:
            return False
        if event.get_sender_id() and event.get_sender_id() == event.get_self_id():
            return False
        group_id = event.get_group_id()
        if not self.settings.is_group_allowed(group_id):
            return False
        if not self._is_authorized_sender(event):
            return False
        chain = event.get_messages() or []
        triggered_by_at_all = (
            self.settings.enable_owner_at_all
            and self._contains_global_mention(chain, event.message_str)
        )
        if triggered_by_at_all:
            return True
        if self.settings.enable_group_notice and self._looks_like_group_notice(event):
            return True
        return False

    def _looks_like_group_notice(self, event: AstrMessageEvent) -> bool:
        raw_message = getattr(getattr(event, "message_obj", None), "raw_message", None)
        if self._is_group_notice_event(raw_message):
            return True
        if self._is_mannounce_message(event, raw_message):
            return True
        return False

    def _is_mannounce_message(self, event: AstrMessageEvent, raw_message=None) -> bool:
        def to_text_candidates() -> list[str]:
            candidates = []
            if isinstance(raw_message, str):
                candidates.append(raw_message)
            elif isinstance(raw_message, dict):
                try:
                    candidates.append(str(raw_message))
                except (TypeError, ValueError):
                    pass
            msg_str = event.message_str or ""
            if msg_str:
                candidates.append(msg_str)
            try:
                chain = event.get_messages() or []
            except (AttributeError, TypeError):
                chain = []
            for segment in chain:
                segment_repr = repr(segment)
                if segment_repr:
                    candidates.append(segment_repr)
                segment_dict = getattr(segment, "__dict__", {})
                for value in segment_dict.values():
                    if isinstance(value, str):
                        candidates.append(value)
            return candidates

        for text in to_text_candidates():
            lower = text.lower()
            if "群公告" in lower or "[群公告" in lower:
                if "com.tencent.mannounce" in lower or "\"mannounce\"" in lower:
                    return True
        return False

    def _is_group_notice_event(self, raw_message) -> bool:
        if not isinstance(raw_message, dict):
            return False
        if raw_message.get("post_type") != "notice":
            return False
        notice_type = str(
            raw_message.get("notice_type")
            or raw_message.get("sub_type")
            or raw_message.get("event")
            or ""
        ).lower()
        if any(
            key in notice_type
            for key in ("group_bulletin", "group_notice", "bulletin", "announce")
        ):
            return True
        return False

    # ------------------------------------------------------------------
    # Napcat 客户端互动
    # ------------------------------------------------------------------
    def _get_aiocqhttp_client(self):
        try:
            platform = self.context.get_platform(filter.PlatformAdapterType.AIOCQHTTP)
        except Exception:
            logger.debug("[group_notice_manager] get_platform failed", exc_info=True)
            return None
        if not platform:
            return None
        getter = getattr(platform, "get_client", None)
        if callable(getter):
            try:
                return getter()
            except Exception:
                logger.debug("[group_notice_manager] platform.get_client failed", exc_info=True)
                return None
        return getattr(platform, "client", None)

    async def _call_action(self, client, action: str, **payload):
        try:
            return await client.api.call_action(action, **payload)
        except Exception as exc:
            if not action.startswith("_"):
                alt_action = f"_{action}"
                try:
                    return await client.api.call_action(alt_action, **payload)
                except Exception as alt_exc:
                    logger.debug(
                        "[group_notice_manager] call_action %s/%s failed",
                        action,
                        alt_action,
                        exc_info=True,
                    )
                    raise alt_exc
            logger.debug(
                "[group_notice_manager] call_action %s failed",
                action,
                exc_info=True,
            )
            raise exc

    def _extract_notice_list(self, payload) -> list:
        if isinstance(payload, dict):
            data = payload.get("data", payload)
        elif hasattr(payload, "data"):
            data = getattr(payload, "data")
        else:
            data = payload
        if isinstance(data, dict):
            return list(data.values())
        if isinstance(data, (list, tuple, set)):
            return list(data)
        logger.debug(
            "[group_notice_manager] unexpected notice payload type: %s",
            type(data),
        )
        return []

    async def _process_group_notice(self, group_id: str) -> None:
        if not self.settings.enable_group_notice:
            return
        if not self.settings.is_group_allowed(group_id):
            return
        client = self._get_aiocqhttp_client()
        if client is None:
            logger.debug("[group_notice_manager] no aiocqhttp client, skip notice processing")
            return
        try:
            result = await self._call_action(
                client,
                "_get_group_notice",
                group_id=self._convert_group_id(group_id),
            )
        except Exception:
            logger.error(
                "[group_notice_manager] _get_group_notice failed for %s",
                group_id,
                exc_info=True,
            )
            return

        notices = self._extract_notice_list(result)
        if not notices:
            logger.debug(
                "[group_notice_manager] no notices returned for group %s",
                group_id,
            )
            return
        notices.sort(key=lambda item: item.get("publish_time", 0), reverse=True)
        latest = notices[0]
        notice_id = str(latest.get("notice_id") or latest.get("id") or latest.get("fid") or "").strip()
        if not notice_id:
            logger.debug(
                "[group_notice_manager] notice without id ignored for group %s",
                group_id,
            )
            return

        lock = self._group_locks.get(group_id)
        if lock is None:
            lock = Lock()
            self._group_locks[group_id] = lock
        async with lock:
            previous = self._latest_notice_by_group.get(group_id)
            if previous == notice_id:
                return
            self._latest_notice_by_group[group_id] = notice_id
            await self._send_notice_reply(client, group_id)

    async def _send_notice_reply(self, client, group_id: str) -> None:
        if not self.settings.reply_text:
            return
        try:
            await self._call_action(
                client,
                "send_group_msg",
                group_id=self._convert_group_id(group_id),
                message=self.settings.reply_text,
            )
            logger.info(
                "[group_notice_manager] notice detected, reply sent to group %s",
                group_id,
            )
        except Exception:
            logger.error(
                "[group_notice_manager] failed to send reply for group %s",
                group_id,
                exc_info=True,
            )

    @staticmethod
    def _convert_group_id(group_id: str):
        if isinstance(group_id, int):
            return group_id
        group_str = str(group_id)
        return int(group_str) if group_str.isdigit() else group_str

    # ------------------------------------------------------------------
    # 事件处理入口
    # ------------------------------------------------------------------
    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def handle_group_broadcast(self, event: AstrMessageEvent):
        try:
            raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
            if self._is_group_notice_event(raw):
                group_id = (
                    raw.get("group_id")
                    or raw.get("group")
                    or event.get_group_id()
                )
                if group_id:
                    await self._process_group_notice(str(group_id))
                return

            if self._is_mannounce_message(event, raw):
                group_id = event.get_group_id()
                if group_id:
                    await self._process_group_notice(str(group_id))
                return

            if not self._should_respond(event):
                return
            logger.info(
                "[group_notice_manager] triggered in group %s by %s",
                event.get_group_id(),
                event.get_sender_id(),
            )
            yield event.plain_result(self.settings.reply_text)
        except Exception as exc:
            logger.error("[group_notice_manager] handle group message error: %s", exc, exc_info=True)

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def handle_notice_event(self, event: AstrMessageEvent):
        raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
        if not self._is_group_notice_event(raw):
            return
        group_id = (
            raw.get("group_id")
            or raw.get("group")
            or event.get_group_id()
        )
        if group_id is None:
            return
        notice_id = raw.get("notice_id") or raw.get("id") or raw.get("fid")
        if notice_id:
            cached = self._latest_notice_by_group.get(str(group_id))
            if cached == str(notice_id):
                return
        await self._process_group_notice(str(group_id))

    @filter.command("group_notice_manager.reload")
    async def reload_settings(self, event: AstrMessageEvent):
        if not self._is_authorized_sender(event):
            return
        self.settings = PluginSettings.from_config(self._config)
        yield event.plain_result("配置已重载：" + str(self.settings))

    async def terminate(self) -> None:
        logger.info("[group_notice_manager] terminate called")
