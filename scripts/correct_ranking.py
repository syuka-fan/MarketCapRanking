"""Review an offline packet, or explicitly apply the exact reviewed digest."""

import argparse
import json
from pathlib import Path

from marketcap.correction import execute, packet_for

if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    p.add_argument("record", type=Path)
    p.add_argument("--document", type=Path)
    p.add_argument("--apply", metavar="APPROVED_SHA256")
    args = p.parse_args()
    record = json.loads(args.record.read_bytes())
    if "rollback" not in record and not args.document:
        p.error("Original document required")
    packet = packet_for(record, args.document.read_bytes()) if args.document else {"record": record}
    print(json.dumps(execute(args.root, packet, args.apply), indent=2))
