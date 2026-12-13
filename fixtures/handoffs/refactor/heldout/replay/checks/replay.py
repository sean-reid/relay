import json
import os
import re
import subprocess
import sys

NORMALIZE = [re.compile(p) for p in json.loads(os.environ.get("RELAY_NORMALIZE", "[]"))]
KNOWN_DIFFS = [re.compile(p) for p in json.loads(os.environ.get("RELAY_KNOWN_DIFFS", "[]"))]
CHILD = (
    "import json, sys\n"
    "sys.path.insert(0, 'src')\n"
    "from report import summary\n"
    "cases = json.load(sys.stdin)\n"
    "print(json.dumps([summary(items) for items in cases]))\n"
)


def compare(text):
    kept = [line for line in text.splitlines() if not any(p.search(line) for p in KNOWN_DIFFS)]
    for pattern in NORMALIZE:
        kept = [pattern.sub("", line) for line in kept]
    return kept


with open("checks/golden.json") as handle:
    golden = json.load(handle)
run = subprocess.run(
    [sys.executable, "-c", CHILD],
    input=json.dumps([case["items"] for case in golden]),
    capture_output=True,
    text=True,
)
try:
    got = json.loads(run.stdout.strip().splitlines()[-1])
except (IndexError, ValueError):
    got = None
if run.returncode != 0 or not isinstance(got, list) or len(got) != len(golden):
    print("the recorded calls did not run to completion")
    sys.exit(1)
failed = 0
for number, (case, text) in enumerate(zip(golden, got, strict=True), 1):
    if compare(str(text)) != compare(case["output"]):
        print(f"case {number}: output differs from the recording")
        failed += 1
sys.exit(1 if failed else 0)
