#!/usr/bin/env python3
"""Regression tests for the gateway, run through the load balancer against both regions.

    python3 tests/regression.py

Tests that need a token use TOKEN and REPORTS_TOKEN if set, or get one with CLIENT_SECRET and
REPORTS_SECRET. Without them those tests are skipped; add --all to treat a skip as a failure.

To test one region directly, without the load balancer, name it and give its address:
    REGIONS=east BASE_URL=https://localhost:8443 python3 tests/regression.py

Needs only Python and curl. Takes about a minute.
"""
import json
import os
import ssl
import subprocess
import sys
import time
import urllib.parse
import uuid
from http.client import HTTPException, HTTPSConnection

BASE = urllib.parse.urlsplit(os.environ.get("BASE_URL", "https://localhost:9443"))
REGIONS = set(os.environ.get("REGIONS", "east,west").split(","))
# Only the load balancer sends X-Region, so a direct answer belongs to the one region under test
DIRECT = next(iter(REGIONS)) if len(REGIONS) == 1 else "?"
TENANT = "d2b71c13-af02-4110-8fba-7459cec3dd52"
API_ID = "f23750c7-ecd1-4ab7-b9cd-18b340dd67eb"
REPORTS_ID = "6763401a-61a3-4ab9-8157-e03daa93a9a4"
SILVER_LIMIT = 5

TLS = ssl.create_default_context()
if BASE.hostname in ("localhost", "127.0.0.1"):  # self-signed certificate
    TLS.check_hostname = False
    TLS.verify_mode = ssl.CERT_NONE


class Skip(Exception):
    pass


class Reply:
    def __init__(self, response, body, seconds):
        self.status, self.body, self.seconds = response.status, body, seconds
        self.headers = {name.lower(): value for name, value in response.getheaders()}
        self.region = self.headers.get("x-region", DIRECT)

    def json(self):
        return json.loads(self.body)


def send(path, method="GET", headers=None, body=None):
    started = time.monotonic()
    connection = HTTPSConnection(BASE.hostname, BASE.port or 443, context=TLS, timeout=40)
    try:
        connection.request(method, path, body, headers or {})
        response = connection.getresponse()
        return Reply(response, response.read().decode(errors="replace"), time.monotonic() - started)
    finally:
        connection.close()


def call(path, token=None, method="GET", headers=None, body=None):
    """Send a request. If an earlier run used up the rate limit, wait and try once more."""
    headers = dict(headers or {})
    if token:
        headers["Authorization"] = f"Bearer {token}"
    reply = send(path, method, headers, body)
    if reply.status == 429:
        wait = int(reply.headers.get("retry-after", 60)) + 1
        print(f"      rate limit still in use, waiting {wait}s")
        time.sleep(wait)
        reply = send(path, method, headers, body)
    return reply


def each_region(*args, **kwargs):
    """Repeat a request until every region has answered once."""
    replies = {}
    for _ in range(4 * len(REGIONS)):
        reply = call(*args, **kwargs)
        replies.setdefault(reply.region, reply)
        if REGIONS <= set(replies):
            break
    missing = REGIONS - set(replies)
    check(not missing, f"no answer from region: {', '.join(sorted(missing))}")
    return [replies[region] for region in sorted(REGIONS)]


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def expect(reply, status):
    check(reply.status == status, f"{reply.region}: expected {status}, got {reply.status}: {reply.body[:120]}")


def token_for(variable, secret_variable, client_id):
    if os.environ.get(variable):
        return os.environ[variable]
    secret = os.environ.get(secret_variable)
    if not secret:
        return None
    form = urllib.parse.urlencode({
        "grant_type": "client_credentials", "client_id": client_id, "client_secret": secret,
        "scope": f"api://{API_ID}/.default",
    })
    # The form goes in through stdin, which keeps the secret out of the process list
    result = subprocess.run(
        ["curl", "-sS", "-d", "@-", f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/token"],
        input=form, text=True, capture_output=True)
    try:
        answer = json.loads(result.stdout)
    except ValueError:
        sys.exit(f"Could not reach Entra ID: {result.stderr.strip()}")
    if "access_token" not in answer:
        sys.exit(f"Entra ID refused {secret_variable}: {answer.get('error_description', answer)}")
    return answer["access_token"]


GOLD = SILVER = None


def gold():
    if not GOLD:
        raise Skip("needs TOKEN or CLIENT_SECRET")
    return GOLD


def silver():
    if not SILVER:
        raise Skip("needs REPORTS_TOKEN or REPORTS_SECRET")
    return SILVER


# --- No token needed ---

def health_answers_in_every_region():
    for reply in each_region("/health"):
        expect(reply, 200)


def unknown_path_is_refused():
    for reply in each_region("/no-such-route"):
        expect(reply, 404)


def demo_uses_both_backends():
    seen = set()
    for _ in range(20):
        reply = call("/demo")
        expect(reply, 200)
        seen.add(reply.body.strip()[-1:])
    check(seen == {"A", "B"}, f"only saw backend {', '.join(sorted(seen))}")


def missing_token_is_refused():
    for reply in each_region("/httpbin/get"):
        expect(reply, 401)


def fake_token_is_refused():
    for reply in each_region("/httpbin/get", token="not.a.token"):
        expect(reply, 401)


def cached_route_also_needs_a_token():
    for reply in each_region("/cached/get"):
        expect(reply, 401)


def bad_client_name_is_refused_first():
    for reply in each_region("/httpbin/get", headers={"X-Client-Name": "bad name!"}):
        expect(reply, 400)


# --- kong-api, gold ---

def caller_is_identified_and_token_removed():
    sent = f"test-{uuid.uuid4()}"
    for reply in each_region("/httpbin/get", gold(), headers={"X-Correlation-ID": sent}):
        expect(reply, 200)
        seen = {name.lower(): value for name, value in reply.json()["headers"].items()}
        where = reply.region
        check("authorization" not in seen, f"{where}: the token reached the backend")
        check(seen.get("x-consumer-username") == "kong-api", f"{where}: wrong consumer")
        check(seen.get("x-correlation-id") == sent, f"{where}: correlation ID not passed on")
        check(reply.headers.get("x-correlation-id") == sent, f"{where}: correlation ID not returned")
        check(reply.headers.get("x-tier") == "gold", f"{where}: X-Tier is {reply.headers.get('x-tier')}")
        check(reply.headers.get("x-processed-by") == "kong", f"{where}: X-Processed-By is missing")


def correlation_id_is_created_when_missing():
    for reply in each_region("/httpbin/uuid", gold()):
        expect(reply, 200)
        uuid.UUID(reply.headers.get("x-correlation-id", ""))


def post_body_reaches_the_backend():
    for reply in each_region("/httpbin/post", gold(), "POST",
                             {"Content-Type": "application/json"}, '{"order": 123}'):
        expect(reply, 200)
        check(reply.json()["json"] == {"order": 123}, f"{reply.region}: body changed")


def second_call_comes_from_the_cache():
    path = f"/cached/get?run={uuid.uuid4()}"  # new address, so nothing is cached yet
    for reply in each_region(path, gold()):
        expect(reply, 200)
        check(reply.headers.get("x-cache-status") == "Miss", f"{reply.region}: first call was not a Miss")
    for reply in each_region(path, gold()):
        check(reply.headers.get("x-cache-status") == "Hit", f"{reply.region}: second call was not a Hit")


def slow_get_is_tried_twice():
    reply = call("/httpbin/delay/10", gold())
    expect(reply, 504)
    check(5 < reply.seconds < 9, f"took {reply.seconds:.1f}s, expected about 6")


def slow_post_is_tried_once():
    reply = call("/httpbin/delay/10", gold(), "POST")
    expect(reply, 504)
    check(2 < reply.seconds < 5, f"took {reply.seconds:.1f}s, expected about 3")


# --- reports-app, silver ---

def second_app_gets_its_own_tier():
    for reply in each_region("/httpbin/get", silver()):
        expect(reply, 200)
        check(reply.headers.get("x-tier") == "silver", f"{reply.region}: X-Tier is {reply.headers.get('x-tier')}")


def apps_do_not_share_cached_answers():
    path = f"/cached/get?run={uuid.uuid4()}"
    gold(), silver()
    each_region(path, gold())
    for reply in each_region(path, silver()):
        expect(reply, 200)
        check(reply.headers.get("x-cache-status") == "Miss",
              f"{reply.region}: got an answer cached for another app")


def silver_is_limited():  # keep last: it uses up the limit
    allowed = dict.fromkeys(REGIONS, 0)
    limited = set()
    for _ in range(8 * SILVER_LIMIT):
        reply = send("/httpbin/get", headers={"Authorization": f"Bearer {silver()}"})
        if reply.status == 429:
            check("retry-after" in reply.headers, f"{reply.region}: no Retry-After")
            limited.add(reply.region)
        else:
            expect(reply, 200)
            allowed[reply.region] = allowed.get(reply.region, 0) + 1
        if REGIONS <= limited:
            break
    check(REGIONS <= limited, f"never limited in: {', '.join(sorted(REGIONS - limited))}")
    # The one-minute window can restart partway through, which allows a second batch
    check(max(allowed.values()) <= 2 * SILVER_LIMIT, f"too many allowed: {allowed}")


TESTS = [
    health_answers_in_every_region,
    unknown_path_is_refused,
    demo_uses_both_backends,
    missing_token_is_refused,
    fake_token_is_refused,
    cached_route_also_needs_a_token,
    bad_client_name_is_refused_first,
    caller_is_identified_and_token_removed,
    correlation_id_is_created_when_missing,
    post_body_reaches_the_backend,
    second_call_comes_from_the_cache,
    slow_get_is_tried_twice,
    slow_post_is_tried_once,
    second_app_gets_its_own_tier,
    apps_do_not_share_cached_answers,
    silver_is_limited,
]


def main():
    global GOLD, SILVER
    GOLD = token_for("TOKEN", "CLIENT_SECRET", API_ID)
    SILVER = token_for("REPORTS_TOKEN", "REPORTS_SECRET", REPORTS_ID)
    counts = {"PASS": 0, "FAIL": 0, "SKIP": 0}
    for test in TESTS:
        detail = ""
        try:
            test()
            result = "PASS"
        except Skip as reason:
            result, detail = "SKIP", str(reason)
        except (AssertionError, OSError, HTTPException, ValueError, KeyError) as error:
            result, detail = "FAIL", f"{type(error).__name__}: {error}"
        counts[result] += 1
        print(f"{result}  {test.__name__.replace('_', ' ')}{': ' + detail if detail else ''}", flush=True)
    print(f"\n{counts['PASS']} passed, {counts['FAIL']} failed, {counts['SKIP']} skipped")
    sys.exit(bool(counts["FAIL"] or ("--all" in sys.argv and counts["SKIP"])))


if __name__ == "__main__":
    main()
