#!/usr/bin/env python3
"""
FotoBotte – Photobooth für Raspberry Pi 5 mit Camera Module 3

Utilisation :
  SPACE / Clic   →  Prendre une série de 4 photos
  S              →  Prendre une photo seule
  ESC / Q        →  Quitter
"""

import os           # used to set environment variables before pygame loads
import sys          # available for sys.exit() if needed
import time         # monotonic clock for deadlines; sleep during camera warm-up
import datetime     # timestamps for saved file names and strip footer
import subprocess   # used to invoke shell commands (fallback printing)
import tempfile     # temporary file for printing GIF frames as JPEG
import struct       # packs the binary IPP request header and attribute data
import http.client  # sends the IPP Print-Job request directly to ipp-usb
import threading    # runs the blocking IPP print call in a background thread
from enum import Enum, auto   # state machine: clean named states, auto-numbered
from pathlib import Path       # cross-platform path building for photos directory

# Must be set before importing pygame so SDL2 picks X11 and not Wayland.
# On RPi5 under some Wayland compositors, SDL2 would open a floating window
# instead of true fullscreen if left to auto-detect.
os.environ.setdefault("SDL_VIDEODRIVER", "x11")

import pygame                           # display, event loop, font rendering
import numpy as np                      # fast array operations on camera frames
from PIL import Image, ImageDraw, ImageFont, ImageOps   # image compositing, strip builder, frame
from picamera2 import Picamera2         # Raspberry Pi camera library


# ─── Configuration ────────────────────────────────────────────────────────────

# Absolute path to the directory that contains this script
SCRIPT_DIR   = Path(__file__).parent.resolve()
# Individual photos and strip JPEGs are saved here
PHOTOS_DIR   = SCRIPT_DIR / "photos"
# Animated GIFs are saved in their own separate folder
GIFS_DIR     = SCRIPT_DIR / "gifs"

# Resolution of the live preview stream shown on screen
PREVIEW_W, PREVIEW_H = 1280, 720
# Resolution used for the actual saved photo (Camera Module 3 high-quality)
CAPTURE_W, CAPTURE_H = 2304, 1296

STRIP_COUNT     = 4      # number of photos taken in one strip session
COUNTDOWN_SECS  = 3      # seconds the user has to pose before the shutter fires
FLASH_DURATION  = 0.15   # seconds the white flash screen is shown before the
                          # blocking camera capture call is made
REVIEW_DURATION = 40.0   # seconds the captured photo/strip is shown automatically
                          # before the app returns to idle
FPS             = 30      # pygame frame rate cap (camera also runs at ~30 fps)

# ── Colours ── (RGB tuples used by pygame) ────────────────────────────────────
C_BLACK  = (10,  10,  10)    # near-black background
C_WHITE  = (255, 255, 255)   # flash screen fill
C_GRAY   = (160, 160, 160)   # hint text colour
C_ACCENT  = (230,  60,  80)   # pink-red used for countdown badge and smile prompt
C_DARK    = (20,   20,  25)   # dark background behind review image
C_YELLOW  = (255, 220,  50)   # arrow highlights in the print-copies dialog

# ── Photo frame ───────────────────────────────────────────────────────────────
# To use a custom frame: place a PNG file (RGBA, same aspect ratio as the capture)
# at the path below. The transparent centre reveals the photo; the opaque edges
# become the decorative border. Set to None to use the plain colour border instead.
CUSTOM_FRAME_PATH = SCRIPT_DIR / "frame.png"   # set to None to disable

FRAME_WIDTH = 40              # plain border thickness (used when no custom frame)
FRAME_COLOR = (255, 255, 255) # plain border colour (white)

# ── Animated GIF ─────────────────────────────────────────────────────────────
GIF_W              = 800    # GIF frame width in pixels (height scales automatically)
GIF_FRAME_DURATION = 600    # milliseconds each photo is shown in the GIF
GIF_LOOP           = 0      # 0 = loop forever

# ── Printer ───────────────────────────────────────────────────────────────────
# ipp-usb exposes the Canon SELPHY CP1200 as a local IPP server on port 60000.
# We bypass the CUPS filter chain entirely (gstoraster was failing) and send the
# prepared JPEG as an IPP Print-Job request directly to the ipp-usb socket.
IPP_USB_HOST   = "localhost"
IPP_USB_PORT   = 60000          # ipp-usb always uses this as the first allocated port
IPP_USB_PATH   = "/ipp/print"   # IPP endpoint exposed by ipp-usb for the SELPHY
# Postcard at 300 DPI: 100×148 mm → 1181×1748 px
# The image is pre-scaled to these exact dimensions in Python before printing,
# so the SELPHY receives a clean JPEG it can always handle.
POSTCARD_SHORT = 1181   # short side of postcard at 300 DPI (100 mm)
POSTCARD_LONG  = 1748   # long side of postcard at 300 DPI (148 mm)
PRINT_MSG_SECS = 3.0    # seconds the "Impression en cours…" message stays on screen

# ── Gallery ───────────────────────────────────────────────────────────────────
GALLERY_COLS    = 5    # number of thumbnail columns in the grid
GALLERY_THUMB_W = 220  # thumbnail width in pixels
GALLERY_THUMB_H = 138  # thumbnail height in pixels (~16:9 ratio)
GALLERY_PAD     = 14   # padding between thumbnails (and outer margins)

# ── UI text strings ───────────────────────────────────────────────────────────
TXT_IDLE   = "SPACE = Strip   |   G = GIF   |   S = Photo   |   V = Galerie   |   ESC = Quitter"
TXT_SMILE  = "Souriez ! :-)"         # shown when countdown reaches 0
TXT_REVIEW = "P = Imprimer   |   SPACE / Clic pour continuer …"   # shown during review


# ─── State machine ────────────────────────────────────────────────────────────

class State(Enum):
    IDLE      = auto()   # live preview, waiting for user input
    COUNTDOWN = auto()   # live preview + countdown digit overlay
    FLASH     = auto()   # solid white screen; blocking camera capture follows
    REVIEW    = auto()   # showing the captured photo or strip
    GALLERY   = auto()   # photo/GIF gallery browser
    EXITING   = auto()   # main loop exit flag


class AppData:
    """All mutable state for the current photo session.
    A fresh instance is created each time a new session starts."""
    def __init__(self):
        self.mode            = "strip"  # "strip" (4 photos) or "single"
        self.strip_index     = 0        # how many photos have been captured so far
        self.captured        = []       # accumulated PIL Images for this session
        self.countdown_val   = COUNTDOWN_SECS   # digit currently shown on screen
        self.cd_deadline     = 0.0     # monotonic timestamp when countdown ends
        self.flash_deadline  = 0.0     # monotonic timestamp when flash ends → capture
        self.review_deadline = 0.0     # monotonic timestamp when review auto-dismisses
        self.review_surface  = None    # pre-scaled pygame.Surface ready to blit (static)
        self.gif_surfaces    = []      # list of pre-scaled surfaces for GIF animation
        self.gif_frame_idx   = 0       # index of the currently displayed GIF frame
        self.gif_next_tick   = 0.0     # monotonic time when the next frame should show
        self.last_saved_path = None    # Path of the printable file (strip or single JPEG)
        self.print_msg_until = 0.0     # monotonic time until print feedback message hides
        self.print_dialog    = False   # True when the "how many copies?" overlay is shown
        self.print_copies    = 1       # number of copies chosen in the dialog
        self.print_pending   = None    # Path to print once dialog is confirmed


# ─── Gallery data structures ──────────────────────────────────────────────────

class GalleryItem:
    """One entry in the gallery: a JPEG photo or an animated GIF."""
    __slots__ = ('path', 'is_gif', 'thumb')
    def __init__(self, path: Path, is_gif: bool, thumb: pygame.Surface):
        self.path   = path          # Path to the file on disk
        self.is_gif = is_gif        # True for GIFs, False for JPEGs
        self.thumb  = thumb         # pre-scaled thumbnail pygame.Surface


class GalleryState:
    """All state for the gallery browser; created fresh each time it opens."""
    def __init__(self):
        self.items      = []    # list[GalleryItem], sorted newest first
        self.selected   = 0     # index of the highlighted item
        self.scroll_row = 0     # index of the first visible row in the grid
        self.full_view       = False  # True = fullscreen single-item view active
        self.full_surfs      = []     # list of (pygame.Surface, duration_ms) for animation
        self.full_idx        = 0      # current frame index in fullscreen GIF
        self.full_next       = 0.0    # monotonic time when next GIF frame should show
        self.print_msg_until = 0.0    # monotonic time until print feedback message hides
        self.print_dialog    = False  # True when the "how many copies?" overlay is shown
        self.print_copies    = 1      # number of copies chosen in the dialog
        self.print_pending   = None   # Path to print once dialog is confirmed


# ─── Camera wrapper ───────────────────────────────────────────────────────────

class Camera:
    """Thin wrapper around Picamera2 that manages two configs:
    - preview config  : continuous 30 fps XBGR8888 stream for display
    - still config    : high-res RGB888 used for each saved photo
    """

    # AfMode = 2 means Continuous autofocus (Camera Module 3 supports this).
    # Using the integer directly avoids importing libcamera.controls, which
    # may not be available on older firmware or fixed-focus camera variants.
    AF_CONTINUOUS = 2

    def __init__(self):
        self.cam          = Picamera2()   # open the camera device
        self._preview_cfg = None          # filled in by setup()
        self._still_cfg   = None          # filled in by setup()

    def setup(self):
        # Build the preview configuration: 1280×720 XBGR8888 at ~30 fps.
        # XBGR8888 stores bytes as [R, G, B, X] in memory (confirmed by
        # picamera2's PIL mode mapping), so pygame "RGBX" frombuffer works directly.
        self._preview_cfg = self.cam.create_video_configuration(
            main={"format": "XBGR8888", "size": (PREVIEW_W, PREVIEW_H)},
        )

        # Build the still configuration: 2304×1296 RGB888 for saved photos.
        # RGB888 gives a clean 3-channel PIL Image with no channel swap needed.
        self._still_cfg = self.cam.create_still_configuration(
            main={"format": "RGB888", "size": (CAPTURE_W, CAPTURE_H)},
        )

        # Apply the preview config and start the camera stream
        self.cam.configure(self._preview_cfg)
        self.cam.start()
        time.sleep(0.5)   # brief pause before sending controls (camera must be running)

        # Enable continuous autofocus so the lens tracks the subject during preview.
        # Wrapped in try/except: fixed-focus cameras raise an error on unknown controls.
        try:
            self.cam.set_controls({"AfMode": self.AF_CONTINUOUS})
        except Exception:
            pass   # fixed-focus lens or old firmware – just skip AF

        time.sleep(1.0)   # allow auto-exposure, white-balance and AF to converge

    def get_frame(self) -> np.ndarray:
        """Return the latest preview frame.
        Returns a (H, W, 4) uint8 numpy array in RGBX byte order."""
        return self.cam.capture_array("main")   # grabs the newest frame from the stream

    def capture_still(self) -> Image.Image:
        """Capture one high-resolution photo. BLOCKING (~0.5–1.5 s).

        Internally: stops the preview stream → switches to still config →
        drops one AE-settling frame → captures → switches back to preview config.
        Returns a PIL Image in RGB mode at CAPTURE_SIZE (2304×1296).
        """
        # delay=1: drop one still-mode frame so AE has time to re-converge
        # after the config switch before the actual capture frame is taken.
        img = self.cam.switch_mode_and_capture_image(self._still_cfg, delay=1)

        # switch_mode_and_capture_image resets all camera controls when it
        # switches back to the preview config, so continuous AF must be
        # re-applied explicitly after every capture.
        try:
            self.cam.set_controls({"AfMode": self.AF_CONTINUOUS})
        except Exception:
            pass   # fixed-focus or AF not supported – ignore

        return img   # PIL Image, mode="RGB"

    def close(self):
        """Stop the camera and release resources. Safe to call multiple times."""
        try:
            self.cam.stop()
            self.cam.close()
        except Exception:
            pass   # already stopped or never started – ignore


# ─── GIF builder ──────────────────────────────────────────────────────────────

def build_gif(images: list, path: Path):
    """Create an animated GIF from the four captured photos and save it to disk.

    GIF is limited to 256 colours per frame. To get the best possible quality:
    1. All frames are resized first, then combined into one wide image.
    2. A single global 256-colour palette is derived from all frames together
       using FASTOCTREE (better than MEDIANCUT for photos).
    3. Each frame is quantised against this shared palette so colours stay
       consistent across the animation (no flickering between frames).
    4. Floyd-Steinberg dithering (dither=1) softens colour-banding artefacts.
    """
    aspect  = images[0].height / images[0].width
    gif_h   = int(GIF_W * aspect)
    resized = [img.resize((GIF_W, gif_h), Image.LANCZOS) for img in images]

    # Build a global palette by combining all frames side-by-side and quantising once.
    # This ensures every frame shares the same 256 colours → no inter-frame flicker.
    combined = Image.new("RGB", (GIF_W * len(resized), gif_h))
    for i, img in enumerate(resized):
        combined.paste(img, (i * GIF_W, 0))
    global_palette = combined.quantize(colors=256, method=Image.Quantize.FASTOCTREE, dither=0)

    # Apply the global palette to each frame individually with Floyd-Steinberg dithering.
    # dither=1 spreads quantisation error across neighbouring pixels, reducing banding.
    frames = [img.quantize(palette=global_palette, dither=1) for img in resized]

    frames[0].save(
        str(path),
        save_all=True,                    # include all frames in one file
        append_images=frames[1:],         # remaining frames after the first
        duration=GIF_FRAME_DURATION,      # ms each frame is displayed
        loop=GIF_LOOP,                    # 0 = loop forever
        optimize=True,                    # reduce palette size where possible
    )


# ─── Frame helper ─────────────────────────────────────────────────────────────

# Load the custom frame PNG once at startup (None if missing or disabled)
def _load_custom_frame() -> Image.Image | None:
    """Load frame.png if it exists, otherwise return None."""
    if CUSTOM_FRAME_PATH is None:
        return None
    try:
        frame = Image.open(CUSTOM_FRAME_PATH).convert("RGBA")
        return frame
    except FileNotFoundError:
        return None   # no frame.png present – silently fall back to plain border

CUSTOM_FRAME = _load_custom_frame()   # cached at import time; restart to reload


def add_frame(img: Image.Image) -> Image.Image:
    """Composite a custom PNG frame over the photo, or add a plain colour border.

    Custom frame workflow:
      1. The frame PNG is resized to match the photo dimensions.
      2. The photo is converted to RGBA and the frame is pasted on top using
         alpha compositing – transparent pixels in the frame reveal the photo,
         opaque pixels become the decorative border.
      3. The result is converted back to RGB for JPEG saving.

    Plain border fallback:
      Uses ImageOps.expand to add a uniform FRAME_COLOR border of FRAME_WIDTH px.
    """
    if CUSTOM_FRAME is not None:
        # Resize the frame overlay to exactly match the captured photo size
        overlay = CUSTOM_FRAME.resize(img.size, Image.LANCZOS)
        # Work in RGBA so alpha compositing is available
        base = img.convert("RGBA")
        # Paste the frame on top: transparent areas of overlay leave photo visible
        base.paste(overlay, (0, 0), mask=overlay)
        return base.convert("RGB")   # back to RGB for JPEG saving
    else:
        # No custom frame – fall back to the simple plain colour border
        return ImageOps.expand(img, border=FRAME_WIDTH, fill=FRAME_COLOR)


# ─── Strip builder ─────────────────────────────────────────────────────────────

def build_strip(images: list) -> Image.Image:
    """Combine four PIL images into a vertical photo-strip.

    Layout: light-grey canvas, each thumbnail separated by a small gap,
    timestamp centred in the footer. Returns a PIL Image ready to save.
    """
    THUMB_W  = 640   # pixel width of each thumbnail in the strip
    BORDER   = 24    # outer margin on all four sides of the canvas
    GAP      = 12    # vertical gap between consecutive thumbnails
    FOOTER_H = 52    # height reserved below the last thumbnail for the timestamp

    # Preserve the aspect ratio of the first image for all thumbnails
    aspect   = images[0].height / images[0].width
    thumb_h  = int(THUMB_W * aspect)   # thumbnail height in pixels

    # Total canvas dimensions
    canvas_w = THUMB_W + 2 * BORDER
    canvas_h = (BORDER
                + STRIP_COUNT * thumb_h          # all four thumbnail heights
                + (STRIP_COUNT - 1) * GAP        # gaps between thumbnails
                + FOOTER_H                       # space for timestamp text
                + BORDER)                        # bottom margin

    # Create the canvas filled with light grey
    canvas = Image.new("RGB", (canvas_w, canvas_h), (240, 240, 240))
    draw   = ImageDraw.Draw(canvas)   # drawing context for the timestamp text

    # Paste each resized thumbnail onto the canvas, advancing y after each one
    y = BORDER   # start just inside the top border
    for img in images:
        thumb = img.resize((THUMB_W, thumb_h), Image.LANCZOS)   # high-quality downscale
        canvas.paste(thumb, (BORDER, y))   # place thumbnail at (left_margin, y)
        y += thumb_h + GAP                  # move down past the thumbnail and gap

    # Footer: render the current date and time centred below the last thumbnail
    ts_str = datetime.datetime.now().strftime("%d.%m.%Y  %H:%M")
    try:
        # Use DejaVu Sans Bold from the system fonts for a clean look
        fnt = ImageFont.truetype(
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 24)
    except Exception:
        fnt = ImageFont.load_default()   # fall back to PIL built-in font
    bbox = draw.textbbox((0, 0), ts_str, font=fnt)   # measure rendered text size
    tw   = bbox[2] - bbox[0]                          # text width in pixels
    draw.text(
        ((canvas_w - tw) // 2, canvas_h - BORDER - 36),   # horizontally centred
        ts_str, fill=(90, 90, 90), font=fnt,               # dark grey text
    )

    return canvas   # PIL Image ready for .save() or review display


# ─── UI renderer ──────────────────────────────────────────────────────────────

class UI:
    """Handles all pygame drawing. Stateless apart from pre-built font/surface objects."""

    def __init__(self, screen: pygame.Surface):
        self.screen = screen                     # the main pygame display surface
        self.W, self.H = screen.get_size()       # screen dimensions in pixels

        def _font(name: str, size: int, bold: bool = False) -> pygame.font.Font:
            """Helper: load a system font, fall back to pygame default if missing."""
            f = pygame.font.SysFont(name, size, bold=bold)
            return f if f else pygame.font.Font(None, size)

        # Four font sizes used across the UI
        self.f_huge   = _font("dejavusans", 180, bold=True)   # countdown digit
        self.f_large  = _font("dejavusans",  52, bold=True)   # smile prompt
        self.f_medium = _font("dejavusans",  36)               # strip progress badge
        self.f_small  = _font("dejavusans",  26)               # hint text

        # Semi-transparent black bar rendered once at startup and reused every frame
        self._bar_h  = 58   # height of the bottom hint bar in pixels
        self._bar_bg = pygame.Surface((self.W, self._bar_h), pygame.SRCALPHA)
        self._bar_bg.fill((0, 0, 0, 175))   # black at ~70 % opacity

    # ── Shared: live preview ─────────────────────────────────────────────────

    def draw_preview(self, frame: np.ndarray):
        """Blit a raw camera frame to the full screen.

        frame is a (H, W, 4) uint8 array in RGBX byte order.
        picamera2's XBGR8888 format stores bytes as [R, G, B, X] in memory,
        so pygame "RGBX" maps correctly without any channel swapping.
        frombuffer is used instead of surfarray to avoid an axis-transpose copy.
        """
        # Wrap the numpy buffer directly – zero extra copy on the happy path
        surf = pygame.image.frombuffer(
            frame.tobytes(), (PREVIEW_W, PREVIEW_H), "RGBX"
        )
        # If the display is larger than the preview stream, scale to fill
        if (self.W, self.H) != (PREVIEW_W, PREVIEW_H):
            surf = pygame.transform.scale(surf, (self.W, self.H))
        self.screen.blit(surf, (0, 0))   # draw at top-left corner

    # ── Idle overlay ────────────────────────────────────────────────────────

    def draw_idle_overlay(self):
        """Draw the semi-transparent hint bar at the bottom of the idle screen."""
        # Place the bar flush with the bottom edge of the screen
        self.screen.blit(self._bar_bg, (0, self.H - self._bar_h))
        # Render and centre the control hints inside the bar
        hint = self.f_small.render(TXT_IDLE, True, C_GRAY)
        self.screen.blit(
            hint,
            (self.W // 2 - hint.get_width() // 2,   # horizontally centred
             self.H - self._bar_h + 16),             # vertically centred in bar
        )

    # ── Countdown overlay ────────────────────────────────────────────────────

    def draw_countdown(self, val: int, strip_index: int, mode: str):
        """Draw the countdown digit (or smile prompt) and the strip progress badge."""
        # Strip / GIF mode: show mode label + progress in the top-right corner
        if mode in ("strip", "gif"):
            label = "Strip" if mode == "strip" else "GIF"
            badge = self.f_medium.render(
                f"{label}  {strip_index + 1} / {STRIP_COUNT}", True, C_ACCENT
            )
            self.screen.blit(badge, (self.W - badge.get_width() - 20, 20))

        cx, cy = self.W // 2, self.H // 2   # screen centre

        if val > 0:
            # Render the digit twice: a dark shadow offset by (5, 5) pixels
            # and the white text on top, so it reads clearly over any background.
            num_str = str(val)
            shadow  = self.f_huge.render(num_str, True, C_BLACK)
            text    = self.f_huge.render(num_str, True, C_WHITE)
            self.screen.blit(
                shadow,
                (cx - shadow.get_width() // 2 + 5, cy - shadow.get_height() // 2 + 5),
            )
            self.screen.blit(
                text,
                (cx - text.get_width() // 2, cy - text.get_height() // 2),
            )
        else:
            # val == 0: countdown finished, shutter is about to fire – prompt the user
            txt = self.f_large.render(TXT_SMILE, True, C_ACCENT)
            self.screen.blit(
                txt, (cx - txt.get_width() // 2, cy - txt.get_height() // 2)
            )

    # ── Flash ───────────────────────────────────────────────────────────────

    def draw_flash(self):
        """Fill the entire screen white to simulate a camera flash."""
        self.screen.fill(C_WHITE)

    # ── Review ──────────────────────────────────────────────────────────────

    def draw_review(self, surf: pygame.Surface):
        """Display the captured photo/strip centred on a dark background."""
        self.screen.fill(C_DARK)   # dark background so image edges are clear
        # Centre the image on screen
        x = (self.W - surf.get_width())  // 2
        y = (self.H - surf.get_height()) // 2
        self.screen.blit(surf, (x, y))
        # Dismiss hint at the very bottom of the screen
        hint = self.f_small.render(TXT_REVIEW, True, C_GRAY)
        self.screen.blit(
            hint, (self.W // 2 - hint.get_width() // 2, self.H - 36)
        )

    # ── Gallery ──────────────────────────────────────────────────────────────

    def draw_gallery_grid(self, items: list, selected: int, scroll_row: int, vis_rows: int):
        """Draw the thumbnail grid view of the gallery."""
        self.screen.fill(C_DARK)

        # ── Top bar: title ───────────────────────────────────────────────────
        title = self.f_large.render("Galerie", True, C_WHITE)
        self.screen.blit(title, (self.W // 2 - title.get_width() // 2, 10))

        if not items:
            msg = self.f_medium.render("Aucune photo pour l'instant", True, C_GRAY)
            self.screen.blit(msg, (self.W // 2 - msg.get_width() // 2, self.H // 2))
        else:
            total_w = GALLERY_COLS * GALLERY_THUMB_W + (GALLERY_COLS - 1) * GALLERY_PAD
            left    = (self.W - total_w) // 2   # horizontal offset to centre the grid
            top     = 50 + GALLERY_PAD          # below the title bar

            for row_off in range(vis_rows):
                row = scroll_row + row_off
                for col in range(GALLERY_COLS):
                    idx = row * GALLERY_COLS + col
                    if idx >= len(items):
                        break
                    x = left + col * (GALLERY_THUMB_W + GALLERY_PAD)
                    y = top  + row_off * (GALLERY_THUMB_H + GALLERY_PAD)

                    # Thumbnail image
                    self.screen.blit(items[idx].thumb, (x, y))

                    # Accent border around the selected item
                    if idx == selected:
                        pygame.draw.rect(
                            self.screen, C_ACCENT,
                            (x - 3, y - 3, GALLERY_THUMB_W + 6, GALLERY_THUMB_H + 6), 3
                        )

                    # Small "GIF" badge in the top-left corner of GIF thumbnails
                    if items[idx].is_gif:
                        badge     = self.f_small.render("GIF", True, C_WHITE)
                        badge_bg  = pygame.Surface(
                            (badge.get_width() + 8, badge.get_height() + 4), pygame.SRCALPHA
                        )
                        badge_bg.fill((0, 0, 0, 170))
                        self.screen.blit(badge_bg, (x + 4, y + 4))
                        self.screen.blit(badge,    (x + 8, y + 6))

            # Scroll indicator dot row (bottom-right, if content overflows)
            total_rows = max(1, (len(items) + GALLERY_COLS - 1) // GALLERY_COLS)
            if total_rows > vis_rows:
                dot_x = self.W - 20
                for r in range(total_rows):
                    colour = C_ACCENT if r == scroll_row else C_GRAY
                    pygame.draw.circle(self.screen, colour, (dot_x, 60 + r * 14), 4)

        # ── Bottom bar: hints ─────────────────────────────────────────────────
        self.screen.blit(self._bar_bg, (0, self.H - self._bar_h))
        hint = self.f_small.render(
            "↑↓←→ Naviguer   ENTRÉE = Ouvrir   ESC = Retour", True, C_GRAY
        )
        self.screen.blit(hint, (self.W // 2 - hint.get_width() // 2, self.H - self._bar_h + 16))

    def draw_print_feedback(self):
        """Semi-transparent 'Impression en cours…' badge in the top-centre."""
        msg  = self.f_medium.render("🖨  Impression en cours…", True, C_WHITE)
        pad  = 16
        bg   = pygame.Surface((msg.get_width() + pad * 2, msg.get_height() + pad), pygame.SRCALPHA)
        bg.fill((0, 0, 0, 200))
        x = (self.W - bg.get_width()) // 2
        self.screen.blit(bg,  (x, 20))
        self.screen.blit(msg, (x + pad, 20 + pad // 2))

    def draw_print_dialog(self, copies: int):
        """Overlay asking the user how many copies to print."""
        # Semi-transparent dark backdrop
        overlay = pygame.Surface((self.W, self.H), pygame.SRCALPHA)
        overlay.fill((0, 0, 0, 170))
        self.screen.blit(overlay, (0, 0))

        box_w, box_h = 440, 250
        box_x = (self.W - box_w) // 2
        box_y = (self.H - box_h) // 2

        # Box background
        box = pygame.Surface((box_w, box_h), pygame.SRCALPHA)
        box.fill((30, 30, 30, 230))
        self.screen.blit(box, (box_x, box_y))

        # Title
        title = self.f_medium.render("Nombre de copies", True, C_WHITE)
        self.screen.blit(title, (box_x + (box_w - title.get_width()) // 2, box_y + 24))

        # Counter with arrows
        arrow_up   = self.f_large.render("▲", True, C_YELLOW)
        counter    = self.f_large.render(str(copies), True, C_WHITE)
        arrow_down = self.f_large.render("▼", True, C_YELLOW)
        cx = box_x + box_w // 2
        self.screen.blit(arrow_up,   (cx - arrow_up.get_width()   // 2, box_y + 70))
        self.screen.blit(counter,    (cx - counter.get_width()    // 2, box_y + 110))
        self.screen.blit(arrow_down, (cx - arrow_down.get_width() // 2, box_y + 155))

        # Confirm button label
        confirm = self.f_small.render("[ ENTRÉE ou P = Imprimer ]", True, C_YELLOW)
        self.screen.blit(confirm, (box_x + (box_w - confirm.get_width()) // 2, box_y + box_h - 52))

        # Cancel hint
        hint = self.f_small.render("ESC = Annuler", True, C_GRAY)
        self.screen.blit(hint, (box_x + (box_w - hint.get_width()) // 2, box_y + box_h - 28))

    def draw_gallery_full(self, surf: pygame.Surface, is_gif: bool, filename: str):
        """Display one photo or GIF frame fullscreen with filename and navigation hints."""
        self.screen.fill(C_DARK)
        x = (self.W - surf.get_width())  // 2
        y = (self.H - surf.get_height()) // 2
        self.screen.blit(surf, (x, y))

        # Bottom bar: filename on the left, navigation hint on the right
        self.screen.blit(self._bar_bg, (0, self.H - self._bar_h))
        name = self.f_small.render(filename, True, C_WHITE)
        hint = self.f_small.render("← → Suivant/Précédent   P = Imprimer   ESC = Retour", True, C_GRAY)
        self.screen.blit(name, (16, self.H - self._bar_h + 16))
        self.screen.blit(hint, (self.W - hint.get_width() - 16, self.H - self._bar_h + 16))


# ─── Application ──────────────────────────────────────────────────────────────

class FotoBotte:
    """Main application: owns the event loop, state machine, and ties Camera + UI together."""

    def __init__(self):
        self.camera  = Camera()          # camera wrapper (not yet started)
        self.state   = State.IDLE        # initial state
        self.data    = AppData()         # mutable session data
        self.gallery = None              # GalleryState when in State.GALLERY
        self.screen  = None              # set in run() after pygame.init()
        self.ui      = None              # set in run() after display creation
        self.clock   = None              # set in run() for FPS capping

    # ── Lifecycle ────────────────────────────────────────────────────────────

    def run(self):
        """Initialise everything, run the main loop, then clean up."""
        PHOTOS_DIR.mkdir(parents=True, exist_ok=True)   # create photos/ if absent
        GIFS_DIR.mkdir(parents=True, exist_ok=True)     # create gifs/ if absent

        pygame.init()
        # (0, 0) lets pygame choose the native monitor resolution for fullscreen
        self.screen = pygame.display.set_mode((0, 0), pygame.FULLSCREEN)
        pygame.display.set_caption("FotoBotte")
        pygame.mouse.set_visible(False)   # hide cursor for kiosk feel
        self.ui    = UI(self.screen)
        self.clock = pygame.time.Clock()

        self.camera.setup()   # configure and start the camera (takes ~1.5 s)

        try:
            # Main loop: handle input → update state → draw → flip → cap fps
            while self.state != State.EXITING:
                self._handle_events()
                self._update()
                self._draw()
                pygame.display.flip()       # swap back-buffer to screen
                self.clock.tick(FPS)        # sleep to maintain target frame rate
        finally:
            # Always stop the camera and tear down pygame, even after an exception
            self.camera.close()
            pygame.quit()

    # ── Events ───────────────────────────────────────────────────────────────

    def _handle_events(self):
        """Process all pending pygame events for this frame."""
        for ev in pygame.event.get():
            if ev.type == pygame.QUIT:          # window close button
                self.state = State.EXITING
                return

            if ev.type == pygame.KEYDOWN:
                # Q always quits; ESC quits everywhere except the gallery
                if ev.key == pygame.K_q:
                    self.state = State.EXITING
                    return
                if ev.key == pygame.K_ESCAPE:
                    # If the print-copies dialog is open, ESC closes it, not the screen
                    if self.state == State.REVIEW and self.data.print_dialog:
                        self.data.print_dialog = False
                        return
                    if self.state == State.GALLERY and self.gallery.print_dialog:
                        self.gallery.print_dialog = False
                        return
                    if self.state == State.GALLERY:
                        if self.gallery.full_view:
                            self._gallery_close_full()   # fullscreen → grid
                        else:
                            self.state   = State.IDLE    # grid → idle
                            self.gallery = None
                    else:
                        self.state = State.EXITING       # everywhere else → quit
                    return

                if self.state == State.IDLE:
                    if ev.key in (pygame.K_SPACE, pygame.K_RETURN):
                        self._begin("strip")    # start a 4-photo strip
                    elif ev.key == pygame.K_g:
                        self._begin("gif")      # start a 4-photo animated GIF
                    elif ev.key == pygame.K_s:
                        self._begin("single")   # take one photo
                    elif ev.key == pygame.K_v:
                        self._open_gallery()    # open the gallery browser
                elif self.state == State.REVIEW:
                    if self.data.print_dialog:
                        if ev.key == pygame.K_UP:
                            self.data.print_copies = min(9, self.data.print_copies + 1)
                        elif ev.key == pygame.K_DOWN:
                            self.data.print_copies = max(1, self.data.print_copies - 1)
                        elif ev.key in (pygame.K_RETURN, pygame.K_KP_ENTER, pygame.K_p):
                            self._confirm_print(self.data)
                    elif ev.key == pygame.K_p:
                        self._open_print_dialog(self.data, self.data.last_saved_path)
                    else:
                        self._end_review()             # any other key dismisses review
                elif self.state == State.GALLERY:
                    g = self.gallery
                    if g.full_view:
                        if g.print_dialog:
                            if ev.key == pygame.K_UP:
                                g.print_copies = min(9, g.print_copies + 1)
                            elif ev.key == pygame.K_DOWN:
                                g.print_copies = max(1, g.print_copies - 1)
                            elif ev.key in (pygame.K_RETURN, pygame.K_KP_ENTER, pygame.K_p):
                                self._confirm_print(g)
                            return
                        elif ev.key == pygame.K_p:
                            self._open_print_dialog_gallery()    # open dialog for gallery item
                        elif ev.key == pygame.K_LEFT and g.selected > 0:
                            g.selected -= 1
                            self._gallery_open_full()     # previous item
                        elif ev.key == pygame.K_RIGHT and g.selected < len(g.items) - 1:
                            g.selected += 1
                            self._gallery_open_full()     # next item
                    else:
                        if ev.key == pygame.K_LEFT:
                            self._gallery_navigate(-1, 0)
                        elif ev.key == pygame.K_RIGHT:
                            self._gallery_navigate(1, 0)
                        elif ev.key == pygame.K_UP:
                            self._gallery_navigate(0, -1)
                        elif ev.key == pygame.K_DOWN:
                            self._gallery_navigate(0, 1)
                        elif ev.key in (pygame.K_RETURN, pygame.K_SPACE):
                            if g.items:
                                self._gallery_open_full()

            elif ev.type == pygame.MOUSEBUTTONDOWN:
                if self.state == State.IDLE:
                    self._begin("strip")        # tap anywhere to start strip
                elif self.state == State.REVIEW:
                    if not self.data.print_dialog:   # ignore tap while dialog is open
                        self._end_review()          # tap to dismiss review
                elif self.state == State.GALLERY:
                    g = self.gallery
                    if g.full_view:
                        if not g.print_dialog:       # ignore tap while dialog is open
                            self._gallery_close_full()   # tap to return to grid
                    else:
                        hit = self._gallery_hit_test(ev.pos)
                        if hit is not None:
                            if hit == g.selected:
                                self._gallery_open_full()   # second tap = open
                            else:
                                g.selected = hit            # first tap = select

            elif ev.type == pygame.MOUSEWHEEL:
                if self.state == State.GALLERY and not self.gallery.full_view:
                    vis  = self._gallery_visible_rows()
                    rows = max(1, (len(self.gallery.items) + GALLERY_COLS - 1) // GALLERY_COLS)
                    self.gallery.scroll_row = max(
                        0, min(rows - vis, self.gallery.scroll_row - ev.y)
                    )

    # ── State helpers ─────────────────────────────────────────────────────────

    def _begin(self, mode: str):
        """Start a new photo session (strip or single). Resets all session data."""
        self.data      = AppData()   # discard any previous session state
        self.data.mode = mode
        self._start_countdown()

    def _start_countdown(self):
        """Enter COUNTDOWN state and set the deadline for when the shutter fires."""
        self.state              = State.COUNTDOWN
        self.data.cd_deadline   = time.monotonic() + COUNTDOWN_SECS
        self.data.countdown_val = COUNTDOWN_SECS   # start displaying from 3

    def _end_review(self):
        """Leave REVIEW state and return to idle (user dismissed or timeout)."""
        self.state = State.IDLE
        self.data  = AppData()   # release captured images from memory

    # ── Update ───────────────────────────────────────────────────────────────

    def _update(self):
        """Advance the state machine based on elapsed time."""
        now = time.monotonic()

        if self.state == State.COUNTDOWN:
            remaining = self.data.cd_deadline - now
            if remaining > 0:
                # Update the digit shown on screen (3 → 2 → 1)
                self.data.countdown_val = int(remaining) + 1
            else:
                # Countdown expired: show zero (smile prompt), then flash
                self.data.countdown_val = 0
                self.state = State.FLASH
                # The flash screen will be rendered for FLASH_DURATION seconds
                # before the blocking capture call is made, ensuring display.flip()
                # has shown the white frame before the camera blocks the thread.
                self.data.flash_deadline = now + FLASH_DURATION

        elif self.state == State.FLASH:
            if now >= self.data.flash_deadline:
                # At least one white frame has been shown; it is safe to block now.
                self._do_capture()

        elif self.state == State.REVIEW:
            # Advance GIF animation frame when the frame duration has elapsed
            if self.data.gif_surfaces and now >= self.data.gif_next_tick:
                self.data.gif_frame_idx = (self.data.gif_frame_idx + 1) % len(self.data.gif_surfaces)
                self.data.gif_next_tick = now + GIF_FRAME_DURATION / 1000
            if now >= self.data.review_deadline:
                self._end_review()   # auto-dismiss after REVIEW_DURATION seconds

        elif self.state == State.GALLERY:
            g = self.gallery
            # Advance animated GIF frame in fullscreen gallery view
            if g.full_view and len(g.full_surfs) > 1 and now >= g.full_next:
                g.full_idx  = (g.full_idx + 1) % len(g.full_surfs)
                g.full_next = now + g.full_surfs[g.full_idx][1] / 1000

    def _do_capture(self):
        """Perform the actual photo capture. BLOCKING for ~0.5–1.5 s."""
        img = self.camera.capture_still()   # high-res PIL Image
        img = add_frame(img)                # add border before saving/display
        self.data.captured.append(img)      # accumulate frames for multi-photo modes

        if self.data.mode == "single":
            self._save_single(img)   # write foto_TIMESTAMP.jpg to photos/
            self._enter_review(img)  # show the photo on screen

        elif self.data.mode in ("strip", "gif"):
            self.data.strip_index += 1   # count this capture
            if self.data.strip_index < STRIP_COUNT:
                # Still need more photos – restart countdown for the next one
                self._start_countdown()
            else:
                # All four photos captured
                ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
                if self.data.mode == "strip":
                    # Save each individual frame to photos/
                    for i, im in enumerate(self.data.captured, start=1):
                        im.save(str(PHOTOS_DIR / f"foto_{ts}_{i}.jpg"), "JPEG", quality=92)
                    # Save the assembled vertical strip to photos/
                    strip      = build_strip(self.data.captured)
                    strip_path = PHOTOS_DIR / f"strip_{ts}.jpg"
                    strip.save(str(strip_path), "JPEG", quality=92)
                    self.data.last_saved_path = strip_path   # remember for printing
                    self._enter_review(strip)   # show the completed strip

                else:  # gif mode
                    # Save the animated GIF to gifs/ (separate folder)
                    build_gif(self.data.captured, GIFS_DIR / f"anim_{ts}.gif")
                    # Play back the 4 frames as a looping animation in the review
                    self._enter_gif_review()

    def _save_single(self, img: Image.Image):
        """Save a single captured photo to disk with a timestamp filename."""
        ts   = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        path = PHOTOS_DIR / f"foto_{ts}.jpg"
        img.save(str(path), "JPEG", quality=92)
        self.data.last_saved_path = path   # remember for printing

    def _enter_review(self, img: Image.Image):
        """Scale the PIL image to fit the screen and enter REVIEW state."""
        sw, sh = self.screen.get_size()
        # Scale factor that fits the image inside the screen without cropping
        scale  = min(sw / img.width, sh / img.height)
        dw     = int(img.width  * scale)   # display width in pixels
        dh     = int(img.height * scale)   # display height in pixels
        scaled = img.resize((dw, dh), Image.LANCZOS)   # high-quality downscale

        arr  = np.array(scaled)   # convert PIL Image to (H, W, 3) uint8 array
        # frombuffer wraps the bytes directly; "RGB" matches PIL's 3-channel RGB
        surf = pygame.image.frombuffer(arr.tobytes(), (dw, dh), "RGB")
        # .convert() copies into the display's native pixel format for fast blitting
        # on every subsequent review frame (avoids per-blit format conversion)
        self.data.review_surface  = surf.convert()
        self.data.review_deadline = time.monotonic() + REVIEW_DURATION
        self.state = State.REVIEW

    def _enter_gif_review(self):
        """Pre-scale all captured frames into pygame surfaces for GIF playback."""
        sw, sh = self.screen.get_size()
        first  = self.data.captured[0]
        scale  = min(sw / first.width, sh / first.height)
        dw     = int(first.width  * scale)
        dh     = int(first.height * scale)

        surfaces = []
        for img in self.data.captured:
            scaled = img.resize((dw, dh), Image.LANCZOS)
            arr    = np.array(scaled)
            surf   = pygame.image.frombuffer(arr.tobytes(), (dw, dh), "RGB")
            surfaces.append(surf.convert())   # display-native format for fast blitting

        self.data.gif_surfaces    = surfaces
        self.data.gif_frame_idx   = 0
        self.data.gif_next_tick   = time.monotonic() + GIF_FRAME_DURATION / 1000
        self.data.review_deadline = time.monotonic() + REVIEW_DURATION
        self.state = State.REVIEW

    # ── Printing ─────────────────────────────────────────────────────────────

    def _prepare_for_print(self, path: Path) -> Path:
        """Scale and centre the image onto a postcard-sized white canvas.

        The SELPHY CP1200 is strict about image dimensions. Pre-sizing in Python
        guarantees a JPEG the printer can always process, regardless of the source
        aspect ratio (single photo, portrait strip, GIF frame, etc.).

        Landscape images  → canvas 1748×1181 (postcard landscape)
        Portrait images   → canvas 1181×1748 (postcard portrait)
        """
        img = Image.open(str(path)).convert("RGB")
        # Choose canvas orientation to match the image
        if img.width >= img.height:
            canvas_w, canvas_h = POSTCARD_LONG, POSTCARD_SHORT   # landscape
        else:
            canvas_w, canvas_h = POSTCARD_SHORT, POSTCARD_LONG   # portrait

        # Scale to fill as much of the canvas as possible (letterbox)
        scale = min(canvas_w / img.width, canvas_h / img.height)
        new_w = int(img.width  * scale)
        new_h = int(img.height * scale)
        img   = img.resize((new_w, new_h), Image.LANCZOS)

        canvas = Image.new("RGB", (canvas_w, canvas_h), (255, 255, 255))
        canvas.paste(img, ((canvas_w - new_w) // 2, (canvas_h - new_h) // 2))

        tmp = tempfile.NamedTemporaryFile(suffix=".jpg", delete=False)
        canvas.save(tmp.name, "JPEG", quality=95)   # no DPI metadata – causes format error on SELPHY
        tmp.close()
        return Path(tmp.name)

    @staticmethod
    def _ipp_attr(tag: int, name: str, value: str) -> bytes:
        """Encode one IPP attribute as bytes (tag + name_len + name + val_len + value)."""
        name_b  = name.encode()
        value_b = value.encode()
        return (struct.pack('>B', tag)
                + struct.pack('>H', len(name_b))  + name_b
                + struct.pack('>H', len(value_b)) + value_b)

    def _print_file(self, path: Path):
        """Pre-size the image then send an IPP Print-Job directly to ipp-usb.

        We bypass the CUPS filter chain entirely.  The ipp-usb daemon exposes the
        Canon SELPHY CP1200 as an IPP server on localhost:60000; we build a minimal
        IPP/2.0 Print-Job request in Python and POST it via HTTP.  This avoids the
        gstoraster filter that was failing with "Can't detect file type" when jobs
        were submitted through the cups-browsed / implicitclass CUPS queue.

        The HTTP call is made in a daemon thread so the UI stays responsive during
        the few seconds it takes to transfer the JPEG to the printer.
        """
        def _send():
            import traceback
            log = open(SCRIPT_DIR / "print.log", "a")
            try:
                ready      = self._prepare_for_print(path)
                jpeg_bytes = ready.read_bytes()   # entire JPEG into memory (≤1.5 MB)
                log.write(f"[print] sending {len(jpeg_bytes)} bytes from {path}\n")

                # IPP value-tag constants (RFC 8011 §5.1)
                T_CHARSET  = 0x47
                T_LANGUAGE = 0x48
                T_URI      = 0x45
                T_MIME     = 0x49
                T_NAME     = 0x42
                T_KEYWORD  = 0x4A

                printer_uri = f"ipp://{IPP_USB_HOST}:{IPP_USB_PORT}{IPP_USB_PATH}"

                # Build the IPP attribute groups
                op_group = (
                    b'\x01'   # operation-attributes-tag
                    + self._ipp_attr(T_CHARSET,  'attributes-charset',          'utf-8')
                    + self._ipp_attr(T_LANGUAGE, 'attributes-natural-language', 'en')
                    + self._ipp_attr(T_URI,      'printer-uri',                 printer_uri)
                    + self._ipp_attr(T_NAME,     'job-name',                    'fotobotte')
                    + self._ipp_attr(T_MIME,     'document-format',             'image/jpeg')
                )
                # IPP/2.0 Print-Job request header: version(2) + op-id(2) + request-id(4)
                # No job-attributes group: omitting the media keyword lets the printer
                # use whatever paper is loaded, and avoids the 0x0411 document-format-error
                # that a media keyword or DPI metadata in the JPEG can trigger on the SELPHY.
                ipp_header = struct.pack('>HHI', 0x0200, 0x0005, 1)
                ipp_body   = ipp_header + op_group + b'\x03' + jpeg_bytes

                conn = http.client.HTTPConnection(IPP_USB_HOST, IPP_USB_PORT, timeout=60)
                conn.request(
                    'POST', IPP_USB_PATH, ipp_body,
                    {'Content-Type':   'application/ipp',
                     'Content-Length': str(len(ipp_body))},
                )
                resp = conn.getresponse()
                body = resp.read()   # drain response so connection can be reused/closed cleanly
                conn.close()
                # Parse IPP status code from first 8 bytes: version(2) status(2) req-id(4)
                status = int.from_bytes(body[2:4], 'big') if len(body) >= 4 else -1
                log.write(f"[print] HTTP {resp.status}, IPP status 0x{status:04x}\n")
            except Exception:
                log.write(f"[print] exception:\n{traceback.format_exc()}\n")
            finally:
                log.close()

        threading.Thread(target=_send, daemon=True).start()

    def _open_print_dialog(self, holder, path):
        """Open the print-copies dialog on *holder* (AppData or GalleryState)."""
        if path and path.exists():
            holder.print_pending = path
            holder.print_copies  = 1
            holder.print_dialog  = True

    def _open_print_dialog_gallery(self):
        """Resolve the gallery item path then open the print-copies dialog."""
        g    = self.gallery
        item = g.items[g.selected]
        if not item.is_gif:
            self._open_print_dialog(g, item.path)
        else:
            # Export current GIF frame to a temp JPEG so we have a plain Path
            surf, _ = g.full_surfs[g.full_idx]
            arr     = pygame.surfarray.array3d(surf).transpose(1, 0, 2)
            img     = Image.fromarray(arr)
            with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tmp:
                img.save(tmp.name, "JPEG", quality=92)
            self._open_print_dialog(g, Path(tmp.name))

    def _confirm_print(self, holder):
        """Send the pending print job *copies* times, then close the dialog."""
        path   = holder.print_pending
        copies = holder.print_copies
        if path and path.exists():
            for _ in range(copies):
                self._print_file(path)
            holder.print_msg_until = time.monotonic() + PRINT_MSG_SECS
        holder.print_dialog  = False
        holder.print_pending = None

    # ── Gallery ──────────────────────────────────────────────────────────────

    def _open_gallery(self):
        """Scan photos/ and gifs/ for files, build thumbnails, enter GALLERY state."""
        g = GalleryState()
        all_files = []
        for p in PHOTOS_DIR.glob("*.jpg"):
            all_files.append((p, False))
        for p in GIFS_DIR.glob("*.gif"):
            all_files.append((p, True))
        all_files.sort(key=lambda x: x[0].stat().st_mtime, reverse=True)   # newest first
        for path, is_gif in all_files:
            thumb = self._make_gallery_thumb(path, is_gif)
            if thumb:
                g.items.append(GalleryItem(path, is_gif, thumb))
        self.gallery = g
        self.state   = State.GALLERY

    def _make_gallery_thumb(self, path: Path, is_gif: bool) -> pygame.Surface | None:
        """Load a file, centre-crop to 16:9, resize to thumbnail dimensions."""
        try:
            img = Image.open(str(path))
            if is_gif:
                img.seek(0)   # first frame for animated GIFs
            img = img.convert("RGB")
            w, h = img.size
            tgt  = GALLERY_THUMB_W / GALLERY_THUMB_H
            if w / h > tgt:                          # too wide: crop sides
                new_w = int(h * tgt)
                img   = img.crop(((w - new_w) // 2, 0, (w + new_w) // 2, h))
            else:                                    # too tall: crop top/bottom
                new_h = int(w / tgt)
                img   = img.crop((0, (h - new_h) // 2, w, (h + new_h) // 2))
            img  = img.resize((GALLERY_THUMB_W, GALLERY_THUMB_H), Image.LANCZOS)
            arr  = np.array(img)
            surf = pygame.image.frombuffer(
                arr.tobytes(), (GALLERY_THUMB_W, GALLERY_THUMB_H), "RGB"
            )
            return surf.convert()
        except Exception:
            return None

    def _gallery_navigate(self, dx: int, dy: int):
        """Move selection by dx columns and dy rows; adjust scroll to keep it visible."""
        g = self.gallery
        n = len(g.items)
        if n == 0:
            return
        g.selected = max(0, min(n - 1, g.selected + dx + dy * GALLERY_COLS))
        sel_row  = g.selected // GALLERY_COLS
        vis_rows = self._gallery_visible_rows()
        if sel_row < g.scroll_row:
            g.scroll_row = sel_row
        elif sel_row >= g.scroll_row + vis_rows:
            g.scroll_row = sel_row - vis_rows + 1

    def _gallery_visible_rows(self) -> int:
        """How many thumbnail rows fit between the top and bottom bars."""
        available = self.screen.get_height() - 100   # 50px top bar + 50px bottom bar
        return max(1, available // (GALLERY_THUMB_H + GALLERY_PAD))

    def _gallery_hit_test(self, pos: tuple) -> int | None:
        """Return the gallery item index under mouse position pos, or None."""
        g = self.gallery
        if not g.items:
            return None
        total_w  = GALLERY_COLS * GALLERY_THUMB_W + (GALLERY_COLS - 1) * GALLERY_PAD
        left     = (self.screen.get_width() - total_w) // 2
        top      = 50 + GALLERY_PAD
        vis_rows = self._gallery_visible_rows()
        mx, my   = pos
        for row_off in range(vis_rows):
            row = g.scroll_row + row_off
            for col in range(GALLERY_COLS):
                idx = row * GALLERY_COLS + col
                if idx >= len(g.items):
                    return None
                x = left + col * (GALLERY_THUMB_W + GALLERY_PAD)
                y = top  + row_off * (GALLERY_THUMB_H + GALLERY_PAD)
                if x <= mx < x + GALLERY_THUMB_W and y <= my < y + GALLERY_THUMB_H:
                    return idx
        return None

    def _gallery_open_full(self):
        """Load the selected item at screen resolution for fullscreen display."""
        g    = self.gallery
        item = g.items[g.selected]
        sw, sh = self.screen.get_size()
        surfs  = []
        try:
            pil = Image.open(str(item.path))
            while True:
                duration = pil.info.get('duration', GIF_FRAME_DURATION)
                frame    = pil.convert("RGB")
                scale    = min(sw / frame.width, sh / frame.height)
                dw, dh   = int(frame.width * scale), int(frame.height * scale)
                frame    = frame.resize((dw, dh), Image.LANCZOS)
                arr      = np.array(frame)
                surf     = pygame.image.frombuffer(arr.tobytes(), (dw, dh), "RGB")
                surfs.append((surf.convert(), duration))
                if not item.is_gif:
                    break              # JPEGs have only one frame
                pil.seek(pil.tell() + 1)
        except EOFError:
            pass   # normal end of GIF frames
        except Exception:
            return
        g.full_surfs = surfs
        g.full_idx   = 0
        g.full_next  = time.monotonic() + surfs[0][1] / 1000
        g.full_view  = True

    def _gallery_close_full(self):
        """Return from fullscreen back to the thumbnail grid."""
        g = self.gallery
        g.full_view  = False
        g.full_surfs = []

    # ── Draw ─────────────────────────────────────────────────────────────────

    def _draw(self):
        """Render the current frame based on the active state."""
        if self.state in (State.IDLE, State.COUNTDOWN):
            # Both idle and countdown show the live camera preview as the background
            frame = self.camera.get_frame()
            self.ui.draw_preview(frame)
            if self.state == State.IDLE:
                self.ui.draw_idle_overlay()    # hint bar at the bottom
            else:
                self.ui.draw_countdown(        # countdown digit + strip badge
                    self.data.countdown_val,
                    self.data.strip_index,
                    self.data.mode,
                )

        elif self.state == State.FLASH:
            self.ui.draw_flash()   # solid white; blocking capture follows next tick

        elif self.state == State.REVIEW:
            if self.data.gif_surfaces:
                surf = self.data.gif_surfaces[self.data.gif_frame_idx]
                self.ui.draw_review(surf)
            elif self.data.review_surface:
                self.ui.draw_review(self.data.review_surface)
            # Print feedback badge or copies dialog (mutually exclusive)
            if self.data.print_dialog:
                self.ui.draw_print_dialog(self.data.print_copies)
            elif time.monotonic() < self.data.print_msg_until:
                self.ui.draw_print_feedback()

        elif self.state == State.GALLERY:
            g = self.gallery
            if g.full_view and g.full_surfs:
                item = g.items[g.selected]
                self.ui.draw_gallery_full(
                    g.full_surfs[g.full_idx][0],
                    item.is_gif,
                    item.path.name,
                )
                if g.print_dialog:
                    self.ui.draw_print_dialog(g.print_copies)
                elif time.monotonic() < g.print_msg_until:
                    self.ui.draw_print_feedback()
            else:
                self.ui.draw_gallery_grid(
                    g.items, g.selected, g.scroll_row,
                    self._gallery_visible_rows(),
                )


# ─── Entry point ──────────────────────────────────────────────────────────────

def main():
    app = FotoBotte()
    try:
        app.run()
    except KeyboardInterrupt:
        pass   # Ctrl+C in the terminal is treated as a clean exit


if __name__ == "__main__":
    main()
