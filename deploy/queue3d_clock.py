#!/usr/bin/env python3
"""Keeps the Pi's clock right across power cuts. Runs as root from
queue3d-clock.service (at boot) and queue3d-clock-save.timer.

A Pi 4 has no battery-backed clock and the site has no internet to ask,
so after the power is cut it starts from whatever time was last saved.
In a real field bundle that was a week in the past: jobs were "approved"
before they were submitted, and that boot had no backup.

    restore  at boot: take the time from the clock module (RTC) if one is
             fitted, otherwise make sure the clock is no earlier than the
             last time saved on the data drive.
    save     every few minutes: save the time to the data drive, and copy
             it to the clock module if the two differ, so setting the
             clock by hand sets the module too.

Without a clock module the time the Pi spent switched off is still lost;
nothing in software can know it. The admin dashboard compares the Pi's
clock with the browser's and says so.

Standard library only: this runs under the system Python, and Debian 13
no longer installs `hwclock` by default.
"""

import calendar
import fcntl
import os
import struct
import sys
import time
from pathlib import Path

DATA_DIR = Path(os.environ.get("QUEUE3D_DATA_DIR", "/mnt/queue3d-data"))
STAMP_NAME = ".last-known-time"
RTC_DEV = Path(os.environ.get("QUEUE3D_RTC_DEV", "/dev/rtc0"))
RUN_DIR = Path(os.environ.get("RUNTIME_DIRECTORY", "/run/queue3d-clock"))
# Present once the clock module's time has been used this boot. Until
# then `save` must not write to the module: the system clock may be wrong.
ADOPTED_FLAG = RUN_DIR / "rtc-adopted"

# 2026-12-01 UTC. A module with a flat battery restarts in 1970 or 2000;
# anything before this can't be a real reading.
EARLIEST_PLAUSIBLE = 1796083200
RTC_TOLERANCE_S = 2

# linux/rtc.h: struct rtc_time is nine ints.
_RTC_RD_TIME = 0x80247009
_RTC_SET_TIME = 0x4024700A
_RTC_TIME = struct.Struct("9i")


def read_rtc() -> int | None:
    """The clock module's time, or None if there isn't one or it can't be
    believed (the kernel itself refuses the read after a flat battery)."""
    try:
        fd = os.open(RTC_DEV, os.O_RDONLY)
    except OSError:
        return None
    try:
        raw = fcntl.ioctl(fd, _RTC_RD_TIME, bytes(_RTC_TIME.size))
    except OSError as e:
        print(f"clock module present but unreadable: {e}")
        return None
    finally:
        os.close(fd)
    sec, minute, hour, mday, mon, year, *_ = _RTC_TIME.unpack(raw)
    value = calendar.timegm((year + 1900, mon + 1, mday, hour, minute, sec))
    if value < EARLIEST_PLAUSIBLE:
        print(f"clock module says {_fmt(value)}, which can't be right - check its battery")
        return None
    return value


def write_rtc(value: float) -> None:
    t = time.gmtime(value)
    raw = _RTC_TIME.pack(t.tm_sec, t.tm_min, t.tm_hour, t.tm_mday, t.tm_mon - 1, t.tm_year - 1900, 0, 0, 0)
    fd = os.open(RTC_DEV, os.O_RDONLY)
    try:
        fcntl.ioctl(fd, _RTC_SET_TIME, raw)
    finally:
        os.close(fd)


def read_stamp() -> int | None:
    try:
        value = int((DATA_DIR / STAMP_NAME).read_text())
    except (OSError, ValueError):
        return None
    return value if value >= EARLIEST_PLAUSIBLE else None


def write_stamp(value: float) -> None:
    """Whole-file replace, flushed to the drive, so a power cut leaves
    either the old time or the new one. O_EXCL and O_NOFOLLOW because the
    folder belongs to the unprivileged app account and this runs as root."""
    if "QUEUE3D_DATA_DIR" in os.environ and not os.path.ismount(DATA_DIR):
        print(f"{DATA_DIR} isn't mounted - time not saved")
        return
    tmp = DATA_DIR / (STAMP_NAME + ".new")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    try:
        os.write(fd, f"{int(value)}\n".encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, DATA_DIR / STAMP_NAME)
    dir_fd = os.open(DATA_DIR, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _fmt(value: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(value))


def _set_system(value: float, source: str) -> None:
    print(f"clock was {_fmt(time.time())}, set to {_fmt(value)} from {source}")
    time.clock_settime(time.CLOCK_REALTIME, value)


def _adopt_rtc() -> bool:
    rtc = read_rtc()
    if rtc is None:
        return False
    if abs(rtc - time.time()) > RTC_TOLERANCE_S:
        _set_system(rtc, "the clock module")
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    ADOPTED_FLAG.touch()
    return True


def restore() -> None:
    if ADOPTED_FLAG.exists():
        return  # already right this boot (a deploy just set it)
    # The module's driver can still be loading this early in boot.
    for _ in range(10):
        if RTC_DEV.exists():
            break
        time.sleep(0.5)
    if _adopt_rtc():
        return
    print("no usable clock module - time spent switched off can't be known")
    stamp = read_stamp()
    if stamp is not None and stamp > time.time():
        _set_system(stamp, "the last saved time")


def save() -> None:
    # A module whose driver loaded after `restore` gave up: use it now,
    # before anything could overwrite it with a wrong system time.
    if not ADOPTED_FLAG.exists():
        _adopt_rtc()
    now = time.time()
    if now < EARLIEST_PLAUSIBLE:
        print(f"clock says {_fmt(now)}, which can't be right - not saving it")
        return
    if RTC_DEV.exists():
        rtc = read_rtc()
        if rtc is None or abs(rtc - now) > RTC_TOLERANCE_S:
            try:
                write_rtc(now)
                print(f"clock module set to {_fmt(now)}")
            except OSError as e:
                print(f"couldn't set the clock module: {e}")
        # From here on the module follows the system clock, including one
        # that started out blank or flat.
        RUN_DIR.mkdir(parents=True, exist_ok=True)
        ADOPTED_FLAG.touch()
    write_stamp(now)


if __name__ == "__main__":
    actions = {"restore": restore, "save": save}
    if len(sys.argv) != 2 or sys.argv[1] not in actions:
        sys.exit("usage: queue3d_clock.py restore|save")
    actions[sys.argv[1]]()
