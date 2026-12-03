#!/usr/bin/env python3
"""guard.py —— 设备互斥锁 + 活跃会话校验（代码硬约束，不靠 Agent 自觉）。

用户裁决 2026-12-03：「做减法。Agent 由于模型幻觉，无法做到像代码那么准确。」

## 为什么必须有（真实事故 #367，2026-12-01）

两个执行子 Agent 同时上了设备：G21 没 start 会话就直接 act，27 帧证据落进
`storage/evidence/_orphan/066–092`；G20 finish 后 G21 才 start #367 补录复核段。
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
      证据要么落进会话、要么根本不产生；`_orphan/` 从「静默兜底」变成
      「只可能来自 bug」。会话语义的接线点在 `common.guard_terminated`
      （act/observe/system/gesture/state/read/logcat 七个工具已在调它），
      本函数给不走 guard_terminated 的旁路（perm 写操作）用。

## 刻意不做的（减法）

  · 不按 serial 分锁 —— 这套工具层一次只管一台设备（android_env 单 serial）。
  · 不做 lease / fencing token —— 身份自报问题用「唯一 running 会话」已够，
    伪造者要恰好猜中 sid 且赶上指针窗口，收益配不上复杂度；多设备再补。
  · 不做常驻崩溃监视（层4）—— 另案。

holder 信息写 sidecar `device.lock.info`（锁文件本身永不写入，Windows
msvcrt 的字节范围锁与写同一文件会互相干扰）；争锁失败时读它报错，
进程崩溃留下的过期 info 以「锁现在能不能拿到」为准（probe_lock）。
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path

from runtime import STORAGE_DIR

LOCK_PATH = STORAGE_DIR / "device.lock"
INFO_PATH = STORAGE_DIR / "device.lock.info"
REJECT_LOG = STORAGE_DIR / "guard_rejections.log"

# 进程内只拿一次锁（模块级缓存 fd）。工具调用都是一次一进程，
# 「持有到进程退出」正是想要的语义：整个 act 期间（点按+settle+截图+dump）
# 都排他，进程退出 OS 自动释放。
_LOCK_FD: int | None = None
_LOCK_PID: int | None = None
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


def read_holder() -> dict | None:
    """尽力读 holder sidecar（争锁方报错用 / doctor 展示用）。可能是过期残留。"""
    try:
        return json.loads(INFO_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_holder(tool: str) -> None:
    sid = None
    try:
        from db import current_session
        sid = current_session()
    except Exception:  # noqa: BLE001
        pass
    try:
        INFO_PATH.parent.mkdir(parents=True, exist_ok=True)
        INFO_PATH.write_text(json.dumps({
            "pid": os.getpid(), "tool": tool, "session": sid,
            "ts": datetime.now().isoformat(timespec="seconds"),
            "argv": " ".join(str(a) for a in _argv_head()),
        }, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def _argv_head() -> list:
    import sys
    tail = [Path(a).name if a.endswith(".py") else a for a in sys.argv[:4]]
    return tail


def log_rejection(tool: str, reason: str) -> None:
    """拒绝留痕（doctor 读它回答『刚才谁被拦了』）。失败不外抛。"""
    try:
        REJECT_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(REJECT_LOG, "a", encoding="utf-8") as f:
            f.write("%s\t%s\t%d\t%s\n" % (
                datetime.now().isoformat(timespec="seconds"), tool,
                os.getpid(), reason))
    except OSError:
        pass


def recent_rejections(minutes: float = 30.0) -> list[str]:
    """最近 N 分钟的拒绝行（原样返回，doctor 展示尾部几条）。"""
    out: list[str] = []
    try:
        lines = REJECT_LOG.read_text(encoding="utf-8", errors="replace").splitlines()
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


def acquire_device_lock(tool: str, timeout: float = 8.0) -> None:
    """拿设备互斥锁，持有到进程退出。拿不到 → DeviceBusyError（响亮拒绝）。

    timeout 不是「排队时长」而是抖动容忍：正常串行使用时永远无争用；
    真出现争用几乎必然是并发 bug，等 8 秒再拒绝是给「上一进程的录屏/日志
    收尾」留的余量，不是让两个执行者轮流点屏。
    """
    global _LOCK_FD, _LOCK_PID
    if _LOCK_FD is not None and _LOCK_PID == os.getpid():
        return  # 同进程重入（act 内部再 connect/try_connect 的路径）
    if _LOCK_FD is not None:
        # fd 是 fork 前继承来的：对这个打开文件描述再加锁等于重入，骗过检查。
        # 直接在子进程开一条独立 fd（锁的是路径，fd 本身没用）。
        try:
            os.close(_LOCK_FD)
        except OSError:
            pass
        _LOCK_FD = None
    deadline = time.monotonic() + timeout
    while True:
        try:
            LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
            # ★ O_CLOEXEC 是防线的一部分，不是优化（2026-12-03 review 实证）：
            #   flock 挂在打开文件描述上，exec 出去的子进程若继承了这个 fd，
            #   它再 flock 等于重入（实测：独立 open 报 Errno 11，继承 fd 直接成功）
            #   → Windows 下 session start 起的 detached 录屏 worker 会把锁一直
            #   攥在手里，整条用例所有 connect() 被误拒。这里在源头掐掉。
            fd = os.open(str(LOCK_PATH), os.O_RDWR | os.O_CREAT | _CLOEXEC)
        except OSError as error:
            raise DeviceBusyError(f"设备锁打不开（{LOCK_PATH}）：{error}")
        if _try_lock(fd):
            _LOCK_FD = fd
            _LOCK_PID = os.getpid()
            _write_holder(tool)
            return
        os.close(fd)
        if time.monotonic() >= deadline:
            break
        time.sleep(0.2)
    holder = read_holder()
    who = "未知进程"
    if holder:
        who = "pid=%s tool=%s session=%s 起于 %s" % (
            holder.get("pid"), holder.get("tool"),
            holder.get("session"), holder.get("ts"))
    log_rejection(tool, f"device lock busy; holder={who}")
    raise DeviceBusyError(
        f"设备正被另一个进程操作（{who}），拒绝并发执行 {tool}。\n"
        "  一次只允许一个执行者在设备上干活 —— 两个执行者交错点屏会互相污染"
        "（#367 事故）。\n"
        "  你该做的：停下，不要重试，把这条拒绝原样报给主 Agent；\n"
        "  主 Agent 该做的：session.py doctor 看谁持锁/谁在 running，"
        "等它的完成通知再派下一个。")


def probe_lock() -> dict:
    """doctor 用：现在锁是空闲还是被持有（拿到就立刻放，不影响现场）。"""
    try:
        LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(LOCK_PATH), os.O_RDWR | os.O_CREAT)
    except OSError as error:
        return {"state": "error", "error": str(error)}
    if _try_lock(fd):
        _unlock(fd)
        os.close(fd)
        return {"state": "idle", "stale_holder": read_holder()}
    os.close(fd)
    return {"state": "held", "holder": read_holder()}


def require_active_session(tool: str, db=None) -> int:
    """fail-closed：没有「指针指向的 running 会话」就拒绝操作设备。

    返回 sid。db 可注入（测试用）；默认走 get_db()。
    与 guard_terminated 的分工：那边管「会话已终止/已收尾不许再写」，
    这边管「压根没会话不许上手」；guard_terminated 已内联同款判据，
    本函数给不经过它的旁路（perm_tool 的 grant/revoke）复用。
    """
    from db import current_session, get_db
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
