"""
磁盘空间扫描核心。

- 枚举 Windows 逻辑磁盘并获取容量（ctypes GetLogicalDrives + shutil.disk_usage）
- 用 os.scandir 递归统计目录大小（比 os.walk 快，且不跟随符号链接避免循环）
- 对规则解析出的清理目标计算占用空间
"""

from __future__ import annotations

import ctypes
import os
import shutil
from typing import Callable

# Windows 文件属性位：重解析点（junction / 目录联接 / 挂载点 / 符号链接）。
# Python 的 entry.is_symlink() 在 3.8 上对 junction 返回 False，必须靠此位识别，
# 否则会跟随 C:\Documents and Settings、AppData 下的 junctions 造成重复统计。
FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def _is_reparse(stat_result) -> bool:
    attrs = getattr(stat_result, "st_file_attributes", 0) or 0
    return bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)


def _file_identity(entry, stat_result):
    """
    返回 ((st_dev, st_ino), size)。inode 可用于硬链接去重；
    拿不到时返回 (None, size)，表示此文件照常计数但不参与去重。

    注意：Windows + Python 3.8 下 DirEntry.stat() 的 st_ino/st_dev 恒为 0，
    必须再调 os.stat(path) 才能拿到真实 inode（已实测硬链接双方 inode 相同）。
    Linux/macOS 上 DirEntry.stat() 自带有效 inode，无需额外系统调用。
    """
    size = stat_result.st_size
    dev = getattr(stat_result, "st_dev", 0)
    ino = getattr(stat_result, "st_ino", 0)
    if not ino:
        try:
            full = os.stat(entry.path, follow_symlinks=False)
            dev, ino = full.st_dev, full.st_ino
        except (OSError, PermissionError):
            return None, size
    return ((dev, ino) if ino else None), size


DRIVE_TYPES = {
    0: "未知", 1: "无效", 2: "可移动", 3: "本地磁盘",
    4: "网络驱动器", 5: "光盘", 6: "RAM 盘",
}


def _dos_device_path(letter: str) -> str:
    """QueryDosDeviceW 读取盘符对应的真实设备路径（传 'C:' 形式）。"""
    buf = ctypes.create_unicode_buffer(1024)
    try:
        if ctypes.windll.kernel32.QueryDosDeviceW(ctypes.c_wchar_p(letter), buf, 1024):
            return buf.value
    except Exception:
        pass
    return ""


def list_drives() -> list[dict]:
    """枚举 Windows 逻辑磁盘，返回容量信息。"""
    drives: list[dict] = []
    try:
        bitmask = ctypes.windll.kernel32.GetLogicalDrives()
    except Exception:
        # 非 Windows 兜底：仅检查 C:/
        bitmask = 0b1
    for i in range(26):
        if not (bitmask & (1 << i)):
            continue
        letter = f"{chr(ord('A') + i)}:\\"
        try:
            drive_type = ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(letter))
        except Exception:
            drive_type = 3
        # 跳过光驱与无效盘
        if drive_type in (1, 5):
            continue
        # 只保留真实本地磁盘：VPN/subst 等虚拟盘（如深信服 DosOccupyDrivePath）
        # 的 GetDriveType 也返回"本地磁盘"，但设备路径是 \??\C:\... 而非
        # \Device\HarddiskVolumeN，必须靠设备路径过滤，否则会多出 M:/N: 这类假盘。
        device_path = _dos_device_path(letter.rstrip("\\"))
        if not device_path.startswith("\\Device\\HarddiskVolume"):
            continue
        try:
            usage = shutil.disk_usage(letter)
        except Exception:
            continue
        drives.append({
            "device": letter,
            "type": DRIVE_TYPES.get(drive_type, "未知"),
            "total": usage.total,
            "used": usage.used,
            "free": usage.free,
            "percent": round(usage.used / usage.total * 100, 1) if usage.total else 0.0,
        })
    return drives


def dir_size(path: str, progress: Callable[[str], None] | None = None,
             stop_event=None, seen_files: set | None = None) -> tuple[int, int]:
    """
    递归统计目录大小。
    返回 (总字节数, 文件数)。
    使用 os.scandir 且不跟随符号链接，避免 junction 循环。
    stop_event 被置位时立即中止遍历。
    seen_files 可由调用方传入，用于跨目录/跨批次共享 inode 去重集合。
    """
    total = 0
    count = 0
    stack = [path]
    visited: set[str] = set()
    if seen_files is None:
        seen_files = set()  # inode 去重：同一物理文件只计一次
    while stack:
        if stop_event is not None and stop_event.is_set():
            break
        current = stack.pop()
        norm = os.path.normcase(os.path.abspath(current))
        if norm in visited:
            continue
        visited.add(norm)
        if progress:
            progress(current)
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        st = entry.stat(follow_symlinks=False)
                        # 跳过符号链接与 junction/挂载点（后者 is_symlink() 为 False
                        # 但带 REPARSE_POINT 属性），避免重复统计同一份数据
                        if _is_reparse(st):
                            continue
                        if entry.is_file(follow_symlinks=False):
                            ident, size = _file_identity(entry, st)
                            if ident is not None:
                                if ident in seen_files:
                                    continue  # 硬链接：物理上同一份，不重复计数
                                seen_files.add(ident)
                            total += size
                            count += 1
                        elif entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                    except (OSError, PermissionError):
                        continue
        except (OSError, PermissionError):
            continue
    return total, count


def file_size(path: str) -> int:
    """单文件大小。"""
    try:
        return os.path.getsize(path)
    except (OSError, PermissionError):
        return 0


def measure_paths(paths: list[str], target: str,
                  progress: Callable[[str], None] | None = None,
                  stop_event=None) -> tuple[int, int]:
    """
    按规则的 target 类型统计一组路径的占用。
    target="contents" -> 统计目录内所有内容
    target="self" -> 统计匹配到的文件自身
    """
    total = 0
    count = 0
    for p in paths:
        if stop_event is not None and stop_event.is_set():
            break
        if target == "self" and os.path.isfile(p):
            total += file_size(p)
            count += 1
        elif os.path.isdir(p):
            size, n = dir_size(p, progress, stop_event)
            total += size
            count += n
        elif os.path.isfile(p):
            total += file_size(p)
            count += 1
    return total, count


def format_bytes(size: int) -> str:
    """人类可读的大小。"""
    if size < 1024:
        return f"{size} B"
    units = ["KB", "MB", "GB", "TB"]
    value = float(size)
    for unit in units:
        value /= 1024
        if value < 1024:
            return f"{value:.2f} {unit}"
    return f"{value:.2f} PB"


def human_total_for_rule(rule: dict, paths: list[str]) -> str:
    """便捷：给规则算总大小并格式化。"""
    size, _ = measure_paths(paths, rule.get("target", "contents"))
    return format_bytes(size)


def scan_folder_usage(root: str, min_size: int = 0, stop_event=None,
                      progress: Callable[[str], None] | None = None,
                      on_update=None) -> list[tuple[str, int, int]]:
    """
    一次遍历统计磁盘上每个文件夹的实际占用空间（后序累加）。
    返回 [(路径, 总字节, 文件数), ...]，按占用降序排列。
    - 目录占用 = 自身文件 + 所有子目录占用之和
    - 不跟随符号链接/junction，visited 防循环
    - min_size 过滤过小的目录（默认 0 不过滤）
    - progress 每扫描 100 个目录回调一次，避免 UI 队列堆积
    - on_update(path, size, count, done) 流式回调：
        * 遍历过程中持续推送目录「当前累计」值（done=False）
        * 目录遍历完成时推送最终值（done=True）
      UI 据此边扫描边展示、大小逐步累加。回调内部已按目录节流。
    """
    usage: dict[str, tuple[int, int]] = {}
    visited: set[str] = set()
    seen_files: set[tuple] = set()  # inode 去重：同一物理文件只计一次
    counter = [0]

    def emit(path: str, total: int, count: int, done: bool):
        if on_update:
            on_update(path, total, count, done)

    def walk(path: str) -> tuple[int, int]:
        if stop_event is not None and stop_event.is_set():
            return 0, 0
        norm = os.path.normcase(os.path.abspath(path))
        if norm in visited:
            return 0, 0
        visited.add(norm)
        counter[0] += 1
        if progress and counter[0] % 100 == 0:
            progress(path)
        total = 0
        count = 0
        # 回调节流基准：只有累计值相对上次推送变化 >= step 才 emit，
        # 避免"每完成一个子目录就回调"导致的回调风暴（大目录上千子目录时尤其严重）
        step = max(1024 * 1024, min_size) if on_update else 0
        last_emitted = [0]
        emit(path, 0, 0, False)  # 发现目录，初始为 0
        try:
            with os.scandir(path) as entries:
                children = []
                for entry in entries:
                    try:
                        st = entry.stat(follow_symlinks=False)
                        # 跳过 junction/挂载点/符号链接，防止把 AppData 等目录
                        # 通过多个联接重复计入，导致汇总大于磁盘实际已用空间
                        if _is_reparse(st):
                            continue
                        if entry.is_file(follow_symlinks=False):
                            ident, size = _file_identity(entry, st)
                            if ident is not None:
                                if ident in seen_files:
                                    continue  # 硬链接：物理上同一份，不重复计数
                                seen_files.add(ident)
                            total += size
                            count += 1
                        elif entry.is_dir(follow_symlinks=False):
                            children.append(entry.path)
                    except (OSError, PermissionError):
                        continue
            # 扫完自身文件后推一次当前值
            if total - last_emitted[0] >= step:
                emit(path, total, count, False)
                last_emitted[0] = total
            for child in children:
                if stop_event is not None and stop_event.is_set():
                    break
                s, c = walk(child)
                total += s
                count += c
                # 累计增长达到 step 才推送，显著减少回调次数
                if total - last_emitted[0] >= step:
                    emit(path, total, count, False)
                    last_emitted[0] = total
        except (OSError, PermissionError):
            return 0, 0
        usage[path] = (total, count)
        emit(path, total, count, True)  # 定稿
        return total, count

    walk(root)
    result = [(p, s, c) for p, (s, c) in usage.items() if s >= min_size]
    result.sort(key=lambda x: -x[1])
    return result
