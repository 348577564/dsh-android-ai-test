# -*- coding: utf-8 -*-
"""tools/toast.py 的纯函数测试：静态日志解析与时间转换。

在仓库根目录运行：python toolkit/tests/test_toast.py

只给定日志文本和开始时间，再断言解析结果。
不覆盖设备采集、shell 命令或 act.py 的动作与落库流程。
"""
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "tools"))

from toast import _epoch_ms, parse_toast_log  # noqa: E402

CASES = []


def case(name):
    def decorate(fn):
        CASES.append((name, fn))
        return fn
    return decorate


START_MS = 1796010000002


def record(message, timestamp="1796010000.003000", tag="uidumper"):
    """拼接一条 logcat long/epoch 格式的静态样本，不模拟设备行为。"""
    return f"[ {timestamp}   123:  456 I/{tag:<8} ]\n{message}\n\n"


@case("文案：中文、空白、多行、空字符串和 emoji 原样保留")
def _():
    # 方括号属于文案时也必须保留，只剥掉日志添加的最外层括号。
    for text in ("保存成功", " [名称], 第二项 ", "第一行\n\n第二行", "", "完成 😀"):
        raw = record(f"detect toast:[{text}]")
        assert parse_toast_log(raw, START_MS) == text, repr(text)


@case("过滤：空日志、历史 Toast、无关标签和无关消息返回 None")
def _():
    raw = (
        record("detect toast:[历史]", timestamp="1796010000.001000")
        + record("other")
        + record("detect toast:[其它来源]", tag="other")
    )
    assert parse_toast_log(raw, START_MS) is None
    assert parse_toast_log("", START_MS) is None


@case("时间边界：排除开始前的日志，包含开始时刻")
def _():
    old = record("detect toast:[旧]", timestamp="1796010000.001999")
    assert parse_toast_log(old, START_MS) is None
    raw = old + record("detect toast:[边界]", timestamp="1796010000.002000")
    assert parse_toast_log(raw, START_MS) == "边界"


@case("多条 Toast：按时间取最新，同时间戳取最后一条")
def _():
    raw = (
        record("detect toast:[新]", timestamp="1796010000.005000")
        + record("detect toast:[较早]", timestamp="1796010000.003000")
    )
    # 日志顺序不一定等于时间顺序，不能简单返回最后一条。
    assert parse_toast_log(raw, START_MS) == "新"
    raw += record("detect toast:[同刻最后]", timestamp="1796010000.005000")
    assert parse_toast_log(raw, START_MS) == "同刻最后"


@case("换行：CRLF 日志保留多行文案")
def _():
    raw = record("detect toast:[第一行\n第二行]").replace("\n", "\r\n")
    assert parse_toast_log(raw, START_MS) == "第一行\r\n第二行"


@case("坏日志：截断或不支持的格式返回 None")
def _():
    for raw in (
        record("detect toast:[截断"),
        record("detect toast:[不完整]").rstrip("\n"),
        "unsupported detect toast:[格式]",
    ):
        assert parse_toast_log(raw, START_MS) is None, repr(raw)


@case("坏日志：后续坏日志不覆盖已有有效 Toast")
def _():
    raw = record("detect toast:[有效]") + record("detect toast:bad", timestamp="1796010000.004000")
    assert parse_toast_log(raw, START_MS) == "有效"


@case("无关消息：服务启动日志不影响 Toast 解析")
def _():
    raw = record("[UiAutomator2Server] Starting Server")
    assert parse_toast_log(raw, START_MS) is None
    raw += record("detect toast:[启动后]", timestamp="1796010000.004000")
    assert parse_toast_log(raw, START_MS) == "启动后"


@case("时间转换：小数不足三位补齐，超过三位截为毫秒")
def _():
    # 直接验证字符串到整数毫秒的转换，无需模拟 date 命令或设备。
    for value, expected in (
        ("1796010000.1", 1796010000100),
        ("1796010000.01", 1796010000010),
        ("1796010000.002", 1796010000002),
        ("1796010000.001999", 1796010000001),
        ("1796010000.002999999", 1796010000002),
    ):
        assert _epoch_ms(value) == expected, value


@case("时间转换：空值、不支持的格式和精度被拒绝")
def _():
    for value in ("", "1796010000", "1796010000.%N", "not a timestamp", "1796010000.1234567890"):
        try:
            _epoch_ms(value)
        except ValueError:
            pass
        else:
            raise AssertionError(f"无效时间应抛出 ValueError：{value!r}")


def main() -> int:
    failed = 0
    for name, fn in CASES:
        try:
            fn()
            print(f"  [PASS] {name}")
        except Exception as error:
            failed += 1
            print(f"  [FAIL] {name} -> {type(error).__name__}: {error}")
    print(f"\n  {len(CASES) - failed}/{len(CASES)} 通过")
    return 1 if failed else 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
