"""Free up space by deleting the seeding torrents with the lowest ratio gain per day.

Ratio/day is measured over the recent window (upload / size / days seeded).
While free space is below MIN_FREE, delete from whichever tracker uses the most
space, lowest ratio/day first, until TARGET_FREE is reached. With equal shares,
this keeps every tracker at ~1/N of the space.
Torrents that haven't met the tracker's minimums (ratio or seed time) are never deleted.

Torrents not in POOLS are assumed public and go in the PUBLIC pool, which
is trimmed before any tracker pool. Ones qBittorrent flags as private are left alone
and warned about instead, since that usually means a private tracker is missing a pool.

Free space counts every incomplete torrent's remaining bytes, whatever its state,
so queued, stopped and errored downloads still push trimming. Once everything
still downloading fits, errored torrents (e.g. from a full disk) are started again.
"""

import json
import os
import shutil
import time

from qbittorrentapi import Client

DRY_RUN = os.getenv("DRY_RUN", "true").lower() != "false"

POOLS = [
    {"tag": "iptorrents", "min_ratio": 1.1, "min_seeding_hours": 337},
    {"tag": "torrentday", "min_ratio": 1.1, "min_seeding_hours": 73},
    {"tag": "back-ups", "min_ratio": float("inf"), "min_seeding_hours": 73},
]
PUBLIC = {"tag": "public", "min_ratio": float("inf"), "min_seeding_hours": 3}

GiB = 1024**3
MIN_FREE = 100 * GiB
TARGET_FREE = 120 * GiB

# manual torrents are only deletable once copy_manual.py has copied them to the media share
MANUAL_CATEGORY, COPIED_TAG = "manual", "copied"

DOWNLOADS = "/downloads"
SWEEP_ROOT = "/downloads/complete"  # never sweep leftovers outside this
HISTORY_FILE = "/downloads/seed_history.json"
WINDOW_S = 5 * 86400
HISTORY_KEEP_S = 7 * 86400

print(f"Starting trim script (DRY_RUN={DRY_RUN})")
ACT = "WOULD " if DRY_RUN else ""

username, password = os.getenv("QBT_USER"), os.getenv("QBT_PASS")
if not (username and password):
    raise ValueError("QBT_USER and QBT_PASS env vars must be set")
client = Client(host="qbittorrent.media.svc.cluster.local", port=8080,
                username=username, password=password)

try:
    with open(HISTORY_FILE) as f:
        history = json.load(f)
except (FileNotFoundError, json.JSONDecodeError):
    history = {}
now = time.time()
new_history = {}


def tags(t):
    return set(t.tags.split(", ")) if t.tags else set()


def ratio_per_day(t):
    # Baseline is the newest snapshot from before the window, so failed runs widen
    # the measurement. Without one (new torrent, lost history), use lifetime stats.
    older = [e for e in history.get(t.hash, []) if e["ts"] <= now - WINDOW_S]
    base = max(older, key=lambda e: e["ts"]) if older else {"up": 0, "st": 0}
    d_up, d_st = t.uploaded - base["up"], t.seeding_time - base["st"]
    days = max(d_st / 86400, 1 / 24)  # floor at 1h so fresh torrents don't explode
    return d_up / max(t.size, 1) / days


def record_history(t):
    entries = history.get(t.hash, []) + [{"ts": now, "up": t.uploaded, "st": t.seeding_time}]
    new_history[t.hash] = [e for e in entries if e["ts"] >= now - HISTORY_KEEP_S]


def safe_to_sweep(path, save_path):
    """Only sweep a path strictly inside both the torrent's save path and SWEEP_ROOT.

    Torrents without a root folder have content_path == save_path (e.g. the whole
    category folder); for those, qBittorrent's own file deletion is all we do.
    """
    if not path:
        return False
    path, save_path = os.path.realpath(path), os.path.realpath(save_path)
    return all(path != root and path.startswith(root + os.sep)
               for root in (save_path, os.path.realpath(SWEEP_ROOT)))


def build_pool(cfg, members):
    complete, in_progress = [], 0
    for t in members:
        record_history(t)
        if t.progress < 1:
            in_progress += t.size
            continue
        frees = t.category != MANUAL_CATEGORY or COPIED_TAG in tags(t)
        hours = t.seeding_time / 3600
        complete.append({
            "hash": t.hash, "name": t.name, "size": t.size, "category": t.category,
            "path": t.content_path, "save_path": t.save_path, "ratio": t.ratio,
            "hours": hours, "ratio_day": ratio_per_day(t), "frees": frees,
            "eligible": t.ratio >= cfg["min_ratio"] or hours >= cfg["min_seeding_hours"],
        })
    complete.sort(key=lambda x: x["ratio_day"])  # lowest first
    return {**cfg, "complete": complete, "in_progress": in_progress}


torrents = client.torrents_info()

pool_tags = {cfg["tag"] for cfg in POOLS}
unpooled = [t for t in torrents if not tags(t) & pool_tags]
unknown_private = [t for t in unpooled if t.get("private") is True]
public_pool = build_pool(PUBLIC, [t for t in unpooled if t.get("private") is not True])
pools = [public_pool] + [build_pool(cfg, [t for t in torrents if cfg["tag"] in tags(t)])
                         for cfg in POOLS]

if unknown_private:
    print(f"WARNING: {len(unknown_private)} private torrents match no pool and will never "
          "be trimmed - add a pool for their tracker:")
    for t in unknown_private:
        print(f"  {t.name[:60]} (tags: {t.tags or '-'})")


def usage(p):
    # bytes this pool occupies (or will, once downloads finish) that deletion can free
    return p["in_progress"] + sum(x["size"] for x in p["complete"] if x["frees"])


def delete(p, x):
    """Delete torrent x and its files. Returns whether it was deleted."""
    p["complete"].remove(x)
    path = x["path"]
    sweep = safe_to_sweep(path, x["save_path"])
    print(f"{ACT}DELETE [{p['tag']}] {x['name'][:60]} ({x['size'] / GiB:.1f} GiB, "
          f"{x['ratio_day']:.4f} ratio/day, ratio {x['ratio']:.2f})"
          f"{'' if sweep else ' - no leftover sweep, not inside its own folder'}")
    if DRY_RUN:
        return True
    try:
        # qBittorrent removes exactly the torrent's own files, so this is safe
        # even for torrents without a root folder
        client.torrents_delete(delete_local_files=True, torrent_hashes=x["hash"])
        # deletion is async: wait for qBittorrent to drop it before sweeping leftovers
        for _ in range(30):
            if not client.torrents_info(torrent_hashes=x["hash"]):
                break
            time.sleep(1)
        # anything qBittorrent didn't own (unpacked archives etc.)
        if sweep and os.path.isdir(path):
            print(f"  removing leftovers: {path}")
            shutil.rmtree(path, ignore_errors=True)  # qBittorrent may still be deleting underneath
    except Exception as e:
        print(f"  ERROR deleting: {e!r}")
        return False
    return True


for p in pools:
    print(f"\n=== {p['tag']}: {len(p['complete'])} complete, "
          f"{usage(p) / GiB:.1f} GiB, {p['in_progress'] / GiB:.1f} GiB downloading ===")
    print(f"{'Name':<50} {'GiB':>7} {'Ratio/day':>9} {'Ratio':>6} {'Hours':>7}  Eligible")
    for x in reversed(p["complete"]):
        print(f"{x['name'][:49]:<50} {x['size'] / GiB:>7.1f} {x['ratio_day']:>9.4f} "
              f"{x['ratio']:>6.2f} {x['hours']:>7.1f}  {x['eligible']}")

disk_free = shutil.disk_usage(DOWNLOADS).free
# every incomplete torrent in any state (queued, stopped, errored...); complete ones are 0
pending = sum(t.amount_left for t in torrents)
free = disk_free - pending  # space left once all downloads finish
print(f"\nDisk free {disk_free / GiB:.1f} GiB, still to download {pending / GiB:.1f} GiB "
      f"-> effective free {free / GiB:.1f} GiB "
      f"(min {MIN_FREE / GiB:.0f}, target {TARGET_FREE / GiB:.0f})")

if free >= MIN_FREE:
    print("Enough free space, nothing to trim")
else:
    while free < TARGET_FREE:
        # pools with nothing deletable are skipped, so the next biggest gives up space
        candidates = [p for p in pools if any(x["eligible"] and x["frees"] for x in p["complete"])]
        if not candidates:
            print(f"WARNING: still {(TARGET_FREE - free) / GiB:.1f} GiB short of target, "
                  "but no eligible torrents remain")
            break
        # public goes first; then equal shares -> biggest user gives up space
        p = public_pool if public_pool in candidates else max(candidates, key=usage)
        x = next(x for x in p["complete"] if x["eligible"] and x["frees"])
        if delete(p, x):
            free += x["size"]
    print(f"Effective free after trim: {free / GiB:.1f} GiB")

# "error" includes running out of disk. free already subtracts what these still need,
# so free > 0 means they all fit at once.
errored = [t for t in torrents if t.state == "error"]
if errored and free > 0 and not DRY_RUN:
    # The NFS server (ZFS) frees deleted space in the background, so restarting right
    # after a trim just hits the quota again. Wait until the space actually shows up.
    deadline = time.time() + 120
    while (disk_free := shutil.disk_usage(DOWNLOADS).free) < pending and time.time() < deadline:
        time.sleep(5)
    if disk_free < pending:
        print(f"Only {disk_free / GiB:.1f} GiB actually free so far, "
              f"{pending / GiB:.1f} GiB needed: leaving errored torrents for the next run")
        errored = []
if errored and free > 0:
    for t in errored:
        print(f"{ACT}START {t.name[:60]} ({t.amount_left / GiB:.1f} GiB left)")
    if not DRY_RUN:
        client.torrents_start(torrent_hashes=[t.hash for t in errored])
elif errored:
    print(f"{len(errored)} errored torrents left stopped: they don't all fit yet")

# Write then rename, so a crash mid-write can't corrupt the history.
tmp = HISTORY_FILE + ".tmp"
try:
    with open(tmp, "w") as f:
        json.dump(new_history, f)
    os.replace(tmp, HISTORY_FILE)
except OSError as e:
    print(f"WARNING: could not save seed history: {e!r}")
    try:
        os.remove(tmp)
    except OSError:
        pass
