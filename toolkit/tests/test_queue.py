"""队列脚本单测：build/next/mark/verify/devices + 真 PASS 保护。

跑法：python tests/test_queue.py（或 tests/run_all.py 自动收录）。
"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import case_queue as qmod  # noqa: E402


class TestQueue(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.serial = "TESTSN"
        qmod.QUEUE_DIR = self.root / "queue"
        qmod.QUEUE_DIR.mkdir(parents=True, exist_ok=True)
        qmod.DB = self.root / "test.db"
        # 预建带 sessions 表的库，让 mark done 的 verify 走「会话号不在库中」路径
        con = sqlite3.connect(qmod.DB)
        con.execute("CREATE TABLE sessions (id INTEGER, device TEXT, title TEXT)")
        con.commit()
        con.close()
        self.cases_dir = self.root / "assets" / "cases" / "com.demo"
        self.cases_dir.mkdir(parents=True)
        (self.cases_dir / "com.demo_标题_89.md").write_text("x", encoding="utf-8")
        (self.cases_dir / "com.demo_备注_92.md").write_text("x", encoding="utf-8")
        qmod._TOOLKIT = self.root

    def _run(self, *args):
        code = ("import sys;from pathlib import Path;"
                "sys.path.insert(0,%r);"
                "import case_queue as q;"
                "q.QUEUE_DIR=Path(%r);q.DB=Path(%r);q._TOOLKIT=Path(%r);"
                "sys.argv=%r;raise SystemExit(q.main())" % (
                    str(ROOT / "tools"), str(qmod.QUEUE_DIR), str(qmod.DB),
                    str(self.root), ["queue", *args]))
        r = subprocess.run([sys.executable, "-c", code], cwd=ROOT,
                           capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
        if r.returncode != 0:
            raise AssertionError(f"cmd={args} rc={r.returncode}\nSTDERR={r.stderr}\nSTDOUT={r.stdout}")
        return r

    def test_build_next_mark(self):
        r = self._run("build", "--serial", self.serial, "--pkg", "com.demo",
                      "--cases", "89,92")
        self.assertEqual(r.returncode, 0, r.stderr)
        rows = qmod._read_rows(self.serial)
        self.assertEqual([x[0] for x in rows], ["todo", "todo"])
        n = json.loads(self._run("next", "--serial", self.serial).stdout)
        self.assertEqual(n["next"]["id"], "89")
        self.assertEqual(n["todo"], 2)
        self._run("mark", "--serial", self.serial, "89", "doing")
        n = json.loads(self._run("next", "--serial", self.serial).stdout)
        self.assertEqual(n["next"]["id"], "92")
        self.assertEqual(n["doing"], 1)

    def test_mark_done_requires_real_session(self):
        """真 PASS：done 行必须带真实会话号，verify 会去库里核。"""
        self._run("build", "--serial", self.serial, "--pkg", "com.demo",
                  "--cases", "89")
        self._run("mark", "--serial", self.serial, "89", "doing")
        self._run("mark", "--serial", self.serial, "89", "done", "PASS", "#999")
        v = json.loads(self._run("verify", "--serial", self.serial).stdout)
        self.assertIn("会话号不在库中", v["mismatch"][0]["why"])

    def test_verify_device_mismatch(self):
        con = sqlite3.connect(qmod.DB)
        con.execute("INSERT INTO sessions VALUES (1, 'OTHER', 'x')")
        con.commit()
        con.close()
        self._run("build", "--serial", self.serial, "--pkg", "com.demo",
                  "--cases", "89")
        self._run("mark", "--serial", self.serial, "89", "done", "PASS", "#1")
        v = json.loads(self._run("verify", "--serial", self.serial).stdout)
        self.assertIn("≠", v["mismatch"][0]["why"])

    def test_devices_count(self):
        self._run("build", "--serial", self.serial, "--pkg", "com.demo",
                  "--cases", "89,92")
        d = json.loads(self._run("devices").stdout)
        mine = next(x for x in d["queues"] if x["serial"] == self.serial)
        self.assertEqual(mine["todo"], 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
