"""
Pre-Commit Live Data Sync Tool:
Run `python sync_live_backup.py` before any git commit/push to download all live
paper trades, signals, activity logs, and settings from Render into local `data/` files
so deployments never wipe live session history.
"""
import json
import urllib.request
from persistence import persistence

RENDER_URL = "https://nifty-options-algo.onrender.com"


def sync_from_render(base_url=RENDER_URL):
    try:
        res = urllib.request.urlopen(f"{base_url}/api/backup", timeout=20).read().decode()
        payload = json.loads(res)
        restored = persistence.restore_backup(payload)
        print(f"[Sync OK via /api/backup] Saved keys: {restored}")
        return True
    except Exception:
        pass

    # Fallback for older deployments using /api/journal + /api/settings
    try:
        j = json.loads(urllib.request.urlopen(f"{base_url}/api/journal", timeout=20).read().decode())
        s = json.loads(urllib.request.urlopen(f"{base_url}/api/settings", timeout=20).read().decode())
        paper_trades = list(reversed(j.get("paper_trades", [])))
        payload = {
            "runtime_config": s,
            "active_paper_trade": j.get("active_trade"),
            "paper_trades_history": paper_trades,
            "live_trade_journal": j.get("trades", []),
            "live_scan_history": j.get("recent_scans", []),
            "activity_log": j.get("activity_feed", []),
        }
        restored = persistence.restore_backup(payload)
        print(f"[Sync OK via /api/journal] Saved keys: {restored}")
        return True
    except Exception as e:
        print(f"[Sync Warning] Could not reach Render: {e}")
        return False


if __name__ == "__main__":
    sync_from_render()
