"""Record raw mouse/touchpad input, optionally with the live visualizer.

    python main.py                  # capture + live visualizer window
    python main.py --no-visualizer  # capture only (Ctrl+C to stop)
"""

import argparse
import os
import subprocess
import sys
import time

from capture import DEFAULT_DB, Capture


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--no-visualizer", action="store_true", help="record without opening the visualizer")
    parser.add_argument("--db", default=DEFAULT_DB)
    args = parser.parse_args()

    # Capture runs in this process so it can always be stopped cleanly and
    # flush everything to disk (terminate() on a subprocess would lose data).
    cap = Capture(args.db, broadcast=not args.no_visualizer).start()
    print(f"Recording session {cap.session_id} to {args.db}")

    visualizer = None
    if not args.no_visualizer:
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "visualizer.py")
        visualizer = subprocess.Popen([sys.executable, script])
        print("Visualizer open; close its window or press Ctrl+C to stop.")
    else:
        print("Press Ctrl+C to stop.")

    try:
        while cap.is_alive() and (visualizer is None or visualizer.poll() is None):
            time.sleep(0.25)
    except KeyboardInterrupt:
        print("\nInterrupt received.")
    finally:
        if visualizer is not None and visualizer.poll() is None:
            visualizer.terminate()
            visualizer.wait()
        cap.stop()
        print(f"Saved {cap.events_written} pointer events and {cap.hid_reports_written} "
              f"touchpad reports (session {cap.session_id}).")
        if cap.last_error:
            print(f"Last capture error: {cap.last_error}")


if __name__ == "__main__":
    main()
