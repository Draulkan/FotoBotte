# FotoBotte – Photobooth for Raspberry Pi 5

**Repository**: https://github.com/Draulkan/FotoBotte

## Project overview
Fullscreen photobooth application using picamera2 (Camera Module 3) and pygame.
Single-file implementation: `fotobotte.py`.
UI language: French.
Photos are saved to `photos/` (created at runtime).

## Running the app
```bash
python3 fotobotte.py
```

| Key / Action | Effect |
|---|---|
| `SPACE` or mouse click | Start 4-photo strip sequence |
| `G` | Take 4-photo animated GIF |
| `S` | Take a single photo |
| `V` | Open gallery |
| `P` (review or gallery fullscreen) | Open print dialog (choose number of copies) |
| `ESC` / `Q` | Quit |

## Hardware
- Raspberry Pi 5
- Camera Module 3 Wide (imx708_wide sensor)
- Continuous autofocus enabled (AfMode 2); gracefully ignored on fixed-focus lenses

## Dependencies
All installed via apt – do not pip-install these:
- `python3-picamera2` (0.3.34)
- `python3-pygame` (2.6.1)
- `python3-pil` (Pillow 11.1.0)
- `python3-numpy`

## Architecture

### State machine
```
IDLE → COUNTDOWN → FLASH → (blocking capture) → COUNTDOWN (strip, repeat ×4)
                                               → REVIEW (single or complete strip)
REVIEW → IDLE
```

### Key classes
- `Camera` – wraps Picamera2; preview config (1280×720 XBGR8888) + still config (2304×1296 RGB888)
- `UI` – all pygame rendering
- `AppData` – mutable per-session state (mode, captured images, deadlines)
- `FotoBotte` – main loop, event handling, state transitions

### Critical implementation details

**Preview pixel format**: picamera2 `XBGR8888` stores bytes in `[R, G, B, X]` order (confirmed by picamera2's PIL mode mapping). Display with `pygame.image.frombuffer(frame.tobytes(), size, "RGBX")` — no channel swap needed.

**Flash before capture**: `switch_mode_and_capture_image` blocks for ~0.5–1.5 s. The white flash screen must be drawn and `display.flip()` called *before* this call. The state machine ensures this: FLASH state renders white for `FLASH_DURATION` (0.15 s), then the blocking capture fires.

**AfMode resets on mode switch**: After `switch_mode_and_capture_image` returns, re-apply `set_controls({"AfMode": 2})` to restore continuous AF.

**SDL/Wayland**: `os.environ.setdefault("SDL_VIDEODRIVER", "x11")` is set before importing pygame to prevent SDL2 from trying the Wayland backend (which can break fullscreen on RPi5).

**surfarray gotcha**: `pygame.surfarray` treats axis-0 as X (columns). Use `pygame.image.frombuffer` instead — it treats the buffer as row-major, matching numpy's `(H, W, C)` layout directly.

## Photo frame

Every captured photo passes through `add_frame()` before saving and review.

### Custom PNG frame (priority)
Place a file named `frame.png` in the project root. It must be **RGBA** with a transparent centre and opaque decorative edges. It is resized automatically to match the capture resolution and alpha-composited over the photo.

```
frame.png   ← RGBA PNG, transparent centre, opaque border decoration
```

**Recommended dimensions: 2304 × 1296 px (matches CAPTURE_W × CAPTURE_H exactly).**
Other sizes are accepted and resized with LANCZOS, but the native resolution gives the sharpest result.

To disable: set `CUSTOM_FRAME_PATH = None` in the constants block.

### Plain colour border (fallback)
Used automatically when `frame.png` is absent. Controlled by two constants:
```python
FRAME_WIDTH = 40              # border thickness in pixels at capture resolution
FRAME_COLOR = (255, 255, 255) # border colour (white)
```
Set `FRAME_WIDTH = 0` to disable framing entirely.

### How the compositing works
1. `frame.png` is loaded once at startup into `CUSTOM_FRAME` (cached).
2. On each capture, the PNG is resized to `img.size` with `Image.LANCZOS`.
3. The photo is converted to RGBA; the frame is pasted on top using its alpha channel as a mask.
4. Result is converted back to RGB for JPEG saving.

## Output files
- `photos/foto_YYYYMMDD_HHMMSS.jpg` – single photo (with frame)
- `photos/foto_YYYYMMDD_HHMMSS_1.jpg` … `_4.jpg` – individual strip frames (with frame)
- `photos/strip_YYYYMMDD_HHMMSS.jpg` – assembled 4-photo vertical strip
- `gifs/gif_YYYYMMDD_HHMMSS.gif` – animated GIF (4 frames, looping)

## Printing (Canon SELPHY CP1200)

### How it works
The app bypasses CUPS entirely. `ipp-usb` exposes the printer as a local IPP server; the app builds a minimal IPP/2.0 `Print-Job` request in Python and POSTs it directly via `http.client` to `localhost:60000/ipp/print`.

**Why bypass CUPS**: The auto-configured CUPS queue uses the `implicitclass://` backend (managed by `cups-browsed`), which invokes `gstoraster` as a filter. `gstoraster` fails with "Can't detect file type" on every job. Direct IPP sidesteps the entire CUPS filter chain.

### Print dialog (copy count)
Pressing `P` opens an overlay dialog. `↑`/`↓` to choose 1–9 copies, then `ENTRÉE` or `P` again to confirm, `ESC` to cancel. Each copy is sent as a separate IPP job.

### Critical gotchas
- **Do not pass `dpi=(300, 300)` to `canvas.save()`** — Pillow embeds a DPI tag in the JPEG that causes the SELPHY to return IPP error `0x0411` (document-format-error).
- **Do not pass a `media` keyword in the IPP job-attributes group** — it triggers the same `0x0411` error. The printer uses the loaded paper automatically.
- **`usblp` kernel driver races with `ipp-usb`**: On some boot/reconnect cycles `usblp` claims the printer first, and ipp-usb exits. Fix: blacklist the module permanently (already done): `echo "blacklist usblp" | sudo tee /etc/modprobe.d/blacklist-usblp.conf`. Then `sudo systemctl restart ipp-usb`.
- **ipp-usb `libusb_set_configuration: Entity not found`**: ipp-usb sees the printer but can't claim the USB interface. Caused by a bad USB cable (kernel logs show `error -71` / EPROTO). **Replace the USB cable.** A charge-only or low-quality cable causes this.
- **ipp-usb port**: always `localhost:60000` (first port in the 60000–65535 range).
- **Diagnosing print failures**: the app writes a `print.log` in the project root when logging is enabled. Check IPP status codes there. `ConnectionRefusedError` means ipp-usb is not running; run `sudo systemctl restart ipp-usb` and check `sudo ipp-usb check`.

### Image preparation
Before sending, `_prepare_for_print()` letterboxes the image onto a white postcard canvas:
- Landscape source → 1748 × 1181 px
- Portrait source → 1181 × 1748 px
(Postcard 10 × 14.8 cm at 300 DPI)

### Keys
| Key | Effect |
|---|---|
| `SPACE` or mouse click | Start 4-photo strip sequence |
| `G` | Take 4-photo animated GIF |
| `S` | Take a single photo |
| `V` | Open gallery |
| `P` (in review or gallery fullscreen) | Open print dialog (choose copies, confirm with ENTRÉE or P) |
| `ESC` / `Q` | Quit |
