# -*- coding: utf-8 -*-
"""归属句柄（`--handle` / 工具参数 `handle=`）单测（2026-12-04 串档复盘）。

四段：
  1) `_set_handle_env` 的判定 —— 有效句柄把 sid 与**该会话自己的**运行目录写进
     本进程环境；已收尾 / 目录被回收 / 库里没有 / 非数字 → 拒绝（退出码 2 +
     `handle_rejected`）且 env 一个都不动。
  2) 解析期生效 —— `--handle` 挂在 argparse 的 action 上，六个工具不需要各自
     补一步；父子两处（`add_common_args` 与 SUPPRESS 那份）都能收到。
  3) 运行目录归属 —— `runtime.current_record_dir()` 在没有 `ANDROID_TEST_RECORD`
     时由会话号回库派生（磁盘上不再有"当前目录"指针）。
  4) 端到端 —— `observe.py --handle <已收尾会话>` 必须在**碰设备之前**就退出，
     且一个证据目录都不落。

全部在临时 `ANDROID_TEST_STORAGE` 里跑，不碰真库、不碰 adb。
"""
import argparse
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="handle_test_"))
os.environ["ANDROID_TEST_STORAGE"] = str(_TMP)
os.environ.pop("ANDROID_TEST_SESSION_ID", None)
os.environ.pop("ANDROID_TEST_RECORD", None)

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
sys.path.insert(0, str(TOOLS))

import common          # noqa: E402
import runtime         # noqa: E402
from db import current_session, get_db, run_dir_path, set_current, clear_current  # noqa: E402

FAILS = []


def check(name, cond, note=""):
    print(("  ok  " if cond else "  FAIL") + f"  {name}" + (f"   [{note}]" if note and not cond else ""))
    if not cond:
        FAILS.append(name)


def _open_case(tag):
    """照 session.py start 的顺序造一个 running 会话：建目录 → 入库带 run_id → 记会话号。"""
    rec = runtime.new_record_dir()
    sid = get_db().start_session(f"{tag} 用例", f"{tag} 正文", None, kind="test",
                                 run_id=rec.name)
    set_current(sid)
    return sid, rec


@contextlib.contextmanager
def _clean_env():
    saved = {k: os.environ.get(k) for k in ("ANDROID_TEST_SESSION_ID", "ANDROID_TEST_RECORD")}
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _rejection(fn):
    """跑 fn，返回 (退出码, 捕获到的 stdout)。"""
    buf = io.StringIO()
    code = None
    try:
        with contextlib.redirect_stdout(buf):
            fn()
    except SystemExit as e:
        code = e.code
    return code, buf.getvalue()


# ── 1) 判定 ─────────────────────────────────────────────────────────
def test_valid_handle():
    with _clean_env():
        sid, rec = _open_case("valid")
        os.environ.pop("ANDROID_TEST_RECORD", None)
        common._set_handle_env(sid)
        check("有效句柄：两个 env 都写上",
              os.environ.get("ANDROID_TEST_SESSION_ID") == str(sid)
              and os.environ.get("ANDROID_TEST_RECORD") == str(rec))
        _finish(sid)


def _finish(sid):
    get_db().finish_session(sid, "BLOCKED", "收工")
    clear_current(sid)


def test_closed_handle_rejected():
    with _clean_env():
        sid, rec = _open_case("closed")
        _finish(sid)
        os.environ["ANDROID_TEST_SESSION_ID"] = "1"      # 故意留脏值
        os.environ["ANDROID_TEST_RECORD"] = str(rec)
        code, out = _rejection(lambda: common._set_handle_env(sid))
        check("已收尾句柄：退出码 2", code == 2, f"code={code}")
        check("已收尾句柄：报 handle_rejected + 会话已结束",
              '"handle_rejected": true' in out and "已不在运行中" in out, out[:200])
        check("已收尾句柄：拒绝时不改写既有 env",
              os.environ.get("ANDROID_TEST_SESSION_ID") == "1"
              and os.environ.get("ANDROID_TEST_RECORD") == str(rec))


def test_missing_and_bad_handle():
    with _clean_env():
        code, out = _rejection(lambda: common._set_handle_env(999999))
        check("库里没有的编号被拒", code == 2 and "在库里不存在" in out, out[:160])
        code, out = _rejection(lambda: common._set_handle_env("abc"))
        check("非数字句柄被拒（且不当成会话号）", code == 2 and "不是会话编号" in out, out[:160])
        sid, rec = _open_case("hash")
        common._set_handle_env(f"#{sid}")
        check("句柄写成 `#42` 也认（剥掉前缀）",
              os.environ.get("ANDROID_TEST_SESSION_ID") == str(sid))
        _finish(sid)


def test_recycled_run_dir_rejected():
    with _clean_env():
        sid, rec = _open_case("recycled")
        shutil.rmtree(rec, ignore_errors=True)
        code, out = _rejection(lambda: common._set_handle_env(sid))
        check("运行目录被回收 → 拒绝而不是重建幽灵目录",
              code == 2 and "运行目录已回收" in out and not rec.exists(),
              f"code={code} exists={rec.exists()} out={out[:140]}")
        _finish(sid)


# ── 2) 解析期生效 ───────────────────────────────────────────────────
def test_parse_time_action():
    with _clean_env():
        sid, rec = _open_case("argparse")
        os.environ.pop("ANDROID_TEST_RECORD", None)
        p = argparse.ArgumentParser()
        common.add_common_args(p)
        p.parse_args(["--handle", str(sid)])
        check("父级 `--handle` 在 parse_args 里就地生效",
              os.environ.get("ANDROID_TEST_RECORD") == str(rec))
        os.environ.pop("ANDROID_TEST_SESSION_ID", None)
        os.environ.pop("ANDROID_TEST_RECORD", None)
        # 照 act.py 的形状：父级挂公共参数 → add_subparsers → 每个子命令再挂一份
        q = argparse.ArgumentParser()
        common.add_common_args(q)
        sub = q.add_subparsers()
        child = sub.add_parser("tap")
        common.add_common_args_all_subcommands(q)
        ns = child.parse_args(["--handle", str(sid)])
        check("子命令位 `--handle` 也生效（SUPPRESS 那份）",
              os.environ.get("ANDROID_TEST_RECORD") == str(rec)
              and getattr(ns, "handle", None) == str(sid))
        _finish(sid)


# ── 3) 运行目录由会话号派生 ─────────────────────────────────────────
def test_record_dir_derived_from_session():
    with _clean_env():
        sid, rec = _open_case("derive")
        os.environ.pop("ANDROID_TEST_RECORD", None)
        check("无 ANDROID_TEST_RECORD 时按会话号回库派生运行目录",
              runtime.current_record_dir() == rec.resolve(),
              f"{runtime.current_record_dir()} != {rec}")
        os.environ["ANDROID_TEST_SESSION_ID"] = "999999"
        check("查不到的会话号 → None（不瞎猜目录）",
              runtime.current_record_dir() is None)
        os.environ.pop("ANDROID_TEST_SESSION_ID")
        _finish(sid)
        check("会话号解绑后 → None", runtime.current_record_dir() is None)


# ── 4) 端到端：子进程碰设备之前就退出 ───────────────────────────────
def test_tool_subprocess_refuses_dead_handle():
    with _clean_env():
        sid, rec = _open_case("e2e")
        _finish(sid)
        before = sorted(x.name for x in (_TMP / "evidence").iterdir()) if (_TMP / "evidence").is_dir() else []
        r = subprocess.run([sys.executable, str(TOOLS / "observe.py"), "--handle", str(sid)],
                           capture_output=True, text=True, timeout=120,
                           encoding="utf-8", errors="replace")
        check("子进程 observe --handle <已收尾> 退出码 2", r.returncode == 2,
              f"rc={r.returncode} out={r.stdout[:160]} err={r.stderr[:160]}")
        check("子进程报的是句柄拒绝、不是 adb 报错",
              "handle_rejected" in r.stdout, r.stdout[:200])
        after = sorted(x.name for x in (_TMP / "evidence").iterdir()) if (_TMP / "evidence").is_dir() else []
        check("被拒的调用一个证据目录都不落", before == after, f"{before} -> {after}")


for fn in [test_valid_handle, test_closed_handle_rejected, test_missing_and_bad_handle,
           test_recycled_run_dir_rejected, test_parse_time_action,
           test_record_dir_derived_from_session, test_tool_subprocess_refuses_dead_handle]:
    print(f"\n== {fn.__name__} ==")
    fn()

shutil.rmtree(_TMP, ignore_errors=True)
print()
if FAILS:
    print(f"{len(FAILS)} FAILED: {FAILS}")
    raise SystemExit(1)
print("all passed")
