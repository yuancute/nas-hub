from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

SAFE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")
ACTION_BLOCK_RE = re.compile(r"```nas-action\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)

SUPPORTED_ACTION_TYPES = {
    "docker_restart",
    "docker_start",
    "docker_stop",
    "compose_pull_up",
    "compose_up",
    "compose_restart",
    "video_trash",
    "video_move",
    "video_empty_trash",
    "note_trash",
}

DEFAULT_PROTECTED_SERVICES = {"clash", "tailscale", "cloudflared", "mihomo", "cloudflare"}


def _fmt_size(num_bytes: int) -> str:
    v = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if v < 1024.0 or unit == "TB":
            return f"{v:.1f} {unit}" if unit != "B" else f"{int(v)} B"
        v /= 1024.0
    return f"{num_bytes} B"


def _path_size(path: Path) -> int:
    if path.is_file() or path.is_symlink():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    total = 0
    for root_dir, _, files in os.walk(path, followlinks=False):
        for fname in files:
            try:
                total += os.lstat(os.path.join(root_dir, fname)).st_size
            except OSError:
                pass
    return total


def _safe_chown_tree(path: Path, uid: int, gid: int) -> None:
    if os.geteuid() != 0:
        return
    try:
        os.chown(path, uid, gid)
    except OSError:
        pass
    if path.is_dir():
        for root_dir, dirs, files in os.walk(path):
            for name in (*dirs, *files):
                try:
                    os.chown(os.path.join(root_dir, name), uid, gid)
                except OSError:
                    pass


def _resolve_subpath(root: Path, rel: str, *, allow_trash: bool = False) -> Path | None:
    clean = (rel or "").strip().lstrip("/")
    if not clean:
        return None
    if not allow_trash and (clean == ".trash" or clean.startswith(".trash/")):
        return None
    base = root.resolve()
    target = (base / clean).resolve()
    if target == base:
        return None
    try:
        target.relative_to(base)
    except ValueError:
        return None
    return target


@dataclass
class NasActionProposal:
    """写操作提案：必须经用户在飞书卡片点击确认后由白名单执行器执行。"""

    action_type: str
    summary: str
    container: str = ""
    project: str = ""
    service: str = ""
    paths: list[str] = field(default_factory=list)
    src: str = ""
    dst: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.action_type,
            "summary": self.summary,
            "container": self.container,
            "project": self.project,
            "service": self.service,
            "paths": list(self.paths),
            "src": self.src,
            "dst": self.dst,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> NasActionProposal:
        raw_paths = data.get("paths")
        paths: list[str] = []
        if isinstance(raw_paths, list):
            paths = [str(x).strip() for x in raw_paths if str(x).strip()]
        elif isinstance(data.get("path"), str) and data["path"].strip():
            paths = [data["path"].strip()]
        return cls(
            action_type=str(data.get("type") or "").strip().lower(),
            summary=str(data.get("summary") or "").strip(),
            container=str(data.get("container") or "").strip(),
            project=str(data.get("project") or "").strip(),
            service=str(data.get("service") or "").strip(),
            paths=paths,
            src=str(data.get("src") or "").strip(),
            dst=str(data.get("dst") or "").strip(),
        )


def is_protected_target(
    name: str,
    protected: set[str] | None = None,
) -> bool:
    """识别核心网络底座服务（clash / tailscale / cloudflared / mihomo）。"""
    norm = (name or "").strip().lower()
    if not norm:
        return False
    blocklist = {s.lower() for s in (protected or DEFAULT_PROTECTED_SERVICES)} | DEFAULT_PROTECTED_SERVICES
    return any(norm == b or norm.startswith(f"{b}-") or norm.startswith(f"{b}_") for b in blocklist)


def get_high_risk_warning(
    proposal: NasActionProposal,
    protected_services: set[str] | None = None,
) -> str:
    """若提案属于高危操作（如重启核心网络底座、彻底清空回收站），返回醒目风险提示文案。"""
    atype = proposal.action_type
    if atype == "video_empty_trash":
        return "⚠️ 高危操作：将永久删除 `/video/.trash` 回收站中的所有文件，清空后无法恢复！"
    targets = [proposal.container, proposal.project, proposal.service]
    hit = next((t for t in targets if t and is_protected_target(t, protected_services)), "")
    if hit:
        return (
            f"🚨 核心网络底座高危操作：目标 `{hit}` 负责代理/远程访问，"
            "重启期间外网代理或 Tailscale 连接会短暂中断数秒（已禁止直接停服）。"
        )
    return ""


def validate_action(
    proposal: NasActionProposal,
    *,
    docker_root: Path,
    video_root: Path | None = None,
    note_root: Path | None = None,
    protected_services: set[str] | None = None,
) -> tuple[bool, str, list[str], Path | None]:
    """
    校验提案合法性并返回将要执行的确定性命令/操作预览（不经 shell）。
    返回: (ok, error_or_cmd_preview, argv, cwd)
    """
    atype = proposal.action_type
    if atype not in SUPPORTED_ACTION_TYPES:
        return (
            False,
            f"不支持的操作类型：`{atype}`（仅支持 {', '.join(sorted(SUPPORTED_ACTION_TYPES))}）",
            [],
            None,
        )

    # 1. Docker 单容器操作：核心网络底座禁止 stop，允许 restart / start（卡片展示高危红色警告）
    if atype.startswith("docker_"):
        target = proposal.container
        if not target or not SAFE_NAME_RE.match(target):
            return False, f"容器名不合法：`{target}`", [], None
        if atype == "docker_stop" and is_protected_target(target, protected_services):
            return (
                False,
                f"安全拦截：容器 `{target}` 属于核心网络底座，严禁直接停止（`stop`）以防 NAS 失联；如异常卡死请使用 `docker_restart` 并在卡片确认重启。",
                [],
                None,
            )
        sub = atype.split("_", 1)[1]  # restart / start / stop
        argv = ["docker", sub, target]
        return True, " ".join(argv), argv, None

    # 2. Compose 项目操作
    if atype.startswith("compose_"):
        project = proposal.project
        if not project or not SAFE_NAME_RE.match(project) or ".." in project or "/" in project:
            return False, f"Compose 项目目录名不合法：`{project}`", [], None

        service = proposal.service
        if service and not SAFE_NAME_RE.match(service):
            return False, f"服务名不合法：`{service}`", [], None

        project_dir = (docker_root / project).resolve()
        try:
            project_dir.relative_to(docker_root.resolve())
        except ValueError:
            return False, f"路径越界：项目目录 `{project}` 不在允许的 docker 根目录下。", [], None

        if not project_dir.exists() or not project_dir.is_dir():
            return False, f"未找到 Compose 项目目录：`{project_dir}`", [], None

        compose_file = None
        for candidate in ("docker-compose.yaml", "docker-compose.yml", "compose.yaml", "compose.yml"):
            if (project_dir / candidate).is_file():
                compose_file = candidate
                break
        if not compose_file:
            return False, f"目录 `{project_dir}` 中未找到 docker-compose.yaml / docker-compose.yml", [], None

        extra_svc = [service] if service else []
        if atype == "compose_restart":
            argv = ["docker", "compose", "restart", *extra_svc]
            preview = f"cd {project_dir} && {' '.join(argv)}"
            return True, preview, argv, project_dir
        if atype == "compose_up":
            argv = ["docker", "compose", "up", "-d", *extra_svc]
            preview = f"cd {project_dir} && {' '.join(argv)}"
            return True, preview, argv, project_dir
        if atype == "compose_pull_up":
            pull_cmd = " ".join(["docker", "compose", "pull", *extra_svc])
            up_cmd = " ".join(["docker", "compose", "up", "-d", *extra_svc])
            preview = f"cd {project_dir} && {pull_cmd} && {up_cmd}"
            return True, preview, ["__COMPOSE_PULL_UP__", *extra_svc], project_dir

    # 3. /video 移入回收站（非永久删除）
    if atype == "video_trash":
        root = video_root or Path("/video")
        if not root.is_dir():
            return False, f"影视目录未挂载：`{root}`", [], None
        if not proposal.paths:
            return False, "请提供至少一个要移入回收站的 `/video` 相对路径（`paths`）。", [], None
        resolved_rels: list[str] = []
        total_size = 0
        base = root.resolve()
        for raw_p in proposal.paths[:30]:
            target = _resolve_subpath(root, raw_p)
            if target is None:
                return False, f"路径越界或不合法：`{raw_p}`", [], None
            if not target.exists():
                return False, f"未找到目标文件或目录：`/video/{raw_p.lstrip('/')}`", [], None
            rel = str(target.relative_to(base))
            resolved_rels.append(rel)
            total_size += _path_size(target)
        sample = ", ".join(resolved_rels[:5])
        if len(resolved_rels) > 5:
            sample += f" 等共 {len(resolved_rels)} 项"
        preview = f"移入 /video/.trash 回收站（预计释放 {_fmt_size(total_size)}）：{sample}"
        return True, preview, ["__VIDEO_TRASH__", *resolved_rels], root

    # 4. /video 移动或重命名
    if atype == "video_move":
        root = video_root or Path("/video")
        if not root.is_dir():
            return False, f"影视目录未挂载：`{root}`", [], None
        src_p = _resolve_subpath(root, proposal.src)
        dst_p = _resolve_subpath(root, proposal.dst)
        if src_p is None or dst_p is None:
            return False, "源路径或目标路径越界或不合法（必须位于 `/video` 内）。", [], None
        if not src_p.exists():
            return False, f"源路径不存在：`/video/{proposal.src.lstrip('/')}`", [], None
        if dst_p.exists():
            return False, f"目标路径已存在，为防覆盖已拦截：`/video/{proposal.dst.lstrip('/')}`", [], None
        base = root.resolve()
        src_rel = str(src_p.relative_to(base))
        dst_rel = str(dst_p.relative_to(base))
        preview = f"移动 /video/{src_rel} → /video/{dst_rel}"
        return True, preview, ["__VIDEO_MOVE__", src_rel, dst_rel], root

    # 5. 清空 /video/.trash 回收站（永久删除，高危红卡）
    if atype == "video_empty_trash":
        root = video_root or Path("/video")
        trash_dir = root / ".trash"
        if not trash_dir.is_dir() or not any(trash_dir.iterdir()):
            return False, "`/video/.trash` 回收站当前为空，无需清空。", [], None
        total_size = _path_size(trash_dir)
        count = sum(1 for _ in trash_dir.iterdir())
        preview = f"永久清空 /video/.trash（共 {count} 项，释放 {_fmt_size(total_size)}）"
        return True, preview, ["__VIDEO_EMPTY_TRASH__"], root

    # 6. /note 移入回收站（新增/写入/追加直接执行免确认；仅删除走回收站确认）
    if atype == "note_trash":
        root = note_root or Path("/note")
        if not root.is_dir():
            return False, f"笔记目录未挂载：`{root}`", [], None
        if not proposal.paths:
            return False, "请提供至少一个要移入回收站的 `/note` 相对路径（`paths`）。", [], None
        resolved_rels = []
        base = root.resolve()
        for raw_p in proposal.paths[:20]:
            target = _resolve_subpath(root, raw_p)
            if target is None:
                return False, f"笔记路径越界或不合法：`{raw_p}`", [], None
            if not target.exists():
                return False, f"未找到笔记：`/note/{raw_p.lstrip('/')}`", [], None
            resolved_rels.append(str(target.relative_to(base)))
        preview = f"移入 /note/.trash 回收站：{', '.join(resolved_rels)}"
        return True, preview, ["__NOTE_TRASH__", *resolved_rels], root

    return False, f"未知操作类型：`{atype}`", [], None


def extract_action_proposals(reply_text: str) -> tuple[str, list[NasActionProposal]]:
    """从 CLI 回复中提取 ```nas-action ... ``` 提案块，并返回剥离后的干净文本。"""
    proposals: list[NasActionProposal] = []
    text = reply_text or ""

    def _collect(match: re.Match[str]) -> str:
        raw = (match.group(1) or "").strip()
        try:
            obj = json.loads(raw)
            items = obj if isinstance(obj, list) else [obj]
            for item in items:
                if isinstance(item, dict) and item.get("type"):
                    proposals.append(NasActionProposal.from_dict(item))
            return ""
        except Exception:
            return match.group(0)

    cleaned = ACTION_BLOCK_RE.sub(_collect, text).strip()
    return cleaned, proposals


async def _run_argv(argv: list[str], cwd: Path | None = None, timeout: int = 180) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(cwd) if cwd else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, f"命令执行超时（>{timeout}s）：{' '.join(argv)}"
    output = (stdout or b"").decode("utf-8", errors="replace").strip()
    return proc.returncode or 0, output


def _execute_trash_move(root: Path, rel_paths: list[str], *, uid: int, gid: int) -> tuple[bool, str]:
    base = root.resolve()
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    batch_dir = base / ".trash" / stamp
    batch_dir.mkdir(parents=True, exist_ok=True)
    moved_lines: list[str] = []
    total_size = 0
    for rel in rel_paths:
        src = _resolve_subpath(base, rel)
        if src is None or not src.exists():
            moved_lines.append(f"⚠️ 跳过不存在路径：{rel}")
            continue
        sz = _path_size(src)
        dst = batch_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        total_size += sz
        moved_lines.append(f"• {rel} ({_fmt_size(sz)}) → .trash/{stamp}/{rel}")
    _safe_chown_tree(base / ".trash", uid, gid)
    summary = "\n".join(moved_lines) + f"\n\n已安全移入回收站（合计 {_fmt_size(total_size)}），如需彻底释放磁盘空间可再清空回收站。"
    return True, summary


async def execute_confirmed_action(
    proposal: NasActionProposal,
    *,
    docker_root: Path,
    video_root: Path | None = None,
    note_root: Path | None = None,
    protected_services: set[str] | None = None,
    file_uid: int = 5000,
    file_gid: int = 800,
    timeout: int = 240,
) -> tuple[bool, str]:
    """确定性执行经用户确认的白名单 NAS 运维与文件操作。"""
    ok, preview_or_err, argv, cwd = validate_action(
        proposal,
        docker_root=docker_root,
        video_root=video_root,
        note_root=note_root,
        protected_services=protected_services,
    )
    if not ok:
        return False, preview_or_err

    if not argv:
        return False, "内部错误：缺少可执行指令。"

    tag = argv[0]
    if tag == "__VIDEO_TRASH__" and cwd is not None:
        return await asyncio.to_thread(_execute_trash_move, cwd, argv[1:], uid=file_uid, gid=file_gid)

    if tag == "__NOTE_TRASH__" and cwd is not None:
        return await asyncio.to_thread(_execute_trash_move, cwd, argv[1:], uid=file_uid, gid=file_gid)

    if tag == "__VIDEO_MOVE__" and cwd is not None:
        src = _resolve_subpath(cwd, argv[1])
        dst = _resolve_subpath(cwd, argv[2])
        if src is None or dst is None or not src.exists():
            return False, "源路径已不存在或非法。"
        dst.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(shutil.move, str(src), str(dst))
        await asyncio.to_thread(_safe_chown_tree, dst, file_uid, file_gid)
        return True, f"已移动：/video/{argv[1]} → /video/{argv[2]}"

    if tag == "__VIDEO_EMPTY_TRASH__" and cwd is not None:
        trash_dir = cwd / ".trash"
        if not trash_dir.is_dir():
            return True, "/video/.trash 回收站已为空。"
        freed = _path_size(trash_dir)
        removed = 0
        for item in list(trash_dir.iterdir()):
            if item.is_dir() and not item.is_symlink():
                await asyncio.to_thread(shutil.rmtree, item)
            else:
                item.unlink(missing_ok=True)
            removed += 1
        return True, f"已永久清空 /video/.trash（删除 {removed} 项，释放磁盘空间 {_fmt_size(freed)}）。"

    if tag == "__COMPOSE_PULL_UP__":
        extra_svc = argv[1:]
        rc1, out1 = await _run_argv(["docker", "compose", "pull", *extra_svc], cwd=cwd, timeout=timeout)
        if rc1 != 0:
            return False, f"拉取镜像失败（exit {rc1}）：\n{out1[-1800:]}"
        rc2, out2 = await _run_argv(["docker", "compose", "up", "-d", *extra_svc], cwd=cwd, timeout=timeout)
        combined = "\n".join(part for part in (out1, out2) if part).strip()
        if rc2 != 0:
            return False, f"重建容器失败（exit {rc2}）：\n{combined[-1800:]}"
        return True, combined[-1800:] or "镜像已拉取并成功重建容器。"

    rc, out = await _run_argv(argv, cwd=cwd, timeout=timeout)
    if rc != 0:
        return False, f"执行失败（exit {rc}）：\n{out[-1800:]}"
    return True, out[-1800:] or "执行成功。"


def build_nas_system_prompt(
    *,
    docker_root: str,
    protected_services: set[str],
    video_root: str = "/video",
    note_root: str = "/note",
) -> str:
    protected_str = "、".join(sorted(protected_services | DEFAULT_PROTECTED_SERVICES))
    return (
        "你是运行在 station-nas（ARM64 Debian 12）上的个人 NAS 智能助手，通过飞书与主人对话。\n"
        "当前运行在【分级权限安全模式】下，请严格遵守以下分工：\n"
        "1. 运维与下载巡检（只读直出，优先用内置 `nas-ops`）：\n"
        "   - `nas-ops status`（内存/Volume1 & Volume2 磁盘/容器总览）\n"
        "   - `nas-ops ps` / `nas-ops stats` / `nas-ops logs <容器名> [行数]` / `nas-ops inspect <容器名>`\n"
        f"   - `nas-ops compose-list` / `nas-ops compose-cat <项目名>`（Compose 目录：`{docker_root}`）\n"
        "   - `nas-ops media-status`（实时汇总夸克追更任务、qBittorrent 与迅雷 NAS 的活跃下载和速度；回答“今天剧更了吗 / 下载完了没”时直接调用）\n"
        f"2. 个人笔记与知识库（`{note_root}` — 支持**直接读写，无需确认卡片**）：\n"
        "   - 知识库检索问答：`nas-ops note-list [子目录]`、`nas-ops note-read <相对路径>`、`nas-ops note-search <关键词>`；回答用户关于自己配置/文档的问题时，**先检索原文并引用具体笔记路径**。\n"
        "   - **直接写入/追加/随手记（免确认）**：主人让你记笔记、写备忘、整理想法或网页链接进 note 时，**直接执行** "
        "`nas-ops note-memo <内容>`（自动归档到 `nas-vault/Inbox/YYYY-MM.md`）、"
        "`nas-ops note-daily <内容>`（自动追加到 `nas-vault/日记/YYYY-MM-DD.md`），"
        "或指定路径使用 `nas-ops note-write <相对路径> <内容>` / `nas-ops note-append <相对路径> <内容>`（多行可用 heredoc 管道输入），"
        "自动对齐宿主机权限，写完直接汇报路径即可，不要发确认卡片！\n"
        "   - 仅当主人明确要求**删除旧笔记**时，使用 `nas-action`（`note_trash`）弹出确认卡片移入 `.trash`。\n"
        f"3. 影视库（`{video_root}` — 只读扫描直出 + 清理/重命名走飞书确认卡片）：\n"
        "   - 扫描分析：`nas-ops video-list [子目录]`、`nas-ops video-du [子目录]`（按占用从大到小排行）、`nas-ops video-find <关键词>`、`nas-ops video-trash`（查看回收站）、`nas-ops video-lint [子目录]`（体检可能影响海报墙刮削的不规范命名与广告垃圾文件）\n"
        "   - 清理/移动/重命名/清空回收站：**严禁直接 rm**，先列出明细与空间大小，再在回复末尾输出 `nas-action` JSON 块让主人点按钮确认。\n"
        "4. 容器与文件确认提案格式（在回复末尾输出单个 `nas-action` 代码块）：\n"
        "```nas-action\n"
        '{"type": "video_trash", "paths": ["电视剧/某旧剧"], "summary": "将《某旧剧》移入 /video/.trash 回收站"}\n'
        "```\n"
        "   支持的 `type`：\n"
        "   - 容器：`docker_restart` / `docker_start` / `docker_stop`（填 `container`）；`compose_pull_up` / `compose_up` / `compose_restart`（填 `project`，可选 `service`）\n"
        "   - 影视：`video_trash`（填 `paths` 数组，相对 `/video`，移入回收站）；`video_move`（填 `src` 和 `dst`）；`video_empty_trash`（永久清空 `/video/.trash`）\n"
        "   - 笔记删除：`note_trash`（填 `paths` 数组，相对 `/note`）\n"
        f"5. 核心网络底座（{protected_str}）：**允许**通过 `docker_restart` / `docker_start` 提案发起高危红卡确认重启（用于挂掉救急），但**严禁** `docker_stop` 停服。\n"
        "6. 回复请使用简洁清晰的中文 Markdown，适配手机飞书阅读；切勿回显任何密码、Cookie 或 API Token。"
    )
