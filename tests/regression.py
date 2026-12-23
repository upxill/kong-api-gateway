#!/usr/bin/env python3
"""Regression tests that discover the routes from Kong. There is no list to maintain.

    python3 tests/regression.py            pull the live setup, compare, and test every route
    python3 tests/regression.py --list     only show what would be tested
    python3 tests/regression.py --save     accept the current setup as the baseline
    python3 tests/regression.py --setup    only compare the setup, without calling the gateway

1. Reads routes, services, plugins and consumers of each region from Konnect, using decK.
2. Compares them with tests/baseline.json, so a route or plugin that disappears is noticed.
3. Calls every route in every region. What it expects comes from the plugins on that route.

Needs decK, DECK_KONNECT_TOKEN and, for the calls with a token, TOKEN or CLIENT_SECRET.
Only GET, HEAD and OPTIONS are sent with a token, so testing cannot change data.
"""
import base64
import hashlib
import json
import os
import ssl
import subprocess
import sys
import time
import urllib.parse
from http.client import HTTPException, HTTPSConnection
from pathlib import Path

CONTROL_PLANES = {"east": "kong-dp-east", "west": "kong-dp-west"}
BASE = urllib.parse.urlsplit(os.environ.get("BASE_URL", "https://localhost:9443"))
BASELINE = Path(__file__).resolve().parent / "baseline.json"
TENANT = "d2b71c13-af02-4110-8fba-7459cec3dd52"
CLIENT_ID = "f23750c7-ecd1-4ab7-b9cd-18b340dd67eb"
LOGIN_PLUGINS = {
    "openid-connect", "key-auth", "key-auth-enc", "basic-auth", "jwt", "jwt-signer", "oauth2",
    "oauth2-introspection", "hmac-auth", "ldap-auth", "ldap-auth-advanced", "mtls-auth", "vault-auth",
}

TLS = ssl.create_default_context()
if BASE.hostname in ("localhost", "127.0.0.1"):  # self-signed certificate
    TLS.check_hostname = False
    TLS.verify_mode = ssl.CERT_NONE

results = {"PASS": 0, "FAIL": 0, "SKIP": 0}


def report(result, text):
    results[result] += 1
    print(f"  {result}  {text}", flush=True)


# --- Read the live setup ---

def name_of(reference):
    """decK gives references as a name, or as an object with a name or ID."""
    if isinstance(reference, dict):
        return reference.get("name") or reference.get("username") or reference.get("id")
    return reference


def pull(control_plane):
    environment = {k: v for k, v in os.environ.items() if k != "DECK_KONNECT_CONTROL_PLANE_NAME"}
    environment.setdefault("DECK_KONNECT_ADDR", "https://us.api.konghq.com")
    try:
        result = subprocess.run(
            ["deck", "gateway", "dump", "--konnect-control-plane-name", control_plane,
             "--format", "json", "-o", "-"], text=True, capture_output=True, env=environment)
    except FileNotFoundError:
        sys.exit("decK is not installed. Run: brew tap kong/deck && brew install deck")
    if result.returncode:
        sys.exit(f"decK could not read {control_plane}: {result.stderr.strip()}")
    return json.loads(result.stdout)


class Region:
    """The routes of one region, each with the plugins that apply to it."""

    def __init__(self, setup):
        self.routes, self.shared, self.group_plugins, self.groups_of = {}, {}, {}, {}
        attached = {"service": {}, "route": {}}
        for plugin in setup.get("plugins") or []:
            self.sort_plugin(plugin, attached)
        for group in setup.get("consumer_groups") or []:
            for plugin in group.get("plugins") or []:
                self.group_plugins.setdefault(group["name"], []).append(plugin)
        for consumer in setup.get("consumers") or []:
            groups = [name_of(group) for group in consumer.get("groups") or []]
            self.groups_of[consumer.get("custom_id")] = (consumer.get("username"), groups)
        for route in setup.get("routes") or []:
            self.add(route, {}, attached)
        for service in setup.get("services") or []:
            for route in service.get("routes") or []:
                self.add(route, service, attached)

    def sort_plugin(self, plugin, attached):
        group = name_of(plugin.get("consumer_group"))
        if group:
            self.group_plugins.setdefault(group, []).append(plugin)
        elif plugin.get("consumer"):
            pass
        elif plugin.get("route"):
            attached["route"].setdefault(name_of(plugin["route"]), []).append(plugin)
        elif plugin.get("service"):
            attached["service"].setdefault(name_of(plugin["service"]), []).append(plugin)
        else:
            self.shared[plugin["name"]] = plugin

    def add(self, route, service, attached):
        name = route.get("name") or ",".join(route.get("paths") or ["?"])
        # Kong runs one instance of each plugin: route beats service beats global
        plugins = dict(self.shared)
        for source in (service.get("plugins"), attached["service"].get(service.get("name")),
                       route.get("plugins"), attached["route"].get(name)):
            plugins.update({plugin["name"]: plugin for plugin in source or []})
        plugins = {k: v.get("config") or {} for k, v in plugins.items() if v.get("enabled", True)}
        self.routes[name] = {
            "paths": route.get("paths") or ["/"], "methods": route.get("methods"),
            "hosts": route.get("hosts"), "protocols": route.get("protocols"),
            "service": service.get("name"), "plugins": plugins,
        }

    def snapshot(self):
        """What to remember. Settings are kept as a fingerprint, so no secret is ever saved."""
        items = {}
        for name, route in self.routes.items():
            items[f"route {name}"] = {
                **{key: route[key] for key in ("paths", "methods", "hosts", "protocols", "service")},
                "plugins": {k: fingerprint(v) for k, v in route["plugins"].items()}}
        for group, plugins in self.group_plugins.items():
            items[f"group {group}"] = {
                "plugins": {p["name"]: fingerprint(p.get("config")) for p in plugins if p.get("enabled", True)}}
        for username, groups in self.groups_of.values():
            items[f"app {username}"] = {"groups": sorted(groups), "plugins": {}}
        return items


def fingerprint(config):
    return hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()[:12]


def login_of(route):
    """The login plugins that really block a caller."""
    return sorted(name for name, config in route["plugins"].items()
                  if name in LOGIN_PLUGINS and not config.get("anonymous"))


# --- Compare with the baseline ---

def compare(old, new, old_name, new_name):
    """Losing something is a failure. Gaining or adjusting something is only worth a note."""
    problems, notes = [], []
    for name in sorted(old.keys() | new.keys()):
        if name not in new:
            problems.append(f"{name} is in {old_name} but not in {new_name}")
            continue
        if name not in old:
            notes.append(f"{name} is new in {new_name}")
            continue
        before, after = old[name], new[name]
        for key in sorted((before.keys() | after.keys()) - {"plugins"}):
            if before.get(key) != after.get(key):
                problems.append(f"{name}: {key} went from {before.get(key)} to {after.get(key)}")
        for plugin in sorted(before["plugins"].keys() | after["plugins"].keys()):
            if plugin not in after["plugins"]:
                problems.append(f"{name}: lost the {plugin} plugin")
            elif plugin not in before["plugins"]:
                notes.append(f"{name}: gained the {plugin} plugin")
            elif before["plugins"][plugin] != after["plugins"][plugin]:
                notes.append(f"{name}: {plugin} settings changed")
    return problems, notes


# --- Call the gateway ---

class Reply:
    def __init__(self, response, body):
        self.status, self.body = response.status, body
        self.headers = {name.lower(): value for name, value in response.getheaders()}
        self.region = self.headers.get("x-region", "?")
        self.unmatched = self.status == 404 and "no Route matched" in body


def send(route, token=None):
    method = next((m for m in ("GET", "HEAD", "OPTIONS") if m in (route["methods"] or ["GET"])),
                  None if token else (route["methods"] or ["GET"])[0])
    headers = {"Host": route["hosts"][0].replace("*", "test")} if route["hosts"] else {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    connection = HTTPSConnection(BASE.hostname, BASE.port or 443, context=TLS, timeout=60)
    try:
        connection.request(method, route["path"], headers=headers)
        response = connection.getresponse()
        return Reply(response, response.read().decode(errors="replace"))
    finally:
        connection.close()


def ask(route, region, token=None):
    """Repeat the call until the wanted region answers. Wait once if a rate limit is used up."""
    waited = False
    for _ in range(8):
        reply = send(route, token)
        if reply.region != region:
            continue
        if reply.status == 429 and not waited:
            wait = int(reply.headers.get("retry-after", 60)) + 1
            print(f"        rate limit in use, waiting {wait}s", flush=True)
            time.sleep(wait)
            waited = True
            continue
        return reply
    raise AssertionError("this region did not answer")


def get_token():
    if os.environ.get("TOKEN"):
        return os.environ["TOKEN"]
    secret = os.environ.get("CLIENT_SECRET")
    if not secret:
        return None
    form = urllib.parse.urlencode({
        "grant_type": "client_credentials", "client_id": CLIENT_ID, "client_secret": secret,
        "scope": f"api://{CLIENT_ID}/.default"})
    # The form goes in through stdin, which keeps the secret out of the process list
    result = subprocess.run(
        ["curl", "-sS", "-d", "@-", f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/token"],
        input=form, text=True, capture_output=True)
    try:
        answer = json.loads(result.stdout)
    except ValueError:
        sys.exit(f"Could not reach Entra ID: {result.stderr.strip()}")
    if "access_token" not in answer:
        sys.exit(f"Entra ID refused CLIENT_SECRET: {answer.get('error_description', answer)}")
    return answer["access_token"]


def app_in(token):
    try:
        middle = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(middle + "=" * (-len(middle) % 4))).get("azp")
    except (IndexError, ValueError):
        return None


# --- What each route should do, worked out from its plugins ---

def check(condition, message):
    if not condition:
        raise AssertionError(message)


def check_without_token(route, region_name):
    reply = ask(route, region_name)
    check(not reply.unmatched, "Kong does not know this route")
    login = login_of(route)
    if login:
        check(reply.status == 401, f"needs {login[0]}, but a call without a token got {reply.status}")
        return "refuses a call without a token (401)"
    fixed = route["plugins"].get("request-termination")
    if fixed:
        wanted = fixed.get("status_code", 503)
        check(reply.status == wanted, f"expected {wanted}, got {reply.status}")
    else:
        check(reply.status < 500, f"backend error {reply.status}")
    return f"open route answers ({reply.status})"


def check_with_token(route, region_name, region, token):
    reply = ask(route, region_name, token)
    check(not reply.unmatched, "Kong does not know this route")
    check(reply.status not in (401, 403), f"a registered app was refused ({reply.status})")
    check(reply.status < 500, f"backend error {reply.status}")
    seen = [f"accepts a registered app ({reply.status})"]

    correlation = route["plugins"].get("correlation-id")
    if correlation and correlation.get("echo_downstream"):
        header = correlation.get("header_name") or "Kong-Request-ID"
        check(header.lower() in reply.headers, f"correlation-id: {header} was not returned")
        seen.append("correlation ID")
    if "proxy-cache" in route["plugins"]:
        check("x-cache-status" in reply.headers, "proxy-cache: X-Cache-Status is missing")
        seen.append("cache")

    _, groups = region.groups_of.get(app_in(token), (None, []))
    for plugin in (p for group in groups for p in region.group_plugins.get(group, [])):
        config = plugin.get("config") or {}
        if plugin.get("enabled", True) and plugin["name"] == "response-transformer":
            for entry in (config.get("add") or {}).get("headers") or []:
                header, _, value = entry.partition(":")
                got = reply.headers.get(header.lower())
                check(got == value, f"{groups[0]}: {header} should be {value}, got {got}")
                seen.append(f"{header}: {value}")
        if plugin.get("enabled", True) and plugin["name"] == "rate-limiting-advanced":
            limits = config.get("limit") or []
            if len(limits) == 1 and not config.get("hide_client_headers"):
                got = reply.headers.get("ratelimit-limit")
                check(got == str(int(limits[0])), f"{groups[0]}: limit should be {int(limits[0])}, got {got}")
                seen.append(f"limit {int(limits[0])}")
    return ", ".join(seen)


def attempt(label, test, *arguments):
    try:
        report("PASS", f"{label}: {test(*arguments)}")
    except (AssertionError, OSError, HTTPException, ValueError) as error:
        report("FAIL", f"{label}: {error}")


def finish():
    print(f"\n{results['PASS']} passed, {results['FAIL']} failed, {results['SKIP']} skipped")
    sys.exit(bool(results["FAIL"]))


def main():
    if not os.environ.get("DECK_KONNECT_TOKEN"):
        sys.exit("Set DECK_KONNECT_TOKEN first")
    print("Reading the live setup from Konnect")
    regions = {name: Region(pull(plane)) for name, plane in CONTROL_PLANES.items()}
    current = {name: region.snapshot() for name, region in regions.items()}
    for name, region in regions.items():
        print(f"  {name}: {len(region.routes)} routes")
        for route_name, route in region.routes.items():
            lock = ", ".join(login_of(route)) or "OPEN, no login"
            print(f"    {route_name:<16} {' '.join(route['paths']):<14} {lock}")
    if "--list" in sys.argv:
        return
    if "--save" in sys.argv:
        BASELINE.write_text(json.dumps(current, indent=2, sort_keys=True) + "\n")
        print(f"\nSaved {BASELINE.name}. Commit it to Git.")
        return

    print("\nCompared with the baseline")
    if BASELINE.exists():
        saved = json.loads(BASELINE.read_text())
        problems, notes = [], []
        for name in regions:
            more_problems, more_notes = compare(saved.get(name, {}), current[name], "the baseline", name)
            problems += more_problems
            notes += [f"{name}: {note}" for note in more_notes]
        for note in notes:
            print(f"  NOTE  {note}")
        for problem in problems:
            report("FAIL", problem)
        if not problems:
            report("PASS", "nothing has disappeared")
        if problems or notes:
            print("        If this is intended, accept it with --save")
    else:
        report("SKIP", "no baseline yet. Once everything passes, run with --save")

    print("\nEast compared with west")
    problems, notes = compare(current["east"], current["west"], "east", "west")
    for difference in problems + notes:
        report("FAIL", difference)
    if not problems + notes:
        report("PASS", "both regions have the same routes, plugins, tiers and apps")

    if "--setup" in sys.argv:
        finish()

    token = get_token()
    for region_name, region in regions.items():
        for route_name, route in region.routes.items():
            for path in route["paths"]:
                print(f"\n{region_name}  {route_name}  {path}")
                if path.startswith("~"):
                    report("SKIP", "a regex path needs an example address")
                    continue
                target = {**route, "path": path}
                attempt("without a token", check_without_token, target, region_name)
                if not login_of(route):
                    continue
                if login_of(route) != ["openid-connect"]:
                    report("SKIP", f"with a login: no credentials for {', '.join(login_of(route))}")
                elif not token:
                    report("SKIP", "with a token: set TOKEN or CLIENT_SECRET")
                elif not {"GET", "HEAD", "OPTIONS"} & set(route["methods"] or ["GET"]):
                    report("SKIP", "with a token: this route only has methods that can change data")
                else:
                    attempt("with a token", check_with_token, target, region_name, region, token)

    finish()


if __name__ == "__main__":
    main()
