"""Copy completed 'manual' torrents to the media share, then tag them 'copied'.

The trim script only deletes manual torrents once they carry the tag, so the
copy on the media share is the one that's kept. Copies are staged in a
.partial-<hash> folder and renamed into place, so nothing half-copied is ever
tagged. Untagged torrents are retried on the next pass.
"""
import os
import shutil
import time

from qbittorrentapi import Client

CATEGORY = "manual"
TAG = "copied"
DEST = "/media/downloads/torrent/complete/manual"
INTERVAL = 30

username, password = os.getenv("QBT_USER"), os.getenv("QBT_PASS")
if not (username and password):
    raise ValueError("QBT_USER and QBT_PASS env vars must be set")
client = Client(host="qbittorrent.media.svc.cluster.local", port=8080,
                username=username, password=password)


warned = set()  # hashes already reported as conflicting, so the log isn't spammed


def matches(name, size):
    path = os.path.join(DEST, name)
    return os.path.isfile(path) and os.path.getsize(path) == size


def copy(t):
    # only files selected for download; unticked files never exist on disk
    selected = [f for f in client.torrents_files(t.hash) if f.priority > 0]
    files = [f.name for f in selected]
    tops = sorted({f.split("/")[0] for f in files})
    existing = [x for x in tops if os.path.lexists(os.path.join(DEST, x))]
    if existing:
        # e.g. copied by hand before this existed. Only trust it if every file is
        # there at full size: tagging lets trim delete the source.
        missing = [f.name for f in selected if not matches(f.name, f.size)]
        if missing:
            if t.hash not in warned:
                warned.add(t.hash)
                print(f"CONFLICT {t.name}: {', '.join(existing)} already at destination "
                      f"but {len(missing)} file(s) missing or different size "
                      f"(e.g. {missing[0]}); not tagging, resolve by hand")
            return
        print(f"SKIP {t.name}: already at destination ({', '.join(existing)})")
    else:
        print(f"COPY {t.name}")
        staging = os.path.join(DEST, f".partial-{t.hash}")
        shutil.rmtree(staging, ignore_errors=True)
        for f in files:
            dst = os.path.join(staging, f)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copyfile(os.path.join(t.save_path, f), dst)
        for x in tops:
            os.rename(os.path.join(staging, x), os.path.join(DEST, x))
        os.rmdir(staging)
        print(f"  done: {', '.join(tops)}")
    client.torrents_add_tags(tags=TAG, torrent_hashes=t.hash)


os.makedirs(DEST, exist_ok=True)
# leftovers from a copy interrupted by a restart
for name in os.listdir(DEST):
    if name.startswith(".partial-"):
        print(f"Removing stale {name}")
        shutil.rmtree(os.path.join(DEST, name))

print(f"Watching category '{CATEGORY}' -> {DEST} every {INTERVAL}s")
while True:
    try:
        torrents = client.torrents_info(category=CATEGORY, status_filter="completed")
    except Exception as e:
        print(f"ERROR listing torrents: {e!r}")
        torrents = []
    for t in torrents:
        if TAG in t.tags.split(", "):
            continue
        try:  # per torrent, so one stuck torrent doesn't block the rest
            copy(t)
        except Exception as e:
            # e.g. still being moved out of the incomplete folder; retried next pass
            print(f"ERROR copying {t.name}: {e!r}")
    time.sleep(INTERVAL)
