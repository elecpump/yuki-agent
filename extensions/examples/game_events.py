"""Read a UTF-8 event stream on stdin and emit only explicitly recognized labels."""

import argparse
import sys
from pathlib import Path

from yuki.extensions.sensor import EventPublisher


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    publisher = EventPublisher(args.output)
    for line in sys.stdin:
        # Bind these markers to the game or app's own event names.
        marker = line.partition(" ")[0].strip()
        if marker in ("LEVEL_COMPLETE", "LEVEL_FAILED"):
            publisher.publish(marker.lower())


if __name__ == "__main__":
    main()
