# -*- coding: utf-8 -*-
"""test_crash_verdict —— 崩溃分级处置（12-02「一律 FAIL」→ 12-04 修订）。

用户裁决 2026-12-04：**被测/关联包**崩溃 → 终止 + FAIL（不变）；
**其它进程**崩溃 → 不打断执行、**不改结论**（按预期判定），
崩溃事实进 anomalies 异常标注（#400/#389 型场景：112 全做完 = PASS + 标注）。

钉住三层：
  ① logcat.verdict()：target/related → 停止 + FAIL 文案；
     other → blocked=False 且文案是「不改结论 + 异常标注」，不许再出现「拒绝 PASS」；
  ② db.finish_session：terminated 会话只收 FAIL（BLOCKED 被拒），
     且豁免「FAIL requires a FAIL finding」与录屏完整性检查（防死锁）；
  ③ CLI finish 的 scope 感知闸门：被测/关联崩（含 scope 不明的旧式事件）
     硬拒 PASS；**其它进程崩 → PASS 放行且 anomalies 落 crash**；无崩溃不误伤。

为什么必须有这组测试：判定散在 verdict 文案、finish_session 终态规则、
CLI PASS 闸门、crash_scope_counts 四处，任何一处回退都会让
「其它进程崩被错拉成 FAIL」或「被测包崩漏成 PASS」。
"""
import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "tools"))

import db as dbm          # noqa: E402
import logcat as LC       # noqa: E402

CASES = []


def case(name):
    def deco(fn):
        CASES.append((name, fn))
        return fn
    return deco


def _tmp_parent() -> str:
    """临时目录的父目录：优先仓库内的 storage/tmp，不可用就退回系统临时目录。"""
    p = ROOT / "storage" / "tmp"
    try:
        p.mkdir(parents=True, exist_ok=True)
        return str(p)
    except OSError:
        return tempfile.gettempdir()


def _crash(scope, typ="CRASH", proc="com.x.y", new=True):
    return {"new": new, "scope": scope, "log_path": "evidence/x/crash.log",
            "entry": {"type": typ, "process": proc, "time": "12-02 12:00:00.000"}}


class _Fx:
    """临时库夹具。SessionDB 没有 close()，Windows 上不手动关连接目录都删不掉。"""

    def __enter__(self):
        self._dir = tempfile.TemporaryDirectory(dir=_tmp_parent())
        self.tmp = Path(self._dir.name)
        self.db = dbm.SessionDB(self.tmp / "test.db")
        return self

    def __exit__(self, *a):
        conn = getattr(self.db._local, "conn", None)
        if conn is not None:
            conn.close()
            self.db._local.conn = None
        self._dir.cleanup()


def _cli(fx, *argv):
    env = dict(os.environ)
    env["ANDROID_TEST_STORAGE"] = str(fx.tmp)
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [sys.executable, str(ROOT / "tools" / "session.py"), *argv],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env)


# ─────────────────────── ① verdict 处置指令 ───────────────────────

@case("verdict：无崩溃 / 非新崩溃 → blocked=False 空消息")
def t_verdict_none():
    v = LC.verdict(None)
    assert v == {"blocked": False, "kind": "none", "message": ""}, v
    v2 = LC.verdict(_crash("target", new=False))
    assert v2["blocked"] is False and v2["message"] == "", v2


@case("★ verdict：被测包崩溃 → stop + 文案要求 FAIL，不再指示 BLOCKED")
def t_verdict_target():
    v = LC.verdict(_crash("target", proc="com.zui.calendar"))
    assert v["blocked"] is True and v["kind"] == "stop", v
    assert "FAIL" in v["message"], v["message"]
    # 文案允许提到 BLOCKED 只为解释「为什么不是 BLOCKED」，但绝不能*指示* BLOCKED
    assert "--status BLOCKED" not in v["message"], v["message"]
    assert "记 BLOCKED" not in v["message"], v["message"]
    assert "被测包" in v["message"] and "com.zui.calendar" in v["message"]


@case("verdict：关联包 ANR → stop + 文案含「关联包」与 FAIL")
def t_verdict_related():
    v = LC.verdict(_crash("related", typ="ANR"))
    assert v["blocked"] is True and v["kind"] == "stop", v
    assert "关联包" in v["message"] and "FAIL" in v["message"], v["message"]
    assert "--status BLOCKED" not in v["message"], v["message"]


@case("★ verdict：其它进程崩溃 → 不打断、不改结论（12-04 口径），文案指路异常标注")
def t_verdict_other():
    v = LC.verdict(_crash("other", proc="com.some.other"))
    assert v["blocked"] is False and v["kind"] == "note", v
    assert "不打断执行、不改结论" in v["message"], v["message"]
    assert "异常标注" in v["message"] and "com.some.other" in v["message"], v["message"]
    assert "finish 会拒绝 PASS" not in v["message"], "旧铁律文案回潮：" + v["message"]
    assert "BLOCKED" not in v["message"], v["message"]


# ─────────────────────── ② db.finish_session 终态规则 ───────────────────────

@case("db：terminated 会话 finish BLOCKED → 拒（must finish FAIL）")
def t_db_blocked_rejected():
    with _Fx() as fx:
        sid = fx.db.start_session("t", "用例正文")
        fx.db.terminate_session(sid, "被测包崩溃")
        try:
            fx.db.finish_session(sid, "BLOCKED", "崩溃收尾")
            raise AssertionError("terminated 会话 finish BLOCKED 应被拒")
        except ValueError as e:
            assert "must finish FAIL" in str(e), e


@case("★ db：terminated 会话 finish FAIL → 无 FAIL finding 也放行（工具裁决豁免）")
def t_db_fail_exempt():
    with _Fx() as fx:
        sid = fx.db.start_session("t", "用例正文")
        fx.db.terminate_session(sid, "被测包崩溃")
        assert fx.db.finish_session(sid, "FAIL", "App 打开即闪退") is True
        row = fx.db.get_session(sid)
        assert row["status"] == "FAIL", row["status"]


@case("db：非 terminated 会话 FAIL 无 FAIL finding → 仍拒（豁免只给崩溃终态）")
def t_db_fail_still_needs_finding():
    with _Fx() as fx:
        sid = fx.db.start_session("t", "用例正文")
        try:
            fx.db.finish_session(sid, "FAIL", "想判 FAIL 但没记 finding")
            raise AssertionError("应要求 FAIL finding")
        except ValueError as e:
            assert "FAIL requires a FAIL finding" in str(e), e


@case("db：count_crash_events 数带 crash_detected 的事件（target/other 都算）")
def t_count():
    with _Fx() as fx:
        sid = fx.db.start_session("t", "用例正文")
        assert fx.db.count_crash_events(sid) == 0
        fx.db.log_event(sid, "act", "act tap", "x",
                        {"crash_detected": True, "crash": {"scope": "other"}})
        fx.db.log_event(sid, "act", "act tap", "y",
                        {"crash_detected": True, "crash": {"scope": "target"}})
        fx.db.log_event(sid, "act", "act tap", "z", {"no_crash": 1})
        assert fx.db.count_crash_events(sid) == 2


# ─────────────────────── ③ CLI finish 闸门 ───────────────────────

@case("★ CLI：被测/关联包崩溃的会话 finish PASS → 硬拒，文案点名被测包")
def t_cli_pass_rejected():
    with _Fx() as fx:
        sid = fx.db.start_session("t", "自由文本")
        fx.db.set_package(sid, "com.zui.calendar")
        fx.db.log_event(sid, "act", "act tap", "崩了",
                        {"crash_detected": True, "crash": {"scope": "target"}})
        (fx.tmp / "current_session").write_text(str(sid), encoding="utf-8")
        r = _cli(fx, "finish", "--status", "PASS", "--summary", "全过了")
        blob = (r.stdout or "") + (r.stderr or "")
        assert r.returncode != 0, blob[-400:]
        assert "被测/关联包" in blob and "不能判 PASS" in blob, blob[-400:]


@case("★ CLI：其它进程崩溃 → PASS 放行，crash 进异常标注（12-04 口径核心）")
def t_cli_other_crash_pass_ok():
    with _Fx() as fx:
        sid = fx.db.start_session("t", "自由文本")
        fx.db.set_package(sid, "com.zui.calendar")
        fx.db.log_event(sid, "crash", "act crash", "⚠️system_server 崩了",
                        {"scope": "other", "entry": {"process": "system_server"},
                         "crash_detected": True})
        png = ROOT / "storage" / "tmp" / "_crash_pass_evidence.png"
        png.parent.mkdir(parents=True, exist_ok=True)
        png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
        try:
            ev = fx.db.log_event(sid, "act", "act tap", "带证据的一步", {"a": 1},
                                 evidence="storage/tmp/_crash_pass_evidence.png")
            fx.db.add_finding(sid, "PASS", expect="预期1 演示", actual="通过",
                              event_ids=[ev])
            (fx.tmp / "current_session").write_text(str(sid), encoding="utf-8")
            r = _cli(fx, "finish", "--status", "PASS", "--summary", "预期全过")
            blob = (r.stdout or "") + (r.stderr or "")
            assert r.returncode == 0, blob[-400:]
            out = json.loads(r.stdout.strip().splitlines()[-1])
            assert out["ok"] is True, out
            assert any(a.get("type") == "crash" for a in out["anomalies"]), out["anomalies"]
            assert out["crash_events"] == 1, out
        finally:
            png.unlink(missing_ok=True)


@case("CLI：scope 不明的崩溃事件 → 仍拦 PASS（宁可拦下给人看）")
def t_cli_unknown_scope_rejected():
    with _Fx() as fx:
        sid = fx.db.start_session("t", "自由文本")
        fx.db.set_package(sid, "com.zui.calendar")
        fx.db.log_event(sid, "act", "act tap", "崩了但没带 scope",
                        {"crash_detected": True, "crash": {}})
        (fx.tmp / "current_session").write_text(str(sid), encoding="utf-8")
        r = _cli(fx, "finish", "--status", "PASS", "--summary", "全过了")
        blob = (r.stdout or "") + (r.stderr or "")
        assert r.returncode != 0, blob[-400:]
        assert "不能判 PASS" in blob, blob[-400:]


@case("★ CLI：崩溃终止的会话 finish FAIL → 放行，返回带 crash_events 与 FAIL hint")
def t_cli_fail_ok():
    with _Fx() as fx:
        sid = fx.db.start_session("t", "自由文本")
        fx.db.set_package(sid, "com.zui.calendar")
        fx.db.log_event(sid, "act", "act tap", "崩了",
                        {"crash_detected": True, "crash": {"scope": "target"}})
        fx.db.terminate_session(sid, "被测包崩溃")
        (fx.tmp / "current_session").write_text(str(sid), encoding="utf-8")
        r = _cli(fx, "finish", "--status", "FAIL", "--summary", "App 崩溃")
        assert r.returncode == 0, (r.stdout or "") + (r.stderr or "")
        out = json.loads(r.stdout.strip().splitlines()[-1])
        assert out["ok"] is True and out["crash_events"] == 1, out
        assert "FAIL" in out["hint"] and "崩溃/ANR" in out["hint"], out["hint"]


@case("CLI：无关包崩溃（未终止）finish FAIL → 也放行（闸门只拦 PASS）")
def t_cli_other_crash_fail_ok():
    with _Fx() as fx:
        sid = fx.db.start_session("t", "自由文本")
        fx.db.log_event(sid, "act", "act tap", "别的包崩了",
                        {"crash_detected": True, "crash": {"scope": "other"}})
        # FAIL 需要 FAIL finding（非 terminated 不豁免）——造一条带真实证据文件的
        ev_dir = ROOT / "storage" / "tmp"
        ev_dir.mkdir(parents=True, exist_ok=True)
        png = ev_dir / "_crash_test_evidence.png"
        png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
        try:
            ev = fx.db.log_event(sid, "act", "act tap", "带证据的一步", {"a": 1},
                                 evidence="storage/tmp/_crash_test_evidence.png")
            fx.db.add_finding(sid, "FAIL", expect="预期1 演示", actual="崩溃后界面异常",
                              event_ids=[ev])
            (fx.tmp / "current_session").write_text(str(sid), encoding="utf-8")
            r = _cli(fx, "finish", "--status", "FAIL", "--summary", "无关包崩溃")
            assert r.returncode == 0, (r.stdout or "") + (r.stderr or "")
        finally:
            png.unlink(missing_ok=True)


@case("CLI：无崩溃会话 finish PASS → 不被崩溃闸门误伤（报的是 db 层其它错）")
def t_cli_no_crash_not_affected():
    with _Fx() as fx:
        sid = fx.db.start_session("t", "自由文本")
        (fx.tmp / "current_session").write_text(str(sid), encoding="utf-8")
        r = _cli(fx, "finish", "--status", "PASS", "--summary", "x")
        blob = (r.stdout or "") + (r.stderr or "")
        assert "个崩溃/ANR 事件" not in blob, blob[-300:]
        assert r.returncode != 0 and "PASS requires all findings PASS" in blob, blob[-300:]


_EV_N = [0]


def _ev_with_evidence(fx, sid, detail="带证据的一步"):
    """verified finding 必须有 expect + **当下存在的**证据事件（add_finding 会
    校验文件在不在），所以这里造一个最小的真帧、并**留着不删** —— 名字带序号，
    落在 scratch 目录 storage/tmp 里。"""
    _EV_N[0] += 1
    name = "_crash_scope_evidence_%d.png" % _EV_N[0]
    png = ROOT / "storage" / "tmp" / name
    png.parent.mkdir(parents=True, exist_ok=True)
    png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
    return fx.db.log_event(sid, "act", "act tap", detail, {"a": 1},
                           evidence="storage/tmp/" + name)


# ─────────────────── ④ scope 读取路径（2026-12-04 会话 466 事故回归） ───────────────────
#
# kind='crash' 事件的 data_json 就是 act/observe 的 info，崩溃挂在 info["crash"]
# 底下（`{"scope": ..., "process": ...}`），**顶层没有 scope 键**。
# `crash_scope_counts` 原先读 '$.scope' → 每条新崩溃都掉进 unknown 桶，而 unknown
# 按设计拦 PASS —— 「其它进程崩溃不改判」这条口径于是整个失效：466 里
# system_server 崩一次就把会话拖成 FAIL。


@case("★ 真实事件形状（info.crash.scope）：其它进程崩溃进 other、不拦 PASS")
def t_scope_nested_other_pass_ok():
    with _Fx() as fx:
        sid = fx.db.start_session("t", "自由文本")
        fx.db.set_package(sid, "com.zui.calendar")
        # 与 common.log_crash_event → log_auto("crash", ..., info) 一致的形状
        fx.db.log_event(sid, "crash", "act crash", "⚠️system_server 崩了",
                        {"crash_detected": True,
                         "crash": {"scope": "other", "type": "CRASH",
                                   "process": "system_server",
                                   "log_path": "storage/x/case119/step/crash.log"}})
        cs = fx.db.crash_scope_counts(sid)
        assert cs["other"] == 1, cs
        assert cs["unknown"] == 0, "又掉进 unknown 了 —— 读取路径写错"
        assert cs["target_related"] == 0, cs
        assert cs["other_procs"] == ["system_server"], cs
        e1 = _ev_with_evidence(fx, sid, "卸载")
        fx.db.add_finding(sid, "PASS", expect="预期1 卸载成功", actual="过",
                          event_ids=[e1])
        e2 = _ev_with_evidence(fx, sid, "恢复")
        fx.db.add_finding(sid, "PASS", expect="预期2 恢复成功", actual="过",
                          event_ids=[e2])
        (fx.tmp / "current_session").write_text(str(sid), encoding="utf-8")
        r = _cli(fx, "finish", "--status", "PASS", "--summary", "两预期都过")
        blob = (r.stdout or "") + (r.stderr or "")
        assert r.returncode == 0, blob[-400:]
        out = json.loads(r.stdout.strip().splitlines()[-1])
        assert any(a.get("type") == "crash" for a in out["anomalies"]), out["anomalies"]


@case("★ 真实事件形状：被测包崩溃仍进 target_related、仍拦 PASS")
def t_scope_nested_target_blocks():
    with _Fx() as fx:
        sid = fx.db.start_session("t", "自由文本")
        fx.db.set_package(sid, "com.zui.calendar")
        fx.db.log_event(sid, "crash", "act crash", "⚠️被测包崩了",
                        {"crash_detected": True,
                         "crash": {"scope": "target", "type": "CRASH",
                                   "process": "com.zui.calendar"}})
        cs = fx.db.crash_scope_counts(sid)
        assert cs["target_related"] == 1, cs
        ev = _ev_with_evidence(fx, sid)
        fx.db.add_finding(sid, "PASS", expect="预期1 演示", actual="过",
                          event_ids=[ev])
        (fx.tmp / "current_session").write_text(str(sid), encoding="utf-8")
        r = _cli(fx, "finish", "--status", "PASS", "--summary", "全过了")
        blob = (r.stdout or "") + (r.stderr or "")
        assert r.returncode != 0, blob[-400:]
        assert "不能判 PASS" in blob, blob[-400:]


def main() -> int:
    failed = []
    for name, fn in CASES:
        try:
            fn()
            print(f"  PASS  {name}")
        except Exception as e:  # noqa: BLE001
            failed.append((name, e))
            print(f"  FAIL  {name}: {e}")
    print(f"\n{len(CASES) - len(failed)}/{len(CASES)} 通过")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
