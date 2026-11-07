###############################################################################
# Kaegan Phillips
# November 5, 2026
#
# test_arenyze_client.py
#
# Tests for the Arenyze client. HTTP requests and sleeping are faked, so no
# test touches the network or waits.
###############################################################################

import gzip
import json
import threading

import pytest
import requests

from sixsense.data_collection import arenyze_client
from sixsense.data_collection.arenyze_client import (
    ApiKeyError,
    ArenyzeClient,
    PlayerNotFoundError,
    QuotaExceededError,
    collect_player,
    collect_player_stats,
    get_response_path,
    load_api_key,
    load_failed_players,
    record_failed_player,
    save_response,
    select_players,
)

SEASON_YEAR = "Y11S2"

#------------------------------------------------------------------------------
class FakeResponse:
    '''A stand-in for a requests response.'''

    def __init__(self, status_code, json_data=None, text="", headers=None):
        self.status_code = status_code
        self.json_data = json_data
        self.text = text
        self.headers = headers or {}

    def json(self):
        return self.json_data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(
                f"{self.status_code} error", response=self
            )

#------------------------------------------------------------------------------
@pytest.fixture
def sleeps(monkeypatch):
    '''Replaces time.sleep and returns the list of requested sleep times.'''
    recorded = []
    monkeypatch.setattr(arenyze_client.time, "sleep", recorded.append)
    return recorded

#------------------------------------------------------------------------------
@pytest.fixture
def players_dir(tmp_path, monkeypatch):
    '''Points all player files at a temporary directory.'''
    directory = tmp_path / "players"
    monkeypatch.setattr(arenyze_client, "PLAYERS_DIR", directory)
    monkeypatch.setattr(
        arenyze_client, "FAILED_PLAYERS_CSV_FILE", directory / "failed.csv"
    )
    return directory

#------------------------------------------------------------------------------
def fake_requests(monkeypatch, responses):
    '''
    Replaces requests.get so each call returns or raises the next item of
    responses. Returns the list of keyword arguments of every call.
    '''
    calls = []
    remaining = list(responses)

    def fake_get(url, params=None, headers=None, timeout=None):
        calls.append(
            {"url": url, "params": params, "headers": headers,
             "timeout": timeout}
        )
        result = remaining.pop(0)

        if isinstance(result, Exception):
            raise result

        return result

    monkeypatch.setattr(arenyze_client.requests, "get", fake_get)

    return calls

#------------------------------------------------------------------------------
def get_stats(client=None):
    client = client or ArenyzeClient("test-key")
    return client.get_player_full_stats(
        "Saucy_Arrow", "uplay", SEASON_YEAR, "ranked"
    )

#------------------------------------------------------------------------------
def test_get_player_full_stats_sends_expected_request(monkeypatch, sleeps):
    calls = fake_requests(monkeypatch, [FakeResponse(200, {"ok": True})])

    assert get_stats() == {"ok": True}

    assert calls == [{
        "url": "https://public-api.arenyze.com/r6/api/v2/fullstats",
        "params": {
            "nameOnPlatform": "Saucy_Arrow",
            "platformType": "uplay",
            "seasonYear": "Y11S2",
            "modes": "ranked",
        },
        "headers": {"api-key": "test-key"},
        "timeout": 60,
    }]

#------------------------------------------------------------------------------
def test_not_found_raises_player_not_found(monkeypatch, sleeps):
    fake_requests(monkeypatch, [FakeResponse(404, text="not found")])

    with pytest.raises(PlayerNotFoundError):
        get_stats()

#------------------------------------------------------------------------------
def test_unauthorized_raises_api_key_error(monkeypatch, sleeps):
    fake_requests(monkeypatch, [FakeResponse(401, text="INVALID_API_KEY")])

    with pytest.raises(ApiKeyError):
        get_stats()

#------------------------------------------------------------------------------
def test_quota_exceeded_raises_without_retrying(monkeypatch, sleeps):
    calls = fake_requests(
        monkeypatch,
        [FakeResponse(429, text='{"error": "MONTHLY_QUOTA_EXCEEDED"}')],
    )

    with pytest.raises(QuotaExceededError):
        get_stats()

    assert len(calls) == 1
    assert sleeps == []

#------------------------------------------------------------------------------
def test_rate_limited_waits_for_retry_after_then_succeeds(
    monkeypatch, sleeps
):
    calls = fake_requests(monkeypatch, [
        FakeResponse(429, text="Rate limit exceeded",
                     headers={"Retry-After": "7"}),
        FakeResponse(200, {"ok": True}),
    ])

    assert get_stats() == {"ok": True}
    assert len(calls) == 2
    assert sleeps == [7.0]

#------------------------------------------------------------------------------
def test_server_errors_back_off_then_succeed(monkeypatch, sleeps):
    fake_requests(monkeypatch, [
        FakeResponse(503), FakeResponse(502), FakeResponse(200, {"ok": True}),
    ])

    assert get_stats() == {"ok": True}
    assert sleeps == [5, 10]

#------------------------------------------------------------------------------
def test_server_errors_raise_after_max_retries(monkeypatch, sleeps):
    calls = fake_requests(
        monkeypatch, [FakeResponse(503) for _ in range(4)]
    )

    with pytest.raises(requests.exceptions.HTTPError):
        get_stats()

    assert len(calls) == 4  # the first attempt plus three retries

#------------------------------------------------------------------------------
def test_timeouts_retry_then_raise(monkeypatch, sleeps):
    calls = fake_requests(
        monkeypatch, [requests.exceptions.Timeout() for _ in range(4)]
    )

    with pytest.raises(requests.exceptions.Timeout):
        get_stats()

    assert len(calls) == 4

#------------------------------------------------------------------------------
def test_other_client_errors_raise_without_retrying(monkeypatch, sleeps):
    calls = fake_requests(monkeypatch, [FakeResponse(400, text="BAD_REQUEST")])

    with pytest.raises(requests.exceptions.HTTPError):
        get_stats()

    assert len(calls) == 1

#------------------------------------------------------------------------------
def test_load_api_key_reads_environment(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)  # no .env file here
    monkeypatch.setenv("ARENYZE_API_KEY", "secret")

    assert load_api_key() == "secret"

#------------------------------------------------------------------------------
def test_load_api_key_raises_when_missing(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)  # no .env file here
    monkeypatch.delenv("ARENYZE_API_KEY", raising=False)

    with pytest.raises(ApiKeyError):
        load_api_key()

#------------------------------------------------------------------------------
def test_get_response_path_lowercases_username(players_dir):
    path = get_response_path("Saucy_Arrow", SEASON_YEAR)

    assert path == players_dir / "saucy_arrow_Y11S2.json.gz"

#------------------------------------------------------------------------------
def test_save_response_round_trips_and_leaves_no_temp_file(players_dir):
    path = get_response_path("Saucy_Arrow", SEASON_YEAR)

    save_response({"kd": 1.07}, path)

    with gzip.open(path, "rt", encoding="utf-8") as response_file:
        assert json.load(response_file) == {"kd": 1.07}

    assert [file.name for file in players_dir.iterdir()] == [path.name]

#------------------------------------------------------------------------------
def test_failed_players_round_trip(players_dir):
    csv_path = players_dir / "failed.csv"

    assert load_failed_players(csv_path) == set()

    record_failed_player(csv_path, "Ghost_Player", SEASON_YEAR, "not found")
    record_failed_player(csv_path, "Other_Player", SEASON_YEAR, "not found")

    assert load_failed_players(csv_path) == {
        ("ghost_player", SEASON_YEAR),
        ("other_player", SEASON_YEAR),
    }
    assert csv_path.read_text(encoding="utf-8").splitlines()[0] == (
        "username,season_year,reason"
    )

#------------------------------------------------------------------------------
def make_players(count):
    return [
        {"username": f"Player_{number}", "platform": "uplay"}
        for number in range(count)
    ]

#------------------------------------------------------------------------------
def test_select_players_skips_collected_and_failed(players_dir):
    players = make_players(10)
    save_response({}, get_response_path("player_0", SEASON_YEAR))
    failed = {("player_1", SEASON_YEAR)}

    selected = select_players(players, SEASON_YEAR, failed, 100, seed=1)
    usernames = {player["username"] for player in selected}

    assert len(selected) == 8
    assert "Player_0" not in usernames
    assert "Player_1" not in usernames

#------------------------------------------------------------------------------
def test_select_players_same_seed_gives_same_order_and_respects_limit(
    players_dir
):
    players = make_players(50)

    first = select_players(players, SEASON_YEAR, set(), 10, seed=7)
    second = select_players(players, SEASON_YEAR, set(), 10, seed=7)
    other = select_players(players, SEASON_YEAR, set(), 10, seed=8)

    assert first == second
    assert len(first) == 10
    assert first != other

#------------------------------------------------------------------------------
class FakeClient:
    '''A stand-in for ArenyzeClient that returns or raises per username.'''

    def __init__(self, errors=None):
        self.errors = errors or {}

    def get_player_full_stats(self, username, platform, season_year, modes):
        if username in self.errors:
            raise self.errors[username]

        return {"player": username}

#------------------------------------------------------------------------------
def test_collect_player_saves_response(players_dir, sleeps):
    player = {"username": "Saucy_Arrow", "platform": "uplay"}

    status, _ = collect_player(
        FakeClient(), player, SEASON_YEAR, "ranked", threading.Event()
    )

    assert status == "saved"
    assert get_response_path("Saucy_Arrow", SEASON_YEAR).exists()

#------------------------------------------------------------------------------
def test_collect_player_records_not_found(players_dir, sleeps):
    player = {"username": "Ghost_Player", "platform": "uplay"}
    client = FakeClient({"Ghost_Player": PlayerNotFoundError("Ghost_Player")})

    status, _ = collect_player(
        client, player, SEASON_YEAR, "ranked", threading.Event()
    )

    assert status == "not_found"
    assert not get_response_path("Ghost_Player", SEASON_YEAR).exists()
    assert load_failed_players(players_dir / "failed.csv") == {
        ("ghost_player", SEASON_YEAR)
    }

#------------------------------------------------------------------------------
def test_collect_player_does_not_record_temporary_errors(players_dir, sleeps):
    player = {"username": "Slow_Player", "platform": "uplay"}
    client = FakeClient({"Slow_Player": requests.exceptions.Timeout()})

    status, _ = collect_player(
        client, player, SEASON_YEAR, "ranked", threading.Event()
    )

    assert status == "error"
    assert load_failed_players(players_dir / "failed.csv") == set()

#------------------------------------------------------------------------------
def test_collect_player_quota_error_sets_stop_event(players_dir, sleeps):
    player = {"username": "Saucy_Arrow", "platform": "uplay"}
    client = FakeClient({"Saucy_Arrow": QuotaExceededError("used up")})
    stop_event = threading.Event()

    with pytest.raises(QuotaExceededError):
        collect_player(client, player, SEASON_YEAR, "ranked", stop_event)

    assert stop_event.is_set()

#------------------------------------------------------------------------------
def test_collect_player_skips_when_stopped(players_dir, sleeps):
    player = {"username": "Saucy_Arrow", "platform": "uplay"}
    stop_event = threading.Event()
    stop_event.set()

    status, _ = collect_player(
        FakeClient(), player, SEASON_YEAR, "ranked", stop_event
    )

    assert status == "skipped"
    assert not get_response_path("Saucy_Arrow", SEASON_YEAR).exists()

#------------------------------------------------------------------------------
def test_collect_player_stats_saves_each_player_to_its_own_file(
    players_dir, sleeps
):
    players = make_players(8)

    counts = collect_player_stats(
        FakeClient(), players, SEASON_YEAR, "ranked", workers=4
    )

    assert counts["saved"] == 8
    assert len(list(players_dir.glob("*.json.gz"))) == 8

#------------------------------------------------------------------------------
def test_collect_player_stats_stops_after_quota_exceeded(players_dir, sleeps):
    players = make_players(6)
    client = FakeClient({"Player_0": QuotaExceededError("used up")})

    counts = collect_player_stats(
        client, players, SEASON_YEAR, "ranked", workers=1
    )

    # one worker takes the players in order, so the rest are skipped
    assert counts["saved"] == 0
    assert counts["skipped"] == 5

