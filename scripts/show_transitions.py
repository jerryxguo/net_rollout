"""Print the state changes from `net_rollout events` JSON lines as a short timeline."""

import json
import sys

for line in sys.stdin:
    event_document = json.loads(line)
    if "to" in event_document:
        print(
            f"  {event_document['ts'][11:23]}  {event_document['from']:>14} -> "
            f"{event_document['to']:<14} {event_document.get('detail', '')}"
        )
