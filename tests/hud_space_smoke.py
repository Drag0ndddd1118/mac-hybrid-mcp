"""On macOS, run with the visible paused HUD worker PID and switch Spaces.

    .venv/bin/python tests/hud_space_smoke.py PID --seconds 15

Screen recording permission is required. Keep the pointer off the capsule.
Only the capsule rectangle is sampled. No images are persisted.
"""
import argparse
import time

import objc
import Quartz as q
from PIL import Image, ImageChops, ImageStat


def panel(pid):
    for win in q.CGWindowListCopyWindowInfo(q.kCGWindowListOptionOnScreenOnly, 0):
        bounds = win["kCGWindowBounds"]
        if (win["kCGWindowOwnerPID"] == pid and win["kCGWindowLayer"] >= 1500
                and bounds["Height"] == 57):
            return (win["kCGWindowNumber"], win["kCGWindowAlpha"],
                    tuple(int(bounds[k]) for k in ("X", "Y", "Width", "Height")))
    return None


def pixels(rect):
    x, y, width, height = rect
    image = q.CGWindowListCreateImage(
        ((x, y), (width, height)), q.kCGWindowListOptionOnScreenOnly,
        q.kCGNullWindowID, q.kCGWindowImageNominalResolution,
    )
    data = q.CGDataProviderCopyData(q.CGImageGetDataProvider(image))
    return Image.frombytes("RGB", (width, height), bytes(data), "raw", "BGRX",
                           q.CGImageGetBytesPerRow(image), 1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pid", type=int)
    parser.add_argument("--seconds", type=float, default=15)
    args = parser.parse_args()
    if not q.CGPreflightScreenCaptureAccess():
        raise SystemExit("Screen recording permission required")
    initial = panel(args.pid)
    if not initial or initial[1] != 1:
        raise SystemExit("Wait for the paused capsule to finish entering")
    reference = pixels(initial[2])
    frames = changed = outliers = 0
    worst = 0
    end = time.monotonic() + args.seconds
    while time.monotonic() < end:
        with objc.autorelease_pool():
            changed += panel(args.pid) != initial
            diff = ImageChops.difference(reference, pixels(initial[2]))
            error = sum(ImageStat.Stat(diff).mean) / 3
            # Allow subtle backdrop changes. This is a heuristic, not proof
            # that every refresh or every remote video frame was captured.
            outliers += error > 25
            worst = max(worst, error)
            frames += 1
    print(f"{frames=} {changed=} {outliers=} max_mean_difference={worst:.2f}")
    return int(not frames or changed or outliers)


if __name__ == "__main__":
    raise SystemExit(main())
