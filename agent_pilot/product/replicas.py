"""Print the replica count from a local Deployment manifest."""

import argparse
import json
from pathlib import Path


def replicas(manifest):
    if not isinstance(manifest, dict) or not isinstance(manifest.get("spec"), dict):
        raise ValueError("expected a Deployment with a spec object")
    count = manifest["spec"].get("replicas", 1)
    if type(count) is not int or count < 0:
        raise ValueError("spec.replicas must be a non-negative integer")
    return count or 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    args = parser.parse_args()
    try:
        print(replicas(json.loads(args.manifest.read_text(encoding="utf-8"))))
    except (OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
