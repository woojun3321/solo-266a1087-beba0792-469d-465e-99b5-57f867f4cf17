"""Strict CSV parsing and per-downstream conversion.

Parsing rules (whole batch is rejected together):
  * file must be valid UTF-8 (a UTF-8 BOM is tolerated)
  * header must exist and contain no blank / duplicate names
  * every data row must have exactly as many fields as the header
  * required columns must all be present (extra source columns are fine)
  * integer columns must contain canonical base-10 integers
"""

import codecs
import csv
import hashlib
import io
import re
from collections import Counter

from .errors import BadRequest

MAX_FILE_BYTES = 1024 * 1024
MAX_ROWS = 200_000

_INT_RE = re.compile(r"^[+-]?[0-9]+$")
_INT_MIN = -(2**63)
_INT_MAX = 2**63 - 1
_PREVIEW_ROWS = 50
_PREVIEW_ISSUES = 200


class CsvProblem(Exception):
    """A batch-level problem that rejects the whole upload."""

    def __init__(self, kind, message, rows=None):
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.rows = rows or []

    def to_dict(self):
        payload = {"kind": self.kind, "message": self.message}
        if self.rows:
            payload["rows"] = self.rows
        return payload


def _detect_delimiter(text):
    """Standard comma CSV; ';' only if a quoted first record makes it plain."""
    first_line = text.split("\n", 1)[0]
    if ";" in first_line and '"' not in first_line:
        # Only switch when the header becomes multi-column under ';' and the
        # row is a single column under ','.  This keeps ordinary data rows
        # from ever flipping the decision.
        try:
            semi_fields = next(csv.reader([first_line], delimiter=";", strict=True))
            comma_fields = next(csv.reader([first_line], delimiter=",", strict=True))
        except (csv.Error, StopIteration):
            return ","
        if len(semi_fields) > 1 and len(comma_fields) <= 1:
            return ";"
    return ","


class ParsedCsv:
    def __init__(self, header, rows, raw_bytes, delimiter):
        self.header = header
        self.rows = rows
        self.raw_bytes = raw_bytes
        self.delimiter = delimiter
        self.sha256 = hashlib.sha256(raw_bytes).hexdigest()

    @property
    def row_count(self):
        return len(self.rows)


def parse_csv_bytes(raw):
    if not isinstance(raw, (bytes, bytearray)):
        raise BadRequest("上传内容无效")
    raw = bytes(raw)
    if len(raw) == 0:
        raise CsvProblem("empty_file", "上传的 CSV 为空文件")
    if len(raw) > MAX_FILE_BYTES:
        raise CsvProblem("too_large", f"文件超过 1 MB 上限（{len(raw)} 字节）")

    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise CsvProblem(
            "encoding", f"文件不是合法的 UTF-8 编码（字节偏移 {exc.start}）"
        ) from None

    if "\x00" in text:
        raise CsvProblem("encoding", "文件包含 NUL 字节，不是文本 CSV")

    if not text.strip():
        raise CsvProblem("empty_file", "上传的 CSV 只有空白字符")

    delimiter = _detect_delimiter(text)
    try:
        reader = csv.reader(io.StringIO(text), delimiter=delimiter, strict=True)
    except csv.Error:
        raise CsvProblem("parse", "CSV 解析失败") from None
    header = None
    rows = []
    header_line = 0
    try:
        for fields in reader:
            line_no = reader.line_num
            if not fields:
                if header is None:
                    raise CsvProblem("bad_header", "第 1 行表头为空")
                raise CsvProblem(
                    "blank_row",
                    f"第 {line_no} 行为空行；请删除空行后重新上传",
                    [{"line": line_no, "reason": "空行"}],
                )
            if header is None:
                header = fields
                header_line = line_no
                continue
            rows.append((line_no, fields))
            if len(rows) > MAX_ROWS:
                raise CsvProblem("too_many_rows", f"数据行超过 {MAX_ROWS} 行上限")
    except csv.Error as exc:
        raise CsvProblem("parse", f"CSV 解析失败：{exc}") from None

    if header is None:
        raise CsvProblem("empty_file", "CSV 没有表头行")

    # ----- header checks -------------------------------------------------
    trimmed = [h.strip() for h in header]
    if any(h == "" for h in trimmed):
        bad = [i + 1 for i, h in enumerate(header) if h.strip() == ""]
        raise CsvProblem("bad_header", f"表头存在空列名（第 {bad} 列）")
    counts = Counter(trimmed)
    dupes = sorted(name for name, count in counts.items() if count > 1)
    if dupes:
        raise CsvProblem("duplicate_header", f"表头存在重复列名: {', '.join(dupes)}")
    header = trimmed
    if any(ord(ch) < 32 and ch not in "\t" for ch in "".join(header)):
        raise CsvProblem("bad_header", "表头列名包含控制字符")

    # ----- row width checks ---------------------------------------------
    width = len(header)
    bad_rows = []
    total_bad = 0
    for line_no, fields in rows:
        if len(fields) != width:
            total_bad += 1
            if len(bad_rows) < 200:
                bad_rows.append(
                    {
                        "line": line_no,
                        "reason": "列数不一致",
                        "expected": width,
                        "actual": len(fields),
                    }
                )
    if bad_rows:
        raise CsvProblem(
            "row_width",
            f"{total_bad} 行字段数与表头（{width} 列）不一致，整批拒绝",
            bad_rows,
        )

    parsed = ParsedCsv(header, rows, raw, delimiter)
    parsed.header_line = header_line
    return parsed


# ----------------------------------------------------------------------
# correction sheets
# ----------------------------------------------------------------------
CORRECTION_ID_COLUMN = "ticket_id"
CORRECTION_AMOUNT_COLUMN = "amount"
_CORRECTION_COLUMNS = (CORRECTION_ID_COLUMN, CORRECTION_AMOUNT_COLUMN)


class CorrectionProblem(Exception):
    """A correction sheet rejected as a whole.

    ``issues`` names every implicated ticket (file line, ticket id and a
    stable reason code) so the operator can fix exactly those rows.
    """

    def __init__(self, kind, message, issues=None):
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.issues = list(issues or [])

    @property
    def ticket_ids(self):
        return sorted(
            {issue["ticket_id"] for issue in self.issues if issue.get("ticket_id")}
        )

    def to_dict(self):
        return {
            "kind": self.kind,
            "message": self.message,
            "ticket_ids": self.ticket_ids,
            "issues": self.issues,
        }


def _sheet_issue(line, ticket_id, reason, message):
    return {
        "line": line,
        "ticket_id": ticket_id,
        "reason": reason,
        "message": message,
    }


def parse_corrections(raw):
    """Parse a correction CSV containing exactly ``ticket_id`` and ``amount``.

    Amounts are integer cents, canonicalised the same way downstream integer
    columns are.  Any blank / duplicated ticket id or non-integer amount
    rejects the whole sheet; the returned list is otherwise ordered as in the
    file.
    """
    parsed = parse_csv_bytes(raw)

    missing = [name for name in _CORRECTION_COLUMNS if name not in parsed.header]
    extra = [name for name in parsed.header if name not in _CORRECTION_COLUMNS]
    if missing or extra:
        raise CorrectionProblem(
            "bad_header",
            "更正 CSV 必须且只能包含 ticket_id、amount 两列",
            [
                _sheet_issue(parsed.header_line, None, "bad_header",
                       "更正 CSV 表头必须是 ticket_id,amount")
            ],
        )

    id_pos = parsed.header.index(CORRECTION_ID_COLUMN)
    amount_pos = parsed.header.index(CORRECTION_AMOUNT_COLUMN)

    if not parsed.rows:
        raise CorrectionProblem("empty_correction", "更正 CSV 没有数据行", [])

    records = []
    for line_no, fields in parsed.rows:
        ticket_id = fields[id_pos].strip()
        raw_amount = fields[amount_pos]
        records.append((line_no, ticket_id, raw_amount, _normalise_int(raw_amount)))

    counts = Counter(ticket for _line, ticket, _raw, _amount in records if ticket)
    issues = []
    items = []
    for line_no, ticket_id, raw_amount, amount in records:
        if not ticket_id:
            issues.append(_sheet_issue(line_no, None, "missing_ticket_id", "票号为空"))
        if amount is None:
            issues.append(
                _sheet_issue(
                    line_no,
                    ticket_id or None,
                    "invalid_amount",
                    f"金额必须是整数分，收到 {raw_amount[:100]!r}",
                )
            )
        if ticket_id and counts[ticket_id] > 1:
            issues.append(
                _sheet_issue(
                    line_no,
                    ticket_id,
                    "duplicate_ticket_id",
                    f"票号 {ticket_id} 在更正表中出现 {counts[ticket_id]} 次",
                )
            )
        if ticket_id and amount is not None:
            items.append({"ticket_id": ticket_id, "amount": amount, "line": line_no})

    if issues:
        issues.sort(key=lambda issue: (issue["line"] is None, issue["line"] or 0))
        raise CorrectionProblem(
            "invalid_correction",
            "更正表存在问题票号，整表拒绝",
            issues,
        )
    return items


class CorrectionsPage:
    """A published original prepared for ticket-level amount corrections.

    ``counts`` lets callers require that a ticket appears exactly once;
    ``amounts`` is ``None`` for a ticket whose amount was not an integer, so
    such a ticket can never be matched to (or verified against) a correction.
    """

    def __init__(self, day, rev, parsed, amounts, counts, passengers, entries):
        self.day = day
        self.rev = rev
        self.parsed = parsed
        self.amounts = amounts
        self.counts = counts
        self.passengers = passengers
        self.entries = entries


def corrections_page(day, rev, parsed):
    """Build a correction view of an original, or ``None`` if it lacks columns.

    Only the presence of ``ticket_id``, ``passenger_id`` and ``amount`` is
    required; individual ticket counts and integer-ness are exposed so the
    correction flow can reject exactly the implicated tickets.
    """
    required = (CORRECTION_ID_COLUMN, CORRECTION_AMOUNT_COLUMN, "passenger_id")
    if any(name not in parsed.header for name in required):
        return None
    id_pos = parsed.header.index(CORRECTION_ID_COLUMN)
    amount_pos = parsed.header.index(CORRECTION_AMOUNT_COLUMN)
    pass_pos = parsed.header.index("passenger_id")
    amounts = {}
    counts = Counter()
    passengers = {}
    entries = []
    for line_no, fields in parsed.rows:
        ticket_id = fields[id_pos].strip()
        if not ticket_id:
            continue
        amount = _normalise_int(fields[amount_pos])
        counts[ticket_id] += 1
        amounts[ticket_id] = amount
        passengers[ticket_id] = fields[pass_pos]
        entries.append(
            {
                "ticket_id": ticket_id,
                "line": line_no,
                "passenger_id": fields[pass_pos],
                "amount": amount,
                "duplicate": False,
            }
        )
    for entry in entries:
        entry["duplicate"] = counts[entry["ticket_id"]] > 1
    return CorrectionsPage(day, rev, parsed, amounts, counts, passengers, entries)


def rewrite_amounts(parsed, new_amounts):
    """Rewrite a raw ticket CSV, changing only the selected amounts.

    The uploaded bytes are edited in place so untouched records keep their
    exact formatting and line endings.  Only the ``amount`` *field* of a
    selected record is replaced (with its canonical integer form); the rest
    of the record, including any quoting, stays byte-identical.

    ``parse_csv_bytes`` rejects blank physical lines, so records are
    contiguous and each record's span can be derived from its ending line.
    """
    id_pos = parsed.header.index(CORRECTION_ID_COLUMN)
    amount_pos = parsed.header.index(CORRECTION_AMOUNT_COLUMN)
    data = parsed.raw_bytes
    prefix = b""
    if data.startswith(codecs.BOM_UTF8):
        prefix = codecs.BOM_UTF8
        data = data[len(codecs.BOM_UTF8):]
    line_ends = [match.end() for match in re.finditer(br"\r\n|\n", data)]
    delimiter = parsed.delimiter.encode("utf-8")

    replacements = []
    previous_end_line = parsed.header_line
    for line_no, fields in parsed.rows:
        ticket_id = fields[id_pos].strip()
        start = line_ends[previous_end_line - 1] if previous_end_line else 0
        previous_end_line = line_no
        if ticket_id not in new_amounts:
            continue
        end = line_ends[line_no - 1] if line_no <= len(line_ends) else len(data)
        record = data[start:end]
        # The field span must not absorb the record terminator; whatever is
        # trimmed here is re-emitted verbatim by the join below.
        stripped = record.rstrip(b"\r\n")
        record_end = start + len(stripped)
        record = stripped
        rewired, ok = _replace_field_at(record, delimiter, amount_pos,
                                        new_amounts[ticket_id])
        if not ok:
            raise CsvProblem("parse", f"原件第 {line_no} 行无法定位 amount 字段")
        replacements.append((start, record_end, rewired))

    if not replacements:
        return parsed.raw_bytes
    out = []
    cursor = 0
    for start, end, rewired in replacements:
        out.append(data[cursor:start])
        out.append(rewired)
        cursor = end
    out.append(data[cursor:])
    return prefix + b"".join(out)


def _replace_field_at(record, delimiter, field_index, value):
    """Replace one RFC4180 field inside a record, in place.

    ``record`` is the raw bytes of one CSV record (which may contain quoted
    newlines).  Quoted fields are skipped as units so a delimiter inside
    quotes never shifts the field index.
    """
    spans = []
    cursor = 0
    length = len(record)
    while cursor <= length:
        start = cursor
        if cursor < length and record[cursor:cursor + 1] == b'"':
            cursor += 1
            while True:
                quote = record.find(b'"', cursor)
                if quote < 0:
                    return record, False
                if record[quote + 1:quote + 2] == b'"':
                    cursor = quote + 2
                    continue
                cursor = quote + 1
                break
        sep = record.find(delimiter, cursor)
        end = length if sep < 0 else sep
        spans.append((start, end))
        if sep < 0:
            break
        cursor = sep + 1
    if field_index >= len(spans):
        return record, False
    start, end = spans[field_index]
    encoded = value.encode("utf-8")
    if (
        record[start:start + 1] == b'"'
        or any(ch in value for ch in ',"\r\n')
    ):
        # Preserve the explicit choice to quote this field (and RFC4180
        # escaping for any quotes in the value), even though the replacement
        # is always a plain integer.
        encoded = b'"' + encoded.replace(b'"', b'""') + b'"'
    return record[:start] + encoded + record[end:], True


def _normalise_int(value):
    stripped = value.strip()
    if not _INT_RE.match(stripped) or len(stripped) > 32:
        return None
    number = int(stripped)
    if number < _INT_MIN or number > _INT_MAX:
        return None
    return str(number)


def convert(parsed, contract_columns):
    """Convert a parsed CSV for one downstream contract.

    Returns a dict with status ("ok" or "incompatible"), preview rows, column
    and row problems, and (when fully convertible) the output bytes.  Never
    raises for data problems; batch-level problems are caught in parse_csv.
    """
    header_index = {}
    for i, name in enumerate(parsed.header):
        header_index[name] = i

    missing = [c["name"] for c in contract_columns if c["name"] not in header_index]
    if missing:
        return {
            "status": "incompatible",
            "missing_columns": missing,
            "issues": [],
            "preview": [],
            "columns": [c["name"] for c in contract_columns],
            "column_types": [c["type"] for c in contract_columns],
            "row_count": len(parsed.rows),
            "bad_row_count": 0,
            "output_bytes": b"",
            "output_sha256": None,
            "issues_truncated": False,
        }

    positions = [header_index[c["name"]] for c in contract_columns]
    issues = []
    bad_rows = set()
    out_rows = []
    preview_rows = []
    for row_no, (line_no, fields) in enumerate(parsed.rows, start=1):
        out = []
        row_problems = []
        for col, pos in zip(contract_columns, positions):
            value = fields[pos]
            if col["type"] == "integer":
                normalised = _normalise_int(value)
                if normalised is None:
                    row_problems.append(
                        {
                            "row": row_no,
                            "line": line_no,
                            "column": col["name"],
                            "value": value[:200],
                            "reason": "不是合法整数",
                        }
                    )
                    out.append(value)
                    continue
                out.append(normalised)
            else:
                out.append(value)

        if row_problems:
            bad_rows.add(row_no)
            if len(issues) < _PREVIEW_ISSUES:
                issues.extend(row_problems[: _PREVIEW_ISSUES - len(issues)])
        else:
            out_rows.append(out)

        if len(preview_rows) < _PREVIEW_ROWS:
            preview_rows.append(
                {
                    "row": row_no,
                    "line": line_no,
                    "values": out,
                    "bad_columns": [p["column"] for p in row_problems],
                }
            )

    incompatible = bool(bad_rows)
    output = b""
    output_sha = None
    if not incompatible:
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerow([c["name"] for c in contract_columns])
        writer.writerows(out_rows)
        output = buf.getvalue().encode("utf-8")
        output_sha = hashlib.sha256(output).hexdigest()

    return {
        "status": "incompatible" if incompatible else "ok",
        "missing_columns": [],
        "issues": issues,
        "preview": preview_rows,
        "columns": [c["name"] for c in contract_columns],
        "column_types": [c["type"] for c in contract_columns],
        "row_count": len(parsed.rows),
        "bad_row_count": len(bad_rows),
        "output_bytes": output,
        "output_sha256": output_sha,
        "issues_truncated": len(issues) >= _PREVIEW_ISSUES,
    }
