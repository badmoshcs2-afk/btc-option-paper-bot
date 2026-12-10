import os
import sys
import time


def run_once():
    # Put your single-cycle logic here:
    # 1. Fetch BTC spot & option contracts (pass timeout=15 to requests calls)
    # 2. Check open trades / SL / TP / 17:30 IST expiry rules
    # 3. Evaluate entries for today's and tomorrow's expiry
    # 4. Update SQLite DB and write paper_trading_report.txt
    pass


def main():
    single_run = ("--once" in sys.argv) or (os.getenv("GITHUB_ACTIONS", "").lower() == "true")
    if single_run:
        run_once()
        return

    poll_seconds = 120
    while True:
        try:
            run_once()
        except Exception as exc:
            print(f"Cycle error: {exc}")
        time.sleep(poll_seconds)


if __name__ == "__main__":
    main()
