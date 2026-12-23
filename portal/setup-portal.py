#!/usr/bin/env python3
"""Create or update the private developer portal in Konnect. Safe to run again.

Documentation only: the APIs are not linked to a Kong service and have no auth strategy,
so nothing in the gateway changes.

Usage: export DECK_KONNECT_TOKEN, then run:  python3 portal/setup-portal.py
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
BASE = os.environ.get("DECK_KONNECT_ADDR", "https://us.api.konghq.com") + "/v3"
TOKEN = os.environ.get("DECK_KONNECT_TOKEN") or sys.exit("Set DECK_KONNECT_TOKEN first")
PORTAL = "kong-practice"

# To add an API, write its OpenAPI file in this folder and list it here.
# Documents are (slug, title, file).
APIS = [
    {
        "name": "Practice API",
        "description": "Echo, inspect and test requests through Kong. Needs a token.",
        "spec": "practice-api.yaml",
        "documents": [("getting-access", "Getting access", "getting-access.md")],
    },
    {
        "name": "Load Balancing Demo",
        "description": "Two backends behind one address. No token needed.",
        "spec": "demo-api.yaml",
        "documents": [],
    },
    {
        "name": "Gateway Health",
        "description": "Is the gateway up? No token needed.",
        "spec": "health-api.yaml",
        "documents": [],
    },
]


def call(method, path, body=None):
    # The token goes in through stdin, which keeps it out of the process list
    command = ["curl", "-sS", "-K", "-", "-X", method, BASE + path, "-w", "\n%{http_code}",
               "-H", "Content-Type: application/json"]
    if body is not None:
        command += ["-d", json.dumps(body)]
    result = subprocess.run(command, input=f'header = "Authorization: Bearer {TOKEN}"\n',
                            text=True, capture_output=True)
    if result.returncode:
        sys.exit(f"Could not reach Konnect: {result.stderr.strip()}")
    reply, status = result.stdout.rsplit("\n", 1)
    if not status.startswith("2"):
        sys.exit(f"Konnect refused {method} {path} ({status}): {reply}")
    return json.loads(reply) if reply.strip() else {}


def flatten(items):
    """Pages and documents come back as a tree, so include everything nested."""
    for item in items:
        yield item
        yield from flatten(item.get("children") or [])


def save(path, field, body, tree=False):
    """Update the item whose field matches, or create it."""
    # Konnect refuses paging options for lists that are trees
    items = call("GET", path if tree else path + "?page%5Bsize%5D=100").get("data", [])
    found = next((item for item in flatten(items) if item.get(field) == body[field]), None)
    if found:
        call("PATCH", f"{path}/{found['id']}", body)
        print(f"Updated {body[field]}")
        return found
    created = call("POST", path, body)
    print(f"Created {body[field]}")
    return created


portals = call("GET", "/portals?page%5Bsize%5D=100").get("data", [])
portal = next((p for p in portals if p["name"] == PORTAL), None)
if not portal:
    answer = input(f"Create developer portal {PORTAL} in Konnect? Your plan may charge for it. [y/N] ")
    if answer != "y":
        sys.exit("Stopped. Nothing was created.")
    portal = call("POST", "/portals", {
        "name": PORTAL,
        "display_name": "Practice APIs",
        "authentication_enabled": True,
        "auto_approve_developers": False,
        "auto_approve_applications": False,
        "default_api_visibility": "private",
        "default_page_visibility": "private",
        "default_application_auth_strategy_id": None,
    })
    print(f"Created portal {PORTAL}")

save(f"/portals/{portal['id']}/pages", "slug", {
    "slug": "/", "title": "Home", "status": "published", "visibility": "private",
    "content": (HERE / "home.md").read_text(),
}, tree=True)
for item in APIS:
    print(f"\n{item['name']}")
    spec = (HERE / item["spec"]).read_text()
    version = re.search(r"^  version: (\S+)$", spec, re.M).group(1)

    api = save("/apis", "name", {"name": item["name"], "description": item["description"]})
    save(f"/apis/{api['id']}/versions", "version", {
        "version": version, "spec": {"content": spec},
    })
    for slug, title, file in item["documents"]:
        save(f"/apis/{api['id']}/documents", "slug", {
            "slug": slug, "title": title, "status": "published",
            "content": (HERE / file).read_text(),
        }, tree=True)

    # Leaving auth_strategy_ids out would use the portal's default, so say "none" explicitly
    publication = call("PUT", f"/apis/{api['id']}/publications/{portal['id']}", {
        "visibility": "private", "auth_strategy_ids": None,
    })
    if publication.get("auth_strategy_ids"):
        sys.exit("Published, but Konnect attached an auth strategy. Remove it in the portal settings.")
    print("Published privately, with no auth strategy")

domain = portal.get("canonical_domain") or portal.get("default_domain")
print(f"\nPortal: https://{domain}" if domain else "Open the portal from Konnect to see its address")
