"""检查点校验：动作执行后，判断画面是否落在**预期**的落点。

用途：`act.py --expect ...` 让工具代替 AI 做"这一步对不对"的判断 ——
AI 不必再花 10~15s 读 dump 自己认页面（那是会话时长的大头）。

锚点优先级（2026-11-29 实测修订，旧版「activity 最稳 / 写全名」的论断是错的）：
    1. 跨页跳转 —— 用**短类名**，如 activity=TimetableActivity。
       不要写 activity 全名：ROM 会在包段里插段（实测 com.zui.calendar.timetable.*
       变成 com.zui.calendar.feature.timetable.*），全名一漂移检查点就整片落空。
       短类名按「完整类名段」匹配（endswith("." + v)），既能命中漂移后的全名，
       又不会把 EditTimetableActivity 误判成 TimetableActivity。
    2. 页面内 —— 用 rid / text / desc 语义锚点（控件 id、界面文字）。
       多个键用逗号组合（AND），全部满足才算命中；同一个键在逗号段里
       重复出现（rid=a,rid=b）会抛错 —— 那不是 AND，是静默放宽成 OR。
    3. 同一键的多个候选值用竖线 OR（如 activity=A|B）；竖线**不能跨键**，
       跨键（如 rid=a|text=b）会抛错 —— 它曾被静默曲解成 rid 的两个候选值，
       永远不可能命中，「看着验了其实没验」比不写更危险。

命中判定：全部给出的条件（键）都满足才算命中（AND）；同一键内任一候选命中即可。
"""

from __future__ import annotations

import re



# ★ UTF-8 兜底：Windows 控制台默认 GBK，print 一个 ⚠️/✅ 就崩。
#   必须在任何输出之前调用（含 argparse 的报错输出）。
try:
    from common import ensure_utf8_stdio
    ensure_utf8_stdio()
except Exception:  # noqa: BLE001  common 不可用时不要因此崩掉
    pass

# `--expect` 认识的键。**列表之外的键一律不认**，但要报出来而不是丢掉 ——
# 静默丢掉会让「我写了检查点」和「我没写检查点」在结果上完全一样。
EXPECT_KEYS = ("activity", "rid", "text", "desc")

# 竖线分段里若又出现 `键=`，说明是跨键混写（如 rid=a|text=b）。
# 旧版会把 `text=b` 当成 rid 的第二个候选值 —— 永远不可能命中。
_KEY_IN_VALUE_RE = re.compile(
    r"^\s*(?:" + "|".join(EXPECT_KEYS) + r")\s*=", re.IGNORECASE)


class ExpectSpecError(ValueError):
    """`--expect` 里出现了无法生效的内容（未知键 / 缺等号 / 空值）。

    抛出来而不是静默忽略：检查点写错时最坏的结果是「看着验了、其实没验」，
    而那一步的判定会被当成可信结论写进 finding。
    """


def parse_expect(spec: str | None) -> dict:
    """把 `--expect` 的字符串解析成条件字典。

    支持形如：
        activity=EditTimetableActivity
        rid=et_schedule_name
        text=完成
        activity=TimetableActivity,rid=btnCreateManually   （逗号分隔 = AND）
        activity=TimeSlotSettingsActivity|TimetableActivity （竖线 = 任一，OR）

    跨键混写如 `rid=a|text=b` 也会抛错：竖线只用于同一键的多个候选，
    多个键之间请用逗号（AND）。

    无法生效的分段会抛 `ExpectSpecError`，不再静默 `continue`。
    """
    if not spec or not spec.strip():
        return {}
    conds: dict[str, list[str]] = {}
    bad: list[str] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "=" not in part:
            bad.append(f"{part}（缺少 =，写成 键=值）")
            continue
        key, _, val = part.partition("=")
        key_raw = key.strip()
        key = key_raw.lower()
        if key not in EXPECT_KEYS:
            bad.append(f"{key_raw}（只认 {'/'.join(EXPECT_KEYS)}）")
            continue
        # ★ CR-F2：逗号表示 AND，同一个键写两次不可能是 AND（一个控件
        #   不会有两个 id），旧版 extend 后反而变成 OR，等于静默放宽判据。
        if key in conds:
            bad.append(f"{key_raw}（逗号分隔的多个段落里重复出现；"
                       "同一键只能写一次，多个候选值用竖线：rid=a|b）")
            continue
        vals = [v.strip() for v in val.split("|") if v.strip()]
        # ★ 跨键 OR 必须报出来：旧版把 `rid=a|text=b` 解析成
        #   rid=['a', 'text=b']，判定永远不可能命中，但表面上「写了检查点」——
        #   比不写更危险（用户 m08462：真 PASS 必须永远是真的 PASS）。
        # ★ CR-F3：只有真的用了竖线（多候选）时才做跨键检测；单值里含
        #   `rid=` / `activity=` 是合法字面文本（如 text=rid=123），别误报。
        if len(vals) > 1:
            cross = [v for v in vals if _KEY_IN_VALUE_RE.match(v)]
            if cross:
                bad.append(f"{key_raw}=... 中的 {'|'.join(cross)}（竖线 | 只能连接"
                           "同一个键的候选值，不能跨键；多键之间用逗号："
                           "activity=A,rid=b）")
                continue
        if not vals:
            bad.append(f"{key_raw}=（值为空）")
            continue
        conds[key] = list(vals)
    if bad:
        raise ExpectSpecError(
            "检查点写法无效：" + "；".join(bad)
            + f"。只支持 {'/'.join(EXPECT_KEYS)} 四种键，逗号分隔 = AND，"
              "竖线分隔 = 任一。示例：--expect activity=XxxActivity,rid=btn_ok")
    return conds


def evaluate(expect: dict, *, activity: str | None, sig: list[str] | None,
             ) -> dict:
    """按期望条件判定是否命中。

    返回 {"checked": bool, "ok": bool, "matched": [...], "missed": [...]}
    `checked=False` 表示没给期望（不校验）。

    ⚠️ `checked=False` **不等于通过** —— 它只表示「没写检查点」。
    调用方要区分「验了且过了」和「压根没验」，不能都当成 ok。
    """
    if not expect:
        return {"checked": False, "ok": True, "matched": [], "missed": []}

    act = (activity or "")
    sigset = set(sig or [])
    matched: list[str] = []
    missed: list[str] = []

    for key, vals in expect.items():
        if key == "activity":
            # ⚠️ 匹配必须**按段落边界**，不能用 `endswith` 裸匹配：
            #   "...EditTimetableActivity".endswith("TimetableActivity") == True
            # 会让 EditTimetableActivity 误判成命中 TimetableActivity —— 检查点
            # 在**错误的页面**上静默通过，比不校验更危险（真实缺陷）。
            # 规则：全名相等，或待比项正好是完整类名段（前一个字符是 `.`）。
            def _act_hit(v: str) -> bool:
                if not act:
                    return False
                v = v.strip().lstrip(".")      # 允许写成 .a.B（用例里就是这写法）
                if not v:
                    return False
                if act == v:
                    return True
                return act.endswith("." + v)
            hit = any(_act_hit(v) for v in vals)
            (matched if hit else missed).append(
                f"activity={'|'.join(vals)}" + (f"（实际 {act}）" if not hit else ""))
        else:
            hit = any(f"{key}={v}" in sigset for v in vals)
            (matched if hit else missed).append(
                f"{key}={'|'.join(vals)}")

    return {"checked": True, "ok": not missed, "matched": matched, "missed": missed}
