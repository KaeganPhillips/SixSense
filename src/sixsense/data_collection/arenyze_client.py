###############################################################################
# Kaegan Phillips
# November 5, 2026
#
# arenyze_client.py
#
# Collects ranked player statistics for one season from the Arenyze API and
# saves each player's response to its own gzipped JSON file. Players already
# collected, or already known to fail, are never requested again.
#
# Usage: python -m sixsense.data_collection.arenyze_client [--limit N]
#        [--season-year Y11S2] [--seed N] [--workers N]
###############################################################################

import argparse
import csv
import gzip
import json
import os
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

from sixsense.config import PLAYERS_DIR, USERNAMES_CSV_FILE, load_env_file

#------------------------------------------------------------------------------
BASE_URL = "https://public-api.arenyze.com/r6/api"
FULL_STATS_ENDPOINT = "/v2/fullstats"

API_KEY_ENV_VAR = "ARENYZE_API_KEY"

DEFAULT_SEASON_YEAR = "Y11S2"
DEFAULT_MODES = "ranked"

FAILED_PLAYERS_CSV_FILE = PLAYERS_DIR / "failed_players.csv"

MAX_RETRIES = 3
RETRY_BACKOFF_SECONDS = 5
REQUEST_TIMEOUT_SECONDS = 60
REQUEST_DELAY_SECONDS = 3  # per worker, pace requests on the free plan

# serializes writes to the failed players file across worker threads
failed_players_lock = threading.Lock()

#------------------------------------------------------------------------------
class PlayerNotFoundError(Exception):
    '''Raised when Arenyze does not know the requested player.'''
    pass

#------------------------------------------------------------------------------
class QuotaExceededError(Exception):
    '''Raised when the monthly Arenyze API quota has been used up.'''
    pass

#------------------------------------------------------------------------------
class ApiKeyError(Exception):
    '''Raised when the Arenyze API key is missing, invalid, or expired.'''
    pass

#------------------------------------------------------------------------------
class ArenyzeClient:
    '''
    Client for the Arenyze Rainbow Six Siege API. Safe to share between
    threads, since every request is built independently.
    '''

    #--------------------------------------------------------------------------
    def __init__(self, api_key):
        '''
        param: api_key: the Arenyze API key sent with every request
        '''
        self.headers = {"api-key": api_key}

    #--------------------------------------------------------------------------
    def get_player_full_stats(self, username, platform, season_year, modes):
        '''
        Method to get a player's full operator and season statistics.

        param: username: the player's username on the platform
        param: platform: the Arenyze platform name, e.g. "uplay"
        param: season_year: the season to get statistics for, e.g. "Y11S2"
        param: modes: the game modes to get statistics for, e.g. "ranked"
        return: the JSON data from the Arenyze response
        '''
        params = {
            "nameOnPlatform": username,
            "platformType": platform,
            "seasonYear": season_year,
            "modes": modes,
        }

        return self._request(params)

    #--------------------------------------------------------------------------
    def _request(self, params):
        '''
        Method to send a full stats request. Rate limited responses wait for
        the time Arenyze asks for, and server errors, timeouts, and
        connection errors are retried with an increasing delay.

        param: params: the query parameters of the request
        return: the JSON data from the Arenyze response
        '''
        url = BASE_URL + FULL_STATS_ENDPOINT

        for attempt in range(MAX_RETRIES + 1):
            is_last_attempt = attempt == MAX_RETRIES
            backoff_seconds = RETRY_BACKOFF_SECONDS * 2 ** attempt

            try:
                response = requests.get(
                    url,
                    params=params,
                    headers=self.headers,
                    timeout=REQUEST_TIMEOUT_SECONDS,
                )

            except (
                requests.exceptions.Timeout,
                requests.exceptions.ConnectionError,
            ):
                if is_last_attempt:
                    raise

                time.sleep(backoff_seconds)
                continue

            status = response.status_code

            if status == 200:
                return response.json()

            if status == 401:
                raise ApiKeyError(
                    f"Arenyze rejected the API key: {response.text}"
                )

            if status == 404:
                raise PlayerNotFoundError(params["nameOnPlatform"])

            if status == 429:
                # a used up quota will not recover by waiting
                if "quota" in response.text.lower():
                    raise QuotaExceededError(response.text)

                if is_last_attempt:
                    response.raise_for_status()

                try:
                    wait_seconds = float(response.headers["Retry-After"])
                except (KeyError, ValueError):
                    wait_seconds = backoff_seconds

                time.sleep(wait_seconds)
                continue

            if status >= 500 and not is_last_attempt:
                time.sleep(backoff_seconds)
                continue

            # any other failure, or a server error on the last attempt
            response.raise_for_status()
            raise requests.exceptions.HTTPError(
                f"Unexpected status {status}", response=response
            )

#------------------------------------------------------------------------------
def load_api_key():
    '''
    Method to load the Arenyze API key from the ARENYZE_API_KEY environment
    variable, reading it from the .env file first.

    return: the Arenyze API key
    '''
    load_env_file()

    api_key = os.environ.get(API_KEY_ENV_VAR)

    if not api_key:
        raise ApiKeyError(f"{API_KEY_ENV_VAR} is not set. Add it to .env")

    return api_key

#------------------------------------------------------------------------------
def get_response_path(username, season_year):
    '''
    Method to get the file path a player's response is saved to. Usernames are
    not case sensitive, so the username is lowercased.

    param: username: the player's username
    param: season_year: the season of the response, e.g. "Y11S2"
    return: the file path, e.g.
            data/processed/players/saucy_arrow_Y11S2.json.gz
    '''
    return PLAYERS_DIR / f"{username.lower()}_{season_year}.json.gz"

#------------------------------------------------------------------------------
def save_response(response, path):
    '''
    Method to save an Arenyze response as gzipped JSON. The response is
    written to a temporary file first, so an interrupted run never leaves a
    partial file behind that looks like a collected player.

    param: response: the JSON data to save
    param: path: the file path to save the response to
    '''
    os.makedirs(os.path.dirname(path), exist_ok=True)

    temp_path = f"{path}.tmp"

    with gzip.open(temp_path, "wt", encoding="utf-8") as response_file:
        json.dump(response, response_file)

    os.replace(temp_path, path)

#------------------------------------------------------------------------------
def load_players(csv_path):
    '''
    Method to load the players to collect from a CSV file.

    param: csv_path: the file path of the usernames CSV file
    return: a list of player dictionaries with a username and platform
    '''
    with open(csv_path, encoding="utf-8", newline="") as csv_file:
        return list(csv.DictReader(csv_file))

#------------------------------------------------------------------------------
def load_failed_players(csv_path):
    '''
    Method to load the players that previously failed to be collected. A
    missing file means no player has failed yet.

    param: csv_path: the file path of the failed players CSV file
    return: a set of (lowercase username, season year) tuples
    '''
    if not os.path.exists(csv_path):
        return set()

    with open(csv_path, encoding="utf-8", newline="") as csv_file:
        return {
            (row["username"].lower(), row["season_year"])
            for row in csv.DictReader(csv_file)
        }

#------------------------------------------------------------------------------
def record_failed_player(csv_path, username, season_year, reason):
    '''
    Method to append a player that failed to be collected to a CSV file, so
    the player is never requested again.

    param: csv_path: the file path of the failed players CSV file
    param: username: the player's username
    param: season_year: the season the player failed for, e.g. "Y11S2"
    param: reason: why the player failed, e.g. "not found"
    '''
    with failed_players_lock:
        os.makedirs(os.path.dirname(csv_path), exist_ok=True)

        file_has_content = (
            os.path.exists(csv_path) and os.path.getsize(csv_path) > 0
        )

        with open(csv_path, "a", encoding="utf-8", newline="") as csv_file:
            writer = csv.writer(csv_file)

            if not file_has_content:
                writer.writerow(["username", "season_year", "reason"])

            writer.writerow([username, season_year, reason])

#------------------------------------------------------------------------------
def select_players(players, season_year, failed, limit, seed):
    '''
    Method to randomly select players that still need to be collected. The
    same seed always gives the same order, and players already collected or
    already failed are skipped, so repeated runs continue where the last one
    stopped.

    param: players: a list of player dictionaries
    param: season_year: the season being collected, e.g. "Y11S2"
    param: failed: the set returned by load_failed_players
    param: limit: the maximum number of players to select
    param: seed: the seed of the random order
    return: a list of up to limit player dictionaries
    '''
    shuffled_players = list(players)
    random.Random(seed).shuffle(shuffled_players)

    selected_players = []

    for player in shuffled_players:
        if len(selected_players) >= limit:
            break

        username = player["username"]

        if (username.lower(), season_year) in failed:
            continue

        if os.path.exists(get_response_path(username, season_year)):
            continue

        selected_players.append(player)

    return selected_players

#------------------------------------------------------------------------------
def collect_player(client, player, season_year, modes, stop_event):
    '''
    Method to collect and save one player's statistics.

    param: client: the ArenyzeClient to request with
    param: player: a player dictionary with a username and platform
    param: season_year: the season to collect, e.g. "Y11S2"
    param: modes: the game modes to collect, e.g. "ranked"
    param: stop_event: a threading.Event that is set to stop all collection
    return: a tuple of the status and the seconds spent. The status is "saved",
            "not_found", "skipped" (stopped before requesting), or "error"
            (a failure that may be temporary, so the player is not recorded
            as failed).
    '''
    if stop_event.is_set():
        return "skipped", 0

    username = player["username"]
    start_time = time.monotonic()

    try:
        response = client.get_player_full_stats(
            username, player["platform"], season_year, modes
        )

    except PlayerNotFoundError:
        record_failed_player(
            FAILED_PLAYERS_CSV_FILE, username, season_year, "not found"
        )
        return "not_found", time.monotonic() - start_time

    except (QuotaExceededError, ApiKeyError):
        stop_event.set()
        raise

    except requests.exceptions.RequestException as e:
        print(f"\t{username} Failed: {e}")
        return "error", time.monotonic() - start_time

    save_response(response, get_response_path(username, season_year))
    elapsed_seconds = time.monotonic() - start_time

    time.sleep(REQUEST_DELAY_SECONDS)  # pace every worker's requests

    return "saved", elapsed_seconds

#------------------------------------------------------------------------------
def collect_player_stats(client, players, season_year, modes, workers):
    '''
    Method to collect the statistics of many players at once. Every response
    is saved as soon as it arrives, so interrupting loses nothing. Collection
    stops early if the quota is used up or the API key is rejected.

    param: client: the ArenyzeClient to request with
    param: players: a list of player dictionaries to collect
    param: season_year: the season to collect, e.g. "Y11S2"
    param: modes: the game modes to collect, e.g. "ranked"
    param: workers: the number of requests to run at the same time
    return: a dictionary of how many players ended with each status
    '''
    stop_event = threading.Event()
    counts = {"saved": 0, "not_found": 0, "skipped": 0, "error": 0}
    halted = False

    executor = ThreadPoolExecutor(max_workers=workers)

    try:
        futures = {
            executor.submit(
                collect_player, client, player, season_year, modes, stop_event
            ): player
            for player in players
        }

        for completed, future in enumerate(as_completed(futures), start=1):
            username = futures[future]["username"]

            try:
                status, elapsed_seconds = future.result()

            except (QuotaExceededError, ApiKeyError) as e:
                if not halted:
                    print(f"\n\nHalting Execution: {e}")
                    halted = True
                continue

            counts[status] += 1

            if status != "skipped":
                print(
                    f"[{completed}/{len(players)}] {username}: {status} "
                    f"({elapsed_seconds:.1f}s)"
                )

    except KeyboardInterrupt:
        print("\n\nInterrupted by user. Finishing requests in progress...")
        stop_event.set()

    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    return counts

#------------------------------------------------------------------------------
def main():
    '''
    Method to collect a random selection of players that have not been
    collected yet, from the merged usernames file.
    '''
    parser = argparse.ArgumentParser(
        description="Collect player statistics from the Arenyze API."
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=100,
        help="Maximum number of players to collect (default = 100)."
    )
    parser.add_argument(
        "--season-year",
        default=DEFAULT_SEASON_YEAR,
        help=f"Season to collect, e.g. Y11S2 (default = "
             f"{DEFAULT_SEASON_YEAR})."
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=42,
        help="Seed of the random player order (default = 42)."
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=4,
        help="Number of requests to run at the same time (default = 4)."
    )
    args = parser.parse_args()

    # ensure limit and workers are valid
    if args.limit < 1:
        raise ValueError("Limit must be 1 or greater.")

    if args.workers < 1:
        raise ValueError("Workers must be 1 or greater.")

    try:
        client = ArenyzeClient(load_api_key())

    except ApiKeyError as e:
        print(f"Cannot start: {e}")
        return

    players = load_players(USERNAMES_CSV_FILE)
    failed = load_failed_players(FAILED_PLAYERS_CSV_FILE)
    selected_players = select_players(
        players, args.season_year, failed, args.limit, args.seed
    )

    print(
        f"Collecting {len(selected_players)} players for {args.season_year} "
        f"with {args.workers} workers."
    )

    counts = collect_player_stats(
        client, selected_players, args.season_year, DEFAULT_MODES, args.workers
    )

    print(
        f"\nSaved {counts['saved']}, not found {counts['not_found']}, "
        f"errors {counts['error']}, skipped {counts['skipped']}."
    )

#------------------------------------------------------------------------------
if __name__ == "__main__":
    main()

