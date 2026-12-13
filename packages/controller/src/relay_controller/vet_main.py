"""`relay-controller vet DIR`: trace each requirement of a handoff to the checks that cover it."""

import argparse
import sys
from pathlib import Path

from relay_controller.prove_handoff import NotReadyError, load_handoff
from relay_domain.vetting import NOT_LISTED, VETTING_FILE, VETTING_MAX_BYTES, flags, vet
from relay_store.attachment import write_attachment

NOT_READY = 2
BROKE = 3


def add_vet_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("directory", type=Path, help="a handoff directory that prepare made ready")


def vet_command(args: argparse.Namespace) -> int:
    try:
        handoff = load_handoff(args.directory, (VETTING_FILE,))
    except NotReadyError as error:
        print(f"not a ready handoff: {error}", file=sys.stderr)
        return NOT_READY
    record = vet(handoff.manifest, handoff.acceptance, handoff.acceptance_sha256)
    data = (record.model_dump_json(indent=2) + "\n").encode()
    if len(data) > VETTING_MAX_BYTES:
        print(
            f"the trace is {len(data)} bytes, over the {VETTING_MAX_BYTES} byte limit",
            file=sys.stderr,
        )
        return BROKE
    try:
        path = write_attachment(handoff.directory, VETTING_FILE, data)
    except OSError as error:
        print(f"could not write the trace: {error}", file=sys.stderr)
        return BROKE
    if not record.requirements_listed:
        print(f"{NOT_LISTED}: spec.yaml has no requirements, so there is nothing to trace")
    for line in flags(record):
        print(line)
    print(
        f"wrote {path}; run agentctl prepare {handoff.directory} --repo REPO again so the bundle lists it"
    )
    return 0
