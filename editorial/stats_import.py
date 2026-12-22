"""微信公众平台数据统计表解析。

表格为 .xls（Excel 97-2003），第 1 行空、第 2 行「数据来源概况」、
第 3 行真表头、第 4 行起为数据。A 列留空，B:K 为字段。
"""
from datetime import datetime
from urllib.parse import parse_qs, urlsplit

from django.core.exceptions import ValidationError

import xlrd

HEADER_ROW = 2
DATA_START = 3
COLUMNS = {
    "title": 1,          # B 内容标题
    "published_day": 2,  # C 发表日期 YYYYMMDD
    "published_at": 3,   # D 发表时间 YYYY-MM-DD HH:mm
    "read_count": 4,     # E 阅读人数
    "share_count": 5,    # F 分享人数
    "follow_count": 6,   # G 阅读后关注人数
    "deliver_count": 7,  # H 送达人数
    "deliver_completion": 8,  # I 送达完成率
    "read_completion": 9,     # J 阅读完成率
    "url": 10,           # K 内容url
}


def parse_url(url):
    """从微信文章链接解析 mid / idx / sn。"""
    query = parse_qs(urlsplit(url).query)
    return {
        "mid": (query.get("mid") or [""])[0],
        "idx": (query.get("idx") or ["1"])[0],
        "sn": (query.get("sn") or [""])[0],
    }


def _int(value):
    if value in (None, ""):
        return 0
    return int(value)


def _float(value):
    if value in (None, ""):
        return 0.0
    return float(value)


def parse_xls(file_obj):
    """解析上传的 .xls 文件，返回文章数据字典列表。

    每条记录包含标题、发表日期(date)、发表时间(datetime)、各指标、url
    以及解析出的 mid/idx/sn。无法解析 sn 的行会被跳过（微信文章必备）。
    """
    try:
        book = xlrd.open_workbook(file_contents=file_obj.read())
    except Exception as exc:
        raise ValidationError(f"无法读取 Excel 文件：{exc}") from exc
    sheet = book.sheet_by_index(0)
    if sheet.nrows <= DATA_START:
        raise ValidationError("表格没有数据行。")

    header = [str(sheet.cell_value(HEADER_ROW, c)).strip() for c in range(sheet.ncols)]
    if "内容标题" not in header or "内容url" not in header:
        raise ValidationError("表格缺少「内容标题」或「内容url」列，请确认是微信公众平台导出的统计表。")

    rows = []
    for r in range(DATA_START, sheet.nrows):
        title = str(sheet.cell_value(r, COLUMNS["title"])).strip()
        url = str(sheet.cell_value(r, COLUMNS["url"])).strip()
        if not title or not url:
            continue
        parts = parse_url(url)
        if not parts["sn"]:
            continue
        try:
            published_day = datetime.strptime(
                str(sheet.cell_value(r, COLUMNS["published_day"])).strip(), "%Y%m%d").date()
            published_at = datetime.strptime(
                str(sheet.cell_value(r, COLUMNS["published_at"])).strip(), "%Y-%m-%d %H:%M")
        except (ValueError, TypeError):
            continue
        try:
            idx = max(1, _int(parts["idx"]))
        except ValueError:
            idx = 1
        rows.append({
            "title": title[:250],
            "published_day": published_day,
            "published_at": published_at,
            "url": url,
            "mid": parts["mid"],
            "idx": idx,
            "sn": parts["sn"],
            "read_count": _int(sheet.cell_value(r, COLUMNS["read_count"])),
            "share_count": _int(sheet.cell_value(r, COLUMNS["share_count"])),
            "follow_count": _int(sheet.cell_value(r, COLUMNS["follow_count"])),
            "deliver_count": _int(sheet.cell_value(r, COLUMNS["deliver_count"])),
            "read_completion": _float(sheet.cell_value(r, COLUMNS["read_completion"])),
        })
    if not rows:
        raise ValidationError("未解析到有效的微信文章数据，请检查表格内容。")
    return rows
