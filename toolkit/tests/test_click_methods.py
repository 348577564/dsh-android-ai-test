# -*- coding: utf-8 -*-
"""真机各种点击方式的对比：在 IDE 中单独运行一个 test_* 方法，再人工观察界面。

先手动打开目标页面，每次对比前恢复相同状态；不要同时运行其他设备执行者。
默认点击 (2071, 1099)，可修改下方配置。IDE 解释器需安装 adbutils、uiautomator2。

命令行也可单独运行：
    python toolkit/tests/test_click_methods.py TestClickMethods.test_jsonrpc_click_30ms

本文件不加入 run_all.py；运行整个类、文件或包含它的测试发现会连续执行全部点击。
测试通过只表示调用未报错，不能说明滚轮已经响应。调用耗时不等于按住时长。
不导入项目工具层，不创建测试会话、截图或写入正式测试记录。

该测试主要证明了：d.click 默认的接触时间为 100ms，而 zui 的日期/时间选择器控件不处理 100ms ~ 300ms 的点击事件，因此 d.click 在上面不生效。
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import time
import unittest
from importlib.metadata import version

# 修改这里即可对比其他坐标；序列号留空时沿用 adbutils 的 ANDROID_SERIAL / 单设备规则。
X = 2071
Y = 1099
SERIAL: str | None = None
# 外部 adb 对照专用：可填 adb.exe 的完整路径；留空时使用当前 IDE 的 PATH。
ADB_PATH: str | None = None
COMMAND_TIMEOUT_SECONDS = 30


class TestClickMethods(unittest.TestCase):
    """每个方法独立执行一次点击，点击效果由观察者判断。"""

    def setUp(self) -> None:
        # 延迟导入与连接，测试发现和 --help 不访问设备。
        import adbutils

        self.assertIs(type(X), int, "X 必须是整数像素坐标")
        self.assertIs(type(Y), int, "Y 必须是整数像素坐标")
        self.assertGreaterEqual(X, 0)
        self.assertGreaterEqual(Y, 0)
        self.adb_device = adbutils.adb.device(SERIAL)
        self.serial = self.adb_device.serial
        print(f"\n方法：{self._testMethodName}", flush=True)
        print(f"Python：{sys.executable}", flush=True)
        print(f"设备：{self.serial}；坐标：({X}, {Y})", flush=True)
        print("结果需人工观察；绿色通过不代表控件响应。", flush=True)

    def _connect_u2(self):
        """仅需要 uiautomator2 的方法建立其连接，外部 adb 对照不调用这里。"""
        import uiautomator2 as u2

        print(f"uiautomator2：{version('uiautomator2')}；路径：{u2.__file__}", flush=True)
        return u2.connect(self.adb_device)

    def _run_click(self, description, action):
        """显示原始返回值，不把命令回执当成页面断言。"""
        print(f"执行：{description}", flush=True)
        started = time.perf_counter()
        try:
            result = action()
            print(f"返回值：{result!r}", flush=True)
            self.assertIsNot(result, False, "点击接口明确返回 False")
            return result
        finally:
            elapsed_ms = (time.perf_counter() - started) * 1000
            print(f"调用耗时：{elapsed_ms:.2f} ms（非实际按住时长）", flush=True)

    def _jsonrpc_click(self, duration_ms: int | None = None) -> None:
        d = self._connect_u2()
        args = (X, Y) if duration_ms is None else (X, Y, duration_ms)
        duration = "服务端默认" if duration_ms is None else f"{duration_ms} ms"
        self._run_click(
            f"d.jsonrpc.click{args}；按住时长：{duration}",
            lambda: d.jsonrpc.click(*args),
        )

    def _touch_click(self, hold_ms: int) -> None:
        d = self._connect_u2()
        touch = d.touch

        def action():
            original_error = False
            try:
                down_result = touch.down(X, Y)
                if hold_ms:
                    time.sleep(hold_ms / 1000)
            except BaseException:
                original_error = True
                raise
            finally:
                # 即使 down 抛错也尝试松手；松手异常不覆盖先前的异常或中断。
                try:
                    up_result = touch.up(X, Y)
                except BaseException as error:
                    if not original_error:
                        raise
                    print(f"释放触点也失败：{error!r}", flush=True)
            return {"down": down_result, "up": up_result}

        self._run_click(
            f"d.touch.down/up；主机额外等待：{hold_ms} ms；两次 RPC 的延迟也计入按住时间",
            action,
        )

    def test_d_click(self) -> None:
        """保留库默认点击作为旧行为对照；业务 tap 已改为 30 ms RPC。"""
        d = self._connect_u2()
        # 当前版本 d.click 不透传 RPC 布尔值，返回 None 不代表界面发生变化。
        self._run_click(f"d.click({X}, {Y})；按住时长：服务端默认", lambda: d.click(X, Y))

    def test_jsonrpc_click_default(self) -> None:
        """直接调用 RPC，保留默认时长并查看其返回值。"""
        self._jsonrpc_click()

    def test_jsonrpc_click_0ms(self) -> None:
        """服务端按下后不主动等待，立即松手。"""
        self._jsonrpc_click(0)

    def test_jsonrpc_click_30ms(self) -> None:
        """服务端按住 30 毫秒。"""
        self._jsonrpc_click(30)

    def test_jsonrpc_click_50ms(self) -> None:
        """服务端按住 50 毫秒。"""
        self._jsonrpc_click(50)

    def test_jsonrpc_click_100ms(self) -> None:
        """服务端按住 100 毫秒，与默认点击进行对照。"""
        self._jsonrpc_click(100)

    def test_jsonrpc_click_150ms(self) -> None:
        """服务端按住 150 毫秒，观察较长按压的效果。"""
        self._jsonrpc_click(150)

    def test_touch_down_up(self) -> None:
        """两次 RPC 分别按下、松手，主机不主动等待。"""
        self._touch_click(0)

    def test_touch_down_up_30ms(self) -> None:
        """两次 RPC 之间在主机等待 30 毫秒。"""
        self._touch_click(30)

    def test_d_shell_input_tap(self) -> None:
        """使用 uiautomator2 的 shell 接口执行 Android input tap。"""
        d = self._connect_u2()
        command = ["input", "tap", str(X), str(Y)]
        result = self._run_click(
            f"d.shell({command!r})；按住时长：Android input 实现决定",
            lambda: d.shell(command, timeout=COMMAND_TIMEOUT_SECONDS),
        )
        self.assertEqual(result.exit_code, 0, result.output)

    def test_adb_input_tap(self) -> None:
        """直接启动外部 adb，作为 CMD 命令的对照，不建立 uiautomator2 连接。"""
        adb_path = shutil.which(ADB_PATH or "adb")
        self.assertIsNotNone(adb_path, "找不到 adb，请配置 ADB_PATH 或 IDE 的 PATH")
        command = [adb_path, "-s", self.serial, "shell", "input", "tap", str(X), str(Y)]
        result = self._run_click(
            f"{command!r}；按住时长：Android input 实现决定",
            lambda: subprocess.run(
                command,
                shell=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=COMMAND_TIMEOUT_SECONDS,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ),
        )
        self.assertEqual(result.returncode, 0, f"stdout={result.stdout!r}; stderr={result.stderr!r}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
