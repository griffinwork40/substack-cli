"""Tests for the 2026-12-04 export job shape fix and reauthentication hint.

Covers:
- Real job shape (stage/url) recognised by poll_csv_export
- Legacy job shape (status/download_url) still recognised
- Stale finished job excluded by exclude_ids guard
- Relative URL download resolved against the publication host
- Cross-host redirect followed WITHOUT Substack cookies
- reauthentication_required 403 produces the sign-back-in hint
- Ordinary 403 produces the cookie-expiry hint (unchanged behaviour)

No real network calls — all HTTP is mocked with respx.
"""
import json

import httpx
import pytest
import respx

from substack_cli.auth import _REAUTH_TYPE
from substack_cli.client import SubstackApiError, SubstackClient
from substack_cli.read import (
    _job_download_url,
    _job_is_finished,
    _normalise_job_list,
    download_csv,
    poll_csv_export,
)

# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------

PUB_URL = "https://charliepgarcia.substack.com"
FAKE_COOKIES = "connect.sid=s%3Afaketoken1234567890abcdef"


def _client() -> SubstackClient:
    return SubstackClient(cookies=FAKE_COOKIES, publication_url=PUB_URL)


# ---------------------------------------------------------------------------
# Unit: _job_is_finished
# ---------------------------------------------------------------------------


def test_job_is_finished_real_shape():
    """Real shape: stage='Finished' + url -> finished."""
    job = {
        "id": "DMiwEgzvTFClI63ChQAxMQ",
        "stage": "Finished",
        "url": "/api/v1/publication_export/DMiwEgzvTFClI63ChQAxMQ/file",
        "created_at": "2026-11-30T01:27:49.769Z",
    }
    assert _job_is_finished(job) is True


def test_job_is_finished_real_shape_case_insensitive():
    """stage comparison is case-insensitive."""
    assert _job_is_finished({"stage": "FINISHED", "url": "/some/path"}) is True
    assert _job_is_finished({"stage": "finished", "url": "/some/path"}) is True


def test_job_is_finished_real_shape_missing_url():
    """stage='Finished' without url -> not finished."""
    assert _job_is_finished({"stage": "Finished"}) is False


def test_job_is_finished_legacy_shape():
    """Legacy shape: status='complete' + download_url -> finished."""
    assert _job_is_finished(
        {"id": 1, "status": "complete", "download_url": "https://s3.example.com/f.csv"}
    ) is True


def test_job_is_finished_legacy_shape_missing_download_url():
    """status='complete' without download_url -> not finished."""
    assert _job_is_finished({"status": "complete"}) is False


def test_job_is_finished_pending():
    assert _job_is_finished({"stage": "pending"}) is False
    assert _job_is_finished({"status": "pending"}) is False


# ---------------------------------------------------------------------------
# Unit: _job_download_url
# ---------------------------------------------------------------------------


def test_job_download_url_prefers_url_field():
    job = {"url": "/api/v1/publication_export/abc/file", "download_url": "https://old.example.com/x.csv"}
    assert _job_download_url(job) == "/api/v1/publication_export/abc/file"


def test_job_download_url_falls_back_to_download_url():
    job = {"download_url": "https://s3.example.com/x.csv"}
    assert _job_download_url(job) == "https://s3.example.com/x.csv"


def test_job_download_url_empty_when_absent():
    assert _job_download_url({}) == ""


# ---------------------------------------------------------------------------
# poll_csv_export — real job shape
# ---------------------------------------------------------------------------


@respx.mock
def test_poll_csv_export_recognises_real_shape():
    """poll_csv_export returns a job with stage='Finished' and url."""
    real_job = {
        "id": "DMiwEgzvTFClI63ChQAxMQ",
        "publication_id": "6474466",
        "created_at": "2026-11-30T01:27:49.769Z",
        "finished_at": "2026-11-30T01:32:23.892Z",
        "url": "/api/v1/publication_export/DMiwEgzvTFClI63ChQAxMQ/file",
        "stage": "Finished",
        "included_data": "['email_stats']",
    }
    respx.get(f"{PUB_URL}/api/v1/publication_export").mock(
        return_value=httpx.Response(200, json=[real_job])
    )
    client = _client()
    result = poll_csv_export(client, timeout_s=10.0)
    assert result["stage"] == "Finished"
    assert result["url"] == "/api/v1/publication_export/DMiwEgzvTFClI63ChQAxMQ/file"


@respx.mock
def test_poll_csv_export_legacy_shape_still_works():
    """Legacy status/download_url shape still recognised."""
    legacy_job = {"id": 1, "status": "complete", "download_url": "https://s3.example.com/x.csv"}
    respx.get(f"{PUB_URL}/api/v1/publication_export").mock(
        return_value=httpx.Response(200, json=[legacy_job])
    )
    client = _client()
    result = poll_csv_export(client, timeout_s=10.0)
    assert result["status"] == "complete"
    assert result["download_url"] == "https://s3.example.com/x.csv"


# ---------------------------------------------------------------------------
# poll_csv_export — stale-job guard
# ---------------------------------------------------------------------------


@respx.mock
def test_poll_csv_export_ignores_stale_finished_job(monkeypatch):
    """A finished job whose id is in exclude_ids must NOT be returned.
    The poll should time out (raising SubstackApiError) rather than returning
    the stale job.
    """
    stale_job = {
        "id": "OLD_JOB_ID",
        "stage": "Finished",
        "url": "/api/v1/publication_export/OLD_JOB_ID/file",
        "created_at": "2026-11-01T00:00:00.000Z",
    }
    respx.get(f"{PUB_URL}/api/v1/publication_export").mock(
        return_value=httpx.Response(200, json=[stale_job])
    )

    import substack_cli.read as read_module
    monkeypatch.setattr(read_module.time, "sleep", lambda *_: None)
    # Make time.time() advance past deadline quickly.
    original_time = read_module.time.time
    call_count = {"n": 0}

    def _fast_time():
        call_count["n"] += 1
        return original_time() + (9999 if call_count["n"] > 3 else 0)

    monkeypatch.setattr(read_module.time, "time", _fast_time)

    client = _client()
    with pytest.raises(SubstackApiError) as exc_info:
        poll_csv_export(
            client,
            timeout_s=1.0,
            exclude_ids={"OLD_JOB_ID"},
        )
    msg = str(exc_info.value).lower()
    assert "did not complete" in msg or "timeout" in msg


@respx.mock
def test_poll_csv_export_new_job_not_filtered_by_stale_guard():
    """A job whose id is NOT in exclude_ids is returned normally."""
    new_job = {
        "id": "NEW_JOB_ID",
        "stage": "Finished",
        "url": "/api/v1/publication_export/NEW_JOB_ID/file",
        "created_at": "2026-12-04T00:00:00.000Z",
    }
    respx.get(f"{PUB_URL}/api/v1/publication_export").mock(
        return_value=httpx.Response(200, json=[new_job])
    )
    client = _client()
    result = poll_csv_export(
        client,
        timeout_s=10.0,
        exclude_ids={"SOME_OTHER_ID"},
    )
    assert result["id"] == "NEW_JOB_ID"


@respx.mock
def test_poll_csv_export_picks_most_recent_by_created_at():
    """When multiple new finished jobs exist, the one with the latest
    created_at is returned (not sorted by id as integers)."""
    older = {
        "id": "JOB_A",
        "stage": "Finished",
        "url": "/api/v1/publication_export/JOB_A/file",
        "created_at": "2026-12-01T00:00:00.000Z",
    }
    newer = {
        "id": "JOB_B",
        "stage": "Finished",
        "url": "/api/v1/publication_export/JOB_B/file",
        "created_at": "2026-12-04T00:00:00.000Z",
    }
    respx.get(f"{PUB_URL}/api/v1/publication_export").mock(
        return_value=httpx.Response(200, json=[older, newer])
    )
    client = _client()
    result = poll_csv_export(client, timeout_s=10.0)
    assert result["id"] == "JOB_B"


# ---------------------------------------------------------------------------
# download_csv — relative URL
# ---------------------------------------------------------------------------


@respx.mock
def test_download_csv_resolves_relative_url():
    """A relative `url` path is resolved against the publication host."""
    relative_path = "/api/v1/publication_export/DMiwEgzvTFClI63ChQAxMQ/file"
    csv_content = b"email,name\nalice@example.com,Alice\n"
    respx.get(f"{PUB_URL}{relative_path}").mock(
        return_value=httpx.Response(200, content=csv_content, headers={"content-type": "text/csv"})
    )
    client = _client()
    result = download_csv(client, relative_path)
    assert result == csv_content


@respx.mock
def test_download_csv_absolute_same_host_works():
    """An absolute URL on the publication host is fetched with cookies."""
    csv_content = b"email\ntest@example.com\n"
    respx.get(f"{PUB_URL}/api/v1/publication_export/XYZ/file").mock(
        return_value=httpx.Response(200, content=csv_content, headers={"content-type": "text/csv"})
    )
    client = _client()
    result = download_csv(client, f"{PUB_URL}/api/v1/publication_export/XYZ/file")
    assert result == csv_content


@respx.mock
def test_download_csv_cross_host_absolute_url_no_cookies():
    """An absolute URL on a DIFFERENT host (e.g. S3) is fetched without
    Substack cookies.  We verify that the cookie header is NOT sent."""
    csv_content = b"email\nbob@example.com\n"
    s3_route = respx.get("https://storage.example.com/exports/file.csv").mock(
        return_value=httpx.Response(200, content=csv_content, headers={"content-type": "text/csv"})
    )
    client = _client()
    result = download_csv(client, "https://storage.example.com/exports/file.csv")
    assert result == csv_content
    assert s3_route.called
    # Verify no Cookie header was sent to the third-party host.
    sent_headers = dict(s3_route.calls[0].request.headers)
    assert "cookie" not in {k.lower() for k in sent_headers}


# ---------------------------------------------------------------------------
# reauthentication_required hint
# ---------------------------------------------------------------------------


@respx.mock
def test_raise_for_status_reauthentication_required_gives_signin_hint():
    """HTTP 403 with type=reauthentication_required -> sign-back-in message."""
    reauth_body = {
        "error": "For your security, please sign out and sign back in to do this.",
        "type": _REAUTH_TYPE,
    }
    respx.get(f"{PUB_URL}/api/v1/publication_export/SOME_ID/file").mock(
        return_value=httpx.Response(403, json=reauth_body)
    )
    client = _client()
    with pytest.raises(SubstackApiError) as exc_info:
        client.download(f"{PUB_URL}/api/v1/publication_export/SOME_ID/file")
    msg = str(exc_info.value)
    assert "sign" in msg.lower()
    assert "browser" in msg.lower()
    # Must NOT say cookies expired
    assert "expired" not in msg.lower()


@respx.mock
def test_raise_for_status_ordinary_403_gives_expiry_hint():
    """Ordinary 403 (no reauthentication_required type) -> cookie-expiry hint."""
    respx.get(f"{PUB_URL}/api/v1/some-endpoint").mock(
        return_value=httpx.Response(403, json={"error": "Forbidden"})
    )
    client = _client()
    with pytest.raises(SubstackApiError) as exc_info:
        client.get("/api/v1/some-endpoint")
    msg = str(exc_info.value)
    assert "403" in msg
    # The generic hint mentions expiry / invalidated
    assert "expired" in msg.lower() or "invalidated" in msg.lower()
    # Must NOT say sign back in (that's only for reauth)
    assert "sign out" not in msg.lower()


@respx.mock
def test_raise_for_status_non_json_403_gives_expiry_hint():
    """A 403 with non-JSON body falls back gracefully to the generic hint."""
    respx.get(f"{PUB_URL}/api/v1/some-endpoint").mock(
        return_value=httpx.Response(403, text="Forbidden")
    )
    client = _client()
    with pytest.raises(SubstackApiError) as exc_info:
        client.get("/api/v1/some-endpoint")
    msg = str(exc_info.value)
    assert "403" in msg
    assert "expired" in msg.lower() or "invalidated" in msg.lower()


# ---------------------------------------------------------------------------
# poll_csv_export — job_id pin
# ---------------------------------------------------------------------------


@respx.mock
def test_poll_csv_export_job_id_pins_to_that_job():
    """With job_id set, another finished job is ignored even if newer."""
    respx.get(f"{PUB_URL}/api/v1/publication_export").mock(
        return_value=httpx.Response(200, json=[
            {"id": "OTHER", "stage": "Finished", "created_at": "2026-12-05T00:00:00.000Z",
             "url": "/api/v1/publication_export/OTHER/file"},
            {"id": "MINE", "stage": "Finished", "created_at": "2026-12-04T00:00:00.000Z",
             "url": "/api/v1/publication_export/MINE/file"},
        ])
    )
    result = poll_csv_export(_client(), timeout_s=10.0, job_id="MINE")
    assert result["id"] == "MINE"


# ---------------------------------------------------------------------------
# download — redirects are followed by hand, cookies stay on the publication
# ---------------------------------------------------------------------------

FILE_PATH = "/api/v1/publication_export/NEWJOB/file"
STORAGE_URL = "https://storage.example.com/exports/new.csv?X-Signature=SECRETSIG"


def _has_cookie(call) -> bool:
    return "cookie" in {k.lower() for k in call.request.headers.keys()}


@respx.mock
def test_download_follows_cross_host_redirect_without_cookies(no_sleep):
    """The file endpoint redirects to storage: the cookie is sent to the
    publication, and NOT to the storage host."""
    csv_content = b"email\nnew@example.com\n"
    pub_route = respx.get(f"{PUB_URL}{FILE_PATH}").mock(
        return_value=httpx.Response(302, headers={"location": STORAGE_URL})
    )
    storage_route = respx.get(url__startswith="https://storage.example.com/").mock(
        return_value=httpx.Response(200, content=csv_content)
    )
    assert download_csv(_client(), FILE_PATH) == csv_content
    assert pub_route.call_count == 1 and storage_route.call_count == 1
    assert _has_cookie(pub_route.calls[0])
    assert not _has_cookie(storage_route.calls[0])


@respx.mock
def test_download_follows_same_host_relative_redirect_with_cookies(no_sleep):
    """A relative redirect on the publication keeps the cookie."""
    csv_content = b"email\nsame@example.com\n"
    respx.get(f"{PUB_URL}{FILE_PATH}").mock(
        return_value=httpx.Response(307, headers={"location": "/files/real.csv"})
    )
    final = respx.get(f"{PUB_URL}/files/real.csv").mock(
        return_value=httpx.Response(200, content=csv_content)
    )
    assert download_csv(_client(), FILE_PATH) == csv_content
    assert _has_cookie(final.calls[0])


@respx.mock
def test_download_does_not_send_cookies_over_plain_http(no_sleep):
    """A redirect that downgrades to http:// on the same host gets no cookie."""
    insecure = PUB_URL.replace("https://", "http://") + "/files/real.csv"
    respx.get(f"{PUB_URL}{FILE_PATH}").mock(
        return_value=httpx.Response(302, headers={"location": insecure})
    )
    final = respx.get(insecure).mock(return_value=httpx.Response(200, content=b"x"))
    assert download_csv(_client(), FILE_PATH) == b"x"
    assert not _has_cookie(final.calls[0])


@respx.mock
def test_download_gives_up_on_a_redirect_loop(no_sleep):
    respx.get(f"{PUB_URL}{FILE_PATH}").mock(
        return_value=httpx.Response(302, headers={"location": FILE_PATH})
    )
    with pytest.raises(SubstackApiError, match="redirects"):
        download_csv(_client(), FILE_PATH)


@respx.mock
def test_download_error_does_not_leak_presigned_query(no_sleep):
    """A transport error on the storage host must not print the signed query."""
    respx.get(url__startswith="https://storage.example.com/").mock(
        side_effect=httpx.ConnectError(f"cannot reach {STORAGE_URL}")
    )
    with pytest.raises(SubstackApiError) as excinfo:
        download_csv(_client(), STORAGE_URL)
    assert "SECRETSIG" not in str(excinfo.value)


# ---------------------------------------------------------------------------
# `subscribers export` end to end against the real job shape
# ---------------------------------------------------------------------------

OLD_JOB = {
    "id": "DMiwEgzvTFClI63ChQAxMQ", "publication_id": "6474466",
    "created_at": "2026-11-30T01:27:49.769Z", "finished_at": "2026-11-30T01:32:23.892Z",
    "url": "/api/v1/publication_export/DMiwEgzvTFClI63ChQAxMQ/file",
    "stage": "Finished", "included_data": "['email_stats']",
}
NEW_JOB = {
    "id": "NEWJOB", "publication_id": "6474466",
    "created_at": "2026-12-04T20:00:00.000Z", "finished_at": "2026-12-04T20:03:00.000Z",
    "url": FILE_PATH, "stage": "Finished", "included_data": "['email_stats']",
}


@respx.mock
def test_export_cmd_real_shape_skips_stale_job_and_downloads_new_one(
    authed_env, cli_runner, no_sleep
):
    """An older finished job is already listed. The command must wait for the
    job it started and download that one, never the old file."""
    new_csv = b"email\nfresh@example.com\n"
    respx.post(f"{PUB_URL}/api/v1/publication_export").mock(
        return_value=httpx.Response(200, json={})  # trigger response names no job
    )
    respx.get(f"{PUB_URL}/api/v1/publication_export").mock(
        side_effect=[
            httpx.Response(200, json=[OLD_JOB]),                       # snapshot
            httpx.Response(200, json=[OLD_JOB]),                       # poll: not listed yet
            httpx.Response(200, json=[dict(NEW_JOB, stage="Running", url=None), OLD_JOB]),
            httpx.Response(200, json=[NEW_JOB, OLD_JOB]),              # poll: finished
        ]
    )
    old_file = respx.get(f"{PUB_URL}{OLD_JOB['url']}").mock(
        return_value=httpx.Response(200, content=b"email\nstale@example.com\n")
    )
    respx.get(f"{PUB_URL}{FILE_PATH}").mock(return_value=httpx.Response(200, content=new_csv))

    from substack_cli.app import app
    result = cli_runner.invoke(app, ["subscribers", "export"])
    assert result.exit_code == 0, result.output
    assert b"fresh@example.com" in result.stdout_bytes
    assert b"stale@example.com" not in result.stdout_bytes
    assert not old_file.called


@respx.mock
def test_export_cmd_does_not_trigger_when_snapshot_fails(authed_env, cli_runner, no_sleep):
    """If the job list cannot be read first, nothing is started on the account."""
    respx.get(f"{PUB_URL}/api/v1/publication_export").mock(
        return_value=httpx.Response(403, json={
            "error": "For your security, please sign out and sign back in to do this.",
            "type": _REAUTH_TYPE,
        })
    )
    trigger = respx.post(f"{PUB_URL}/api/v1/publication_export").mock(
        return_value=httpx.Response(200, json={})
    )
    from substack_cli.app import app
    result = cli_runner.invoke(app, ["subscribers", "export"])
    assert result.exit_code == 1
    assert not trigger.called
    assert "fresh sign-in" in result.output


# ---------------------------------------------------------------------------
# poll_csv_export — id-less job guard (Item 1 fix)
# ---------------------------------------------------------------------------


@respx.mock
def test_poll_csv_export_idless_finished_job_excluded_when_guard_active(monkeypatch):
    """An id-less finished job must NOT be returned when a guard is active.

    This is the exact scenario the fix addresses: `None not in exclude_ids`
    is True for any set, so before the fix an id-less job would leak through
    the stale-job filter and be returned as the new export.

    The poll should time out (raising SubstackApiError) rather than returning
    the id-less job, and the timeout message should mention the ignored job.
    """
    idless_finished_job = {
        # No "id" key — shape seen on some API responses
        "stage": "Finished",
        "url": "/api/v1/publication_export/IDLESS/file",
        "created_at": "2026-11-01T00:00:00.000Z",
    }
    respx.get(f"{PUB_URL}/api/v1/publication_export").mock(
        return_value=httpx.Response(200, json=[idless_finished_job])
    )

    import substack_cli.read as read_module
    monkeypatch.setattr(read_module.time, "sleep", lambda *_: None)
    call_count = {"n": 0}
    original_time = read_module.time.time

    def _fast_time():
        call_count["n"] += 1
        return original_time() + (9999 if call_count["n"] > 3 else 0)

    monkeypatch.setattr(read_module.time, "time", _fast_time)

    client = _client()
    with pytest.raises(SubstackApiError) as exc_info:
        poll_csv_export(
            client,
            timeout_s=1.0,
            exclude_ids={"SOME_REAL_OLD_ID"},  # guard active (non-empty set)
        )
    msg = str(exc_info.value)
    # Must time out, not return the id-less job
    assert "did not complete" in msg.lower() or "timeout" in msg.lower()
    # Timeout message must mention the ignored id-less job
    assert "ignored" in msg.lower() and "no id" in msg.lower()


@respx.mock
def test_poll_csv_export_idless_finished_job_excluded_empty_exclude_ids(monkeypatch):
    """An id-less finished job is also excluded when exclude_ids is an EMPTY
    set (guard is active because exclude_ids is not None, even though it
    contains no ids — this is the normal case when no jobs existed before
    the trigger).
    """
    idless_finished_job = {
        "stage": "Finished",
        "url": "/api/v1/publication_export/IDLESS/file",
        "created_at": "2026-11-01T00:00:00.000Z",
    }
    respx.get(f"{PUB_URL}/api/v1/publication_export").mock(
        return_value=httpx.Response(200, json=[idless_finished_job])
    )

    import substack_cli.read as read_module
    monkeypatch.setattr(read_module.time, "sleep", lambda *_: None)
    call_count = {"n": 0}
    original_time = read_module.time.time

    def _fast_time():
        call_count["n"] += 1
        return original_time() + (9999 if call_count["n"] > 3 else 0)

    monkeypatch.setattr(read_module.time, "time", _fast_time)

    client = _client()
    with pytest.raises(SubstackApiError) as exc_info:
        poll_csv_export(
            client,
            timeout_s=1.0,
            exclude_ids=set(),  # guard active: not None, but empty
        )
    msg = str(exc_info.value)
    assert "did not complete" in msg.lower() or "timeout" in msg.lower()
    assert "ignored" in msg.lower() and "no id" in msg.lower()


@respx.mock
def test_poll_csv_export_idless_job_returned_when_no_guard():
    """When no guard is active (exclude_ids=None, job_id=None), an id-less
    finished job IS returned — legacy / bare-list behaviour preserved.
    """
    idless_finished_job = {
        "stage": "Finished",
        "url": "/api/v1/publication_export/IDLESS/file",
        "created_at": "2026-11-01T00:00:00.000Z",
    }
    respx.get(f"{PUB_URL}/api/v1/publication_export").mock(
        return_value=httpx.Response(200, json=[idless_finished_job])
    )
    client = _client()
    # No exclude_ids, no job_id — guard NOT active
    result = poll_csv_export(client, timeout_s=10.0)
    assert result["stage"] == "Finished"
    assert result.get("id") is None


@respx.mock
def test_export_cmd_ignores_idless_stale_job_end_to_end(authed_env, cli_runner, no_sleep):
    """The command path for the id-less case: an old finished job that the API
    lists WITHOUT an id is in the pre-trigger snapshot and in every poll
    response. It must never be downloaded; the job the command started is."""
    idless_old = {k: v for k, v in OLD_JOB.items() if k != "id"}
    idless_old["url"] = "/api/v1/publication_export/OLDNOID/file"
    new_csv = b"email\nfresh@example.com\n"
    respx.post(f"{PUB_URL}/api/v1/publication_export").mock(
        return_value=httpx.Response(200, json={})
    )
    respx.get(f"{PUB_URL}/api/v1/publication_export").mock(
        side_effect=[
            httpx.Response(200, json=[idless_old]),            # snapshot
            httpx.Response(200, json=[idless_old]),            # poll: new job not listed yet
            httpx.Response(200, json=[NEW_JOB, idless_old]),   # poll: new job finished
        ]
    )
    old_file = respx.get(f"{PUB_URL}{idless_old['url']}").mock(
        return_value=httpx.Response(200, content=b"email\nstale@example.com\n")
    )
    respx.get(f"{PUB_URL}{FILE_PATH}").mock(return_value=httpx.Response(200, content=new_csv))

    from substack_cli.app import app
    result = cli_runner.invoke(app, ["subscribers", "export"])
    assert result.exit_code == 0, result.output
    assert b"fresh@example.com" in result.stdout_bytes
    assert b"stale@example.com" not in result.stdout_bytes
    assert not old_file.called
