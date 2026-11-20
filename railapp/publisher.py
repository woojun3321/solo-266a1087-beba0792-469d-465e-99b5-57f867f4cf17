"""Preview and publish orchestration.

Consistency model
-----------------
* A ``publication`` row names exactly three immutable blobs (original +
  settlement + ridership) and is inserted in one SQLite transaction together
  with the day's ``current_rev`` pointer.  Readers therefore never observe a
  revision with files from another revision.
* Blobs are written and fsynced *before* the transaction commits.  A crash or
  failed write leaves unreferenced blobs only; the previous revision remains
  current and fully downloadable.
* Confirmations take ``BEGIN IMMEDIATE`` and re-validate the preview snapshot
  (day revision + both contract versions) inside the lock, so out of two
  concurrent confirmations for one day exactly one succeeds.
* Publishing never reads the contract at download time: a revision's column
  contract is frozen into the row and content-addressed files.
"""

import hashlib
import json
import os
import uuid

from . import convert, db, domain
from .errors import AppError, Conflict, NotFound, Unprocessable, Unavailable
from .storage import BlobStore

KINDS = ("original", "settlement", "ridership")


def _check_day(day):
    if not isinstance(day, str):
        raise AppError("日期格式必须为 YYYY-MM-DD", code="invalid_day")
    from datetime import date

    if len(day) != 10:
        raise AppError("日期格式必须为 YYYY-MM-DD", code="invalid_day")
    try:
        parsed = date.fromisoformat(day)
    except ValueError:
        raise AppError("日期不是有效日期", code="invalid_day") from None
    if parsed.isoformat() != day:
        raise AppError("日期格式必须为 YYYY-MM-DD", code="invalid_day")
    return day



def _safe_name(name):
    name = (name or "").replace("\\", "/").split("/")[-1].strip()
    name = "".join(ch for ch in name if ch.isprintable() and ch not in "\r\n")
    if not name:
        name = "tickets.csv"
    return name[:255]


def _corrections_by_rev(records):
    """Group correction events by the revision that published them."""
    grouped = {}
    for record in records:
        grouped.setdefault(record["rev"], []).append(
            {
                "ticket_id": record["ticket_id"],
                "passenger_id": record["passenger_id"],
                "checked_rev": record["checked_rev"],
                "checked_amount": record["checked_amount"],
                "new_amount": record["new_amount"],
            }
        )
    return grouped


def _publication_payload(row):
    return {
        "day": row["day"],
        "rev": row["rev"],
        "created_at": row["created_at"],
        "row_count": row["row_count"],
        "original": {
            "name": row["original_name"],
            "size": row["original_size"],
            "sha256": row["original_sha256"],
        },
        "downstreams": {
            "settlement": {
                "sha256": row["settlement_sha256"],
                "size": row["settlement_size"],
                "fingerprint": row["settlement_fingerprint"],
                "contract_version": row["settlement_version"],
                "columns": json.loads(row["settlement_columns"]),
            },
            "ridership": {
                "sha256": row["ridership_sha256"],
                "size": row["ridership_size"],
                "fingerprint": row["ridership_fingerprint"],
                "contract_version": row["ridership_version"],
                "columns": json.loads(row["ridership_columns"]),
            },
        },
        "downloads": {
            kind: f"/download/{row['day']}/{row['rev']}/{kind}" for kind in KINDS
        },
    }


def _check_rev(rev):
    """Accept an integer or numeric string revision; reject everything else."""
    if isinstance(rev, bool):
        raise AppError("修订号必须是正整数", code="invalid_rev")
    try:
        value = int(rev)
    except (TypeError, ValueError):
        raise AppError("修订号必须是正整数", code="invalid_rev") from None
    if str(value) != str(rev).strip() or value < 1:
        raise AppError("修订号必须是正整数", code="invalid_rev")
    return value


def _correction_issue(ticket_id, reason, message):
    return {
        "ticket_id": ticket_id,
        "reason": reason,
        "message": message,
    }


def _invalid_correction(issues):
    return Unprocessable(
        "更正表存在问题票号，整表拒绝",
        code="correction_rejected",
        details={
            "kind": "invalid_selection",
            "ticket_ids": sorted(
                {issue["ticket_id"] for issue in issues if issue["ticket_id"]}
            ),
            "issues": issues,
        },
    )


def _insert_publication(conn, *, day, rev, original_name, original_size,
                        original_sha256, outputs, contracts, row_count,
                        created_at):
    """Insert one immutable revision and advance the day pointer.

    ``outputs`` maps downstream -> ``(sha256, size)``; ``contracts`` maps
    downstream -> the frozen contract snapshot.  The caller's transaction owns
    atomicity: the row and the pointer are always committed together.
    """
    conn.execute(
        """INSERT INTO publications
           (day, rev, original_name, original_size, original_sha256,
            settlement_sha256, settlement_size, ridership_sha256, ridership_size,
            settlement_fingerprint, ridership_fingerprint,
            settlement_version, ridership_version,
            settlement_columns, ridership_columns, row_count, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            day,
            rev,
            original_name,
            original_size,
            original_sha256,
            outputs["settlement"][0],
            outputs["settlement"][1],
            outputs["ridership"][0],
            outputs["ridership"][1],
            contracts["settlement"]["fingerprint"],
            contracts["ridership"]["fingerprint"],
            contracts["settlement"]["version"],
            contracts["ridership"]["version"],
            json.dumps(contracts["settlement"]["columns"], ensure_ascii=False),
            json.dumps(contracts["ridership"]["columns"], ensure_ascii=False),
            row_count,
            created_at,
        ),
    )
    conn.execute(
        """INSERT INTO days (day, current_rev, updated_at) VALUES (?, ?, ?)
           ON CONFLICT(day) DO UPDATE SET
               current_rev = excluded.current_rev,
               updated_at = excluded.updated_at""",
        (day, rev, created_at),
    )


def _preview_public_payload(preview):
    result = preview["result"]
    return {
        "preview_id": preview["id"],
        "day": preview["day"],
        "base_rev": preview["base_rev"],
        "convertible": bool(preview["convertible"]),
        "original": result["original"],
        "contracts": {
            name: {
                "version": result["contracts"][name]["version"],
                "fingerprint": result["contracts"][name]["fingerprint"],
                "columns": result["contracts"][name]["columns"],
            }
            for name in domain.DOWNSTREAM_ORDER
        },
        "downstreams": result["downstreams"],
        "created_at": preview["created_at"],
        "expires_at": preview["expires_at"],
    }


class Service:
    def __init__(self, conn_factory, store: BlobStore):
        self.conn_factory = conn_factory
        self.store = store

    # ------------------------------------------------------------------
    # preview
    # ------------------------------------------------------------------
    def preview(self, day, filename, raw_bytes):
        day = _check_day(day)
        max_bytes = convert.MAX_FILE_BYTES
        if raw_bytes is None:
            raise AppError("缺少文件", code="missing_file")
        if len(raw_bytes) > max_bytes:
            raise AppError(
                f"文件超过 1 MB 上限（{len(raw_bytes)} 字节）", status=413, code="file_too_large"
            )
        try:
            parsed = convert.parse_csv_bytes(raw_bytes)
        except convert.CsvProblem as problem:
            raise Unprocessable(
                problem.message, code="batch_rejected", details=problem.to_dict()
            ) from None

        conn = self.conn_factory()
        try:
            # One read transaction gives a consistent snapshot of both
            # contracts and the day pointer even if they change mid-preview.
            conn.execute("BEGIN")
            try:
                contracts = db.get_contracts(conn)
                base_rev = db.day_revision(conn, day)
            finally:
                conn.execute("COMMIT")
            db.purge_expired_previews(conn)
            results = {}
            convertible = True
            for name in domain.DOWNSTREAM_ORDER:
                outcome = convert.convert(parsed, contracts[name]["columns"])
                results[name] = outcome
                if outcome["status"] != "ok":
                    convertible = False
            original_name = _safe_name(filename)
            original_sha = self.store.put_bytes(raw_bytes)
            for name in domain.DOWNSTREAM_ORDER:
                outcome = results[name]
                outcome["output_size"] = len(outcome["output_bytes"])
                if outcome["output_bytes"]:
                    self.store.put_bytes(outcome["output_bytes"])
                outcome.pop("output_bytes", None)

            snapshot = {
                "original": {
                    "name": original_name,
                    "size": len(raw_bytes),
                    "sha256": original_sha,
                    "row_count": parsed.row_count,
                    "header": parsed.header,
                },
                "contracts": {
                    name: {
                        "version": contracts[name]["version"],
                        "fingerprint": contracts[name]["fingerprint"],
                        "columns": contracts[name]["columns"],
                    }
                    for name in domain.DOWNSTREAM_ORDER
                },
                "downstreams": results,
                "convertible": convertible,
            }
            preview_id = uuid.uuid4().hex
            with db.transaction(conn):
                db.create_preview(
                    conn,
                    preview_id=preview_id,
                    day=day,
                    base_rev=base_rev,
                    contract_versions={
                        name: contracts[name]["version"] for name in domain.DOWNSTREAM_ORDER
                    },
                    original_name=original_name,
                    original_size=len(raw_bytes),
                    original_sha256=original_sha,
                    result=snapshot,
                    convertible=convertible,
                )
            preview = db.get_preview(conn, preview_id)
            return 201, _preview_public_payload(preview)
        finally:
            conn.close()

    def get_preview(self, preview_id):
        conn = self.conn_factory()
        try:
            preview = db.get_preview(conn, preview_id)
            if preview is None:
                raise NotFound("预览不存在或已失效，请重新上传", code="preview_not_found")
            return _preview_public_payload(preview)
        finally:
            conn.close()

    def discard_preview(self, preview_id):
        conn = self.conn_factory()
        try:
            with db.transaction(conn, immediate=True):
                preview = db.get_preview(conn, preview_id)
                if preview is None:
                    raise NotFound("预览不存在或已失效", code="preview_not_found")
                db.delete_preview(conn, preview_id)
            return 200, {"discarded": preview_id}
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # confirm / publish
    # ------------------------------------------------------------------
    def confirm(self, preview_id):
        conn = self.conn_factory()
        try:
            with db.transaction(conn, immediate=True):
                preview = db.get_preview(conn, preview_id)
                if preview is None:
                    raise NotFound("预览不存在或已失效，请重新上传并预览", code="preview_not_found")
                if preview["consumed_at"]:
                    raise Conflict("该预览已用于发布，不能重复确认", code="preview_used")
                now = db.iso(db.utcnow())
                if preview["expires_at"] < now:
                    db.delete_preview(conn, preview_id)
                    raise Conflict("预览已过期，请重新上传并预览", code="preview_expired")

                result = preview["result"]
                day = preview["day"]
                current_rev = db.day_revision(conn, day)
                if current_rev != preview["base_rev"]:
                    raise Conflict(
                        f"该日已发布到修订号 {current_rev}，预览基于修订号 "
                        f"{preview['base_rev']}，请重新预览后再确认",
                        code="stale_day_revision",
                    )

                contracts = db.get_contracts(conn)
                for name in domain.DOWNSTREAM_ORDER:
                    snapshot = result["contracts"][name]
                    if contracts[name]["version"] != preview[name + "_version"] or (
                        contracts[name]["fingerprint"] != snapshot["fingerprint"]
                    ):
                        raise Conflict(
                            f"{domain.label_for(name)} 契约在预览后已变更，"
                            "请重新预览后再确认",
                            code="stale_contract",
                        )

                if not preview["convertible"] or not result.get("convertible"):
                    raise Unprocessable(
                        "存在不兼容的列或行，不能发布；请修正 CSV 或契约后重新预览",
                        code="incompatible",
                    )

                # Re-materialise from the stored original bytes and the frozen
                # contract snapshot, and verify it matches what was previewed.
                original_bytes = self.store.read_bytes(preview["original_sha256"])
                if hashlib.sha256(original_bytes).hexdigest() != preview["original_sha256"]:
                    raise Unavailable("预览原件校验失败，请重新上传并预览")
                try:
                    parsed = convert.parse_csv_bytes(original_bytes)
                except convert.CsvProblem:
                    raise Unavailable(
                        "预览原件无法再次解析，请重新上传并预览"
                    ) from None

                outputs = {}
                for name in domain.DOWNSTREAM_ORDER:
                    snapshot = result["contracts"][name]
                    outcome = convert.convert(parsed, snapshot["columns"])
                    if outcome["status"] != "ok":
                        raise Conflict(
                            "当前契约与预览结果不一致，请重新预览", code="stale_contract"
                        )
                    expected = result["downstreams"][name]["output_sha256"]
                    actual = hashlib.sha256(outcome["output_bytes"]).hexdigest()
                    if expected != actual:
                        raise Unavailable("预览结果校验失败，请重新预览")
                    outputs[name] = (actual, len(outcome["output_bytes"]), outcome["output_bytes"])
                    if not self.store.exists(actual):
                        self.store.put_bytes(outcome["output_bytes"])

                # Blobs are durable; now commit the row + pointer atomically.
                new_rev = current_rev + 1
                created_at = db.iso(db.utcnow())
                _insert_publication(
                    conn,
                    day=day,
                    rev=new_rev,
                    original_name=preview["original_name"],
                    original_size=preview["original_size"],
                    original_sha256=preview["original_sha256"],
                    outputs={
                        name: (outputs[name][0], outputs[name][1])
                        for name in domain.DOWNSTREAM_ORDER
                    },
                    contracts=result["contracts"],
                    row_count=parsed.row_count,
                    created_at=created_at,
                )
                conn.execute(
                    "UPDATE previews SET consumed_at = ? WHERE id = ?",
                    (created_at, preview_id),
                )
                # The preview row is now consumed; publications are the only
                # thing downloads resolve against, so the preview can go.
                db.delete_preview(conn, preview_id)
                row = db.get_publication(conn, day, new_rev)
            return 201, _publication_payload(row)
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # corrections
    # ------------------------------------------------------------------
    def corrections(self, day, checked_rev=None):
        """The checked-time ticket selection shown on the day detail page.

        ``checked_rev`` is the revision the operator was looking at; it
        defaults to the day's current revision.  Amounts, passenger ids and
        the per-ticket occurrence count come from that immutable original, so
        they are exactly what was checked.  A file without the required
        columns is reported as ``available: false`` rather than guessed at.
        """
        day = _check_day(day)
        conn = self.conn_factory()
        try:
            current_rev = db.day_revision(conn, day)
            if current_rev == 0:
                raise NotFound("该日尚无可更正的发布版本", code="no_revision")
            if checked_rev is None:
                checked_rev = current_rev
            else:
                checked_rev = _check_rev(checked_rev)
            publication = db.get_publication(conn, day, checked_rev)
            if publication is None:
                raise NotFound("该日该修订号不存在", code="revision_not_found")
            original_bytes = self.store.read_bytes(publication["original_sha256"])
            try:
                parsed = convert.parse_csv_bytes(original_bytes)
            except convert.CsvProblem:
                raise Unavailable(
                    "该修订原件无法再次解析，无法提供更正", code="original_unreadable"
                ) from None
            page = convert.corrections_page(day, checked_rev, parsed)
            records = db.list_corrections(conn, day)
        finally:
            conn.close()
        # Only corrections that were made *from* this checked revision are
        # relevant to the operator's current view; anything else would show a
        # new amount that does not correspond to the r{checked_rev} column.
        previous = {
            record["ticket_id"]: {
                "checked_amount": record["checked_amount"],
                "new_amount": record["new_amount"],
                "checked_rev": record["checked_rev"],
                "rev": record["rev"],
            }
            for record in records
            if record["checked_rev"] == checked_rev
        }
        if page is None:
            return {
                "day": day,
                "checked_rev": checked_rev,
                "current_rev": current_rev,
                "available": False,
                "reason": "原件缺少 ticket_id、passenger_id 或 amount 列，无法按票更正",
                "entries": [],
                "previous": previous,
            }
        return {
            "day": day,
            "checked_rev": checked_rev,
            "current_rev": current_rev,
            "available": True,
            "reason": None,
            "entries": page.entries,
            "previous": previous,
        }

    def submit_corrections(self, day, checked_rev, raw_bytes):
        """Apply an amount-correction sheet on top of the current original.

        ``checked_rev`` is the revision the operator was reviewing on the day
        page.  The sheet's tickets must each appear exactly once in the sheet,
        that revision's original and the current official original; passenger
        id and (checked) amount must also still match in the current original.
        Any problem rejects the whole sheet and names the offending tickets.

        The rewritten original plus both downstream files converted with the
        current contracts are published as one new revision.  All validation
        and conversion happens before the write transaction, so a failure
        leaves the current official revision and corrections untouched.
        """
        day = _check_day(day)
        if checked_rev in (None, ""):
            conn = self.conn_factory()
            try:
                checked_rev = db.day_revision(conn, day)
            finally:
                conn.close()
            if checked_rev == 0:
                raise NotFound("该日尚无可更正的发布版本", code="no_revision")
        checked_rev = _check_rev(checked_rev)
        try:
            items = convert.parse_corrections(raw_bytes)
        except convert.CsvProblem as problem:
            raise Unprocessable(
                problem.message, code="batch_rejected", details=problem.to_dict()
            ) from None
        except convert.CorrectionProblem as problem:
            raise Unprocessable(
                problem.message,
                code="batch_rejected" if problem.kind == "bad_header" else "correction_rejected",
                details=problem.to_dict(),
            ) from None

        sheet_ids = [item["ticket_id"] for item in items]
        new_amounts = {item["ticket_id"]: item["amount"] for item in items}

        parsed_cache = {}
        conn = self.conn_factory()
        try:
            for _attempt in range(8):
                try:
                    return self._publish_correction_once(
                        conn, day, checked_rev, sheet_ids, new_amounts,
                        parsed_cache,
                    )
                except Conflict as conflict:
                    if conflict.code == "stale_day_revision":
                        continue
                    raise
            raise Conflict(
                "该日更正并发冲突，请重新打开详情页后再更正",
                code="stale_day_revision",
            )
        finally:
            conn.close()

    def _publish_correction_once(self, conn, day, checked_rev, sheet_ids,
                                 new_amounts, parsed_cache):
        current_rev, current_pub, contracts, checked_page, result = (
            self._prepare_correction(
                conn, day, checked_rev, sheet_ids, new_amounts, parsed_cache
            )
        )
        corrected_bytes, corrected_parsed, outputs = result

        # Blobs are durable before the revision commit decides success.  A
        # lost race leaves unreferenced blobs only; the official state and the
        # correction history are untouched until the transaction commits.
        self.store.put_bytes(corrected_bytes)
        for name in domain.DOWNSTREAM_ORDER:
            digest, _size, data = outputs[name]
            if not self.store.exists(digest):
                self.store.put_bytes(data)
            if not self.store.exists(digest):
                raise Unavailable("更正文件写入失败，已取消发布")

        with db.transaction(conn, immediate=True):
            locked_rev = db.day_revision(conn, day)
            if locked_rev != current_rev:
                raise Conflict(
                    "该日在更正期间已发布新版本，正在重试",
                    code="stale_day_revision",
                )
            new_rev = current_rev + 1
            created_at = db.iso(db.utcnow())
            _insert_publication(
                conn,
                day=day,
                rev=new_rev,
                original_name=current_pub["original_name"],
                original_size=len(corrected_bytes),
                original_sha256=hashlib.sha256(corrected_bytes).hexdigest(),
                outputs={
                    name: (outputs[name][0], outputs[name][1])
                    for name in domain.DOWNSTREAM_ORDER
                },
                contracts=contracts,
                row_count=corrected_parsed.row_count,
                created_at=created_at,
            )
            for ticket_id in new_amounts:
                db.insert_correction(
                    conn,
                    day=day,
                    rev=new_rev,
                    ticket_id=ticket_id,
                    passenger_id=checked_page.passengers[ticket_id],
                    checked_rev=checked_rev,
                    checked_amount=checked_page.amounts[ticket_id],
                    new_amount=new_amounts[ticket_id],
                    created_at=created_at,
                )
            row = db.get_publication(conn, day, new_rev)
        return 201, _publication_payload(row)

    def _prepare_correction(self, conn, day, checked_rev, sheet_ids,
                            new_amounts, parsed_cache=None):
        """Validate the correction sheet against a read snapshot.

        Returns everything needed to publish, with ``result`` set to
        ``(corrected_bytes, corrected_parsed, outputs)``.  Raises ``Conflict``
        with a retryable code when a racing publish only touched tickets this
        sheet does not correct.
        """
        conn.execute("BEGIN")
        try:
            current_rev = db.day_revision(conn, day)
            current_pub = (
                db.get_publication(conn, day, current_rev) if current_rev else None
            )
            checked_pub = db.get_publication(conn, day, checked_rev)
            contracts = db.get_contracts(conn)
        finally:
            conn.execute("COMMIT")
        if checked_pub is None:
            raise NotFound("核对时的修订号不存在，请重新打开详情页", code="revision_not_found")
        if current_pub is None:
            raise NotFound("该日尚无可更正的发布版本", code="no_revision")

        checked_page = self._correction_page(day, checked_pub, "核对时", parsed_cache)
        current_page = self._correction_page(day, current_pub, "当前", parsed_cache)

        # Every corrected ticket must be exactly once in the sheet (checked by
        # parse_corrections), the chosen original and the current original.
        issues = []
        for ticket_id in sheet_ids:
            missing = []
            duplicate = []
            if not checked_page.counts.get(ticket_id):
                missing.append("所选原件")
            elif checked_page.counts[ticket_id] > 1:
                duplicate.append("所选原件")
            if not current_page.counts.get(ticket_id):
                missing.append("当前正式原件")
            elif current_page.counts[ticket_id] > 1:
                duplicate.append("当前正式原件")
            if missing:
                issues.append(
                    _correction_issue(
                        ticket_id, "unknown_ticket",
                        f"票号在当前原件中不存在：{'、'.join(missing)}",
                    )
                )
            if duplicate:
                issues.append(
                    _correction_issue(
                        ticket_id, "duplicate_ticket",
                        f"票号在以下原件中出现不止一次：{'、'.join(duplicate)}",
                    )
                )
            if missing or duplicate:
                continue
            if checked_page.amounts.get(ticket_id) is None:
                issues.append(
                    _correction_issue(ticket_id, "invalid_amount",
                                      "所选原件的金额不是合法整数")
                )
            elif current_page.amounts.get(ticket_id) is None:
                issues.append(
                    _correction_issue(ticket_id, "invalid_amount",
                                      "当前原件的金额不是合法整数")
                )
            elif (
                current_page.passengers.get(ticket_id)
                != checked_page.passengers.get(ticket_id)
            ):
                issues.append(
                    _correction_issue(ticket_id, "passenger_changed",
                                      "乘客编号与核对时不一致")
                )
            elif (
                current_page.amounts.get(ticket_id)
                != checked_page.amounts.get(ticket_id)
            ):
                issues.append(
                    _correction_issue(ticket_id, "amount_changed",
                                      "金额与核对时不一致")
                )
        if issues:
            raise _invalid_correction(issues)

        # ----- 3. build and verify the corrected original ------------------
        try:
            corrected_bytes = convert.rewrite_amounts(current_page.parsed, new_amounts)
            corrected_parsed = convert.parse_csv_bytes(corrected_bytes)
        except convert.CsvProblem as problem:
            raise Unprocessable(
                "更正后的原件无法解析",
                code="correction_rejected",
                details=problem.to_dict(),
            ) from None
        corrected_page = convert.corrections_page(day, current_rev, corrected_parsed)
        if corrected_page is None:
            raise Unprocessable(
                "更正后的原件不满足可更正条件", code="correction_rejected"
            )
        verification = []
        for ticket_id, amount in new_amounts.items():
            if (
                corrected_page.counts.get(ticket_id) != 1
                or corrected_page.amounts.get(ticket_id) != amount
                or corrected_page.passengers.get(ticket_id)
                != current_page.passengers.get(ticket_id)
            ):
                verification.append(
                    _correction_issue(ticket_id, "rewrite_failed",
                                      "金额改写后校验失败")
                )
        if verification:
            raise _invalid_correction(verification)

        # ----- 4. convert with the current contracts -----------------------
        outputs = {}
        for name in domain.DOWNSTREAM_ORDER:
            outcome = convert.convert(corrected_parsed, contracts[name]["columns"])
            if outcome["status"] != "ok":
                raise Unprocessable(
                    f"{domain.label_for(name)} 契约与更正后的原件不兼容，无法发布",
                    code="incompatible",
                    details={
                        "downstream": name,
                        "missing_columns": outcome.get("missing_columns", []),
                        "issues": outcome.get("issues", []),
                    },
                )
            outputs[name] = (
                outcome["output_sha256"],
                len(outcome["output_bytes"]),
                outcome["output_bytes"],
            )
        return (
            current_rev,
            current_pub,
            contracts,
            checked_page,
            (corrected_bytes, corrected_parsed, outputs),
        )

    def _correction_page(self, day, publication, label, parsed_cache=None):
        parsed = (parsed_cache or {}).get(publication["original_sha256"])
        if parsed is None:
            original_bytes = self.store.read_bytes(publication["original_sha256"])
            try:
                parsed = convert.parse_csv_bytes(original_bytes)
            except convert.CsvProblem:
                raise Unavailable(
                    f"{label}原件无法再次解析，无法更正", code="original_unreadable"
                ) from None
            if parsed_cache is not None:
                parsed_cache[publication["original_sha256"]] = parsed
        page = convert.corrections_page(day, publication["rev"], parsed)
        if page is None:
            raise Unprocessable(
                f"{label}原件缺少 ticket_id、passenger_id 或 amount 列，无法按票更正",
                code="correction_unavailable",
            )
        return page

    # ------------------------------------------------------------------
    # reads
    # ------------------------------------------------------------------
    def list_days(self):
        conn = self.conn_factory()
        try:
            return db.list_days(conn)
        finally:
            conn.close()

    def day_detail(self, day):
        day = _check_day(day)
        conn = self.conn_factory()
        try:
            revisions = db.list_publications(conn, day)
            corrections = db.list_corrections(conn, day)
            return {
                "day": day,
                "current_rev": db.day_revision(conn, day),
                "revisions": [_publication_payload(r) for r in revisions],
                "corrections": [
                    {
                        "ticket_id": row["ticket_id"],
                        "passenger_id": row["passenger_id"],
                        "checked_amount": row["checked_amount"],
                        "new_amount": row["new_amount"],
                        "checked_rev": row["checked_rev"],
                        "rev": row["rev"],
                        "created_at": row["created_at"],
                    }
                    for row in corrections
                ],
                "corrections_by_rev": _corrections_by_rev(corrections),
            }
        finally:
            conn.close()

    def resolve_download(self, day, rev, kind):
        day = _check_day(day)
        if kind not in KINDS:
            raise NotFound("未知的下载类型", code="unknown_kind")
        # Resolve the revision against the database row, then open only the
        # blobs referenced by that row.  Directories are never scanned, so a
        # half-finished publish cannot leak into a reader.
        conn = self.conn_factory()
        try:
            if rev == "latest" or rev is None:
                current = db.day_revision(conn, day)
                if current == 0:
                    raise NotFound("该日尚无可下载版本", code="no_revision")
                row = db.get_publication(conn, day, current)
            else:
                try:
                    rev_int = int(rev)
                except (TypeError, ValueError):
                    raise AppError("修订号必须是数字", code="invalid_rev") from None
                if rev_int < 1:
                    raise AppError("修订号必须大于 0", code="invalid_rev")
                row = db.get_publication(conn, day, rev_int)
            if row is None:
                raise NotFound("该日该修订号不存在", code="revision_not_found")

            # Guard against a damaged revision: never fall back to another
            # revision or serve a partial set.
            for other in ("original_sha256", "settlement_sha256", "ridership_sha256"):
                if not self.store.exists(row[other]):
                    raise Unavailable(
                        "该版本文件缺失，无法提供一致的下载；请联系管理员",
                        code="revision_blob_missing",
                    )
            digest = row[kind + "_sha256"]
            size = row["original_size"] if kind == "original" else row[kind + "_size"]
            name = row["original_name"] if kind == "original" else f"{day}-{kind}.csv"
            path = self.store.path_for(digest)
            # The stored size is what Content-Length will promise; refuse to
            # start a transfer whose blob no longer matches it.
            try:
                if os.path.getsize(path) != size:
                    raise Unavailable(
                        "该版本文件大小与登记不一致，无法提供完整下载；请联系管理员",
                        code="revision_blob_corrupt",
                    )
            except OSError:
                raise Unavailable(
                    "该版本文件缺失，无法提供一致的下载；请联系管理员",
                    code="revision_blob_missing",
                ) from None
            return {
                "path": path,
                "digest": digest,
                "size": size,
                "day": row["day"],
                "rev": row["rev"],
                "kind": kind,
                "name": name,
            }
        finally:
            conn.close()


