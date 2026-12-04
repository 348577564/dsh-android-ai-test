# -*- coding: utf-8 -*-
"""session.py finish 双闸门 + --force 删除 + doctor 对账单测（层3+层5 防线）。

- 孤儿闸门：会话窗内 evidence/_orphan 有新增 → finish 拒绝，需 --ack-orphan
- 崩溃词闸门：PASS + summary 提崩溃 + 库里 0 crash 事件 → 拒绝，需 --ack-crash
  （否定式「无崩溃 / crash_events=0 / 未发生 ANR」不误伤）
- start --force 已删（2026-12-03 用户裁决：直接删掉；argparse rc=2）
- doctor：无残留 rc=0「✅ 可派发」；有 running 会话 rc=2；收尾后恢复 rc=0
背景 = #367 事故（并发执行者抢 run 指针 + 联想设置崩溃发生在无会话空窗）。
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
SESSION = TOOLS / "session.py"


def _tmp_parent() -> Path:
    cand = ROOT / "storage" / "tmp"
    try:
        cand.mkdir(parents=True, exist_ok=True)
        return cand
    except OSError:
        return Path(tempfile.gettempdir())


class _Fx:
    """独立临时库夹具（模式照抄 tests/test_crash_verdict.py）。"""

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


def _cli(fx: _Fx, *argv: str, timeout: int = 120):
    env = dict(os.environ)
    env["ANDROID_TEST_STORAGE"] = str(fx.tmp)
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("ANDROID_TEST_SESSION_ID", None)
    return subprocess.run([sys.executable, str(SESSION), *argv], env=env,
                          capture_output=True, text=True, encoding="utf-8",
                          timeout=timeout)


def _touch_orphan(fx: _Fx, name: str = "case999/step01/dump.xml",
                  age_seconds: float = 0.0) -> Path:
    p = fx.tmp / "evidence" / "_orphan" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("<hierarchy/>", encoding="utf-8")
    if age_seconds:
        t = time.time() - age_seconds
        os.utime(p, (t, t))
    return p


def _make_valid_pass(fx: _Fx, sid: int, png: Path):
    png.parent.mkdir(parents=True, exist_ok=True)
    png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
    ev = fx.db.log_event(sid, "act", "act tap", "带证据的一步", {"a": 1},
                         evidence="storage/tmp/_finish_gate_evidence.png")
    fx.db.add_finding(sid, "PASS", expect="预期1 演示", actual="全部通过",
                      event_ids=[ev])


# ── 孤儿闸门 ─────────────────────────────────────────────────────
def case_orphan_blocks_finish():
    fx = _Fx()
    try:
        sid = fx.db.start_session("孤儿测试", "i", None)
        _touch_orphan(fx)
        r = _cli(fx, "finish", "--id", str(sid), "--status", "BLOCKED",
                 "--summary", "s")
        assert r.returncode != 0, "窗内孤儿证据应拦住 finish"
        blob = r.stdout + r.stderr
        assert "--ack-orphan" in blob and "孤儿证据文件" in blob, blob[:400]
    finally:
        fx.__exit__()
    print("orphan_blocks_finish ok")


def case_orphan_ack_passes_and_logs():
    fx = _Fx()
    try:
        sid = fx.db.start_session("孤儿ack", "i", None)
        _touch_orphan(fx)
        r = _cli(fx, "finish", "--id", str(sid), "--status", "BLOCKED",
                 "--summary", "s", "--ack-orphan")
        assert r.returncode == 0, \
            f"ack 后应放行: out={r.stdout[:300]} err={r.stderr[:300]}"
        assert '"ok"' in r.stdout, r.stdout[:300]
        rows = fx.db._conn().execute(
            "SELECT data_json FROM events WHERE session_id=? AND kind='ack'",
            (sid,)).fetchall()
        assert len(rows) == 1, f"应落 1 条 ack 事件，实际 {len(rows)}"
        data = json.loads(rows[0][0])
        assert data.get("ack_orphan") is True, data
    finally:
        fx.__exit__()
    print("orphan_ack_passes_and_logs ok")


def case_stale_orphan_does_not_block():
    fx = _Fx()
    try:
        sid = fx.db.start_session("旧孤儿", "i", None)
        _touch_orphan(fx, name="case111/step01/dump.xml", age_seconds=3600)
        r = _cli(fx, "finish", "--id", str(sid), "--status", "BLOCKED",
                 "--summary", "s")
        assert r.returncode == 0, \
            f"窗前旧孤儿不应拦: out={r.stdout[:300]} err={r.stderr[:300]}"
    finally:
        fx.__exit__()
    print("stale_orphan_does_not_block ok")


# ── 崩溃词闸门 ───────────────────────────────────────────────────
def case_crash_word_blocks_pass():
    fx = _Fx()
    try:
        sid = fx.db.start_session("崩溃词", "i", None)
        r = _cli(fx, "finish", "--id", str(sid), "--status", "PASS",
                 "--summary", "过程中系统发生了一次崩溃，但功能正常")
        assert r.returncode != 0, "PASS+崩溃词+0 crash 事件应拦"
        blob = r.stdout + r.stderr
        assert "--ack-crash" in blob and "0 个崩溃事件" in blob, blob[:400]
        assert "PASS requires all findings PASS" not in blob, \
            "关键词闸门应先于 db 层 findings 校验"
    finally:
        fx.__exit__()
    print("crash_word_blocks_pass ok")


def case_crash_word_ack_reaches_db_layer():
    fx = _Fx()
    try:
        sid = fx.db.start_session("崩溃词ack", "i", None)
        r = _cli(fx, "finish", "--id", str(sid), "--status", "PASS",
                 "--summary", "发生了崩溃", "--ack-crash")
        assert r.returncode != 0, "无 findings 的 PASS 应被 db 层拒"
        blob = r.stdout + r.stderr
        assert "--ack-crash" not in blob, "ack 后不应再提 --ack-crash"
        assert "PASS requires all findings PASS" in blob, blob[:400]
    finally:
        fx.__exit__()
    print("crash_word_ack_reaches_db_layer ok")


def case_negation_not_flagged():
    fx = _Fx()
    try:
        sid = fx.db.start_session("否定式", "i", None)
        r = _cli(fx, "finish", "--id", str(sid), "--status", "PASS",
                 "--summary", "全程无崩溃，crash_events=0，未发生 ANR，"
                              "Completed with 0 crashes")
        blob = r.stdout + r.stderr
        assert "--ack-crash" not in blob, f"否定式不应误伤: {blob[:400]}"
        assert r.returncode != 0  # db 层因无 findings 拒 PASS，与关键词闸门无关
        assert "PASS requires all findings PASS" in blob, blob[:400]
    finally:
        fx.__exit__()
    print("negation_not_flagged ok")


def case_valid_pass_clean_and_crashword():
    """合法 PASS：干净 summary 直接放行；带崩溃词 + --ack-crash 也放行。"""
    png = ROOT / "storage" / "tmp" / "_finish_gate_evidence.png"
    fx = _Fx()
    try:
        sid = fx.db.start_session("合法PASS", "i", None)
        _make_valid_pass(fx, sid, png)
        r = _cli(fx, "finish", "--id", str(sid), "--status", "PASS",
                 "--summary", "预期1 演示=通过")
        assert r.returncode == 0, \
            f"合法PASS不应被拦: out={r.stdout[:300]} err={r.stderr[:400]}"

        sid2 = fx.db.start_session("合法PASS崩溃词", "i", None)
        _make_valid_pass(fx, sid2, png)
        r2 = _cli(fx, "finish", "--id", str(sid2), "--status", "PASS",
                  "--summary", "预期1 演示=通过；期间系统进程出现崩溃"
                              "（与被测无关，已核对 crash.log）",
                  "--ack-crash")
        assert r2.returncode == 0, \
            f"ack 后合法PASS应放行: out={r2.stdout[:300]} err={r2.stderr[:400]}"
        assert '"ok"' in r2.stdout, r2.stdout[:300]
    finally:
        try:
            png.unlink()
        except FileNotFoundError:
            pass
        fx.__exit__()
    print("valid_pass_clean_and_crashword ok")


def case_real_crash_phrasing_flagged():
    """★ O1 回归：2026-12-03 review 实测被误伤成"否定式"的 4 种真实写法。

    旧正则「(无|没有|未|不再|没)[^\n。；;]{0,12}?(崩溃|...)」把整句吃掉 →
    "未处理，导致ANR" 这种**真在报崩溃**的 summary 直接放行判 PASS。
    """
    fx = _Fx()
    try:
        worst = [
            "过程中未做任何操作，联想设置进程崩溃，结论 FAIL",
            "已验证无问题，崩溃与被测无关",
            "未处理，导致ANR",
            "期间出现 ANR（应用无响应）",
        ]
        for i, text in enumerate(worst):
            sid = fx.db.start_session("真崩溃第%d句" % i, "i", None)
            r = _cli(fx, "finish", "--id", str(sid), "--status", "PASS",
                     "--summary", text)
            blob = r.stdout + r.stderr
            assert "--ack-crash" in blob, \
                f"这句是真在报崩溃，必须被拦，却放行了：{text!r}"
            done = _cli(fx, "finish", "--id", str(sid), "--status", "ERROR",
                        "--summary", "本句仅用于闸门回归")
            assert done.returncode == 0
    finally:
        fx.__exit__()
    print("real_crash_phrasing_flagged ok")


def case_ack_orphan_noop_not_logged():
    """★ O3 回归：带了 --ack-orphan 但没有孤儿 → 不写无对象的 ack 事件。"""
    fx = _Fx()
    try:
        sid = fx.db.start_session("空ack", "i", None)
        r = _cli(fx, "finish", "--id", str(sid), "--status", "BLOCKED",
                 "--summary", "s", "--ack-orphan")
        assert r.returncode == 0, (r.stdout + r.stderr)[:300]
        rows = fx.db._conn().execute(
            "SELECT COUNT(*) FROM events WHERE session_id=? AND kind='ack'",
            (sid,)).fetchone()
        assert rows[0] == 0, "没有孤儿时不该写 ack 事件"
    finally:
        fx.__exit__()
    print("ack_orphan_noop_not_logged ok")


def case_ack_orphan_uses_relative_path():
    """★ O3 回归：ack 里的 orphan_files 存相对路径，不存绝对路径。"""
    fx = _Fx()
    try:
        sid = fx.db.start_session("相对路径ack", "i", None)
        _touch_orphan(fx, name="case888/step01/dump.xml")
        r = _cli(fx, "finish", "--id", str(sid), "--status", "BLOCKED",
                 "--summary", "s", "--ack-orphan")
        assert r.returncode == 0, (r.stdout + r.stderr)[:300]
        raw = fx.db._conn().execute(
            "SELECT data_json FROM events WHERE session_id=? AND kind='ack'",
            (sid,)).fetchone()[0]
        import json as _json
        files = _json.loads(raw)["orphan_files"]
        assert files, raw
        assert not any(str(f).startswith("/") or ":" in str(f) for f in files), \
            f"应为相对路径，实际 {files}"
    finally:
        fx.__exit__()
    print("ack_orphan_uses_relative_path ok")


def case_same_second_start_not_blocked():
    """★ O2 回归：上一会话的孤儿不应被算进紧接着 start 的新会话窗。"""
    fx = _Fx()
    try:
        sid = fx.db.start_session("紧接前一会话", "i", None)
        # started_at 精度是毫秒；写一个"started 之前 1 秒"的孤儿（模拟上一会话尾巴）
        _touch_orphan(fx, name="case777/step09/dump.xml", age_seconds=1.0)
        r = _cli(fx, "finish", "--id", str(sid), "--status", "BLOCKED",
                 "--summary", "s")
        assert r.returncode == 0, \
            f"start 之前的孤儿不该拦: {(r.stdout + r.stderr)[:300]}"
    finally:
        fx.__exit__()
    print("same_second_start_not_blocked ok")


# ── --force 删除 ────────────────────────────────────────────────
def case_start_force_removed():
    fx = _Fx()
    try:
        r = _cli(fx, "start", "--title", "t", "--input", "i", "--force")
        assert r.returncode == 2, \
            f"--force 应被 argparse 拒绝 rc=2，实际 {r.returncode}"
        assert "--force" in r.stderr, r.stderr[:300]
    finally:
        fx.__exit__()
    print("start_force_removed ok")


# ── doctor ──────────────────────────────────────────────────────
def case_doctor_clean_and_running():
    fx = _Fx()
    try:
        r = _cli(fx, "doctor")
        assert r.returncode == 0, \
            f"空库 doctor 应 rc=0: out={r.stdout[:300]} err={r.stderr[:300]}"
        out = json.loads(r.stdout)
        assert out["verdict"].startswith("✅") and out["blocking"] == [], out

        sid = fx.db.start_session("残留会话", "i", None)
        r2 = _cli(fx, "doctor")
        assert r2.returncode == 2, f"有 running 会话应 rc=2: {r2.stdout[:300]}"
        out2 = json.loads(r2.stdout)
        assert any("running 会话 #" in b for b in out2["blocking"]), out2

        rf = _cli(fx, "finish", "--id", str(sid), "--status", "ERROR",
                  "--summary", "测试收尾")
        assert rf.returncode == 0, rf.stdout[:200] + rf.stderr[:200]
        r3 = _cli(fx, "doctor")
        assert r3.returncode == 0, \
            f"收尾后应恢复可派发: out={r3.stdout[:300]} err={r3.stderr[:300]}"
    finally:
        fx.__exit__()
    print("doctor_clean_and_running ok")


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
