from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any

from app.config import Settings
from app.core.feishu import FeishuGateway
from app.core.models import (
    CardActionEvent,
    CardActionResult,
    IncomingMessage,
    NotifyPayload,
)
from app.core.nas_tools import append_note_daily, append_note_memo
from app.core.ops_monitor import OPS_CARD_ACTIONS, OpsMonitor
from app.plugins.agent.cards import (
    build_action_result_card,
    build_agent_reply_card,
    build_agent_status_card,
    build_agent_thinking_card,
)
from app.plugins.agent.profiles import AgentProfile, ProfileStore
from app.plugins.agent.runner import DualCLIRunner
from app.plugins.agent.safety import (
    NasActionProposal,
    execute_confirmed_action,
    extract_action_proposals,
    get_high_risk_warning,
    validate_action,
)
from app.storage import HubStorage

logger = logging.getLogger(__name__)

AGENT_CARD_ACTIONS = {
    "agent_confirm_action",
    "agent_cancel_action",
    "agent_switch_profile",
    "agent_new_session",
} | OPS_CARD_ACTIONS

EXPLICIT_EXACT_CMDS = {"/ai", "/agent", "/new", "/stop", "/engine", "/profile", "/ops", "/memo", "/daily"}
EXPLICIT_PREFIX_CMDS = (
    "/ai ",
    "/agent ",
    "/ask ",
    "/ops ",
    "/engine ",
    "/profile ",
    "/memo ",
    "/daily ",
    "记一下 ",
    "记一下：",
    "记一下:",
    "随手记 ",
    "随手记：",
    "随手记:",
    "日记 ",
    "日记：",
    "日记:",
)


class AgentPlugin:
    """
    NAS 双引擎 CLI 助手插件（Codex CLI + Claude Code）：
    - 复用现有 nas-hub 飞书机器人（支持 /bind agent 话题、私聊直聊、全局 /ai /ops /memo /daily 指令）；
    - 按需拉起 CLI 子进程，闲置 0 内存，按会话持久化 session_id；
    - 分级安全模式：只读巡检与 /note 读写直出，/video 清理与容器写操作生成飞书确认卡片。
    """

    name = "agent"
    channel = "agent"

    def __init__(
        self,
        settings: Settings,
        storage: HubStorage,
        feishu: FeishuGateway,
        *,
        profile_store: ProfileStore | None = None,
        runner: DualCLIRunner | None = None,
        ops_monitor: OpsMonitor | None = None,
    ) -> None:
        self.settings = settings
        self.storage = storage
        self.feishu = feishu
        self.profiles = profile_store or ProfileStore(
            settings.agent_profiles_path,
            storage,
            default_profile_override=settings.agent_default_profile,
            cli_path=settings.cli_path,
        )
        self.runner = runner or DualCLIRunner(settings)
        self.ops_monitor = ops_monitor
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    @staticmethod
    def _session_key(chat_id: str, root_id: str) -> str:
        return f"{chat_id.strip()}::{root_id.strip()}"

    def _spawn(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def can_handle_message(self, msg: IncomingMessage, bound_channel: str | None) -> bool:
        if not self.settings.agent_enabled:
            return False
        text = msg.text.strip()
        if not text:
            return False
        low = text.lower()
        if low in EXPLICIT_EXACT_CMDS or any(low.startswith(p) for p in EXPLICIT_PREFIX_CMDS):
            return True
        if bound_channel == self.channel:
            return True
        # 未绑定频道的私聊或 @机器人，兜底进入 AI 对话（影视指令已被 MediaPlugin 优先接管）
        if bound_channel is None and (msg.chat_type == "p2p" or msg.is_at_bot):
            return True
        return False

    async def handle_message(self, msg: IncomingMessage, bound_channel: str | None) -> bool:
        text = msg.text.strip()
        low = text.lower()
        reply_mid = msg.message_id if msg.chat_type == "group" else ""
        sess_key = self._session_key(msg.chat_id, msg.root_id)

        # 1. /new：清空当前会话的多轮记忆
        if low == "/new":
            cleared = self.storage.clear_agent_session(sess_key)
            tip = "✅ 已清空当前会话的 AI 对话记忆，下条消息将开启全新对话。" if cleared else "当前会话已是新对话状态。"
            await self.feishu.send_text(msg.chat_id, tip, root_id=msg.root_id, reply_to_message_id=reply_mid)
            return True

        # 2. /stop：中止当前会话正在运行的 CLI 子进程
        if low == "/stop":
            stopped = await self.runner.cancel(sess_key)
            tip = "🛑 已中止当前会话正在运行的 AI 任务。" if stopped else "当前会话没有正在运行的 AI 任务。"
            await self.feishu.send_text(msg.chat_id, tip, root_id=msg.root_id, reply_to_message_id=reply_mid)
            return True

        # 3. /ai 或 /agent 状态面板与渠道切换
        if low in {"/ai", "/ai status", "/ai list", "/agent", "/agent status", "/profile", "/engine"}:
            await self._send_status_card(msg.chat_id, msg.root_id, reply_mid)
            return True

        if low.startswith("/ai use ") or low.startswith("/profile "):
            target = text.split(None, 2)[-1].strip() if low.startswith("/ai use ") else text.split(None, 1)[1].strip()
            return await self._handle_switch_profile(msg, target, reply_mid)

        if low.startswith("/engine "):
            eng = text.split(None, 1)[1].strip().lower()
            prof = self.profiles.find_profile_for_engine(eng)
            if not prof:
                await self.feishu.send_text(
                    msg.chat_id,
                    f"未找到引擎 `{eng}` 对应的渠道（支持 `claude` / `codex`）。发 `/ai` 查看所有渠道。",
                    root_id=msg.root_id,
                    reply_to_message_id=reply_mid,
                )
                return True
            self.profiles.set_active_profile(prof.name)
            self.storage.clear_agent_session(sess_key)
            await self.feishu.send_text(
                msg.chat_id,
                f"✅ 已切换引擎为 **`{prof.engine}`**（渠道 `{prof.name}`，模型 `{prof.model or '默认'}`），并已重置当前对话。",
                root_id=msg.root_id,
                reply_to_message_id=reply_mid,
            )
            return True

        # 3.5 零 Token 随手记 / 日记 / 运维快捷指令
        memo_prefixes = ("/memo ", "记一下 ", "记一下：", "记一下:", "随手记 ", "随手记：", "随手记:")
        if low == "/memo":
            await self.feishu.send_text(
                msg.chat_id,
                "用法：`/memo 要记录的想法或链接`（或直接发 `记一下 xxx` / `随手记 xxx`），将免确认归档至 Obsidian `nas-vault/Inbox/YYYY-MM.md`。",
                root_id=msg.root_id,
                reply_to_message_id=reply_mid,
            )
            return True
        for mp in memo_prefixes:
            if low.startswith(mp):
                body = text[len(mp) :].strip()
                if body:
                    try:
                        info = await asyncio.to_thread(
                            append_note_memo,
                            Path(self.settings.agent_note_root),
                            body,
                            uid=self.settings.agent_file_uid,
                            gid=self.settings.agent_file_gid,
                        )
                        self.storage.add_audit_log(
                            source="feishu_note",
                            actor=msg.sender_open_id,
                            action="note_memo",
                            target=info["rel_path"],
                            status="ok",
                            summary=body[:140],
                        )
                        await self.feishu.send_text(
                            msg.chat_id,
                            f"📝 已归档随手记至 **`{info['rel_path']}`**（{info['time']}）",
                            root_id=msg.root_id,
                            reply_to_message_id=reply_mid,
                        )
                    except Exception as exc:
                        await self.feishu.send_text(
                            msg.chat_id,
                            f"❌ 写入随手记失败：{exc}",
                            root_id=msg.root_id,
                            reply_to_message_id=reply_mid,
                        )
                    return True

        daily_prefixes = ("/daily ", "日记 ", "日记：", "日记:")
        if low == "/daily":
            await self.feishu.send_text(
                msg.chat_id,
                "用法：`/daily 今日事项`（或直接发 `日记 xxx`），将免确认追加到 `nas-vault/日记/YYYY-MM-DD.md`。",
                root_id=msg.root_id,
                reply_to_message_id=reply_mid,
            )
            return True
        for dp in daily_prefixes:
            if low.startswith(dp):
                body = text[len(dp) :].strip()
                if body:
                    try:
                        info = await asyncio.to_thread(
                            append_note_daily,
                            Path(self.settings.agent_note_root),
                            body,
                            uid=self.settings.agent_file_uid,
                            gid=self.settings.agent_file_gid,
                        )
                        self.storage.add_audit_log(
                            source="feishu_note",
                            actor=msg.sender_open_id,
                            action="note_daily",
                            target=info["rel_path"],
                            status="ok",
                            summary=body[:140],
                        )
                        await self.feishu.send_text(
                            msg.chat_id,
                            f"📓 已追加到今日日记 **`{info['rel_path']}`**",
                            root_id=msg.root_id,
                            reply_to_message_id=reply_mid,
                        )
                    except Exception as exc:
                        await self.feishu.send_text(
                            msg.chat_id,
                            f"❌ 写入日记失败：{exc}",
                            root_id=msg.root_id,
                            reply_to_message_id=reply_mid,
                        )
                    return True

        if self.ops_monitor is not None and low in {"/ops check", "/ops brief", "/ops backup"}:
            sub = low.split()[1]
            if sub == "check":
                res = await self.ops_monitor.run_watchdog_tick(force_notify=True)
                abn = (res.get("containers") or {}).get("abnormal") or []
                warns = (res.get("storage") or {}).get("warnings") or []
                summary = (
                    f"🔍 巡检完成：异常容器 {len(abn)} 个（{', '.join(abn) if abn else '无'}）"
                    f" · 存储提醒 {len(warns)} 条"
                )
                await self.feishu.send_text(msg.chat_id, summary, root_id=msg.root_id, reply_to_message_id=reply_mid)
                return True
            if sub == "brief":
                res = await self.ops_monitor.run_daily_brief(manual=True)
                tip = f"☀️ 已触发每日简报（推送 {res.get('sent', 0)} 个目标" + (f"，同步写入 `{res['note_path']}`" if res.get("note_path") else "") + "）"
                await self.feishu.send_text(msg.chat_id, tip, root_id=msg.root_id, reply_to_message_id=reply_mid)
                return True
            if sub == "backup":
                res = await self.ops_monitor.run_backup_once(manual=True, notify=True)
                tip = (
                    f"🛡️ 跨盘备份完成：`{res.get('name')}`（{res.get('size_str')}）"
                    if res.get("success")
                    else f"❌ 备份失败：{res.get('error')}"
                )
                await self.feishu.send_text(msg.chat_id, tip, root_id=msg.root_id, reply_to_message_id=reply_mid)
                return True

        # 4. 提取实际对话内容
        prompt = text
        for prefix in ("/ai ", "/agent ", "/ask ", "/ops "):
            if low.startswith(prefix):
                prompt = text[len(prefix) :].strip()
                break
        if not prompt:
            await self._send_status_card(msg.chat_id, msg.root_id, reply_mid)
            return True

        # 5. 检查当前渠道与并发占用
        profile = self.profiles.get_active_profile()
        if not profile:
            await self.feishu.send_text(
                msg.chat_id,
                f"未找到可用的 AI 渠道配置，请检查 `{self.settings.agent_profiles_path}`。",
                root_id=msg.root_id,
                reply_to_message_id=reply_mid,
            )
            return True

        if self.runner.is_running(sess_key):
            await self.feishu.send_text(
                msg.chat_id,
                "⏳ 当前会话上一轮 AI 仍在处理中，请稍候或发送 `/stop` 中止后再发新消息。",
                root_id=msg.root_id,
                reply_to_message_id=reply_mid,
            )
            return True

        thinking_card = build_agent_thinking_card(profile=profile)
        card_msg_id = await self.feishu.send_card(
            msg.chat_id,
            thinking_card,
            root_id=msg.root_id,
            reply_to_message_id=reply_mid,
        )

        self._spawn(
            self._run_cli_turn(
                chat_id=msg.chat_id,
                root_id=msg.root_id,
                reply_mid=reply_mid,
                card_msg_id=card_msg_id,
                sess_key=sess_key,
                profile=profile,
                prompt=prompt,
            )
        )
        return True

    def _build_status_card_for_session(self, sess_key: str) -> dict[str, Any]:
        all_profiles = self.profiles.list_profiles()
        visible = self.profiles.list_feishu_profiles()
        active = self.profiles.get_active_profile()
        if active and not active.is_selectable_in_feishu(self.settings.cli_path):
            active = visible[0] if visible else None
        return build_agent_status_card(
            active=active,
            profiles=visible,
            binaries=self.runner.check_binaries(),
            session_info=self.storage.get_agent_session(sess_key),
            config_path=str(self.settings.agent_profiles_path),
            total_profiles_count=len(all_profiles),
        )

    async def _send_status_card(self, chat_id: str, root_id: str, reply_mid: str) -> None:
        sess_key = self._session_key(chat_id, root_id)
        card = self._build_status_card_for_session(sess_key)
        await self.feishu.send_card(chat_id, card, root_id=root_id, reply_to_message_id=reply_mid)

    async def _handle_switch_profile(self, msg: IncomingMessage, target: str, reply_mid: str) -> bool:
        prof = self.profiles.get_profile(target)
        if not prof:
            names = ", ".join(f"`{p.name}`" for p in self.profiles.list_feishu_profiles())
            await self.feishu.send_text(
                msg.chat_id,
                f"未找到渠道 `{target}`。当前可用渠道：{names or '（空，请在 Web 控制台配置）'}",
                root_id=msg.root_id,
                reply_to_message_id=reply_mid,
            )
            return True
        if not prof.is_selectable_in_feishu(self.settings.cli_path):
            await self.feishu.send_text(
                msg.chat_id,
                f"⚠️ 渠道 `{prof.name}` 当前未启用或尚未填写真实 Key，请先在 NAS Hub Web 控制台启用并保存配置。",
                root_id=msg.root_id,
                reply_to_message_id=reply_mid,
            )
            return True
        self.profiles.set_active_profile(prof.name)
        self.storage.clear_agent_session(self._session_key(msg.chat_id, msg.root_id))
        await self.feishu.send_text(
            msg.chat_id,
            f"✅ 已切换渠道为 **`{prof.name}`**（自动匹配引擎 **`{prof.engine}`** · 模型 `{prof.model or '默认'}` · "
            f"{'走 Clash 7890' if prof.use_proxy else '直连'} · {prof.test_status_badge}），并已重置当前对话。",
            root_id=msg.root_id,
            reply_to_message_id=reply_mid,
        )
        return True

    async def _run_cli_turn(
        self,
        *,
        chat_id: str,
        root_id: str,
        reply_mid: str,
        card_msg_id: str,
        sess_key: str,
        profile: AgentProfile,
        prompt: str,
    ) -> None:
        existing = self.storage.get_agent_session(sess_key)
        resume_id = ""
        if existing and existing.get("engine") == profile.engine and existing.get("profile") == profile.name:
            resume_id = existing.get("session_id", "")

        async def _on_progress(stage: str, cmd_count: int, elapsed: float) -> None:
            if not card_msg_id:
                return
            await self.feishu.update_card(
                card_msg_id,
                build_agent_thinking_card(
                    profile=profile,
                    stage=stage,
                    cmd_count=cmd_count,
                    elapsed_seconds=elapsed,
                ),
            )

        res = await self.runner.run(
            run_key=sess_key,
            profile=profile,
            prompt=prompt,
            session_id=resume_id,
            on_progress=_on_progress,
        )

        if res.success and res.session_id:
            self.storage.save_agent_session(
                sess_key,
                engine=res.engine,
                profile=res.profile,
                session_id=res.session_id,
            )

        clean_text, proposals = extract_action_proposals(res.reply_text)
        proposal: NasActionProposal | None = proposals[0] if proposals else None
        proposal_preview = ""
        proposal_error = ""
        confirm_token = ""
        high_risk_warning = ""

        if proposal is not None:
            ok, preview_or_err, _, _ = validate_action(
                proposal,
                docker_root=Path(self.settings.agent_docker_root),
                video_root=Path(self.settings.agent_video_root),
                note_root=Path(self.settings.agent_note_root),
                protected_services=self.settings.protected_service_set,
            )
            if ok:
                proposal_preview = preview_or_err
                high_risk_warning = get_high_risk_warning(
                    proposal, self.settings.protected_service_set
                )
                confirm_token = self.storage.create_session(
                    self.name,
                    {
                        "proposal": proposal.to_dict(),
                        "preview": proposal_preview,
                    },
                    ttl_seconds=1800,
                )
            else:
                proposal_error = preview_or_err

        final_card = build_agent_reply_card(
            reply_text=clean_text or res.reply_text,
            engine=res.engine,
            profile=res.profile,
            model_used=res.model_used,
            elapsed_seconds=res.elapsed_seconds,
            cmd_count=res.cmd_count,
            success=res.success,
            proposal=proposal,
            proposal_preview=proposal_preview,
            proposal_error=proposal_error,
            confirm_token=confirm_token,
            high_risk_warning=high_risk_warning,
        )

        self.storage.add_audit_log(
            source="feishu_ai",
            action=f"{res.engine}:{res.profile}",
            target=res.model_used or profile.model or res.profile,
            status="ok" if res.success else "error",
            summary=f"问：{prompt[:120]}（执行 {res.cmd_count} 条命令）",
            duration_ms=int((res.elapsed_seconds or 0.0) * 1000),
        )

        if card_msg_id:
            updated = await self.feishu.update_card(card_msg_id, final_card)
            if updated:
                return
        await self.feishu.send_card(chat_id, final_card, root_id=root_id, reply_to_message_id=reply_mid)

    def can_handle_card_action(self, event: CardActionEvent) -> bool:
        action = str((event.value or {}).get("action") or "")
        return action in AGENT_CARD_ACTIONS

    async def handle_card_action(self, event: CardActionEvent) -> CardActionResult:
        val = event.value or {}
        action = str(val.get("action") or "")
        if action in OPS_CARD_ACTIONS and self.ops_monitor is not None:
            return await self.ops_monitor.handle_card_action(event)

        sess_key = self._session_key(event.chat_id, event.root_id)

        if action == "agent_switch_profile":
            target = str(val.get("profile") or "").strip()
            prof = self.profiles.get_profile(target)
            if not prof or not prof.is_selectable_in_feishu(self.settings.cli_path):
                return CardActionResult(toast=f"渠道 {target} 不可用或已停用", toast_type="error")
            self.profiles.set_active_profile(prof.name)
            self.storage.clear_agent_session(sess_key)
            card = self._build_status_card_for_session(sess_key)
            return CardActionResult(
                toast=f"已切换至 {prof.name}（{prof.engine}）",
                toast_type="success",
                updated_card=card,
            )

        if action == "agent_new_session":
            self.storage.clear_agent_session(sess_key)
            card = self._build_status_card_for_session(sess_key)
            return CardActionResult(toast="已重置当前对话记忆", toast_type="success", updated_card=card)

        if action in {"agent_confirm_action", "agent_cancel_action"}:
            token = str(val.get("token") or "").strip()
            sess = self.storage.get_session(token)
            if not sess or not isinstance(sess.get("proposal"), dict):
                return CardActionResult(toast="该操作提案已过期，请重新发起", toast_type="warning")

            proposal = NasActionProposal.from_dict(sess["proposal"])
            preview = str(sess.get("preview") or proposal.action_type)
            summary = proposal.summary or proposal.action_type

            if action == "agent_cancel_action":
                self.storage.add_audit_log(
                    source="feishu_action",
                    actor=event.operator_open_id,
                    action=proposal.action_type,
                    target=proposal.container or proposal.project or (proposal.paths[0] if proposal.paths else proposal.src),
                    status="cancelled",
                    summary=f"取消：{summary}",
                )
                card = build_action_result_card(
                    summary=summary,
                    command_preview=preview,
                    success=True,
                    output="",
                    cancelled=True,
                )
                return CardActionResult(toast="已取消执行", toast_type="info", updated_card=card)

            # 确认执行：先 3 秒内快返“执行中”，后台执行完毕原地刷新卡片
            self._spawn(
                self._execute_action_bg(
                    message_id=event.open_message_id,
                    chat_id=event.chat_id,
                    root_id=event.root_id,
                    actor=event.operator_open_id,
                    proposal=proposal,
                    summary=summary,
                    preview=preview,
                )
            )
            running_card = build_action_result_card(
                summary=summary,
                command_preview=preview,
                success=True,
                output="正在执行，请稍候...",
            )
            return CardActionResult(
                toast="已确认，正在执行...",
                toast_type="info",
                updated_card=running_card,
            )

        return CardActionResult(toast="未知操作", toast_type="warning")

    async def _execute_action_bg(
        self,
        *,
        message_id: str,
        chat_id: str,
        root_id: str,
        actor: str = "",
        proposal: NasActionProposal,
        summary: str,
        preview: str,
    ) -> None:
        await asyncio.sleep(0.35)
        t0 = time.monotonic()
        ok, output = await execute_confirmed_action(
            proposal,
            docker_root=Path(self.settings.agent_docker_root),
            video_root=Path(self.settings.agent_video_root),
            note_root=Path(self.settings.agent_note_root),
            protected_services=self.settings.protected_service_set,
            file_uid=self.settings.agent_file_uid,
            file_gid=self.settings.agent_file_gid,
        )
        dur = int((time.monotonic() - t0) * 1000)
        target = proposal.container or proposal.project or (", ".join(proposal.paths[:2]) if proposal.paths else proposal.src)
        self.storage.add_audit_log(
            source="feishu_action",
            actor=actor,
            action=proposal.action_type,
            target=target,
            status="ok" if ok else "error",
            summary=(summary or preview)[:300],
            duration_ms=dur,
        )
        card = build_action_result_card(
            summary=summary,
            command_preview=preview,
            success=ok,
            output=output,
        )
        if message_id:
            updated = await self.feishu.update_card(message_id, card)
            if updated:
                return
        await self.feishu.send_card(chat_id, card, root_id=root_id)

    def build_notify_card(self, payload: NotifyPayload) -> dict[str, Any] | None:
        return None
