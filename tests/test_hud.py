"""The HUD's particles, and what it shows, drawn off screen."""

import os
import tempfile

os.environ.setdefault("EKCO_PARSE_STATE_DIR", tempfile.mkdtemp(prefix="ekco-test-state-"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import random
import unittest
from datetime import datetime
from pathlib import Path

from ekco_parse import problems
from ekco_parse.config import DEFAULT_CONFIG, Config
from ekco_parse.spells import SpellDef
from ekco_parse.ui.effects import Effects, blink, urgency

try:
    from PySide6.QtWidgets import QApplication
    from ekco_parse.ui.hud import HudWindow
except ImportError as e:  # no Qt here, or no display libraries for it
    HudWindow = None
    WHY = str(e)
else:
    WHY = ""


class TestEffects(unittest.TestCase):
    def setUp(self):
        self.fx = Effects(rng=random.Random(1))

    def test_embers_start_at_the_row_and_fall(self):
        for _ in range(30):
            self.fx.rain(10, 100, 200, (0, 200, 255), 1.0, 1 / 30)
        self.assertGreater(len(self.fx.particles), 30)
        started = [p.y for p in self.fx.particles]
        self.fx.advance(0.3)
        self.assertTrue(all(p.y > y for p, y in zip(self.fx.particles, started)))

    def test_nothing_falls_until_the_end_is_near(self):
        self.assertEqual(urgency(16.0, 15.0), 0.0)
        self.fx.rain(0, 0, 200, (0, 0, 0), urgency(16.0, 15.0), 1.0)
        self.assertEqual(self.fx.particles, [])
        self.assertGreater(urgency(2.0, 15.0), urgency(10.0, 15.0))

    def test_every_particle_dies_and_there_is_a_limit(self):
        for _ in range(20):
            self.fx.burst(0, 0, 200, 20, (255, 0, 0))
        self.assertLessEqual(len(self.fx.particles), Effects.MAX_PARTICLES)
        self.fx.advance(5.0)
        self.assertEqual(self.fx.particles, [])

    def test_the_box_goes_bright_and_dark(self):
        levels = [blink(i / 100, 8.0) for i in range(100)]
        self.assertLess(min(levels), 0.05)
        self.assertGreater(max(levels), 0.95)


@unittest.skipIf(HudWindow is None, f"Qt is not usable here: {WHY}")
class TestHud(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make(self, log_exists=True, **hud):
        folder = Path(tempfile.mkdtemp())
        if log_exists:
            (folder / "eqlog_Ekco_project1999.txt").write_text("")
        window = HudWindow(Config({
            **DEFAULT_CONFIG,
            "log_tailer": {**DEFAULT_CONFIG["log_tailer"], "log_dir": str(folder)},
            "hud": {**DEFAULT_CONFIG["hud"], "hide_when_game_closed": False, **hud},
        }))
        window._timer.stop()
        window.session.timer_engine.audio_enabled = False
        window.show()
        self.addCleanup(window.close)
        self.addCleanup(problems._problems.clear)
        return window, window.session.timer_engine

    def respawn(self, engine, name, seconds):
        engine.add_respawn_timer(name, "Skyshrine")
        timer = engine.active_timers[f"respawn_{name}"]
        timer.remaining_seconds = seconds
        return timer

    def test_a_timer_about_to_end_rains_and_a_calm_one_does_not(self):
        window, engine = self.make()
        timer = self.respawn(engine, "Jaelk", 500.0)
        window._tick()
        window.effects.particles.clear()
        window._tick()
        self.assertFalse(window._frames.isActive())
        timer.remaining_seconds = 3.0
        window._tick()
        self.assertTrue(window._frames.isActive())
        for _ in range(20):
            window._last_frame -= 0.05
            window._frame()
        self.assertTrue(window.effects.particles)

    def test_reaching_zero_bursts_once(self):
        window, engine = self.make()
        timer = self.respawn(engine, "Jaelk", 5.0)
        window._tick()
        window.effects.particles.clear()
        timer.remaining_seconds = -0.5
        window._tick()
        count = len(window.effects.particles)
        self.assertGreater(count, 20)
        window._tick()
        self.assertEqual(len(window.effects.particles), count)

    def test_effects_can_be_turned_off(self):
        window, engine = self.make(effects=False)
        self.respawn(engine, "Jaelk", 2.0)
        window._tick()
        self.assertFalse(window._frames.isActive())
        self.assertFalse(window.grab().isNull())

    def test_a_full_list_keeps_the_timer_about_to_end(self):
        window, engine = self.make(max_rows=2)
        harvest = SpellDef("Harvest", 0, 0.0, "cooldown", None, 9.0, recast_seconds=600.0)
        engine._add_cooldown_timer(harvest, datetime.now())
        self.respawn(engine, "Lararith", 900.0)
        self.respawn(engine, "Jaelk", 4.0)
        self.assertIn("Jaelk", [item.name for kind, item in window._rows()])

    def test_no_log_and_a_broken_config_are_said_on_screen(self):
        window, _ = self.make(log_exists=False)
        problems.report("config.yaml not used", "bad indent")
        shown = [item for kind, item in window._rows() if kind == "notice"]
        self.assertEqual(shown, ["No EverQuest log yet: type /log on", "config.yaml not used: bad indent"])

    def test_an_error_in_a_tick_is_reported_not_swallowed(self):
        window, _ = self.make()
        window.session.poll = lambda: 1 / 0
        window._tick()
        self.assertTrue(any("ZeroDivisionError" in p for p in problems.current()))


if __name__ == "__main__":
    unittest.main()
