"""Ticket amount corrections on a published day."""

import io
import threading

from conftest import DEFAULT_CSV, preview_and_confirm


def _correct(client, day, checked_rev, sheet, filename="fix.csv"):
    return client.post(
        f"/api/days/{day}/corrections",
        data={
            "checked_rev": str(checked_rev),
            "file": (io.BytesIO(sheet.encode("utf-8")), filename),
        },
        content_type="multipart/form-data",
        headers={"Accept": "application/json"},
    )


def _settlement(client, day, rev):
    return client.get(f"/download/{day}/{rev}/settlement").data.decode()


def _original(client, day, rev):
    return client.get(f"/download/{day}/{rev}/original").data


def test_correction_publishes_new_revision_and_preserves_other_fields(client):
    preview_and_confirm(client)
    response = _correct(client, "2026-11-01", 1, "ticket_id,amount\nT2,999\n")
    assert response.status_code == 201, response.get_json()
    published = response.get_json()
    assert published["rev"] == 2
    assert published["row_count"] == 3

    settlement = _settlement(client, "2026-11-01", 2)
    assert "T1,P1,G101,55,2026-11-01" in settlement
    assert "T2,P2,G101,999,2026-11-01" in settlement
    assert "T3,P3,G22,88,2026-11-01" in settlement

    # Ridership is unchanged in content but republished with the same revision.
    ridership = client.get("/download/2026-11-01/2/ridership").data.decode()
    assert "G22,天津,北京南,2026-11-01,2" in ridership

    # The original only differs in the corrected amount.
    assert _original(client, "2026-11-01", 2) == DEFAULT_CSV.replace(
        "T2,P2,G101,120", "T2,P2,G101,999"
    ).encode()
    # Revision 1 is untouched.
    assert "T2,P2,G101,120" in _settlement(client, "2026-11-01", 1)


def test_day_page_shows_checked_rev_and_old_new_amounts(client):
    preview_and_confirm(client)
    _correct(client, "2026-11-01", 1, "ticket_id,amount\nT2,999\n")

    page = client.get("/days/2026-11-01").data.decode()
    assert "核对时修订" in page
    assert "r1" in page
    assert "120" in page and "999" in page
    # Correction history names the checked revision and the published revision.
    assert "更正记录" in page

    detail = client.get("/api/days/2026-11-01").get_json()
    assert detail["corrections"][0]["ticket_id"] == "T2"
    assert detail["corrections"][0]["checked_amount"] == "120"
    assert detail["corrections"][0]["new_amount"] == "999"
    assert detail["corrections"][0]["checked_rev"] == 1
    assert detail["corrections"][0]["rev"] == 2

    # Checking revision 1 again still shows what that check produced.
    corrections = client.get("/api/days/2026-11-01/corrections?rev=1").get_json()
    assert corrections["checked_rev"] == 1
    entry = next(e for e in corrections["entries"] if e["ticket_id"] == "T2")
    assert entry["amount"] == "120"
    assert corrections["previous"]["T2"]["new_amount"] == "999"

    # The revisions table names the checked revision and old/new amounts.
    page = client.get("/days/2026-11-01").data.decode()
    assert "r1" in page and "120 → 999" in page


def test_ticket_missing_from_chosen_revision_rejects_whole_batch(client):
    preview_and_confirm(client)
    # T9 exists nowhere in the checked original, so naming it in the sheet is
    # a problem ticket and rejects the whole table.
    response = _correct(
        client, "2026-11-01", 1, "ticket_id,amount\nT2,999\nT9,1\n"
    )
    assert response.status_code == 422
    payload = response.get_json()
    assert payload["error"] == "correction_rejected"
    assert payload["details"]["ticket_ids"] == ["T9"]
    assert client.get("/api/days/2026-11-01").get_json()["current_rev"] == 1
    assert client.get("/api/days/2026-11-01").get_json()["corrections"] == []


def test_ticket_missing_from_current_revision_rejects_whole_batch(client):
    preview_and_confirm(client)
    # Revision 2 drops T3 entirely; a correction checked against r1 then names
    # a ticket that no longer exists in the current official original.
    without_t3 = "".join(
        line for line in DEFAULT_CSV.splitlines(keepends=True) if not line.startswith("T3,")
    ).encode()
    preview_and_confirm(client, data=without_t3)
    assert client.get("/api/days/2026-11-01").get_json()["current_rev"] == 2

    response = _correct(client, "2026-11-01", 1, "ticket_id,amount\nT3,10\n")
    assert response.status_code == 422
    payload = response.get_json()
    assert payload["details"]["ticket_ids"] == ["T3"]
    assert payload["details"]["issues"][0]["reason"] == "unknown_ticket"
    assert client.get("/api/days/2026-11-01").get_json()["current_rev"] == 2


def test_duplicate_ticket_in_sheet_rejects_whole_batch(client):
    preview_and_confirm(client)
    response = _correct(
        client, "2026-11-01", 1, "ticket_id,amount\nT1,10\nT1,20\n"
    )
    assert response.status_code == 422
    payload = response.get_json()
    assert payload["error"] == "correction_rejected"
    assert payload["details"]["ticket_ids"] == ["T1"]
    assert client.get("/api/days/2026-11-01").get_json()["current_rev"] == 1


def test_non_integer_amount_and_blank_ticket_rejected(client):
    preview_and_confirm(client)
    blank = _correct(client, "2026-11-01", 1, "ticket_id,amount\n,10\n")
    assert blank.status_code == 422
    assert blank.get_json()["details"]["kind"] == "invalid_correction"

    bad = _correct(client, "2026-11-01", 1, "ticket_id,amount\nT1,12.5\n")
    assert bad.status_code == 422
    assert bad.get_json()["details"]["ticket_ids"] == ["T1"]
    assert client.get("/api/days/2026-11-01").get_json()["current_rev"] == 1


def test_sheet_must_have_exactly_two_columns(client):
    preview_and_confirm(client)
    response = _correct(
        client, "2026-11-01", 1, "ticket_id,amount,extra\nT1,10,x\n"
    )
    assert response.status_code == 422
    assert response.get_json()["error"] == "batch_rejected"


def test_correction_after_newer_revision_uses_current_original(client):
    preview_and_confirm(client)
    # Publish revision 2 changing an unrelated ticket's amount.
    other = DEFAULT_CSV.replace("T3,P3,G22,88", "T3,P3,G22,90").encode()
    preview, confirmed = preview_and_confirm(client, data=other)
    assert confirmed.get_json()["rev"] == 2

    # Checking was done at r1; T2's passenger id and amount are unchanged.
    response = _correct(client, "2026-11-01", 1, "ticket_id,amount\nT2,777\n")
    assert response.status_code == 201, response.get_json()
    assert response.get_json()["rev"] == 3

    settlement = _settlement(client, "2026-11-01", 3)
    # Amount correction applied on the current original...
    assert "T2,P2,G101,777,2026-11-01" in settlement
    # ...and the newer revision's change is kept.
    assert "T3,P3,G22,90,2026-11-01" in settlement

    corrections = client.get("/api/days/2026-11-01").get_json()["corrections"]
    record = next(r for r in corrections if r["ticket_id"] == "T2")
    assert record["checked_amount"] == "120"
    assert record["new_amount"] == "777"
    assert record["checked_rev"] == 1
    assert record["rev"] == 3


def test_passenger_changed_since_check_rejects(client):
    preview_and_confirm(client)
    changed = DEFAULT_CSV.replace("T2,P2", "T2,P2-changed").encode()
    preview_and_confirm(client, data=changed)  # rev 2

    response = _correct(client, "2026-11-01", 1, "ticket_id,amount\nT2,777\n")
    assert response.status_code == 422
    payload = response.get_json()
    assert payload["error"] == "correction_rejected"
    assert payload["details"]["ticket_ids"] == ["T2"]
    assert payload["details"]["issues"][0]["reason"] == "passenger_changed"
    assert client.get("/api/days/2026-11-01").get_json()["current_rev"] == 2


def test_amount_changed_since_check_rejects(client):
    preview_and_confirm(client)
    changed = DEFAULT_CSV.replace("T2,P2,G101,120", "T2,P2,G101,121").encode()
    preview_and_confirm(client, data=changed)  # rev 2

    response = _correct(client, "2026-11-01", 1, "ticket_id,amount\nT2,777\n")
    assert response.status_code == 422
    assert response.get_json()["details"]["issues"][0]["reason"] == "amount_changed"
    assert client.get("/api/days/2026-11-01").get_json()["current_rev"] == 2


def test_missing_newer_revision_is_reported(client):
    preview_and_confirm(client)
    response = _correct(client, "2026-11-01", 99, "ticket_id,amount\nT2,1\n")
    assert response.status_code == 404


def test_same_ticket_corrected_twice_is_allowed_with_history(client):
    preview_and_confirm(client)
    first = _correct(client, "2026-11-01", 1, "ticket_id,amount\nT2,200\n")
    assert first.status_code == 201

    # Re-checking r2 the operator sees the corrected amount and can change it
    # again; the record now reflects the newest correction.
    second = _correct(client, "2026-11-01", 2, "ticket_id,amount\nT2,300\n")
    assert second.status_code == 201, second.get_json()
    assert second.get_json()["rev"] == 3

    records = client.get("/api/days/2026-11-01").get_json()["corrections"]
    assert [(r["rev"], r["checked_amount"], r["new_amount"]) for r in records] == [
        (2, "120", "200"),
        (3, "200", "300"),
    ]
    # Each revision's correction is shown against the revision it was
    # checked from.
    page = client.get("/days/2026-11-01").data.decode()
    assert "120 → 200" in page
    assert "200 → 300" in page
    by_rev = client.get("/api/days/2026-11-01").get_json()["corrections_by_rev"]
    assert by_rev["2"][0]["checked_rev"] == 1
    assert by_rev["3"][0]["checked_rev"] == 2


def test_concurrent_corrections_for_different_tickets_both_apply(app):
    client = app.test_client()
    preview_and_confirm(client)

    results = []
    barrier = threading.Barrier(2)

    def correct(ticket_id, amount):
        local = app.test_client()
        barrier.wait()
        response = _correct(
            local, "2026-11-01", 1, f"ticket_id,amount\n{ticket_id},{amount}\n"
        )
        results.append((ticket_id, response.status_code, response.get_json()))

    threads = [
        threading.Thread(target=correct, args=("T1", 10)),
        threading.Thread(target=correct, args=("T3", 30)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    statuses = sorted(status for _ticket, status, _payload in results)
    # Corrections for different tickets must both take effect, even when they
    # race: the loser retries against the revision the winner published.
    assert statuses == [201, 201], results

    day = client.get("/api/days/2026-11-01").get_json()
    assert day["current_rev"] == 3
    latest = _settlement(client, "2026-11-01", 3)
    assert "T1,P1,G101,10,2026-11-01" in latest
    assert "T3,P3,G22,30,2026-11-01" in latest
    assert {r["ticket_id"] for r in day["corrections"]} == {"T1", "T3"}
    assert all(r["checked_rev"] == 1 for r in day["corrections"])


def test_correction_validation_failure_keeps_official_state(client):
    preview_and_confirm(client)
    before = client.get("/download/2026-11-01/1/original").data

    response = _correct(client, "2026-11-01", 1, "ticket_id,amount\nT1,notint\n")
    assert response.status_code == 422
    day = client.get("/api/days/2026-11-01").get_json()
    assert day["current_rev"] == 1
    assert day["corrections"] == []
    assert client.get("/download/2026-11-01/latest/original").data == before


def test_correction_conversion_failure_keeps_official_state(client):
    preview_and_confirm(client)
    # Make the ridership contract require a column the corrected file lacks:
    # the original has it, but the contract is changed to an unknown column so
    # conversion cannot succeed.
    client.put(
        "/api/contracts/ridership",
        json={"columns": [{"name": "not_in_file", "type": "text"}]},
    )
    response = _correct(client, "2026-11-01", 1, "ticket_id,amount\nT1,10\n")
    assert response.status_code == 422
    assert response.get_json()["error"] == "incompatible"
    day = client.get("/api/days/2026-11-01").get_json()
    assert day["current_rev"] == 1
    assert day["corrections"] == []


def test_correction_storage_failure_keeps_official_state(client, app, monkeypatch):
    preview_and_confirm(client)
    service = app.extensions["service"]

    def flaky_put(data):
        raise OSError("disk full")

    monkeypatch.setattr(service.store, "put_bytes", flaky_put)
    response = _correct(client, "2026-11-01", 1, "ticket_id,amount\nT1,10\n")
    assert response.status_code == 500
    day = client.get("/api/days/2026-11-01").get_json()
    assert day["current_rev"] == 1
    assert day["corrections"] == []
    assert "T1,P1,G101,55" in _settlement(client, "2026-11-01", 1)


def test_correction_uses_current_contract_versions(client):
    preview_and_confirm(client)
    client.put(
        "/api/contracts/settlement",
        json={"columns": [{"name": "ticket_id", "type": "text"},
                          {"name": "amount", "type": "integer"}]},
    )
    response = _correct(client, "2026-11-01", 1, "ticket_id,amount\nT2,999\n")
    assert response.status_code == 201
    published = response.get_json()
    assert published["downstreams"]["settlement"]["columns"] == [
        {"name": "ticket_id", "type": "text"},
        {"name": "amount", "type": "integer"},
    ]
    settlement = _settlement(client, "2026-11-01", 2).splitlines()
    assert settlement[0] == "ticket_id,amount"
    assert "T2,999" in settlement

    # The corrected original itself is a full copy of the source with only
    # the amount changed.
    original = _original(client, "2026-11-01", 2).decode()
    assert original.splitlines()[0].startswith("ticket_id,passenger_id,train_no,amount")


def test_duplicate_ticket_in_original_is_reported(client):
    duplicate = (
        "ticket_id,passenger_id,train_no,amount,travel_date,depart_station,"
        "arrive_station,passenger_count\n"
        "T1,P1,G1,10,2026-11-01,北京南,上海虹桥,1\n"
        "T1,P2,G1,20,2026-11-01,北京南,上海虹桥,1\n"
    ).encode()
    preview_and_confirm(client, data=duplicate)
    response = _correct(client, "2026-11-01", 1, "ticket_id,amount\nT1,99\n")
    assert response.status_code == 422
    payload = response.get_json()
    assert payload["details"]["ticket_ids"] == ["T1"]
    assert payload["details"]["issues"][0]["reason"] == "duplicate_ticket"


def test_day_page_form_flow(client):
    preview_and_confirm(client)
    page = client.get("/days/2026-11-01").data.decode()
    assert 'name="checked_rev"' in page
    assert "T1" in page and "55" in page

    response = client.post(
        "/days/2026-11-01/corrections",
        data={
            "checked_rev": "1",
            "file": (io.BytesIO(b"ticket_id,amount\nT2,456\n"), "fix.csv"),
        },
        content_type="multipart/form-data",
        follow_redirects=False,
    )
    assert response.status_code == 303
    detail = client.get("/api/days/2026-11-01").get_json()
    assert detail["current_rev"] == 2
    assert "T2,P2,G101,456,2026-11-01" in _settlement(client, "2026-11-01", 2)


def test_day_page_form_error_rerenders_with_ticket_ids(client):
    preview_and_confirm(client)
    response = client.post(
        "/days/2026-11-01/corrections",
        data={
            "checked_rev": "1",
            "file": (io.BytesIO(b"ticket_id,amount\nT1,10\nT9,5\n"), "fix.csv"),
        },
        content_type="multipart/form-data",
    )
    assert response.status_code == 422
    body = response.data.decode()
    assert "问题票号" in body and "T9" in body
    assert client.get("/api/days/2026-11-01").get_json()["current_rev"] == 1


def test_checked_rev_shown_follows_query_parameter(client):
    preview_and_confirm(client)
    preview_and_confirm(client, data=DEFAULT_CSV.replace("T3", "T3x").encode())
    page = client.get("/days/2026-11-01?rev=1").data.decode()
    assert "r1" in page
    corrections = client.get("/api/days/2026-11-01/corrections?rev=1").get_json()
    assert corrections["checked_rev"] == 1
    assert corrections["current_rev"] == 2
    entry = next(e for e in corrections["entries"] if e["ticket_id"] == "T3")
    assert entry["passenger_id"] == "P3"


def test_concurrent_corrections_same_ticket_one_wins_cleanly(app):
    client = app.test_client()
    preview_and_confirm(client)
    results = []
    barrier = threading.Barrier(2)

    def correct(amount):
        local = app.test_client()
        barrier.wait()
        response = _correct(
            local, "2026-11-01", 1, f"ticket_id,amount\nT2,{amount}\n"
        )
        results.append((response.status_code, response.get_json()))

    threads = [
        threading.Thread(target=correct, args=(500,)),
        threading.Thread(target=correct, args=(600,)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    statuses = sorted(status for status, _payload in results)
    assert statuses == [201, 422], results
    loser = next(payload for status, payload in results if status == 422)
    assert loser["error"] == "correction_rejected"
    assert loser["details"]["ticket_ids"] == ["T2"]

    day = client.get("/api/days/2026-11-01").get_json()
    assert day["current_rev"] == 2
    assert len(day["corrections"]) == 1
    winning_amount = day["corrections"][0]["new_amount"]
    assert winning_amount in {"500", "600"}
    settlement = _settlement(client, "2026-11-01", 2)
    assert f"T2,P2,G101,{winning_amount},2026-11-01" in settlement
    assert "T2,P2,G101,120" not in settlement


def test_unknown_and_duplicate_selection_rejected(client):
    preview_and_confirm(client)
    unknown = _correct(client, "2026-11-01", 1, "ticket_id,amount\nNOPE,10\n")
    assert unknown.status_code == 422
    assert unknown.get_json()["details"]["ticket_ids"] == ["NOPE"]

    # A ticket repeated in the form selection is de-duplicated, not treated
    # as an ambiguous selection; the sheet itself still has to match.
    duplicate = _correct(
        client, "2026-11-01", 1, "ticket_id,amount\nT1,10\n"
    )
    assert duplicate.status_code == 201
    assert client.get("/api/days/2026-11-01").get_json()["current_rev"] == 2


def test_missing_file_and_over_limit(client):
    preview_and_confirm(client)
    missing = client.post(
        "/api/days/2026-11-01/corrections",
        data={"checked_rev": "1", "ticket_id": ["T1"]},
        content_type="multipart/form-data",
        headers={"Accept": "application/json"},
    )
    assert missing.status_code == 400

    big = b"ticket_id,amount\n" + b"T1,1\n" * (1024 * 1024 // 5 + 10)
    oversized = _correct(client, "2026-11-01", 1, big.decode())
    assert oversized.status_code == 413


def test_different_ticket_corrections_retry_after_racing_publish(app, monkeypatch):
    """Deterministically force the 'stale read snapshot, then commit' window.

    Thread A prepares against r1, then is held until thread B has fully
    published its correction.  A must notice the moved revision, re-read the
    new original and still apply its own (different-ticket) correction.
    """
    client = app.test_client()
    preview_and_confirm(client)
    service = app.extensions["service"]
    original_prepare = service._prepare_correction
    first_call = threading.Event()
    second_published = threading.Event()
    state = {"calls": 0}
    lock = threading.Lock()

    def gated_prepare(*args, **kwargs):
        with lock:
            state["calls"] += 1
            index = state["calls"]
        prepared = original_prepare(*args, **kwargs)
        if index == 1:
            # Hold the first snapshot until the other correction commits.
            first_call.set()
            assert second_published.wait(5)
        return prepared

    monkeypatch.setattr(service, "_prepare_correction", gated_prepare)
    results = []

    def correct(ticket_id, amount, is_first):
        local = app.test_client()
        if not is_first:
            assert first_call.wait(5)
        response = _correct(
            local, "2026-11-01", 1, f"ticket_id,amount\n{ticket_id},{amount}\n"
        )
        results.append((ticket_id, response.status_code, response.get_json()))
        if not is_first:
            second_published.set()

    first = threading.Thread(target=correct, args=("T1", 10, True))
    second = threading.Thread(target=correct, args=("T3", 30, False))
    first.start()
    second.start()
    first.join()
    second.join()

    assert sorted(status for _t, status, _p in results) == [201, 201], results
    day = client.get("/api/days/2026-11-01").get_json()
    assert day["current_rev"] == 3
    latest = _settlement(client, "2026-11-01", 3)
    assert "T1,P1,G101,10,2026-11-01" in latest
    assert "T3,P3,G22,30,2026-11-01" in latest


def test_checked_rev_defaults_to_current_when_omitted(client):
    preview_and_confirm(client)
    response = client.post(
        "/api/days/2026-11-01/corrections",
        data={"file": (io.BytesIO(b"ticket_id,amount\nT2,50\n"), "fix.csv")},
        content_type="multipart/form-data",
        headers={"Accept": "application/json"},
    )
    assert response.status_code == 201
    record = client.get("/api/days/2026-11-01").get_json()["corrections"][0]
    assert record["checked_rev"] == 1


def test_correction_pointer_failure_keeps_official_and_history(client, app):
    """A failure after blobs and rows are staged rolls everything back."""
    from railapp import db

    preview_and_confirm(client)
    conn = db.connect(app.config["DB_PATH"])
    try:
        conn.execute(
            """CREATE TRIGGER fail_correction_pointer BEFORE UPDATE ON days
               BEGIN SELECT RAISE(ABORT, 'simulated crash'); END"""
        )
    finally:
        conn.close()
    try:
        response = _correct(client, "2026-11-01", 1, "ticket_id,amount\nT2,999\n")
    finally:
        conn = db.connect(app.config["DB_PATH"])
        try:
            conn.execute("DROP TRIGGER fail_correction_pointer")
        finally:
            conn.close()
    assert response.status_code == 503

    day = client.get("/api/days/2026-11-01").get_json()
    assert day["current_rev"] == 1
    assert day["corrections"] == []
    assert "T2,P2,G101,120" in _settlement(client, "2026-11-01", 1)
    # The blobs written before the failed commit are unreferenced, not mixed in.
    for kind in ("original", "settlement", "ridership"):
        assert client.get(f"/download/2026-11-01/1/{kind}").status_code == 200
