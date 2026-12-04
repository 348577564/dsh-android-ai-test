# -*- coding: utf-8 -*-
"""异常标注 sessions.anomalies 单测（用户提案 2026-12-04）。

三段：
  1) 失败落账 —— emit(ok=False) 写 kind='tool_fail'；rejected / 成功不落；
  2) finish 聚合六类 —— crash / verdict_flip（yaml 基准优先、库兜底）/
     ack_override / orphan_evidence / tool_retry / llm_error；
  3) session_stats 异常分层 —— fail_with_crash / fail_functional /
     pass_with_crash / verdict_flip / annotated。
历史不回填（用户裁决）：旧行 '[]' 被当无异常，分层只对新 finish 的会话准确。
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
SESSION = TOOLS / "session.py"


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
        sys.path.insert(0, str(TOOLS))
        import db as dbm
        self.db = dbm.SessionDB(str(self.tmp / "test.db"))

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
        try:
            sys.path.remove(str(TOOLS))
        except ValueError:
            pass
        self._td.cleanup()

    def env(self, sid=None) -> dict:
        e = dict(os.environ)
        e["ANDROID_TEST_STORAGE"] = str(self.tmp)
        e["PYTHONIOENCODING"] = "utf-8"
        if sid is None:
            e.pop("ANDROID_TEST_SESSION_ID", None)
        else:
            e["ANDROID_TEST_SESSION_ID"] = str(sid)
        return e

    def cli(self, *argv, timeout: int = 120):
        return subprocess.run([sys.executable, str(SESSION), *argv],
                              env=self.env(), capture_output=True, text=True,
                              encoding="utf-8", timeout=timeout)

    def kinds(self, sid):
        rows = self.db._conn().execute(
            "SELECT kind, tool, detail FROM events WHERE session_id=? ORDER BY id",
            (sid,)).fetchall()
        return [(r["kind"], r["tool"], r["detail"]) for r in rows]


def _pick(items, t):
    for a in items:
        if a.get("type") == t:
            return a
    return None


# ═════════ 1) 失败调用落账 ═════════
def case_emit_logs_tool_fail():
    fx = _Fx()
    try:
        sid = fx.db.start_session("落账探针", "i", None)
        d = fx.tmp / "probes"
        d.mkdir()
        script = d / "vision.py"
        script.write_text(
            "import sys\n"
            f"sys.path.insert(0, {str(TOOLS)!r})\n"
            "import common\n"
            "common.emit(False, {'error': '视觉模型调用失败: 503'})\n"
            "common.emit(False, {'error': '被拒', 'rejected': True})\n"
            "common.emit(True, {'note': '成功不落'})\n",
            encoding="utf-8")
        r = subprocess.run([sys.executable, str(script)], env=fx.env(sid),
                           capture_output=True, text=True, encoding="utf-8", timeout=60)
        assert r.returncode == 0, r.stderr[:300]
        tf = [k for k in fx.kinds(sid) if k[0] == "tool_fail"]
        assert len(tf) == 1, f"应只落 1 条 tool_fail，实际 {tf}"
        assert tf[0][1] == "vision", tf[0]
        assert "503" in tf[0][2], tf[0]
    finally:
        fx.__exit__()
    print("emit_logs_tool_fail ok")


def _mk_finding(fx, sid: int, status: str) -> None:
    """PASS/FAIL 终态在库里都有硬前提（db.finish_session）：PASS 必须≥1 条
    PASS finding，FAIL 必须有 FAIL finding（除非 terminated 崩溃收尾豁免）。
    照抄 test_finish_gates 的 _make_valid_pass 造一条最小合法断言。"""
    png = ROOT / "storage" / "tmp" / "_anom_evidence.png"
    png.parent.mkdir(parents=True, exist_ok=True)
    png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
    ev = fx.db.log_event(sid, "act", "act tap", "带证据的一步", {"a": 1},
                         evidence="storage/tmp/_anom_evidence.png")
    fx.db.add_finding(sid, status, expect="预期1 演示", actual="演示",
                      event_ids=[ev])


# ═════════ 2) finish 聚合 ═════════
def case_finish_aggregates_crash_llm_and_flip():
    fx = _Fx()
    try:
        s1 = fx.db.start_session("聚合基准", "i", None)
        _mk_finding(fx, s1, "PASS")
        r = fx.cli("finish", "--id", str(s1), "--status", "PASS",
                   "--summary", "上轮通过")
        assert r.returncode == 0, r.stdout[:300] + r.stderr[:300]
        s2 = fx.db.start_session("聚合基准", "i", None)  # 同标题 → 库兜底能配对
        fx.db.log_event(s2, "crash", "act crash", "⚠️system_server 崩",
                        {"crash_detected": True,
                         "crash": {"process": "system_server"}})
        fx.db.log_event(s2, "tool_fail", "vision", "视觉模型调用失败: 503", {})
        fx.db.log_event(s2, "tool_fail", "observe", "adb timeout", {})
        _mk_finding(fx, s2, "FAIL")
        r = fx.cli("finish", "--id", str(s2), "--status", "FAIL",
                   "--summary", "崩溃，判 FAIL")
        assert r.returncode == 0, r.stdout[:300] + r.stderr[:300]
        assert '"anomalies"' in r.stdout, "finish 输出应带 anomalies 字段"
        an = fx.db.get_anomalies(s2)
        c = _pick(an, "crash")
        assert c and c["n"] >= 1 and c["procs"] == ["system_server"], an
        f = _pick(an, "verdict_flip")
        assert f and f["from"] == "PASS" and f["to"] == "FAIL", an
        assert f["baseline"] == "db", f  # 无包名 → yaml 基准不可用 → 库兜底
        assert _pick(an, "llm_error")["n"] == 1, an
        tr = _pick(an, "tool_retry")
        assert tr["n"] == 1 and tr["tools"] == ["observe"], an
        assert _pick(an, "ack_override") is None, an
        # 同 title 的**上轮**不该被追溯打标（只标本次会话）
        assert fx.db.get_anomalies(s1) == [], "上轮 PASS 会话不应有标注"
    finally:
        fx.__exit__()
    print("finish_aggregates_crash_llm_and_flip ok")


def _sess_mod():
    sys.path.insert(0, str(TOOLS))
    import session
    return session


def case_yaml_baseline_preferred():
    sess = _sess_mod()
    orig = sess._steps_yaml_verdict
    sess._steps_yaml_verdict = lambda db, sid: ("FAIL", "5.0.24_old")
    try:
        fx = _Fx()
        try:
            sid = fx.db.start_session("yaml基准", "i", None)
            an = sess._compute_anomalies(fx.db, sid, "PASS", 0,
                                         False, False, None)
            f = _pick(an, "verdict_flip")
            assert f and f["baseline"] == "steps_yaml" and f["from_version"] == "5.0.24_old", an
            # 同结论 → 不记翻转
            an2 = sess._compute_anomalies(fx.db, sid, "FAIL", 0,
                                          False, False, None)
            assert _pick(an2, "verdict_flip") is None, an2
        finally:
            fx.__exit__()
    finally:
        sess._steps_yaml_verdict = orig
    print("yaml_baseline_preferred ok")


def case_ack_orphan_entries():
    sess = _sess_mod()
    fx = _Fx()
    try:
        sid = fx.db.start_session("ack组", "i", None)
        an = sess._compute_anomalies(fx.db, sid, "PASS", 0, True, False,
                                     ["a/dump.xml", "b/dump.xml"])
        assert _pick(an, "ack_override") == {"type": "ack_override",
                                             "gates": ["orphan"]}, an
        assert _pick(an, "orphan_evidence")["n"] == 2, an
        # 没有任何基准 → 保守不记翻转
        assert _pick(an, "verdict_flip") is None, an
    finally:
        fx.__exit__()
    print("ack_orphan_entries ok")


# ═════════ 3) stats 分层 ═════════
def case_stats_layers():
    fx = _Fx()
    try:
        s1 = fx.db.start_session("分层A", "i", None)
        _mk_finding(fx, s1, "FAIL")
        fx.db.finish_session(s1, "FAIL", "崩致")
        fx.db.set_anomalies(s1, [{"type": "crash", "n": 1, "procs": ["x"]}])
        s2 = fx.db.start_session("分层B", "i", None)
        _mk_finding(fx, s2, "FAIL")
        fx.db.finish_session(s2, "FAIL", "功能问题")
        fx.db.set_anomalies(s2, [])
        s3 = fx.db.start_session("分层C", "i", None)
        _mk_finding(fx, s3, "PASS")
        fx.db.finish_session(s3, "PASS", "带着崩溃放行（红旗）")
        fx.db.set_anomalies(s3, [{"type": "crash", "n": 1}])
        s4 = fx.db.start_session("分层D", "i", None)
        _mk_finding(fx, s4, "FAIL")
        fx.db.finish_session(s4, "FAIL", "翻转")
        fx.db.set_anomalies(s4, [{"type": "verdict_flip", "from": "PASS",
                                  "to": "FAIL", "baseline": "db"}])
        st = fx.db.session_stats()
        assert st["fail_n"] == 3 and st["pass_n"] == 1, st
        a = st["anomaly"]
        assert a["fail_with_crash"] == 1, a
        assert a["fail_functional"] == 2, a
        assert a["pass_with_crash"] == 1, a
        assert a["verdict_flip"] == 1, a
        assert a["annotated"] == 3, a
        # 老字段一个不少（分母口径没被动过）
        for k in ("total", "pass_n", "fail_n", "blocked_n", "running_n",
                  "error_n"):
            assert k in st, k
    finally:
        fx.__exit__()
    print("stats_layers ok")


CASES = [case_emit_logs_tool_fail,
         case_finish_aggregates_crash_llm_and_flip,
         case_yaml_baseline_preferred,
         case_ack_orphan_entries,
         case_stats_layers]

if __name__ == "__main__":
    for fn in CASES:
        fn()
    print(f"\n✅ test_anomalies 全部通过（{len(CASES)}）")
