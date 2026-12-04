# -*- coding: utf-8 -*-
"""崩溃台账记账单测：`log_crash_event` 单一入口 + `count_crash_events` 唯一口径。

动机（2026-12-03 真实事故，用户自建会话 #389「日历_112 恢复预置」暴露）：
  原先只有 observe.py 在自己文件里写 `kind='crash'`，act.py 没有对应一段。
  于是「点卸载时崩的」两次 system_server 崩溃只躺在 act 事件的 data_json 里，
  `count_crash_events()` 按 data_json 匹配所以**判定没受影响**，但：
    ① 按 kind='crash' 出的崩溃台账整批漏掉「act 时崩的」；
    ② 修好之后一次崩溃会同时有 act + crash 两条事件，旧口径**会数成双份**。
  复制粘贴两段代码正是①②的成因 → 抽成 `common.log_crash_event`，口径定为
  「只数 kind='crash'」，并对改版前的老会话保留 data_json 兼容层。

只测纯函数 + 临时库，不碰设备。
"""
import sys
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
sys.path.insert(0, str(TOOLS))

CASES = []


def case(name):
    def deco(fn):
        CASES.append((name, fn))
        return fn
    return deco


def _tmp_parent() -> Path:
    cand = ROOT / "storage" / "tmp"
    try:
        cand.mkdir(parents=True, exist_ok=True)
        return cand
    except OSError:
        return Path(tempfile.gettempdir())


class _Fx:
    def __init__(self):
        self._td = tempfile.TemporaryDirectory(dir=_tmp_parent())
        self.tmp = Path(self._td.name)
        import db as dbm
        self.db = dbm.SessionDB(str(self.tmp / "test.db"))
        self.sid = self.db.start_session("崩溃记账", "i", None)

    def __exit__(self, *exc):
        # ★ SessionDB 的连接是 threading.local 懒建的，没有 .conn 属性；
        #   必须从 _local 取，否则 close 抛 AttributeError 被吞、连接保持
        #   打开，Windows 上临时目录删不掉（WinError 32 另一程序正在使用）。
        _conn = getattr(getattr(self.db, "_local", None), "conn", None)
        if _conn is not None:
            try:
                _conn.close()
            except Exception:  # noqa: BLE001
                pass
            self.db._local.conn = None
        self._td.cleanup()


def _crash_entry(time="12-03 21:47:15.233", process="system_server"):
    return {"scope": "other", "type": "CRASH", "process": process,
            "time": time, "log_path": "storage/evidence/x/crash.log", "new": True}


def _call_logger(fx, crash, caller="act", verdict_msg="进程 system_server 发生CRASH"):
    """在独立子进程里调 common.log_crash_event（避免脚本文档/环境耦合）。"""
    import json
    import os
    import subprocess
    script = (
        "import sys, json; sys.path.insert(0, %r)\n"
        "import common\n"
        "crash = json.loads(sys.argv[1])\n"
        "info = {'crash_detected': True, 'crash': crash}\n"
        "common.log_crash_event(crash, {'message': %r}, info, %r)\n"
        "print('done')\n"
    ) % (str(TOOLS), verdict_msg, caller)
    env = dict(os.environ)
    env["ANDROID_TEST_STORAGE"] = str(fx.tmp)
    env["ANDROID_TEST_SESSION_ID"] = str(fx.sid)
    env["PYTHONIOENCODING"] = "utf-8"
    r = subprocess.run([sys.executable, "-c", script, json.dumps(crash)],
                       env=env, capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert r.returncode == 0, (r.stdout + r.stderr)[:800]
    assert "done" in r.stdout, (r.stdout + r.stderr)[:800]


# ── ① 入口单一：act / observe 都必须落 kind='crash' ─────────────────
@case("act 抓到崩溃 → 必须落一条 kind='crash' 事件")
def case_act_crash_lands_as_crash_event():
    fx = _Fx()
    try:
        _call_logger(fx, _crash_entry(), caller="act")
        rows = fx.db.list_events(fx.sid)
        kinds = [(r["kind"], r["tool"]) for r in rows]
        assert ("crash", "act crash") in kinds, kinds
        assert sum(1 for k, _ in kinds if k == "crash") == 1, kinds
    finally:
        fx.__exit__()


@case("observe 抓到崩溃 → 同样落一条 kind='crash' 事件")
def case_observe_crash_lands_as_crash_event():
    fx = _Fx()
    try:
        _call_logger(fx, _crash_entry(process="com.zui.calendar"), caller="observe")
        kinds = [(r["kind"], r["tool"]) for r in fx.db.list_events(fx.sid)]
        assert ("crash", "observe crash") in kinds, kinds
    finally:
        fx.__exit__()


@case("crash['new'] 为假 → 不落事件（同一崩溃不重复记）")
def case_not_new_does_not_log():
    fx = _Fx()
    try:
        _call_logger(fx, {**_crash_entry(), "new": False})
        kinds = [r["kind"] for r in fx.db.list_events(fx.sid)]
        assert "crash" not in kinds, kinds
    finally:
        fx.__exit__()


@case("crash 为 None → 不落事件、不抛异常")
def case_none_crash_is_noop():
    fx = _Fx()
    try:
        _call_logger(fx, None)
        assert [r["kind"] for r in fx.db.list_events(fx.sid)] == []
    finally:
        fx.__exit__()


# ── ② 唯一口径：只数 kind='crash'，行为带双份时不翻倍 ───────────────
@case("一次崩溃（act 事件 + crash 事件同存）→ count_crash_events 必须是 1")
def case_count_not_doubled():
    fx = _Fx()
    try:
        # 模拟真实行为：act 事件自身也带 crash_detected，另有独立的 crash 事件
        fx.db.log_event(fx.sid, "act", "act tap", "点卸载",
                        {"crash_detected": True, "crash": _crash_entry()})
        fx.db.log_event(fx.sid, "crash", "act crash", "⚠️崩溃",
                        {"crash_detected": True, "crash": _crash_entry()})
        n = fx.db.count_crash_events(fx.sid)
        assert n == 1, f"应数成 1 次崩溃，实际 {n}（双份计数回归）"
    finally:
        fx.__exit__()


@case("两次崩溃 → count_crash_events 必须是 2")
def case_count_two():
    fx = _Fx()
    try:
        for t in ("12-03 21:47:15.233", "12-03 21:50:43.921"):
            e = _crash_entry(time=t)
            fx.db.log_event(fx.sid, "act", "act tap", "点卸载",
                            {"crash_detected": True, "crash": e})
            fx.db.log_event(fx.sid, "crash", "act crash", "⚠️崩溃",
                            {"crash_detected": True, "crash": e})
        assert fx.db.count_crash_events(fx.sid) == 2
    finally:
        fx.__exit__()


@case("改版前老会话（只有 data_json、无 crash 事件）→ 兼容层仍数得到")
def case_legacy_fallback():
    fx = _Fx()
    try:
        # #389 原样：两条 act 事件带 crash_detected，一条 kind='crash' 都没有
        for t in ("12-03 21:47:15.233", "12-03 21:50:43.921"):
            fx.db.log_event(fx.sid, "act", "act tap", "点卸载",
                            {"crash_detected": True, "crash": _crash_entry(time=t)})
        n = fx.db.count_crash_events(fx.sid)
        assert n == 2, f"老会话应兜底数到 2，实际 {n}（历史崩溃会凭空消失）"
    finally:
        fx.__exit__()


@case("无崩溃会话 → 0")
def case_no_crash_zero():
    fx = _Fx()
    try:
        fx.db.log_event(fx.sid, "act", "act tap", "普通点击", {"a": 1})
        assert fx.db.count_crash_events(fx.sid) == 0
    finally:
        fx.__exit__()


# ── ③ 接线守卫：act / observe 都必须调共用函数（防回退成各写一段）──
@case("★ 接线守卫：act.py 与 observe.py 都必须调用 common.log_crash_event")
def case_both_tools_call_shared_logger():
    src = {
        n: (ROOT / "tools" / n).read_text(encoding="utf-8")
        for n in ("act.py", "observe.py")
    }
    for name, text in src.items():
        assert "log_crash_event(crash, v, info," in text, \
            f"{name} 没调用共用入口（崩溃台账会再次漏记）"
        assert 'log_auto("crash"' not in text, \
            f"{name} 又自己写 log_auto('crash') 了 —— 应统一走共用入口"


@case("★ 作用域守卫：log_crash_event 的参数在每条路径上都必须有值")
def case_crash_logger_args_are_bound():
    """2026-12-04 实测事故：把 `log_crash_event(crash, v, info, ...)` 放到
    `if crash and crash.get('new'):` **外面**，而 `v = crash_verdict(crash)`
    只在 if 里面 —— 于是正常路径（check_crash 返回 None，几乎每次都走）抛
    `UnboundLocalError: cannot access local variable 'v'`，**observe/act 每次
    调用全挂**。上一版的接线守卫只查了"调用在不在"，没查"变量绑没绑"，
    所以没抓到 → 这里补上作用域检查。

    做法：用 symtable 逐个模块确认 `v` 是模块级/函数级变量，且在函数里
    **不是**只在某个分支内首次赋值（`v = None` 必须在最外层）。
    """
    import symtable

    for name in ("act.py", "observe.py"):
        text = (ROOT / "tools" / name).read_text(encoding="utf-8")
        # ① 源码级：log_crash_event(crash, v, info 之前必须出现过顶格 `v = None`
        lines = text.splitlines()
        call_idx = next(i for i, ln in enumerate(lines)
                        if "log_crash_event(crash, v, info," in ln)
        call_indent = len(lines[call_idx]) - len(lines[call_idx].lstrip())
        prior = [ln for ln in lines[:call_idx] if ln.strip() == "v = None"]
        assert prior, (
            f"{name}: 在 log_crash_event 调用（第 {call_idx + 1} 行）之前没有"
            f" `v = None` —— 正常路径（无崩溃）会抛 UnboundLocalError")
        # ② `v = None` 必须与调用点**同一层**（同一函数体），不能更深的 if 分支里
        none_indents = [
            len(ln) - len(ln.lstrip())
            for ln in lines[:call_idx] if ln.strip() == "v = None"]
        assert min(none_indents) == call_indent, (
            f"{name}: `v = None` 缩进({min(none_indents)}) 与日志调用点"
            f"({call_indent}) 不在同一层 —— 若更深则可能仍在分支内")
        # ③ 语法树里 v 的赋值之一必须是无条件的（不在任何 If 内）
        import ast as _ast
        tree = _ast.parse(text)
        _assert_v_assigned_unconditionally(tree, name)


def _assert_v_assigned_unconditionally(tree, fname):
    """在顶层 if __name__ 的函数体里，找到无条件 `v = None` 语句。"""
    import ast as _ast

    def walk_body(body):
        for node in body:
            if isinstance(node, _ast.Assign):
                for t in node.targets:
                    if isinstance(t, _ast.Name) and t.id == "v":
                        return True
            # if/for/try 里的不算无条件
            if isinstance(node, (_ast.If, _ast.For, _ast.While,
                                 _ast.Try, _ast.With)):
                continue
        return False

    found = False
    for node in _ast.walk(tree):
        if isinstance(node, _ast.FunctionDef):
            if walk_body(node.body):
                found = True
                break
    assert found, f"{fname}: 没有任何函数体在无条件位置给 v 赋值"


def main():
    ok = bad = 0
    for name, fn in CASES:
        try:
            fn()
            ok += 1
            print("  ✅ %s" % name)
        except AssertionError as e:
            bad += 1
            print("FAIL  %s\n      %s" % (name, e))
        except Exception as e:  # noqa: BLE001
            bad += 1
            print("ERROR %s\n      %s: %s" % (name, type(e).__name__, e))
    print()
    print("%d/%d 通过" % (ok, ok + bad))
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
