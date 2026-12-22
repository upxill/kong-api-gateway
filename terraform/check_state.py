"""Fail if a Terraform state file appears to hold a secret. Prints where, never the value."""
import json
import re
import sys

KEY = re.compile(r"(password|secret|secret_text|private_key(_pem)?|token)$", re.I)
VALUE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY|\b[ks]pat_\w+|\b\w{3}8Q~[\w~.-]{20,}|\beyJ[\w-]{20,}\.")
found = []


def walk(node, path):
    if isinstance(node, dict):
        for key, child in node.items():
            walk(child, path + [str(key)])
    elif isinstance(node, list):
        for index, child in enumerate(node):
            walk(child, path + [str(index)])
    elif isinstance(node, str) and node:
        in_password = any(KEY.search(part) for part in path[:-1]) and path[-1] == "value"
        if KEY.search(path[-1]) or in_password or VALUE.search(node):
            found.append(".".join(path))


with open(sys.argv[1]) as file:
    state = json.load(file)
for resource in state.get("resources", []):
    for instance in resource.get("instances", []):
        walk(instance.get("attributes", {}), [resource["type"], resource["name"]])
walk(state.get("outputs", {}), ["outputs"])

if found:
    print("DO NOT COMMIT this state. Possible secrets at:", *found, sep="\n  ")
    sys.exit(1)
print("No secrets found in the state.")
