"""Tests for the myAir client: Okta login, GraphQL calls, and record shaping."""

import datetime as dt
import json
import time

import httpx
import jwt
import pytest
import respx

import myair_client
from myair_client import MyAirAuthError, MyAirClient, MyAirError

AUTHN = f"{myair_client.OKTA_URL}/api/v1/authn"
AUTHORIZE = f"{myair_client.OKTA_URL}/oauth2/{myair_client.AUTH_SERVER_ID}/v1/authorize"
TOKEN = f"{myair_client.OKTA_URL}/oauth2/{myair_client.AUTH_SERVER_ID}/v1/token"
GRAPHQL = myair_client.GRAPHQL_URL


def _token(claims: dict) -> str:
    return jwt.encode(claims, "test-signing-key-at-least-32-bytes-long", algorithm="HS256")


def _tokens(access_exp_offset: int = 3600) -> dict:
    now = int(time.time())
    return {
        "access_token": _token({"iat": now, "exp": now + access_exp_offset}),
        "id_token": _token({"myAirCountryId": "US"}),
    }


def _mock_login(router: respx.MockRouter, tokens: dict | None = None) -> None:
    router.post(AUTHN).respond(200, json={"status": "SUCCESS", "sessionToken": "sess"})
    router.get(AUTHORIZE).respond(
        302, headers={"location": "https://myair.resmed.com#code=abc&state=myair-mcp"}
    )
    router.post(TOKEN).respond(200, json=tokens or _tokens())


def _sleep_body(items: list[dict]) -> dict:
    return {"data": {"getPatientWrapper": {"sleepRecords": {"items": items}}}}


def _raw_record(date: str, usage: int = 420) -> dict:
    return {
        "startDate": date,
        "totalUsage": usage,
        "sleepScore": 100,
        "usageScore": 70,
        "ahiScore": 5,
        "maskScore": 5,
        "leakScore": 20,
        "ahi": 0.4,
        "apneaIndex": 0.3,
        "hypopneaIndex": 0.1,
        "maskPairCount": 1,
        "leakPercentile": 13.2,
    }


@pytest.fixture
def client() -> MyAirClient:
    return MyAirClient(username="user@example.com", password="pw")


@respx.mock
async def test_login_then_query_sends_required_headers(client):
    _mock_login(respx)
    gql = respx.post(GRAPHQL).respond(200, json=_sleep_body([]))

    await client.get_sleep_records(dt.date(2026, 11, 1), dt.date(2026, 11, 24))

    headers = gql.calls.last.request.headers
    assert headers["x-api-key"] == myair_client.APPSYNC_API_KEY
    assert headers["rmdcountry"] == "US"
    assert headers["Authorization"].startswith("Bearer ")
    sent = json.loads(gql.calls.last.request.content)
    assert sent["operationName"] == "GetPatientSleepRecords"
    assert 'startMonth: "2026-11-01"' in sent["query"]


@respx.mock
async def test_token_is_reused_across_queries(client):
    _mock_login(respx)
    respx.post(GRAPHQL).respond(200, json=_sleep_body([]))

    await client.get_sleep_records(dt.date(2026, 11, 1), dt.date(2026, 11, 24))
    await client.get_sleep_records(dt.date(2026, 11, 1), dt.date(2026, 11, 24))

    assert respx.routes[0].call_count == 1


@respx.mock
async def test_expired_token_triggers_new_login(client):
    _mock_login(respx, tokens=_tokens(access_exp_offset=30))
    respx.post(GRAPHQL).respond(200, json=_sleep_body([]))

    await client.get_sleep_records(dt.date(2026, 11, 1), dt.date(2026, 11, 24))
    await client.get_sleep_records(dt.date(2026, 11, 1), dt.date(2026, 11, 24))

    assert respx.routes[0].call_count == 2


@respx.mock
async def test_mfa_required_raises_auth_error(client):
    respx.post(AUTHN).respond(200, json={"status": "MFA_REQUIRED", "stateToken": "st"})

    with pytest.raises(MyAirAuthError, match="MFA"):
        await client.get_devices()


@respx.mock
async def test_bad_password_raises_auth_error(client):
    respx.post(AUTHN).respond(401, json={"errorSummary": "Authentication failed"})

    with pytest.raises(MyAirAuthError, match="Authentication failed"):
        await client.get_devices()


@respx.mock
async def test_missing_authorization_code_raises(client):
    respx.post(AUTHN).respond(200, json={"status": "SUCCESS", "sessionToken": "sess"})
    respx.get(AUTHORIZE).respond(
        302, headers={"location": "https://myair.resmed.com#error=login_required"}
    )

    with pytest.raises(MyAirAuthError, match="authorization code"):
        await client.get_devices()


@respx.mock
async def test_unauthorized_graphql_relogs_once_then_succeeds(client):
    _mock_login(respx)
    unauthorized = {"errors": [{"message": "no", "errorInfo": {"errorType": "unauthorized"}}]}
    respx.post(GRAPHQL).mock(
        side_effect=[
            httpx.Response(200, json=unauthorized),
            httpx.Response(200, json=_sleep_body([_raw_record("2026-11-23")])),
        ]
    )

    records = await client.get_sleep_records(dt.date(2026, 11, 1), dt.date(2026, 11, 24))

    assert len(records) == 1
    assert respx.routes[0].call_count == 2


@respx.mock
async def test_persistent_unauthorized_raises_without_looping(client):
    _mock_login(respx)
    gql = respx.post(GRAPHQL).respond(401, json={"errors": [{"message": "Unauthorized"}]})

    with pytest.raises(MyAirAuthError):
        await client.get_devices()
    assert gql.call_count == 2
    assert respx.routes[0].call_count == 2


@respx.mock
async def test_graphql_errors_raise(client):
    _mock_login(respx)
    respx.post(GRAPHQL).respond(200, json={"errors": [{"message": "boom"}]})

    with pytest.raises(MyAirError, match="boom"):
        await client.get_devices()


@respx.mock
async def test_sleep_records_filtered_to_window_and_sorted_newest_first(client):
    _mock_login(respx)
    items = [
        _raw_record("2026-11-01"),
        _raw_record("2026-11-23"),
        _raw_record("2026-11-10", usage=0),
        _raw_record("2026-11-25"),
    ]
    respx.post(GRAPHQL).respond(200, json=_sleep_body(items))

    records = await client.get_sleep_records(dt.date(2026, 11, 10), dt.date(2026, 11, 24))

    assert [r["date"] for r in records] == ["2026-11-23", "2026-11-10"]
    assert records[1]["usage_minutes"] == 0
    assert records[0] == {
        "date": "2026-11-23",
        "usage_minutes": 420,
        "ahi": 0.4,
        "apnea_index": 0.3,
        "hypopnea_index": 0.1,
        "leak_95th_l_per_min": 13.2,
        "mask_on_off_count": 1,
        "myair_score": 100,
        "usage_score": 70,
        "ahi_score": 5,
        "mask_score": 5,
        "leak_score": 20,
    }


@respx.mock
async def test_null_sleep_items_returns_empty_list(client):
    _mock_login(respx)
    respx.post(GRAPHQL).respond(
        200, json={"data": {"getPatientWrapper": {"sleepRecords": {"items": None}}}}
    )

    assert await client.get_sleep_records(dt.date(2026, 11, 1), dt.date(2026, 11, 24)) == []


@respx.mock
async def test_get_devices_normalizes_fields(client):
    _mock_login(respx)
    respx.post(GRAPHQL).respond(
        200,
        json={
            "data": {
                "getPatientWrapper": {
                    "masks": [{"maskCode": "F30"}, {"maskCode": ""}],
                    "fgDevices": [
                        {
                            "serialNumber": "SN1",
                            "localizedName": "AirSense 11 AutoSet",
                            "deviceSeries": "air11",
                            "deviceFamily": "airSense",
                            "lastSleepDataReportTime": "2026-11-24T13:55:38.000+00:00",
                            "fgDeviceManufacturerName": "ResMed",
                        }
                    ],
                }
            }
        },
    )

    result = await client.get_devices()

    assert result["masks"] == ["F30"]
    assert result["devices"][0]["name"] == "AirSense 11 AutoSet"
    assert result["devices"][0]["last_sleep_data_report_time"] == "2026-11-24T13:55:38.000+00:00"


@respx.mock
async def test_sleep_records_query_requests_index_fields(client):
    _mock_login(respx)
    gql = respx.post(GRAPHQL).respond(200, json=_sleep_body([]))

    await client.get_sleep_records(dt.date(2026, 11, 1), dt.date(2026, 11, 24))

    assert "apneaIndex hypopneaIndex" in json.loads(gql.calls.last.request.content)["query"]


def _timeline(date: str, respiratory=None, status=None, hours: float = 8.8166666667) -> dict:
    return {
        "date": date,
        "ahi": 0.2,
        "totalUsageHours": hours,
        "totalSecondsInApnea": 20,
        "respiratoryEvents": respiratory,
        "therapyStatusEvents": status,
    }


# Shapes copied from the real 2026-11-27 night, including a `rera` with only an endDate.
NIGHT_RESPIRATORY = [
    {
        "startDate": "2026-11-28T05:02:05.292-08:00",
        "endDate": "2026-11-28T05:02:15.292-08:00",
        "durationSeconds": 10,
        "eventType": "centralApnea",
    },
    {
        "startDate": None,
        "endDate": "2026-11-28T02:42:01.496-08:00",
        "durationSeconds": None,
        "eventType": "rera",
    },
]
NIGHT_STATUS = [
    {"date": "2026-11-28T06:52:24.449-08:00", "eventType": "therapyStop"},
    {"date": "2026-11-27T22:03:21.773-08:00", "eventType": "therapyStart"},
]


def _timeline_body(days: list) -> dict:
    return {"data": {"getPatientWrapper": {"dailyTherapyData": days}}}


@respx.mock
async def test_timeline_sends_date_variables(client):
    _mock_login(respx)
    gql = respx.post(GRAPHQL).respond(200, json=_timeline_body([]))

    await client.get_nightly_timelines(dt.date(2026, 11, 25), dt.date(2026, 11, 29))

    sent = json.loads(gql.calls.last.request.content)
    assert sent["operationName"] == "GetDailyTherapyData"
    assert sent["variables"] == {"startDate": "2026-11-25", "endDate": "2026-11-29"}


@respx.mock
async def test_other_queries_send_empty_variables(client):
    _mock_login(respx)
    gql = respx.post(GRAPHQL).respond(200, json=_sleep_body([]))

    await client.get_sleep_records(dt.date(2026, 11, 1), dt.date(2026, 11, 24))

    assert json.loads(gql.calls.last.request.content)["variables"] == {}


@respx.mock
async def test_timeline_merges_and_sorts_events_with_rera(client):
    _mock_login(respx)
    respx.post(GRAPHQL).respond(
        200, json=_timeline_body([_timeline("2026-11-27", NIGHT_RESPIRATORY, NIGHT_STATUS)])
    )

    [night] = await client.get_nightly_timelines(dt.date(2026, 11, 27), dt.date(2026, 11, 27))

    assert night["date"] == "2026-11-27"
    assert night["ahi"] == 0.2
    assert night["usage_minutes"] == 529
    assert night["seconds_in_apnea"] == 20
    assert night["events"] == [
        {"type": "therapyStart", "start": "2026-11-27T22:03:21.773-08:00"},
        {"type": "rera", "start": "2026-11-28T02:42:01.496-08:00"},
        {
            "type": "centralApnea",
            "start": "2026-11-28T05:02:05.292-08:00",
            "end": "2026-11-28T05:02:15.292-08:00",
            "duration_seconds": 10,
        },
        {"type": "therapyStop", "start": "2026-11-28T06:52:24.449-08:00"},
    ]


@respx.mock
async def test_timeline_sorts_across_offsets_and_short_fractions(client):
    _mock_login(respx)
    status = [
        {"date": "2026-11-28T06:52:24.45-08:00", "eventType": "maskOff"},
        {"date": "2026-11-28T14:52:24.4+00:00", "eventType": "therapyStop"},
    ]
    respx.post(GRAPHQL).respond(200, json=_timeline_body([_timeline("2026-11-27", [], status)]))

    [night] = await client.get_nightly_timelines(dt.date(2026, 11, 27), dt.date(2026, 11, 27))

    assert [e["type"] for e in night["events"]] == ["therapyStop", "maskOff"]


@respx.mock
async def test_timeline_null_event_list_is_null_not_empty(client):
    _mock_login(respx)
    respx.post(GRAPHQL).respond(
        200,
        json=_timeline_body(
            [
                _timeline("2026-11-26", respiratory=None, status=NIGHT_STATUS),
                _timeline("2026-11-25", respiratory=[], status=[]),
            ]
        ),
    )

    nights = await client.get_nightly_timelines(dt.date(2026, 11, 25), dt.date(2026, 11, 26))

    assert nights[0]["date"] == "2026-11-26"
    assert nights[0]["events"] is None
    assert nights[1]["events"] == []


@respx.mock
async def test_timeline_unknown_event_type_passes_through(client):
    _mock_login(respx)
    status = [{"date": "2026-11-27T22:03:21.773-08:00", "eventType": "somethingNew"}]
    respx.post(GRAPHQL).respond(200, json=_timeline_body([_timeline("2026-11-27", [], status)]))

    [night] = await client.get_nightly_timelines(dt.date(2026, 11, 27), dt.date(2026, 11, 27))

    assert night["events"][0]["type"] == "somethingNew"


@respx.mock
async def test_timeline_newest_first_and_null_data(client):
    _mock_login(respx)
    respx.post(GRAPHQL).mock(
        side_effect=[
            httpx.Response(
                200,
                json=_timeline_body(
                    [_timeline("2026-11-25", [], []), _timeline("2026-11-27", [], [])]
                ),
            ),
            httpx.Response(200, json=_timeline_body(None)),
        ]
    )

    nights = await client.get_nightly_timelines(dt.date(2026, 11, 25), dt.date(2026, 11, 27))
    empty = await client.get_nightly_timelines(dt.date(2026, 11, 25), dt.date(2026, 11, 27))

    assert [n["date"] for n in nights] == ["2026-11-27", "2026-11-25"]
    assert empty == []


@respx.mock
async def test_timeline_missing_usage_hours_is_none(client):
    _mock_login(respx)
    night = _timeline("2026-11-27", [], [])
    night["totalUsageHours"] = None
    respx.post(GRAPHQL).respond(200, json=_timeline_body([night]))

    [result] = await client.get_nightly_timelines(dt.date(2026, 11, 27), dt.date(2026, 11, 27))

    assert result["usage_minutes"] is None


def _assert_secret_free(err: BaseException, *secrets: str) -> None:
    text = str(err)
    for secret in secrets:
        assert secret not in text


@respx.mock
async def test_failed_login_is_not_retried_on_later_calls(client):
    authn = respx.post(AUTHN).respond(401, json={"errorSummary": "Authentication failed"})

    with pytest.raises(MyAirAuthError, match="Authentication failed"):
        await client.get_devices()
    with pytest.raises(MyAirAuthError, match="paused until credentials change or reset_cache"):
        await client.get_sleep_records(dt.date(2026, 11, 1), dt.date(2026, 11, 24))

    assert authn.call_count == 1


@respx.mock
async def test_mfa_required_is_not_retried_on_later_calls(client):
    authn = respx.post(AUTHN).respond(200, json={"status": "MFA_REQUIRED", "stateToken": "st"})

    with pytest.raises(MyAirAuthError, match="MFA"):
        await client.get_devices()
    with pytest.raises(MyAirAuthError, match="paused until credentials change or reset_cache"):
        await client.get_devices()

    assert authn.call_count == 1


@respx.mock
async def test_new_client_can_login_after_previous_failure():
    failed = MyAirClient(username="user@example.com", password="wrong")
    authn = respx.post(AUTHN).respond(401, json={"errorSummary": "Authentication failed"})

    with pytest.raises(MyAirAuthError, match="Authentication failed"):
        await failed.get_devices()

    recovered = MyAirClient(username="user@example.com", password="pw")
    _mock_login(respx)
    respx.post(GRAPHQL).respond(200, json={"data": {"getPatientWrapper": {"fgDevices": [], "masks": []}}})

    result = await recovered.get_devices()

    assert result == {"devices": [], "masks": []}
    assert authn.call_count == 2


@respx.mock
async def test_login_retries_after_env_credentials_change(monkeypatch):
    monkeypatch.setenv("MYAIR_USERNAME", "user@example.com")
    monkeypatch.setenv("MYAIR_PASSWORD", "wrong")
    client = MyAirClient()
    authn = respx.post(AUTHN).respond(401, json={"errorSummary": "Authentication failed"})

    with pytest.raises(MyAirAuthError, match="Authentication failed"):
        await client.get_devices()
    with pytest.raises(MyAirAuthError, match="paused"):
        await client.get_devices()
    assert authn.call_count == 1

    monkeypatch.setenv("MYAIR_PASSWORD", "pw")
    _mock_login(respx)
    respx.post(GRAPHQL).respond(200, json={"data": {"getPatientWrapper": {"fgDevices": [], "masks": []}}})

    result = await client.get_devices()

    assert result == {"devices": [], "masks": []}
    assert authn.call_count == 2


@respx.mock
async def test_network_error_does_not_pause_later_logins(client):
    authn = respx.post(AUTHN).mock(side_effect=httpx.ConnectError("connection refused"))

    with pytest.raises(MyAirError, match="connection failed"):
        await client.get_devices()

    authn.mock(side_effect=None)
    _mock_login(respx)
    respx.post(GRAPHQL).respond(200, json={"data": {"getPatientWrapper": {"fgDevices": [], "masks": []}}})

    result = await client.get_devices()

    assert result == {"devices": [], "masks": []}
    assert authn.call_count == 2


@respx.mock
async def test_login_timeout_raises_secret_free_error(client):
    respx.post(AUTHN).mock(side_effect=httpx.TimeoutException("timed out"))

    with pytest.raises(MyAirError, match="login timed out") as caught:
        await client.get_devices()

    _assert_secret_free(caught.value, "pw", "user@example.com")


@respx.mock
async def test_graphql_timeout_raises_secret_free_error(client):
    _mock_login(respx)
    respx.post(GRAPHQL).mock(side_effect=httpx.TimeoutException("timed out"))

    with pytest.raises(MyAirError, match="timed out") as caught:
        await client.get_devices()

    token = client._access_token or ""
    _assert_secret_free(caught.value, "pw", token, "Bearer")


@respx.mock
async def test_graphql_connection_error_raises_myair_error(client):
    _mock_login(respx)
    respx.post(GRAPHQL).mock(side_effect=httpx.ConnectError("connection refused"))

    with pytest.raises(MyAirError, match="connection failed") as caught:
        await client.get_devices()

    _assert_secret_free(caught.value, "pw", client._access_token or "")


@respx.mock
async def test_graphql_non_200_raises_myair_error(client):
    _mock_login(respx)
    respx.post(GRAPHQL).respond(503, json={"message": "unavailable"})

    with pytest.raises(MyAirError, match="HTTP 503") as caught:
        await client.get_devices()

    _assert_secret_free(caught.value, "pw", client._access_token or "")


@respx.mock
async def test_graphql_non_json_raises_myair_error(client):
    _mock_login(respx)
    respx.post(GRAPHQL).respond(200, text="<html>nope</html>")

    with pytest.raises(MyAirError, match="non-JSON") as caught:
        await client.get_devices()

    _assert_secret_free(caught.value, "pw", client._access_token or "", "<html>")


@respx.mock
async def test_okta_non_json_raises_myair_error(client):
    respx.post(AUTHN).respond(200, text="not-json")

    with pytest.raises(MyAirError, match="non-JSON") as caught:
        await client.get_devices()

    _assert_secret_free(caught.value, "pw")


@respx.mock
async def test_okta_non_200_raises_myair_error(client):
    respx.post(AUTHN).respond(503, json={"errorSummary": "unavailable"})

    with pytest.raises(MyAirError, match="HTTP 503") as caught:
        await client.get_devices()

    _assert_secret_free(caught.value, "pw")


@respx.mock
async def test_token_exchange_http_error_raises_myair_error(client):
    respx.post(AUTHN).respond(200, json={"status": "SUCCESS", "sessionToken": "sess"})
    respx.get(AUTHORIZE).respond(
        302, headers={"location": "https://myair.resmed.com#code=abc&state=myair-mcp"}
    )
    respx.post(TOKEN).respond(503, json={"error": "unavailable"})

    with pytest.raises(MyAirError, match="HTTP 503") as caught:
        await client.get_devices()

    _assert_secret_free(caught.value, "pw", "sess", "abc")


@respx.mock
async def test_okta_http_error_does_not_pause_later_logins(client):
    authn = respx.post(AUTHN).respond(503, json={"errorSummary": "unavailable"})

    with pytest.raises(MyAirError, match="HTTP 503"):
        await client.get_devices()

    authn.mock(side_effect=None)
    _mock_login(respx)
    respx.post(GRAPHQL).respond(200, json={"data": {"getPatientWrapper": {"fgDevices": [], "masks": []}}})

    result = await client.get_devices()

    assert result == {"devices": [], "masks": []}
    assert authn.call_count == 2


@respx.mock
async def test_graphql_401_non_json_still_retries_once(client):
    _mock_login(respx)
    respx.post(GRAPHQL).mock(
        side_effect=[
            httpx.Response(401, text="unauthorized"),
            httpx.Response(200, json={"data": {"getPatientWrapper": {"fgDevices": [], "masks": []}}}),
        ]
    )

    result = await client.get_devices()

    assert result == {"devices": [], "masks": []}
    assert respx.routes[0].call_count == 2
