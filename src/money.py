# -*- coding: utf-8 -*-
"""金额的十进制工具：审计里的「分」不能用浮点糊过去。

为什么单独一个模块
------------------
`0.1 + 0.2 != 0.3` 在报价单里就是 1 分钱的差额。判断层目前对 R8 保留 1 元容差
（避免把印刷四舍五入全报成错），但报告质量门会额外算一遍**精确到分**的对账差额，
让人知道「在容差内」和「精确对平」是两件事。

本模块也统一读取报价中的工程量与金额。
"""
import math
import re
from decimal import Decimal, ROUND_HALF_UP

CENT = Decimal("0.01")


class QuoteNumberError(ValueError):
    """量价单元格无法确定为一个有限数值。"""


_NUMBER = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]*)?|\.[0-9]+"
_VALUE = re.compile(rf"([+-]?)(?:{_NUMBER})(?:[eE][+-]?[0-9]+)?")
_SIGN_MAP = str.maketrans({sign: "-" for sign in "－−—–﹣―"})


_UNIT_RANGE = re.compile(rf"(?:{_NUMBER})\s*[-–—~～至]\s*(?:{_NUMBER})\s*元?")


def unit_price_range(value):
    return bool(_UNIT_RANGE.fullmatch(str(value or "").strip()))


def range_note(note, raw_price):
    detail = f"暂定单价区间（原表）{raw_price}"
    return note if detail in note else "；".join(filter(None, (note, detail)))


def quote_number(value, field, location):
    """读取完整单元格。空白交给调用方按原单格式处理。"""
    text = "" if value is None else str(value).strip()
    if not text:
        return None
    text = text.translate(_SIGN_MAP).replace("，", ",")
    accounting = (text.startswith("(") and text.endswith(")")) or (
        text.startswith("（") and text.endswith("）"))
    if accounting:
        text = text[1:-1].strip()
    if field != "数量":
        text = re.sub(r"^([+-]?)\s*[￥¥]\s*", r"\1", text).removesuffix("元").strip()
    match = _VALUE.fullmatch(text)
    if match and not (accounting and match[1]):
        number = float(text.replace(",", ""))
        if math.isfinite(number):
            return -number if accounting else number
    raise QuoteNumberError(f"{location}的「{field}」无法确认为单一有限数值，请核对原表后重新上传。")


def d(x):
    if x is None or x == "":
        return Decimal("0")
    if isinstance(x, Decimal):
        return x
    return Decimal(str(x))


def q2(x):
    return d(x).quantize(CENT, rounding=ROUND_HALF_UP)


def sum2(values):
    total = Decimal("0")
    for v in values:
        total += d(v)
    return total.quantize(CENT, rounding=ROUND_HALF_UP)


def diff2(a, b):
    return (d(a) - d(b)).quantize(CENT, rounding=ROUND_HALF_UP)


def eq2(a, b):
    return diff2(a, b) == Decimal("0.00")


def reconciled_total(record):
    return sum2(record.get(key) or 0 for key in ("detail_sum", "fee_sum", "discount_sum"))
