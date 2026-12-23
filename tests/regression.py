#!/usr/bin/env python3
"""Regression tests that discover the routes from Kong. There is no list to maintain.

    python3 tests/regression.py            pull the live setup, compare, and test every route
    python3 tests/regression.py --list     only show what would be tested
    python3 tests/regression.py --save     accept the current setup as the baseline
    python3 tests/regression.py --setup    compare the setup and show the saved status codes, without
                                           calling the gateway. This is what GitHub runs.

1. Reads routes, services, plugins and consumers of each region from Konnect, using decK.
2. Compares them with tests/baseline.json, so a route or plugin that disappears is noticed.
3. Calls every endpoint in every region, prints its status codes, and saves them in
   tests/report.csv. What it expects comes from the plugins on that route. Kong knows only the
   start of each address, so the complete ones come from the API descriptions in portal/.

Needs decK, DECK_KONNECT_TOKEN and, for the calls with a token, TOKEN or CLIENT_SECRET.
Only GET, HEAD and OPTIONS are sent with a token, so testing cannot change data.
"""
import base64
import csv
import hashlib
import json
import os
import re
import ssl
import subprocess
import sys
import time
import urllib.parse
from http.client import HTTPException, HTTPSConnection
from pathlib import Path

CONTROL_PLANES = {"east": "kong-dp-east", "west": "kong-dp-west"}
BASE = urllib.parse.urlsplit(os.environ.get("BASE_URL", "https://localhost:9443"))
HERE = Path(__file__).resolve().parent
BASELINE = HERE / "baseline.json"
REPORT = HERE / "report.csv"
DESCRIPTIONS = HERE.parent / "portal"
SAFE = ("GET", "HEAD", "OPTIONS")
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


# --- Find the complete endpoints ---

def described_endpoints():
    """Read (method, path) pairs from portal/*-api.yaml, with example values filled in."""
    found = []
    for file in sorted(DESCRIPTIONS.glob("*-api.yaml")):
        text = file.read_text()
        section = re.search(r"^paths:\n(.*?)(?=^\S|\Z)", text, re.M | re.S)
        for path, operations in re.findall(r"^  (/\S*):\n((?:    .*\n?|\n)*)", section.group(1) if section else "", re.M):
            for method, details in re.findall(
                    r"^    (get|put|post|delete|patch|head|options):\n((?:      .*\n?|\n)*)", operations, re.M):
                address = path
                for name in re.findall(r"{(\w+)}", path):
                    example = re.search(rf"- name: {name}\n(?:          .*\n)*?          example: (\S+)", details)
                    if example:
                        address = address.replace(f"{{{name}}}", example.group(1))
                if "{" not in address:
                    found.append((method.upper(), address))
    return found


def endpoints_of(region):
    """Every endpoint to call: the base path of each route, then the described ones."""
    targets = []
    for name, route in region.routes.items():
        for path in route["paths"]:
            method = next((m for m in SAFE if m in (route["methods"] or ["GET"])), (route["methods"] or ["GET"])[0])
            targets.append((name, method, path))
    prefixes = sorted(((path, name) for name, route in region.routes.items() for path in route["paths"]
                       if not path.startswith("~")), key=lambda item: -len(item[0]))
    for method, address in described_endpoints():
        owner = next((name for path, name in prefixes if address.startswith(path)), None)
        if owner is None:
            targets.append((None, method, address))
        elif (owner, method, address) not in targets:
            targets.append((owner, method, address))
    return sorted(targets, key=lambda item: (item[2], item[1]))


# --- Call the gateway ---

class Reply:
    def __init__(self, response, body):
        self.status, self.body = response.status, body
        self.headers = {name.lower(): value for name, value in response.getheaders()}
        self.region = self.headers.get("x-region", "?")
        self.unmatched = self.status == 404 and "no Route matched" in body


def send(route, token=None):
    headers = {"Host": route["hosts"][0].replace("*", "test")} if route["hosts"] else {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    connection = HTTPSConnection(BASE.hostname, BASE.port or 443, context=TLS, timeout=60)
    try:
        connection.request(route["method"], route["path"], headers=headers)
        response = connection.getresponse()
        return Reply(response, response.read().decode(errors="replace"))
    finally:
        connection.close()


answers = {}  # what each region already answered, so no request is sent twice


def ask(route, region, token=None):
    """Repeat the call until the wanted region answers. Wait once if a rate limit is used up."""
    known = answers.setdefault((route["method"], route["path"], bool(token)), {})
    waited = False
    for _ in range(8):
        if region in known:
            route["status"] = known[region].status
            return known[region]
        reply = send(route, token)
        if reply.status == 429 and not waited:
            wait = int(reply.headers.get("retry-after", 60)) + 1
            print(f"        rate limit in use, waiting {wait}s", flush=True)
            time.sleep(wait)
            waited = True
            continue
        known[reply.region] = reply
    if region in known:
        route["status"] = known[region].status
        return known[region]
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


def attempt(test, target, *arguments):
    """Return the status code and, if something is wrong, the reason."""
    target.pop("status", None)
    try:
        test(target, *arguments)
        results["PASS"] += 1
        return target["status"], None
    except (AssertionError, OSError, HTTPException, ValueError) as error:
        results["FAIL"] += 1
        return target.get("status", "none"), str(error)


def test_endpoint(region_name, region, name, method, path, token):
    """Call one endpoint without and with a token, and return a line for the report."""
    line = {"result": "PASS", "region": region_name, "method": method, "endpoint": BASE.geturl().rstrip("/") + path,
            "route": name or "", "status_without_token": "-", "status_with_token": "-", "reason": ""}

    def skip(reason):
        results["SKIP"] += 1
        line["reason"] = line["reason"] or reason

    if name is None:
        results["FAIL"] += 1
        return {**line, "result": "FAIL", "reason": "described in portal/, but Kong has no route for it"}
    target = {**region.routes[name], "path": path, "method": method}
    login = login_of(target)
    if path.startswith("~"):
        skip("a regex path needs an example address")
        return {**line, "result": "SKIP"}
    reasons = []
    if login or method in SAFE:
        line["status_without_token"], reason = attempt(check_without_token, target, region_name)
        reasons.append(reason)
    else:
        skip("open route, and this method can change data")
    if login == ["openid-connect"] and method in SAFE and token:
        line["status_with_token"], reason = attempt(check_with_token, target, region_name, region, token)
        reasons.append(reason)
    elif login and method not in SAFE:
        line["status_with_token"] = "not sent"
    elif login:
        line["status_with_token"] = "skipped"
        skip("set TOKEN or CLIENT_SECRET" if login == ["openid-connect"] else f"no credentials for {login[0]}")
    reasons = [reason for reason in reasons if reason]
    if reasons:
        line.update(result="FAIL", reason="; ".join(reasons))
    return line


def show(line):
    print(f"  {line['result']:<4}  {line['region']:<6}  {line['method']:<7} {line['status_without_token']!s:<9} "
          f"{line['status_with_token']!s:<9} {line['endpoint']}", flush=True)
    if line["result"] == "FAIL":
        print(f"        why: {line['reason']}")


HEADINGS = f"  {'':<4}  {'REGION':<6}  {'METHOD':<7} {'NO TOKEN':<9} {'TOKEN':<9} ENDPOINT"


def show_saved(regions):
    """Print the status codes from the last full run, and point out endpoints it did not cover."""
    if not REPORT.exists():
        print(f"\nStatus codes\n  NOTE  no tests/{REPORT.name} yet. Do a full run and commit it.")
        return
    with REPORT.open(newline="") as file:
        lines = list(csv.DictReader(file))
    when = lines[0].get("tested_at") if lines else None
    print(f"\nStatus codes from the last full run, {when or 'time unknown'} (not called now)\n{HEADINGS}")
    for line in lines:
        show(line)
        results[line["result"]] += 1
    tested = {(line["region"], line["method"], urllib.parse.urlsplit(line["endpoint"]).path) for line in lines}
    live = {(name, method, path) for name, region in regions.items() for _, method, path in endpoints_of(region)}
    for name, method, path in sorted(live - tested):
        report("SKIP", f"{name}  {method} {path} is new and was not in that run")
    for name, method, path in sorted(tested - live):
        print(f"  NOTE  {name}  {method} {path} was tested then, but no longer exists")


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
        show_saved(regions)
        finish()

    token = get_token()
    lines = []
    when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
    print(f"\nCalling every endpoint\n{HEADINGS}")
    for region_name, region in regions.items():
        for name, method, path in endpoints_of(region):
            line = {**test_endpoint(region_name, region, name, method, path, token), "tested_at": when}
            lines.append(line)
            show(line)
    with REPORT.open("w", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(lines[0]))
        writer.writeheader()
        writer.writerows(lines)
    print(f"\nSaved {len(lines)} results in tests/{REPORT.name}. Commit it to show them on GitHub.")
    finish()


if __name__ == "__main__":
    main()
