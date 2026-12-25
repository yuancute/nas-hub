from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from app.config import Settings
from app.plugins.agent.profiles import AgentProfile
from app.plugins.agent.safety import build_nas_system_prompt

logger = logging.getLogger(__name__)

# Claude Code 方案 A 只读工具白名单（禁止 Edit/Write/NotebookEdit，Bash 仅允许只读巡检命令）
CLAUDE_READONLY_ALLOWED_TOOLS = [
    "Read",
    "Glob",
    "Grep",
    "Bash(nas-ops *)",
    "Bash(docker ps*)",
    "Bash(docker logs*)",
    "Bash(docker stats*)",
    "Bash(docker inspect*)",
    "Bash(docker images*)",
    "Bash(docker compose ps*)",
    "Bash(docker compose logs*)",
    "Bash(df *)",
    "Bash(free *)",
    "Bash(uptime*)",
    "Bash(ls *)",
    "Bash(cat *)",
    "Bash(head *)",
    "Bash(tail *)",
]

CLAUDE_DISALLOWED_TOOLS = ["Edit", "Write", "MultiEdit", "NotebookEdit"]

_SAFE_TOML_KEY_RE = re.compile(r"[^a-zA-Z0-9_]")


@dataclass
class CLIRunResult:
    success: bool
    reply_text: str
    session_id: str = ""
    engine: str = ""
    profile: str = ""
    model_used: str = ""
    elapsed_seconds: float = 0.0
    cmd_count: int = 0
    cancelled: bool = False
    error_detail: str = ""
    recent_steps: list[str] = field(default_factory=list)


ProgressCallback = Callable[[str, int, float], Awaitable[None]]


def _toml_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


class DualCLIRunner:
    """
    双引擎异步 CLI 执行器（Codex CLI + Claude Code）：
    - 按需子进程拉起，闲置 0 内存；
    - 方案 A 只读强制执行（Codex `-s read-only`，Claude `--permission-mode dontAsk` + 只读工具白名单）；
    - 按渠道独立管理 API Key / Base URL / 代理开关与持久化 session_id；
    - 支持实时阶段回调与 `/stop` 强杀取消。
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._active_procs: dict[str, asyncio.subprocess.Process] = {}
        self._cancelled_keys: set[str] = set()

    def binary_path(self, engine: str) -> Path:
        eng = engine.strip().lower()
        return self.settings.cli_path / "bin" / eng

    def check_binaries(self) -> dict[str, bool]:
        result: dict[str, bool] = {}
        for eng in ("codex", "claude"):
            p = self.binary_path(eng)
            result[eng] = p.is_file() and os.access(p, os.X_OK)
        return result

    def is_running(self, run_key: str) -> bool:
        proc = self._active_procs.get(run_key)
        return proc is not None and proc.returncode is None

    async def cancel(self, run_key: str) -> bool:
        proc = self._active_procs.get(run_key)
        if not proc or proc.returncode is not None:
            return False
        self._cancelled_keys.add(run_key)
        try:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
            return True
        except ProcessLookupError:
            return False

    def _base_env(self, profile: AgentProfile) -> dict[str, str]:
        env = dict(os.environ)
        # 优先把 /app/cli/bin 和 /usr/local/bin 放到 PATH 前面，让 CLI 能找到 nas-ops 和 docker
        cli_bin = str(self.settings.cli_path / "bin")
        env["PATH"] = f"{cli_bin}:/usr/local/bin:{env.get('PATH', '/usr/bin:/bin')}"
        env["AGENT_DOCKER_ROOT"] = self.settings.agent_docker_root
        env["AGENT_VIDEO_ROOT"] = self.settings.agent_video_root
        env["AGENT_NOTE_ROOT"] = self.settings.agent_note_root
        env["AGENT_FILE_UID"] = str(self.settings.agent_file_uid)
        env["AGENT_FILE_GID"] = str(self.settings.agent_file_gid)

        # 精确代理隔离：仅当该渠道声明 use_proxy=True 时注入 NAS Clash 7890
        if profile.use_proxy and self.settings.agent_proxy_url.strip():
            proxy = self.settings.agent_proxy_url.strip()
            env["HTTP_PROXY"] = proxy
            env["HTTPS_PROXY"] = proxy
            env["http_proxy"] = proxy
            env["https_proxy"] = proxy
            env["NO_PROXY"] = self.settings.agent_no_proxy
            env["no_proxy"] = self.settings.agent_no_proxy
        else:
            for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
                env.pop(k, None)
        return env

    def _codex_sandbox_and_workdir(self, fallback_workdir: Path) -> tuple[str, Path]:
        """若 /note 已挂载，仅将 /note 设为 Codex workspace-write 目录（/video 与 /docker 保持沙箱只读）。"""
        note_dir = Path(self.settings.agent_note_root)
        if note_dir.is_dir():
            return "workspace-write", note_dir
        return "read-only", fallback_workdir

    def _prepare_codex_home(self, profile: AgentProfile, *, sandbox_mode: str = "read-only") -> Path:
        if profile.auth_mode == "oauth":
            home = self.settings.cli_path / "codex_oauth"
            home.mkdir(parents=True, exist_ok=True)
            return home

        safe_name = _SAFE_TOML_KEY_RE.sub("_", profile.name) or "custom"
        home = self.settings.cli_path / "codex_profiles" / safe_name
        home.mkdir(parents=True, exist_ok=True)

        provider_id = f"nas_{safe_name}"
        lines = [
            f'model_provider = "{_toml_escape(provider_id)}"',
            'approval_policy = "never"',
            f'sandbox_mode = "{_toml_escape(sandbox_mode)}"',
        ]
        if profile.model:
            lines.append(f'model = "{_toml_escape(profile.model)}"')
        if profile.effort:
            lines.append(f'model_reasoning_effort = "{_toml_escape(profile.effort)}"')
        lines.extend(
            [
                "",
                f"[model_providers.{provider_id}]",
                f'name = "{_toml_escape(profile.name)}"',
                f'base_url = "{_toml_escape(profile.base_url.rstrip("/"))}"',
                'wire_api = "responses"',
                'env_key = "NAS_HUB_CODEX_API_KEY"',
                "",
            ]
        )
        (home / "config.toml").write_text("\n".join(lines), encoding="utf-8")
        return home

    def _build_codex_command(
        self,
        profile: AgentProfile,
        prompt: str,
        *,
        session_id: str,
        workdir: Path,
        system_prompt: str,
    ) -> tuple[list[str], dict[str, str], str]:
        binary = str(self.binary_path("codex"))
        env = self._base_env(profile)
        sandbox_mode, codex_cwd = self._codex_sandbox_and_workdir(workdir)
        codex_home = self._prepare_codex_home(profile, sandbox_mode=sandbox_mode)
        env["CODEX_HOME"] = str(codex_home)
        if profile.auth_mode == "api_key":
            env["NAS_HUB_CODEX_API_KEY"] = profile.api_key
            env["OPENAI_API_KEY"] = profile.api_key

        if session_id:
            argv = [
                binary,
                "exec",
                "resume",
                "--json",
                "--skip-git-repo-check",
            ]
            if profile.model:
                argv.extend(["-m", profile.model])
            argv.extend([session_id, "-"])
            stdin_text = prompt
        else:
            argv = [
                binary,
                "exec",
                "--json",
                "--skip-git-repo-check",
                "-s",
                sandbox_mode,
                "-C",
                str(codex_cwd),
            ]
            if profile.model:
                argv.extend(["-m", profile.model])
            argv.append("-")
            stdin_text = f"{system_prompt}\n\n---\n用户请求：\n{prompt}"

        return argv, env, stdin_text

    def _build_claude_command(
        self,
        profile: AgentProfile,
        prompt: str,
        *,
        session_id: str,
        workdir: Path,
        system_prompt: str,
    ) -> tuple[list[str], dict[str, str], str]:
        binary = str(self.binary_path("claude"))
        env = self._base_env(profile)
        claude_home = self.settings.cli_path / "claude_home"
        claude_home.mkdir(parents=True, exist_ok=True)
        env["HOME"] = str(claude_home)
        env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
        env["DISABLE_TELEMETRY"] = "1"

        if profile.auth_mode == "api_key":
            if profile.base_url:
                env["ANTHROPIC_BASE_URL"] = profile.base_url.rstrip("/")
            env["ANTHROPIC_AUTH_TOKEN"] = profile.api_key
            env["ANTHROPIC_API_KEY"] = ""
            if profile.model:
                env["ANTHROPIC_MODEL"] = profile.model
                env["ANTHROPIC_SMALL_FAST_MODEL"] = profile.model
        else:
            for k in ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY"):
                env.pop(k, None)

        argv = [
            binary,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--permission-mode",
            "dontAsk",
            "--allowedTools",
            ",".join(CLAUDE_READONLY_ALLOWED_TOOLS),
            "--disallowedTools",
            ",".join(CLAUDE_DISALLOWED_TOOLS),
            "--append-system-prompt",
            system_prompt,
        ]
        if profile.model:
            argv.extend(["--model", profile.model])
        if profile.effort in {"low", "medium", "high"}:
            argv.extend(["--effort", profile.effort])
        if session_id:
            argv.extend(["--resume", session_id])

        return argv, env, prompt

    async def run(
        self,
        *,
        run_key: str,
        profile: AgentProfile,
        prompt: str,
        session_id: str = "",
        on_progress: ProgressCallback | None = None,
    ) -> CLIRunResult:
        engine = profile.engine
        bin_path = self.binary_path(engine)
        if not (bin_path.is_file() and os.access(bin_path, os.X_OK)):
            return CLIRunResult(
                success=False,
                reply_text=f"未检测到 `{engine}` 可执行文件（期望路径：`{bin_path}`）。",
                engine=engine,
                profile=profile.name,
                error_detail="binary_missing",
            )

        if not profile.is_ready:
            return CLIRunResult(
                success=False,
                reply_text=(
                    f"渠道 `{profile.name}` 尚未填写真实 API Key。\n"
                    f"请打开 NAS Hub 控制台（:18000）→ AI 设置 填入 `api_key`，"
                    "或使用 `/ai use <渠道名>` 切换到已配置渠道。"
                ),
                engine=engine,
                profile=profile.name,
                error_detail="profile_not_ready",
            )

        workdir = Path(self.settings.agent_docker_root)
        if not workdir.is_dir():
            workdir = self.settings.data_path

        system_prompt = build_nas_system_prompt(
            docker_root=str(workdir),
            protected_services=self.settings.protected_service_set,
            video_root=self.settings.agent_video_root,
            note_root=self.settings.agent_note_root,
        )

        if engine == "codex":
            argv, env, stdin_text = self._build_codex_command(
                profile,
                prompt,
                session_id=session_id,
                workdir=workdir,
                system_prompt=system_prompt,
            )
        else:
            argv, env, stdin_text = self._build_claude_command(
                profile,
                prompt,
                session_id=session_id,
                workdir=workdir,
                system_prompt=system_prompt,
            )

        started = time.monotonic()
        self._cancelled_keys.discard(run_key)
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(workdir),
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._active_procs[run_key] = proc

        assert proc.stdin is not None
        assert proc.stdout is not None
        assert proc.stderr is not None

        try:
            proc.stdin.write(stdin_text.encode("utf-8"))
            await proc.stdin.drain()
            proc.stdin.close()
        except Exception:
            pass

        captured_session_id = session_id
        model_used = profile.model
        cmd_count = 0
        recent_steps: list[str] = []
        reply_chunks: list[str] = []
        final_result_text = ""
        error_messages: list[str] = []
        last_progress_ts = 0.0

        async def _notify(stage: str) -> None:
            nonlocal last_progress_ts
            if not on_progress or not stage:
                return
            now = time.monotonic()
            if now - last_progress_ts < 2.5:
                return
            last_progress_ts = now
            try:
                await on_progress(stage, cmd_count, now - started)
            except Exception as exc:
                logger.debug("进度回调异常: %s", exc)

        async def _read_stdout() -> None:
            nonlocal captured_session_id, model_used, cmd_count, final_result_text
            while True:
                raw_line = await proc.stdout.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    evt = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(evt, dict):
                    continue

                if engine == "codex":
                    sid, stage, msg_text, err_text, is_cmd = _parse_codex_event(evt)
                else:
                    sid, stage, msg_text, err_text, is_cmd, m_used = _parse_claude_event(evt)
                    if m_used:
                        model_used = m_used

                if sid:
                    captured_session_id = sid
                if is_cmd:
                    cmd_count += 1
                    if stage:
                        recent_steps.append(stage)
                        recent_steps[:] = recent_steps[-5:]
                if err_text:
                    error_messages.append(err_text)
                if msg_text:
                    if engine == "claude" and evt.get("type") == "result":
                        final_result_text = msg_text
                    else:
                        reply_chunks.append(msg_text)
                if stage:
                    await _notify(stage)

        stderr_task = asyncio.create_task(proc.stderr.read())
        try:
            await asyncio.wait_for(_read_stdout(), timeout=self.settings.agent_timeout_seconds)
            await asyncio.wait_for(proc.wait(), timeout=15)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            stderr_bytes = await stderr_task
            stderr_tail = stderr_bytes.decode("utf-8", errors="replace").strip()[-600:]
            return CLIRunResult(
                success=False,
                reply_text=f"执行超时（超过 {self.settings.agent_timeout_seconds} 秒），已中止进程。",
                session_id=captured_session_id,
                engine=engine,
                profile=profile.name,
                model_used=model_used,
                elapsed_seconds=time.monotonic() - started,
                cmd_count=cmd_count,
                error_detail=stderr_tail,
                recent_steps=recent_steps,
            )
        finally:
            self._active_procs.pop(run_key, None)

        stderr_bytes = await stderr_task
        stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
        elapsed = time.monotonic() - started

        if run_key in self._cancelled_keys:
            self._cancelled_keys.discard(run_key)
            return CLIRunResult(
                success=False,
                reply_text="已按 `/stop` 中止本轮执行。",
                session_id=captured_session_id,
                engine=engine,
                profile=profile.name,
                model_used=model_used,
                elapsed_seconds=elapsed,
                cmd_count=cmd_count,
                cancelled=True,
                recent_steps=recent_steps,
            )

        text = (final_result_text or "\n\n".join(c for c in reply_chunks if c)).strip()
        rc = proc.returncode or 0
        if rc != 0 and not text:
            detail = ("\n".join(error_messages) or stderr_text or f"exit code {rc}")[-1200:]
            return CLIRunResult(
                success=False,
                reply_text=f"`{engine}` 执行失败（渠道 `{profile.name}`）：\n```\n{detail}\n```",
                session_id=captured_session_id,
                engine=engine,
                profile=profile.name,
                model_used=model_used,
                elapsed_seconds=elapsed,
                cmd_count=cmd_count,
                error_detail=detail,
                recent_steps=recent_steps,
            )

        return CLIRunResult(
            success=True,
            reply_text=text or "（命令执行完成，无额外文字输出）",
            session_id=captured_session_id,
            engine=engine,
            profile=profile.name,
            model_used=model_used,
            elapsed_seconds=elapsed,
            cmd_count=cmd_count,
            recent_steps=recent_steps,
        )


def _parse_codex_event(evt: dict[str, Any]) -> tuple[str, str, str, str, bool]:
    """解析 codex exec --json 事件 -> (session_id, stage, reply_text, error_text, is_cmd)。"""
    etype = str(evt.get("type") or "")
    if etype == "thread.started":
        sid = str(evt.get("thread_id") or "").strip()
        return sid, "已建立 Codex 会话...", "", "", False
    if etype == "error":
        return "", "", "", str(evt.get("message") or evt), False
    if etype == "turn.failed":
        err = evt.get("error")
        msg = err.get("message") if isinstance(err, dict) else str(err or evt)
        return "", "", "", str(msg), False

    item = evt.get("item")
    if not isinstance(item, dict):
        return "", "", "", "", False
    itype = str(item.get("type") or "")

    if itype == "command_execution" and etype == "item.started":
        cmd = str(item.get("command") or "").strip().replace("\n", " ")
        short = (cmd[:60] + "...") if len(cmd) > 60 else cmd
        return "", f"执行只读命令：`{short}`", "", "", True
    if itype == "reasoning" and etype == "item.started":
        return "", "正在分析推理...", "", "", False
    if itype == "agent_message" and etype == "item.completed":
        text = str(item.get("text") or "").strip()
        return "", "正在整理回复...", text, "", False
    return "", "", "", "", False


def _parse_claude_event(evt: dict[str, Any]) -> tuple[str, str, str, str, bool, str]:
    """解析 claude -p --output-format stream-json 事件 -> (sid, stage, reply_text, error_text, is_cmd, model)。"""
    etype = str(evt.get("type") or "")
    sid = str(evt.get("session_id") or "").strip()

    if etype == "system" and evt.get("subtype") == "init":
        model = str(evt.get("model") or "").strip()
        return sid, f"已建立 Claude 会话{f'（{model}）' if model else ''}...", "", "", False, model

    if etype == "assistant":
        msg = evt.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, list):
            texts: list[str] = []
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "tool_use":
                    tname = str(block.get("name") or "")
                    tinput = block.get("input") if isinstance(block.get("input"), dict) else {}
                    if tname == "Bash":
                        cmd = str(tinput.get("command") or "").strip().replace("\n", " ")
                        short = (cmd[:60] + "...") if len(cmd) > 60 else cmd
                        return sid, f"执行只读命令：`{short}`", "", "", True, ""
                    return sid, f"调用只读工具：`{tname}`", "", "", False, ""
                if btype == "text" and block.get("text"):
                    texts.append(str(block["text"]).strip())
            if texts:
                return sid, "正在整理回复...", "\n".join(texts), "", False, ""
        return sid, "", "", "", False, ""

    if etype == "result":
        is_err = bool(evt.get("is_error"))
        res_text = str(evt.get("result") or "").strip()
        if is_err:
            return sid, "", "", res_text or "Claude 返回错误", False, ""
        return sid, "回复完成", res_text, "", False, ""

    return sid, "", "", "", False, ""
