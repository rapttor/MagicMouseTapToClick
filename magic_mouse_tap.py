#!/usr/bin/env python3
"""
magic_mouse_tap.py - Background tap-to-click daemon for Apple Magic Mouse on macOS.

Uses Apple's private MultitouchSupport.framework and CoreGraphics via ctypes
(zero external dependencies). Targets only non-built-in Magic Mouse devices
(family ID 112), leaving the built-in trackpad untouched.
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import math
import signal
import sys
import threading
import time
from dataclasses import dataclass
from typing import Dict, Optional, Set, Tuple

# ---------------------------------------------------------------------------
# macOS C Structs & Constants
# ---------------------------------------------------------------------------

MAGIC_MOUSE_FAMILY_ID = 112

# Multitouch finger states (from MultitouchSupport.framework)
MT_STATE_NOT_TOUCHING = 0
MT_STATE_STARTING = 1
MT_STATE_HOVERING = 2
MT_STATE_MAKE_TOUCH = 3
MT_STATE_TOUCHING = 4
MT_STATE_BREAK_TOUCH = 5
MT_STATE_LINGERING = 6
MT_STATE_OUT_OF_RANGE = 7

# CoreGraphics event constants
kCGEventLeftMouseDown = 1
kCGEventLeftMouseUp = 2
kCGEventRightMouseDown = 3
kCGEventRightMouseUp = 4
kCGEventLeftMouseDragged = 6
kCGMouseButtonLeft = 0
kCGMouseButtonRight = 1
kCGHIDEventTap = 0
kCGMouseEventClickState = 1
kCGEventSourceStateHIDSystemState = 1


class MTPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_float), ("y", ctypes.c_float)]


class MTReadout(ctypes.Structure):
    _fields_ = [("pos", MTPoint), ("vel", MTPoint)]


class MTFinger(ctypes.Structure):
    _fields_ = [
        ("frame", ctypes.c_int),
        ("timestamp", ctypes.c_double),
        ("identifier", ctypes.c_int),
        ("state", ctypes.c_int),
        ("foo3", ctypes.c_int),
        ("foo4", ctypes.c_int),
        ("normalized", MTReadout),
        ("size", ctypes.c_float),
        ("zero1", ctypes.c_int),
        ("angle", ctypes.c_float),
        ("majorAxis", ctypes.c_float),
        ("minorAxis", ctypes.c_float),
        ("mm", MTReadout),
        ("zero2", ctypes.c_int * 2),
        ("unk2", ctypes.c_float),
    ]


class CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


MTContactCallback = ctypes.CFUNCTYPE(
    ctypes.c_int,
    ctypes.c_void_p,          # MTDeviceRef
    ctypes.POINTER(MTFinger), # data
    ctypes.c_int,             # nFingers
    ctypes.c_double,          # timestamp
    ctypes.c_int,             # frame
)


# ---------------------------------------------------------------------------
# Framework Loader
# ---------------------------------------------------------------------------

def load_frameworks():
    mt = ctypes.CDLL(
        "/System/Library/PrivateFrameworks/MultitouchSupport.framework/MultitouchSupport"
    )
    cf = ctypes.CDLL(ctypes.util.find_library("CoreFoundation"))
    cg = ctypes.CDLL(ctypes.util.find_library("CoreGraphics"))
    app_svc = ctypes.CDLL(ctypes.util.find_library("ApplicationServices"))

    # CoreFoundation
    cf.CFArrayGetCount.argtypes = [ctypes.c_void_p]
    cf.CFArrayGetCount.restype = ctypes.c_long
    cf.CFArrayGetValueAtIndex.argtypes = [ctypes.c_void_p, ctypes.c_long]
    cf.CFArrayGetValueAtIndex.restype = ctypes.c_void_p
    cf.CFRetain.argtypes = [ctypes.c_void_p]
    cf.CFRetain.restype = ctypes.c_void_p
    cf.CFRelease.argtypes = [ctypes.c_void_p]
    cf.CFRelease.restype = None

    # MultitouchSupport
    mt.MTDeviceCreateList.argtypes = []
    mt.MTDeviceCreateList.restype = ctypes.c_void_p
    mt.MTDeviceIsBuiltIn.argtypes = [ctypes.c_void_p]
    mt.MTDeviceIsBuiltIn.restype = ctypes.c_bool
    mt.MTDeviceGetDeviceID.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint64)]
    mt.MTDeviceGetDeviceID.restype = ctypes.c_int
    mt.MTDeviceGetFamilyID.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
    mt.MTDeviceGetFamilyID.restype = ctypes.c_int
    mt.MTRegisterContactFrameCallback.argtypes = [ctypes.c_void_p, MTContactCallback]
    mt.MTRegisterContactFrameCallback.restype = None
    mt.MTUnregisterContactFrameCallback.argtypes = [ctypes.c_void_p, MTContactCallback]
    mt.MTUnregisterContactFrameCallback.restype = None
    mt.MTDeviceStart.argtypes = [ctypes.c_void_p, ctypes.c_int]
    mt.MTDeviceStart.restype = None
    mt.MTDeviceStop.argtypes = [ctypes.c_void_p]
    mt.MTDeviceStop.restype = None

    # CoreGraphics
    cg.CGEventCreate.argtypes = [ctypes.c_void_p]
    cg.CGEventCreate.restype = ctypes.c_void_p
    cg.CGEventGetLocation.argtypes = [ctypes.c_void_p]
    cg.CGEventGetLocation.restype = CGPoint
    cg.CGEventCreateMouseEvent.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        CGPoint,
        ctypes.c_uint32,
    ]
    cg.CGEventCreateMouseEvent.restype = ctypes.c_void_p
    cg.CGEventSetIntegerValueField.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_int64,
    ]
    cg.CGEventSetIntegerValueField.restype = None
    cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
    cg.CGEventPost.restype = None
    cg.CGEventSourceButtonState.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
    cg.CGEventSourceButtonState.restype = ctypes.c_bool

    # ApplicationServices (Accessibility check)
    app_svc.AXIsProcessTrusted.argtypes = []
    app_svc.AXIsProcessTrusted.restype = ctypes.c_bool

    return mt, cf, cg, app_svc


# ---------------------------------------------------------------------------
# Tap Detection Logic
# ---------------------------------------------------------------------------

@dataclass
class Config:
    max_duration: float = 0.20       # seconds (200 ms)
    max_distance: float = 0.06       # normalized sensor units (0..1)
    min_size: float = 0.15           # reject tiny accidental grazes
    max_size: float = 3.50           # reject broad palm resting
    split_x: float = 0.50            # x >= split_x triggers right-click
    right_click: bool = True         # enable right-side tap = right click
    tap_mode: str = "single"         # "single" or "double" tap to trigger a click
    double_tap_window: float = 0.35  # seconds between taps for double-tap / clickState=2
    tap_drag: bool = True            # enable tap-then-touch-and-drag (left button)
    drag_window: float = 0.25        # max gap (s) after a tap to begin a drag
    drag_move_px: float = 3.0        # cursor movement (px) to confirm drag vs double-tap
    cooldown: float = 0.01           # minimum seconds between synthesized clicks
    dry_run: bool = False
    verbose: bool = False
    rescan_interval: float = 2.0     # seconds between device discovery checks


@dataclass
class ActiveTouch:
    identifier: int
    start_time: float
    start_x: float
    start_y: float
    last_x: float
    last_y: float
    max_dist: float = 0.0
    max_size: float = 0.0
    invalidated: bool = False


class TapDetector:
    def __init__(self, config: Config, cg, cf):
        self.cfg = config
        self.cg = cg
        self.cf = cf
        self.lock = threading.Lock()
        self.touches: Dict[int, ActiveTouch] = {}
        self.last_click_time: float = 0.0
        self.last_click_button: Optional[str] = None
        self.click_count: int = 0
        self.pending_tap_time: float = 0.0
        self.pending_tap_side: Optional[str] = None
        self.multi_touch_active: bool = False

        # Tap-and-drag state (left button)
        self.drag_timer: Optional[threading.Timer] = None
        self.pending_click_meta: Optional[Tuple[str, float, float, float, float]] = None
        self.awaiting_drag_touch_id: Optional[int] = None
        self.awaiting_drag_cursor: Optional[Tuple[float, float]] = None
        self.dragging: bool = False
        self.drag_touch_id: Optional[int] = None
        self.last_drag_pos: Optional[Tuple[float, float]] = None

    def _physical_button_down(self) -> bool:
        return bool(
            self.cg.CGEventSourceButtonState(
                kCGEventSourceStateHIDSystemState, kCGMouseButtonLeft
            )
            or self.cg.CGEventSourceButtonState(
                kCGEventSourceStateHIDSystemState, kCGMouseButtonRight
            )
        )

    def _get_cursor_pos(self) -> Optional[CGPoint]:
        dummy = self.cg.CGEventCreate(None)
        if not dummy:
            return None
        pos = self.cg.CGEventGetLocation(dummy)
        self.cf.CFRelease(dummy)
        return pos

    def _post_mouse_event(self, event_type: int, btn: int, pos: CGPoint, click_state: int = 1):
        evt = self.cg.CGEventCreateMouseEvent(None, event_type, pos, btn)
        if not evt:
            return
        if click_state > 1:
            self.cg.CGEventSetIntegerValueField(evt, kCGMouseEventClickState, click_state)
        self.cg.CGEventPost(kCGHIDEventTap, evt)
        self.cf.CFRelease(evt)

    def _cancel_drag_timer(self):
        if self.drag_timer is not None:
            self.drag_timer.cancel()
            self.drag_timer = None

    def _flush_pending_click(self):
        with self.lock:
            self.drag_timer = None
            meta = self.pending_click_meta
            self.pending_click_meta = None
            self.awaiting_drag_touch_id = None
            self.awaiting_drag_cursor = None
            if meta is not None and not self.dragging:
                self._synthesize_click(*meta)

    def _start_drag(self, fid: int, pos: CGPoint):
        self._cancel_drag_timer()
        self.pending_click_meta = None
        self.awaiting_drag_touch_id = None
        self.awaiting_drag_cursor = None
        self.dragging = True
        self.drag_touch_id = fid
        self.last_drag_pos = (pos.x, pos.y)

        if self.cfg.verbose or self.cfg.dry_run:
            tag = "[DRY RUN] " if self.cfg.dry_run else ""
            print(f"{tag}DRAG START (left) x={pos.x:.1f} y={pos.y:.1f}", flush=True)

        if not self.cfg.dry_run:
            self._post_mouse_event(kCGEventLeftMouseDown, kCGMouseButtonLeft, pos, 1)

    def _update_drag(self):
        pos = self._get_cursor_pos()
        if pos is None:
            return
        if self.last_drag_pos is None or (
            abs(pos.x - self.last_drag_pos[0]) >= 0.5
            or abs(pos.y - self.last_drag_pos[1]) >= 0.5
        ):
            self.last_drag_pos = (pos.x, pos.y)
            if not self.cfg.dry_run:
                self._post_mouse_event(kCGEventLeftMouseDragged, kCGMouseButtonLeft, pos, 1)

    def _end_drag(self):
        if not self.dragging:
            return
        self.dragging = False
        self.drag_touch_id = None
        self.last_drag_pos = None
        pos = self._get_cursor_pos()

        if self.cfg.verbose or self.cfg.dry_run:
            tag = "[DRY RUN] " if self.cfg.dry_run else ""
            print(f"{tag}DRAG END (left)", flush=True)

        if not self.cfg.dry_run and pos is not None:
            self._post_mouse_event(kCGEventLeftMouseUp, kCGMouseButtonLeft, pos, 1)

    def release_if_dragging(self):
        with self.lock:
            self._cancel_drag_timer()
            self.pending_click_meta = None
            self.awaiting_drag_touch_id = None
            self.awaiting_drag_cursor = None
            self._end_drag()

    def _handle_valid_tap(self, side: str, x: float, y: float, duration: float, dist: float):
        now = time.monotonic()
        if self.cfg.tap_mode == "double":
            if (
                self.pending_tap_side == side
                and (now - self.pending_tap_time) <= self.cfg.double_tap_window
            ):
                self.pending_tap_side = None
                self.pending_tap_time = 0.0
                self._synthesize_click(side, x, y, duration, dist, force_single=True)
            else:
                self.pending_tap_side = side
                self.pending_tap_time = now
                if self.cfg.verbose or self.cfg.dry_run:
                    tag = "[DRY RUN] " if self.cfg.dry_run else ""
                    print(
                        f"{tag}PENDING TAP 1/2 {side.upper()} "
                        f"x={x:.3f} y={y:.3f} dur={duration*1000:.0f}ms dist={dist:.4f}",
                        flush=True,
                    )
            return

        # Single-tap mode: if tap-drag is enabled for left taps, wait briefly for a drag touch
        if self.cfg.tap_drag and side == "left":
            self._cancel_drag_timer()
            self.pending_click_meta = (side, x, y, duration, dist)
            self.drag_timer = threading.Timer(self.cfg.drag_window, self._flush_pending_click)
            self.drag_timer.daemon = True
            self.drag_timer.start()
            return

        self._synthesize_click(side, x, y, duration, dist)

    def _synthesize_click(
        self,
        side: str,
        x: float,
        y: float,
        duration: float,
        dist: float,
        force_single: bool = False,
        skip_cooldown: bool = False,
    ):
        now = time.monotonic()
        if not skip_cooldown and now - self.last_click_time < self.cfg.cooldown:
            return

        if (
            not force_single
            and self.last_click_button == side
            and (now - self.last_click_time) <= self.cfg.double_tap_window
        ):
            self.click_count = min(self.click_count + 1, 3)
        else:
            self.click_count = 1

        self.last_click_time = now
        self.last_click_button = side

        if self.cfg.verbose or self.cfg.dry_run:
            tag = "[DRY RUN] " if self.cfg.dry_run else ""
            print(
                f"{tag}TAP {side.upper()} (click #{self.click_count}) "
                f"x={x:.3f} y={y:.3f} dur={duration*1000:.0f}ms dist={dist:.4f}",
                flush=True,
            )

        if self.cfg.dry_run:
            return

        pos = self._get_cursor_pos()
        if pos is None:
            return

        if side == "right":
            down_type, up_type, btn = (
                kCGEventRightMouseDown,
                kCGEventRightMouseUp,
                kCGMouseButtonRight,
            )
        else:
            down_type, up_type, btn = (
                kCGEventLeftMouseDown,
                kCGEventLeftMouseUp,
                kCGMouseButtonLeft,
            )

        self._post_mouse_event(down_type, btn, pos, self.click_count)
        time.sleep(0.005)
        self._post_mouse_event(up_type, btn, pos, self.click_count)

    def handle_frame(self, fingers_ptr, n_fingers: int, timestamp: float):
        now = time.monotonic()
        with self.lock:
            button_down = self._physical_button_down()
            seen_ids: Set[int] = set()

            if self.dragging:
                if button_down:
                    self._end_drag()
                else:
                    for i in range(n_fingers):
                        f = fingers_ptr[i]
                        if f.state in (MT_STATE_MAKE_TOUCH, MT_STATE_TOUCHING):
                            seen_ids.add(f.identifier)
                    if seen_ids:
                        self._update_drag()
                    else:
                        self._end_drag()
                return

            if n_fingers > 1:
                self.multi_touch_active = True
                for t in self.touches.values():
                    t.invalidated = True

            for i in range(n_fingers):
                f = fingers_ptr[i]
                fid = f.identifier
                state = f.state
                x = float(f.normalized.pos.x)
                y = float(f.normalized.pos.y)
                size = float(f.size)

                is_active_state = state in (
                    MT_STATE_MAKE_TOUCH,
                    MT_STATE_TOUCHING,
                )

                if is_active_state:
                    seen_ids.add(fid)
                    t = self.touches.get(fid)
                    if t is None:
                        # Second touch arrived within drag_window after a left tap?
                        if (
                            self.pending_click_meta is not None
                            and self.awaiting_drag_touch_id is None
                            and not button_down
                            and n_fingers == 1
                        ):
                            self._cancel_drag_timer()
                            self.awaiting_drag_touch_id = fid
                            pos = self._get_cursor_pos()
                            self.awaiting_drag_cursor = (pos.x, pos.y) if pos else None

                        t = ActiveTouch(
                            identifier=fid,
                            start_time=now,
                            start_x=x,
                            start_y=y,
                            last_x=x,
                            last_y=y,
                            max_size=size,
                            invalidated=button_down or self.multi_touch_active,
                        )
                        self.touches[fid] = t
                    else:
                        t.last_x = x
                        t.last_y = y
                        if size > t.max_size:
                            t.max_size = size
                        dist = math.hypot(x - t.start_x, y - t.start_y)
                        if dist > t.max_dist:
                            t.max_dist = dist

                        # Confirm drag if holding/moving the second touch
                        if (
                            self.awaiting_drag_touch_id == fid
                            and self.pending_click_meta is not None
                            and not button_down
                        ):
                            pos = self._get_cursor_pos()
                            cursor_moved = False
                            if pos and self.awaiting_drag_cursor:
                                cursor_moved = (
                                    math.hypot(
                                        pos.x - self.awaiting_drag_cursor[0],
                                        pos.y - self.awaiting_drag_cursor[1],
                                    )
                                    >= self.cfg.drag_move_px
                                )
                            held_long = (now - t.start_time) >= self.cfg.max_duration
                            if cursor_moved or held_long or dist > self.cfg.max_distance:
                                if pos is not None:
                                    self._start_drag(fid, pos)
                                return

                        if (
                            button_down
                            or t.max_dist > self.cfg.max_distance
                            or t.max_size > self.cfg.max_size
                        ):
                            t.invalidated = True

            # Check ended touches
            ended_ids = [fid for fid in list(self.touches.keys()) if fid not in seen_ids]
            for fid in ended_ids:
                t = self.touches.pop(fid)
                duration = now - t.start_time

                # If the pending drag touch lifted quickly without dragging -> double-tap click
                if self.awaiting_drag_touch_id == fid and self.pending_click_meta is not None:
                    first_meta = self.pending_click_meta
                    self.pending_click_meta = None
                    self.awaiting_drag_touch_id = None
                    self.awaiting_drag_cursor = None
                    self._synthesize_click(*first_meta, skip_cooldown=True)
                    if (
                        not t.invalidated
                        and not button_down
                        and 0.01 <= duration <= self.cfg.max_duration
                        and t.max_dist <= self.cfg.max_distance
                    ):
                        time.sleep(0.015)
                        side = (
                            "right"
                            if (self.cfg.right_click and t.start_x >= self.cfg.split_x)
                            else "left"
                        )
                        self._synthesize_click(
                            side,
                            t.start_x,
                            t.start_y,
                            duration,
                            t.max_dist,
                            skip_cooldown=True,
                        )
                    continue

                if (
                    not t.invalidated
                    and not button_down
                    and 0.01 <= duration <= self.cfg.max_duration
                    and t.max_dist <= self.cfg.max_distance
                    and self.cfg.min_size <= t.max_size <= self.cfg.max_size
                ):
                    side = (
                        "right"
                        if (self.cfg.right_click and t.start_x >= self.cfg.split_x)
                        else "left"
                    )
                    self._handle_valid_tap(side, t.start_x, t.start_y, duration, t.max_dist)
                elif self.cfg.verbose:
                    reason = (
                        "button_down"
                        if button_down
                        else "multi/moved/palm"
                        if t.invalidated
                        else f"dur={duration*1000:.0f}ms dist={t.max_dist:.4f} size={t.max_size:.2f}"
                    )
                    print(f"ignore touch id={fid} ({reason})", flush=True)

            if not self.touches:
                self.multi_touch_active = False


# ---------------------------------------------------------------------------
# Device Lifecycle Manager
# ---------------------------------------------------------------------------

class MagicMouseMonitor:
    def __init__(self, config: Config):
        self.cfg = config
        self.mt, self.cf, self.cg, self.app_svc = load_frameworks()
        self.detector = TapDetector(config, self.cg, self.cf)
        # dev_id -> (retained_dev_ptr, callback_ref)
        self.attached: Dict[int, Tuple[int, MTContactCallback]] = {}
        self.stop_event = threading.Event()

    def check_permissions(self) -> bool:
        return bool(self.app_svc.AXIsProcessTrusted())

    def _find_magic_mice(self) -> Dict[int, int]:
        found: Dict[int, int] = {}
        devices = self.mt.MTDeviceCreateList()
        if not devices:
            return found

        try:
            count = self.cf.CFArrayGetCount(devices)
            for i in range(count):
                dev = self.cf.CFArrayGetValueAtIndex(devices, i)
                if not dev:
                    continue
                if self.mt.MTDeviceIsBuiltIn(dev):
                    continue
                fam_id = ctypes.c_int(0)
                self.mt.MTDeviceGetFamilyID(dev, ctypes.byref(fam_id))
                if fam_id.value != MAGIC_MOUSE_FAMILY_ID:
                    continue
                dev_id = ctypes.c_uint64(0)
                self.mt.MTDeviceGetDeviceID(dev, ctypes.byref(dev_id))
                self.cf.CFRetain(dev)
                found[dev_id.value] = dev
        finally:
            self.cf.CFRelease(devices)

        return found

    def _attach(self, dev_id: int, dev_ptr: int):
        @MTContactCallback
        def callback(device, data, n_fingers, timestamp, frame):
            try:
                if data and n_fingers >= 0:
                    self.detector.handle_frame(data, n_fingers, timestamp)
            except Exception as exc:
                print(f"Callback error: {exc}", file=sys.stderr, flush=True)
            return 0

        self.mt.MTRegisterContactFrameCallback(dev_ptr, callback)
        self.mt.MTDeviceStart(dev_ptr, 0)
        self.attached[dev_id] = (dev_ptr, callback)
        print(f"Attached to Magic Mouse (device_id={hex(dev_id)})", flush=True)

    def _detach(self, dev_id: int):
        self.detector.release_if_dragging()
        entry = self.attached.pop(dev_id, None)
        if not entry:
            return
        dev_ptr, callback = entry
        try:
            self.mt.MTUnregisterContactFrameCallback(dev_ptr, callback)
            self.mt.MTDeviceStop(dev_ptr)
        finally:
            self.cf.CFRelease(dev_ptr)
        print(f"Detached from Magic Mouse (device_id={hex(dev_id)})", flush=True)

    def sync_devices(self):
        current = self._find_magic_mice()

        # Detach disconnected devices
        for dev_id in list(self.attached.keys()):
            if dev_id not in current:
                self._detach(dev_id)

        # Attach new devices (or release duplicate retained handles)
        for dev_id, dev_ptr in current.items():
            if dev_id in self.attached:
                self.cf.CFRelease(dev_ptr)
            else:
                self._attach(dev_id, dev_ptr)

    def run(self):
        if not self.cfg.dry_run and not self.check_permissions():
            print(
                "WARNING: Accessibility permission is NOT granted for this Python/Terminal.\n"
                "Clicks will be ignored by macOS until you enable it in:\n"
                "  System Settings -> Privacy & Security -> Accessibility\n",
                file=sys.stderr,
                flush=True,
            )

        print(f"Magic Mouse tap-to-click monitor started (tap_mode={self.cfg.tap_mode}, tap_drag={self.cfg.tap_drag}). Press Ctrl+C to stop.", flush=True)
        self.sync_devices()
        if not self.attached:
            print("No Magic Mouse found yet — waiting for connection...", flush=True)

        while not self.stop_event.wait(self.cfg.rescan_interval):
            self.sync_devices()

        for dev_id in list(self.attached.keys()):
            self._detach(dev_id)
        self.detector.release_if_dragging()
        print("Stopped cleanly.", flush=True)

    def stop(self, *_args):
        self.stop_event.set()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Background tap-to-click daemon for Apple Magic Mouse on macOS."
    )
    p.add_argument(
        "--max-duration",
        type=float,
        default=0.20,
        help="Maximum touch duration in seconds to count as a tap (default: 0.20).",
    )
    p.add_argument(
        "--max-distance",
        type=float,
        default=0.06,
        help="Maximum normalized finger movement during a tap (default: 0.06).",
    )
    p.add_argument(
        "--min-size",
        type=float,
        default=0.15,
        help="Minimum touch contact size to accept (default: 0.15).",
    )
    p.add_argument(
        "--max-size",
        type=float,
        default=3.50,
        help="Maximum touch contact size before palm rejection (default: 3.50).",
    )
    p.add_argument(
        "--split-x",
        type=float,
        default=0.50,
        help="Horizontal threshold (0..1) separating left and right taps (default: 0.50).",
    )
    p.add_argument(
        "--no-right-click",
        action="store_true",
        help="Treat all taps as left clicks.",
    )
    p.add_argument(
        "--tap-mode",
        choices=("single", "double"),
        default="single",
        help="Tap mode: 'single' (1 tap = click) or 'double' (2 quick taps = 1 click). Default: single.",
    )
    p.add_argument(
        "--double-tap-window",
        type=float,
        default=0.35,
        help="Max seconds between taps for double-tap mode or clickState=2 (default: 0.35).",
    )
    p.add_argument(
        "--no-tap-drag",
        action="store_true",
        help="Disable tap-then-drag gesture (enabled by default in single mode).",
    )
    p.add_argument(
        "--drag-window",
        type=float,
        default=0.25,
        help="Max seconds after a left tap to touch down and begin dragging (default: 0.25).",
    )
    p.add_argument(
        "--drag-move-px",
        type=float,
        default=3.0,
        help="Cursor movement in pixels to confirm drag vs double-tap (default: 3.0).",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Log detected taps without clicking.",
    )
    p.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="Print every tap and ignored touch for tuning.",
    )
    p.add_argument(
        "--check-permissions",
        action="store_true",
        help="Check Accessibility permission and exit.",
    )
    return p.parse_args()


def main():
    args = parse_args()
    cfg = Config(
        max_duration=args.max_duration,
        max_distance=args.max_distance,
        min_size=args.min_size,
        max_size=args.max_size,
        split_x=args.split_x,
        right_click=not args.no_right_click,
        tap_mode=args.tap_mode,
        double_tap_window=args.double_tap_window,
        tap_drag=not args.no_tap_drag,
        drag_window=args.drag_window,
        drag_move_px=args.drag_move_px,
        dry_run=args.dry_run,
        verbose=args.verbose,
    )

    monitor = MagicMouseMonitor(cfg)
    if args.check_permissions:
        trusted = monitor.check_permissions()
        print(f"AXIsProcessTrusted: {trusted}")
        sys.exit(0 if trusted else 1)

    signal.signal(signal.SIGINT, monitor.stop)
    signal.signal(signal.SIGTERM, monitor.stop)
    monitor.run()


if __name__ == "__main__":
    main()
