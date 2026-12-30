#!/usr/bin/env python3
"""card-import: copy Insta360 SD cards to a drive, verified, with progress on a Pironman 5 screen.

Runs all the time as card-import.service and looks for a card every 2 seconds:
  detect -> mount read-only -> list every file -> copy -> re-read card and drive, compare
  SHA-256 -> list the card again -> unmount -> "SAFE TO REMOVE".

Rules:
  - The card is only ever mounted read-only. Nothing on it is changed or deleted.
  - Every file is copied, whatever its type. A folder that can't be listed is an error, not a skip.
  - An existing file on the drive is never overwritten: same name + different content = both kept
    (the new one gets "~<first 8 of its SHA-256>" in its name).
  - "SAFE TO REMOVE" only appears when every file on the card has a verified copy.
  - Screen and phone alerts are extras: if they fail, the import carries on.
"""
import argparse
import glob
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

# install.sh sets the first three in the service file.
DEST = os.environ.get("CARD_IMPORT_DEST", "/srv/insta360")
UID = int(os.environ.get("CARD_IMPORT_UID", "1000"))
GID = int(os.environ.get("CARD_IMPORT_GID", "1000"))
RESERVE = int(os.environ.get("CARD_IMPORT_RESERVE_GB", "50")) * 10**9
MOUNT = "/run/card-import/card"
STATE = "/var/lib/card-import"
MARKER = ".card-import"  # folder in DEST; missing = the drive isn't mounted, so refuse to copy
CHUNK = 8 * 1024 * 1024
SMALL = 10 * 1024 * 1024  # files below this are always re-hashed, even if seen before
PIRONMAN = "http://127.0.0.1:34001/api/v1.0"
I2C_BUS = int(os.environ.get("CARD_IMPORT_I2C_BUS", "1"))
FONTS = ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
         "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
FOOTAGE = (".insv", ".insp", ".lrv")

log = logging.getLogger("card-import")
stopping = threading.Event()


class ImportFailed(Exception):
    """Something the user has to know about. The text fits on the screen."""


class Stopped(Exception):
    pass


# ---------------------------------------------------------------- screen

class Oled:
    """The Pironman 5's 128x64 SSD1306 screen on I2C. Needs Pillow and smbus2."""
    ADDRESS = 0x3C
    SETUP = (0xAE, 0xD5, 0x80, 0xA8, 0x3F, 0xD3, 0x00, 0x40, 0x8D, 0x14, 0x20, 0x00, 0xA1, 0xC8,
             0xDA, 0x12, 0x81, 0xCF, 0xD9, 0xF1, 0xDB, 0x40, 0xA4, 0xA6, 0xAF)

    def __init__(self, rotation=0):
        try:
            from smbus2 import SMBus
        except ImportError:  # installed without Docker: Pironman's own Python has both libraries
            sys.path += glob.glob("/opt/pironman5/venv/lib/python3*/site-packages")
            from smbus2 import SMBus
        self.rotation = rotation
        self.bus = SMBus(I2C_BUS)
        self.command(*self.SETUP)

    def command(self, *codes):
        for code in codes:
            self.bus.write_byte_data(self.ADDRESS, 0x00, code)

    def show(self, image):
        px = image.rotate(self.rotation).load()
        data = [sum(1 << bit for bit in range(8) if px[x, page * 8 + bit])
                for page in range(8) for x in range(128)]
        self.command(0x21, 0, 127, 0x22, 0, 7)
        for i in range(0, len(data), 16):
            self.bus.write_i2c_block_data(self.ADDRESS, 0x40, data[i:i + 16])

    def close(self):
        self.bus.close()


def render(title, big, detail="", percent=None):
    """Draw one screen as a 128x64 black and white picture."""
    from PIL import Image, ImageDraw, ImageFont

    def font(size):
        for path in FONTS:
            if os.path.exists(path):
                return ImageFont.truetype(path, size)
        return ImageFont.load_default(size)

    image = Image.new("1", (128, 64))
    d = ImageDraw.Draw(image)
    d.fontmode = "1"

    def line(text, y, sizes, fill=1):
        f = next((f for f in map(font, sizes) if d.textlength(text, font=f) <= 126), font(sizes[-1]))
        d.text((64, y), text, font=f, fill=fill, anchor="mm")

    d.rectangle((0, 0, 127, 13), fill=1)
    line(title, 7, (10, 9), fill=0)
    line(big, 26 if percent is not None else 32, (15, 14, 13, 12, 11, 10, 9))
    if percent is not None:
        d.rectangle((0, 37, 127, 46), outline=1)
        d.rectangle((0, 37, int(127 * min(percent, 100) / 100), 46), fill=1)
    line(detail, 56, (10, 9, 8))
    return image


class Screen:
    """Borrows the Pironman OLED: turns its stats page off, draws ours, then gives it back."""

    def __init__(self, enabled=True):
        self.enabled = enabled
        self.flag = os.path.join(STATE, "screen-borrowed")
        self.lock = threading.Lock()
        self.dev = None
        self.lines = None
        self.thread = None
        self.done = threading.Event()

    def _api(self, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"{PIRONMAN}/{path}", data=data,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.load(r)

    def recover(self):
        """Give the screen back if an earlier run (or a power cut) never did."""
        if self.enabled and os.path.exists(self.flag):
            try:
                self._api("set-oled-enable", {"enable": True})
                os.unlink(self.flag)
            except Exception as e:
                log.warning("could not give the screen back: %s", e)

    def borrow(self):
        if not self.enabled or self.thread:
            return
        try:
            system = self._api("get-config")["data"]["system"]
            if not system.get("oled_enable", True):
                log.info("screen is switched off in the Pironman settings, leaving it off")
                return
            open(self.flag, "w").close()
            self._api("set-oled-enable", {"enable": False})
            time.sleep(1.5)  # let Pironman's last delayed draw finish
            self.dev = Oled(system.get("oled_rotation", 0))
            self.done.clear()
            self.thread = threading.Thread(target=self._loop, daemon=True)
            self.thread.start()
        except Exception as e:
            log.warning("no screen: %s", e)
            self.recover()

    def show(self, title, big, detail="", percent=None):
        with self.lock:
            self.lines = (title, big, detail, percent)

    def _loop(self):
        last = None
        while not self.done.wait(0.5):
            with self.lock:
                now = self.lines
            if now is None or now == last:
                continue
            try:
                self.dev.show(render(*now))
                last = now
            except Exception as e:
                log.warning("screen: %s", e)
                self.done.wait(5)

    def give_back(self):
        if self.thread:
            self.done.set()
            self.thread.join(5)
            self.thread = None
            self.dev.close()
            self.lines = None
        self.recover()


def notify(title, text, priority="default"):
    url, token = os.environ.get("NTFY_URL"), os.environ.get("NTFY_TOKEN")
    if not url:
        return
    try:
        # Own User-Agent: Cloudflare, if it sits in front of ntfy, rejects Python's default one.
        headers = {"Title": title, "Priority": priority, "User-Agent": "card-import/1.0"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(url, data=text.encode(), headers=headers)
        urllib.request.urlopen(req, timeout=15).close()
    except Exception as e:
        log.warning("phone alert failed: %s", e)


# ---------------------------------------------------------------- import

def human(n):
    return f"{n / 1e9:.1f} GB" if n >= 1e9 else f"{n / 1e6:.0f} MB"


def list_files(root):
    """Every regular file under root as {relative path: (size, mtime_ns)}. Any error is raised."""
    def fail(e):
        raise e
    found = {}
    for folder, dirs, names in os.walk(root, onerror=fail):
        for name in dirs + names:
            path = os.path.join(folder, name)
            if os.path.islink(path):
                raise ImportFailed("Odd file on card")
        for name in names:
            path = os.path.join(folder, name)
            st = os.stat(path)
            found[os.path.relpath(path, root)] = (st.st_size, st.st_mtime_ns)
    return found


def is_insta360(root, label):
    if label.lower().startswith("insta360"):
        return True
    for folder in glob.glob(os.path.join(glob.escape(root), "DCIM", "Camera*")):
        if any(n.lower().endswith(FOOTAGE) for n in os.listdir(folder)):
            return True
    return False


def hash_file(path, tick=lambda n: None):
    """SHA-256 read from the device itself, not from Linux's memory cache."""
    h = hashlib.sha256()
    with open(path, "rb", buffering=0) as f:
        os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
        while chunk := f.read(CHUNK):
            if stopping.is_set():
                raise Stopped
            h.update(chunk)
            tick(len(chunk))
        os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
    return h.hexdigest()


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Importer:
    def __init__(self, src, dest_root, card_id, label, show=lambda *a, **k: None):
        self.src, self.root, self.card, self.show = src, dest_root, card_id, show
        marker = os.path.join(dest_root, MARKER)
        if not os.path.isdir(marker):
            raise ImportFailed("Media drive missing")
        name = re.sub(r"[^A-Za-z0-9 ._-]", "_", label).strip(" .")
        self.folder = name if name.lower().startswith("insta360") else "Insta360"
        self.db = sqlite3.connect(os.path.join(marker, "index.sqlite"))
        self.db.execute("""CREATE TABLE IF NOT EXISTS files(
            card TEXT, path TEXT, size INTEGER, mtime INTEGER, sha256 TEXT, dest TEXT,
            verified INTEGER, at TEXT, PRIMARY KEY(card, path, size, mtime))""")
        self.db.commit()
        self.started = self.done = self.total = 0
        self.duplicates = set()

    def close(self):
        self.db.close()

    # -- bookkeeping
    def row(self, rel, meta):
        return self.db.execute("SELECT sha256, dest, verified FROM files WHERE card=? AND path=? "
                               "AND size=? AND mtime=?", (self.card, rel, *meta)).fetchone()

    def save(self, rel, meta, sha, dest, verified):
        self.db.execute("INSERT OR REPLACE INTO files VALUES(?,?,?,?,?,?,?,?)",
                        (self.card, rel, *meta, sha, dest, int(verified),
                         time.strftime("%Y-%m-%dT%H:%M:%S%z")))
        self.db.commit()

    def forget(self, rel, meta):
        self.db.execute("DELETE FROM files WHERE card=? AND path=? AND size=? AND mtime=?",
                        (self.card, rel, *meta))
        self.db.commit()

    def dest_ok(self, dest, size):
        try:
            return os.stat(os.path.join(self.root, dest)).st_size == size
        except FileNotFoundError:
            return False

    def duplicate(self, rel, size, sha):
        """Archive path of an intact copy with the same content under another name, or None.

        Small files are exempt: a camera writes many tiny or empty ones that are alike but belong to
        different recordings.
        """
        if size < SMALL:
            return None
        own = os.path.join(self.folder, rel)
        for (dest,) in self.db.execute("SELECT DISTINCT dest FROM files WHERE sha256=? AND size=? "
                                       "AND dest<>?", (sha, size, own)).fetchall():
            if self.dest_ok(dest, size) and hash_file(os.path.join(self.root, dest)) == sha:
                return dest
        return None

    def shared(self, rel, meta, dest):
        """Does another indexed file rely on this archive copy?"""
        return self.db.execute("SELECT 1 FROM files WHERE dest=? AND NOT (card=? AND path=? AND size=? "
                               "AND mtime=?)", (dest, self.card, rel, *meta)).fetchone() is not None

    def progress(self, title, total):
        self.title, self.total, self.done, self.started = title, total, 0, time.monotonic()
        self.tick(0)

    def tick(self, n):
        self.done += n
        pct = 100 * self.done / self.total if self.total else 100
        took = time.monotonic() - self.started
        left = ""
        if self.done and took > 10:
            secs = took * (self.total - self.done) / self.done
            left = f"{secs / 60:.0f} min left" if secs >= 60 else "under 1 min left"
        self.show("INSTA360 IMPORT", f"{self.title} {int(pct)}%", left or human(self.total), int(pct))

    # -- steps
    def makedirs(self, path):
        missing = []
        while not os.path.isdir(path):
            missing.append(path)
            path = os.path.dirname(path)
        for p in reversed(missing):
            os.mkdir(p, 0o775)
            self.chown(p)
            fsync_dir(os.path.dirname(p))

    @staticmethod
    def chown(path):
        if os.geteuid() == 0:
            os.chown(path, UID, GID)

    def copy(self, rel, meta):
        """Copy one file; returns (sha256, path in the archive). Never replaces a file."""
        source = os.path.join(self.src, rel)
        want = os.path.join(self.root, self.folder, rel)
        self.makedirs(os.path.dirname(want))
        part = want + ".partial"
        h, copied = hashlib.sha256(), 0
        try:
            with open(source, "rb", buffering=0) as i, open(part, "wb", buffering=0) as o:
                # Read the next chunk while writing this one, and start each write-out right away
                # (DONTNEED) so the drive works steadily instead of in bursts.
                with ThreadPoolExecutor(1) as reader:
                    ahead = reader.submit(i.read, CHUNK)
                    while chunk := ahead.result():
                        if stopping.is_set():
                            raise Stopped
                        ahead = reader.submit(i.read, CHUNK)
                        h.update(chunk)
                        view = memoryview(chunk)
                        while view:
                            view = view[o.write(view):]
                        copied += len(chunk)
                        for f in (i, o):
                            os.posix_fadvise(f.fileno(), 0, copied, os.POSIX_FADV_DONTNEED)
                        self.tick(len(chunk))
                os.fsync(o.fileno())
            if copied != meta[0]:
                raise ImportFailed("Card read too short")
            os.utime(part, ns=(meta[1], meta[1]))
            self.chown(part)
            sha = h.hexdigest()
            twin = self.duplicate(rel, meta[0], sha)
            if twin:
                os.unlink(part)
                log.info("duplicate, not kept twice: %s = %s", rel, twin)
                self.duplicates.add(rel)
                return sha, twin
            final = want
            if os.path.lexists(final):
                if os.path.getsize(final) == meta[0] and hash_file(final) == sha:
                    os.unlink(part)
                    self.duplicates.add(rel)
                    return sha, os.path.relpath(final, self.root)
                stem, ext = os.path.splitext(want)
                final = f"{stem}~{sha[:8]}{ext}"
                if os.path.lexists(final):
                    if os.path.getsize(final) == meta[0] and hash_file(final) == sha:
                        os.unlink(part)
                        self.duplicates.add(rel)
                        return sha, os.path.relpath(final, self.root)
                    raise ImportFailed("Name clash on drive")
            os.rename(part, final)
            fsync_dir(os.path.dirname(final))
            return sha, os.path.relpath(final, self.root)
        except BaseException:
            if os.path.exists(part):
                os.unlink(part)
            raise

    def verify(self, rel, meta, sha, dest):
        """Read the card again and the drive for the first time; both must match the copy's hash."""
        with ThreadPoolExecutor(1) as pool:
            drive = pool.submit(hash_file, os.path.join(self.root, dest))
            card = hash_file(os.path.join(self.src, rel), self.tick)
            return card == sha == drive.result()

    def run(self):
        self.show("INSTA360 IMPORT", "Reading card", "")
        files = list_files(self.src)
        size = sum(s for s, _ in files.values())
        log.info("card %s: %d files, %s", self.card, len(files), human(size))
        self.show("INSTA360 IMPORT", f"{len(files)} files", human(size))

        def finished(rel):
            meta, row = files[rel], self.row(rel, files[rel])
            return bool(row and row[2] and meta[0] >= SMALL and self.dest_ok(row[1], meta[0]))

        todo = [r for r in sorted(files) if not finished(r)]
        to_copy = []
        for rel in todo:
            row = self.row(rel, files[rel])
            if not (row and self.dest_ok(row[1], files[rel][0])):
                to_copy.append(rel)
        need = sum(files[r][0] for r in to_copy)
        if shutil.disk_usage(self.root).free < need + RESERVE:
            raise ImportFailed("Drive too full")
        new = sum(1 for r in to_copy)
        log.info("%d to copy (%s), %d to verify, %d done earlier",
                 new, human(need), len(todo), len(files) - len(todo))

        self.progress("Copying", need)
        for rel in to_copy:
            sha, dest = self.copy(rel, files[rel])
            self.save(rel, files[rel], sha, dest, False)

        self.progress("Verifying", sum(files[r][0] for r in todo))
        for rel in todo:
            for attempt in (1, 2, 3):
                sha, dest, _ = self.row(rel, files[rel])
                if self.verify(rel, files[rel], sha, dest):
                    self.save(rel, files[rel], sha, dest, True)
                    break
                # The bad copy stays on the drive under a clear name; nothing is thrown away.
                log.error("checksum mismatch (try %d): %s", attempt, rel)
                full = os.path.join(self.root, dest)
                if not self.shared(rel, files[rel], dest):
                    os.rename(full, f"{full}.bad-{int(time.time())}-{attempt}")
                self.forget(rel, files[rel])
                if attempt == 3:
                    raise ImportFailed("Checksum mismatch")
                sha, dest = self.copy(rel, files[rel])
                self.save(rel, files[rel], sha, dest, False)

        # Last word: list the card again and demand a verified copy of every single file.
        self.show("INSTA360 IMPORT", "Final check", "")
        again = list_files(self.src)
        if again != files:
            raise ImportFailed("Card changed mid-copy")
        for rel, meta in again.items():
            row = self.row(rel, meta)
            if not (row and row[2] and self.dest_ok(row[1], meta[0])):
                raise ImportFailed("A file is missing")
        dup = sum(files[r][0] for r in self.duplicates)
        return {"files": len(files), "bytes": size, "new": new - len(self.duplicates),
                "new_bytes": need - dup, "duplicates": len(self.duplicates)}


# ---------------------------------------------------------------- card slot

def probe(dev):
    """{TYPE, LABEL, UUID, ...} read from the device itself (lsblk needs udev, which containers lack)."""
    out = subprocess.run(["blkid", "-p", "-o", "export", dev], capture_output=True, text=True, timeout=30)
    pairs = (line.split("=", 1) for line in out.stdout.splitlines() if "=" in line)
    return {k: re.sub(r"\\(.)", r"\1", v) for k, v in pairs}


def mounted():
    with open("/proc/self/mounts") as f:
        return {line.split()[0] for line in f}


def find_card(sys_block="/sys/block"):
    """(device, filesystem id, label) of the camera card's partition in the SD slot, or None."""
    for disk in sorted(glob.glob(f"{sys_block}/mmcblk[0-9]*")):
        name = os.path.basename(disk)
        if not re.fullmatch(r"mmcblk\d+", name):
            continue  # eMMC boot areas
        parts = sorted(os.path.basename(p) for p in glob.glob(f"{disk}/{name}p[0-9]*")) or [name]
        found = {f"/dev/{p}": probe(f"/dev/{p}") for p in parts}
        # A card with other filesystems holds an operating system, maybe the one we run on. Besides,
        # even a read-only mount of ext4 can write to the card (journal replay).
        if any(i.get("TYPE") not in ("exfat", "vfat", None) for i in found.values()):
            continue
        if mounted() & set(found):
            continue
        for dev, info in found.items():
            if info.get("TYPE"):
                return dev, info.get("UUID", "no-id"), info.get("LABEL", "")
    return None


def unmount():
    if os.path.ismount(MOUNT):
        if subprocess.run(["umount", MOUNT], capture_output=True).returncode:
            subprocess.run(["umount", "-l", MOUNT], capture_output=True)


def wait_removed(dev):
    while os.path.exists(dev) and not stopping.is_set():
        stopping.wait(1)


def handle(dev, card_id, label, screen):
    log.info("card detected: %s label=%r id=%s", dev, label, card_id)
    screen.borrow()
    screen.show("SD CARD", "Card detected", label)
    importer = None
    try:
        os.makedirs(MOUNT, exist_ok=True)
        r = subprocess.run(["mount", "-o", "ro,nosuid,nodev,noexec", dev, MOUNT],
                           capture_output=True, text=True)
        if r.returncode:
            log.error("mount: %s", r.stderr.strip())
            raise ImportFailed("Can't read card")
        if not is_insta360(MOUNT, label):
            log.info("not an Insta360 card, leaving it alone")
            unmount()
            screen.show("SD CARD", "Not Insta360", "Nothing copied")
            for _ in range(20):
                if not os.path.exists(dev) or stopping.wait(1):
                    break
            screen.give_back()
            wait_removed(dev)
            return
        importer = Importer(MOUNT, DEST, card_id, label, screen.show)
        t0 = time.monotonic()
        res = importer.run()
        importer.close()
        importer = None
        unmount()
        mins = (time.monotonic() - t0) / 60
        text = (f"{res['files']} files ({human(res['bytes'])}) on the card, all verified. "
                f"{res['new']} new ({human(res['new_bytes'])}), {mins:.0f} min.")
        if res["duplicates"]:
            text += f" {res['duplicates']} duplicates skipped."
        log.info("SAFE TO REMOVE: %s", text)
        screen.show("ALL VERIFIED", "SAFE TO REMOVE", f"{res['files']} files, {res['new']} new")
        notify("Insta360 card imported: safe to remove", text)
        wait_removed(dev)
    except Stopped:
        log.info("stopped mid-import; it continues at the next start")
    except Exception as e:
        gone = not os.path.exists(dev)
        why = "Card pulled early" if gone else str(e) if isinstance(e, ImportFailed) else "Read/write error"
        log.error("import failed: %s (%s: %s)", why, type(e).__name__, e)
        screen.show("DON'T WIPE CARD", why, "Reinsert to continue")
        notify("Insta360 import NOT finished: don't wipe the card",
               f"{why}. Put the card back in to continue.", "high")
        if gone:  # leave the message up for a while, unless the card comes back
            for _ in range(60):
                if find_card() or stopping.wait(1):
                    break
        else:
            wait_removed(dev)
    finally:
        if importer:
            importer.close()
        unmount()
        screen.give_back()


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--restore-screen", action="store_true", help="give the OLED back and exit")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    screen = Screen()
    if args.restore_screen:
        screen.recover()
        return
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: stopping.set())
    screen.recover()
    log.info("waiting for a card; copies go to %s", DEST)
    while not stopping.is_set():
        try:
            card = find_card()
            if card:
                handle(*card, screen)
        except Exception:
            log.exception("unexpected error")
            stopping.wait(30)
        stopping.wait(2)


if __name__ == "__main__":
    main()
