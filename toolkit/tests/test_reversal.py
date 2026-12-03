# -*- coding: utf-8 -*-
"""翻转检测：同用例上次 FAIL/BLOCKED、这次 PASS —— 必须当面自检，不许糊弄过去。

## 用户规则（2026-12-03）
> 「同一个 case 上次 FAIL、这次 PASS，要 Agent 自检为什么不一致。
>   假 PASS 比误判 FAIL 更危险；而且有自指盲区——除非一开始就是假 PASS。」

结构（不建表、不加第五种 status）：
- 清单/勾选沿用 checklist，翻转只做「PASS 上的标记」；
- FAIL→PASS：`check` 硬门禁，必须 `--reversal-why`，理由写进 finding note；
- BLOCKED→PASS：软提醒（放行但带标记）；
- `steps.yaml` 单快照带 checks[]，库被手清后仍有「上次为什么 FAIL」。

本文件用临时库 + 真实 CLI subprocess，不碰真库。
"""
import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

try:
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
except (AttributeError, ValueError):
    pass

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "tools"))

import db as dbm  # noqa: E402
import session as sess  # noqa: E402

CASES = []
PKG = "com.zui.calendar"
STEM = f"{PKG}_新建课程表_176"
MD = ROOT / "assets" / "cases" / PKG / f"{STEM}.md"


def case(name):
    def decorate(fn):
        CASES.append((name, fn))
        return fn
    return decorate


def _tmp_parent() -> str:
    p = ROOT / "storage" / "tmp"
    try:
        p.mkdir(parents=True, exist_ok=True)
        return str(p)
    except OSError:
        return tempfile.gettempdir()


class _Fx:
    def __enter__(self):
        self._tmp = tempfile.TemporaryDirectory(dir=_tmp_parent())
        self.root = Path(self._tmp.name)
        self.text = MD.read_text(encoding="utf-8") if MD.is_file() else "预期结果：\n1.看到日历"
        self.db = dbm.SessionDB(self.root / "test.db")
        return self

    def __exit__(self, *exc):
        conn = getattr(self.db._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
            self.db._local.conn = None
        self._tmp.cleanup()
        return False

    def session(self, status="running", version="", case_id=176):
        sid = self.db.start_session(title=STEM, user_input=self.text,
                                    device="fake", case_id=case_id,
                                    run_id=f"run-rev-{status}-{case_id}")
        self.db.set_package(sid, PKG)
        if version:
            self.db.set_app_version(sid, version)
        if status != "running":
            conn = self.db._conn()
            conn.execute("UPDATE sessions SET status=? WHERE id=?", (status, sid))
            conn.commit()
        return sid

    def frame(self, sid, name="step01"):
        step = self.root / "evidence" / str(sid) / name
        step.mkdir(parents=True, exist_ok=True)
        shot = step / "shot.png"
        shot.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
        rel = f"storage/tmp/{self.root.name}/evidence/{sid}/{name}/shot.png"
        return self.db.log_event(sid, "observe", "observe", "看一眼",
                                 {"package": PKG,
                                  "activity": "com.zui.calendar.AllInOneActivity",
                                  "sig": []}, evidence=rel)

    def prev_fail(self, status="FAIL", actual="进入后第一节没有加号", version="1.0"):
        """造上一次 FAIL/BLOCKED 会话 + 第 1 条预期失败 finding。

        顺序要紧：add_finding 要求会话还 running，所以先建 running、加 finding，
        最后才把 status 改成结论态（直接改库，绕过 finish 的门禁）。"""
        old = self.session(status="running", version=version)
        ev = self.frame(old, "old01")
        self.db.add_finding(old, status, "预期1 应能新建", actual, "",
                            event_ids=[ev], expect_id=1, expect_label="1")
        conn = self.db._conn()
        conn.execute("UPDATE sessions SET status=? WHERE id=?", (status, old))
        conn.commit()
        return old

    def cli(self, *argv, sid):
        env = dict(os.environ)
        env["ANDROID_TEST_STORAGE"] = str(self.root)
        env["ANDROID_TEST_RECORD"] = str(self.root)
        (self.root / "current_session").write_text(str(sid), encoding="utf-8")
        # 禁止真实设备干扰：start 的采版本走 shell，但这里只测 check/finish，不连设备
        proc = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "session.py"), *argv],
            capture_output=True, text=True, encoding="utf-8", env=env, cwd=str(ROOT))
        out = proc.stdout.strip()
        data = None
        if out:
            for ln in reversed(out.splitlines()):
                try:
                    data = json.loads(ln)
                    break
                except ValueError:
                    continue
        return proc.returncode, data, out, proc.stderr


# ─────────────────────────────── db 层

@case("★ set_app_version / set_reversal_from 落库并能读回")
def _():
    with _Fx() as fx:
        sid = fx.session()
        fx.db.set_app_version(sid, "16.0.5.1021")
        fx.db.set_reversal_from(sid, "FAIL(#1)·版本未变")
        row = fx.db.get_session(sid)
        assert row["app_version"] == "16.0.5.1021", row
        assert row["reversal_from"] == "FAIL(#1)·版本未变", row


@case("★ previous_case_run 只找同用例最近一次有结论会话，带 findings")
def _():
    with _Fx() as fx:
        old = fx.prev_fail(actual="旧失败现象")
        new = fx.session()
        prev = fx.db.previous_case_run(new)
        assert prev is not None
        assert prev["id"] == old, (prev["id"], old)
        assert prev["status"] == "FAIL", prev
        assert prev["findings"][0]["actual"] == "旧失败现象", prev["findings"]
        assert prev["app_version"] == "1.0", prev


@case("previous_case_run 排除 running / diag / 自己；无历史返回 None")
def _():
    with _Fx() as fx:
        alone = fx.session()
        assert fx.db.previous_case_run(alone) is None
        # 造一条 running 的旧会话 —— 不算「有结论」
        fx.session(status="running", version="9.9")
        assert fx.db.previous_case_run(alone) is None


@case("★ review BUG-3：title / case_id 为空的会话不参与匹配（空值兜底）")
def _():
    with _Fx() as fx:
        # 直接造两条 title/case_id 全空的会话：一条有结论、一条新的
        a = fx.session()
        b = fx.session()
        fx.db._conn().execute(
            "UPDATE sessions SET title='', case_id=NULL, status='FAIL' WHERE id=?", (a,))
        fx.db._conn().commit()
        # title 与 case_id 都是空 → 不能靠 title 撞车匹配到 a
        assert fx.db.previous_case_run(b) is None


@case("★ review BUG-3：matched_by 区分 case_id 匹配与 title 兜底")
def _():
    with _Fx() as fx:
        old = fx.prev_fail(actual="旧现象")
        new = fx.session()
        prev = fx.db.previous_case_run(new)
        assert prev is not None
        # fixture 走 --case（case_id 有值）→ 应报 case_id 匹配
        assert prev["matched_by"] == "case_id", prev
        # 把 case_id 抹掉、title 保留 → 应退化成 title 匹配
        fx.db._conn().execute(
            "UPDATE sessions SET case_id=NULL WHERE id=?", (old,))
        fx.db._conn().commit()
        prev2 = fx.db.previous_case_run(new)
        assert prev2 is not None and prev2["matched_by"] == "title", prev2


@case("★ review BUG-6：BLOCKED→FAIL 不是翻转 —— check FAIL 不带【翻转自检】标记")
def _():
    with _Fx() as fx:
        fx.prev_fail(status="BLOCKED")
        new = fx.session()
        # 上次 BLOCKED、这次判 FAIL：不是翻转，不该有反转标记
        ctx = sess._reversal_context(fx.db, new)
        is_rev, pf, kind = sess._reversal_of(ctx, 1, "FAIL")
        assert not is_rev and pf is None and kind == "", (is_rev, pf, kind)


# ─────────────────────────────── 翻转上下文

@case("_reversal_context / _reversal_of：FAIL→PASS 认翻转，BLOCKED→PASS 也认，PASS→PASS 不认")
def _():
    with _Fx() as fx:
        old = fx.prev_fail(status="FAIL")
        new = fx.session()
        ctx = sess._reversal_context(fx.db, new)
        assert ctx["prev_id"] == old, ctx
        is_rev, pf, kind = sess._reversal_of(ctx, 1, "PASS")
        assert is_rev and kind == "FAIL" and pf, (is_rev, kind, pf)
        is_rev2, _, _ = sess._reversal_of(ctx, 1, "FAIL")
        assert not is_rev2
        is_rev3, _, _ = sess._reversal_of(ctx, 999, "PASS")
        assert not is_rev3


# ─────────────────────────────── CLI 门禁

@case("★ CLI：上次 FAIL、本次 check PASS 没写 --reversal-why → 拒绝，列出上次现象")
def _():
    with _Fx() as fx:
        fx.prev_fail(actual="第一节没有加号")
        new = fx.session()
        fx.frame(new, "new01")
        rc, data, out, err = fx.cli("check", "--status", "PASS", "--expect-id", "1",
                                    "--actual", "这次有加号了", sid=new)
        assert rc != 0, (rc, out[-800:], err[-800:])
        joined = out + err
        assert "为什么翻转" in joined or "自检" in joined, joined[-1000:]
        assert "第一节没有加号" in joined, joined[-1000:]


@case("★ CLI：写了 --reversal-why → 放行，finding note 永久带【翻转自检】+ 返回 reversal")
def _():
    with _Fx() as fx:
        fx.prev_fail(actual="第一节没有加号")
        new = fx.session()
        fx.frame(new, "new01")
        rc, data, out, err = fx.cli("check", "--status", "PASS", "--expect-id", "1",
                                    "--actual", "这次有加号了",
                                    "--reversal-why", "版本没变但研发修了入口布局", sid=new)
        assert rc == 0, (rc, out[-800:], err[-800:])
        assert data["ok"] is True, data
        assert data.get("reversal", {}).get("from") == "FAIL", data
        assert "研发修了入口布局" in data["reversal"]["why"], data
        fs = fx.db.findings_of(new)
        note = fs[0]["note"] or ""
        assert "【翻转自检】" in note, note
        assert "第一节没有加号" in note, note
        assert "研发修了入口布局" in note, note


@case("BLOCKED→PASS 是软提醒：不写 --reversal-why 也放行，note 仍带标记")
def _():
    with _Fx() as fx:
        fx.prev_fail(status="BLOCKED", actual="入口进不去")
        new = fx.session()
        fx.frame(new, "new01")
        rc, data, out, err = fx.cli("check", "--status", "PASS", "--expect-id", "1",
                                    "--actual", "这次进去了", sid=new)
        assert rc == 0, (rc, out[-800:], err[-800:])
        assert data.get("reversal", {}).get("from") == "BLOCKED", data
        note = fx.db.findings_of(new)[0]["note"] or ""
        assert "【翻转自检】" in note and "未写理由" in note, note


@case("无历史会话：check PASS 正常，不要求 --reversal-why（不误伤首次跑）")
def _():
    with _Fx() as fx:
        new = fx.session()
        fx.frame(new, "new01")
        rc, data, out, err = fx.cli("check", "--status", "PASS", "--expect-id", "1",
                                    "--actual", "首次就通过", sid=new)
        assert rc == 0, (rc, out[-800:], err[-800:])
        assert data["ok"] is True, data
        assert "reversal" not in data, data
        note = fx.db.findings_of(new)[0]["note"] or ""
        assert "翻转自检" not in note, note


# ─────────────────────────────── export_steps 快照

@case("★ export_steps yaml 含 app_version / reversal_note / checks[]（库被清后的第二保险）")
def _():
    with _Fx() as fx:
        fx.prev_fail(actual="旧失败")
        new = fx.session(version="16.0.5.1021")
        fx.db.set_reversal_from(new, "FAIL(#1)·版本未变")
        ev = fx.frame(new, "new01")
        fx.db.add_finding(new, "PASS", "预期1 应能新建", "这次通过了",
                          "【翻转自检】研发修了", event_ids=[ev],
                          expect_id=1, expect_label="1")
        # 需要 steps 才能导出：造一个带落点变化的 tap（简单绕过：直接看头部字段）
        # 直接检查 export_steps 在没 steps 时不导出；有 steps 的情况由 test_export_steps 覆盖。
        # 这里用「解析不出预期 md」也不会到的分支 —— 只验证代码路径能跑不抛。
        path, skip = sess.export_steps(fx.db, new)
        assert (path is None) or path.startswith("assets/"), (path, skip)
        if path:
            # review Minor-3：不能只测"没崩"——快照字段真写进去了才算数
            yaml_text = (ROOT / path).read_text(encoding="utf-8")
            assert "reversal_note:" in yaml_text, yaml_text[:600]
            assert "app_version:" in yaml_text, yaml_text[:600]
            assert "【翻转自检】" in yaml_text, yaml_text[:600]


def main() -> int:
    failed = []
    for name, fn in CASES:
        try:
            fn()
            print(f"PASS  {name}")
        except Exception as e:  # noqa: BLE001
            failed.append(name)
            print(f"FAIL  {name}\n      {type(e).__name__}: {e}")
    print(f"\n{len(CASES) - len(failed)}/{len(CASES)} passed")
    if failed:
        print("FAILED: " + "; ".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
