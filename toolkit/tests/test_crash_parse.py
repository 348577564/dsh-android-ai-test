# -*- coding: utf-8 -*-
"""tools/logcat.py 崩溃块解析 + 处置文案的纯函数测试。

动机（2026-12-03 实测两层 bug 叠加，直接导致 #282/#367 被误判 PASS）：
  ① system_server 崩溃块没有 "Process: xxx, PID: n" 行，块头是
     `*** FATAL EXCEPTION IN SYSTEM PROCESS: TaskSnapshotPersister`；
  ② crash.log 里只有这一个标记时，块会延伸到文件末尾，混进别的进程的
     "Process:" 行 → 旧逻辑把 system_server 崩溃**归到了 com.zui.freeform.sidebar**。
  归错包比显示 "?" 更危险：执行者会据此认为"崩的不是被测包"（且旧文案还写着
  「无关包」，等于递台阶）。

只测纯函数，不碰设备。
"""
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "tools"))

from logcat import classify, parse_entries, verdict  # noqa: E402

CASES = []


def case(name):
    def deco(fn):
        CASES.append((name, fn))
        return fn
    return deco


# ── 真实格式样本（截自 12-03 会话 388 的 crash.log）────────────────
REAL_SYSTEM_SERVER = """# ===== crash buffer（崩溃本体） =====
--------- beginning of crash
12-03 20:33:56.466  2389  2701 E AndroidRuntime: *** FATAL EXCEPTION IN SYSTEM PROCESS: TaskSnapshotPersister
12-03 20:33:56.466  2389  2701 E AndroidRuntime: java.lang.NullPointerException: Attempt to invoke virtual method
12-03 20:33:56.466  2389  2701 E AndroidRuntime: \tat com.android.server.wm.SnapshotPersistQueue.deleteSnapshot(SnapshotPersistQueue.java:269)
12-03 20:33:56.943 21681 21728 I meow_lib: mtk-brm-commit-id:962082e1
12-03 20:34:00.505 21808 23262 D ZuiHiddenAppsService: init sPidToPackageMap pid:21808;packageName: system_server
12-03 20:34:00.717  3000  3000 I ActivityManager: Process: com.zui.freeform.sidebar, PID: 3000
12-03 20:34:01.100  3001  3001 I ActivityManager: Process: com.lenovo.levoice_agent, PID: 3001
"""

REAL_TARGET_CRASH = """12-03 10:00:00.100  1234  1234 E AndroidRuntime: Process: com.zui.calendar, PID: 1234
12-03 10:00:00.100  1234  1234 E AndroidRuntime: FATAL EXCEPTION: main
12-03 10:00:00.100  1234  1234 E AndroidRuntime: java.lang.RuntimeException: boom
12-03 10:00:01.000  9999  9999 I ActivityManager: Process: com.zui.other.app, PID: 9999
"""

REAL_ANR = """12-03 11:00:00.100  2345  2350 E ActivityManager: ANR in com.zui.calendar
12-03 11:00:00.100  2345  2350 E ActivityManager: Reason: Input dispatching timed out
"""


@case("★ system_server 崩溃：必须认成 system_server，不能被块尾别的 Process: 行带偏")
def _():
    ents = parse_entries(REAL_SYSTEM_SERVER)
    assert len(ents) == 1, ents
    assert ents[0]["process"] == "system_server", \
        f"归错包了：{ents[0]['process']}（这是 #282/#367 被误判的直接原因）"
    assert ents[0]["type"] == "CRASH"
    assert ents[0]["pid"] == "2389"


@case("★ system_server 崩溃的处置文案：不得出现「无关包」，且结论必须 FAIL")
def _():
    ents = parse_entries(REAL_SYSTEM_SERVER)
    msg = verdict({"new": True, "scope": "other", "entry": ents[0]})["message"]
    assert "无关包" not in msg, f"旧口径残渣还在：{msg}"
    assert "FAIL" in msg
    assert "system unlock" in msg, "system_server 崩溃会软重启回锁屏，应提示解锁"
    assert "?" not in msg.replace("？", ""), f"不该再有问号占位：{msg}"


@case("被测包崩溃：仍要正确识别，且不受块尾无关 Process: 行影响")
def _():
    ents = parse_entries(REAL_TARGET_CRASH)
    assert ents and ents[0]["process"] == "com.zui.calendar", ents


@case("被测包崩溃 → blocked=True（立即停）")
def _():
    ents = parse_entries(REAL_TARGET_CRASH)
    v = verdict({"new": True, "scope": "target", "entry": ents[0]})
    assert v["blocked"] is True
    assert "立即停止" in v["message"]


@case("ANR 块：靠 'ANR in <pkg>' 认出被测包")
def _():
    ents = parse_entries(REAL_ANR)
    assert ents and ents[0]["type"] == "ANR", ents
    assert classify(ents[0]["process"], "com.zui.calendar", []) == "target"


@case("system_server 不属于被测包 → classify 归 other（但文案仍要求 FAIL）")
def _():
    assert classify("system_server", "com.zui.calendar", []) == "other"


def main() -> int:
    ok = bad = 0
    for name, fn in CASES:
        try:
            fn()
            ok += 1
            print("PASS  " + name)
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
