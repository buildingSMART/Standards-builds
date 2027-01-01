"""Upload the site to a Bunny storage zone and purge the CDN cache.

The zone keeps the commit it holds in deployed-commit.txt. A run sends only
the changes between that commit and the current one, so a missed run is made
up for by the next. With --all, or without a usable commit, every file is
uploaded.

Environment:
    BUNNY_STORAGE_ZONE   name of the storage zone
    BUNNY_STORAGE_KEY    password of the storage zone
    BUNNY_PULL_ZONE_ID   pull zone to purge (optional)
    BUNNY_API_KEY        API key for the purge (optional)
"""

import argparse
import http.client
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

EXCLUDED = (".git/", ".github/", "scripts/", "_site/")
MARKER = "deployed-commit.txt"
RESERVED = ("index.html", MARKER)  # written by this script, never taken from the checkout
PROGRESS_SECONDS = 60
NO_DELETES = "every file is uploaded, files removed from the repository stay in the zone"
local = threading.local()
lock = threading.Lock()
failures = []
progress = {"done": 0, "total": 0, "retries": 0, "start": 0.0, "shown": 0.0}


def connection(host, scheme, fresh=False):
    if fresh or getattr(local, "host", None) != host:
        cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
        local.conn, local.host = cls(host, timeout=300), host
    return local.conn


def request(method, host, path, key, body=None, scheme="https", want_body=False):
    """Send one request with retries; return the last HTTP status (0 when none came).

    body is a file path or bytes. With want_body the result is (status, response body).
    """
    status, answer = 0, b""
    for attempt in range(4):
        try:
            conn = connection(host, scheme, fresh=attempt > 0)
            headers = {"AccessKey": key}
            if body is None:
                if method != "GET":
                    headers["Content-Length"] = "0"
                conn.request(method, path, headers=headers)
            elif isinstance(body, bytes):
                headers["Content-Type"] = "application/octet-stream"
                conn.request(method, path, body=body, headers=headers)
            else:
                headers["Content-Type"] = "application/octet-stream"
                headers["Content-Length"] = str(body.stat().st_size)
                with open(body, "rb") as handle:
                    conn.request(method, path, body=handle, headers=headers)
            response = conn.getresponse()
            answer = response.read()
            status = response.status
            if status < 500 and status != 429:
                break
        except (OSError, http.client.HTTPException) as error:
            status, answer = 0, b""
            local.error = f"{type(error).__name__}: {error}"
        if attempt < 3:
            with lock:
                progress["retries"] += 1
            time.sleep(2 * (attempt + 1))
    return (status, answer) if want_body else status


def outcome(status):
    """Words for the status that request() just returned in this thread."""
    return f"HTTP {status}" if status else local.error


def tick():
    """Count one finished file and print a progress line once a minute."""
    with lock:
        progress["done"] += 1
        now = time.monotonic()
        if now - progress["shown"] < PROGRESS_SECONDS:
            return
        progress["shown"] = now
        rate = progress["done"] / max(now - progress["start"], 0.001)
        print(f"{progress['done']} of {progress['total']} done, {rate:.0f} per second, "
              f"{progress['retries']} retries, {len(failures)} failed", flush=True)


def have_commit(root, commit):
    return subprocess.run(
        ["git", "cat-file", "-e", f"{commit}^{{commit}}"], cwd=root,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ).returncode == 0


def deployed_commit(root, host, zone, key, scheme):
    """Return the commit the zone holds if it is usable here, else None (with the reason printed)."""
    status, answer = request("GET", host, "/" + quote(f"{zone}/{MARKER}"), key, None, scheme,
                             want_body=True)
    if status == 404:
        print(f"no {MARKER} in the zone yet")
        return None
    if status != 200:
        raise SystemExit(f"FAILED reading {MARKER}: {outcome(status)}")
    commit = answer.decode("ascii", "replace").strip()
    if len(commit) != 40 or any(char not in "0123456789abcdef" for char in commit):
        print(f"::warning::{MARKER} does not hold a commit: {NO_DELETES}")
        return None
    said = ""
    for wait in (0, 5, 15):
        if have_commit(root, commit):
            return commit
        time.sleep(wait)
        # A shallow checkout has only the newest commit; fetch the one the zone holds.
        said = subprocess.run(
            ["git", "fetch", "--quiet", "--depth", "1", "origin", commit], cwd=root,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        ).stderr.decode(errors="replace").strip()
    if have_commit(root, commit):
        return commit
    print(f"::warning::the zone holds {commit[:9]}, which cannot be fetched: {NO_DELETES}")
    print(said)
    return None


def included(path):
    return not any(path.startswith(prefix) for prefix in EXCLUDED)


def changed_files(root, before, after):
    """Return (to upload, to delete) for the commits before..after."""
    output = subprocess.run(
        ["git", "-c", "core.quotePath=false", "diff", "--no-renames", "--name-status", "-z",
         before, after],
        cwd=root, check=True, stdout=subprocess.PIPE,
    ).stdout.decode()
    fields = output.split("\0")
    upload, delete = [], []
    for status, path in zip(fields[0::2], fields[1::2]):
        if not included(path):
            continue
        (delete if status == "D" else upload).append(path)
    return upload, delete


def all_files(root):
    output = subprocess.run(
        ["git", "-c", "core.quotePath=false", "ls-files", "-z"],
        cwd=root, check=True, stdout=subprocess.PIPE,
    ).stdout.decode()
    return [path for path in output.split("\0") if path and included(path)]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--index", type=Path, required=True,
                        help="generated front page, uploaded as index.html")
    parser.add_argument("--before", help="compare with this commit instead of the one the zone holds")
    parser.add_argument("--all", action="store_true", help="upload every file")
    parser.add_argument("--threads", type=int, default=64)
    args = parser.parse_args(argv)

    zone = os.environ["BUNNY_STORAGE_ZONE"]
    key = os.environ["BUNNY_STORAGE_KEY"].strip()
    # storage.bunnycdn.com serves zones whose main region is Germany; others have their own host.
    host = os.environ.get("BUNNY_STORAGE_HOST") or "storage.bunnycdn.com"
    scheme = os.environ.get("BUNNY_SCHEME", "https")  # http only in the tests
    root = args.root.resolve()

    after = subprocess.run(["git", "rev-parse", "HEAD^{commit}"], cwd=root, check=True,
                           stdout=subprocess.PIPE).stdout.decode().strip()
    if args.before:
        before = args.before if have_commit(root, args.before) else None
    else:
        before = deployed_commit(root, host, zone, key, scheme)
    if before is None:
        print("uploading every file")
        upload, delete = all_files(root), []
    else:
        print(f"the zone holds {before[:9]}, sending the changes up to {after[:9]}")
        upload, delete = changed_files(root, before, after)
        if args.all:
            upload = all_files(root)  # every file, and still the deletions
    upload = [path for path in upload if path not in RESERVED]
    delete = [path for path in delete if path not in RESERVED]
    print(f"{len(upload)} files to upload, {len(delete)} to delete, plus index.html", flush=True)

    def send(path, source):
        status = request("PUT", host, "/" + quote(f"{zone}/{path}"), key, source, scheme)
        if status not in (200, 201):
            with lock:
                failures.append(f"upload {path}: {outcome(status)}")
        tick()

    def remove(path):
        status = request("DELETE", host, "/" + quote(f"{zone}/{path}"), key, None, scheme)
        if status not in (200, 404):
            with lock:
                failures.append(f"delete {path}: {outcome(status)}")
        tick()

    progress.update(done=0, total=len(upload) + len(delete) + 1, retries=0)
    progress["start"] = progress["shown"] = time.monotonic()
    with ThreadPoolExecutor(args.threads) as pool:
        jobs = {pool.submit(send, path, root / path): path for path in upload}
        jobs.update({pool.submit(remove, path): path for path in delete})
    # An error that send and remove did not foresee must not pass for a success.
    failures.extend(f"{path}: {job.exception()!r}" for job, path in jobs.items() if job.exception())
    # The front page last, so it never points at files that are not there yet.
    send("index.html", args.index)
    minutes = (time.monotonic() - progress["start"]) / 60
    print(f"{progress['done']} of {progress['total']} done in {minutes:.1f} minutes, "
          f"{progress['retries']} retries, {len(failures)} failed", flush=True)

    for line in failures[:50]:
        print("FAILED", line)
    if failures:
        print(f"{len(failures)} failures; {MARKER} and the cache were left as they were")
        return 1
    # Only now does the zone hold this commit completely.
    status = request("PUT", host, "/" + quote(f"{zone}/{MARKER}"), key, (after + "\n").encode(), scheme)
    if status not in (200, 201):
        print(f"FAILED writing {MARKER}: {outcome(status)}")
        return 1

    api_key = os.environ.get("BUNNY_API_KEY", "").strip()
    pull_zone = os.environ.get("BUNNY_PULL_ZONE_ID")
    if api_key and pull_zone:
        api_host = os.environ.get("BUNNY_API_HOST") or "api.bunny.net"
        status = request("POST", api_host, f"/pullzone/{pull_zone}/purgeCache", api_key, None, scheme)
        if status not in (200, 204):
            print(f"FAILED purge of pull zone {pull_zone}: {outcome(status)}")
            return 1
        print(f"purged the cache of pull zone {pull_zone}")
    else:
        print("::warning::no BUNNY_API_KEY / BUNNY_PULL_ZONE_ID: cache not purged")
    print("done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
