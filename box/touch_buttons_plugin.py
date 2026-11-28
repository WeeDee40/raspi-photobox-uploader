# -*- coding: utf-8 -*-

"""Pibooth Touch Buttons Plugin

Renders a bottom action bar with large, clearly labelled touch buttons in the
'wait' and 'print' states.  A solid dark strip is drawn across the bottom of
the screen so buttons never conflict with pibooth's icons or hint text above.

Layout (both states)
--------------------
┌─────────────────────────────────────────┐
│                                         │
│    pibooth content (constrained here)  │
│                                         │
├─────────────────┬───────────────────────┤  ← bar top border
│  left action    │  right action         │  ← bottom bar (~22 % height)
└─────────────────┴───────────────────────┘

Wait state  :  FOTO (left)  │  DRUCKEN (right, only if reprint possible)
Print state :  ÜBERSPRINGEN (left, secondary) │  DRUCKEN (right, primary)

Hook call order
---------------
External plugins are registered before core plugins → called after them (LIFO).
ViewPlugin paints the background first, then this plugin draws the bar on top,
then pygame.display.update() makes it visible.

Background layout fix
---------------------
win._update_background is monkey-patched in state_wait_enter to pass a
subsurface (upper content area only) to Background.resize()/paint(). This
prevents pibooth from placing text/icons in the bar zone.
"""

import json
import time
import types
import pygame
import pibooth
from pibooth.utils import PoolingTimer, get_event_pos

__version__ = "1.2.0"

# Anzeige des aktiven Events oben am Bildschirm (seit 1.2.0): nur in den ersten
# Minuten nach dem Start, damit man beim Einrichten sieht, welches Event der
# Uploader gewählt hat; danach sehen die Gäste nichts davon.
_EVENT_DATEI = "/home/patrick/photobox-uploader/active_event.json"
_EVENT_ANZEIGE_SEKUNDEN = 600   # Vorgabe; pibooth.cfg [TOUCH_BUTTONS] event_anzeige_sekunden
_start_zeit = None
_event_text = None
_event_sichtbar = False           # steht die Zeile gerade auf dem Bildschirm?

_PRESS_FEEDBACK_DURATION = 0.25   # seconds button stays highlighted

# ---------------------------------------------------------------------------
# Module-level press timers
# ---------------------------------------------------------------------------

_capture_timer = PoolingTimer(_PRESS_FEEDBACK_DURATION, start=False)
_print_timer   = PoolingTimer(_PRESS_FEEDBACK_DURATION, start=False)
_skip_timer    = PoolingTimer(_PRESS_FEEDBACK_DURATION, start=False)

_win_patched = False  # applied at most once per process


def _patch_win_for_bar(win, cfg):
    """Monkey-patch win._update_background so that Background objects are given
    a subsurface that covers only the upper content area (above the bar).

    This prevents pibooth from placing text/icons inside the bar zone.
    The full surface is cleared with the background colour first so the bar
    area never shows stale pixels between state transitions.
    """
    def _patched(self, bkgd):
        _, _, _, _, bar_ratio, _ = _read_cfg(cfg)
        w, h = self.surface.get_size()
        bar_h = int(h * bar_ratio)
        content_surf = self.surface.subsurface(pygame.Rect(0, 0, w, h - bar_h))

        self._current_background = self._buffered_images.setdefault(str(bkgd), bkgd)
        self._current_background.set_color(self.bg_color)
        self._current_background.set_outlines(self.debug)
        self._current_background.set_text_color(self.text_color)
        # Clear the entire surface first (bar area gets background colour)
        self.surface.fill(self.bg_color)
        # Resize and paint background into the content area only
        self._current_background.resize(content_surf)
        self._current_background.paint(content_surf)
        self._update_capture_number()
        self._update_print_number()

    win._update_background = types.MethodType(_patched, win)


# ---------------------------------------------------------------------------
# Drawing helpers
# ---------------------------------------------------------------------------

def _draw_bar(surface, w, h, bar_h, color=(10, 10, 10), alpha=235):
    """Draw a full-width semi-opaque strip at the bottom of *surface*."""
    bar = pygame.Surface((w, bar_h), pygame.SRCALPHA)
    bar.fill((color[0], color[1], color[2], alpha))
    # Subtle separator line at the top of the bar
    pygame.draw.line(bar, (90, 90, 90, 200), (0, 0), (w, 0), 1)
    surface.blit(bar, (0, h - bar_h))


def _draw_button(surface, rect, label, text_color,
                 pressed=False, border_radius=14, fill_alpha=60, border_alpha=180):
    """Draw a rounded button *inside* an already-drawn bar.

    The button itself is only lightly filled so the bar colour shows through,
    keeping the visual weight on the bar rather than on each button individually.
    The white border and text make the tap target obvious.
    """
    btn = pygame.Surface((rect.width, rect.height), pygame.SRCALPHA)

    fill = (255, 255, 255, fill_alpha + (40 if pressed else 0))
    pygame.draw.rect(btn, fill, btn.get_rect(), border_radius=border_radius)

    border = (255, 255, 255, border_alpha + (55 if pressed else 0))
    pygame.draw.rect(btn, border, btn.get_rect(), width=2, border_radius=border_radius)

    font_size = max(14, rect.height // 2)
    try:
        font = pygame.font.Font(None, font_size)
    except Exception:
        font = pygame.font.SysFont(None, font_size)

    text_surf = font.render(label, True, text_color)
    text_rect = text_surf.get_rect(center=btn.get_rect().center)
    btn.blit(text_surf, text_rect)

    surface.blit(btn, rect.topleft)


def _is_left_half(pos, win_rect):
    return pos[0] < win_rect.width // 2


def _detect_press(events, display_size, win_rect):
    """Return (left_pressed, right_pressed) for FINGERDOWN / MOUSEBUTTONDOWN."""
    left = right = False
    for event in events:
        if event.type == pygame.MOUSEBUTTONDOWN and event.button in (1, 2, 3):
            if _is_left_half(event.pos, win_rect):
                left = True
            else:
                right = True
        elif event.type == pygame.FINGERDOWN:
            pos = get_event_pos(display_size, event)
            if _is_left_half(pos, win_rect):
                left = True
            else:
                right = True
    return left, right


def _is_pressed(timer):
    """True while the press-feedback timer is still running."""
    return timer.time is not None and not timer.is_timeout()


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

@pibooth.hookimpl
def pibooth_configure(cfg):
    cfg.add_option('TOUCH_BUTTONS', 'capture_btn_label', 'FOTO AUFNEHMEN',
                   "Label on the capture button (wait state)")
    cfg.add_option('TOUCH_BUTTONS', 'print_btn_label', 'DRUCKEN',
                   "Label on the print button (wait + print state)")
    cfg.add_option('TOUCH_BUTTONS', 'skip_btn_label', 'FOTO LÖSCHEN',
                   "Label on the skip button (print state)")
    cfg.add_option('TOUCH_BUTTONS', 'bar_color', (10, 10, 10),
                   "RGB colour of the bottom bar background")
    cfg.add_option('TOUCH_BUTTONS', 'bar_height_ratio', 0.22,
                   "Bottom bar height as fraction of screen height (0.15 – 0.35)")
    cfg.add_option('TOUCH_BUTTONS', 'event_anzeige_sekunden', _EVENT_ANZEIGE_SEKUNDEN,
                   "So lange nach dem Start steht das aktive Event oben am Bildschirm (Sekunden)")
    cfg.add_option('TOUCH_BUTTONS', 'bar_alpha', 235,
                   "Bar transparency: 0 invisible – 255 fully opaque")


def _read_cfg(cfg):
    """Return all plugin settings with safe fallbacks."""
    def _get(fn, *args, default):
        try:
            return fn(*args)
        except Exception:
            return default

    return (
        _get(cfg.get,      'TOUCH_BUTTONS', 'capture_btn_label', default='FOTO'),
        _get(cfg.get,      'TOUCH_BUTTONS', 'print_btn_label',   default='DRUCKEN'),
        _get(cfg.get,      'TOUCH_BUTTONS', 'skip_btn_label',    default='ÜBERSPRINGEN'),
        _get(cfg.gettyped, 'TOUCH_BUTTONS', 'bar_color',         default=(10, 10, 10)),
        max(0.15, min(0.35,
            _get(cfg.getfloat, 'TOUCH_BUTTONS', 'bar_height_ratio', default=0.22))),
        max(0, min(255,
            _get(cfg.getint,   'TOUCH_BUTTONS', 'bar_alpha',         default=235))),
    )


# ---------------------------------------------------------------------------
# Wait state
# ---------------------------------------------------------------------------

def _lies_event_text():
    """(Text, Warnung?) für die Anzeige oben, aus der Datei des Uploaders."""
    try:
        with open(_EVENT_DATEI, encoding="utf-8") as f:
            event = json.load(f)
    except (OSError, ValueError):
        return "Kein Event gewählt – Fotos werden nicht hochgeladen", True
    if not event.get("id"):
        return "Kein Event gewählt – Fotos werden nicht hochgeladen", True
    datum = str(event.get("event_date", ""))[:10]
    if len(datum) == 10:
        datum = "%s.%s.%s" % (datum[8:10], datum[5:7], datum[0:4])
    text = "Event: %s · %s" % (event.get("event_name", "?"), datum)
    if event.get("_environment") == "test":
        text += " · TESTUMGEBUNG"
    return text, event.get("_environment") == "test"


def _draw_event_line(surface, w, text_color, win, cfg):
    """Zeichnet die Event-Zeile oben, solange die Anzeigezeit läuft.

    pibooth malt den Hintergrund im Wartezustand nicht bei jedem Durchlauf neu;
    nach Ablauf der Zeit wird er deshalb einmal neu aufgebaut, sonst bliebe die
    Zeile bis zum nächsten Foto stehen.
    """
    global _event_text, _event_sichtbar
    try:
        dauer = cfg.getint('TOUCH_BUTTONS', 'event_anzeige_sekunden')
    except Exception:
        dauer = _EVENT_ANZEIGE_SEKUNDEN
    if _start_zeit is None or time.monotonic() - _start_zeit > dauer:
        if _event_sichtbar:
            _event_sichtbar = False
            win.update()   # Hintergrund neu, die Leiste zeichnet state_wait_do danach wieder
        return
    _event_sichtbar = True
    if _event_text is None:
        _event_text = _lies_event_text()
    text, warnung = _event_text
    h = surface.get_size()[1]
    font_size = max(16, h // 28)
    try:
        font = pygame.font.Font(None, font_size)
    except Exception:
        font = pygame.font.SysFont(None, font_size)
    farbe = (255, 200, 60) if warnung else text_color
    text_surf = font.render(text, True, farbe)
    pad = font_size // 3
    box = pygame.Surface((min(w - 2 * pad, text_surf.get_width() + 2 * pad), text_surf.get_height() + pad), pygame.SRCALPHA)
    box.fill((0, 0, 0, 170))
    box.blit(text_surf, (pad, pad // 2))
    surface.blit(box, (pad, pad))


@pibooth.hookimpl
def state_wait_enter(cfg, app, win):
    global _win_patched, _start_zeit
    if _start_zeit is None:
        _start_zeit = time.monotonic()
    if not _win_patched:
        _patch_win_for_bar(win, cfg)
        _win_patched = True
        win.update()  # Re-render background with constrained layout
    _capture_timer.reset()
    _print_timer.reset()


@pibooth.hookimpl
def state_wait_do(cfg, app, win, events):
    win_rect = win.get_rect()
    left_pressed, right_pressed = _detect_press(events, win.display_size, win_rect)
    if left_pressed:
        _capture_timer.start()
    if right_pressed:
        _print_timer.start()

    capture_label, print_label, _, bar_color, bar_ratio, bar_alpha = _read_cfg(cfg)

    surface = win.surface
    w, h    = surface.get_size()
    bar_h   = int(h * bar_ratio)
    margin  = int(bar_h * 0.12)        # inner padding inside the bar
    half_w  = w // 2
    btn_h   = bar_h - 2 * margin
    btn_w   = half_w - 2 * margin

    # ── Bar ─────────────────────────────────────────────────────────────────
    _draw_bar(surface, w, h, bar_h, color=bar_color, alpha=bar_alpha)
    _draw_event_line(surface, w, win.text_color, win, cfg)

    bar_top     = h - bar_h
    text_color  = win.text_color

    # ── Capture / FOTO button (left half of bar) ─────────────────────────────
    capture_rect = pygame.Rect(margin, bar_top + margin, btn_w, btn_h)
    _draw_button(surface, capture_rect, capture_label, text_color,
                 pressed=_is_pressed(_capture_timer))

    # ── Reprint / DRUCKEN button (right half) – only when applicable ─────────
    can_reprint = (
        app.printer.is_ready()
        and app.count.remaining_duplicates > 0
        and app.previous_picture is not None
    )
    if can_reprint:
        print_rect = pygame.Rect(half_w + margin, bar_top + margin, btn_w, btn_h)
        _draw_button(surface, print_rect, print_label, text_color,
                     pressed=_is_pressed(_print_timer))


# ---------------------------------------------------------------------------
# Print state
# ---------------------------------------------------------------------------

@pibooth.hookimpl
def state_print_enter(cfg, app, win):
    _print_timer.reset()
    _skip_timer.reset()


@pibooth.hookimpl
def state_print_do(cfg, app, win, events):
    win_rect = win.get_rect()
    printer_ready = app.printer.is_ready()

    # Left half = skip (capture event), right half = print
    for event in events:
        if event.type == pygame.MOUSEBUTTONDOWN and event.button in (1, 2, 3):
            if _is_left_half(event.pos, win_rect):
                _skip_timer.start()
            elif printer_ready:
                _print_timer.start()
        elif event.type == pygame.FINGERDOWN:
            pos = get_event_pos(win.display_size, event)
            if _is_left_half(pos, win_rect):
                _skip_timer.start()
            elif printer_ready:
                _print_timer.start()

    _, print_label, skip_label, bar_color, bar_ratio, bar_alpha = _read_cfg(cfg)

    surface = win.surface
    w, h    = surface.get_size()
    bar_h   = int(h * bar_ratio)
    margin  = int(bar_h * 0.12)
    half_w  = w // 2
    btn_h   = bar_h - 2 * margin
    btn_w   = half_w - 2 * margin

    # ── Bar ─────────────────────────────────────────────────────────────────
    _draw_bar(surface, w, h, bar_h, color=bar_color, alpha=bar_alpha)

    bar_top    = h - bar_h
    text_color = win.text_color

    # ── DRUCKEN – right half, nur wenn Drucker verfügbar ────────────────────
    if printer_ready:
        print_rect = pygame.Rect(half_w + margin, bar_top + margin, btn_w, btn_h)
        _draw_button(surface, print_rect, print_label, text_color,
                     pressed=_is_pressed(_print_timer))

    # ── FOTO LÖSCHEN – left half, same size as DRUCKEN ───────────────────────
    skip_rect = pygame.Rect(margin, bar_top + margin, btn_w, btn_h)
    _draw_button(surface, skip_rect, skip_label, text_color,
                 pressed=_is_pressed(_skip_timer),
                 fill_alpha=30, border_alpha=120)  # more subtle than DRUCKEN
