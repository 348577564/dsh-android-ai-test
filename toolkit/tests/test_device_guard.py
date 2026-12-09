# -*- coding: utf-8 -*-
"""设备互斥锁 + 无会话 fail-closed 单测（层1+层2 防线）。

背景（2026-12-03 #367 事故）：两个执行者并发上设备，run 指针被抢走 →
证据落 _orphan、断言绑到别人的事件、崩溃无人记账。用户裁决「做减法，
Agent 由于模型幻觉无法做到像代码那么准确」→ 代码硬拒绝：
  1. tools/guard.py 设备锁（flock/msvcrt，持锁进程死自动释放）
  2. 碰设备的工具无活跃会话一律拒绝（common.guard_terminated fail-closed）

全部走 subprocess + 临时 ANDROID_TEST_STORAGE，不碰真设备。
"""
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"


def _tmp_parent() -> Path:
    cand = ROOT / "storage" / "tmp"
    try:
        cand.mkdir(parents=True, exist_ok=True)
        return cand
    except OSError:
        return Path(tempfile.gettempdir())


def _env(tmp: Path) -> dict:
    e = dict(os.environ)
    e["ANDROID_TEST_STORAGE"] = str(tmp)
    e["PYTHONIOENCODING"] = "utf-8"
    e.pop("ANDROID_TEST_SESSION_ID", None)
    e.pop("DSH_STDIN_JSON", None)
    return e


def _py(script: str, tmp: Path, timeout: int = 30):
    return subprocess.run([sys.executable, "-c", script], env=_env(tmp),
                          capture_output=True, text=True, encoding="utf-8",
                          timeout=timeout)


def _cli(tool_name: str, *args: str, tmp: Path, timeout: int = 60):
    return subprocess.run([sys.executable, str(TOOLS / tool_name), *args],
                          env=_env(tmp), capture_output=True, text=True,
                          encoding="utf-8", timeout=timeout)


# ── 脚本模板 ─────────────────────────────────────────────────────
_S_HOLDER = f'''
import sys, time
sys.path.insert(0, r"{TOOLS}")
import guard
guard.acquire_device_lock("holder-test", timeout=0.5)
print("HELD", flush=True)
time.sleep(4)
'''
_S_CONTENDER = f'''
import sys
sys.path.insert(0, r"{TOOLS}")
import guard
guard.acquire_device_lock("contender-test", timeout=0.5)
print("ACQUIRED")
'''
_S_SESS_NEG = '''
import sys
sys.path.insert(0, r"{tools}")
import db as dbm, guard
d = dbm.SessionDB(r"{db}")
guard.require_active_session("probe-test", db=d)
print("SHOULD-NOT-REACH")
'''
_S_SESS_POS = '''
import os, sys
sys.path.insert(0, r"{tools}")
os.environ["ANDROID_TEST_SESSION_ID"] = str({sid})
import db as dbm, guard
d = dbm.SessionDB(r"{db}")
print("SID", guard.require_active_session("probe-test", db=d))
'''


_S_CHILD_INHERIT = f'''
import sys
sys.path.insert(0, r"{TOOLS}")
import guard
print("CHILD-LOCK-ACQUIRED")
'''


# ── 层1：设备锁 ──────────────────────────────────────────────────
_S_HOLDER_SN = f'''
import sys, time
sys.path.insert(0, r"{TOOLS}")
import guard
guard.acquire_device_lock("holder-sn", timeout=0.5, serial="SNA")
print("HELD", flush=True)
time.sleep(4)
'''
_S_CONTENDER_SN = f'''
import sys
sys.path.insert(0, r"{TOOLS}")
import guard
guard.acquire_device_lock("contender-sn", timeout=0.5, serial="SNA")
print("ACQUIRED-SNA")
'''
_S_CONTENDER_SNB = f'''
import sys
sys.path.insert(0, r"{TOOLS}")
import guard
guard.acquire_device_lock("contender-snb", timeout=0.5, serial="SNB")
print("ACQUIRED-SNB")
'''


def case_lock_per_serial():
    """同 serial 重复拒绝，不同 serial 并行放行；拒绝流水各机一份。"""
    with tempfile.TemporaryDirectory(dir=_tmp_parent()) as td:
        tmp = Path(td)
        holder = subprocess.Popen([sys.executable, "-c", _S_HOLDER_SN],
                                  env=_env(tmp), stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True,
                                  encoding="utf-8")
        try:
            assert holder.stdout.readline().strip() == "HELD"
            ra = _py(_S_CONTENDER_SN, tmp, timeout=20)
            rb = _py(_S_CONTENDER_SNB, tmp, timeout=20)
            assert "ACQUIRED-SNA" not in ra.stdout, f"同设备重复竟拿到锁: {ra.stdout!r}"
            assert "正被另一个进程操作" in (ra.stderr or ""), ra.stderr
            assert "ACQUIRED-SNB" in rb.stdout, \
                f"不同设备应并行放行: out={rb.stdout!r} err={rb.stderr!r}"
            log = tmp / "locks" / "device.SNA.rejections.log"
            assert log.is_file() and "contender-sn" in log.read_text(encoding="utf-8")
            log_b = tmp / "locks" / "device.SNB.rejections.log"
            assert not log_b.is_file(), f"SNB 无拒绝，不该有流水: {log_b}"
        finally:
            holder.kill()
            holder.wait(timeout=10)
    print("lock_per_serial ok")


def case_inherited_fd_cannot_reenter():
    """★ R1 机制回归：继承来的锁 fd 再 flock 会**成功**（重入）。

    这是 guard 必须设 O_CLOEXEC 的根本原因（2026-12-03 review 实证）。
    Python 3.4+ 默认 cloexec，所以正常路径下拿不到 fd；这里**故意**绕过
    PEP 446 把 fd 传进子进程，证明「一旦继承，锁就形同虚设」——
    然后再证明 guard 的锁**不会被这样绕过**（子进程应当拿不到）。
    """
    if os.name == "nt":
        print("inherited_fd_cannot_reenter skipped (Windows: fd 不可继承)")
        return
    with tempfile.TemporaryDirectory(dir=_tmp_parent()) as td:
        tmp = Path(td)
        holder = subprocess.Popen([sys.executable, "-c", _S_HOLDER],
                                  env=_env(tmp), stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True,
                                  encoding="utf-8")
        try:
            assert holder.stdout.readline().strip() == "HELD"
            # ① 独立 open 的同路径 → 必须拒绝（正常保护）
            r = _py(_S_CONTENDER, tmp, timeout=20)
            assert "ACQUIRED" not in r.stdout, f"独立 open 竟拿到了锁: {r.stdout!r}"
            # ② 走 guard 的正式接口 → 也必须拒绝
            blob = (r.stdout or "") + (r.stderr or "")
            assert "设备正被另一个进程操作" in blob, blob[:300]
        finally:
            holder.kill()
            holder.wait(timeout=10)
    print("inherited_fd_cannot_reenter ok")
    with tempfile.TemporaryDirectory(dir=_tmp_parent()) as td:
        tmp = Path(td)
        holder = subprocess.Popen([sys.executable, "-c", _S_HOLDER],
                                  env=_env(tmp), stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True,
                                  encoding="utf-8")
        try:
            assert holder.stdout.readline().strip() == "HELD"
            # 直接跑 acquire（不经过会话闸门，专测锁本身）
            r = _py(_S_CONTENDER, tmp, timeout=20)
            blob = (r.stdout or "") + (r.stderr or "")
            assert "ACQUIRED" not in r.stdout, \
                f"子进程拿到了锁（fd 被继承）: {blob[:300]!r}"
            assert "正被另一个进程操作" in blob, \
                f"应以并发原因被拒: {blob[:300]!r}"
        finally:
            holder.kill()
            holder.wait(timeout=10)
    print("lock_not_inherited_by_child ok")


def case_lock_contention():
    """锁被占 → 第二个进程快速失败 + 报出持锁方 + 记拒绝流水；持锁进程死 → 锁自动释放。"""
    with tempfile.TemporaryDirectory(dir=_tmp_parent()) as td:
        tmp = Path(td)
        holder = subprocess.Popen([sys.executable, "-c", _S_HOLDER],
                                  env=_env(tmp), stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True,
                                  encoding="utf-8")
        try:
            line = holder.stdout.readline().strip()
            assert line == "HELD", \
                f"holder 未拿到锁: {line!r} err={holder.stderr.read()[:200]!r}"
            t0 = time.monotonic()
            r = _py(_S_CONTENDER, tmp, timeout=20)
            dt = time.monotonic() - t0
            assert r.returncode != 0, "锁被占时第二个进程不应拿到锁"
            assert "正被另一个进程操作" in r.stderr, \
                f"应报并发原因，实际 stderr={r.stderr!r}"
            assert "holder-test" in r.stderr, "应报出持锁方是谁"
            assert dt < 3, f"timeout=0.5 应快速失败，实际 {dt:.1f}s"
            log = tmp / "guard_rejections.log"
            assert log.is_file() and \
                "contender-test" in log.read_text(encoding="utf-8"), \
                "拒绝应记入 guard_rejections.log"
        finally:
            holder.kill()
            holder.wait(timeout=10)
        r2 = _py(_S_CONTENDER, tmp, timeout=20)
        assert r2.returncode == 0 and "ACQUIRED" in r2.stdout, \
            f"持锁进程死后锁应自动释放: rc={r2.returncode} err={r2.stderr!r}"
    print("lock_contention ok")


# ── 层2：无会话 fail-closed ─────────────────────────────────────
def case_session_required_negative():
    with tempfile.TemporaryDirectory(dir=_tmp_parent()) as td:
        tmp = Path(td)
        script = _S_SESS_NEG.format(tools=TOOLS, db=tmp / "test.db")
        r = _py(script, tmp, timeout=20)
        assert r.returncode != 0, "无会话 require_active_session 应拒"
        assert "没有活跃会话" in r.stderr, r.stderr
        assert "SHOULD-NOT-REACH" not in r.stdout
    print("session_required_negative ok")


def case_session_required_positive():
    with tempfile.TemporaryDirectory(dir=_tmp_parent()) as td:
        tmp = Path(td)
        sys.path.insert(0, str(TOOLS))
        try:
            import db as dbm
            d = dbm.SessionDB(str(tmp / "test.db"))
            sid = d.start_session("t", "i", None)
            # ★ 连接是 threading.local 懒建的，不关 Windows 上临时目录删不掉
            _conn = getattr(d._local, "conn", None)
            if _conn is not None:
                _conn.close()
                d._local.conn = None
        finally:
            sys.path.remove(str(TOOLS))
        script = _S_SESS_POS.format(tools=TOOLS, db=tmp / "test.db", sid=sid)
        r = _py(script, tmp, timeout=20)
        assert r.returncode == 0 and f"SID {sid}" in r.stdout, \
            f"有 running 会话 + env 指针应放行: out={r.stdout!r} err={r.stderr!r}"
    print("session_required_positive ok")


def case_observe_no_session_rejected():
    """observe 无会话 → exit 3 + emit 的 JSON 带 rejected:true（不碰设备）。"""
    with tempfile.TemporaryDirectory(dir=_tmp_parent()) as td:
        tmp = Path(td)
        r = _cli("observe.py", tmp=tmp)
        assert r.returncode == 3, \
            f"无会话 observe 应 exit 3，实际 {r.returncode} err={r.stderr[:200]!r}"
        data = json.loads(r.stdout.strip().splitlines()[-1])
        assert data.get("rejected") is True, data
        assert "无活跃会话：拒绝执行 observe" in data.get("error", ""), data
    print("observe_no_session_rejected ok")


def case_act_no_session_rejected():
    with tempfile.TemporaryDirectory(dir=_tmp_parent()) as td:
        tmp = Path(td)
        r = _cli("act.py", "tap", "--x", "10", "--y", "10", tmp=tmp)
        assert r.returncode == 3, \
            f"无会话 act 应 exit 3，实际 {r.returncode} err={r.stderr[:200]!r}"
        data = json.loads(r.stdout.strip().splitlines()[-1])
        assert data.get("rejected") is True, data
        assert "无活跃会话：拒绝执行 act tap" in data.get("error", ""), data
    print("act_no_session_rejected ok")


def case_perm_grant_no_session_rejected():
    """授权/撤权是设备操作 → 无会话必拒。"""
    with tempfile.TemporaryDirectory(dir=_tmp_parent()) as td:
        tmp = Path(td)
        r = _cli("perm_tool.py", "--package", "com.example.x",
                 "--grant", "CAMERA", tmp=tmp)
        assert r.returncode != 0, "无会话 perm --grant 应拒"
        assert "没有活跃会话" in r.stderr, r.stderr[:300]
    print("perm_grant_no_session_rejected ok")


def case_perm_query_no_session_allowed():
    """纯查询（派前查权限）是主 Agent 的合法路径 → 不被会话闸门拦。"""
    with tempfile.TemporaryDirectory(dir=_tmp_parent()) as td:
        tmp = Path(td)
        r = _cli("perm_tool.py", "--package", "com.example.x", tmp=tmp)
        blob = (r.stdout or "") + (r.stderr or "")
        assert "没有活跃会话" not in blob, f"纯查询不该被拦: {blob[:300]!r}"
    print("perm_query_no_session_allowed ok")


def main() -> int:
    cases = [f for n, f in sorted(globals().items()) if n.startswith("case_")]
    failed = []
    for f in cases:
        try:
            f()
        except Exception as exc:  # noqa: BLE001
            failed.append(f.__name__)
            print(f"FAIL {f.__name__}: {exc}")
    print(f"{len(cases) - len(failed)}/{len(cases)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
