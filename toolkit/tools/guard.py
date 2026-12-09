#!/usr/bin/env python3
"""guard.py —— 设备互斥锁 + 活跃会话校验（代码硬约束，不靠 Agent 自觉）。

用户裁决 2026-12-03：「做减法。Agent 由于模型幻觉，无法做到像代码那么准确。」

## 为什么必须有（真实事故 #367，2026-12-01）

两个执行子 Agent 同时上了设备：G21 没 start 会话就直接 act，27 帧证据落进
证据散落在会话 066–092 名下；G20 finish 后 G21 才 start #367 补录复核段。
结果 #367 的事件流与 summary 完全错位、联想设置崩溃漏报成 PASS，
人工对账三轮才定位。此前「一次只派一个执行者」全靠主 Agent 自觉，
自觉被连续穿透（G21 越权 + 主 Agent 验收漏检 + 崩溃口径空窗）。

## 两道原语（接线点在 common.py / perm_tool.py）

  层1 `acquire_device_lock(tool)` —— 设备互斥 flock：
      任一时刻只允许一个进程操作设备。**抢不到锁＝响亮拒绝，不排队**
      （排队＝默许两个执行者交错点屏，那正是事故本身）。
      flock 跟进程生命周期走：子 Agent 被杀 → OS 自动释放，不会泄漏死锁。
      进程内模块级 fd 缓存 → 同进程重复调用（act 内部再 try_connect）不死锁。

  层2 `require_active_session(tool)` —— 无会话拒绝设备操作：
      证据要么落进会话、要么根本不产生；loose 区从「静默兜底」变成
      「只可能来自 bug」。会话语义的接线点在 `common.guard_terminated`
      （act/observe/system/gesture/state/read/logcat 七个工具已在调它），
      本函数给不走 guard_terminated 的旁路（perm 写操作）用。

## 多设备（2026-12-09）

  锁按 serial 分文件：`locks/device.{SN}.lock` + 同名 `.info`。
  同设备重复仍拒绝、跨设备并行放行。**serial=None 是过渡兼容**：
  走旧 `device.lock`，只保证单设备语义；新代码一律传 serial。
  holder sidecar 与锁文件同名加 `.info`（锁文件本身永不写入，Windows
  msvcrt 的字节范围锁与写同一文件会互相干扰）；争锁失败时读它报错，
  进程崩溃留下的过期 info 以「锁现在能不能拿到」为准（probe_lock）。

## 刻意不做的（减法）

  · 不做 lease / fencing token —— 身份自报问题用「唯一 running 会话」已够，
    伪造者要恰好猜中 sid 且赶上指针窗口，收益配不上复杂度。
  · 不做常驻崩溃监视（层4）—— 另案。
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path

from runtime import STORAGE_DIR

LOCKS_DIR = STORAGE_DIR / "locks"
LEGACY_LOCK_PATH = STORAGE_DIR / "device.lock"
LEGACY_REJECT_LOG = STORAGE_DIR / "guard_rejections.log"


def _paths(serial: str | None) -> tuple[Path, Path, Path]:
    """一机一套锁/info/拒绝流水。serial=None 走旧路径（单设备过渡兼容）。"""
    if not serial:
        return (LEGACY_LOCK_PATH,
                LEGACY_LOCK_PATH.with_suffix(".lock.info"),
                LEGACY_REJECT_LOG)
    base = LOCKS_DIR / f"device.{serial}.lock"
    return base, base.with_suffix(".lock.info"), LOCKS_DIR / f"device.{serial}.rejections.log"


# 进程内每台设备只拿一次锁（模块级缓存 fd，按 serial 分）。工具调用都是
# 一次一进程，「持有到进程退出」正是想要的语义：整个 act 期间（点按+settle
# +截图+dump）都排他，进程退出 OS 自动释放。
_LOCK_FDS: dict[str | None, int] = {}
_LOCK_PIDS: dict[str | None, int] = {}
# Windows 没有 O_CLOEXEC（fd 默认不可继承）；POSIX 上必须显式给
_CLOEXEC = getattr(os, 'O_CLOEXEC', 0)


class DeviceBusyError(SystemExit):
    """设备锁被别的进程持有。继承 SystemExit：任何调用栈里冒泡出去
    都是「打印消息 + 退出码 1」的干净 CLI 行为，不需要层层 try。"""


class SessionRequiredError(SystemExit):
    """没有活跃会话却想操作设备（fail-closed 拒绝）。"""


# ── 平台差异：POSIX flock / Windows msvcrt ─────────────────────────
try:
    import fcntl

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    def _unlock(fd: int) -> None:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
except ImportError:  # Windows
    import msvcrt

    def _try_lock(fd: int) -> bool:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False

    def _unlock(fd: int) -> None:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass


def read_holder(serial: str | None = None) -> dict | None:
    """尽力读 holder sidecar（争锁方报错用 / doctor 展示用）。可能是过期残留。"""
    _, info, _ = _paths(serial)
    try:
        return json.loads(info.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_holder(tool: str, serial: str | None) -> None:
    sid = None
    try:
        from db import current_session
        sid = current_session(serial)
    except Exception:  # noqa: BLE001
        try:
            from db import current_session
            sid = current_session()
        except Exception:  # noqa: BLE001
            pass
    _, info, _ = _paths(serial)
    try:
        info.parent.mkdir(parents=True, exist_ok=True)
        info.write_text(json.dumps({
            "pid": os.getpid(), "tool": tool, "session": sid,
            "serial": serial,
            "ts": datetime.now().isoformat(timespec="seconds"),
            "argv": " ".join(str(a) for a in _argv_head()),
        }, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def _argv_head() -> list:
    import sys
    tail = [Path(a).name if a.endswith(".py") else a for a in sys.argv[:4]]
    return tail


def log_rejection(tool: str, reason: str, serial: str | None = None) -> None:
    """拒绝留痕（doctor 读它回答『刚才谁被拦了』）。失败不外抛。"""
    try:
        _, _, reject = _paths(serial)
        reject.parent.mkdir(parents=True, exist_ok=True)
        with open(reject, "a", encoding="utf-8") as f:
            # 多设备（S7b）：每行带 serial= 前缀，日志混看也能归因到设备。
            f.write("%s\tserial=%s\t%s\t%d\t%s\n" % (
                datetime.now().isoformat(timespec="seconds"),
                serial or "-", tool, os.getpid(), reason))
    except OSError:
        pass


def recent_rejections(minutes: float = 30.0, serial: str | None = None) -> list[str]:
    """最近 N 分钟的拒绝行（原样返回，doctor 展示尾部几条）。"""
    out: list[str] = []
    try:
        _, _, reject = _paths(serial)
        lines = reject.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return out
    cutoff = time.time() - minutes * 60
    for line in lines:
        try:
            ts = datetime.fromisoformat(line.split("\t", 1)[0][:19]).timestamp()
        except (ValueError, IndexError):
            continue
        if ts >= cutoff:
            out.append(line)
    return out


def acquire_device_lock(tool: str, timeout: float = 8.0,
                        serial: str | None = None) -> None:
    """拿设备互斥锁，持有到进程退出。拿不到 → DeviceBusyError（响亮拒绝）。

    timeout 不是「排队时长」而是抖动容忍：正常串行使用时永远无争用；
    真出现争用几乎必然是并发 bug，等 8 秒再拒绝是给「上一进程的录屏/日志
    收尾」留的余量，不是让两个执行者轮流点屏。
    serial 分锁：同设备重复仍拒绝，跨设备并行放行。
    """
    lock_path, _, _ = _paths(serial)
    locked = _LOCK_FDS.get(serial)
    if locked is not None and _LOCK_PIDS.get(serial) == os.getpid():
        return  # 同进程同设备重入（act 内部再 connect/try_connect 的路径）
    if locked is not None:
        # fd 是 fork 前继承来的：对这个打开文件描述再加锁等于重入，骗过检查。
        # 直接在子进程开一条独立 fd（锁的是路径，fd 本身没用）。
        try:
            os.close(locked)
        except OSError:
            pass
        _LOCK_FDS.pop(serial, None)
        _LOCK_PIDS.pop(serial, None)
    deadline = time.monotonic() + timeout
    while True:
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            # ★ O_CLOEXEC 是防线的一部分，不是优化（2026-12-03 review 实证）：
            #   flock 挂在打开文件描述上，exec 出去的子进程若继承了这个 fd，
            #   它再 flock 等于重入（实测：独立 open 报 Errno 11，继承 fd 直接成功）
            #   → Windows 下 session start 起的 detached 录屏 worker 会把锁一直
            #   攥在手里，整条用例所有 connect() 被误拒。这里在源头掐掉。
            fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT | _CLOEXEC)
        except OSError as error:
            raise DeviceBusyError(f"设备锁打不开（{lock_path}）：{error}")
        if _try_lock(fd):
            _LOCK_FDS[serial] = fd
            _LOCK_PIDS[serial] = os.getpid()
            _write_holder(tool, serial)
            return
        os.close(fd)
        if time.monotonic() >= deadline:
            break
        time.sleep(0.2)
    holder = read_holder(serial)
    who = "未知进程"
    if holder:
        who = "pid=%s tool=%s session=%s 起于 %s" % (
            holder.get("pid"), holder.get("tool"),
            holder.get("session"), holder.get("ts"))
    log_rejection(tool, f"device lock busy; holder={who}", serial)
    raise DeviceBusyError(
        f"设备 {serial or '（默认）'} 正被另一个进程操作（{who}），"
        f"拒绝并发执行 {tool}。\n"
        "  一次只允许一个执行者在设备上干活 —— 两个执行者交错点屏会互相污染"
        "（#367 事故）。\n"
        "  你该做的：停下，不要重试，把这条拒绝原样报给主 Agent；\n"
        "  主 Agent 该做的：session.py doctor 看谁持锁/谁在 running，"
        "等它的完成通知再派下一个。")


def probe_lock(serial: str | None = None) -> dict:
    """doctor 用：现在锁是空闲还是被持有（拿到就立刻放，不影响现场）。"""
    lock_path, _, _ = _paths(serial)
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT)
    except OSError as error:
        return {"state": "error", "error": str(error)}
    if _try_lock(fd):
        _unlock(fd)
        os.close(fd)
        return {"state": "idle", "stale_holder": read_holder(serial)}
    os.close(fd)
    return {"state": "held", "holder": read_holder(serial)}


def require_active_session(tool: str, db=None,
                           serial: str | None = None) -> int:
    """fail-closed：没有「指针指向的 running 会话」就拒绝操作设备。

    返回 sid。db 可注入（测试用）；默认走 get_db()。serial 指定时读该设备的
    独立指针；不指定走默认（多设备下 db 会报错不猜）。
    与 guard_terminated 的分工：那边管「会话已终止/已收尾不许再写」，
    这边管「压根没会话不许上手」；guard_terminated 已内联同款判据，
    本函数给不经过它的旁路（perm_tool 的 grant/revoke）复用。
    """
    from db import current_session, get_db
    try:
        sid = current_session(serial)
    except Exception:  # noqa: BLE001  老 db 没 serial 参数
        sid = current_session()
    if not sid:
        log_rejection(tool, "no active session")
        raise SessionRequiredError(
            f"没有活跃会话，拒绝执行 {tool}（工具层 fail-closed，2026-12-03 起）。\n"
            "  设备操作必须先开会话：session.py start --case <编号>；\n"
            "  只想探测环境（不碰 UI）用 android_env，它不需要会话。")
    dbase = db if db is not None else get_db()
    try:
        row = dbase._conn().execute(
            "SELECT status FROM sessions WHERE id=?", (sid,)).fetchone()
        status = row["status"] if row else None
    except Exception:  # noqa: BLE001
        status = None
    if status != "running":
        log_rejection(tool, f"session #{sid} not running (status={status})")
        raise SessionRequiredError(
            f"当前指针指向会话 #{sid}，但它不是 running（status={status}），"
            f"拒绝执行 {tool}。\n"
            "  指针泄漏（finish 中途失败）或会话已被收尾 —— "
            "session.py doctor 看现场，reap/abandon 清理后重开。")
    return sid
