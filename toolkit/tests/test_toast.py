"""Toast 解析与动作流程的离线测试，不连接真实设备。

运行方式：python -m unittest discover -s toolkit/tests -p test_toast.py -v
"""
from contextlib import ExitStack, redirect_stderr, redirect_stdout
import importlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))
from toast import parse_toast_log, read_device_time, read_toast


EPOCH = 1796010000
START_MS = EPOCH * 1_000 + 2


def record(message, tag="uidumper", tick=1, pid=123):
    return f"[ {EPOCH}.{tick * 1000:06d} {pid:5d}:  456 I/{tag:<8} ]\n{message}\n\n"


class ParseTests(unittest.TestCase):
    def test_preserves_text_and_empty_string(self):
        for text in ("保存成功", " [名称], 第二项 ", "第一行\n\n第二行", "", "完成 😀"):
            with self.subTest(text=text):
                raw = record(f"detect toast:[{text}]", tick=3)
                self.assertEqual(parse_toast_log(raw, START_MS), text)

    def test_old_and_unrelated_records_are_ignored(self):
        raw = (record("detect toast:[历史]") + record("other", tick=3)
               + record("detect toast:[其它来源]", tag="other", tick=4))
        self.assertEqual(parse_toast_log(raw, START_MS), None)
        self.assertEqual(parse_toast_log("", START_MS), None)

    def test_timestamp_boundary_is_inclusive(self):
        old = record("detect toast:[旧]", tick=1).replace(".001000", ".001999")
        self.assertEqual(parse_toast_log(old, START_MS), None)
        raw = old + record("detect toast:[边界]", tick=2)
        self.assertEqual(parse_toast_log(raw, START_MS), "边界")

    def test_latest_timestamp_wins_and_equal_timestamps_use_last(self):
        raw = (record("detect toast:[新]", tick=5) + record("detect toast:[较早]", tick=3)
               + record("detect toast:[同刻最后]", tick=5))
        self.assertEqual(parse_toast_log(raw, START_MS), "同刻最后")

    def test_crlf_record_preserves_multiline_text(self):
        raw = record("detect toast:[第一行\n第二行]", tick=3).replace("\n", "\r\n")
        self.assertEqual(parse_toast_log(raw, START_MS), "第一行\r\n第二行")

    def test_malformed_record_returns_none(self):
        for raw in (record("detect toast:[截断", tick=3),
                    record("detect toast:[不完整]", tick=3).rstrip("\n"),
                    "unsupported detect toast:[格式]"):
            with self.subTest(raw=raw):
                text = parse_toast_log(raw, START_MS)
                self.assertIsNone(text)

    def test_malformed_after_valid_keeps_valid_text(self):
        text = parse_toast_log(record("detect toast:[有效]", tick=3)
                                     + record("detect toast:bad", tick=4), START_MS)
        self.assertEqual(text, "有效")

    def test_service_restart_records_are_ignored(self):
        self.assertEqual(parse_toast_log(record("[UiAutomator2Server] Starting Server"), START_MS), None)
        text = parse_toast_log(record("[UiAutomator2Server] Starting Server", tick=3)
                                     + record("detect toast:[恢复后]", tick=4), START_MS)
        self.assertEqual(text, "恢复后")


class FakeDevice:
    def __init__(self):
        self.records = [record("detect toast:[历史]")]
        self.trace = []
        self.commands = []
        self.text = "保存成功"
        self.fail_stage = None
        self.action_error = False
        self.date_output = f"{EPOCH}.002999999\n"

    def shell(self, args, timeout=None):
        self.commands.append((args, timeout))
        if isinstance(args, str):
            self.act("key")
            return SimpleNamespace(exit_code=0, output="")
        if args[0] == "date":
            self.trace.append("time")
            if self.fail_stage == "time":
                raise TimeoutError("device time timeout")
            if self.fail_stage == "time_exit":
                return SimpleNamespace(exit_code=1, output="denied")
            return SimpleNamespace(exit_code=0, output=self.date_output)
        if args[0] == "logcat":
            self.trace.append("read")
            if self.fail_stage == "read":
                raise TimeoutError("log read timeout")
            if self.fail_stage == "read_exit":
                return SimpleNamespace(exit_code=1, output="unsupported option")
            return SimpleNamespace(exit_code=0, output="".join(self.records))
        raise AssertionError(f"Unexpected shell command: {args}")

    def act(self, name):
        self.trace.append(name)
        if self.text is not None:
            self.records.append(record(f"detect toast:[{self.text}]", tick=len(self.records) + 2))
        if self.action_error:
            raise RuntimeError("injected action failure")

    def click(self, *args): self.act("tap")
    def long_click(self, *args): self.act("longclick")
    def send_keys(self, *args, **kwargs): self.act("input")
    def swipe(self, *args): self.act("swipe")
    def drag(self, *args): self.act("drag")
    def press(self, key): self.act(key)
    def window_size(self): return (1080, 1920)


class CaptureTests(unittest.TestCase):
    def test_device_nanoseconds_are_truncated_to_milliseconds(self):
        device = FakeDevice()
        self.assertEqual(read_device_time(device), START_MS)
        self.assertEqual(device.commands[0][0], ["date", "+%s.%N"])

    def test_snapshot_read_does_not_modify_device_logs(self):
        device = FakeDevice()
        since = read_device_time(device)
        device.click()
        before = list(device.records)
        self.assertEqual(read_toast(device, since), "保存成功")
        self.assertEqual(device.records, before)
        self.assertEqual(device.trace, ["time", "tap", "read"])
        self.assertEqual([args[0] for args, _ in device.commands], ["date", "logcat"])
        for args, timeout in device.commands:
            self.assertIsInstance(args, list)
            self.assertGreater(timeout, 0)
            self.assertNotIn("-c", args)
            self.assertNotIn("uiautomator", args)

    def test_transport_failures_return_none_without_raising(self):
        for stage in ("time", "time_exit", "read", "read_exit"):
            with self.subTest(stage=stage):
                device = FakeDevice()
                device.fail_stage = stage
                since = read_device_time(device)
                device.click()
                text = read_toast(device, since)
                self.assertIsNone(text)
                self.assertEqual(device.trace.count("tap"), 1)
                if stage.startswith("time"):
                    self.assertNotIn("read", device.trace)

    def test_invalid_device_time_does_not_fall_back_to_old_logs(self):
        for value in ("", f"{EPOCH}.%N", "not a timestamp"):
            with self.subTest(value=value):
                device = FakeDevice()
                device.date_output = value
                since = read_device_time(device)
                self.assertIsNone(since)
                self.assertEqual(read_toast(device, since), None)
                self.assertEqual(device.trace, ["time"])


class ActTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="toast-offline-")
        cls.env = patch.dict(os.environ)
        cls.env.start()
        for key in list(os.environ):
            if key.startswith("ANDROID_TEST_"):
                del os.environ[key]
        os.environ["ANDROID_TEST_STORAGE"] = cls.temp.name
        cls.act = importlib.import_module("act")
        cls.db = importlib.import_module("db")
        cls.runtime = importlib.import_module("runtime")

    @classmethod
    def tearDownClass(cls):
        cls.env.stop()
        cls.temp.cleanup()

    def setUp(self):
        self.work = Path(tempfile.mkdtemp(dir=self.temp.name))
        self.database = self.db.SessionDB(self.work / "test.db")
        self.sid = self.database.start_session("Toast offline", "offline", kind="diag")
        self.addCleanup(self.database._conn().close)
        self.runtime.EVENT_IDS.clear()
        self.runtime.STAGES.clear()
        self.runtime.execution("not_executed")
        self.device = FakeDevice()
        self.step = self.work / "evidence"
        self.paths = tuple(self.step / name for name in ("shot.png", "dump.xml", "meta.json"))
        self.capture_error = False
        self.crash = None
        self.dump_attempts = 1
        self.capture_count = 0
        self.xml_frames = []
        self.session_id = self.sid

    def screenshot(self, device, png, xml, meta, extra):
        device.trace.append("capture")
        if self.capture_error:
            raise RuntimeError("injected capture failure")
        png.parent.mkdir(parents=True, exist_ok=True)
        self.capture_count += 1
        png.write_bytes(f"capture{self.capture_count}".encode())
        frame = self.xml_frames.pop(0) if self.xml_frames else (
            '<hierarchy><node text="完成" resource-id="app:id/done" '
            'package="app" class="android.widget.Button" clickable="true" '
            'enabled="true" bounds="[0,0][100,100]"/></hierarchy>')
        xml.write_text(frame, encoding="utf-8")
        info = {"package": "app", "activity": "app.Main", "dump_attempts": self.dump_attempts, **extra}
        meta.write_text(json.dumps(info), encoding="utf-8")
        return info

    def check_crash(self, *args):
        self.device.trace.append("crash")
        return self.crash

    def invoke(self, argv, *, permission=None, watch=None, path_factory=None, expected_paths=1):
        stdout = io.StringIO()
        with ExitStack() as stack:
            self.connect_mock = stack.enter_context(patch.object(self.act, "connect", return_value=self.device))
            stack.enter_context(patch.object(self.act, "guard_terminated"))
            paths = stack.enter_context(patch.object(self.act, "evidence_paths",
                                                    side_effect=path_factory, return_value=self.paths))
            stack.enter_context(patch.object(self.act, "capture", side_effect=self.screenshot))
            stack.enter_context(patch.object(self.act, "check_crash", side_effect=self.check_crash))
            stack.enter_context(patch.object(self.act, "run_swipe", side_effect=lambda *a: self.device.act("multi_stage_swipe")))
            stack.enter_context(patch.object(self.act.time, "sleep", side_effect=lambda sec: self.device.trace.append(("sleep", sec))))
            stack.enter_context(patch.object(self.db, "get_db", return_value=self.database))
            stack.enter_context(patch.object(self.db, "current_session", return_value=self.session_id))
            stack.enter_context(patch("perm.handle", side_effect=permission, return_value={"detected": False}))
            if watch is not None:
                stack.enter_context(patch.object(self.act, "watch_and_click", side_effect=watch))
            stack.enter_context(patch.object(sys, "argv", ["act.py", *argv]))
            stack.enter_context(redirect_stdout(stdout))
            try:
                self.act.main()
                code = 0
            except SystemExit as error:
                code = error.code
        self.assertEqual(paths.call_count, expected_paths)
        # 解析完整标准输出，确保没有混入诊断文本或输出多份 JSON。
        return code, json.loads(stdout.getvalue())

    def assert_no_toast_evidence(self):
        self.assertEqual(list(self.work.rglob("toast.*")), [])
        for meta in self.work.rglob("meta.json"):
            self.assertNotIn("toast", json.loads(meta.read_text(encoding="utf-8")))
        for row in self.events():
            self.assertNotIn("toast", json.loads(row["data_json"]))

    def assert_standard_evidence(self, result):
        self.assertIsInstance(result["toast"], (str, type(None)))
        rows = self.events()
        self.assertEqual(len(rows), 1)
        self.assertEqual(result["event_ids"], [rows[0]["id"]])
        self.assertTrue(self.paths[0].exists())
        self.assertTrue(self.paths[1].exists())
        self.assertTrue(self.paths[2].exists())
        self.assert_no_toast_evidence()

    def test_action_order_default_wait_and_persistence(self):
        code, result = self.invoke(["tap", "--x", "10", "--y", "20"])
        self.assertEqual(code, 0)
        self.assertTrue(result["ok"])
        self.assertEqual(result["toast"], "保存成功")
        self.assertEqual(self.device.trace, ["time", "tap", ("sleep", .5), "capture", "read", "crash"])
        self.assert_standard_evidence(result)

    def test_no_toast(self):
        self.device.text = None
        code, result = self.invoke(["back"])
        self.assertEqual(code, 0)
        self.assertIsNone(result["toast"])
        self.assert_standard_evidence(result)

    def test_log_failure_returns_null_and_preserves_success(self):
        self.device.fail_stage = "read"
        code, result = self.invoke(["tap", "--x", "10", "--y", "20"])
        self.assertEqual(code, 0)
        self.assertTrue(result["ok"])
        self.assertEqual(result["execution_state"], "executed")
        self.assertIsNone(result["toast"])
        self.assertNotIn("Toast 采集告警", result["hint"])
        self.assertEqual(self.device.trace.count("tap"), 1)
        self.assert_standard_evidence(result)

    def test_device_time_failure_does_not_block_action(self):
        self.device.fail_stage = "time"
        code, result = self.invoke(["back"])
        self.assertEqual(code, 0)
        self.assertIsNone(result["toast"])
        self.assertNotIn("设备时间读取失败", result["hint"])
        self.assertEqual(self.device.trace.count("back"), 1)
        self.assertNotIn("read", self.device.trace)
        self.assert_standard_evidence(result)

    def test_uses_tablet_time_when_computer_clock_differs(self):
        self.device.text = None
        start_time_pc = 946684800123
        with patch.object(self.act.time, "time_ns", return_value=start_time_pc * 1_000_000):
            code, result = self.invoke(["back"])
        self.assertEqual(code, 0)
        self.assertIsNone(result["toast"])
        self.assert_standard_evidence(result)
        saved_start = self.act.datetime.fromisoformat(self.events()[0]["started_at"])
        self.assertEqual(round(saved_start.timestamp() * 1000), start_time_pc)
        self.assertEqual(saved_start.microsecond, 123000)

    def test_reads_toast_after_screenshot_and_xml_are_saved(self):
        capture = self.screenshot
        def capture_with_toast(*args, **kwargs):
            info = capture(*args, **kwargs)
            self.assertTrue(self.paths[0].exists())
            self.assertTrue(self.paths[1].exists())
            self.device.records.append(record("detect toast:[采集完成]", tick=10))
            return info
        self.screenshot = capture_with_toast
        code, result = self.invoke(["back"])
        self.assertEqual(code, 0)
        self.assertEqual(result["toast"], "采集完成")
        self.assert_standard_evidence(result)

    def test_action_failure_keeps_original_fail_without_replay(self):
        self.device.action_error = True
        code, result = self.invoke(["tap", "--x", "10", "--y", "20"])
        self.assertEqual(code, 1)
        self.assertFalse(result["ok"])
        self.assertIn("injected action failure", result["error"])
        self.assertEqual(result["execution_state"], "may_have_executed")
        self.assertNotIn("toast", result)
        self.assertEqual(self.device.trace.count("tap"), 1)
        self.assertNotIn("read", self.device.trace)
        self.assert_no_toast_evidence()

    def test_capture_failure_keeps_original_fail_and_executed_state(self):
        self.capture_error = True
        code, result = self.invoke(["back"])
        self.assertEqual(code, 1)
        self.assertFalse(result["ok"])
        self.assertIn("injected capture failure", result["error"])
        self.assertEqual(result["execution_state"], "executed")
        self.assertNotIn("toast", result)
        self.assertEqual(self.device.trace.count("back"), 1)
        self.assertNotIn("read", self.device.trace)
        self.assert_no_toast_evidence()

    def test_toast_failure_preserves_crash_termination(self):
        self.device.fail_stage = "read"
        self.crash = {"new": True, "scope": "target", "entry": {"type": "crash", "process": "app"}}
        code, result = self.invoke(["back"])
        self.assertEqual(code, 0)
        self.assertTrue(result["terminate"])
        self.assertIn("立即停止", result["hint"])
        self.assertIsNone(result["toast"])
        self.assertNotIn("Toast 采集告警", result["hint"])
        self.assert_standard_evidence(result)

    def test_capture_recovery_preserves_toast(self):
        self.dump_attempts = 2
        code, result = self.invoke(["back"])
        self.assertEqual(code, 0)
        self.assertEqual(result["toast"], "保存成功")
        self.assertNotIn("恢复重试", result["hint"])
        self.assert_standard_evidence(result)

    def test_repeat_preserves_number_and_gap(self):
        code, result = self.invoke(["tap", "--x", "10", "--y", "20", "--repeat", "2", "--gap", "120"])
        self.assertEqual(code, 0)
        self.assertEqual(self.device.trace.count("tap"), 2)
        self.assertEqual(self.device.trace.count("time"), 1)
        self.assertIn(("sleep", .12), self.device.trace)
        self.assertEqual(result["action"]["repeat"], 2)
        self.assert_standard_evidence(result)

    def test_other_actions_retain_their_parameters(self):
        actions = [
            ["longclick", "--x", "1", "--y", "2"],
            ["input", "--x", "1", "--y", "2", "--text", "你好"],
            ["swipe", "--from", "1,2", "--to", "3,4", "--dur", "300"],
            ["drag", "--from", "1,2", "--to", "3,4", "--dur", "300"],
            ["home"], ["recents"], ["key", "--code", "4"],
            ["multi_stage_swipe", "--start", "1,2", "--stages", '[{"type":"move","to":"3,4","dur":100}]'],
        ]
        for argv in actions:
            with self.subTest(action=argv[0]):
                self.device = FakeDevice()
                code, result = self.invoke(argv)
                self.assertEqual(code, 0)
                self.assertEqual(result["toast"], "保存成功")
                self.assertEqual(result["action"]["type"], argv[0])
                self.assertIn(("sleep", .5), self.device.trace)


    def permission_frame(self):
        """权限控制器的离线画面，交给真实 perm.handle 检测和选择按钮。"""
        return ('<hierarchy><node text="测试想要拍摄照片"/>'
                '<node text="允许" resource-id="com.android.permissioncontroller:id/permission_allow_button" '
                'clickable="true" bounds="[0,0][100,100]"/>'
                '<node text="拒绝" resource-id="com.android.permissioncontroller:id/permission_deny_button" '
                'clickable="true" bounds="[0,100][100,200]"/></hierarchy>')

    def permission_paths(self):
        directory = self.work / "permission-step"
        directory.mkdir(exist_ok=True)
        return tuple(directory / name for name in ("shot.png", "dump.xml", "meta.json"))

    def events(self):
        return self.database._conn().execute(
            "SELECT * FROM events WHERE session_id=? ORDER BY id", (self.sid,)).fetchall()

    def test_permission_without_dialog_reuses_capture(self):
        import perm
        code, result = self.invoke(["tap", "--x", "1", "--y", "2"], permission=perm.handle)
        self.assertEqual(code, 0)
        self.assertEqual(self.capture_count, 1)
        self.assertNotIn("permission", result)
        self.assert_standard_evidence(result)

    def test_permission_dialog_preserves_evidence_and_denial(self):
        import perm
        frame = self.permission_frame()
        self.xml_frames = [frame]
        copied = self.permission_paths()
        code, result = self.invoke(["tap", "--x", "1", "--y", "2"], permission=perm.handle,
                                   path_factory=[self.paths, copied], expected_paths=2)
        self.assertEqual(code, 0)
        self.assertEqual(self.capture_count, 2)
        self.assertEqual(self.device.trace.count("tap"), 2)
        self.assertEqual(result["permission"]["clicks"][0]["text"], "拒绝")
        self.assertIn("测试想要拍摄照片", self.database.perm_denied_keys(self.sid))
        self.assertEqual(copied[0].read_bytes(), b"capture1")
        self.assertEqual(copied[1].read_text(encoding="utf-8"), frame)
        self.assertEqual(self.paths[0].read_bytes(), b"capture2")
        self.assertNotIn("permissioncontroller", self.paths[1].read_text(encoding="utf-8"))
        rows = self.events()
        self.assertEqual([row["kind"] for row in rows], ["perm", "act"])
        data = json.loads(rows[-1]["data_json"])
        self.assertEqual(data["permission"], result["permission"])
        self.assertNotIn("toast", data)
        self.assertEqual(result["event_ids"], [row["id"] for row in rows])
        self.assertEqual(self.device.trace[-3:], ["capture", "read", "crash"])
        self.assertEqual(self.device.trace.count("read"), 1)
        self.assert_no_toast_evidence()

    def test_previous_denial_and_expired_intent_remain_visible(self):
        import perm
        self.database.mark_perm_denied(self.sid, "测试想要拍摄照片")
        self.xml_frames = [self.permission_frame()]
        intent = {"action": "deny", "expired": True, "ttl_s": 600}
        with patch.object(self.database, "get_perm_intent", return_value=intent):
            code, result = self.invoke(["tap", "--x", "1", "--y", "2"], permission=perm.handle,
                                       path_factory=[self.paths, self.permission_paths()], expected_paths=2)
        self.assertEqual(code, 0)
        self.assertEqual(result["permission"]["clicks"][0]["text"], "允许")
        self.assertTrue(result["permission"]["phase_advanced"])
        self.assertEqual(result["permission"]["perm_intent_ttl_s"], 600)
        self.assertIn("权限意图已过期", self.events()[-1]["detail"])
        self.assertIn("同一权限第二次出现", self.events()[-1]["detail"])

    def test_permission_copy_failure_does_not_recapture_or_replay(self):
        import perm
        self.xml_frames = [self.permission_frame()]
        with patch("shutil.copyfile", side_effect=OSError("复制失败")):
            code, result = self.invoke(["tap", "--x", "1", "--y", "2"], permission=perm.handle,
                                       path_factory=[self.paths, self.permission_paths()], expected_paths=2)
        self.assertEqual(code, 0)
        self.assertEqual(self.capture_count, 2)
        self.assertEqual(self.device.trace.count("tap"), 2)
        self.assertIn("权限弹窗画面转存失败", self.events()[0]["detail"])
        self.assert_standard_evidence(result)

    def test_permission_flow_failure_retains_last_capture(self):
        def broken_permission(device, action, **callbacks):
            callbacks["shot"]()
            raise RuntimeError("权限处理失败")
        code, result = self.invoke(["tap", "--x", "1", "--y", "2"], permission=broken_permission)
        self.assertEqual(code, 0)
        self.assertEqual(self.capture_count, 1)
        self.assertEqual(result["permission"]["error_kind"], "permission_flow_failed")
        self.assertIn("权限流程异常", self.events()[0]["detail"])
        self.assert_standard_evidence(result)

    def test_watch_runs_before_capture_and_preserves_its_toast(self):
        def watch(device, stages, timeout):
            self.assertEqual(stages, [["text=知道了"], ["text=允许", "rid=allow"]])
            self.assertEqual(timeout, 1500)
            self.assertEqual(self.capture_count, 0)
            device.text = "弹窗处理完成"
            device.act("watch-click")
            return {"clicked": [{"stage": 0, "spec": "text=知道了"}],
                    "missed_stage": 1, "missed_specs": stages[1]}
        code, result = self.invoke(["tap", "--x", "1", "--y", "2", "--watch",
                                    "text=知道了;;text=允许|rid=allow", "--watch-timeout", "1500"], watch=watch)
        self.assertEqual(code, 0)
        self.assertEqual(result["toast"], "弹窗处理完成")
        self.assertEqual(self.device.trace, ["time", "tap", ("sleep", .5), "watch-click", "capture", "read", "crash"])
        data = json.loads(self.events()[0]["data_json"])
        self.assertEqual(data["watch"], result["watch"])
        self.assertIn("watch阶段2未出现", self.events()[0]["detail"])
        self.assert_standard_evidence(result)

    def test_checkpoint_and_screen_fields_match_recording(self):
        for activity, expected in (("app.Main", True), ("app.Other", False)):
            with self.subTest(activity=activity):
                self.device = FakeDevice()
                code, result = self.invoke(["back", "--expect", f"activity={activity}", "--full"])
                self.assertEqual(code, 0)
                self.assertEqual(result["checkpoint"]["ok"], expected)
                self.assertEqual("checkpoint_hint" in result, not expected)
                data = json.loads(self.events()[-1]["data_json"])
                self.assertEqual(data["checkpoint"], result["checkpoint"])
                self.assertIn("sig", data)
                self.assertNotIn("sig", result)
                self.assertNotIn("timing", result)
                self.assertEqual(result["nodes_mode"], "full")

    def test_recording_failure_emits_once_without_replay(self):
        with patch.object(self.database, "log_event", side_effect=RuntimeError("记账失败")), redirect_stderr(io.StringIO()):
            code, result = self.invoke(["back"])
        self.assertEqual(code, 1)
        self.assertTrue(result["recording_failed"])
        self.assertEqual(result["execution_state"], "executed")
        self.assertEqual(self.device.trace.count("back"), 1)
        self.assertEqual(self.device.trace.count("read"), 1)
        self.assert_no_toast_evidence()

    def test_invalid_swipe_is_rejected_before_connection(self):
        code, result = self.invoke(["multi_stage_swipe", "--start", "1,2", "--stages", "[]"], expected_paths=0)
        self.assertEqual(code, 1)
        self.assertTrue(result["rejected"])
        self.assertEqual(result["execution_state"], "not_executed")
        self.connect_mock.assert_not_called()
        self.assertEqual(self.device.trace, [])

    def test_deny_without_session_stops_before_connection(self):
        self.session_id = None
        code, result = self.invoke(["tap", "--x", "1", "--y", "2", "--perm-action", "deny"], expected_paths=0)
        self.assertEqual(code, 1)
        self.assertIn("需要活动会话", result["error"])
        self.connect_mock.assert_not_called()
        self.assertEqual(self.device.trace, [])

    def test_inline_permission_intent_precedes_action(self):
        def click(*args):
            self.assertEqual(self.database.get_perm_intent(self.sid)["action"], "deny")
            self.device.act("tap")
        with patch.object(self.device, "click", side_effect=click):
            code, result = self.invoke(["tap", "--x", "1", "--y", "2", "--perm-action", "deny", "--perm", "camera"])
        self.assertEqual(code, 0)
        self.assertEqual(result["perm_intent_set"], {"action": "deny", "permission": "camera", "session": self.sid})
        self.assert_standard_evidence(result)

    def test_stdin_json_preserves_input_options_and_common_arguments(self):
        args = ["--serial", "offline", "input", "--x", "1", "--y", "2", "--text", '中文 "内容" 😀',
                "--no-click", "--append", "--settle", "750", "--via", "rid=field", "--why", "追加输入"]
        stdin = SimpleNamespace(buffer=io.BytesIO(json.dumps({"args": args}, ensure_ascii=False).encode("utf-8")))
        with patch.object(sys, "stdin", stdin), patch.object(self.device, "send_keys", wraps=self.device.send_keys) as send:
            code, result = self.invoke(["--stdin-json"])
        self.assertEqual(code, 0)
        send.assert_called_once_with('中文 "内容" 😀', clear=False)
        self.connect_mock.assert_called_once_with("offline")
        self.assertNotIn("tap", self.device.trace)
        self.assertIn(("sleep", .75), self.device.trace)
        self.assertEqual(result["action"]["via"], "rid=field")
        self.assertEqual(result["action"]["why"], "追加输入")
        self.assert_standard_evidence(result)


if __name__ == "__main__":
    unittest.main()
