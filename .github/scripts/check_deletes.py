"""Fail if a decK JSON diff contains deletions, or cannot be understood."""
import json
import sys

try:
    with open(sys.argv[1]) as file:
        deleting = int(json.load(file)["summary"]["deleting"])
except (KeyError, TypeError, ValueError) as error:
    sys.exit(f"::error::Could not read the decK diff, so nothing was deployed: {error!r}")

if deleting:
    sys.exit(f"::error::{deleting} entities would be deleted. Review the diff, then rerun with allow_deletes.")
print("Nothing will be deleted.")
