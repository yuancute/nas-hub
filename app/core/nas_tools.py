from __future__ import annotations

import asyncio
import os
import re
import shutil
import time
from datetime import datetime
from pathlib import Path
from typing import Any

VIDEO_EXTS = {
    ".mkv", ".mp4", ".avi", ".mov", ".ts", ".m2ts", ".flv", ".wmv", ".webm", ".rmvb", ".iso",
}
JUNK_EXTS = {".url", ".exe", ".bat", ".cmd", ".scr", ".lnk", ".html", ".htm", ".apk"}
JUNK_NAME_RE = re.compile(
    r"(阳光电影|电影天堂|dytt|ygdy8|www\.[a-z0-9-]+\.[a-z]{2,}|扫码关注|公众号|加群|最新地址|免费看|福利)",
    re.IGNORECASE,
)
EPISODE_RE = re.compile(r"(S\d{1,2}E\d{1,3}|E\d{1,3}|EP\d{1,3}|第\s*\d+\s*[集话期])", re.IGNORECASE)
EPISODIC_CATS = {"电视剧", "动漫", "儿童"}
SECRET_MASK_RE = re.compile(
    r"(?i)(token|secret|password|passwd|api_key|apikey|cookie|authorization|auth)\s*[:=]\s*(?:Bearer\s+)?([^\s'\"#]+|'[^']*'|\"[^\"]*\")"
)
SK_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b")


def fmt_size(num_bytes: int | float) -> str:
    v = float(max(0, num_bytes or 0))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if v < 1024.0 or unit == "TB":
            return f"{v:.1f} {unit}" if unit != "B" else f"{int(v)} B"
        v /= 1024.0
    return f"{int(num_bytes)} B"


def mask_secrets(text: str) -> str:
    masked = SECRET_MASK_RE.sub(lambda m: f"{m.group(1)}=***MASKED***", text or "")
    return SK_KEY_RE.sub("sk-***MASKED***", masked)


def safe_chown_path(path: Path, stop_at: Path, uid: int = 5000, gid: int = 800) -> None:
    if os.geteuid() != 0:
        return
    stop = stop_at.resolve()
    cur = path.resolve()
    while True:
        try:
            os.chown(cur, uid, gid)
        except OSError:
            pass
        if cur == stop or cur.parent == cur:
            break
        cur = cur.parent


def safe_chown_tree(path: Path, uid: int = 5000, gid: int = 800) -> None:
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


def dir_size(path: Path) -> int:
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


# ==================== /note 随手记与日记 ====================


def _extract_tags(text: str) -> list[str]:
    return sorted({m.group(1) for m in re.finditer(r"(?:^|\s)#([A-Za-z0-9_\u4e00-\u9fff-]{1,24})", text)})


def append_note_memo(
    note_root: Path,
    content: str,
    *,
    uid: int = 5000,
    gid: int = 800,
    now: datetime | None = None,
) -> dict[str, Any]:
    """将一条飞书随手记追加到 /note/nas-vault/Inbox/YYYY-MM.md（免确认，自动对齐属主）。"""
    clean = (content or "").strip()
    if not clean:
        raise ValueError("随手记内容不能为空")
    if not note_root.is_dir():
        raise FileNotFoundError(f"笔记目录未挂载：{note_root}")

    dt = now or datetime.now()
    vault = note_root / "nas-vault" if (note_root / "nas-vault").is_dir() else note_root
    rel_dir = Path("nas-vault/Inbox") if vault != note_root else Path("Inbox")
    target = (note_root / rel_dir / f"{dt.strftime('%Y-%m')}.md").resolve()
    target.parent.mkdir(parents=True, exist_ok=True)

    date_hdr = f"## {dt.strftime('%Y-%m-%d')}"
    time_prefix = dt.strftime("%H:%M")
    tags = _extract_tags(clean)
    tag_suffix = ""
    if "http://" in clean or "https://" in clean:
        if "收藏" not in tags and "link" not in [t.lower() for t in tags]:
            tag_suffix = " #收藏"
    entry_lines = clean.splitlines()
    if len(entry_lines) == 1:
        bullet = f"- `{time_prefix}` {entry_lines[0]}{tag_suffix}\n"
    else:
        indented = "\n".join(f"  {ln}" for ln in entry_lines[1:])
        bullet = f"- `{time_prefix}` {entry_lines[0]}{tag_suffix}\n{indented}\n"

    if not target.exists():
        header = (
            f"---\n"
            f"type: inbox\n"
            f"month: {dt.strftime('%Y-%m')}\n"
            f"tags: [inbox, 随手记]\n"
            f"---\n\n"
            f"# 随手记 Inbox ({dt.strftime('%Y-%m')})\n\n"
            f"{date_hdr}\n\n"
            f"{bullet}"
        )
        target.write_text(header, encoding="utf-8")
    else:
        existing = target.read_text(encoding="utf-8", errors="replace")
        if date_hdr in existing:
            sep = "" if existing.endswith("\n") else "\n"
            target.write_text(existing + sep + bullet, encoding="utf-8")
        else:
            sep = "\n" if existing.endswith("\n") else "\n\n"
            target.write_text(f"{existing}{sep}{date_hdr}\n\n{bullet}", encoding="utf-8")

    safe_chown_path(target, note_root, uid=uid, gid=gid)
    rel_path = str(target.relative_to(note_root.resolve()))
    return {
        "rel_path": rel_path,
        "full_path": str(target),
        "size": target.stat().st_size,
        "time": dt.strftime("%Y-%m-%d %H:%M"),
    }


def append_note_daily(
    note_root: Path,
    content: str,
    *,
    section: str = "",
    uid: int = 5000,
    gid: int = 800,
    now: datetime | None = None,
) -> dict[str, Any]:
    """将一条记录或每日简报追加到 /note/nas-vault/日记/YYYY-MM-DD.md。"""
    clean = (content or "").strip()
    if not clean:
        raise ValueError("日记内容不能为空")
    if not note_root.is_dir():
        raise FileNotFoundError(f"笔记目录未挂载：{note_root}")

    dt = now or datetime.now()
    vault = note_root / "nas-vault" if (note_root / "nas-vault").is_dir() else note_root
    rel_dir = Path("nas-vault/日记") if vault != note_root else Path("日记")
    target = (note_root / rel_dir / f"{dt.strftime('%Y-%m-%d')}.md").resolve()
    target.parent.mkdir(parents=True, exist_ok=True)

    if not target.exists():
        front = (
            f"---\n"
            f"date: {dt.strftime('%Y-%m-%d')}\n"
            f"tags: [日记]\n"
            f"---\n\n"
            f"# {dt.strftime('%Y-%m-%d')} 日记\n\n"
        )
        target.write_text(front, encoding="utf-8")

    existing = target.read_text(encoding="utf-8", errors="replace")
    sep = "" if existing.endswith("\n") else "\n"
    if section:
        block = f"\n## {section}\n\n{clean}\n"
    else:
        entry_lines = clean.splitlines()
        ts = dt.strftime("%H:%M")
        if len(entry_lines) == 1:
            block = f"- `{ts}` {entry_lines[0]}\n"
        else:
            indented = "\n".join(f"  {ln}" for ln in entry_lines[1:])
            block = f"- `{ts}` {entry_lines[0]}\n{indented}\n"

    target.write_text(existing + sep + block, encoding="utf-8")
    safe_chown_path(target, note_root, uid=uid, gid=gid)
    rel_path = str(target.relative_to(note_root.resolve()))
    return {
        "rel_path": rel_path,
        "full_path": str(target),
        "size": target.stat().st_size,
        "date": dt.strftime("%Y-%m-%d"),
    }


# ==================== /video 占用、回收站与命名体检 ====================


def scan_video_du(video_root: Path, limit: int = 25) -> list[dict[str, Any]]:
    """按「分类/片名」两级统计 /video 目录占用（从大到小）。"""
    if not video_root.is_dir():
        return []
    base = video_root.resolve()
    rows: list[dict[str, Any]] = []
    for cat in sorted(base.iterdir()):
        if cat.name == ".trash" or cat.name.startswith("."):
            continue
        if cat.is_dir():
            children = [c for c in cat.iterdir() if not c.name.startswith(".")]
            if not children:
                rows.append({
                    "path": str(cat.relative_to(base)),
                    "category": cat.name,
                    "name": cat.name,
                    "size_bytes": 0,
                    "size_str": "0 B",
                    "is_dir": True,
                })
                continue
            for child in children:
                sz = dir_size(child)
                rows.append({
                    "path": str(child.relative_to(base)),
                    "category": cat.name,
                    "name": child.name,
                    "size_bytes": sz,
                    "size_str": fmt_size(sz),
                    "is_dir": child.is_dir(),
                })
        else:
            try:
                sz = cat.stat().st_size
            except OSError:
                sz = 0
            rows.append({
                "path": str(cat.relative_to(base)),
                "category": "根目录",
                "name": cat.name,
                "size_bytes": sz,
                "size_str": fmt_size(sz),
                "is_dir": False,
            })
    rows.sort(key=lambda r: r["size_bytes"], reverse=True)
    return rows[:limit]


def list_video_trash(video_root: Path, now_ts: float | None = None) -> dict[str, Any]:
    """列出 /video/.trash 回收站中所有批次与条目（含停留天数、原相对路径和大小）。"""
    trash_dir = video_root / ".trash"
    ts = now_ts if now_ts is not None else time.time()
    if not trash_dir.is_dir():
        return {"items": [], "total_bytes": 0, "total_str": "0 B", "oldest_days": 0.0}

    items: list[dict[str, Any]] = []
    total = 0
    oldest_days = 0.0
    trash_base = trash_dir.resolve()

    for batch in sorted(trash_base.iterdir(), reverse=True):
        try:
            mtime = batch.stat().st_mtime
        except OSError:
            mtime = ts
        # 优先从批次目录名 YYYYMMDD_HHMMSS 解析准确移入时间
        m = re.match(r"^(\d{8}_\d{6})$", batch.name)
        if m:
            try:
                mtime = datetime.strptime(m.group(1), "%Y%m%d_%H%M%S").timestamp()
            except ValueError:
                pass
        age_days = round(max(0.0, (ts - mtime) / 86400.0), 1)
        if age_days > oldest_days:
            oldest_days = age_days

        if batch.is_dir() and m:
            # 找到实际被移入的原条目（跳过中间空的分类包装目录，最多向下两级）
            found: list[Path] = []
            for lv1 in sorted(batch.iterdir()):
                if lv1.is_dir():
                    sub_entries = list(lv1.iterdir())
                    if sub_entries and all(e.is_dir() for e in sub_entries) and len(sub_entries) <= 10:
                        # 如 电视剧/某剧
                        found.extend(sub_entries)
                    else:
                        found.append(lv1)
                else:
                    found.append(lv1)
            if not found:
                # 空批次目录
                items.append({
                    "trash_rel": batch.name,
                    "original_rel": batch.name,
                    "batch": batch.name,
                    "size_bytes": 0,
                    "size_str": "0 B",
                    "age_days": age_days,
                    "deleted_at": datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M"),
                })
            else:
                for entry in found:
                    sz = dir_size(entry)
                    total += sz
                    t_rel = str(entry.resolve().relative_to(trash_base))
                    orig_rel = str(entry.resolve().relative_to(batch.resolve()))
                    items.append({
                        "trash_rel": t_rel,
                        "original_rel": orig_rel,
                        "batch": batch.name,
                        "size_bytes": sz,
                        "size_str": fmt_size(sz),
                        "age_days": age_days,
                        "deleted_at": datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M"),
                    })
        else:
            sz = dir_size(batch)
            total += sz
            items.append({
                "trash_rel": batch.name,
                "original_rel": batch.name,
                "batch": "",
                "size_bytes": sz,
                "size_str": fmt_size(sz),
                "age_days": age_days,
                "deleted_at": datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M"),
            })

    return {
        "items": items,
        "total_bytes": total,
        "total_str": fmt_size(total),
        "oldest_days": oldest_days,
    }


def _resolve_under(base: Path, rel: str) -> Path | None:
    clean = (rel or "").strip().lstrip("/")
    if not clean:
        return None
    root = base.resolve()
    target = (root / clean).resolve()
    if target == root:
        return None
    try:
        target.relative_to(root)
    except ValueError:
        return None
    return target


def _prune_empty_parents(path: Path, stop_at: Path) -> None:
    stop = stop_at.resolve()
    cur = path.resolve()
    while cur != stop and cur.parent != cur:
        try:
            if cur.is_dir() and not any(cur.iterdir()):
                cur.rmdir()
            else:
                break
        except OSError:
            break
        cur = cur.parent


def restore_video_trash_item(
    video_root: Path,
    trash_rel: str,
    *,
    uid: int = 5000,
    gid: int = 800,
) -> tuple[bool, str]:
    """将 /video/.trash/<trash_rel> 还原回 /video 对应原路径。"""
    trash_dir = video_root / ".trash"
    if not trash_dir.is_dir():
        return False, "回收站不存在"
    src = _resolve_under(trash_dir, trash_rel)
    if src is None or not src.exists():
        return False, f"回收站中未找到：{trash_rel}"

    rel_parts = Path(trash_rel.strip().lstrip("/")).parts
    if rel_parts and re.match(r"^\d{8}_\d{6}$", rel_parts[0]) and len(rel_parts) >= 2:
        orig_rel = str(Path(*rel_parts[1:]))
    else:
        orig_rel = str(Path(*rel_parts))

    dst = _resolve_under(video_root, orig_rel)
    if dst is None:
        return False, f"目标还原路径非法：{orig_rel}"
    if dst.exists():
        return False, f"目标路径已存在，为防覆盖未还原：/video/{orig_rel}"

    dst.parent.mkdir(parents=True, exist_ok=True)
    parent_before = src.parent
    shutil.move(str(src), str(dst))
    safe_chown_tree(dst, uid=uid, gid=gid)
    _prune_empty_parents(parent_before, trash_dir)
    return True, f"已从回收站还原至 /video/{orig_rel}"


def delete_video_trash_item(video_root: Path, trash_rel: str = "", *, empty_all: bool = False) -> tuple[bool, str]:
    """永久删除指定回收站条目，或清空整个 /video/.trash。"""
    trash_dir = video_root / ".trash"
    if not trash_dir.is_dir():
        return True, "/video/.trash 回收站当前为空"

    if empty_all:
        freed = dir_size(trash_dir)
        removed = 0
        for item in list(trash_dir.iterdir()):
            if item.is_dir() and not item.is_symlink():
                shutil.rmtree(item)
            else:
                item.unlink(missing_ok=True)
            removed += 1
        return True, f"已永久清空回收站（删除 {removed} 项，释放 {fmt_size(freed)}）"

    target = _resolve_under(trash_dir, trash_rel)
    if target is None or not target.exists():
        return False, f"未找到回收站条目：{trash_rel}"
    freed = dir_size(target)
    parent = target.parent
    if target.is_dir() and not target.is_symlink():
        shutil.rmtree(target)
    else:
        target.unlink(missing_ok=True)
    _prune_empty_parents(parent, trash_dir)
    return True, f"已永久删除 .trash/{trash_rel}（释放 {fmt_size(freed)}）"


def lint_video_library(video_root: Path, subdir: str = "", limit: int = 50) -> list[dict[str, Any]]:
    """扫描 /video 中可能导致海报墙刮削异常的命名或残留垃圾文件。"""
    if not video_root.is_dir():
        return []
    base = video_root.resolve()
    target = _resolve_under(base, subdir) if subdir.strip() else base
    if target is None or not target.is_dir():
        return []

    issues: list[dict[str, Any]] = []
    for root_dir, dirs, files in os.walk(target, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d != ".trash" and not d.startswith("."))
        cur_path = Path(root_dir).resolve()
        rel_dir = cur_path.relative_to(base)
        parts = rel_dir.parts
        top_cat = parts[0] if parts else ""

        for fname in sorted(files):
            if fname.startswith("."):
                continue
            fp = cur_path / fname
            rel_file = str((rel_dir / fname) if parts else Path(fname))
            ext = fp.suffix.lower()
            try:
                sz = fp.stat().st_size
            except OSError:
                sz = 0

            # 1. 广告/垃圾附属文件
            if ext in JUNK_EXTS or (ext == ".txt" and JUNK_NAME_RE.search(fname)):
                issues.append({
                    "kind": "junk_file",
                    "severity": "warn",
                    "path": rel_file,
                    "size_str": fmt_size(sz),
                    "reason": "疑似下载附带的广告/垃圾文件，可移入回收站清理",
                })
            elif ext in VIDEO_EXTS:
                # 2. 直接散落在分类根目录（无独立剧名/片名文件夹）
                if len(parts) <= 1:
                    issues.append({
                        "kind": "loose_video",
                        "severity": "info",
                        "path": rel_file,
                        "size_str": fmt_size(sz),
                        "reason": "视频直接放在分类根目录，建议移入独立剧名/电影目录便于海报墙刮削",
                    })
                # 3. 文件名含站名广告词
                elif JUNK_NAME_RE.search(fname):
                    issues.append({
                        "kind": "ad_tag",
                        "severity": "warn",
                        "path": rel_file,
                        "size_str": fmt_size(sz),
                        "reason": "文件名含下载站广告标记，可能干扰刮削匹配",
                    })
                # 4. 剧集/动漫目录内缺少季集编号
                elif top_cat in EPISODIC_CATS and not EPISODE_RE.search(fname):
                    issues.append({
                        "kind": "missing_episode",
                        "severity": "info",
                        "path": rel_file,
                        "size_str": fmt_size(sz),
                        "reason": f"位于「{top_cat}」但文件名缺少标准集号（如 S01E01）",
                    })

            if len(issues) >= limit:
                return issues
    return issues


# ==================== 下载器与追剧实时状态聚合 ====================


async def collect_media_summary(media_plugin: Any) -> dict[str, Any]:
    """并发汇总 qBittorrent / 迅雷 / Quark-Auto-Save 实时状态（单服务超时独立降级，绝不卡死页面）。"""

    async def _fetch_qb() -> dict[str, Any]:
        qb = getattr(media_plugin, "qb", None)
        if not qb or not getattr(qb, "is_configured", False):
            return {"online": False, "configured": False, "items": [], "active_count": 0, "total_speed": 0, "total_speed_str": "0 B/s"}
        try:
            items = await asyncio.wait_for(qb.list_torrents(limit=8), timeout=3.5)
            active = [
                t
                for t in items
                if (
                    int(t.get("dlspeed") or 0) > 0
                    or (
                        ("downloading" in str(t.get("state", "")).lower() or "dl" in str(t.get("state", "")).lower())
                        and "paused" not in str(t.get("state", "")).lower()
                        and "stopped" not in str(t.get("state", "")).lower()
                        and "stalled" not in str(t.get("state", "")).lower()
                    )
                )
            ]
            speed = sum(int(t.get("dlspeed") or 0) for t in items)
            return {
                "online": True,
                "configured": True,
                "total_count": len(items),
                "active_count": len(active),
                "total_speed": speed,
                "total_speed_str": f"{fmt_size(speed)}/s",
                "items": items[:6],
            }
        except Exception as exc:
            return {"online": False, "configured": True, "error": str(exc)[:120], "items": [], "active_count": 0, "total_speed": 0, "total_speed_str": "0 B/s"}

    async def _fetch_xunlei() -> dict[str, Any]:
        xl = getattr(media_plugin, "xunlei", None)
        if not xl:
            return {"online": False, "logged_in": False, "items": [], "active_count": 0, "total_speed": 0, "total_speed_str": "0 B/s"}
        try:
            tasks, meta = await asyncio.wait_for(xl.list_tasks(limit=8), timeout=3.5)
            active = [t for t in tasks if str(t.get("phase") or "") in {"PHASE_TYPE_RUNNING", "PHASE_TYPE_PENDING"}]
            speed = sum(int(t.get("speed") or 0) for t in tasks)
            return {
                "online": True,
                "logged_in": bool(meta.get("logged_in")),
                "username": str(meta.get("username") or ""),
                "is_vip": bool(meta.get("is_vip")),
                "vip_level": int(meta.get("vip_level") or 0),
                "total_count": len(tasks),
                "active_count": len(active),
                "total_speed": speed,
                "total_speed_str": f"{fmt_size(speed)}/s",
                "items": tasks[:6],
            }
        except Exception as exc:
            return {"online": False, "logged_in": False, "error": str(exc)[:120], "items": [], "active_count": 0, "total_speed": 0, "total_speed_str": "0 B/s"}

    async def _fetch_qas() -> dict[str, Any]:
        qas = getattr(media_plugin, "qas", None)
        if not qas:
            return {"online": False, "total_tasks": 0, "enabled_tasks": 0, "tasks": []}
        try:
            data = await asyncio.wait_for(qas.get_data(), timeout=3.5)
            tasklist = data.get("tasklist") or []
            tasks: list[dict[str, Any]] = []
            enabled_count = 0
            for t in tasklist:
                if not isinstance(t, dict):
                    continue
                is_on = not bool(t.get("disabled")) and bool(t.get("state", True))
                if is_on:
                    enabled_count += 1
                tasks.append({
                    "taskname": str(t.get("taskname") or ""),
                    "savepath": str(t.get("savepath") or ""),
                    "enabled": is_on,
                    "enddate": str(t.get("enddate") or ""),
                    "runweek": t.get("runweek"),
                    "addition_count": int(t.get("addition_count") or 0) if str(t.get("addition_count") or "").isdigit() else 0,
                })
            return {
                "online": True,
                "total_tasks": len(tasks),
                "enabled_tasks": enabled_count,
                "tasks": tasks[:10],
            }
        except Exception as exc:
            return {"online": False, "error": str(exc)[:120], "total_tasks": 0, "enabled_tasks": 0, "tasks": []}

    qb_res, xl_res, qas_res = await asyncio.gather(_fetch_qb(), _fetch_xunlei(), _fetch_qas())
    combined_speed = int(qb_res.get("total_speed") or 0) + int(xl_res.get("total_speed") or 0)
    return {
        "qb": qb_res,
        "xunlei": xl_res,
        "qas": qas_res,
        "total_download_speed": combined_speed,
        "total_download_speed_str": f"{fmt_size(combined_speed)}/s",
        "active_downloads": int(qb_res.get("active_count") or 0) + int(xl_res.get("active_count") or 0),
        "updated_at": time.time(),
    }
