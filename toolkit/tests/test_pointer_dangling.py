# -*- coding: utf-8 -*-
"""会话指针悬空回归（2026-12-10 会话 #15 事故复盘）。

事故链：有人对库里不存在的号执行了 `resume --id 16` → 三条 UPDATE 全部命中 0 行
静默通过，只有 `set_current(16)` 真写进了指针文件 → 正在跑的 #15 的指针被顶掉。
之后不带 --id 的 `check` 拿着 #16 往下走，报出来的是误导性的「这条用例的原文里
解析不出预期结果段」；而 #15 收尾时 `clear_current(15)` 因值不匹配直接 return，
悬空的 16 永远留在盘上。

回归点：
  1. resume 不存在的号 → 非零退出、说清不存在、一个指针文件都不写；真实号仍放行。
  2. 指针悬空 → check 报「指针悬空」（不再是那句误导话）并把悬空值按值抹掉；
     drop_pointer_value 不碰别的设备的活指针；指针指向活会话时正路不误伤。
  3. 指针文件里是垃圾字节 → clear_current 不抛 ValueError。
  4. --handle 对不上 → 拒绝写入（对得上不误伤）。
  5. delete_session（测试台删记录）必须连带抹掉指向该号的指针。
  6. 指针指向一条**已收尾**的会话 → 同样拒绝 + 自愈（真实现场：库里最大号 17
     是条 11:44 就 BLOCKED 收尾的 diag 会话，机器级指针里还写着它）。
  7. 写入侧（start 带 serial）与清除侧（按值抹）必须能对上 —— 当年一个写
     current_session、一个清 current_session.<SN>，两头不是同一个文件。
不需要设备、不碰真库：临时 ANDROID_TEST_STORAGE + 临时 SessionDB。
"""
import io
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

try:
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
except (AttributeError, ValueError):
    pass

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent

# 必须在 import db 之前设：STORAGE_DIR 是 import 时解析的

def _fresh_tmp() -> Path:
    """Plain os.mkdir under storage/tmp. mkdtemp/TemporaryDirectory build 0o700
    dirs which the sandbox cannot create children into (WinError 5 on this box)."""
    base = ROOT / "storage" / "tmp"
    base.mkdir(parents=True, exist_ok=True)
    for _ in range(50):
        cand = base / ("pointer_dangling_" + uuid.uuid4().hex[:8])
        try:
            cand.mkdir()
            return cand
        except FileExistsError:
            continue
    raise RuntimeError("no tmp dir")


_TMP_ROOT = _fresh_tmp()
os.environ["ANDROID_TEST_STORAGE"] = str(_TMP_ROOT)
os.environ.pop("ANDROID_TEST_SESSION_ID", None)

sys.path.insert(0, str(ROOT / "tools"))
import db as dbm  # noqa: E402

SESSION = ROOT / "tools" / "session.py"
CASE_MD = (ROOT / "assets" / "cases" / "com.zui.calendar"
           / "com.zui.calendar_搜索事件_40.md")
FAILS = []


def check(name, cond, note=""):
    print(("  ok  " if cond else "  FAIL") + "  " + name
          + ("   [" + str(note) + "]" if note and not cond else ""))
    if not cond:
        FAILS.append(name)


def _cli(*argv, timeout=120):
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("ANDROID_TEST_SESSION_ID", None)
    return subprocess.run([sys.executable, str(SESSION), *argv], env=env,
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout)


def _blob(r):
    return (r.stdout or "") + (r.stderr or "")


def _wipe_pointers():
    for p in dbm.pointer_files():
        p.unlink(missing_ok=True)


_OPEN = []


def _opendb():
    d = dbm.SessionDB(_TMP_ROOT / "test.db")
    _OPEN.append(d)
    return d


def _close(d):
    """把这一进程的 sqlite 连接关掉再走 subprocess —— WAL 下写锁会独占，
    子进程会撞 database is locked。关完下次用会自动重连（threading.local 懒建）。"""
    conn = getattr(getattr(d, "_local", None), "conn", None)
    if conn is not None:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
        d._local.conn = None


# ── 1. resume 不再能把不存在的号写进指针 ─────────────────────────
def test_resume_rejects_unknown_id():
    _wipe_pointers()
    d = _opendb()
    real = d.start_session("真会话", CASE_MD.read_text(encoding="utf-8"), None)
    _close(d)
    ghost = real + 900

    r = _cli("resume", "--id", str(ghost))
    blob = _blob(r)
    check("resume 不存在的号 → 非零退出", r.returncode != 0, blob[:200])
    check("报错说清「库里不存在」", "不存在" in blob, blob[:200])
    check("没有留下悬空指针文件", dbm.pointer_files() == [],
          [p.name for p in dbm.pointer_files()])
    d2 = _opendb()
    check("真会话状态没被顺手改动",
          (d2.get_session(real) or {}).get("status") == "running")
    _close(d2)

    r2 = _cli("resume", "--id", str(real))
    check("resume 真实号仍然可用（没把功能一起关掉）",
          r2.returncode == 0, _blob(r2)[:200])
    check("resume 真实号会把指针指向它", dbm.current_session() == real,
          dbm.current_session())
    return real


# ── 2. 悬空指针：诚实报错 + 自愈，且不误伤正路 ───────────────────
def test_dangling_pointer(real_sid):
    ghost = real_sid + 900
    dbm.set_current(ghost)               # 复现事故现场：指针写着库里没有的号
    r = _cli("check", "--expect-id", "1", "--status", "PASS", "--actual", "看到了")
    blob = _blob(r)
    check("悬空指针下 check 非零退出", r.returncode != 0, blob[:250])
    check("报错点是「指针悬空」，不是那句误导话",
          "悬空" in blob and "解析不出" not in blob, blob[:250])
    check("提示给了下一步（list / --id）",
          "session.py list" in blob and "--id" in blob, blob[:250])
    check("悬空指针已被自愈抹掉", dbm.current_session() is None,
          dbm.current_session())

    # 只按值抹：另一台设备的活指针（值不同）不能被误清。
    #   指针文件手写：只有一份指针时 `_current_file(None)` 会沿用它（单设备无歧义），
    #   用 set_current(sid, serial) 再 set_current(ghost) 会把前者覆盖掉，凑不出两份。
    (dbm.STORAGE_DIR / "current_session.SN_A").write_text(str(real_sid), encoding="utf-8")
    (dbm.STORAGE_DIR / "current_session.SN_B").write_text(str(ghost), encoding="utf-8")
    n = dbm.drop_pointer_value(ghost)
    check("drop_pointer_value 只抹值匹配的那一份", n == 1, n)
    check("值不同的那份指针没被碰",
          dbm.current_session("SN_A") == real_sid
          and not (dbm.STORAGE_DIR / "current_session.SN_B").exists(),
          [(q.name, q.read_text()) for q in dbm.pointer_files()])
    _wipe_pointers()

    # 正路：指针指向活会话 → 走到证据闸门（说明 sid 解析与清单都在工作）
    dbm.set_current(real_sid)
    r2 = _cli("check", "--expect-id", "1", "--status", "PASS", "--actual", "看到了")
    blob2 = _blob(r2)
    check("活指针下 check 走到证据闸门（正路未被误伤）",
          "证据" in blob2 or "事件" in blob2, blob2[:250])
    check("活指针下 check 不再提悬空", "悬空" not in blob2, blob2[:250])
    _wipe_pointers()

    # --id 直接给错号：报错清楚，且不碰任何指针
    r3 = _cli("finish", "--id", str(ghost), "--status", "PASS", "--summary", "x")
    check("--id 给了库里没有的号 → 非零退出并说清",
          r3.returncode != 0 and "不存在" in _blob(r3), _blob(r3)[:250])
    check("--id 给错号时不动指针文件", dbm.pointer_files() == [],
          [p.name for p in dbm.pointer_files()])


# ── 3. 指针文件里是垃圾字节 ──────────────────────────────────────
def test_garbage_pointer_bytes():
    _wipe_pointers()
    f = dbm._current_file()
    f.write_text("abc", encoding="utf-8")
    check("垃圾指针不当成会话号", dbm.current_session() is None,
          dbm.current_session())
    r = _cli("check", "--expect-id", "1", "--status", "PASS", "--actual", "x")
    check("垃圾指针下 check 报「没有进行中的会话」（不抛 traceback）",
          r.returncode != 0 and "没有进行中的会话" in _blob(r)
          and "Traceback" not in _blob(r), _blob(r)[:250])
    dbm.clear_current(None)
    r2 = _cli("current")
    check("clear_current(None) 能抹掉垃圾指针",
          not f.exists() and r2.returncode == 0, _blob(r2)[:200])
    _wipe_pointers()


# ── 4. --handle：句柄对不上就一个字都不写 ──────────────────────────
# 缺陷现场（2026-12-10 用例 05 那轮）：执行者照派发话术写
#   `session.py check --handle 11 ...`，撞的是 argparse 的「unrecognized
#   arguments: --handle」—— 子命令行根本没这个参数（校验逻辑在
#   _sid_or_exit 里早写好了，参数没接上）。句柄是「这条结论属于哪条
#   用例」的唯一凭证：不校验时指针一漂移就把结论写进别人会话。
def test_handle_mismatch(real_sid):
    _wipe_pointers()
    dbm.set_current(real_sid)
    r = _cli("check", "--expect-id", "1", "--status", "PASS",
             "--actual", "看到了", "--handle", str(real_sid + 500))
    blob = _blob(r)
    check("--handle 不再是 unrecognized 参数", "unrecognized" not in blob, blob[:250])
    check("--handle 与实际会话不符 → 非零退出", r.returncode != 0, blob[:250])
    check("报错点明「句柄不符」", "句柄" in blob, blob[:250])
    d = _opendb()
    check("不符时一个字都没写进会话", (d.findings_of(real_sid) or []) == [],
          d.findings_of(real_sid))
    _close(d)

    r2 = _cli("check", "--expect-id", "1", "--status", "PASS",
              "--actual", "看到了", "--handle", str(real_sid))
    b2 = _blob(r2)
    check("--handle 对得上时不被误伤（照旧走到证据闸门）",
          "句柄不符" not in b2 and ("证据" in b2 or "事件" in b2), b2[:250])
    _wipe_pointers()

# ── 5. 测试台删会话必须跟着清指针 ────────────────────────────────
# 事故现场：#15 报回「跑到一半 current 变成 16，库里根本没有 16」；现在（13:57）
# 真库最大号是 15，机器级指针里写的却是 17。悬空号的来源就是测试台删记录：
# db.delete_session 删了 sessions 行，没碰 storage/current_session*。
def test_delete_session_clears_pointer():
    _wipe_pointers()
    d = _opendb()
    txt = CASE_MD.read_text(encoding="utf-8")
    sid = d.start_session("会被删掉的会话", txt, None)
    dbm.set_current(sid)
    check("删之前指针指着它", dbm.current_session() == sid, dbm.current_session())
    r = d.delete_session(sid, remove_evidence=False)
    check("delete_session 删掉了行", r.get("ok"), r)
    check("删完指针一起清空（不再留悬空号）",
          dbm.current_session() is None, dbm.current_session())

    # 删别的会话不能把别人的排队号牵连掉（只按值抹）
    live = d.start_session("还在跑的会话", txt, None)
    doomed = d.start_session("另一条要删的", txt, None)
    dbm.set_current(live)
    d.delete_session(doomed, remove_evidence=False)
    check("删别的号不会误清当前指针", dbm.current_session() == live,
          dbm.current_session())
    _wipe_pointers()

# ── 6. 指针指向「已收尾」的会话：也是悬空号 ────────────────────────
# 真实现场（13:57 查库）：sessions 表最大号 17 = 「占用模拟2」（kind=diag，
# device=HA24ELYE，11:41 起，11:44:45 BLOCKED 收尾），而 storage/current_session
# 里还写着 17。原因是 finish 按 serial 去清（clear_current(sid,
# serial=row["device"])），start 却把号写在机器级那份上 —— 谁也没清掉谁。
# 落在这种指针上的下一条 check（不带 --id）会把结论记到一条已收尾的会话头上。
def test_finished_session_pointer_rejected():
    _wipe_pointers()
    d = _opendb()
    txt = CASE_MD.read_text(encoding="utf-8")
    sid = d.start_session("跑完的会话", txt, None)
    dbm.set_current(sid)
    # BLOCKED（不是 PASS）：库里的真实现场就是 BLOCKED，且 finish_session
    # 对零 finding 的 PASS 会直接 ValueError
    d.finish_session(sid, "BLOCKED", "跑完了")
    r = _cli("check", "--expect-id", "1", "--status", "PASS", "--actual", "x")
    blob = _blob(r)
    check("指针指向已收尾会话 → check 非零退出", r.returncode != 0, blob[:250])
    check("报错说清「已经收尾」并带上状态",
          "已经收尾" in blob and "BLOCKED" in blob, blob[:250])
    check("已收尾的指针被自愈抹掉", dbm.current_session() is None,
          dbm.current_session())
    d2 = _opendb()
    check("没把结论写进这条已收尾会话", (d2.findings_of(sid) or []) == [],
          d2.findings_of(sid))
    _close(d2)
    # --id 显式点名一条已收尾会话（补记/改判）那条路不能被一起关掉
    r2 = _cli("check", "--id", str(sid), "--expect-id", "1", "--status", "PASS",
              "--actual", "x")
    check("--id 显式点名时不走指针拒绝（只拒指针送来的号）",
          "已经收尾" not in _blob(r2), _blob(r2)[:250])
    _wipe_pointers()


# ── 7. 写入侧与清除侧必须对得上 ────────────────────────────────────
def test_pointer_route_matches():
    _wipe_pointers()
    d = _opendb()
    txt = CASE_MD.read_text(encoding="utf-8")
    a = d.start_session("绑了设备的会话", txt, "SN_ROUTE")
    b = d.start_session("没绑设备的会话", txt, None)
    # 两份指针手工摆好：带 serial 的那份是现在 start 的写法，机器级那份是
    # 历史遗留写法。（不能用 set_current(b) 凑第二份 —— 只有一个 per-device
    #  指针时 `_current_file(None)` 会沿用它，第二次写入会覆盖第一份，
    #  凑不出两份；这条路由规则本身也是单设备过渡期的设计。）
    (dbm.STORAGE_DIR / "current_session.SN_ROUTE").write_text(str(a), encoding="utf-8")
    (dbm.STORAGE_DIR / "current_session").write_text(str(b), encoding="utf-8")
    check("两份指针各就其位",
          dbm.current_session("SN_ROUTE") == a
          and (dbm.STORAGE_DIR / "current_session").read_text() == str(b),
          [(q.name, q.read_text()) for q in dbm.pointer_files()])

    # 历史那套清除方式为什么会漏：它只按 serial 猜文件。
    # （finish 当年用 clear_current(sid, serial=row["device"])，而 sid 写在另一份上）
    dbm.clear_current(a, serial="SN_WHATEVER")
    check("按 serial 清会漏掉写在别处的指针（就是 17 号的来历）",
          dbm.current_session("SN_ROUTE") == a)
    # 现在改按值抹：两条路（per-device / 机器级）都罚得住
    check("按值抹抹得掉带 serial 的那份", dbm.drop_pointer_value(a) == 1)
    check("也抹得掉机器级的那份",
          dbm.drop_pointer_value(b) == 1 and dbm.pointer_files() == [],
          [q.name for q in dbm.pointer_files()])
    _wipe_pointers()

def main():
    try:
        real = test_resume_rejects_unknown_id()
        test_dangling_pointer(real)
        test_garbage_pointer_bytes()
        test_handle_mismatch(real)
        test_delete_session_clears_pointer()
        test_finished_session_pointer_rejected()
        test_pointer_route_matches()
    finally:
        for d in _OPEN:
            _close(d)
        shutil.rmtree(_TMP_ROOT, ignore_errors=True)
    print("FAILURES: %d" % len(FAILS))
    if FAILS:
        print("\n".join(FAILS))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
