"""Free up space by deleting the seeding torrents with the lowest ratio gain per day.

Torrents that share files on disk (qui cross-seeds are hardlinks to the original's
files) form a group, and a group is kept or deleted as one item: deleting part of
it frees nothing. Its origin is the member without the cross-seed tag; the origin's
pool and minimums decide for the whole group, since cross-seeds downloaded nothing
and have no requirements. A group whose origin is gone is owned by its cross-seeds,
which can be deleted at any time.

Ratio/day is measured over the recent window: the upload per day of every member,
added up, divided by the group's size. Cross-seeded content scores higher because
it seeds in more places. A group's space is split evenly between its members, each
share counting toward that member's pool, so pools show each tracker's seeding
presence and still add up to the real disk use. While free space is below MIN_FREE,
delete from whichever pool uses the most space, lowest ratio/day first, until
TARGET_FREE is reached. With equal shares, this keeps every tracker at ~1/N of the
space. Groups whose origin hasn't met its tracker's minimums (ratio or seed time)
are never deleted.

Torrents not in POOLS are assumed public and go in the PUBLIC pool, which is
trimmed before any tracker pool. Groups whose origin qBittorrent flags as private
are left alone and warned about instead, since that usually means a private
tracker is missing a pool.

Free space counts every incomplete torrent's remaining bytes, whatever its state,
so queued, stopped and errored downloads still push trimming. Once everything
still downloading fits, errored torrents (e.g. from a full disk) are started again.
"""

import json
import os
import shutil
import time
from collections import Counter, defaultdict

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
# qui tags every cross-seed it adds, and puts it in "<category>.cross"
CROSS_TAG, CROSS_SUFFIX = "cross-seed", ".cross"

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


def pool_cfg(t):
    """The pool a torrent's own tags put it in; None for a private torrent with no pool."""
    return next((cfg for cfg in POOLS if cfg["tag"] in tags(t)),
                None if t.get("private") is True else PUBLIC)


def upload_per_day(t):
    # Baseline is the newest snapshot from before the window, so failed runs widen
    # the measurement. Without one (new torrent, lost history), use lifetime stats.
    older = [e for e in history.get(t.hash, []) if e["ts"] <= now - WINDOW_S]
    base = max(older, key=lambda e: e["ts"]) if older else {"up": 0, "st": 0}
    d_up, d_st = t.uploaded - base["up"], t.seeding_time - base["st"]
    return d_up / max(d_st / 86400, 1 / 24)  # floor at 1h so fresh torrents don't explode


def record_history(t):
    entries = history.get(t.hash, []) + [{"ts": now, "up": t.uploaded, "st": t.seeding_time}]
    new_history[t.hash] = [e for e in entries if e["ts"] >= now - HISTORY_KEEP_S]


def meets_minimums(t):
    cfg = pool_cfg(t)
    return cfg is not None and (t.ratio >= cfg["min_ratio"]
                                or t.seeding_time / 3600 >= cfg["min_seeding_hours"])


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


torrents = client.torrents_info()
for t in torrents:
    record_history(t)

# Group torrents that share any file on disk (same inode: hardlinked, or the same path).
parent = {t.hash: t.hash for t in torrents}


def find(h):
    while parent[h] != h:
        parent[h] = parent[parent[h]]
        h = parent[h]
    return h


disk_files = {}  # (dev, inode) -> {"size", "nlink", "paths", "hash"}
for t in torrents:
    for f in client.torrents_files(t.hash):
        path = os.path.join(t.save_path, f.name)
        try:
            st = os.stat(path)
        except OSError:  # not on disk (yet), e.g. still downloading to another folder
            continue
        key = (st.st_dev, st.st_ino)
        if key in disk_files:
            disk_files[key]["paths"].add(os.path.realpath(path))
            parent[find(t.hash)] = find(disk_files[key]["hash"])
        else:
            disk_files[key] = {"size": st.st_size, "nlink": st.st_nlink,
                               "paths": {os.path.realpath(path)}, "hash": t.hash}

group_members, group_files = defaultdict(list), defaultdict(list)
for t in torrents:
    group_members[find(t.hash)].append(t)
for f in disk_files.values():
    group_files[find(f["hash"])].append(f)


def share_pool(t, owner_pool):
    """The pool a member's share of its group's space counts toward.

    Members only count toward tracker pools: an origin that's public counts as
    public through owner_pool, and so does anything without a tracker pool yet
    (a cross-seed qbit-manage hasn't tagged, or one from a public tracker).
    """
    cfg = pool_cfg(t)
    return cfg["tag"] if cfg in POOLS else owner_pool


def build_group(members, files):
    origins = [t for t in members if CROSS_TAG not in tags(t)]
    owners = sorted(origins or members, key=lambda t: t.added_on)
    cfgs = [pool_cfg(t) for t in owners]
    pool = None if None in cfgs else cfgs[0]["tag"]
    size = max([sum(f["size"] for f in files)] + [t.size for t in members])
    counts = Counter(share_pool(t, pool) for t in members) if pool else {}
    return {
        "members": members,
        "owner": owners[0],
        "pool": pool,
        # pool tag -> fraction of the group's space it's charged, split evenly by member
        "shares": {tag: n / len(members) for tag, n in counts.items()},
        "complete": all(t.progress >= 1 for t in members),
        "on_disk": bool(files),
        "size": size,
        # a file's space only comes back once every link to it is gone, so links
        # outside the group (orphaned link trees, the media library) keep it
        "freed": sum(f["size"] for f in files if f["nlink"] <= len(f["paths"])),
        "ratio_day": sum(upload_per_day(t) for t in members) / max(size, 1),
        # cross-seeds downloaded nothing, so only origins have minimums
        "eligible": all(meets_minimums(t) for t in origins),
        "copied": all(t.category.removesuffix(CROSS_SUFFIX) != MANUAL_CATEGORY
                      or COPIED_TAG in tags(t) for t in owners),
    }


groups = [build_group(group_members[k], group_files[k]) for k in group_members]

unknown_private = [g for g in groups if g["pool"] is None]
if unknown_private:
    print(f"WARNING: {len(unknown_private)} private torrents match no pool and will never "
          "be trimmed - add a pool for their tracker:")
    for g in unknown_private:
        o = g["owner"]
        print(f"  {o.name[:60]} (tags: {o.tags or '-'})")

missing = [g for g in groups if g["complete"] and not g["on_disk"]]
if missing:
    print(f"WARNING: {len(missing)} complete torrents have no files on disk and are skipped:")
    for g in missing:
        print(f"  {g['owner'].name[:60]} ({g['owner'].state})")

# a group with members in several pools is listed in each of them
pools = []
for cfg in [PUBLIC] + POOLS:
    mine = [g for g in groups if cfg["tag"] in g["shares"]]
    pools.append({
        **cfg,
        "groups": sorted((g for g in mine if g["complete"]), key=lambda g: g["ratio_day"]),
        "downloading": [g for g in mine if not g["complete"]],
    })
public_pool = pools[0]


def deletable(g):
    return g["eligible"] and g["copied"] and g["freed"] > 0


def footprint(g):
    # bytes the group occupies (or will, once downloads finish) that deletion can free
    if not g["complete"]:
        return g["size"]
    return g["freed"] if g["copied"] else 0


def usage(p):
    return sum(footprint(g) * g["shares"][p["tag"]] for g in p["groups"] + p["downloading"])


def in_progress(p):
    return sum(g["size"] * g["shares"][p["tag"]] for g in p["downloading"])


def delete(p, g):
    """Delete every torrent in group g and their files. Returns whether it was deleted."""
    for q in pools:  # every pool it has a share in gives that share up
        q["groups"] = [x for x in q["groups"] if x is not g]
    o = g["owner"]
    sweeps = {t.content_path for t in g["members"] if safe_to_sweep(t.content_path, t.save_path)}
    print(f"{ACT}DELETE [{p['tag']}] {o.name[:60]} ({g['freed'] / GiB:.1f} GiB, "
          f"{g['ratio_day']:.4f} ratio/day, ratio {o.ratio:.2f})"
          f"{'' if o.content_path in sweeps else ' - no leftover sweep, not inside its own folder'}")
    for t in g["members"]:
        if t is not o:
            print(f"  with [{', '.join(sorted(tags(t))) or '-'}] {t.name[:60]} "
                  f"(ratio {t.ratio:.2f})")
    if DRY_RUN:
        return True
    hashes = [t.hash for t in g["members"]]
    try:
        # qBittorrent removes exactly the torrents' own files, so this is safe
        # even for torrents without a root folder
        client.torrents_delete(delete_local_files=True, torrent_hashes=hashes)
        # deletion is async: wait for qBittorrent to drop them before sweeping leftovers
        for _ in range(30):
            if not client.torrents_info(torrent_hashes=hashes):
                break
            time.sleep(1)
        # anything qBittorrent didn't own (unpacked archives etc.)
        for path in sweeps:
            if os.path.isdir(path):
                print(f"  removing leftovers: {path}")
                shutil.rmtree(path, ignore_errors=True)  # qBittorrent may still be deleting underneath
    except Exception as e:
        print(f"  ERROR deleting: {e!r}")
        return False
    return True


for p in pools:
    # each group is listed once, under its origin's pool; a member's row shows its own
    # share of the space, which counts toward that member's pool
    owned = [g for g in p["groups"] if g["pool"] == p["tag"]]
    elsewhere = sum(round(g["shares"][p["tag"]] * len(g["members"]))
                    for g in p["groups"] if g["pool"] != p["tag"])
    print(f"\n=== {p['tag']}: {len(owned)} complete"
          f"{f' + {elsewhere} cross-seeds' if elsewhere else ''}, "
          f"{usage(p) / GiB:.1f} GiB, {in_progress(p) / GiB:.1f} GiB downloading ===")
    print(f"{'Name':<50} {'GiB':>7} {'Ratio/day':>9} {'Ratio':>6} {'Hours':>7}  Eligible")
    for g in reversed(owned):
        o, member_gib = g["owner"], footprint(g) / len(g["members"]) / GiB
        # ratio/day here is the whole group's, which trimming goes by
        print(f"{o.name[:49]:<50} {member_gib:>7.1f} {g['ratio_day']:>9.4f} "
              f"{o.ratio:>6.2f} {o.seeding_time / 3600:>7.1f}  {g['eligible']}")
        for t in g["members"]:
            if t is not o:  # ratio/day here is this member's part of the group's
                label = f"  + {share_pool(t, g['pool'])} cross-seed"
                print(f"{label:<50} {member_gib:>7.1f} "
                      f"{upload_per_day(t) / max(g['size'], 1):>9.4f} "
                      f"{t.ratio:>6.2f} {t.seeding_time / 3600:>7.1f}")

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
        candidates = [p for p in pools if any(deletable(g) for g in p["groups"])]
        if not candidates:
            print(f"WARNING: still {(TARGET_FREE - free) / GiB:.1f} GiB short of target, "
                  "but no eligible torrents remain")
            break
        # public goes first; then equal shares -> biggest user gives up space
        p = public_pool if public_pool in candidates else max(candidates, key=usage)
        g = next(g for g in p["groups"] if deletable(g))
        if delete(p, g):
            free += g["freed"]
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
