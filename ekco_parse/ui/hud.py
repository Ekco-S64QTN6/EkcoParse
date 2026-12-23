"""Click-through game HUD (Qt).

A display-only overlay: frameless, transparent, never takes focus, and marked
``WindowTransparentForInput`` so the compositor gives it an empty input region —
every mouse click goes straight through to the game underneath, like a classic
Windows game overlay. Kitty cannot do this, which is why the Textual dashboard
always swallowed clicks.

Wayland does not let clients position or raise themselves; placement and
always-on-top come from a KWin window rule matching the app id ``ekco-hud``.

Window decoration / interaction is configurable via the ``hud`` section of
``config.yaml``:

    hud:
      frameless: true        # false -> show title bar + borders
      always_on_top: true
      click_through: true    # false -> HUD (and its title bar) accept mouse input
"""

import os
import sys
import time
from typing import Dict, List, Optional, Tuple

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import (
    QColor, QFont, QFontMetrics, QGuiApplication, QPainter, QPainterPath, QPen, QPixmap,
)
from PySide6.QtWidgets import QApplication, QWidget

from ekco_parse import problems
from ekco_parse.config import Config, load_config
from ekco_parse.models import Timer
from ekco_parse.session import LogSession
from ekco_parse.spells import SPELL_DB
from ekco_parse.ui.effects import HOT, RAIN_SEC, READY, Effects, blink, urgency

APP_ID = "ekco-hud"
GAME_PROCESS = "eqgame.exe"
# Timers whose end is good news, and what to call it. The rest say RECAST.
READY_WORDS = {"respawn": "SPAWN", "cooldown": "READY"}


def _rgb(color: Optional[str]) -> Tuple[int, int, int]:
    return QColor(color or "#00F5FF").getRgb()[:3]


def game_running() -> bool:
    """True if the EverQuest client (under Wine) is running."""
    try:
        for pid in os.listdir("/proc"):
            if pid.isdigit():
                try:
                    with open(f"/proc/{pid}/comm") as f:
                        if f.read().strip() == GAME_PROCESS:
                            return True
                except OSError:
                    continue
    except OSError:
        pass
    return False


def fmt_time(seconds: float) -> str:
    s = max(0, int(round(seconds)))
    if s >= 3600:
        return f"{s // 3600}h{(s % 3600) // 60:02d}"
    return f"{s // 60}:{s % 60:02d}"


class HudWindow(QWidget):
    def __init__(self, config: Config):
        super().__init__()
        hud = config.raw.get("hud", {}) or {}
        self.width_px = int(hud.get("width", 300))
        self.row_h = int(hud.get("row_height", 22))
        self.bg_alpha = int(255 * float(hud.get("background_opacity", 0.55)))
        self.max_rows = int(hud.get("max_rows", 14))
        self.show_dps = bool(hud.get("show_dps", True))
        self.show_respawns = bool(hud.get("show_respawns", True))
        self.dps_rows = int(hud.get("dps_rows", 4))  # top combatants, like the old panel
        # Hide over the desktop when the game is closed; reappear when it runs.
        self.follow_game = bool(hud.get("hide_when_game_closed", True))

        # ── window decoration / interaction toggles ──────────────────────
        # Defaults preserve the original hardcoded behaviour.
        self.frameless = bool(hud.get("frameless", True))
        self.always_on_top = bool(hud.get("always_on_top", True))
        self.click_through = bool(hud.get("click_through", True))

        # Particles and the blinking box run on their own faster clock, and only
        # while something is about to run out or still falling.
        self.effects = (
            Effects(density=float(hud.get("effects_density", 1.0))) if hud.get("effects", True) else None
        )
        self._frames = QTimer(self)
        self._frames.setInterval(int(1000 / min(60, max(5, int(hud.get("effects_fps", 30))))))
        self._frames.timeout.connect(self._frame)
        self._last_frame = 0.0
        self._shown: List[tuple] = []
        self._seen: Dict[str, tuple] = {}
        self._rects: Dict[str, QRectF] = {}
        self._warmed_up = False
        self._texts: Dict[tuple, QPixmap] = {}

        self._last_game_check = 0.0
        self.font = QFont(hud.get("font_family", "Maple Mono NF"), int(hud.get("font_size", 10)))
        self.font.setStyleStrategy(QFont.PreferAntialias)
        self.small = QFont(self.font)
        self.small.setPointSize(max(7, self.font.pointSize() - 2))

        self.setWindowTitle("Ekco HUD")
        self._apply_window_flags()

        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        # Mouse transparency is only needed for the click-through HUD. When the
        # user turns click_through off (so they can drag the title bar), the
        # window must receive normal mouse events.
        self.setAttribute(Qt.WA_TransparentForMouseEvents, self.click_through)
        self.setFocusPolicy(Qt.NoFocus)
        # Fixed size, rows packed from the top. Resizing per row count made KWin
        # keep the window's centre, so dropping out of combat (fewer rows) slid
        # the buffs down the screen. The window is transparent and click-through,
        # so the unused space below the rows is invisible.
        self.setFixedSize(self.width_px, self.row_h * self.max_rows + 8)

        self.session = LogSession(config)
        self.session.start()
        self._last = time.time()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(int(1000 * config.tick_interval_sec))

    # ── window flags ─────────────────────────────────────────────────────
    def _apply_window_flags(self) -> None:
        """Build window flags from the config toggles.

        Must be called before show(); changing flags on a visible window
        requires re-showing it, which we avoid by only doing this at init.
        """
        flags = Qt.Window
        if self.frameless:
            flags |= Qt.FramelessWindowHint
        if self.always_on_top:
            flags |= Qt.WindowStaysOnTopHint
        if self.click_through:
            flags |= Qt.WindowDoesNotAcceptFocus | Qt.WindowTransparentForInput
        self.setWindowFlags(flags)

    # ── data ─────────────────────────────────────────────────────────────
    def _tick(self) -> None:
        try:
            self._advance()
            problems.resolve("The HUD")
        except Exception as e:
            # Qt would drop this and call us again: the HUD would freeze unseen.
            problems.report("The HUD", e)
        self.update()

    def _advance(self) -> None:
        now = time.time()
        self.session.tick(max(0.01, now - self._last))
        self._last = now
        self.session.poll()
        if self.follow_game and now - self._last_game_check >= 3.0:
            self._last_game_check = now
            running = game_running()
            if running and not self.isVisible():
                self.show()
            elif not running and self.isVisible():
                self.hide()
        self._shown = self._rows()
        self._notice_changes()
        self._animate()

    def _urgent(self, t: Timer) -> bool:
        return t.remaining_seconds <= self._warn_at(t)

    @staticmethod
    def _warn_at(t: Timer) -> float:
        sdef = SPELL_DB.lookup_by_name(t.name)
        # A short spell must not spend half its life blinking.
        return min(sdef.recast_warning_seconds if sdef else 10.0, max(4.0, t.total_seconds / 3))

    def _rows(self) -> List[tuple]:
        te = self.session.timer_engine
        rows: List[tuple] = [("notice", text) for text in self._notices()]
        enc = self.session.dps_engine.active_encounter
        if self.show_dps and enc and enc.total_damage:
            rows.append(("dps", enc))
            for c in enc.damage_dealers[: self.dps_rows]:
                rows.append(("combatant", (c, enc)))
        for t in te.get_sorted_dots():
            rows.append(("timer", t))
        for t in te.get_sorted_buffs():
            rows.append(("timer", t))
        if self.show_respawns:
            for t in te.get_sorted_respawns()[:3]:
                rows.append(("timer", t))
        # Too many to show: a timer about to run out is never the one left off.
        for i in range(len(rows) - 1, -1, -1):
            if len(rows) <= self.max_rows:
                break
            kind, item = rows[i]
            if kind != "notice" and not (kind == "timer" and self._urgent(item)):
                del rows[i]
        return rows[: self.max_rows]

    def _notices(self) -> List[str]:
        out = problems.current()[:2]
        tailer = self.session.tailer
        if tailer and tailer.position is None:
            out.insert(0, "No EverQuest log yet: type /log on")
        return out

    def _row_rect(self, index: int) -> QRectF:
        return QRectF(2, 4.0 + index * self.row_h, self.width_px - 4, self.row_h - 3)

    # ── effects ──────────────────────────────────────────────────────────
    def _notice_changes(self) -> None:
        """Set off sparks for what changed since the last tick."""
        te = self.session.timer_engine
        rects = {
            item.id: self._row_rect(i)
            for i, (kind, item) in enumerate(self._shown) if kind == "timer"
        }
        if self.effects and self.isVisible():
            for timer, reason in te.ended:
                rect = self._rects.get(timer.id)
                if rect and reason == "wore_off" and timer.remaining_seconds > 0:
                    # Gone before its time: a root or a fear that broke.
                    hostile = timer.category in te.HOSTILE_CATEGORIES
                    self.effects.burst(*rect.getRect(), HOT if hostile else _rgb(timer.color),
                                       n=90 if hostile else 36)
            for kind, t in self._shown:
                if kind != "timer":
                    continue
                before = self._seen.get(t.id)
                rect = rects[t.id].getRect()
                if before is None or before[0] != t.created_at:
                    if self._warmed_up and t.remaining_seconds > 0:
                        self.effects.sparkle(*rect, _rgb(t.color))
                elif before[1] > 0 >= t.remaining_seconds:
                    self.effects.burst(*rect, READY if t.category in READY_WORDS else HOT)
        te.ended.clear()
        self._seen = {t.id: (t.created_at, t.remaining_seconds) for t in te.active_timers.values()}
        self._rects = rects
        self._warmed_up = True

    def _burning(self) -> bool:
        return any(k == "timer" and self._urgent(t) for k, t in self._shown)

    def _frame(self) -> None:
        """One step of the animation; stops itself when nothing moves."""
        now = time.monotonic()
        dt = min(0.1, now - self._last_frame)
        self._last_frame = now
        for i, (kind, t) in enumerate(self._shown):
            if kind == "timer" and t.remaining_seconds > 0:
                heat = urgency(t.remaining_seconds, min(self._warn_at(t), RAIN_SEC))
                rect = self._row_rect(i)
                self.effects.rain(rect.x(), rect.bottom(), rect.width(), _rgb(t.color), heat, dt)
        self.effects.advance(dt)
        self.update()
        if not self.isVisible() or not (self.effects.particles or self._burning()):
            self._frames.stop()

    def _animate(self) -> None:
        if self.effects and self.isVisible() and not self._frames.isActive() and (
            self.effects.particles or self._burning()
        ):
            self._last_frame = time.monotonic()
            self._frames.start()

    # ── drawing ──────────────────────────────────────────────────────────
    def _outlined_text(self, p: QPainter, x: float, y: float, text: str, color: str, font: QFont) -> None:
        """Draw text with a dark outline, its baseline at ``y``. Stroking the
        letters is the dear part of a frame, so each text is drawn once and kept."""
        scale = self.devicePixelRatioF()
        key = (text, color, font.pointSize(), scale)
        image = self._texts.get(key)
        fm = QFontMetrics(font)
        if image is None:
            if len(self._texts) > 400:
                self._texts.clear()
            image = QPixmap(int((fm.horizontalAdvance(text) + 8) * scale), int((fm.height() + 6) * scale))
            image.setDevicePixelRatio(scale)
            image.fill(Qt.transparent)
            path = QPainterPath()
            path.addText(3, 3 + fm.ascent(), font, text)
            q = QPainter(image)
            q.setRenderHint(QPainter.Antialiasing)
            q.setPen(QPen(QColor(0, 0, 0, 230), 3, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            q.setBrush(Qt.NoBrush)
            q.drawPath(path)
            q.setPen(Qt.NoPen)
            q.setBrush(QColor(color))
            q.drawPath(path)
            q.end()
            self._texts[key] = image
        p.drawPixmap(QPointF(round(x - 3), round(y - 3 - fm.ascent())), image)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setCompositionMode(QPainter.CompositionMode_Source)
        p.fillRect(self.rect(), Qt.transparent)
        p.setCompositionMode(QPainter.CompositionMode_SourceOver)
        rows = [(kind, item, self._row_rect(i)) for i, (kind, item) in enumerate(self._shown)]
        # Bars, then particles, then text: sparks never cover what you read.
        for kind, item, rect in rows:
            self._draw_bar(p, rect, kind, item)
        if self.effects:
            p.setPen(Qt.NoPen)
            for q in self.effects.particles:
                at = QPointF(q.x, q.y)
                p.setBrush(QColor(*q.color, int(70 * q.alpha)))  # its glow
                p.drawEllipse(at, q.size * 1.3, q.size * 1.3)
                p.setBrush(QColor(*q.color, int(250 * q.alpha)))
                p.drawEllipse(at, q.size / 2, q.size / 2)
        fm = QFontMetrics(self.font)
        for kind, item, rect in rows:
            base = rect.y() + (rect.height() + fm.ascent() - fm.descent()) / 2
            if kind == "dps":
                self._write_dps(p, rect, base, item, fm)
            elif kind == "combatant":
                self._write_combatant(p, rect, base, item, fm)
            elif kind == "notice":
                text = fm.elidedText(item, Qt.ElideRight, int(rect.width() - 12))
                self._outlined_text(p, rect.x() + 6, base, text, "#FFC857", self.font)
            else:
                self._write_timer(p, rect, base, item, fm)
        p.end()

    def _draw_bar(self, p: QPainter, rect: QRectF, kind: str, item) -> None:
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(10, 10, 16, self.bg_alpha))
        p.drawRoundedRect(rect, 4, 4)
        if kind == "combatant":
            c, enc = item
            share = c.damage_dealt / enc.total_damage if enc.total_damage else 0.0
            p.setBrush(QColor(89, 255, 142, 70))
            p.drawRoundedRect(QRectF(rect.x(), rect.y(), rect.width() * share, rect.height()), 4, 4)
        elif kind == "timer":
            self._draw_timer_bar(p, rect, item)

    def _draw_timer_bar(self, p: QPainter, rect: QRectF, t: Timer) -> None:
        expired = t.remaining_seconds <= 0
        flash = blink(time.time(), t.remaining_seconds) if self._urgent(t) else 0.0
        alarm = QColor(*(READY if t.category in READY_WORDS else HOT))
        fill = QColor(alarm if expired else (t.color or "#00F5FF"))
        fill.setAlpha(int((90 if expired else 110) + 80 * flash))
        p.setBrush(fill)
        width = rect.width() * (1.0 if expired else t.progress_pct)
        p.drawRoundedRect(QRectF(rect.x(), rect.y(), width, rect.height()), 4, 4)
        if self._urgent(t):
            # The blinking box: a soft wide line under a sharp one.
            p.setBrush(Qt.NoBrush)
            for line, alpha in ((5.0, 90), (2.0, 255)):
                alarm.setAlpha(int(alpha * (0.15 + 0.85 * flash)))
                p.setPen(QPen(alarm, line))
                p.drawRoundedRect(rect.adjusted(1, 1, -1, -1), 4, 4)

    def _write_dps(self, p: QPainter, rect: QRectF, base: float, enc, fm: QFontMetrics) -> None:
        right = fmt_time(enc.duration_seconds)
        right_w = fm.horizontalAdvance(right)
        target = fm.elidedText(enc.target, Qt.ElideRight, int(rect.width() - 96 - right_w - 14))
        self._outlined_text(p, rect.x() + 6, base, f"DPS {enc.total_dps:,.0f}", "#FFC857", self.font)
        self._outlined_text(p, rect.x() + 96, base, target, "#E8E8F0", self.font)
        self._outlined_text(p, rect.right() - right_w - 6, base, right, "#A0A0B0", self.font)

    def _write_combatant(self, p: QPainter, rect: QRectF, base: float, item, fm: QFontMetrics) -> None:
        c, enc = item
        share = c.damage_dealt / enc.total_damage if enc.total_damage else 0.0
        right = f"{c.damage_dealt / enc.duration_seconds:,.0f}  {share * 100:3.0f}%"
        right_w = fm.horizontalAdvance(right)
        name = QFontMetrics(self.small).elidedText(c.name, Qt.ElideRight, int(rect.width() - right_w - 24))
        self._outlined_text(p, rect.x() + 14, base, name, "#E8E8F0", self.small)
        self._outlined_text(p, rect.right() - right_w - 6, base, right, "#59FF8E", self.font)

    def _write_timer(self, p: QPainter, rect: QRectF, base: float, t: Timer, fm: QFontMetrics) -> None:
        ready = READY_WORDS.get(t.category)
        if t.remaining_seconds <= 0:
            right, color = (ready, "#59FF8E") if ready else ("RECAST", "#FF6060")
        else:
            right = fmt_time(t.remaining_seconds)
            color = "#FF6060" if self._urgent(t) and not ready else "#FFFFFF"
        right_w = fm.horizontalAdvance(right)
        label = t.name
        tgt = (t.target or "").strip()
        if t.category == "respawn":
            label = f"↻ {t.name}"
        elif tgt and tgt.casefold() not in ("self", "pet", "unknown target"):
            label = f"{t.name} › {tgt}"
        label = fm.elidedText(label, Qt.ElideRight, int(rect.width() - right_w - 18))
        self._outlined_text(p, rect.x() + 6, base, label, "#FFFFFF", self.font)
        self._outlined_text(p, rect.right() - right_w - 6, base, right, color, self.font)


def main(argv: Optional[List[str]] = None, config: Optional[Config] = None) -> int:
    argv = list(sys.argv if argv is None else argv)
    QGuiApplication.setDesktopFileName(APP_ID)  # Wayland app_id -> KWin rule match
    app = QApplication(argv)
    app.setApplicationName(APP_ID)
    config_path = None
    if "--config" in argv:
        config_path = argv[argv.index("--config") + 1]
    hud = HudWindow(config or load_config(config_path))
    hud.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
