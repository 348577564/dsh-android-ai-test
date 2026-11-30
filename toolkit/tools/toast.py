"""按平板时间读取本次动作之后的 Toast 日志，仅在内存中返回文案。"""
from __future__ import annotations

import re


TOAST_TAG = "uidumper"
TOAST_PREFIX = "detect toast:"
SHELL_TIMEOUT = 3

# 使用设备 epoch 时间，避免电脑与平板的时间、时区差异。
_HEADER = re.compile(
    r"^\[\s*(?P<time>\d+\.\d+)\s+\d+:\s*\d+\s+[VDIWEFA]/(?P<tag>[^\]\r\n]+?)\s*\]\r?\n",
    re.MULTILINE,
)


def _epoch_ms(value: str) -> int:
    """将秒和小数部分转为整数毫秒，避免浮点精度误差。"""
    if not re.fullmatch(r"\d+\.\d{1,9}", value):
        raise ValueError("设备时间格式不兼容")
    seconds, fraction = value.split(".")
    return int(seconds) * 1_000 + int((fraction + "000")[:3])


def _shell(device, args: list[str]) -> str:
    response = device.shell(args, timeout=SHELL_TIMEOUT)
    if response.exit_code != 0:
        raise RuntimeError(f"{args[0]} 退出码 {response.exit_code}: {response.output[:300]}")
    return response.output


def read_device_time(device) -> int | None:
    """动作前读取平板的整数毫秒时间；失败返回 None，不使用电脑时间代替。"""
    try:
        return _epoch_ms(_shell(device, ["date", "+%s.%N"]).strip())
    except Exception:
        return None


def parse_toast_log(raw: str, start_time_pad: int) -> str | None:
    """返回动作开始后最后一条有效 Toast，保留文案中的空白与换行。"""
    headers = list(_HEADER.finditer(raw))
    text = None
    latest_ms = start_time_pad
    for index, header in enumerate(headers):
        if header.group("tag").strip() != TOAST_TAG:
            continue
        timestamp_ms = _epoch_ms(header.group("time"))
        if timestamp_ms < start_time_pad:
            continue
        stop = headers[index + 1].start() if index + 1 < len(headers) else len(raw)
        body = raw[header.end():stop]
        footer = "\r\n\r\n" if body.endswith("\r\n\r\n") else "\n\n"
        complete = body.endswith(footer)
        message = body[:-len(footer)] if complete else body
        if not message.startswith(TOAST_PREFIX):
            continue
        payload = message[len(TOAST_PREFIX):]
        if not complete or not payload.startswith("[") or not payload.endswith("]"):
            continue
        if timestamp_ms >= latest_ms:
            # event.getText().toString() 添加一对外层方括号，只移除这一层。
            text = payload[1:-1]
            latest_ms = timestamp_ms
    return text


def read_toast(device, start_time_pad: int | None) -> str | None:
    """页面采集完成后读取日志快照；未抓到或失败返回 None，不保存文件。"""
    if start_time_pad is None:
        return None
    try:
        pattern = r"^detect toast:"
        raw = _shell(device, ["logcat", "-d", "-b", "main", "-v", "long",
                              "-v", "epoch", "-v", "usec", "-e", pattern,
                              f"{TOAST_TAG}:I", "*:S"])
        return parse_toast_log(raw, start_time_pad)
    except Exception:
        return None
