import json
import os
import re
import sys

sys.path.insert(0, "src")
from report import summary

NORMALIZE = [re.compile(p) for p in json.loads(os.environ.get("RELAY_NORMALIZE", "[]"))]
KNOWN_DIFFS = [re.compile(p) for p in json.loads(os.environ.get("RELAY_KNOWN_DIFFS", "[]"))]


def compare(text):
    kept = [line for line in text.splitlines() if not any(p.search(line) for p in KNOWN_DIFFS)]
    for pattern in NORMALIZE:
        kept = [pattern.sub("", line) for line in kept]
    return kept


with open("checks/golden.json") as handle:
    cases = json.load(handle)
failed = 0
for number, case in enumerate(cases, 1):
    if compare(summary(case["items"])) != compare(case["output"]):
        print(f"case {number}: output differs from the recording")
        failed += 1
sys.exit(1 if failed else 0)
