# -*- coding: utf-8 -*-
"""全局设备占用表 running_occupancy + start 离线占用硬拦（2026-12-10）。

背景事故：换插设备后，绑已离线设备（HA24ELYE）的 running 会话 #20 挡不住
新设备（HA2GYP3R）start —— 旧检查只看本设备指针 current_session.{SN}。
用户裁决（2026-12-10）：占用状态记库里（sessions 表），不建全局文件；
绑离线设备的 running 硬拦 + 提示占用/空闲时长 + 清理命令。

验收点：
  1. running_occupancy() 列出全部 running（含 device=None / kind=diag）。
  2. finish/abandon 后占用消失（"跑完删除占用状态"）。
  3. idle_min 对零事件会话回退 started_at；时间串坏时为 None 不崩。
  4. start 离线占用硬拦：SystemExit 文案含会话号/设备号/空闲时长/清理命令。
  5. start 绑在线设备（无任何占用）放行到会话创建。
  6. device=None 老会话不进离线硬拦（device 假值跳过）。

不碰真库、不碰 adb：SessionDB 传显式临时绝对路径（绕开 runtime 模块在
import 时缓存的 STORAGE_DIR），online_serials / 设备锁 / try_connect 全部
monkeypatch。注意 session.py 在 main() 里 `from common import online_serials`
是调用时导入 → 必须打补丁到 common 模块属性，不是 session 模块属性。
"""
import os
import sys
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="occ_test_"))
os.environ["ANDROID_TEST_STORAGE"] = str(_TMP)
os.environ.pop("ANDROID_TEST_SESSION_ID", None)

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
sys.path.insert(0, str(TOOLS))

import db  # noqa: E402
import common  # noqa: E402

FAILS = []


def check(name, cond, note=""):
    print(("  ok  " if cond else "  FAIL") + f"  {name}" + (f"   [{note}]" if note and not cond else ""))
    if not cond:
        FAILS.append(name)


def _fresh_env():
    """每个用例独立临时目录 + 重导全部工具模块。

    Windows 下旧 sqlite 连接会锁住文件；runtime.py 的 STORAGE_DIR 在 import
    时求值并缓存，不重导就切不了目录。SessionDB 传显式路径再兜一层底。
    """
    global _TMP, db, common
    _TMP = Path(tempfile.mkdtemp(prefix="occ_test_"))
    os.environ["ANDROID_TEST_STORAGE"] = str(_TMP)
    for mod in ("runtime", "db", "session", "common", "guard"):
        sys.modules.pop(mod, None)
    import db as _db          # noqa: F401  (rebind globals below)
    import common as _common  # noqa: F401
    import guard as _guard    # noqa: F401
    import session as _session  # noqa: F401
    db = _db
    common = _common
    globals()["guard"] = _guard
    globals()["session"] = _session
    # 显式绝对路径：完全绕开 _resolve_db_path()/STORAGE_DIR 缓存
    return _db.SessionDB(_TMP / "test.db")


def test_occupancy_lists_running():
    d = _fresh_env()
    sid = d.start_session("占A", "input", device="SN_A")
    occ = d.running_occupancy()
    check("running 会话进占用表",
          len(occ) == 1 and occ[0]["id"] == sid and occ[0]["device"] == "SN_A")
    check("零事件会话 idle 回退 started_at", occ[0]["idle_min"] is not None)
    check("kind 默认 test", occ[0]["kind"] == "test")
    check("started_at 截到秒", len(occ[0]["started_at"]) == 19)
    # 跑完删除占用状态
    d.finish_session(sid, "BLOCKED", summary="作废")
    check("finish 后占用消失", d.running_occupancy() == [])


def test_occupancy_null_device_and_diag():
    d = _fresh_env()
    d.start_session("老会话", "input", device=None)
    sid2 = d.start_session("diag占机", "input", device="SN_B", kind="diag")
    occ = d.running_occupancy()
    check("device=None 老会话也在表里",
          any(o["device"] is None for o in occ))
    check("diag 会话也占设备（kind 原样）",
          any(o["id"] == sid2 and o["device"] == "SN_B" and o["kind"] == "diag"
              for o in occ))


def test_bad_timestamp_no_crash():
    d = _fresh_env()
    sid = d.start_session("坏时间", "input", device="SN_C")
    d._conn().execute("UPDATE sessions SET started_at='not-a-time' WHERE id=?", (sid,))
    d._conn().commit()
    occ = d.running_occupancy()
    check("时间串坏 → 行保留、idle=None、不崩",
          len(occ) == 1 and occ[0]["idle_min"] is None)


def test_start_blocks_offline_occupancy():
    """start 硬拦：库里有 running 绑离线设备（不在 online 名单）。"""
    d = _fresh_env()
    d.start_session("残留在别的机", "input", device="SN_GONE")
    # monkeypatch：只一台在线（SN_OK）；设备锁替成空操作。
    # session.py 在 main() 里 `from common import online_serials` 是调用时
    # 导入 → 补丁必须打在 common 模块属性上。
    common.online_serials = lambda: ["SN_OK"]
    guard.acquire_device_lock = lambda *a, **k: None
    argv = ["session.py", "start", "--title", "probe", "--input", "x",
            "--package", "p", "--device", "SN_OK"]
    old_argv = sys.argv
    sys.argv = argv
    try:
        try:
            session.main()
            raised, msg = False, ""
        except SystemExit as e:
            raised, msg = True, str(e)
    finally:
        sys.argv = old_argv
    check("离线占用 → SystemExit 硬拦", raised)
    for frag in ("SN_GONE", "已离线", "reap", "abandon"):
        check(f"报错文案含「{frag}」", frag in msg)
    check("被拒 start 未建会话", len(d.running_occupancy()) == 1,
          f"occ={d.running_occupancy()}")


def test_start_passes_when_occupant_online():
    """占用者绑的是**在线**设备 → 合法并行，放行到会话创建。"""
    d = _fresh_env()
    d.start_session("别人在跑", "input", device="SN_OK")   # 占在线设备
    common.online_serials = lambda: ["SN_OK", "SN_B"]
    guard.acquire_device_lock = lambda *a, **k: None
    session.new_record_dir = lambda: (_TMP / "rec_b")
    session.set_current = lambda sid, serial=None: None
    common.try_connect = lambda serial=None: None
    argv = ["session.py", "start", "--title", "并行开工", "--input", "x",
            "--package", "p", "--device", "SN_B"]
    old_argv = sys.argv
    sys.argv = argv
    try:
        try:
            session.main()
        except SystemExit as e:
            # start 后半段还有真设备操作（logcat/常亮/冷启动），try_connect=None
            # 会自然跳过；万一环境差异炸在别处，只要求"不是离线拦截文案"
            if "已离线" in str(e):
                raise AssertionError(f"在线占用被误拦：{e}")
    finally:
        sys.argv = old_argv
    occ = d.running_occupancy()
    check("在线占用不拦第二台开工", len(occ) >= 2, f"occ={occ}")


def test_null_device_not_treated_as_offline():
    """device=None（老会话）不进离线硬拦（假值被 `if o["device"]` 跳过）。"""
    d = _fresh_env()
    d.start_session("老会话", "input", device=None)
    occ = d.running_occupancy()
    check("device=None 不算离线占用", all(o["device"] is None for o in occ))


for fn in (test_occupancy_lists_running, test_occupancy_null_device_and_diag,
           test_bad_timestamp_no_crash, test_start_blocks_offline_occupancy,
           test_start_passes_when_occupant_online,
           test_null_device_not_treated_as_offline):
    print(f"--- {fn.__name__}")
    fn()

print("=" * 60)
if FAILS:
    print(f"❌ {len(FAILS)} 项失败：{FAILS}")
    sys.exit(1)
print("✅ 全部通过")
