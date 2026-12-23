```text
                                 .+#+:
                               .=#%%%%*=:
                              -#%####*###+
                              #%#####.
    ...                      .######%*
.:-+*****#*++===--:::...     -%######%=
 .......:=*%%%%%%%%%#####***+*########%-
           .=*#%##########%%##########+:
              :=*%%#########*########*:.
                 :=*########*#######***-
                   :########*##%##+=*%*.
                   .#######*#%#+-.   =-
                    -%#####+*-.
                     *####=--::..
                     :%%##+-...::..
                      =*##%%#=.
                         .:-=++=.

```

# Magic Mouse Tap-to-Click (Python)

A zero-dependency background daemon that enables **tap-to-click** on an Apple Magic Mouse on macOS using `MultitouchSupport.framework` and `CoreGraphics` via `ctypes`.

It targets **only** external Magic Mouse devices (`family_id == 112`), leaving your built-in MacBook trackpad alone. It also automatically re-attaches when the mouse reconnects or wakes from sleep.

## 1. Test in dry-run mode first

```bash
python3 taptoclick/magic_mouse_tap.py --dry-run --verbose
```

Tap on the left and right sides of the Magic Mouse to verify detection and tune thresholds (`--max-duration`, `--max-distance`, `--min-size`, `--max-size`, `--split-x`).

## 2. Grant Accessibility permission

macOS requires **Accessibility** permission to post synthetic mouse clicks (`CGEventPost`).

1. Open **System Settings → Privacy & Security → Accessibility**.
2. Enable your terminal app (e.g., Terminal / iTerm2) for interactive testing.
3. For the `launchd` background service (which runs `/usr/bin/python3`), add `/usr/bin/python3` (or the Python binary you use in the plist).

Check status anytime:

```bash
/usr/bin/python3 taptoclick/magic_mouse_tap.py --check-permissions
```

## 3. Run in the background at login (LaunchAgent)

```bash
cp taptoclick/com.local.magic-mouse-tap.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.local.magic-mouse-tap.plist
```

Logs:
- Output: `/tmp/magic_mouse_tap.log`
- Errors: `/tmp/magic_mouse_tap.err`

Stop & remove the background agent:

```bash
launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.local.magic-mouse-tap.plist
rm ~/Library/LaunchAgents/com.local.magic-mouse-tap.plist
```

## Notes

- Physical clicks are ignored automatically (`CGEventSourceButtonState`) so pressing the button won't trigger an extra tap click.
- Multi-finger touches (scrolling/swiping) invalidate pending taps.
- Use `--tap-mode single` (default) for one-tap clicking or `--tap-mode double` to require two quick single-finger taps within `--double-tap-window` (default `0.35s`) to trigger one click.
- In `single` mode, double- and triple-taps within `--double-tap-window` set the proper click state so double-clicking to open files/select words works.
- Add `--no-right-click` if you prefer every tap to be a left click.
- **Tap-and-drag** is enabled by default in `single` mode: tap once on the left side, touch back down within `--drag-window` (`0.25s`), move the mouse to drag, and lift your finger to release. Pass `--no-tap-drag` to disable it (and remove the short `0.25s` wait on single left taps).
