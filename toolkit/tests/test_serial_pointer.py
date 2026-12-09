# -*- coding: utf-8 -*-
"""S2 会话指针按设备分（2026-12-09 多设备改造）。

验收点（MD §S2）：
  1. set_current(sid, serial) 写 `current_session.{serial}`。
  2. 两份并存时，current_session(serial) 各读各的、互不顶掉。
  3. 不传 serial 且有多份指针 → 抛错要求显式指定（宁失败不猜）。
  4. 只有一份 per-device 指针时，不传 serial 能回退读到它。
  5. 一份都没有 → 回退旧 `current_session`（单设备路径不变）。
  6. ANDROID_TEST_SESSION_ID 环境变量短路最优先（--handle 注入的并行主路）。
  7. clear_current(expected, serial) 只清指定设备，不碰另一台。

全部在临时 ANDROID_TEST_STORAGE 里跑，不碰真库、不碰 adb。
"""
import os
import sys
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="serial_pointer_test_"))
os.environ["ANDROID_TEST_STORAGE"] = str(_TMP)
os.environ.pop("ANDROID_TEST_SESSION_ID", None)

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
sys.path.insert(0, str(TOOLS))

import db  # noqa: E402

FAILS = []


def check(name, cond, note=""):
    print(("  ok  " if cond else "  FAIL") + f"  {name}" + (f"   [{note}]" if note and not cond else ""))
    if not cond:
        FAILS.append(name)


def test_per_device_pointers():
    db.set_current(11, "SN_A")
    db.set_current(22, "SN_B")
    check("两份指针文件并存",
          (_TMP / "current_session.SN_A").read_text(encoding="utf-8").strip() == "11"
          and (_TMP / "current_session.SN_B").read_text(encoding="utf-8").strip() == "22")
    check("current_session(serial) 各读各的",
          db.current_session("SN_A") == 11 and db.current_session("SN_B") == 22)
    check("不传 serial 且多份 → 抛错不猜",
          _raises(lambda: db.current_session()), "应抛 RuntimeError")


def _raises(fn):
    try:
        fn()
        return False
    except RuntimeError:
        return True


def test_single_pointer_fallback_and_legacy():
    for p in _TMP.glob("current_session.*"):
        p.unlink()
    legacy = _TMP / "current_session"
    legacy.write_text("33", encoding="utf-8")
    check("无 per-device 指针 → 回退旧 current_session", db.current_session() == 33)
    db.set_current(44, "SN_ONLY")
    check("唯一一份 per-device 指针 → 不传 serial 能读到", db.current_session() == 44)
    (_TMP / "current_session.SN_ONLY").unlink()
    legacy.unlink(missing_ok=True)


def test_clear_is_per_device():
    db.set_current(11, "SN_A")
    db.set_current(22, "SN_B")
    db.clear_current(11, "SN_A")
    check("清 A 不影响 B",
          db.current_session("SN_A") is None and db.current_session("SN_B") == 22)
    db.clear_current(999, "SN_B")  # expected 不匹配 → 不动
    check("clear expected 不匹配 → 不误清", db.current_session("SN_B") == 22)
    db.clear_current(22, "SN_B")


def test_env_short_circuit():
    os.environ["ANDROID_TEST_SESSION_ID"] = "777"
    try:
        check("env 短路最优先（多份指针也照读 env）", db.current_session() == 777)
    finally:
        os.environ.pop("ANDROID_TEST_SESSION_ID", None)


def main():
    test_per_device_pointers()
    test_single_pointer_fallback_and_legacy()
    test_clear_is_per_device()
    test_env_short_circuit()
    print(f"{len(FAILS)} failed" if FAILS else "all passed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
