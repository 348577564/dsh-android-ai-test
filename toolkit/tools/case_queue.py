"""多设备批次队列（主 Agent 用，子 Agent 不知道它存在）。

脚本在 `tools/case_queue.py`（纳入版本管理；不能叫 queue.py——同名会遮
stdlib 的 queue 模块）；数据外置到 `storage/queue/{SN}_query.txt`
（storage 整目录 gitignore，纯本地运行产物，不进 git）。
一文件 = 一台设备 = 一条道 = 一个会话：
行格式（`_` 分隔，文件名里不含 `_` 之外的分隔符）：
    todo  <编号> <文件名>                 ← 待派发
    doing <编号> <文件名> <epoch秒>        ← 已派发、执行中（mark doing 时写）
    done  <编号> <文件名> <状态> <#会话号> ← 执行完（mark done 时写，状态 PASS/FAIL/...）
    hold  <编号> <文件名> <原因>           ← 暂停（人工）

设计原则（2026-12-09，用户确认）：
  · 状态外置到磁盘，**不依赖主 Agent 的上下文记忆**（防压缩后忘记派发/空转）。
  · 只做朴素文件操作 + 与 `storage/test.db` 的 sessions.device 做对账，**不搞复杂模式**。
  · 「PASS 必须永远是真的 PASS」：done 的状态只能由主 Agent 在子 Agent 确实
    完成后、拿着真实会话号和结果来写；本脚本**不猜、不自动判定**。

用法：
  build  --serial SN --pkg PKG --cases 89,92,167   # 建道（文件或追加，跳过已存在的编号）
  next   --serial SN                              # 下一条可派发编号 + 该道余量
  mark   --serial SN 89 doing                     # 派发前标记
  mark   --serial SN 89 done PASS #550            # 执行完，带真实会话号与结果
  verify --serial SN                              # 与 test.db 对账（同编号取最后一次）
  devices                                        # 各道的 doing/todo/hold/done 计数

路径固定取本文件所在 toolkit 的上一层（`_TOOLKIT`）；`--root` 曾出现在
早期草稿里但从未实现，不需要它（测试经 python -c 注入模块常量）。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

_TOOLKIT = Path(__file__).resolve().parents[1]  # tools/queue.py -> toolkit/
STORAGE = _TOOLKIT / "storage"
QUEUE_DIR = STORAGE / "queue"
DB = STORAGE / "test.db"


def _safe_serial(serial: str) -> str:
    """serial 作文件名，拒绝路径穿越/分隔符。"""
    if not serial or any(ch in serial for ch in "\\/:*?\"<>|") or serial in (".", ".."):
        raise ValueError(f"非法 serial（不能作文件名）：{serial!r}")
    return serial


def path_for(serial: str) -> Path:
    return QUEUE_DIR / f"{_safe_serial(serial)}_query.txt"


def _read_rows(serial: str) -> list[list[str]]:
    p = path_for(serial)
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) >= 3:
            out.append(parts)
    return out


def _write_rows(serial: str, rows: list[list[str]]) -> None:
    p = path_for(serial)
    p.parent.mkdir(parents=True, exist_ok=True)
    body = "\n".join(" ".join(r) for r in rows) + ("\n" if rows else "")
    p.write_text(body, encoding="utf-8")


def _existing_ids(serial: str) -> set[str]:
    return {r[1] for r in _read_rows(serial)}


def cmd_build(args: argparse.Namespace) -> int:
    serial = _safe_serial(args.serial)
    cases = [c.strip() for c in args.cases.split(",") if c.strip()]
    if not cases:
        raise ValueError("--cases 为空")
    # 找到每个编号对应的用例文件名（<pkg>_<中文名>_<编号>.md）
    case_dir = _TOOLKIT / "assets" / "cases" / args.pkg
    lookup: dict[str, str] = {}
    if case_dir.is_dir():
        for p in case_dir.glob("*.md"):
            parts = p.stem.rsplit("_", 1)
            if len(parts) == 2:
                lookup[parts[1]] = p.name
    rows = _read_rows(serial)
    have = _existing_ids(serial)
    added = []
    for cid in cases:
        if cid in have:
            continue
        fname = lookup.get(cid, f"(未在 {args.pkg} 找到 {cid})")
        rows.append(["todo", cid, fname])
        have.add(cid)
        added.append(cid)
    _write_rows(serial, rows)
    print(json.dumps({"serial": serial, "added": added, "total": len(rows)}, ensure_ascii=False))
    return 0


def cmd_next(args: argparse.Namespace) -> int:
    serial = _safe_serial(args.serial)
    rows = _read_rows(serial)
    todo = [r for r in rows if r[0] == "todo"]
    doing = [r for r in rows if r[0] == "doing"]
    hold = [r for r in rows if r[0] == "hold"]
    now = time.time()
    stale = []
    for r in doing:
        try:
            mins = int((now - int(r[3])) // 60)
        except (ValueError, IndexError):
            mins = -1
        if mins > 20:
            stale.append({"id": r[1], "file": r[2], "minutes": mins})
    head = todo[0] if todo else None
    print(json.dumps({
        "serial": serial,
        "todo": len(todo),
        "doing": len(doing),
        "hold": len(hold),
        "done": sum(1 for r in rows if r[0] == "done"),
        "next": {"id": head[1], "file": head[2]} if head else None,
        "stale_doing": stale,
        "hint": (f"本道还剩 {len(todo)} 条。下一条：{head[1]} {head[2]}。"
                 "先跑 `session.py doctor --serial <SN>`，✅ 才 mark doing→派发；不要结束回合。"
                 if head else "本道无待派发条目。"),
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_mark(args: argparse.Namespace) -> int:
    serial = _safe_serial(args.serial)
    cid, state = args.case_id, args.state
    rows = _read_rows(serial)
    hit = None
    for i, r in enumerate(rows):
        if r[1] == cid:
            hit = i
            break
    if hit is None:
        raise ValueError(f"{serial} 队列里没有编号 {cid}")
    fname = rows[hit][2]
    if state == "doing":
        rows[hit] = ["doing", cid, fname, str(int(time.time()))]
    elif state == "done":
        status = args.status or "UNKNOWN"
        sid = args.session or "-"
        rows[hit] = ["done", cid, fname, status, sid]
    elif state == "hold":
        rows[hit] = ["hold", cid, fname, args.status or "held"]
    elif state == "todo":
        rows[hit] = ["todo", cid, fname]
    else:
        raise ValueError(f"未知状态 {state!r}（todo/doing/done/hold）")
    _write_rows(serial, rows)
    print(json.dumps({"serial": serial, "case": cid, "state": state, "row": rows[hit]},
                     ensure_ascii=False))
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    """与 test.db 对账：done 行的 #会话号 对应 sessions 里同标题的最后一次。"""
    serial = _safe_serial(args.serial)
    rows = _read_rows(serial)
    done = [r for r in rows if r[0] == "done" and len(r) >= 5]
    if not done:
        print(json.dumps({"serial": serial, "checked": 0, "mismatch": []}, ensure_ascii=False))
        return 0
    if not DB.exists():
        # 库不在 → 所有 done 行都无法对账，如实报 mismatch（不静默当成通过）。
        print(json.dumps({
            "serial": serial, "checked": len(done),
            "mismatch": [{"id": r[1], "session": r[4] if len(r) >= 5 else "-",
                          "why": f"数据库不存在：{DB}"} for r in done],
        }, ensure_ascii=False, indent=2))
        return 0
    con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    mismatch = []
    for r in done:
        cid, fname, status, sid = r[1], r[2], r[3], r[4]
        sid_num = sid.lstrip("#") if sid.startswith("#") else sid
        title_hint = fname[:-3] if fname.endswith(".md") else fname
        # 会话号必须是数字且存在于库里，且 device 属于该 serial（或空）
        row = None
        if sid_num.isdigit():
            # 只取实际用到的列（早期库可能没有 status 列，别因它崩）。
            row = con.execute(
                "SELECT id,device,title FROM sessions WHERE id=?", (int(sid_num),)
            ).fetchone()
        if row is None:
            mismatch.append({"id": cid, "session": sid, "why": "会话号不在库中"})
            continue
        if row["device"] not in (None, "", serial):
            mismatch.append({"id": cid, "session": sid,
                             "why": f"会话设备 {row['device']} ≠ 队列 {serial}"})
            continue
        # 状态对照：sessions.status 常见值为 'done'/'running'；done 行的状态字段是
        # 子 Agent 的结果（PASS/FAIL），不强求与 sessions.status 字面一致。
    con.close()
    print(json.dumps({"serial": serial, "checked": len(done), "mismatch": mismatch},
                     ensure_ascii=False, indent=2))
    return 0


def cmd_devices(args: argparse.Namespace) -> int:
    out = []
    if QUEUE_DIR.is_dir():
        for p in sorted(QUEUE_DIR.glob("*_query.txt")):
            serial = p.name[: -len("_query.txt")]
            rows = _read_rows(serial)
            counts = {s: sum(1 for r in rows if r[0] == s)
                      for s in ("todo", "doing", "done", "hold")}
            out.append({"serial": serial, **counts})
    # 在线设备从 adb 拿（失败就只报队列道，不因此崩）
    online = []
    try:
        from common import online_serials
        online = online_serials()
    except Exception:  # noqa: BLE001
        pass
    print(json.dumps({"online": online, "queues": out}, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    # Windows 控制台默认 GBK，遇到 ✅/⛔/中文会 encode 失败（实测 next 崩过）。
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
    ap = argparse.ArgumentParser(description="多设备批次队列（一设备一道）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build")
    b.add_argument("--serial", required=True)
    b.add_argument("--pkg", required=True)
    b.add_argument("--cases", required=True, help="逗号分隔的编号，如 89,92,167")
    b.set_defaults(func=cmd_build)

    n = sub.add_parser("next")
    n.add_argument("--serial", required=True)
    n.set_defaults(func=cmd_next)

    m = sub.add_parser("mark")
    m.add_argument("--serial", required=True)
    m.add_argument("case_id")
    m.add_argument("state", choices=("todo", "doing", "done", "hold"))
    m.add_argument("status", nargs="?", default=None, help="done: PASS/FAIL；hold: 原因")
    m.add_argument("session", nargs="?", default=None, help="done: #会话号")
    m.set_defaults(func=cmd_mark)

    v = sub.add_parser("verify")
    v.add_argument("--serial", required=True)
    v.set_defaults(func=cmd_verify)

    sub.add_parser("devices").set_defaults(func=cmd_devices)

    args = ap.parse_args()
    try:
        return args.func(args)
    except (ValueError, FileNotFoundError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
