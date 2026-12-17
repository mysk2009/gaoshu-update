# -*- coding: utf-8 -*-
"""学生名单文件解析、列映射与逐行校验。"""
import csv
import io
import os
import re
import zipfile
from xml.sax.saxutils import escape

from app import db

STUDENT_NO_KEYS = (
    "学号", "学生学号", "考号", "编号", "学籍号", "student_no", "no",
)
REAL_NAME_KEYS = ("姓名", "名字", "name", "real_name")
CLASS_KEYS = ("班级", "class", "class_code")
STUDENT_NO_RE = re.compile(r"^[A-Za-z0-9-]{4,20}$")
AUTO_PREFIX_RE = re.compile(r"^[A-Za-z0-9-]{1,16}$")
_BLANK_ROW_LIMIT = 20
ROSTER_TEMPLATE_ROWS = (
    ("学号", "姓名"),
    ("202601001", "张小明"),
    ("202601002", "李小红"),
)


class RosterPermissionError(Exception):
    pass


def roster_template_csv():
    """返回带 UTF-8 BOM 的名单 CSV 模板。"""
    return "\ufeff" + "\n".join(",".join(row) for row in ROSTER_TEMPLATE_ROWS) + "\n"


def roster_template_xlsx():
    """只用标准库生成可被本项目读回的最小 XLSX 工作簿。"""
    content_types = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
  <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
</Types>
"""
    package_rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>
"""
    workbook = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <sheets>
    <sheet name="名单模板" sheetId="1" r:id="rId1"/>
  </sheets>
</workbook>
"""
    workbook_rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
</Relationships>
"""
    cells = []
    for row_no, values in enumerate(ROSTER_TEMPLATE_ROWS, start=1):
        row_cells = []
        for col_no, value in enumerate(values):
            ref = "%s%d" % (chr(ord("A") + col_no), row_no)
            row_cells.append(
                '<c r="%s" t="inlineStr"><is><t>%s</t></is></c>'
                % (ref, escape(value))
            )
        cells.append('<row r="%d">%s</row>' % (row_no, "".join(row_cells)))
    worksheet = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <dimension ref="A1:B3"/>
  <sheetData>%s</sheetData>
</worksheet>
""" % "".join(cells)

    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("_rels/.rels", package_rels)
        archive.writestr("xl/workbook.xml", workbook)
        archive.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        archive.writestr("xl/worksheets/sheet1.xml", worksheet)
    return output.getvalue()


def _text(value):
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _norm(value):
    return _text(value).casefold()


def _pick(row, aliases):
    normalized = {_norm(key): value for key, value in row.items()}
    for alias in aliases:
        value = normalized.get(_norm(alias))
        text = _text(value)
        if text:
            return text
    return ""


def _pick_column(row, column):
    if not column:
        return ""
    normalized = {_norm(key): value for key, value in row.items()}
    return _text(normalized.get(_norm(column)))


def _records_from_grid(grid):
    """把二维表转换成按唯一表头取值的行，同时保留原始行号。"""
    if not grid:
        return [], []
    raw_header = list(grid[0])
    headers = []
    first_index = {}
    for index, value in enumerate(raw_header):
        label = _text(value)
        key = _norm(label)
        if not label or key in first_index:
            continue
        headers.append(label)
        first_index[key] = index

    rows = []
    for line_no, values in enumerate(grid[1:], start=2):
        row = {
            header: _text(values[first_index[_norm(header)]])
            if first_index[_norm(header)] < len(values) else ""
            for header in headers
        }
        if any(value for value in row.values()):
            rows.append((line_no, row))
    return headers, rows


def _read_delimited(path):
    raw = open(path, "rb").read()
    text = ""
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if not text:
        text = raw.decode("utf-8", errors="replace")
    sample = text[:4096]
    delimiter = ","
    try:
        delimiter = csv.Sniffer().sniff(sample, delimiters=",;\t").delimiter
    except csv.Error:
        if text.count("\t") > text.count(","):
            delimiter = "\t"
    grid = list(csv.reader(io.StringIO(text), delimiter=delimiter))
    return _records_from_grid(grid)


def _read_xlsx(path):
    try:
        import openpyxl
        workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
        try:
            sheet = workbook.active
            first_row = next(sheet.iter_rows(min_row=1, max_row=1, values_only=True), ())
            meaningful = [index for index, value in enumerate(first_row) if _text(value)]
            if not meaningful:
                return [], []
            max_col = meaningful[-1] + 1

            grid = [list(first_row[:max_col])]
            blank_run = 0
            for values in sheet.iter_rows(min_row=2, max_col=max_col, values_only=True):
                values = list(values)
                if any(_text(value) for value in values):
                    grid.append(values)
                    blank_run = 0
                else:
                    blank_run += 1
                    # 有些学校模板把空白样式铺到整张工作表。读到连续空行即停止，
                    # 避免为了 96 个学生遍历 Excel 标称的一百多万行。
                    if blank_run >= _BLANK_ROW_LIMIT:
                        break
            return _records_from_grid(grid)
        finally:
            workbook.close()
    except Exception:
        pass

    try:
        from app.import_csv import read_xlsx
        zip_rows = read_xlsx(path)
    except Exception as exc:
        raise ValueError(
            "这个 Excel 读不出来，试试另存为 .xlsx 或导出 CSV"
        ) from exc

    headers = []
    header_keys = []
    seen = set()
    for _, row in zip_rows:
        for key in row:
            label = _text(key)
            normalized = _norm(label)
            if not label or normalized in seen:
                continue
            seen.add(normalized)
            headers.append(label)
            header_keys.append(key)

    rows = []
    for line_no, row in zip_rows:
        converted = {
            header: _text(row.get(key, ""))
            for header, key in zip(headers, header_keys)
        }
        if any(converted.values()):
            rows.append((line_no, converted))
    return headers, rows


def read_roster_table(path, filename):
    """返回 (headers, rows)；rows 为 (原始行号, {唯一表头: 文本值})。"""
    extension = os.path.splitext(filename or path)[1].lower()
    if extension in (".csv", ".txt", ".tsv"):
        return _read_delimited(path)
    if extension in (".xlsx", ".xlsm"):
        return _read_xlsx(path)
    raise ValueError("只支持 .csv、.xlsx、.xlsm 或 .txt 文件")


def read_roster_file(path, filename):
    """兼容旧调用：仅返回带行号的行。"""
    return read_roster_table(path, filename)[1]


def suggest_columns(headers):
    normalized = {_norm(header): header for header in headers or []}

    def first_match(keys):
        for key in keys:
            matched = normalized.get(_norm(key))
            if matched:
                return matched
        return None

    return {
        "student_no_col": first_match(STUDENT_NO_KEYS),
        "real_name_col": first_match(REAL_NAME_KEYS),
    }


def looks_like_sequence(headers, raw_rows, column):
    """识别 1,2,3… 这类明显是行号的列，用于前端提示，不据此静默改映射。"""
    if not column or _norm(column) not in {_norm(header) for header in headers or []}:
        return False
    values = [_pick_column(row, column) for _, row in raw_rows or []]
    numbers = []
    for value in values:
        if not value:
            continue
        if not value.isdigit():
            return False
        numbers.append(int(value))
    if len(numbers) < 2:
        return False
    return all(right - left == 1 for left, right in zip(numbers, numbers[1:]))


def validate_prefix(prefix):
    value = _text(prefix).upper()
    if not AUTO_PREFIX_RE.fullmatch(value):
        raise ValueError("自动学号前缀需为 1–16 位字母、数字或短横线")
    return value


def validate_student_no(student_no):
    value = _text(student_no)
    if not value:
        return "学号不能为空"
    if len(value) < 4:
        return "学号太短（收到 %s），可用自动生成" % value
    if not STUDENT_NO_RE.fullmatch(value):
        return "学号格式不对：收到 %s（需 4–20 位字母/数字/短横线）" % value
    return None


def validate_manual_entry(student_no, real_name):
    student_no = _text(student_no)
    real_name = _text(real_name)
    reason = validate_student_no(student_no)
    if reason:
        raise ValueError(reason)
    if not real_name:
        raise ValueError("姓名不能为空")
    if len(real_name) > 80:
        raise ValueError("姓名最多 80 个字符")
    return student_no, real_name


def _prepare_row(item, index):
    if isinstance(item, (tuple, list)) and len(item) >= 2 and isinstance(item[1], dict):
        line = item[0]
        row = item[1]
    elif isinstance(item, dict):
        line = item.get("line", index + 2)
        row = item
    else:
        line = index + 2
        row = {}
    try:
        line = int(line)
    except (TypeError, ValueError):
        line = index + 2
    return line, row


def validate_rows(raw_rows, base_class_code, owned_codes,
                   student_no_col=None, real_name_col=None,
                   auto_generate_no=True, auto_no_prefix=None):
    base_class_code = _text(base_class_code).upper()
    owned = set(owned_codes or [])
    if base_class_code not in owned:
        raise RosterPermissionError("这不是你名下的班级")

    prefix = validate_prefix(auto_no_prefix or base_class_code) if auto_generate_no else ""
    prepared = []
    effective_codes = set()
    for index, item in enumerate(raw_rows or []):
        line, row = _prepare_row(item, index)
        class_code = _pick(row, CLASS_KEYS).upper() or base_class_code
        if class_code not in owned:
            raise RosterPermissionError("文件里有不属于你的班级：%s" % class_code)
        student_no = (
            _pick_column(row, student_no_col) if student_no_col
            else _pick(row, STUDENT_NO_KEYS)
        )
        real_name = (
            _pick_column(row, real_name_col) if real_name_col
            else _pick(row, REAL_NAME_KEYS)
        )
        prepared.append({
            "line": line,
            "class_code": class_code,
            "student_no": student_no,
            "real_name": real_name,
            "row_index": index + 1,
        })
        effective_codes.add(class_code)

    existing = db.roster_snapshot(effective_codes)
    existing_keys = {
        (_text(row["class_code"]).upper(), _text(row["student_no"])): _text(row["real_name"])
        for row in existing
    }
    names = {}
    for item in prepared:
        if item["real_name"] and item["student_no"]:
            names.setdefault((item["class_code"], item["real_name"]), set()).add(item["student_no"])
    db_names = {}
    for (class_code, student_no), real_name in existing_keys.items():
        if real_name and student_no:
            db_names.setdefault((class_code, real_name), set()).add(student_no)

    seen_file_keys = set()
    out = []
    for item in prepared:
        class_code = item["class_code"]
        student_no = item["student_no"]
        real_name = item["real_name"]
        auto_no = False
        status = "ok"
        reason = ""

        if auto_generate_no and (not student_no or len(student_no) < 4):
            student_no = "%s-%03d" % (prefix, item["row_index"])
            auto_no = True
            status = "auto_no"
            reason = "自动生成学号"

        key = (class_code, student_no)
        if not student_no:
            status, reason = "invalid", "学号为空"
        elif not STUDENT_NO_RE.fullmatch(student_no):
            status, reason = "invalid", validate_student_no(student_no)
        elif not real_name:
            status, reason = "invalid", "姓名为空"
        elif key in seen_file_keys:
            status, reason = "dup_in_file", "文件内学号重复"
        elif key in existing_keys:
            status, reason = "dup_in_db", "与库内重复，导入时更新姓名"

        if student_no:
            seen_file_keys.add(key)

        candidate_nos = set(names.get((class_code, real_name), set()))
        candidate_nos.update(db_names.get((class_code, real_name), set()))
        candidate_nos.discard(student_no)
        if real_name and candidate_nos:
            warning = "同班存在重名（学号：%s）" % "、".join(sorted(candidate_nos))
            if status in ("ok", "auto_no"):
                status = "warn_same_name"
                reason = warning
            elif reason:
                reason = "%s；%s" % (reason, warning)

        out.append({
            **item,
            "student_no": student_no,
            "status": status,
            "reason": reason,
            "auto_no": auto_no,
        })
    return out


def summary(rows):
    counts = {
        "total": len(rows), "ok": 0, "dup_in_file": 0, "dup_in_db": 0,
        "invalid": 0, "auto_no": 0, "skipped": 0,
    }
    for row in rows:
        status = row["status"]
        if status in ("ok", "auto_no", "warn_same_name", "dup_in_db"):
            counts["ok"] += 1
        if status == "auto_no":
            counts["auto_no"] += 1
        elif status == "warn_same_name":
            counts["warn_same_name"] = counts.get("warn_same_name", 0) + 1
        elif status != "ok" and status in counts:
            counts[status] += 1
        elif status != "ok":
            counts["invalid"] += 1
    return counts


def public_rows(rows):
    return [{
        "line": row["line"],
        "student_no": row["student_no"],
        "real_name": row["real_name"],
        "status": row["status"],
        "reason": row["reason"],
        "auto_no": bool(row.get("auto_no")),
    } for row in rows]


def importable_rows(rows):
    return [
        row for row in rows
        if row["status"] in ("ok", "auto_no", "warn_same_name", "dup_in_db")
    ]
