"""Read the original WeChat BIFF workbook without persisting uploaded bytes."""

import math
import re
from datetime import date, datetime
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import xlrd
from django.core.exceptions import ValidationError

HEADERS = dict(
    title="内容标题",
    date="发表日期",
    published_at="发表时间",
    read_count="阅读人数",
    share_count="分享人数",
    follow_count="阅读后关注人数",
    deliver_count="送达人数",
    deliver_completion="送达完成率",
    read_completion="阅读完成率",
    url="内容url",
)
METRICS = tuple(list(HEADERS)[3:9])


def parse_url(url):
    link = urlsplit(url)
    if link.scheme not in ("http", "https") or link.netloc.lower() != "mp.weixin.qq.com":
        raise ValueError("链接须为微信公众平台文章地址")
    query = parse_qs(link.query)
    fields = {}
    for key, pattern in (
        ("__biz", r"[\w+/=-]{1,100}"),
        ("mid", r"[0-9]{1,32}"),
        ("idx", r"[1-9]\d{0,3}"),
        ("sn", r"[0-9a-fA-F]{32}"),
    ):
        values = query.get(key, [])
        if len(values) != 1 or not re.fullmatch(pattern, values[0]):
            raise ValueError(f"文章链接的 {key} 无效")
        fields[key.strip("_")] = values[0]
    fields["idx"] = int(fields["idx"])
    return fields


def parse_date(cell, datemode, with_time):
    if cell.ctype == xlrd.XL_CELL_DATE:
        return xlrd.xldate_as_datetime(cell.value, datemode)
    value = str(cell.value).strip().removesuffix(".0")
    patterns = ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S") if with_time else ("%Y%m%d", "%Y-%m-%d")
    for fmt in patterns:
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            pass
    raise ValueError("发表时间格式错误" if with_time else "发表日期格式错误")


def metric(key, cell):
    raw = str(cell.value).strip()
    rate = key.endswith("completion")
    try:
        if cell.ctype not in (xlrd.XL_CELL_NUMBER, xlrd.XL_CELL_TEXT):
            raise ValueError
        if rate and raw.endswith("%"):
            n = float(raw[:-1]) / 100
        else:
            if re.fullmatch(r"\d{1,3}(,\d{3})+", raw):
                raw = raw.replace(",", "")
            n = float(raw)
        if not math.isfinite(n) or n < 0:
            raise ValueError
        if rate and n <= 1:
            return n
        if not rate and n.is_integer() and n <= 2147483647:
            return int(n)
    except ValueError:
        pass
    raise ValueError(HEADERS[key] + "缺失或超出范围")


def parse_xls(raw, day, collected_time=None, *, late_rows=None):
    if not raw.startswith(bytes.fromhex("D0CF11E0A1B11AE1")):
        raise ValidationError("请选择微信后台导出的 Excel 97–2003 原始 .xls 文件。")
    try:
        book = xlrd.open_workbook(file_contents=raw, on_demand=True)
        sheet = book.sheet_by_index(0)
    except Exception as exc:
        raise ValidationError("表格损坏或无法读取。请重新导出原始表格。") from exc
    try:
        if not 4 <= sheet.nrows <= 2003:
            raise ValidationError("表格应包含 1 至 2000 行数据。")
        header = ["".join(str(v).lower().split()) for v in sheet.row_values(2)]
        invalid = [name for name in HEADERS.values() if header.count(name) != 1]
        if invalid:
            raise ValidationError("以下列缺失或重复，请核对表头：" + "、".join(invalid))
        cols = {k: header.index(v) for k, v in HEADERS.items()}
        rows, errors, seen = [], [], {}
        late = [] if late_rows is None else late_rows
        for i in range(3, sheet.nrows):
            cells = {k: sheet.cell(i, c) for k, c in cols.items()}
            if not any(str(cell.value).strip() for cell in cells.values()):
                continue
            try:
                title = str(cells["title"].value).strip()
                url = str(cells["url"].value).strip()
                if not title or len(title) > 250 or len(url) > 4096:
                    raise ValueError("标题为空、过长或链接过长")
                stamp = parse_date(cells["published_at"], book.datemode, True)
                if stamp.date() != parse_date(cells["date"], book.datemode, False).date():
                    raise ValueError("发表日期与时间不一致")
                if stamp.date() > day or (
                    stamp.date() == day and collected_time and stamp.time() > collected_time
                ):
                    late.append((i + 1, stamp))
                    continue
                parts = parse_url(url)
                metrics = {k: metric(k, cells[k]) for k in METRICS}
                row = dict(title=title, url=url, published_at=stamp.isoformat(), **parts, **metrics)
                if parts["sn"] in seen:
                    if seen[parts["sn"]] != row:
                        raise ValidationError(f"第 {i + 1} 行与同一篇文章的其他行冲突，请先核对原表。")
                    raise ValueError("同表重复，已保留第一行")
                seen[parts["sn"]] = row
                rows.append(row)
            except (ValueError, OverflowError, xlrd.XLDateError) as exc:
                errors.append(f"第 {i + 1} 行 · {exc}")
        if late:
            lines = "、".join(str(i) for i, _ in late[:10])
            latest = max(t for _, t in late)
            chosen = day.isoformat() + (collected_time.strftime(" %H:%M") if collected_time else "")
            errors.extend(
                f"第 {i} 行 · 发表 {stamp:%Y-%m-%d %H:%M}，晚于统计日期 {chosen}" for i, stamp in late
            )
            if not rows:
                raise ValidationError(
                    f"没有有效数据。有 {len(late)} 行晚于填写的统计日期 {chosen}（行号 {lines}）。"
                    f"最晚发表时间为 {latest:%Y-%m-%d %H:%M}。请选择与这份报表对应的统计日期。"
                )
        if not rows:
            raise ValidationError(["没有有效数据。", *errors[:10]])
        if len({r["biz"] for r in rows}) != 1:
            raise ValidationError("文件包含不同公众号，请核对。")
        return rows, errors
    finally:
        book.release_resources()


def file_day(name, today):
    """Use Beijing end day for WeChat ranges. Ambiguity requires explicit input."""
    value = name.rsplit(".", 1)[0]
    total = re.fullmatch(r"total_(\d{10}|\d{13})_(\d{10}|\d{13})(?:\s*\(\d+\))?", value, re.I)
    try:
        short = re.fullmatch(
            r"(?:推文统计|统计|数据)?[_ ]?(?:(\d{2})(\d{2})|(\d{1,2})[月._-](\d{1,2})日?)(?:\s*\(\d+\))?",
            value,
        )
        if short:
            day = date(today.year, int(short[1] or short[3]), int(short[2] or short[4]))
            if day > today:
                return None, "按今年计算晚于今天，跨年补传请指定完整日期"
            return day, "文件名月日（按今年推定，请核对年份）"
        if total:
            stamps = [int(x) / (1000 if len(x) == 13 else 1) for x in total.groups()]
            if stamps[0] > stamps[1]:
                return None, "起始时间晚于结束时间"
            days = [datetime.fromtimestamp(n, ZoneInfo("Asia/Shanghai")).date() for n in stamps]
            label = "微信导出区间结束日"
        else:
            found = list(
                re.finditer(
                    r"(?<!\d)(\d{4})(?:[-_.年/](\d{1,2})[-_.月/](\d{1,2})日?|(\d{2})(\d{2}))(?!\d)",
                    value,
                )
            )
            if not found:
                return None, "文件名没有可识别日期"
            if len(found) > 2:
                return None, "文件名中有多个日期"
            if len(found) == 2 and not re.fullmatch(
                r"\s*(?:至|到|~|～|_|-|—|to)\s*", value[found[0].end() : found[1].start()], re.I
            ):
                return None, "两个日期的含义不明确"
            days = [date(int(x[1]), int(x[2] or x[4]), int(x[3] or x[5])) for x in found]
            label = "日期范围结束日" if len(days) > 1 else "文件名日期"
        if days[0] > days[-1]:
            return None, "文件名日期范围倒置"
        if days[0].year < 2012 or days[-1] > today:
            return None, "日期过早或晚于今天"
        return days[-1], label
    except (ValueError, OverflowError, OSError):
        return None, "文件名日期无效"
