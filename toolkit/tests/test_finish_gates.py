# -*- coding: utf-8 -*-
"""session.py finish 双闸门 + --force 删除 + doctor 对账单测（层3+层5 防线）。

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


def _make_valid_pass(fx: _Fx, sid: int, png: Path):
    png.parent.mkdir(parents=True, exist_ok=True)
    png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
    ev = fx.db.log_event(sid, "act", "act tap", "带证据的一步", {"a": 1},
                         evidence="storage/tmp/_finish_gate_evidence.png")
    fx.db.add_finding(sid, "PASS", expect="预期1 演示", actual="全部通过",
                      event_ids=[ev])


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
